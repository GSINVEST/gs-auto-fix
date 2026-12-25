"""自動觸發：查 PR、排隊、啟動與取消。以 ci-ctl 執行；PR 的程式碼一律交給 ci-run 的固定程式執行。"""

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

from . import github, parse, paths, workspace
from .events import mend
from .jobs import CATALOG, Jobs, about
from .runner import WORKFLOWS, new_run_id

SLOTS = {True: 3, False: 2}
EXEC = ["sudo", "-n", "-u", "ci-run", "/opt/gsci/bin/gsci-exec"]
MAX_WAIT = 600
EXPORT_EVERY = 20
DISK_EVERY, MIN_FREE = 60, 0.10
CLEAN_EVERY, CLEAN_RETRY = 86400, 600   # 平常一天清一次；磁碟不足時最多每 10 分鐘清一次
LOG_DAYS = 30
FIELDS = ("run_id", "pr", "head", "base", "base_ref", "main", "workflow", "body", "queued_at")


class Log:
    """事件 log。欄位固定，不接受 PR 說明或環境內容。"""

    def __init__(self, folder):
        self.folder, self.lock = folder, threading.Lock()

    def __call__(self, event, level="info", run_id=None, pr=None, workflow=None, result=None, ms=None, note=None):
        t = datetime.now(timezone.utc)
        row = {"ts": t.isoformat(timespec="milliseconds"), "level": level, "event": event, "run_id": run_id, "pr": pr,
               "workflow": workflow, "result": result, "ms": ms}
        if note:
            row["note"] = parse.clean(str(note))[:300]
        try:
            with self.lock, open(self.folder / f"events-{t:%Y%m%d}.jsonl", "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError as e:   # 寫不了 log（例如磁碟滿）不能讓工作卡在「執行中」
            print(f"事件 log 寫入失敗：{type(e).__name__}", file=sys.stderr)


def launch(cmd, request, cancel):
    """啟動執行程式並等它結束，回傳它最後印出的內容。

    ci-ctl 不能對 ci-run 的程序送訊號，所以用「關掉 stdin」代表取消；dispatcher 意外結束時也會自動關掉。
    """
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LC_ALL": "C.UTF-8"} if os.name == "posix" else None
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, start_new_session=True)
    out = []
    reader = threading.Thread(target=lambda: out.append(p.stdout.read()), daemon=True)
    reader.start()

    def close():
        try:
            p.stdin.close()
        except OSError:
            pass

    try:
        try:
            p.stdin.write(json.dumps(request).encode() + b"\n")
            p.stdin.flush()
        except OSError:
            pass   # 對方已經結束，由下面的結束代碼判斷
        while reader.is_alive():
            reader.join(0.3)
            if cancel.is_set() and not p.stdin.closed:
                close()
    finally:
        close()
        code = p.wait()
        p.stdout.close()
    if code:
        raise RuntimeError(f"執行程式異常結束（{code}）")
    return json.loads(out[0])


