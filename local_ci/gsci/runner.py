"""執行一個 workflow 並產生 local-ci-result/1 結果。以 ci-run 身分執行，拿不到任何金鑰。"""

import json
import os
import queue
import re
import secrets
import shutil
import signal
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

from . import actions, parse, workspace
from .events import Events

SCHEMA = "local-ci-result/1"
HEAVY = {"sandbox-tests"}
# 一次 sandbox-tests 會同時開兩個容器；同時 3 個重型加 2 個輕型時，上限合計 46 GB，不超過虛擬機的 48 GB。
LIMITS = {True: ("4", "7g"), False: ("1", "2g")}
WORKFLOWS = workspace.WORKFLOWS
DEFAULT_TIMEOUT_MIN = 60
RUN_ID = re.compile(r"\d{8}-\d{6}-\d+-[a-z-]+-[0-9a-f]{4}")
START_LIMIT = 600   # act 最多花多少秒才開始第一個 job


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_run_id(pr, workflow):
    return f"{datetime.now():%Y%m%d-%H%M%S}-{int(pr)}-{workflow}-{secrets.token_hex(2)}"


def docker(*args, check=True):
    r = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=120)
    if check and r.returncode:
        raise RuntimeError(f"docker {args[0]} 失敗：{r.stderr[-300:]}")
    return r.stdout.strip()


def check_environment(image):
    """每次執行前確認映像與唯讀工具快取，任何一項不符就不跑。"""
    if docker("image", "inspect", "-f", "{{.Id}}", image["image_id"]) != image["image_id"]:
        raise RuntimeError("映像和設定不符")
    v = json.loads(docker("volume", "inspect", "act-toolcache"))[0]
    if "ro" not in ((v.get("Options") or {}).get("o") or "").split(","):
        raise RuntimeError("act-toolcache 不是唯讀，PR 之間會互相影響")


CHECKOUT = re.compile(r"^( *)- (?:name:.*\n\1  )?uses: *actions/checkout@.*\n(?:(?:\1 +.*| *)\n)*", re.M)
DEPTH = """{i}- name: 依 fetch-depth 重建 git 歷史（本地 CI 加入）
{i}  shell: bash
{i}  run: |
{i}    set -e
{i}    export GIT_LFS_SKIP_SMUDGE=1   # actions/checkout 沒設 lfs 時也只取指標檔
{i}    full=$(mktemp -d)
{i}    mv .git "$full/.git"
{i}    git init -q -b main .
{i}    git remote add origin {url}
{i}    git fetch -q --no-tags {depth} "file://$full/.git" "+{ref}:{ref}"
{i}    git checkout -q --force {ref}
{i}    rm -rf "$full"
"""


def match_depth(text, doc, url, ref):
    """act 用複製檔案取代 checkout，歷史永遠是完整的；GitHub 依 fetch-depth 只給幾層，有些測試結果會因此不同。"""
    steps = [s for j in doc["jobs"].values() for s in j.get("steps") or [] if str(s.get("uses", "")).startswith("actions/checkout@")]
    if any(set(s.get("with") or {}) - {"fetch-depth", "persist-credentials"} for s in steps):
        raise RuntimeError("checkout 用了本地 CI 不支援的設定")
    it = iter(steps)

    def add(m):
        d = int((next(it).get("with") or {}).get("fetch-depth", 1))
        block = m.group(0).rstrip(" \n") + "\n"
        return block + DEPTH.format(i=m.group(1), url=url, ref=ref, depth=f"--depth={d}" if d else "")

    out, n = CHECKOUT.subn(add, text)
    if n != len(steps):
        raise RuntimeError("看不懂 workflow 的 checkout 寫法")
    return out


