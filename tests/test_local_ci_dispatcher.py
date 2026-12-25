"""自動觸發的單元測試：假的 GitHub API、臨時 git repo 與假的執行程式，不需要 Docker 或網路。"""

import http.server
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "local_ci"))

from gsci import config, dispatcher, events, execute, github, jobs, paths, probe, runner, workspace  # noqa: E402
from gsci.jobs import Jobs  # noqa: E402

A, B, C = "a" * 40, "b" * 40, "c" * 40
WF = {
    "sandbox-tests": 'on:\n  push:\n    branches: [main]\n  pull_request:\n    paths: ["server/**", "desktop/src-tauri/**"]\n',
    "ui-tests": 'on:\n  pull_request:\n    paths:\n      - "desktop/ui-src/**"\n',
    "feature-catalog": "on:\n  pull_request:\n    types: [opened, synchronize, reopened, edited]\n",
}


def pr(n=1, head=A, body="說明", base_ref="main", title="標題"):
    return {"pr": n, "title": title, "body": body, "head": head, "base_ref": base_ref}


class Api:
    def __init__(self):
        self.prs, self.closed, self.error = [], set(), None

    def open_prs(self):
        if self.error:
            raise self.error
        return list(self.prs)

    def is_closed(self, n):
        return n in self.closed


class Mirror:
    files, error = ["desktop/ui-src/x.js"], None

    def fetch(self, n, head, base_ref):
        if self.error:
            raise self.error
        return C, C

    def changed(self, base, head):
        return self.files

    def workflow(self, main, name):
        return WF[name]


@pytest.fixture
def world(tmp_path):
    for d in ("log", "public"):
        (tmp_path / d).mkdir()
    cfg = SimpleNamespace(state_dir=tmp_path, poll_seconds=60, repo="o/n")
    log = dispatcher.Log(tmp_path / "log")
    w = SimpleNamespace(api=Api(), mirror=Mirror(), path=tmp_path, runs=[], gate=threading.Event(), result="success", hold=False)

    def run(cmd, req, cancel):
        w.runs.append(req)
        if req["mode"] == "probe":
            return {"ok": True, "failed": []}
        while w.hold and not w.gate.is_set():
            if cancel.wait(0.01):
                return {"run_id": req["run_id"], "result": "cancelled"}
        return {"run_id": req["run_id"], "result": w.result}

    def fresh():
        w.d = dispatcher.Dispatcher(cfg, Jobs(tmp_path / "q.db", "o/n", log), w.api, w.mirror, log, run)
        return w.d

    w.fresh = fresh
    fresh()
    w.states = lambda: {(r["pr"], r["head"][0], r["workflow"]): r["state"] for r in w.d.jobs.rows("SELECT * FROM jobs")}
    w.log = lambda: [json.loads(x) for f in (tmp_path / "log").iterdir() for x in f.read_text(encoding="utf-8").splitlines()]
    yield w
    w.gate.set()


def on(w, *prs):
    w.api.prs = list(prs)
    w.d.poll()


def ready(w):
    on(w)   # 空的第一輪，之後的 PR 都算新的


def settle(w, limit=5):
    end = time.monotonic() + limit
    while True:
        w.d.tick()
        if not w.d.active and not w.d.jobs.rows("SELECT 1 FROM jobs WHERE state='queued'"):
            return
        assert time.monotonic() < end
        time.sleep(0.01)


# --- paths ---

@pytest.mark.parametrize("patterns,file,hit", [
    (["a/**"], "a/b/c.js", True), (["a/**"], "ab/c.js", False), (["a/*"], "a/b/c", False), (["a/*"], "a/b", True),
    (["**/x.py"], "x.py", True), (["**/x.py"], "p/q/x.py", True), (["**/x.py"], "p/yx.py", False), (["**.js"], "p/a.js", True),
    (["a.json"], "aXjson", False), (["*.jsx?"], "a.js", True), (["*.jsx?"], "a.jsx", True), (["v[12].t"], "v2.t", True),
    (["a/**", "!a/doc/**"], "a/doc/x", False), (["a/**", "!a/doc/**", "a/doc/k"], "a/doc/k", True), (["中文/**"], "中文/檔", True),
])
def test_path_patterns(patterns, file, hit):
    assert paths.matches(patterns, [file]) is hit


@pytest.mark.parametrize("text", [
    'on:\n  pull_request:\n    paths-ignore: ["a"]\n', "on:\n  pull_request:\n    branches: [main]\n", "on: push\n",
    "on:\n  pull_request:\n    types: [labeled]\n", 'on:\n  pull_request:\n    paths: ["!a"]\n', 'on:\n  pull_request:\n    paths: ["a[!b]"]\n',
])
def test_unknown_filters_are_refused(text):
    with pytest.raises(ValueError):
        paths.wanted(text, ["a"])


def test_trigger_without_filter_always_runs():
    for text in ("on: pull_request\n", "on: [push, pull_request]\n", "on:\n  pull_request:\n", WF["feature-catalog"]):
        assert paths.wanted(text, [])


# --- 觸發 ---