class Dispatcher:
    def __init__(self, cfg, jobs, api, mirror, log, run=launch, cmd=EXEC):
        self.cfg, self.jobs, self.api, self.mirror, self.log, self.run, self.cmd = cfg, jobs, api, mirror, log, run, cmd
        self.stop, self.active = threading.Event(), {}   # active：job id → (是否重型, 取消旗標, 執行緒)
        self.polled, self.broken = False, None   # 有沒有完整查過一次；工作執行緒的意外錯誤
        self.paused, self.low, self.cleaned, self.cleaner = False, False, None, None
        self.queue_file = cfg.state_dir / "public" / "queue.json"

    # --- 查詢 ---

    def poll(self):
        t = time.monotonic()
        prs = self.api.open_prs()
        if not self.jobs.ready():
            self.jobs.baseline(prs)
        seen = self.jobs.seen()
        for p in prs:
            old = seen.pop(p["pr"], None)
            if old and old["head"] == p["head"] and old["about"] == about(p):
                continue
            try:
                self.update(p, only_text=bool(old and old["head"] == p["head"]))
            except Exception as e:   # 沒登記成「已知」，下一輪會再試；不讓一個 PR 擋住其他 PR
                self.log("poll.error", level="error", pr=p["pr"], note=f"{type(e).__name__}: {e}")
        for pr in seen:   # 分頁期間清單會移動，不在清單上不等於已關閉，要逐一確認
            if self.api.is_closed(pr):
                self.jobs.close(pr)
        self.polled = True
        self.log("poll.ok", ms=round((time.monotonic() - t) * 1000))

    def update(self, p, only_text):
        self.jobs.supersede(p["pr"], p["head"])   # 舊 commit 已經過時，不必等抓取成功
        base, main = self.mirror.fetch(p["pr"], p["head"], p["base_ref"])
        files = self.mirror.changed(base, p["head"])
        names = [CATALOG] if only_text else WORKFLOWS
        self.jobs.accept(p, [w for w in names if paths.wanted(self.mirror.workflow(main, w), files)], base, main)

    def poll_loop(self):
        wait = self.cfg.poll_seconds
        while not self.stop.is_set():
            try:
                self.poll()
                wait = self.cfg.poll_seconds
            except Exception as e:
                wait = min(wait * 2, MAX_WAIT)
                self.log("poll.error", level="error", note=f"{type(e).__name__}: {e}")
            self.stop.wait(wait)

    # --- 執行 ---

    def work(self, job, cancel):
        try:
            self._work(job, cancel)
        except Exception as e:   # 結果沒存成功：讓主迴圈結束服務，重啟後會重排
            self.broken = e

    def _work(self, job, cancel):
        t = time.monotonic()
        try:
            out = self.run(self.cmd, {"mode": "run", **{k: job[k] for k in FIELDS}}, cancel)
            result = out["result"] if out.get("run_id") == job["run_id"] else "infra_error"
        except Exception as e:
            result = "infra_error"
            self.log("run.error", level="error", run_id=job["run_id"], pr=job["pr"], workflow=job["workflow"], note=f"{type(e).__name__}: {e}")
        if self.stop.is_set() and result in ("cancelled", "infra_error"):
            return   # 服務要停才中斷的，留著「執行中」，下次啟動時重排
        result = self.jobs.finish(job["id"], result)
        self.log("run.end", run_id=job["run_id"], pr=job["pr"], workflow=job["workflow"], result=result, ms=round((time.monotonic() - t) * 1000))

    def tick(self):
        self.active = {i: a for i, a in self.active.items() if a[2].is_alive()}
        for i in self.jobs.cancelling() & set(self.active):
            self.active[i][1].set()
        if not self.polled:   # 佇列可能是停機前的，先確認哪些已經過時
            return
        if self.low or self.jobs.paused():
            return
        for heavy, slots in SLOTS.items():
            while sum(h == heavy for h, *_ in self.active.values()) < slots:
                job = self.jobs.claim(heavy, new_run_id)
                if not job:
                    break
                self.log("run.start", run_id=job["run_id"], pr=job["pr"], workflow=job["workflow"])
                cancel = threading.Event()
                th = threading.Thread(target=self.work, args=(job, cancel), daemon=True)
                self.active[job["id"]] = (heavy, cancel, th)
                th.start()

    def check_disk(self):
        u = shutil.disk_usage(self.cfg.state_dir)
        low = low_disk(self.cfg.state_dir)
        if low and not self.low:
            self.log("disk.low", level="error", note=f"剩餘 {u.free * 100 // u.total}%")
        self.low = low
        t = time.monotonic()
        if (self.cleaned is None or t - self.cleaned >= (CLEAN_RETRY if low else CLEAN_EVERY)) and not (self.cleaner and self.cleaner.is_alive()):
            self.cleaned = t
            self.cleaner = threading.Thread(target=self.clean, daemon=True)
            self.cleaner.start()

    def clean(self):
        t = time.monotonic()
        try:
            old = f"events-{datetime.now(timezone.utc) - timedelta(days=LOG_DAYS):%Y%m%d}.jsonl"
            for f in (self.cfg.state_dir / "log").glob("events-*.jsonl"):
                if f.name < old:
                    f.unlink()
            out = self.run(self.cmd, {"mode": "clean"}, self.stop)
            if out["failed"]:
                raise RuntimeError("、".join(map(str, out["failed"])))
            workspace.collect_garbage(self.mirror.path)
            self.log("clean.ok", ms=round((time.monotonic() - t) * 1000))
        except Exception as e:   # 清不掉只記錄；真的不夠時 check_disk 會停止接工作
            self.log("clean.error", level="error", note=f"{type(e).__name__}: {e}")

    def probe(self):
        """隔離或資源上限有任何一項不符，就不接工作。"""
        try:
            out = self.run(self.cmd, {"mode": "probe"}, self.stop)
            bad = out["failed"] if out["ok"] is not True else []
            if out["ok"] is not True:
                raise RuntimeError("、".join(map(str, bad)) or "探測沒有通過")
        except Exception as e:
            self.log("probe.error", level="error", note=f"{type(e).__name__}: {e}")
            return False
        self.log("probe.ok")
        return True

    def main(self):
        self.jobs.recover()
        self.jobs.export(self.queue_file)
        ok, last = [], time.monotonic()
        prober = threading.Thread(target=lambda: ok.append(self.probe()), daemon=True)
        prober.start()
        while prober.is_alive():
            prober.join(0.5)
            if time.monotonic() - last >= EXPORT_EVERY:
                self.jobs.export(self.queue_file)
                last = time.monotonic()
        if ok != [True]:
            return 0 if self.stop.is_set() else 1
        poller = threading.Thread(target=self.poll_loop, daemon=True)
        poller.start()
        checked = None
        try:
            while not self.stop.wait(0.5):
                if not poller.is_alive():
                    raise RuntimeError("查詢執行緒意外結束")
                if self.broken:
                    raise RuntimeError("無法儲存工作結果") from self.broken
                if checked is None or time.monotonic() - checked >= DISK_EVERY:
                    self.check_disk()
                    checked = time.monotonic()
                self.tick()
                paused = self.jobs.paused()   # 由另一個程序的指令改變
                if paused != self.paused:
                    self.paused, self.jobs.dirty = paused, True
                if self.jobs.dirty or time.monotonic() - last >= EXPORT_EVERY:
                    self.jobs.export(self.queue_file)
                    last = time.monotonic()
        finally:
            self.stop.set()
            for _, cancel, _ in self.active.values():
                cancel.set()
            for *_, th in self.active.values():
                th.join()
            self.jobs.export(self.queue_file)
        return 0