def workflow_copy(source, run_id, dest, url, ref):
    """act 用「workflow 名稱＋job」當容器名稱，同名的兩次執行會互相砍掉，所以改成唯一名稱。回傳 (各 job 的逾時分鐘, 被其他 job 依賴的 job)。"""
    text = source.read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    text = match_depth(text, doc, url, ref)
    text, n = re.subn(r"(?m)^name:.*$", f"name: {run_id}", text, count=1)
    if not n:
        text = f"name: {run_id}\n{text}"
    dest.write_text(text, encoding="utf-8")
    needed = set()
    for j in doc["jobs"].values():
        n = j.get("needs") or []
        needed |= {n} if isinstance(n, str) else set(n)
    return {k: float(j.get("timeout-minutes") or DEFAULT_TIMEOUT_MIN) for k, j in doc["jobs"].items()}, needed


def act_command(tree, wf, event, image_id, network, heavy, action_dir, only=None):
    cpus, memory = LIMITS[heavy]
    cmd = ["act", "pull_request", "-C", str(tree), "-W", str(wf), "-e", str(event), "-P", f"ubuntu-latest={image_id}", "--json",
           # 固定的安全參數（規格 R5.6）
           "--container-daemon-socket", "-", "--network", network, "--container-options-policy", "restrict",
           "--action-cache-path", str(action_dir), "--action-offline-mode", "--pull=false", "--no-cache-server", "--rm",
           "--container-options", f"--cpus {cpus} --memory {memory} --memory-swap {memory} --pids-limit 8192",
           # act 預設會讀工作目錄裡的這些檔，那是 PR 的內容
           "--secret-file", os.devnull, "--env-file", os.devnull, "--var-file", os.devnull, "--input-file", os.devnull]
    return cmd + (["-j", only] if only else [])


def remove_tree(path):
    def fix(func, p, _):   # git 物件是唯讀檔，先放寬再刪
        os.chmod(p, 0o700)
        func(p)

    if path.exists():
        shutil.rmtree(path, onexc=fix)


def cleanup(run_id, network):
    """只清這次執行的東西。act 正常結束時會自己清，這裡處理中斷與逾時。"""
    prefix = "act-" + re.sub(r"[^a-zA-Z0-9]+", "-", run_id) + "-"
    names = [n for n in docker("ps", "-a", "--format", "{{.Names}}", check=False).split() if n.startswith(prefix)]
    if names:
        docker("rm", "-f", *names, check=False)
    vols = [v for v in docker("volume", "ls", "-q", check=False).split() if v.startswith(prefix)]
    if vols:
        docker("volume", "rm", "-f", *vols, check=False)
    docker("network", "rm", network, check=False)


def run_act(cmd, cwd, timeouts, log_file, cancelled, emit=None):
    """回傳 (ActLog, 各 job 秒數, 逾時的 job, 是否被取消, act 的結束代碼)。離開時 act 一定已經結束。"""
    log, start, end, late, stopped = parse.ActLog(emit), {}, {}, [], False
    env = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "LC_ALL": "C.UTF-8"}
    for k in ("XDG_RUNTIME_DIR", "DOCKER_HOST"):
        if k in os.environ:
            env[k] = os.environ[k]
    p = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, encoding="utf-8", errors="replace", start_new_session=True)
    q = queue.Queue()

    def pump():
        for line in p.stdout:
            q.put(line)
        q.put(None)

    def kill(sig):
        try:
            os.killpg(p.pid, sig)
        except ProcessLookupError:
            pass

    threading.Thread(target=pump, daemon=True).start()
    kill_at, begin = None, time.monotonic()
    total = sum(timeouts.values()) * 60 + START_LIMIT
    try:
        while True:
            try:
                line = q.get(timeout=1)
            except queue.Empty:
                line = ""
            t = time.monotonic()
            if line is None:
                break
            if line:
                jid, text = log.feed(line)
                log_file.write(f"{jid or '-'}\t{text}\n")
                if jid:
                    start.setdefault(jid, t)
                    if log.jobs[jid]["result"]:
                        end.setdefault(jid, t)
            if kill_at is None:
                late = [j for j, s in start.items() if j not in end and t - s > timeouts.get(j, DEFAULT_TIMEOUT_MIN) * 60]
                if not late and t - begin > (total if start else START_LIMIT):   # act 還沒開始任何 job，或 job 都結束後卡住
                    late = ["act"]
                stopped = cancelled()
                if late or stopped:
                    kill(signal.SIGINT)
                    kill_at = t + 30
            elif t > kill_at:
                kill(signal.SIGKILL)
                kill_at = float("inf")
    finally:
        if p.poll() is None:
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                kill(signal.SIGKILL)
                p.wait()
    t = time.monotonic()
    return log, {j: end.get(j, t) - s for j, s in start.items()}, late, stopped, p.returncode