def test_first_start_only_records_existing_prs(world):
    on(world, pr(1), pr(2))
    assert world.states() == {}
    on(world, pr(1, B), pr(2))
    assert set(world.states()) == {(1, "b", "ui-tests"), (1, "b", "feature-catalog")}


def test_only_matching_workflows_are_queued(world):
    ready(world)
    on(world, pr())
    assert set(world.states()) == {(1, "a", "ui-tests"), (1, "a", "feature-catalog")}
    on(world, pr())   # 沒有變化就不再排
    assert len(world.states()) == 2


def test_restart_queues_only_latest_commit(world):
    ready(world)
    on(world, pr(head=A))
    settle(world)
    world.fresh()   # 停機期間推了 B 又推了 C
    on(world, pr(head=C))
    assert {k[1] for k in world.states()} == {"a", "c"}


def test_new_commit_cancels_queued_and_running(world):
    ready(world)
    world.hold = True
    on(world, pr(1), pr(2), pr(3), pr(4))
    world.d.tick()   # 輕型只有 2 個名額
    assert sum(s == "running" for s in world.states().values()) == 2
    on(world, pr(1, B), pr(2), pr(3), pr(4))
    world.d.tick()
    for *_, th in list(world.d.active.values())[:1]:
        th.join(5)
    s = world.states()
    assert s[1, "a", "ui-tests"] == s[1, "a", "feature-catalog"] == "cancelled"
    assert s[1, "b", "ui-tests"] in ("queued", "running")


def test_body_edit_reruns_only_catalog(world):
    ready(world)
    on(world, pr())
    settle(world)
    world.runs.clear()
    on(world, pr(body="改過"))
    settle(world)
    assert [(r["workflow"], r["body"]) for r in world.runs] == [("feature-catalog", "改過")]


def test_body_edit_cancels_only_old_catalog(world):
    ready(world)
    on(world, pr())
    on(world, pr(body="改過"))
    rows = world.d.jobs.rows("SELECT workflow, state FROM jobs ORDER BY id")
    assert [tuple(r.values()) for r in rows] == [("ui-tests", "queued"), ("feature-catalog", "cancelled"), ("feature-catalog", "queued")]


def test_title_change_does_nothing(world):
    ready(world)
    on(world, pr())
    settle(world)
    on(world, pr(title="新標題"))
    assert not world.d.jobs.rows("SELECT 1 FROM jobs WHERE state='queued'")


def test_force_push_back(world):
    ready(world)
    on(world, pr(head=A))
    on(world, pr(head=B))
    settle(world)
    assert world.states()[1, "a", "ui-tests"] == "cancelled"
    on(world, pr(head=A))
    assert world.states()[1, "a", "ui-tests"] == "queued"   # 取消過的要重跑
    settle(world)
    on(world, pr(head=B))
    assert world.states()[1, "b", "ui-tests"] == "success"   # 有結果的不重跑


def test_pushed_back_while_still_stopping(world):
    ready(world)
    world.hold = True
    on(world, pr(head=A))
    world.d.tick()
    on(world, pr(head=B))
    on(world, pr(head=A))   # A 還沒停完
    world.d.tick()
    for *_, th in list(world.d.active.values()):
        th.join(5)
    assert world.states()[1, "a", "ui-tests"] == "queued"


def test_closed_pr_is_cancelled_only_when_confirmed(world):
    ready(world)
    on(world, pr())
    on(world)   # 清單沒有它，但查詢單筆仍是開啟
    assert "cancelled" not in world.states().values()
    world.api.closed = {1}
    on(world)
    assert set(world.states().values()) == {"cancelled"}


def test_failed_list_changes_nothing(world):
    ready(world)
    on(world, pr())
    before = world.states()
    world.api.error = RuntimeError("GitHub API 回應 502")
    with pytest.raises(RuntimeError):
        world.d.poll()
    assert world.states() == before


def test_backoff_doubles_up_to_ten_minutes(world, monkeypatch):
    waits = []
    world.api.error = RuntimeError("x")

    def wait(t):
        waits.append(t)
        if len(waits) == 5:
            world.api.error = None
        if len(waits) == 6:
            world.d.stop.set()

    monkeypatch.setattr(world.d, "stop", SimpleNamespace(is_set=lambda: len(waits) >= 6, wait=wait, set=lambda: None))
    world.d.poll_loop()
    assert waits == [120, 240, 480, 600, 600, 60]


def test_one_bad_pr_does_not_block_others_and_is_retried(world):
    ready(world)

    def fetch(n, head, base_ref):
        if n == 1 and world.bad:
            raise RuntimeError("git fetch 失敗")
        return C, C

    world.mirror.fetch, world.bad = fetch, True
    on(world, pr(1), pr(2))
    assert {k[0] for k in world.states()} == {2}
    world.bad = False
    on(world, pr(1), pr(2))
    assert {k[0] for k in world.states()} == {1, 2}


# --- 執行 ---

def test_slots_and_order(world):
    ready(world)
    world.mirror.files, world.hold = ["server/a.py"], True
    on(world, *[pr(n) for n in range(1, 7)])
    world.d.tick()
    run = [(r["workflow"], r["pr"]) for r in world.d.jobs.rows("SELECT * FROM jobs WHERE state='running' ORDER BY seq")]
    assert [n for w, n in run if w == "sandbox-tests"] == [1, 2, 3]
    assert [n for w, n in run if w == "feature-catalog"] == [1, 2]