def low_disk(path):
    u = shutil.disk_usage(path)
    return u.free < u.total * MIN_FREE


def control(cfg, cmd):
    """status、pause、resume、hold、release。直接改資料庫，服務沒在跑時也能用。"""
    log = Log(cfg.state_dir / "log")
    jobs = Jobs(cfg.state_dir / "private" / "queue.db", cfg.repo, log)
    if cmd != "status" and jobs.switch(cmd):
        log("pause.on" if cmd in ("pause", "hold") else "pause.off", note=cmd)
    u = shutil.disk_usage(cfg.state_dir)
    return {**jobs.summary(), "disk_free_percent": u.free * 100 // u.total}


def build(cfg):
    import fcntl   # 只有 Linux 有

    os.umask(0o027)
    lock = open(cfg.state_dir / "lock", "w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)   # 同時只能有一個 dispatcher
    if cfg.token_file.stat().st_mode & 0o077:
        raise PermissionError("token 檔的權限必須是 0600")
    token = cfg.token_file.read_text(encoding="ascii").strip()
    if not token or any(c.isspace() for c in token):
        raise ValueError("token 檔的內容不正確")
    for f in sorted((cfg.state_dir / "log").glob("events-*.jsonl"))[-1:]:
        mend(f)
    log = Log(cfg.state_dir / "log")
    if low_disk(cfg.state_dir):   # 開資料庫也要空間，先清掉上次中斷留下的東西
        try:
            launch(EXEC, {"mode": "clean"}, threading.Event())
        except Exception as e:
            log("clean.error", level="error", note=f"{type(e).__name__}: {e}")
    d = Dispatcher(cfg, Jobs(cfg.state_dir / "private" / "queue.db", cfg.repo, log), github.Api(cfg, token), github.Mirror(cfg, token), log)
    d.lock = lock
    return d
