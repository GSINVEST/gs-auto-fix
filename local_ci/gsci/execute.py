"""ci-run 身分的固定執行程式。從 stdin 讀一行工作，最後印一行結果；stdin 關閉代表取消。"""

import json
import os
import re
import signal
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta

from . import config, probe, runner, workspace
from .github import BAD_REF, SHA
from .events import Events, mend
from .runner import RUN_ID, WORKFLOWS, run_workflow

MAX_LINE = 4 * 1024 * 1024
KEEP_DAYS = {"logs": 14, "events": 30, "results": 90}


def check(r):
    """只接受預期的欄位；設定、映像與路徑一律讀 root 擁有的設定檔，不由呼叫端指定。"""
    ok = (set(r) == {"mode", "run_id", "pr", "head", "base", "base_ref", "main", "workflow", "body", "queued_at"}
          and type(r["pr"]) is int and r["pr"] > 0 and all(isinstance(r[k], str) for k in r if k != "pr")
          and all(SHA.fullmatch(r[k]) for k in ("head", "base", "main")) and r["workflow"] in WORKFLOWS
          and RUN_ID.fullmatch(r["run_id"]) and r["run_id"][16:-5] == f"{r['pr']}-{r['workflow']}"
          and r["base_ref"] and not BAD_REF.search(r["base_ref"]))
    if ok:
        datetime.fromisoformat(r["queued_at"])
    else:
        raise ValueError("工作內容不正確")