@pytest.mark.parametrize("out", [{"run_id": "別人", "result": "success"}, {"result": "success"}, {"run_id": None, "result": "看不懂"}, {"run_id": None, "result": []}, [], None])
def test_unreadable_answer_is_never_a_pass(world, out):
    ready(world)
    on(world, pr())
    world.d.run = lambda cmd, req, cancel: {**out, "run_id": req["run_id"]} if out and "run_id" in out and out["run_id"] is None else out
    settle(world)
    assert set(world.states().values()) == {"infra_error"}


def test_cancelled_without_a_request_is_not_accepted(world):
    ready(world)
    on(world, pr())
    world.result = "cancelled"
    settle(world)
    assert set(world.states().values()) == {"infra_error"}


def test_interrupted_run_is_requeued_once(world):
    ready(world)
    on(world, pr())
    for want in ("queued", "infra_error"):
        while world.d.jobs.claim(False, runner.new_run_id):
            pass
        world.fresh().jobs.recover()
        assert set(world.states().values()) == {want}


def test_cancelled_run_is_not_requeued_after_restart(world):
    ready(world)
    on(world, pr())
    world.d.jobs.claim(False, runner.new_run_id)
    world.d.jobs.supersede(1, B)
    world.fresh().jobs.recover()
    assert set(world.states().values()) == {"cancelled"}


def test_service_stop_keeps_runs_for_next_start(world):
    ready(world)
    world.hold, world.api.prs = True, [pr()]
    t = threading.Thread(target=world.d.main)
    t.start()
    while len(world.runs) < 3 and t.is_alive():
        time.sleep(0.02)
    world.d.stop.set()
    t.join(10)
    assert not t.is_alive() and not any(a[2].is_alive() for a in world.d.active.values())
    assert set(world.states().values()) == {"running"}
    world.fresh().jobs.recover()
    assert set(world.states().values()) == {"queued"}


@pytest.mark.parametrize("answer", [{"ok": False, "failed": ["記憶體上限"]}, {"failed": []}, None])
def test_failed_probe_takes_no_work(world, answer):
    ready(world)
    on(world, pr())
    world.d.run = lambda cmd, req, cancel: answer
    assert world.d.main() == 1
    assert set(world.states().values()) == {"queued"}
    assert any(e["event"] == "probe.error" for e in world.log())


def test_push_back_after_failed_fetch(world):
    ready(world)
    on(world, pr(head=A))
    world.mirror.error = RuntimeError("git fetch 失敗")
    on(world, pr(head=B))
    assert world.states()[1, "a", "ui-tests"] == "cancelled"
    world.mirror.error = None
    on(world, pr(head=A))
    assert set(world.states().values()) == {"queued"}


def test_pushed_back_run_uses_the_new_base(world):
    ready(world)
    world.hold = True
    on(world, pr(head=A))
    world.d.tick()
    on(world, pr(head=B))
    world.mirror.fetch = lambda *a: (B, B)
    on(world, pr(head=A, base_ref="新分支"))
    world.d.tick()
    for *_, th in list(world.d.active.values()):
        th.join(5)
    r, = world.d.jobs.rows("SELECT * FROM jobs WHERE head=? AND workflow='ui-tests'", A)
    assert (r["state"], r["base"], r["base_ref"], r["main"]) == ("queued", B, "新分支", B)


