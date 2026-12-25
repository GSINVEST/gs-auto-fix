"""佇列。SQLite 是狀態的唯一來源；一次更新的取消、排隊與「已知」紀錄都在同一筆交易裡。"""

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone

from .runner import HEAVY

CATALOG = "feature-catalog"   # 只有它會因為 PR 說明改變而重跑
RESULTS = {"success", "flaky", "failure", "infra_error", "cancelled", "conflict", "needs_human"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS seen(pr INTEGER PRIMARY KEY, head TEXT NOT NULL, about TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY, pr INTEGER NOT NULL, head TEXT NOT NULL, workflow TEXT NOT NULL, about TEXT NOT NULL,
  base TEXT, base_ref TEXT, main TEXT, title TEXT, body TEXT, state TEXT NOT NULL, run_id TEXT,
  cancel INTEGER NOT NULL DEFAULT 0, again INTEGER NOT NULL DEFAULT 0, interrupted INTEGER NOT NULL DEFAULT 0,
  seq INTEGER NOT NULL, queued_at TEXT, started_at TEXT, finished_at TEXT,
  UNIQUE(pr, head, workflow, about));
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def about(p):
    return hashlib.sha256(f"{p['base_ref']}\0{p['body']}".encode("utf-8", "surrogatepass")).hexdigest()


class Jobs:
    def __init__(self, path, repo, log=lambda event, **kw: None):
        self.repo, self.log, self.lock, self.dirty = repo, log, threading.RLock(), True
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def __enter__(self):
        self.lock.acquire()
        try:
            self.db.execute("BEGIN IMMEDIATE")
        except BaseException:   # 進不了 with 就不會呼叫 __exit__，不放掉會卡死整個服務
            self.lock.release()
            raise
        return self.db

    def __exit__(self, kind, *_):
        try:
            self.db.execute("ROLLBACK" if kind else "COMMIT")
            self.dirty = True
        finally:
            self.lock.release()

    def rows(self, sql, *args):
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args)]

    # --- 查詢端 ---

    def ready(self):
        return bool(self.rows("SELECT 1 FROM meta WHERE k='ready'"))

    def paused(self):
        return bool(self.rows("SELECT 1 FROM meta WHERE k IN ('paused','hold')"))

    def switch(self, cmd):
        """pause 是人按的，hold 是重建用的；release 只解除 hold，resume 兩個都解除。回傳有沒有改變。"""
        sql = {"pause": "INSERT OR IGNORE INTO meta VALUES('paused','1')", "hold": "INSERT OR IGNORE INTO meta VALUES('hold','1')",
               "release": "DELETE FROM meta WHERE k='hold'", "resume": "DELETE FROM meta WHERE k IN ('paused','hold')"}[cmd]
        with self as db:
            return db.execute(sql).rowcount > 0

    def summary(self):
        """給人看的狀態；不含 PR 說明。"""
        n = {r["state"]: r["n"] for r in self.rows("SELECT state, COUNT(*) n FROM jobs GROUP BY state")}
        last = self.rows("SELECT pr, workflow, state, run_id, finished_at FROM jobs WHERE finished_at IS NOT NULL ORDER BY finished_at DESC, id DESC LIMIT 10")
        return {"paused": self.paused(), "hold": bool(self.rows("SELECT 1 FROM meta WHERE k='hold'")), "queued": n.get("queued", 0), "running": n.get("running", 0), "recent": last}

    def baseline(self, prs):
        """第一次啟用：現有的 PR 只登記，不執行。"""
        with self as db:
            db.executemany("INSERT OR REPLACE INTO seen VALUES(?,?,?)", [(p["pr"], p["head"], about(p)) for p in prs])
            db.execute("INSERT INTO meta VALUES('ready','1')")

    def seen(self):
        return {r["pr"]: r for r in self.rows("SELECT * FROM seen")}

    def _cancel(self, db, where, *args):
        for r in db.execute(f"SELECT * FROM jobs WHERE state IN ('queued','running') AND {where}", args).fetchall():
            if r["state"] == "queued":
                db.execute("UPDATE jobs SET state='cancelled', finished_at=?, body=NULL WHERE id=?", (now(), r["id"]))
            else:
                db.execute("UPDATE jobs SET cancel=1, again=0 WHERE id=?", (r["id"],))
            if not r["cancel"]:
                self.log("queue.cancel", run_id=r["run_id"], pr=r["pr"], workflow=r["workflow"])

    def supersede(self, pr, head):
        with self as db:
            self._cancel(db, "pr=? AND head<>?", pr, head)
            # 新 commit 若抓取失敗又被推回舊的，舊的要重新排隊，所以不能再當成「已知」
            db.execute("UPDATE seen SET head='' WHERE pr=? AND head<>?", (pr, head))

    def close(self, pr):
        with self as db:
            self._cancel(db, "pr=?", pr)
            db.execute("DELETE FROM seen WHERE pr=?", (pr,))

    def accept(self, p, workflows, base, main):
        a = about(p)
        with self as db:
            self._cancel(db, "pr=? AND (head<>? OR (workflow=? AND about<>?))", p["pr"], p["head"], CATALOG, a)
            for w in workflows:
                self._add(db, p, w, a if w == CATALOG else "", base, main)
            db.execute("INSERT OR REPLACE INTO seen VALUES(?,?,?)", (p["pr"], p["head"], a))

    def _seq(self, db):
        return db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM jobs").fetchone()[0]

    def _add(self, db, p, workflow, a, base, main):
        key = (p["pr"], p["head"], workflow, a)
        old = db.execute("SELECT * FROM jobs WHERE pr=? AND head=? AND workflow=? AND about=?", key).fetchone()
        stopping = old and old["state"] == "running" and old["cancel"]
        if stopping:   # 正在停止的又被推回來：停完再排一次
            db.execute("UPDATE jobs SET again=1 WHERE id=?", (old["id"],))
        elif not old or old["state"] == "cancelled":
            db.execute("""INSERT INTO jobs(pr,head,workflow,about,state,seq,queued_at) VALUES(?,?,?,?,'queued',?,?)
                          ON CONFLICT DO UPDATE SET state='queued', seq=excluded.seq, queued_at=excluded.queued_at, run_id=NULL,
                          cancel=0, again=0, interrupted=0, started_at=NULL, finished_at=NULL""", (*key, self._seq(db), now()))
            self.log("queue.add", pr=p["pr"], workflow=workflow)
        else:
            return
        db.execute("UPDATE jobs SET base=?, base_ref=?, main=?, title=?, body=? WHERE pr=? AND head=? AND workflow=? AND about=?",
                   (base, p["base_ref"], main, p["title"], p["body"] if workflow == CATALOG else "", *key))

    # --- 執行端 ---

    def claim(self, heavy, run_id):
        """取出同類最早排隊的一筆並標為執行中。run_id 是產生編號的函式。"""
        names = sorted(HEAVY)
        cond = f"workflow {'' if heavy else 'NOT '}IN ({','.join('?' * len(names))})"
        with self as db:
            r = db.execute(f"SELECT * FROM jobs WHERE state='queued' AND {cond} ORDER BY seq LIMIT 1", names).fetchone()
            if not r:
                return None
            rid, t = run_id(r["pr"], r["workflow"]), now()
            db.execute("UPDATE jobs SET state='running', run_id=?, started_at=?, cancel=0, again=0 WHERE id=?", (rid, t, r["id"]))
            return {**dict(r), "run_id": rid, "started_at": t}

    def cancelling(self):
        return {r["id"] for r in self.rows("SELECT id FROM jobs WHERE state='running' AND cancel=1")}

    def finish(self, job_id, result):
        """回傳最後記下的結果。"""
        with self as db:
            r = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not isinstance(result, str) or result not in RESULTS or (result == "cancelled" and not r["cancel"]):
                result = "infra_error"
            if r["cancel"] and result == "infra_error":   # 停止途中的錯誤沒有意義
                result = "cancelled"
            if result == "cancelled" and r["again"]:
                self._requeue(db, r, 0)
            else:
                db.execute("UPDATE jobs SET state=?, finished_at=?, body=NULL WHERE id=?", (result, now(), job_id))
        return result

    def _requeue(self, db, r, interrupted):
        db.execute("""UPDATE jobs SET state='queued', run_id=NULL, started_at=NULL, cancel=0, again=0, interrupted=?, seq=?, queued_at=?
                      WHERE id=?""", (interrupted, self._seq(db), now(), r["id"]))
        self.log("queue.add", pr=r["pr"], workflow=r["workflow"])

    def recover(self):
        """服務重新啟動：上次還在跑的重排一次；第二次中斷就放棄。"""
        with self as db:
            for r in db.execute("SELECT * FROM jobs WHERE state='running' ORDER BY seq").fetchall():
                if r["cancel"] and not r["again"]:
                    db.execute("UPDATE jobs SET state='cancelled', finished_at=?, body=NULL WHERE id=?", (now(), r["id"]))
                elif r["cancel"]:
                    self._requeue(db, r, 0)
                elif r["interrupted"]:
                    db.execute("UPDATE jobs SET state='infra_error', finished_at=?, body=NULL WHERE id=?", (now(), r["id"]))
                    self.log("run.end", run_id=r["run_id"], pr=r["pr"], workflow=r["workflow"], result="infra_error")
                else:
                    self._requeue(db, r, 1)

    # --- 匯出 ---

    def export(self, path):
        """給監控畫面讀的佇列狀態。"""
        with self.lock:
            self.dirty, paused = False, self.paused()
            items = [{"repo": self.repo, "pr": r["pr"], "title": r["title"], "head_sha": r["head"], "workflow": r["workflow"], "state": r["state"],
                      "queued_at": r["queued_at"], "run_id": r["run_id"], "report": "off"}
                     for r in self.rows("SELECT * FROM jobs WHERE state IN ('queued','running') ORDER BY state DESC, seq")]
        tmp = path.with_name(".queue.tmp")
        tmp.write_text(json.dumps({"schema": "local-ci-queue/1", "updated_at": now(), "paused": paused, "items": items}, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.chmod(0o644)
        tmp.replace(path)