def fetch(cfg, mirror, r):
    """從 ci-ctl 的鏡像（唯讀）複製需要的 commit 到自己的鏡像；執行時會在裡面建立合併 commit。"""
    import fcntl   # 只有 Linux 有

    cfg.root.mkdir(parents=True, exist_ok=True)
    with open(cfg.root / ".mirror.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not (mirror / "HEAD").exists():
            workspace.git(cfg.root, "init", "-q", "--bare", str(mirror))
        workspace.clear_locks(mirror)
        name = f"refs/gsci/pr/{r['pr']}"
        # 來源的擁有者不同，git 需要 root 寫好的 safe.directory 才肯讀
        workspace.git(mirror, "-c", "gc.auto=0", "-c", "maintenance.auto=false", "fetch", "-q", "--no-tags", "--no-write-fetch-head",
                      str(cfg.state_dir / "mirror.git"), f"+{r['head']}:{name}/head", f"+{r['base']}:{name}/base", f"+{r['main']}:refs/gsci/main",
                      env={"GIT_CONFIG_GLOBAL": str(cfg.gitconfig)})


def abandoned(root, text):
    """替中斷的那次補上結果，監控畫面才不會一直顯示執行中。要不要重排由佇列決定，會用新的編號。"""
    try:
        res = json.loads(text)
        if not RUN_ID.fullmatch(res["run_id"]):
            return
    except (ValueError, KeyError, TypeError):   # 登記到一半就斷電，內容不完整
        return
    try:
        if json.loads(runner.result_file(root, res["run_id"]).read_text(encoding="utf-8"))["run_id"] == res["run_id"]:
            return
    except (OSError, ValueError, KeyError, TypeError):   # 沒有，或只留下空檔
        pass
    res.update(result="infra_error", finished_at=runner.now(), note="執行中斷：服務或虛擬機在完成前停止")
    runner.save_result(root, res)
    mend(runner.event_file(root, res["run_id"]))
    ev = Events(runner.event_file(root, res["run_id"]))
    ev.end("infra_error", None)


def sweep(root):
    """清掉上次被強制結束、來不及收尾的執行。還活著的會握著鎖，不會被動到；手動執行與重播不在這裡登記。"""
    import fcntl

    for f in (root / "live").iterdir():
        try:
            h = open(f, encoding="utf-8", errors="replace")
        except FileNotFoundError:   # 剛好結束
            continue
        with h:
            try:
                fcntl.flock(h, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            if RUN_ID.fullmatch(f.name):
                runner.cleanup(f.name, f"gsci-{f.name}")
                runner.remove_tree(root / "work" / f.name)   # 先騰出空間，磁碟滿時才寫得了結果
                try:
                    abandoned(root, h.read())
                except OSError:   # 還是寫不了，留著登記下次再補
                    continue
                f.unlink(missing_ok=True)


@contextmanager
def gate(root):
    import fcntl

    (root / "live").mkdir(parents=True, exist_ok=True)
    with open(root / ".live.lock", "w") as g:
        fcntl.flock(g, fcntl.LOCK_EX)   # 建檔到上鎖之間不能被別的 sweep 看到
        sweep(root)
        yield


@contextmanager
def alive(root, res):
    import fcntl

    run_id = res["run_id"]
    with gate(root):
        mine = open(root / "live" / run_id, "w", encoding="utf-8")
        fcntl.flock(mine, fcntl.LOCK_EX)
        mine.write(json.dumps(res, ensure_ascii=False))
        mine.flush()
        os.fsync(mine.fileno())
    try:
        yield
    finally:
        (root / "live" / run_id).unlink(missing_ok=True)
        mine.close()


def expire(root):
    today = datetime.now()
    for folder, days in KEEP_DAYS.items():
        limit = f"{today - timedelta(days=days):%Y%m%d}"
        for d in (root / folder).glob("*"):
            if re.fullmatch(r"\d{4}-?\d{2}-?\d{2}", d.name) and d.name.replace("-", "") < limit:
                runner.remove_tree(d)
    for d in (root / "work").glob("*"):   # 沒登記的（手動執行、探測）超過一天才當成殘留
        if not (root / "live" / d.name).exists() and time.time() - d.stat().st_mtime > 86400:
            runner.remove_tree(d)


def prune(root):
    old = "until=24h"
    runner.docker("container", "prune", "-f", "--filter", old)   # 只清已停止的
    runner.docker("network", "prune", "-f", "--filter", old)
    runner.docker("image", "prune", "-f")   # 只清沒有名稱的，測試映像有名稱
    runner.docker("builder", "prune", "-af", "--filter", old)
    if not any((root / "work").glob("*")):
        for v in runner.docker("volume", "ls", "-q").split():
            if v.startswith("act-") and v != "act-toolcache":
                runner.docker("volume", "rm", v, check=False)   # 使用中的會被拒絕


def clean(cfg):
    """回傳沒做成的項目；一項失敗不影響其他項。"""
    failed = []

    def garbage():
        import fcntl

        with open(cfg.root / ".mirror.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            workspace.collect_garbage(cfg.root / "mirror.git")

    with gate(cfg.root):   # 期間不會有新的執行開始
        for name, step in (("過期檔案", lambda: expire(cfg.root)), ("容器與快取", lambda: prune(cfg.root))):
            try:
                step()
            except Exception as e:
                failed.append(f"{name}：{type(e).__name__}")
    try:
        garbage()
    except Exception as e:
        failed.append(f"鏡像：{type(e).__name__}")
    return failed


def main():
    import pwd   # 只有 Linux 有

    uid = os.getuid()
    os.environ.clear()
    os.environ.update(PATH="/usr/local/bin:/usr/bin:/bin", HOME=pwd.getpwuid(uid).pw_dir, LC_ALL="C.UTF-8",
                      XDG_RUNTIME_DIR=f"/run/user/{uid}", DOCKER_HOST=f"unix:///run/user/{uid}/docker.sock")
    os.umask(0o022)
    cfg = config.load()
    r = json.loads(sys.stdin.buffer.readline(MAX_LINE))
    gone = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: gone.set())   # 照取消處理，才會清掉 act 與容器

    def watch():
        while os.read(0, 4096):
            pass
        gone.set()

    threading.Thread(target=watch, daemon=True).start()
    image = json.loads(cfg.image.read_text(encoding="utf-8"))
    if r.get("mode") == "probe":
        failed = probe.run(cfg, image, gone.is_set)
        print(json.dumps({"ok": not failed, "failed": failed}), flush=True)
        return
    if r.get("mode") == "clean":
        print(json.dumps({"failed": clean(cfg)}), flush=True)
        return
    check(r)
    mirror = cfg.root / "mirror.git"
    info = runner.new_result(run_id=r["run_id"], repo=cfg.repo, pr=r["pr"], head=r["head"], base=r["base"], workflow=r["workflow"],
                             trigger="poll", image=image, queued_at=r["queued_at"])
    with alive(cfg.root, info):
        res = run_workflow(mirror=mirror, root=cfg.root, image=image, repo=cfg.repo, pr=r["pr"], head=r["head"], base=r["base"],
                           workflow=r["workflow"], body=r["body"], trigger="poll", cancelled=gone.is_set, queued_at=r["queued_at"],
                           run_id=r["run_id"], base_ref=r["base_ref"], main=r["main"], fetch=lambda: fetch(cfg, mirror, r))
    print(json.dumps({"run_id": res["run_id"], "result": res["result"]}), flush=True)