def test_locked_database_does_not_block_the_service_forever(world):
    import sqlite3

    ready(world)
    world.d.jobs.db.execute("PRAGMA busy_timeout=50")
    other = sqlite3.connect(world.path / "q.db", isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    with pytest.raises(sqlite3.OperationalError):
        world.d.jobs.close(1)
    other.execute("ROLLBACK")
    other.close()
    t = threading.Thread(target=world.d.jobs.close, args=(1,), daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive()


def test_old_queue_waits_for_the_first_poll(world):
    ready(world)
    on(world, pr(head=A))
    world.fresh()
    world.d.tick()
    assert not world.runs
    on(world, pr(head=B))
    settle(world)
    assert {r["head"] for r in world.runs} == {B}


def test_log_failure_does_not_strand_the_job(world, capsys):
    ready(world)
    on(world, pr())
    world.d.log.folder = world.path / "不存在"
    world.d.run = lambda *a: 1 / 0
    settle(world)
    assert set(world.states().values()) == {"infra_error"}


def test_result_that_cannot_be_saved_stops_the_service(world):
    ready(world)
    on(world, pr())
    world.d.jobs.finish = lambda *a: 1 / 0
    with pytest.raises(RuntimeError):
        world.d.main()


def test_export_continues_during_probe(world, monkeypatch):
    ready(world)
    monkeypatch.setattr(dispatcher, "EXPORT_EVERY", 0)
    count, real = [], world.d.jobs.export
    world.d.jobs.export = lambda f: count.append(1) or real(f)
    world.d.run = lambda *a: time.sleep(1.6) or {"ok": False, "failed": ["x"]}
    assert world.d.main() == 1
    assert len(count) >= 3


def test_only_stale_ref_locks_are_removed(origin):
    import os

    r, commit, base, m = origin
    m.fetch(7, base, "main")
    old, new = m.path / "refs" / "gsci" / "main.lock", m.path / "refs" / "gsci" / "other.lock"
    old.touch()
    new.touch()
    with pytest.raises(RuntimeError):
        m.fetch(7, commit("a", "1"), "main")
    os.utime(old, (1, 1))
    m.fetch(7, base, "main")
    assert not old.exists() and new.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="需要 flock")
def test_sweep_removes_only_dead_runs(tmp_path, monkeypatch):
    dead, live = "20261225-010203-7-ui-tests-ab12", "20261225-010203-8-ui-tests-ab12"
    info = lambda rid: {**runner.new_result(run_id=rid, repo="o/n", pr=7, head=A, base=B, workflow="ui-tests", trigger="poll", image={}), "result": "infra_error"}  # noqa: E731
    cleaned = []
    monkeypatch.setattr(runner, "cleanup", lambda run_id, network: cleaned.append((run_id, network)))
    (tmp_path / "live").mkdir()
    ev = runner.event_file(tmp_path, dead)
    ev.parent.mkdir(parents=True)
    ev.write_bytes(b'{"kind": "beat"}\n' + b"\0" * 500)   # 斷電後的樣子
    (tmp_path / "live" / dead).write_text(json.dumps(info(dead)), encoding="utf-8")
    broken = "20261225-010203-6-ui-tests-ab12"
    (tmp_path / "live" / broken).write_text('{"run', encoding="utf-8")   # 登記到一半斷電
    finished = "20261225-010203-5-ui-tests-ab12"
    (tmp_path / "live" / finished).write_text(json.dumps(info(finished)), encoding="utf-8")
    runner.save_result(tmp_path, {**info(finished), "result": "success"})
    empty = "20261225-010203-4-ui-tests-ab12"
    (tmp_path / "live" / empty).write_text(json.dumps(info(empty)), encoding="utf-8")
    runner.result_file(tmp_path, empty).touch()
    (tmp_path / "work" / dead).mkdir(parents=True)
    with execute.alive(tmp_path, info(live)):
        with execute.alive(tmp_path, info("20261225-010203-9-ui-tests-ab12")):
            pass
        assert sorted(cleaned) == [(x, f"gsci-{x}") for x in (empty, finished, broken, dead)] and not (tmp_path / "work" / dead).exists()
        assert [f.name for f in (tmp_path / "live").iterdir()] == [live]
    assert not list((tmp_path / "live").iterdir())
    read = lambda rid: json.loads(runner.result_file(tmp_path, rid).read_text(encoding="utf-8"))  # noqa: E731
    assert read(dead)["result"] == "infra_error" and "中斷" in read(dead)["note"] and read(dead)["finished_at"]
    assert [json.loads(x)["kind"] for x in ev.read_text(encoding="utf-8").splitlines()] == ["beat", "run.end"]
    assert read(empty)["result"] == "infra_error"   # 斷電留下的空結果檔要補
    assert read(finished)["result"] == "success"   # 已有結果的不覆寫
    assert not runner.result_file(tmp_path, live).exists() and not runner.result_file(tmp_path, broken).exists()


def test_expire_keeps_recent_and_live(tmp_path):
    import os
    from datetime import datetime, timedelta

    day = lambda n, f="%Y%m%d": f"{datetime.now() - timedelta(days=n):{f}}"  # noqa: E731
    keep = [f"logs/{day(13)}", f"events/{day(29)}", f"results/{day(89, '%Y-%m-%d')}", "logs/別的", "work/新的", "work/執行中"]
    drop = [f"logs/{day(15)}", f"events/{day(31)}", f"results/{day(91, '%Y-%m-%d')}", "work/殘留"]
    for d in keep + drop:
        (tmp_path / d).mkdir(parents=True)
    for d in ("work/執行中", "work/殘留"):
        os.utime(tmp_path / d, (1, 1))
    (tmp_path / "live").mkdir()
    (tmp_path / "live" / "執行中").touch()
    execute.expire(tmp_path)
    assert all((tmp_path / d).exists() for d in keep) and not any((tmp_path / d).exists() for d in drop)


def test_prune_never_touches_the_tool_cache(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(runner, "docker", lambda *a, **k: calls.append(a) or ("act-toolcache act-舊的 別人的" if a[:2] == ("volume", "ls") else ""))
    execute.prune(tmp_path)
    assert [a[2] for a in calls if a[:2] == ("volume", "rm")] == ["act-舊的"]
    assert ("image", "prune", "-f") in calls   # 不帶 -a，否則測試映像會被刪掉
    (tmp_path / "work" / "x").mkdir(parents=True)
    calls.clear()
    execute.prune(tmp_path)
    assert not [a for a in calls if a[0] == "volume"]


# --- 暫停與磁碟 ---

def ctl(world, cmd):
    (world.path / "private").mkdir(exist_ok=True)
    return dispatcher.control(SimpleNamespace(state_dir=world.path, repo="o/n"), cmd)


def test_pause_holds_new_work_and_survives_restart(world):
    ready(world)
    world.d.jobs.switch("pause")
    on(world, pr())
    world.d.tick()
    assert set(world.states().values()) == {"queued"} and not world.runs
    world.fresh()
    on(world, pr())
    world.d.tick()
    assert not world.runs
    f = world.path / "public" / "queue.json"
    world.d.jobs.export(f)
    assert json.loads(f.read_text(encoding="utf-8"))["paused"] is True
    world.d.jobs.switch("resume")
    settle(world)
    assert set(world.states().values()) == {"success"}


def test_pause_lets_running_work_finish(world):
    ready(world)
    world.hold = True
    on(world, pr(1), pr(2))
    world.d.tick()
    world.d.jobs.switch("pause")
    world.gate.set()
    for *_, th in list(world.d.active.values()):
        th.join(5)
    world.d.tick()
    assert sorted(world.states().values()) == ["queued", "queued", "success", "success"]


def test_control_commands(world):
    assert ctl(world, "status")["paused"] is False
    assert ctl(world, "pause")["paused"] is True and ctl(world, "pause")["paused"] is True
    s = ctl(world, "resume")
    assert s["paused"] is False and set(s) == {"paused", "hold", "queued", "running", "recent", "disk_free_percent"}
    assert [e["event"] for e in world.log() if e["event"].startswith("pause")] == ["pause.on", "pause.off"]


def test_rebuild_hold_does_not_cancel_a_manual_pause(world):
    assert ctl(world, "hold")["paused"] is True
    ctl(world, "pause")
    s = ctl(world, "release")
    assert (s["paused"], s["hold"]) == (True, False)
    ctl(world, "hold")
    assert ctl(world, "resume")["paused"] is False   # 重建失敗後人工恢復，兩個都解除


def test_running_service_notices_pause_from_another_process(world, monkeypatch):
    import sqlite3

    ready(world)
    monkeypatch.setattr(world.d, "check_disk", lambda: None)
    t = threading.Thread(target=world.d.main)
    t.start()
    db = sqlite3.connect(world.path / "q.db")
    db.execute("INSERT INTO meta VALUES('paused','1')")
    db.commit()
    db.close()
    f, end, ok = world.path / "public" / "queue.json", time.monotonic() + 8, False
    while not ok and time.monotonic() < end:
        time.sleep(0.1)
        try:
            ok = json.loads(f.read_text(encoding="utf-8"))["paused"]
        except (OSError, ValueError):
            pass
    world.d.stop.set()
    t.join(10)
    assert ok


def test_low_disk_cleans_and_blocks_until_there_is_room(world, monkeypatch):
    ready(world)
    on(world, pr())
    world.d.mirror.path = world.path / "沒有"
    free = SimpleNamespace(total=100, free=9)
    monkeypatch.setattr(dispatcher.shutil, "disk_usage", lambda p: free)
    done = []
    world.d.run = lambda cmd, req, cancel: done.append(req["mode"]) or {"failed": [], "run_id": req.get("run_id"), "result": "success"}
    world.d.check_disk()
    world.d.cleaner.join(5)
    world.d.tick()
    assert done == ["clean"] and set(world.states().values()) == {"queued"}
    world.d.check_disk()
    world.d.cleaner.join(5)
    assert done == ["clean"]   # 10 分鐘內不重複清
    free.free = 10
    world.d.check_disk()
    settle(world)
    assert set(world.states().values()) == {"success"}
    assert [e["event"] for e in world.log() if e["event"].startswith(("disk", "clean"))] == ["disk.low", "clean.ok"]


def test_clean_failure_is_only_recorded(world):
    old = world.path / "log" / "events-20200101.jsonl"
    old.touch()
    world.d.run = lambda *a: {"failed": ["容器與快取：RuntimeError"]}
    world.d.clean()
    assert world.log()[-1]["event"] == "clean.error" and not old.exists()


# --- 匯出與紀錄 ---

def test_queue_export(world):
    ready(world)
    world.hold = True
    on(world, pr(1), pr(2))
    world.d.tick()
    f = world.path / "public" / "queue.json"
    world.d.jobs.export(f)
    q = json.loads(f.read_text(encoding="utf-8"))
    assert q["schema"] == "local-ci-queue/1" and q["paused"] is False and q["updated_at"]
    assert [set(i) for i in q["items"]] == [{"repo", "pr", "title", "head_sha", "workflow", "state", "queued_at", "run_id", "report"}] * 4
    assert [i["state"] for i in q["items"]] == ["running", "running", "queued", "queued"]
    assert {i["run_id"] for i in q["items"][:2]} == {r["run_id"] for r in world.runs}
    world.gate.set()
    settle(world)
    world.d.jobs.export(f)
    assert json.loads(f.read_text(encoding="utf-8"))["items"] == []


def test_export_continues_while_github_hangs(world, monkeypatch):
    ready(world)
    monkeypatch.setattr(dispatcher, "EXPORT_EVERY", 0)
    release = threading.Event()
    world.api.open_prs = lambda: release.wait(20) and []
    t = threading.Thread(target=world.d.main)
    t.start()
    f, seen = world.path / "public" / "queue.json", set()
    end = time.monotonic() + 8
    while len(seen) < 3 and time.monotonic() < end:
        try:
            seen.add(json.loads(f.read_text(encoding="utf-8"))["updated_at"])
        except (OSError, ValueError):
            pass
        time.sleep(0.1)
    world.d.stop.set()
    release.set()
    t.join(10)
    assert len(seen) >= 3


def test_log_has_no_body(world):
    ready(world)
    on(world, pr(body="私密說明"))
    settle(world)
    events = world.log()
    assert {"poll.ok", "queue.add", "run.start", "run.end"} <= {e["event"] for e in events}
    assert "私密說明" not in json.dumps(events, ensure_ascii=False)
    assert not world.d.jobs.rows("SELECT 1 FROM jobs WHERE body LIKE '%私密%'")   # 跑完就清掉


# --- 啟動執行程式 ---

CHILD = "import json,sys\nr=json.loads(sys.stdin.readline())\n"


def child(code):
    return [sys.executable, "-c", CHILD + code]


def test_launch_returns_answer_and_passes_large_body():
    out = dispatcher.launch(child("print(json.dumps({'n': len(r['body'])}))"), {"body": "字" * 200000}, threading.Event())
    assert out == {"n": 200000}


def test_launch_cancel_closes_stdin():
    cancel = threading.Event()
    threading.Timer(0.5, cancel.set).start()
    out = dispatcher.launch(child("rest=sys.stdin.read()\nprint(json.dumps({'result':'cancelled','rest':rest}))"), {}, cancel)
    assert out == {"result": "cancelled", "rest": ""}


@pytest.mark.parametrize("code", ["sys.exit(1)", "print('不是 JSON')", "pass"])
def test_launch_refuses_broken_answers(code):
    with pytest.raises((RuntimeError, ValueError)):
        dispatcher.launch(child(code), {}, threading.Event())


# --- GitHub API ---

@pytest.fixture
def server():
    s = SimpleNamespace(pages={}, seen=[], status={})

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            s.seen.append((self.path, self.headers.get("Authorization")))
            code = s.status.get(self.path, 200)
            self.send_response(code)
            if code == 302:
                self.send_header("Location", "/elsewhere")
            self.end_headers()
            self.wfile.write(json.dumps(s.pages.get(self.path, [])).encode())

        def log_message(self, *a):
            pass

    h = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=h.serve_forever, daemon=True).start()
    s.api = github.Api(SimpleNamespace(api_url=f"http://127.0.0.1:{h.server_port}", repo="o/n"), "TOKEN-VALUE")
    s.page = lambda n: f"/repos/o/n/pulls?state=open&sort=created&direction=asc&per_page=100&page={n}"
    yield s
    h.shutdown()
    h.server_close()


def raw(n, repo="o/n", **kw):
    return {"number": n, "title": "t", "body": None, "draft": False, "head": {"sha": A, "repo": repo and {"full_name": repo}}, "base": {"ref": "main", "sha": B}, **kw}


def test_list_reads_every_page_and_skips_forks(server):
    server.pages = {server.page(1): [raw(n) for n in range(1, 101)], server.page(2): [raw(101, draft=True), raw(102, "x/n"), raw(103, None)]}
    got = server.api.open_prs()
    assert [p["pr"] for p in got] == list(range(1, 102))
    assert got[0] == {"pr": 1, "title": "t", "body": "", "head": A, "base_ref": "main"}


def test_failed_page_fails_the_whole_list(server):
    server.pages = {server.page(1): [raw(n) for n in range(1, 101)]}
    server.status = {server.page(2): 502}
    with pytest.raises(RuntimeError, match="502"):
        server.api.open_prs()


@pytest.mark.parametrize("bad", [{"head": {}}, {"number": None}, {"base": {"ref": "a:b"}}, {"head": {"sha": "zz", "repo": {"full_name": "o/n"}}}])
def test_malformed_list_is_refused(server, bad):
    server.pages = {server.page(1): [{**raw(1), **bad}]}
    with pytest.raises(RuntimeError):
        server.api.open_prs()


def test_token_never_follows_a_redirect_or_shows_in_errors(server):
    server.status = {server.page(1): 302}
    with pytest.raises(RuntimeError) as e:
        server.api.open_prs()
    assert len(server.seen) == 1 and "TOKEN-VALUE" not in repr(e.value)


# --- 鏡像 ---

def g(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          capture_output=True, text=True, encoding="utf-8", check=True).stdout.strip()


@pytest.fixture
def origin(tmp_path):
    r = tmp_path / "origin"
    r.mkdir()
    g(r, "init", "-q", "-b", "main")
    (r / ".github" / "workflows").mkdir(parents=True)

    def commit(path, text):
        (r / path).parent.mkdir(parents=True, exist_ok=True)
        (r / path).write_text(text, encoding="utf-8")
        g(r, "add", "-A")
        g(r, "commit", "-q", "-m", path)
        return g(r, "rev-parse", "HEAD")

    for n, t in WF.items():
        base = commit(f".github/workflows/{n}.yml", f"name: {n}\n{t}jobs: {{}}\n")
    (tmp_path / "state").mkdir()
    cfg = SimpleNamespace(state_dir=tmp_path / "state", default_branch="main", git_url=str(r), repo="o/n")
    return r, commit, base, github.Mirror(cfg, "TOKEN-VALUE")


def test_mirror_uses_tip_of_target_branch(origin):
    r, commit, base, m = origin
    g(r, "checkout", "-q", "-b", "pr")
    head = commit("desktop/ui-src/x.js", "1")
    g(r, "checkout", "-q", "main")
    tip = commit("server/other.py", "1")   # PR 開好後 main 又前進
    assert m.fetch(7, head, "main") == (tip, tip)
    assert m.changed(tip, head) == ["desktop/ui-src/x.js"]
    assert paths.wanted(m.workflow(tip, "ui-tests"), m.changed(tip, head))


def test_fetch_error_hides_the_token(origin, monkeypatch):
    *_, m = origin
    r = subprocess.CompletedProcess([], 128, b"", b"fatal: TOKEN-VALUE")
    calls = []
    monkeypatch.setattr(github.subprocess, "run", lambda *a, **k: calls.append((a, k)) or r)
    with pytest.raises(RuntimeError) as e:
        m.fetch(7, A, "main")
    assert "TOKEN-VALUE" not in str(e.value) and "TOKEN-VALUE" not in str(calls[0][0])


def test_remote_token_goes_only_through_environment(tmp_path):
    m = github.Mirror(SimpleNamespace(state_dir=tmp_path, default_branch="main", git_url="https://git.example.invalid", repo="o/n"), "TOKEN-VALUE")
    assert m.auth["GIT_CONFIG_KEY_0"] == "http.https://git.example.invalid/o/n.git.extraHeader"
    secret = m.auth["GIT_CONFIG_VALUE_0"].split()[-1]
    assert m.hide(f"x {secret} TOKEN-VALUE") == "x **** ****"
    for f in m.path.rglob("*"):
        assert not f.is_file() or b"TOKEN-VALUE" not in f.read_bytes()


def test_stacked_pr_on_branch_that_touches_ci_needs_a_human(origin, tmp_path, monkeypatch):
    r, commit, main, _ = origin
    g(r, "checkout", "-q", "-b", "lower")
    base = commit(".github/workflows/ui-tests.yml", "name: x\non: pull_request\njobs: {}\n")
    g(r, "checkout", "-q", "-b", "upper")
    head = commit("desktop/ui-src/x.js", "1")
    monkeypatch.setattr(runner, "docker", lambda *a, **k: "")
    kw = {"mirror": r, "root": tmp_path / "ci", "image": {"image_id": "x"}, "repo": "o/n", "pr": 7, "head": head, "base": base, "workflow": "ui-tests"}
    assert runner.run_workflow(**kw, trigger="poll", main=main)["result"] == "needs_human"
    assert runner.run_workflow(**kw, trigger="poll", main=main, allow_ci=True)["result"] == "needs_human"   # 自動觸發不能放行


def test_target_branch_name_reaches_the_event(origin, tmp_path, monkeypatch):
    r, commit, base, _ = origin
    g(r, "checkout", "-q", "-b", "pr")
    head, seen = commit("a.txt", "1"), {}
    monkeypatch.setattr(runner, "docker", lambda *a, **k: "")
    monkeypatch.setattr(runner, "check_environment", lambda image: None)

    def stop(tree, workflow, cache, dest):
        raise RuntimeError("到此為止")

    monkeypatch.setattr(runner.actions, "prepare", lambda *a: None)
    monkeypatch.setattr(runner, "act_command", lambda tree, wf, event, *a: seen.update(json.loads(event.read_text(encoding="utf-8"))) or stop(*[None] * 4))
    runner.run_workflow(mirror=r, root=tmp_path / "ci", image={"image_id": "x"}, repo="o/n", pr=7, head=head, base=base, workflow="feature-catalog", base_ref="feat/下層")
    assert seen["pull_request"]["base"] == {"sha": base, "ref": "feat/下層"}


# --- 執行程式與設定 ---

def request_(**kw):
    return {"mode": "run", "run_id": f"20261225-010203-7-ui-tests-ab12", "pr": 7, "head": A, "base": B, "base_ref": "main", "main": C,
            "workflow": "ui-tests", "body": "", "queued_at": "2026-12-25T00:00:00+00:00", **kw}


def test_execute_accepts_what_the_dispatcher_sends():
    execute.check(request_())
    assert set(request_()) == {"mode", *dispatcher.FIELDS}
    assert runner.RUN_ID.fullmatch(runner.new_run_id(7, "feature-catalog"))


@pytest.mark.parametrize("bad", [
    {"allow_ci": True}, {"pr": True}, {"pr": "7"}, {"head": "HEAD"}, {"workflow": "../x"}, {"run_id": "../../x"}, {"base_ref": "a b"},
    {"run_id": "20261225-010203-8-ui-tests-ab12"}, {"run_id": "20261225-010203-7-sandbox-tests-ab12"}, {"queued_at": "昨天"}, {"body": None},
])
def test_execute_refuses_anything_else(bad):
    with pytest.raises(ValueError):
        execute.check(request_(**bad))


def test_config(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('repo = "o/n"\nblocked_targets = ["192.0.2.1:80"]\n', encoding="utf-8")
    assert config.load(f).api_url == "https://api.github.com"
    for bad in ('api_url = "http://example.invalid"', 'git_url = "http://example.invalid"', "allow_ci = true", 'api_url = "http://localhost.example.invalid"'):
        f.write_text(f'repo = "o/n"\n{bad}\n', encoding="utf-8")
        with pytest.raises(ValueError):
            config.load(f)


# --- 啟動探測 ---

def test_probe_needs_blocked_targets():
    assert probe.run(SimpleNamespace(blocked_targets=[]), {}, None)


def test_probe_workflow_is_valid_and_checks_each_limit():
    import yaml

    for heavy, cpu, mem in ((True, "400000 100000", 7 << 30), (False, "100000 100000", 2 << 30)):
        text, n = probe.workflow("p", heavy, ["192.0.2.1:80", "192.0.2.2:81"])
        steps = yaml.safe_load(text)["jobs"]["probe"]["steps"]
        assert len(steps) == n == len(probe.STEPS) + 3
        s = json.dumps(steps)
        assert cpu in s and str(mem) in s and "192.0.2.2/81" in s and "$0" not in s and "@" not in s
        assert not any("192.0.2" in x["name"] for x in steps)   # 名稱會進 log


def test_probe_reports_the_failed_step(tmp_path, monkeypatch):
    from gsci import parse

    monkeypatch.setattr(runner, "docker", lambda *a, **k: "")
    script = []

    def run_act(cmd, cwd, timeouts, lf, cancelled, emit=None):
        log = parse.ActLog()
        for e in script:
            log.feed(json.dumps({"jobID": "probe", **e}))
        return log, {}, [], False, 0

    monkeypatch.setattr(runner, "run_act", run_act)
    cfg = SimpleNamespace(root=tmp_path, blocked_targets=["192.0.2.1:80"])
    go = lambda: probe.container(cfg, {"image_id": "x"}, True, lambda: False)  # noqa: E731
    assert go() == ["重型容器：沒有跑完"]
    script += [{"step": "記憶體上限", "stepResult": "failure"}, {"jobResult": "failure"}]
    assert go() == ["重型容器：記憶體上限"]
    script[:] = [{"jobResult": "success"}]
    assert go() == []
    assert list((tmp_path / "work").iterdir()) == []


@pytest.mark.skipif(sys.platform == "win32", reason="需要 flock")
def test_sweep_frees_space_first_and_survives_full_disk_and_races(tmp_path, monkeypatch):
    rid = "20261225-010203-7-ui-tests-ab12"
    (tmp_path / "live").mkdir()
    (tmp_path / "work" / rid).mkdir(parents=True)
    (tmp_path / "live" / rid).write_text(json.dumps({"run_id": rid}), encoding="utf-8")
    monkeypatch.setattr(runner, "cleanup", lambda *a: None)
    real = runner.save_result

    def full(root, res):
        assert not (tmp_path / "work" / rid).exists()
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(runner, "save_result", full)
    execute.sweep(tmp_path)
    assert (tmp_path / "live" / rid).exists()   # 留著下次再補
    monkeypatch.setattr(runner, "save_result", real)
    ghost = tmp_path / "live" / "剛結束"
    monkeypatch.setattr(type(tmp_path), "iterdir", lambda p, orig=type(tmp_path).iterdir: [ghost, *orig(p)] if p.name == "live" else orig(p))
    execute.sweep(tmp_path)
    assert runner.result_file(tmp_path, rid).exists() and not (tmp_path / "live" / rid).exists()


@pytest.mark.parametrize("raw,kept", [(b"a\nb\n", b"a\nb\n"), (b"a\nb", b"a\n"), (b"a\nb\0\0", b"a\n"), (b"\0\0", b""), (b"", b"")])
def test_mend_cuts_torn_tail(tmp_path, raw, kept):
    f = tmp_path / "x.jsonl"
    f.write_bytes(raw)
    events.mend(f)
    assert f.read_bytes() == kept
    events.mend(tmp_path / "沒有")


@pytest.mark.skipif(sys.platform == "win32", reason="需要 flock")
def test_build_cleans_before_opening_the_queue_when_disk_is_full(tmp_path, monkeypatch):
    for d in ("log", "private"):
        (tmp_path / d).mkdir()
    token = tmp_path / "token"
    token.write_text("x", encoding="ascii")
    token.chmod(0o600)
    seen = []
    monkeypatch.setattr(dispatcher, "low_disk", lambda p: True)
    monkeypatch.setattr(dispatcher, "launch", lambda cmd, req, c: seen.append((cmd == dispatcher.EXEC, req, (tmp_path / "private" / "queue.db").exists())))
    monkeypatch.setattr(dispatcher.github, "Api", lambda *a: None)
    monkeypatch.setattr(dispatcher.github, "Mirror", lambda *a: None)
    dispatcher.build(SimpleNamespace(state_dir=tmp_path, token_file=token, repo="o/n"))
    assert seen == [(True, {"mode": "clean"}, False)]