def new_result(*, run_id, repo, pr, head, base, workflow, trigger, image, queued_at=None):
    return {"schema": SCHEMA, "run_id": run_id, "repo": repo, "pr": int(pr), "head_sha": head, "base_sha": base, "workflow": workflow,
            "trigger": trigger, "result": "infra_error", "jobs": [], "image_digest": image.get("image_id"), "tools": image.get("tools", {}),
            "queued_at": queued_at or now(), "started_at": now(), "finished_at": None, "note": None}


def result_file(root, run_id):
    return root / "results" / f"{run_id[:4]}-{run_id[4:6]}-{run_id[6:8]}" / f"{run_id}.json"


def event_file(root, run_id):
    return root / "events" / run_id[:8] / f"{run_id}.jsonl"


def save_result(root, res):
    out = result_file(root, res["run_id"])
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{res['run_id']}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
        f.flush()
        os.fsync(f.fileno())   # 不先落盤就改名，斷電後可能留下空檔
    tmp.replace(out)


def run_workflow(*, mirror, root, image, repo, pr, head, base, workflow, body="", trigger="manual", retry=True, allow_ci=False,
                 cancelled=lambda: False, queued_at=None, run_id=None, base_ref="main", main=None, fetch=None):
    """allow_ci 只給人手動指定與重播用；自動觸發一律不能開。main 是預設分支的 commit，堆疊 PR 要用它檢查目標分支。
    fetch 在開始時呼叫，把需要的 commit 放進 mirror。跑完回傳結果 dict，並寫到 root/results/<日期>/<run_id>.json。"""
    if workflow not in WORKFLOWS:
        raise ValueError(f"不支援的 workflow：{workflow}")
    root, mirror = Path(root).resolve(), Path(mirror).resolve()
    run_id = run_id or new_run_id(pr, workflow)
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("執行編號格式不正確")
    stamp, began = run_id[:15], time.monotonic()
    res = new_result(run_id=run_id, repo=repo, pr=pr, head=head, base=base, workflow=workflow, trigger=trigger, image=image, queued_at=queued_at)
    work = root / "work" / run_id
    network = f"gsci-{run_id}"
    logs = root / "logs" / stamp[:8]
    ev = Events(event_file(root, run_id))
    ev.start(repo=repo, trigger=trigger, head_sha=head)
    try:
        work.mkdir(parents=True)
        logs.mkdir(parents=True, exist_ok=True)
        if fetch:
            fetch()
        files = workspace.changed_files(mirror, base, head)
        if main and main != base:   # 目標分支自己改過 workflow 時，只看 PR 的差異會漏掉
            files += workspace.changed_files(mirror, main, base)
        if workspace.touches_ci(files) and not (allow_ci and trigger in ("manual", "replay")):
            res.update(result="needs_human", note="PR 改到本地 CI 會執行的 workflow 或共用 action，不自動執行")
            return res
        try:
            merged = workspace.merge_commit(mirror, base, head, pr)
        except workspace.Conflict as e:
            res.update(result="conflict", note=str(e))
            return res
        check_environment(image)
        tree, empty = work / "repo", work / "cwd"
        empty.mkdir()   # act 會讀目前目錄的 .actrc，所以從空資料夾啟動
        workspace.checkout(mirror, merged, tree, int(pr), run_id)
        timeouts, needed = workflow_copy(tree / ".github" / "workflows" / f"{workflow}.yml", run_id, work / "workflow.yml",
                                         f"https://github.com/{repo}", f"refs/remotes/pull/{int(pr)}/merge")
        actions.prepare(tree, workflow, root / "actions", work / "actions")
        event = work / "event.json"
        event.write_text(json.dumps({
            "action": "synchronize", "number": int(pr),
            "repository": {"full_name": repo, "default_branch": "main", "name": repo.split("/")[1], "owner": {"login": repo.split("/")[0]}},
            "pull_request": {"number": int(pr), "body": body or "", "head": {"sha": head, "ref": f"pr-{int(pr)}"}, "base": {"sha": base, "ref": base_ref}},
        }), encoding="utf-8")
        docker("network", "create", network)
        attempts, order = {}, []
        heavy = workflow in HEAVY
        with open(logs / f"{run_id}.log", "w", encoding="utf-8", buffering=1) as lf:
            def once(only=None):
                """跑一次。回傳 (是否被取消, 是否沒跑完整)。"""
                def emit(kind, job, **kw):
                    if not only or job == only:
                        ev.emit(kind, attempt=len(attempts.get(job, [])) + 1, job=job, **kw)

                log, secs, late, stopped, code = run_act(
                    act_command(tree, work / "workflow.yml", event, image["image_id"], network, heavy, work / "actions", only), empty, timeouts, lf, cancelled, emit)
                for j in log.jobs:
                    if only and j != only:
                        continue
                    a = log.attempt(j, secs[j])
                    if stopped and a["result"] != "success":
                        a["result"] = "cancelled"
                    elif late and a["result"] != "success":   # 逾時會停掉整個 act，其他 job 的失敗也不能算數
                        a["result"] = "infra_error"
                        if j in late:
                            a["failed_step"] = a["failed_step"] or "逾時"
                    if j not in attempts:
                        order.append(j)
                    attempts.setdefault(j, []).append(a)
                # act 只有在 job 失敗時才該以非 0 結束；沒有失敗的 job 卻非 0，代表有 job 沒跑到。
                broken = not log.jobs or bool(late) or (code != 0 and all(x["result"] == "success" for x in log.jobs.values()))
                if broken:
                    res["note"] = f"act 沒有跑完整（結束代碼 {code}）：" + " ".join(log.stray[-3:])[-300:]
                return stopped, broken

            stopped, broken = once()
            if retry and not stopped:
                bad = [j for j in order if attempts[j][-1]["result"] in ("failure", "infra_error")]
                if broken or needed & set(bad):   # 只重跑失敗的 job，會漏掉依賴它而沒跑到的 job
                    stopped, broken = once()
                    bad = []
                for j in bad:
                    n = len(attempts[j])
                    stopped, b = once(j)
                    broken |= b
                    if len(attempts[j]) == n:   # 重跑連 job 都沒出現，不能沿用第一次的結果當成已重試
                        attempts[j].append({"result": "infra_error", "seconds": 0, "failed_step": "重跑沒有執行", "failed_tests": []})
                    if stopped:
                        break
        res["jobs"] = [{"name": j, "attempts": attempts[j]} for j in order]
        res["result"] = parse.combine(res["jobs"])
        if stopped:
            res["result"] = "cancelled"
        elif broken and res["result"] in ("success", "flaky"):
            res["result"] = "infra_error"
    except Exception as e:   # 任何意外都算環境問題，絕不顯示通過
        res.update(result="infra_error", note=parse.clean(f"{type(e).__name__}: {e}")[:400])
    finally:
        try:
            cleanup(run_id, network)
            remove_tree(work)
        except Exception as e:
            res["note"] = f"{res['note'] or ''}（清理失敗：{type(e).__name__}）"
        res["finished_at"] = now()
        save_result(root, res)
        ev.end(res["result"], round((time.monotonic() - began) * 1000))
    return res
