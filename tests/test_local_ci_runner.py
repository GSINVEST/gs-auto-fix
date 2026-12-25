"""local_ci/gsci 的單元測試：用假的 act 輸出與臨時 git repo，不需要 Docker。"""

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "local_ci"))

from gsci import parse, runner, workspace  # noqa: E402


def ev(job, msg="", **kw):
    return json.dumps({"jobID": job, "msg": msg, **kw})


def attempt(*lines, job="desktop"):
    log = parse.ActLog()
    for line in lines:
        log.feed(line)
    return log.attempt(job, 12.4)


# --- 失敗測試名稱（格式和實際紀錄相同）---

@pytest.mark.parametrize("line,name", [
    ("test b::tests::cache_rules ... FAILED", "b::tests::cache_rules"),
    ("✖ A1：標題顯示正確 (1.343076ms)", "A1：標題顯示正確"),
    ("  ✖ 巢狀測試 (12ms)", "巢狀測試"),
    ("FAILED tests/test_a.py::test_x - AssertionError: 沒起來", "tests/test_a.py::test_x"),
    ("FAIL: test_body (test_catalog.T.test_body)", "test_body (test_catalog.T.test_body)"),
    ("::error title=gateway 測試::test_sample 逾時（不在已知失敗清單內）", "test_sample"),
])
def test_failed_test_names(line, name):
    assert parse.failed_tests([line]) == [name]


@pytest.mark.parametrize("line", [
    "test a::tests::shows_error_message ... ok",
    "✔ 名稱裡有 FAIL 字樣 (1.46ms)",
    "✖ failing tests:",
    "test result: FAILED. 774 passed; 4 failed; 19 ignored",
])
def test_not_a_failed_test(line):
    assert parse.failed_tests([line]) == []


# --- 分類（R7）---

def test_success():
    assert attempt(ev("desktop", jobResult="success"))["result"] == "success"


def test_failure_keeps_step_and_tests():
    a = attempt(ev("desktop", "test a::b ... FAILED", raw_output=True, step="cargo test"),
                ev("desktop", stepResult="failure", step="cargo test"), ev("desktop", jobResult="failure"))
    assert (a["result"], a["failed_step"], a["failed_tests"], a["seconds"]) == ("failure", "cargo test", ["a::b"], 12)


def test_job_without_result_is_never_a_pass():
    assert attempt(ev("desktop", "running", raw_output=True, step="x"))["result"] == "infra_error"


def test_network_error_in_install_step_is_infra():
    a = attempt(ev("d", "npm error code EAI_AGAIN", raw_output=True, step="安裝桌面相依"),
                ev("d", stepResult="failure", step="安裝桌面相依"), ev("d", jobResult="failure"), job="d")
    assert a["result"] == "infra_error"


def test_network_words_printed_by_a_test_are_still_a_failure():
    a = attempt(ev("d", "Connection timed out", raw_output=True, step="cargo test"),
                ev("d", stepResult="failure", step="cargo test"), ev("d", jobResult="failure"), job="d")
    assert a["result"] == "failure"


def test_known_failed_test_wins_over_kill_words():
    a = attempt(ev("d", "test a ... FAILED", raw_output=True, step="t"), ev("d", "expected exit code 137", raw_output=True, step="t"),
                ev("d", stepResult="failure", step="t"), ev("d", jobResult="failure"), job="d")
    assert a["result"] == "failure"


def test_failure_to_start_container_is_infra():
    a = attempt(ev("d", stepResult="failure", step="Set up job"), ev("d", jobResult="failure"), job="d")
    assert a["result"] == "infra_error"


def test_act_error_without_failed_step_is_infra():
    a = attempt(ev("d", "remote not found"), ev("d", jobResult="failure"), job="d")
    assert a["result"] == "infra_error"


def test_killed_process_is_infra():
    a = attempt(ev("d", "error: process didn't exit successfully (signal: 9, SIGKILL: kill)", raw_output=True, step="cargo test"),
                ev("d", stepResult="failure", step="cargo test"), ev("d", jobResult="failure"), job="d")
    assert a["result"] == "infra_error"


def job(*results):
    return {"name": "j", "attempts": [{"result": r} for r in results]}


@pytest.mark.parametrize("jobs,expected", [
    ([], "infra_error"),
    ([job("success"), job("success")], "success"),
    ([job("success"), job("failure", "success")], "flaky"),
    ([job("infra_error", "success")], "success"),
    ([job("failure", "failure"), job("infra_error", "infra_error")], "failure"),
    ([job("failure", "infra_error")], "infra_error"),
    ([job("success"), job("skipped")], "infra_error"),
    ([job()], "infra_error"),
    ([job("failure", "failure"), job("cancelled")], "cancelled"),
])
def test_combine(jobs, expected):
    assert parse.combine(jobs) == expected


def test_non_json_output_is_kept_but_never_counts_as_a_job():
    log = parse.ActLog()
    assert log.feed("Error: unknown flag\n") == (None, "Error: unknown flag")
    assert log.feed('"text"')[0] is None and log.feed("null")[0] is None
    assert log.jobs == {} and parse.combine([]) == "infra_error"


def test_multi_line_private_key_is_masked_until_its_end():
    log, out = parse.ActLog(), []
    kind = "PRIVATE KEY-----"
    for line in ("before", "-----BEGIN RSA " + kind, "QUJD", "REVG", "-----END RSA " + kind, "after"):
        out.append(log.feed(ev("a", line, raw_output=True, step="s"))[1])
        assert log.feed(ev("b", "other job", raw_output=True, step="s"))[1] == "other job"
    assert out == ["before", "****", "****", "****", "****", "after"]
    assert parse.clean("x -----BEGIN " + kind + "\\nQUJD\\n-----END " + kind + " y") == "x **** y"


def test_secrets_and_colours_are_removed():
    out = parse.clean("\x1b[31mtoken ghp_" + "a" * 36 + "\x1b[0m\n")
    assert out == "token ****"


# --- 重建合併 commit（R3）---

def g(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                           "-c", "core.autocrlf=false", *args], check=True, capture_output=True, text=True, encoding="utf-8").stdout.strip()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "src"
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)

    def commit(name, text, msg):
        p = r / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        g(r, "add", "-A")
        g(r, "commit", "-qm", msg)
        return g(r, "rev-parse", "HEAD")

    root = commit("a.txt", "1\n", "root")
    g(r, "checkout", "-q", "-b", "pr")
    head = commit("desktop/中文.js", "x\n", "head")
    g(r, "checkout", "-q", "main")
    base = commit("b.txt", "2\n", "base")
    return r, commit, root, base, head


def test_merge_commit_has_base_as_first_parent(repo, tmp_path):
    r, _, _, base, head = repo
    m = workspace.merge_commit(r, base, head, 7)
    assert g(r, "rev-parse", f"{m}^1", f"{m}^2").split() == [base, head]
    dest = tmp_path / "out"
    workspace.checkout(r, m, dest, 7, "run-1")
    assert (dest / "b.txt").exists() and (dest / "desktop" / "中文.js").exists()
    assert g(dest, "rev-parse", "HEAD^1") == base
    assert not (dest / ".git" / "objects" / "info" / "alternates").exists()
    assert g(r, "for-each-ref", "refs/gsci") == ""


def test_conflict_is_reported(repo):
    r, commit, root, _, _ = repo
    base = commit("a.txt", "main\n", "main edit")
    g(r, "checkout", "-q", "-b", "other", root)
    head = commit("a.txt", "pr\n", "pr edit")
    with pytest.raises(workspace.Conflict):
        workspace.merge_commit(r, base, head, 1)


def test_changed_files_ignore_what_main_changed(repo):
    r, _, _, base, head = repo
    assert workspace.changed_files(r, base, head) == ["desktop/中文.js"]


@pytest.mark.parametrize("files,expected", [
    ([".github/workflows/sandbox-tests.yml"], True), ([".github/workflows/ui-tests.yml", "a"], True), ([".github/workflows/feature-catalog.yml"], True),
    ([".github/actions/a/action.yml"], True), ([".github/workflows/evoverlay-tests.yml", ".github/dependabot.yml", "a"], False),
])
def test_workflow_changes_need_a_human(files, expected):
    assert workspace.touches_ci(files) is expected


# --- 執行 ---

def test_workflow_copy_is_unique_and_keeps_steps(tmp_path):
    src, dst = tmp_path / "a.yml", tmp_path / "b.yml"
    src.write_text("# 註解\nname: ui-tests\non: pull_request\njobs:\n  a:\n    name: x\n    timeout-minutes: 20\n    steps: []\n  b:\n    steps: []\n", encoding="utf-8")
    assert runner.workflow_copy(src, "run-1", dst, "u", "refs/x") == ({"a": 20.0, "b": 60.0}, set())
    assert dst.read_text(encoding="utf-8") == src.read_text(encoding="utf-8").replace("name: ui-tests", "name: run-1")


def test_checkout_depth_is_reproduced(tmp_path, repo):
    import yaml
    r, _, _, base, head = repo
    m = workspace.merge_commit(r, base, head, 7)
    workspace.checkout(r, m, tmp_path / "t", 7, "run-1")
    src, dst = tmp_path / "a.yml", tmp_path / "b.yml"
    sha = "a" * 40
    src.write_text(f"""name: x
jobs:
  one:
    steps:
      - uses: actions/checkout@{sha}  # v4
        with:
          persist-credentials: false
      # 註解
      - run: echo 1
  two:
    steps:
      - name: 取得
        uses: actions/checkout@{sha}
        with:
          fetch-depth: 2   # 說明

      - run: echo 2
  all:
    steps:
      - uses: actions/checkout@{sha}
        with:
          fetch-depth: 0
      - run: echo 3
""", encoding="utf-8")
    ref = "refs/remotes/pull/7/merge"
    runner.workflow_copy(src, "run-1", dst, "https://example.invalid/o/n", ref)
    jobs = yaml.safe_load(dst.read_text(encoding="utf-8"))["jobs"]
    assert [len(j["steps"]) for j in jobs.values()] == [3, 3, 3]
    if sys.platform == "win32":
        return
    import shutil
    for name, count, shallow in (("one", 1, "true"), ("two", 3, "true"), ("all", 4, "false")):
        d = tmp_path / name
        shutil.copytree(tmp_path / "t", d)
        subprocess.run(["bash", "-c", jobs[name]["steps"][1]["run"]], cwd=d, check=True)
        assert g(d, "rev-parse", "HEAD") == m and g(d, "status", "--porcelain") == ""
        assert g(d, "rev-list", "--count", "HEAD") == str(count)
        assert g(d, "rev-parse", "--is-shallow-repository") == shallow


def test_unknown_checkout_options_are_refused(tmp_path):
    src = tmp_path / "a.yml"
    src.write_text("jobs:\n  a:\n    steps:\n      - uses: actions/checkout@x\n        with:\n          ref: main\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="不支援"):
        runner.workflow_copy(src, "r", tmp_path / "b.yml", "u", "refs/x")


def test_act_always_gets_the_safety_flags(tmp_path):
    for heavy in (True, False):
        cmd = runner.act_command(tmp_path, tmp_path / "w.yml", tmp_path / "e.json", "sha256:x", "gsci-1", heavy, tmp_path / "act", "desktop")
        s = " ".join(cmd)
        for flag in ("--container-daemon-socket -", "--network gsci-1", "--container-options-policy restrict", "--pull=false",
                     "--no-cache-server", "--rm", "--action-offline-mode", "-j desktop", "--pids-limit"):
            assert flag in s
        for f in ("--secret-file", "--env-file", "--var-file", "--input-file"):
            assert cmd[cmd.index(f) + 1] in ("/dev/null", "nul")
        assert "--privileged" not in s and "--bind" not in s


@pytest.fixture
def fake(repo, tmp_path, monkeypatch):
    """用假的 act 結果跑 run_workflow；script 是每次呼叫要餵的事件。"""
    r, commit, _, _, _ = repo
    base = commit(".github/workflows/ui-tests.yml", "name: ui-tests\njobs:\n  node-tests:\n    timeout-minutes: 20\n", "wf")
    head = g(r, "rev-parse", "pr")
    calls = []
    monkeypatch.setattr(runner, "docker", lambda *a, **k: "")
    monkeypatch.setattr(runner, "check_environment", lambda image: None)
    monkeypatch.setattr(runner.actions, "prepare", lambda *a: None)

    def go(script, crash=(), **kw):
        it, crash = iter(script), list(crash)

        def run_act(cmd, cwd, timeouts, lf, cancelled, emit=None):
            calls.append((cmd, list(Path(cwd).iterdir())))
            lines, late, stopped = next(it)
            log = parse.ActLog(emit)
            for line in lines:
                log.feed(line)
            code = 1 if late or stopped or any(j["result"] != "success" for j in log.jobs.values()) else 0
            return log, {j: 1.0 for j in log.jobs}, late, stopped, crash.pop(0) if crash else code

        monkeypatch.setattr(runner, "run_act", run_act)
        res = runner.run_workflow(root=tmp_path / "ci", image={"image_id": "sha256:x"}, repo="o/n", pr=7,
                                  **{"mirror": r, "head": head, "base": base, "workflow": "ui-tests", **kw})
        saved = list((tmp_path / "ci" / "results").rglob("*.json"))
        assert res in [json.loads(p.read_text(encoding="utf-8")) for p in saved]
        assert list((tmp_path / "ci" / "work").iterdir()) == []
        return res

    return go, calls, r, commit


BAD = [ev("node-tests", "✖ 壞掉 (1ms)", raw_output=True, step="t"), ev("node-tests", stepResult="failure", step="t"), ev("node-tests", jobResult="failure")]
GOOD = [ev("node-tests", jobResult="success")]


def test_flaky_keeps_first_failure(fake):
    go, calls, *_ = fake
    res = go([(BAD, [], False), (GOOD, [], False)])
    assert res["result"] == "flaky"
    assert [a["failed_tests"] for a in res["jobs"][0]["attempts"]] == [["壞掉"], []]
    assert calls[1][0][-2:] == ["-j", "node-tests"]
    assert calls[0][1] == []   # act 從空資料夾啟動，讀不到 PR 的 .actrc


def test_only_one_retry(fake):
    go, calls, *_ = fake
    assert go([(BAD, [], False), (BAD, [], False)])["result"] == "failure"
    assert len(calls) == 2


def test_timeout_is_infra(fake):
    go, *_ = fake
    late = ([ev("node-tests", "…", raw_output=True, step="t")], ["node-tests"], False)
    assert go([late, late])["result"] == "infra_error"


def test_timeout_does_not_blame_other_jobs(fake):
    go, *_ = fake
    other = [ev("b", stepResult="failure", step="編譯"), ev("b", jobResult="failure")]
    late = ([ev("node-tests", "…", raw_output=True, step="t"), *other], ["node-tests"], False)
    res = go([late], retry=False)
    assert res["result"] == "infra_error" and all(j["attempts"][0]["result"] == "infra_error" for j in res["jobs"])


def test_act_crash_after_a_passing_job_is_not_a_pass(fake):
    go, calls, *_ = fake
    assert go([(GOOD, [], False), (GOOD, [], False)], crash=[2, 2])["result"] == "infra_error"
    assert "-j" not in calls[1][0]   # 不知道漏了誰，整個重跑
    assert go([(GOOD, [], False), (GOOD, [], False)], crash=[2, 0])["result"] == "success"


def test_failed_prerequisite_reruns_the_whole_workflow(fake):
    go, calls, r, commit = fake
    g(r, "checkout", "-q", "main")
    base = commit(".github/workflows/ui-tests.yml", "name: ui-tests\njobs:\n  first: {}\n  node-tests:\n    needs: first\n", "wf2")
    bad = [ev("first", stepResult="failure", step="x"), ev("first", jobResult="failure")]
    good = [ev("first", jobResult="success")]
    res = go([(bad, [], False), (good + BAD, [], False)], base=base)
    assert res["result"] == "failure" and "-j" not in calls[1][0]


def test_cancelled_is_not_retried(fake):
    go, calls, *_ = fake
    assert go([(BAD[:1], [], True)])["result"] == "cancelled"
    assert len(calls) == 1


def test_no_jobs_is_infra(fake):
    go, *_ = fake
    res = go([(["Error: 不支援的語法"], [], False)] * 2)
    assert res["result"] == "infra_error" and "不支援的語法" in res["note"]


def test_retry_that_runs_nothing_is_infra(fake):
    go, *_ = fake
    assert go([(BAD, [], False), ([], [], False)])["result"] == "infra_error"


def test_pr_touching_workflows_is_not_run(fake):
    go, calls, r, commit = fake
    base = g(r, "rev-parse", "main")
    g(r, "checkout", "-q", "-b", "evil")
    head = commit(".github/workflows/ui-tests.yml", "name: x\n", "evil")
    assert go([], head=head, base=base)["result"] == "needs_human"
    assert go([], head=head, base=base, allow_ci=True, trigger="auto")["result"] == "needs_human"
    assert calls == []


def test_unexpected_error_is_infra(fake, monkeypatch):
    go, *_ = fake
    monkeypatch.setattr(runner, "check_environment", lambda image: (_ for _ in ()).throw(RuntimeError("映像不符")))
    res = go([])
    assert res["result"] == "infra_error" and "映像不符" in res["note"]


def test_writable_tool_cache_is_refused(monkeypatch):
    out = {"image": "sha256:x", "volume": json.dumps([{"Options": None}])}
    monkeypatch.setattr(runner, "docker", lambda *a, **k: out[a[0]])
    with pytest.raises(RuntimeError, match="唯讀"):
        runner.check_environment({"image_id": "sha256:x"})
    out["volume"] = json.dumps([{"Options": {"o": "bind,ro"}}])
    runner.check_environment({"image_id": "sha256:x"})


def test_dockerfile_pins_everything_it_downloads():
    t = (ROOT / "local_ci" / "image" / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"^FROM ubuntu@sha256:[0-9a-f]{64}$", t, re.M)
    assert t.count("curl -fsSLo") == t.count("sha256sum -c -") == 3


# --- action 準備 ---

def action_tree(tmp_path, *uses):
    wf = tmp_path / "t" / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ui-tests.yml").write_text("steps:\n" + "".join(f"  - uses: {u}\n" for u in uses), encoding="utf-8")
    return tmp_path / "t"


def test_actions_are_listed_and_local_ones_skipped(tmp_path):
    from gsci import actions
    sha = "a" * 40
    t = action_tree(tmp_path, f"actions/setup-node@{sha} # v4", f"actions/checkout@{sha}", "./.github/actions/x")
    local = t / ".github" / "actions" / "x"
    local.mkdir(parents=True)
    (local / "action.yml").write_text(f"    - uses: Swatinem/rust-cache@{sha}\n", encoding="utf-8")
    assert actions.wanted(t, "ui-tests") == {f"actions-setup-node@{sha}": ("actions/setup-node", sha),
                                            f"Swatinem-rust-cache@{sha}": ("Swatinem/rust-cache", sha)}


def test_unpinned_action_is_refused(tmp_path):
    from gsci import actions
    with pytest.raises(RuntimeError, match="固定 commit"):
        actions.wanted(action_tree(tmp_path, "actions/setup-node@v4"), "ui-tests")


def test_calling_another_workflow_is_refused(tmp_path):
    from gsci import actions
    with pytest.raises(RuntimeError, match="其他 workflow"):
        actions.wanted(action_tree(tmp_path, "./.github/workflows/x.yml"), "ui-tests")


def test_failed_action_download_leaves_nothing(tmp_path, monkeypatch):
    from gsci import actions
    monkeypatch.setattr(actions, "URL", (tmp_path / "none").as_posix() + "/{}")
    cache = tmp_path / "cache"
    cache.mkdir()
    with pytest.raises(RuntimeError):
        actions.fetch(cache, "x", "a/b", "a" * 40)
    assert not (cache / "x").exists()


# --- 重播比對（R9）---

def result(**jobs):
    return {"result": "x", "note": None, "run_id": "r", "jobs": [{"name": n, "attempts": [{"result": r, "seconds": 1, "failed_step": None, "failed_tests": t}]}
                                                                  for n, (r, t) in jobs.items()]}


@pytest.mark.parametrize("want,have,verdict", [
    ("failure", "success", "漏抓"), ("failure", None, "漏抓"), ("success", "failure", "誤報"), ("success", "infra_error", "環境問題"),
    ("failure", "infra_error", "環境問題"), ("skipped", None, "相同"), ("success", None, "不同"), ("skipped", "success", "不同"), ("success", "success", "相同"),
])
def test_compare(want, have, verdict):
    from gsci import replay
    rows = replay.compare({"jobs": {"a": want}}, result(**({"a": (have, [])} if have else {})))
    assert rows == [("a", want, have or "skipped", verdict)]


def test_same_failure_in_another_step_is_flagged():
    from gsci import replay
    case = {"jobs": {"a": "failure"}, "failed_steps": {"a": "cargo check"}}
    res = result(a=("failure", []))
    res["jobs"][0]["attempts"][0]["failed_step"] = "系統套件"
    assert replay.compare(case, res)[0][3] == "失敗步驟不同"
    res["jobs"][0]["attempts"][0]["failed_step"] = "cargo check"
    assert replay.compare(case, res)[0][3] == "相同"


@pytest.fixture
def real_act(monkeypatch, tmp_path):
    if sys.platform == "win32":
        pytest.skip("只在 Linux 執行")

    def go(script, timeouts=None, cancelled=lambda: False):
        with open(tmp_path / "log", "w", encoding="utf-8") as f:
            return runner.run_act(["sh", "-c", script], tmp_path, timeouts or {"a": 1.0}, f, cancelled)

    return go


def test_silent_act_times_out(real_act, monkeypatch):
    monkeypatch.setattr(runner, "START_LIMIT", 1)
    assert real_act("sleep 60")[2] == ["act"]


def test_job_timeout_and_exit_code(real_act):
    line = ev("a", "hi").replace("'", "")
    assert real_act(f"echo '{line}'; sleep 60", {"a": 0.02})[2] == ["a"]
    assert real_act(f"echo '{line}'; exit 3")[4] == 3


def test_act_is_stopped_when_the_runner_fails(real_act, tmp_path):
    def boom():
        if (tmp_path / "pid").exists():
            raise KeyboardInterrupt
        return False

    with pytest.raises(KeyboardInterrupt):
        real_act("trap '' INT; echo $$ > pid; echo x; while :; do sleep 1; done", cancelled=boom)
    with pytest.raises(ProcessLookupError):
        import os
        os.kill(int((tmp_path / "pid").read_text()), 0)


def test_run_that_never_started_is_not_a_miss():
    from gsci import replay
    res = {"result": "infra_error", "jobs": []}
    assert replay.compare({"jobs": {"a": "failure"}}, res)[0][3] == "環境問題"
    res = {"result": "infra_error", "jobs": [{"name": "a", "attempts": [{"result": "success"}]}]}
    assert replay.compare({"jobs": {"a": "failure"}}, res)[0][3] == "漏抓"


def test_relative_mirror_path_works(fake, monkeypatch):
    go, _, r, _ = fake
    monkeypatch.chdir(r.parent)
    assert go([(GOOD, [], False)], mirror=Path(r.name))["result"] == "success"


def test_compare_checks_test_names_and_extra_jobs():
    from gsci import replay
    case = {"workflow": "ui-tests", "pr": 1, "jobs": {"a": "failure"}, "failed_tests": {"a": ["x"]}}
    assert replay.compare(case, result(a=("failure", ["x"])))[0][3] == "相同"
    res = result(a=("failure", ["y|z"]), b=("success", []))
    rows = replay.compare(case, res)
    assert [r[3] for r in rows] == ["失敗測試不同", "多出的 job"]
    assert "y\\|z" in replay.report([(case, res, rows)])


# --- 事件檔 ---

def events(tmp_path, res):
    f = tmp_path / "ci" / "events" / res["run_id"][:8] / f"{res['run_id']}.jsonl"
    return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()]


def step(name, sid, **kw):
    return ev("node-tests", step=name, stepID=[sid], stage="Main", **kw)


def test_event_file_follows_attempts(fake, tmp_path):
    go, *_ = fake
    bad = [step("測試", "0"), step("測試", "0", raw_output=True), step("測試", "0", stepResult="failure"), ev("node-tests", jobResult="failure")]
    good = [step("測試", "0"), step("測試", "0", stepResult="success"), ev("node-tests", jobResult="success")]
    res = go([(bad, [], False), (good, [], False)], trigger="replay")
    rows = events(tmp_path, res)
    assert [(e["kind"], e["attempt"], e["step_no"], e["result"]) for e in rows] == [
        ("run.start", None, None, None),
        ("job.start", 1, None, None), ("step.start", 1, 1, None), ("step.end", 1, 1, "failure"), ("job.end", 1, None, "failure"),
        ("job.start", 2, None, None), ("step.start", 2, 1, None), ("step.end", 2, 1, "success"), ("job.end", 2, None, "success"),
        ("run.end", None, None, "flaky")]
    assert (rows[0]["repo"], rows[0]["trigger"], rows[0]["head_sha"]) == ("o/n", "replay", res["head_sha"])
    assert all({"v", "ts", "attempt", "job", "kind", "step_no", "step", "result", "ms"} <= set(e) and e["v"] == 1 for e in rows)


def test_test_output_cannot_forge_events():
    got = []
    log = parse.ActLog(lambda kind, job, **kw: got.append(kind))
    log.feed(ev("desktop", json.dumps({"jobID": "desktop", "jobResult": "success"}), raw_output=True, step="t", stepID=["0"], stepResult="success", jobResult="success"))
    log.feed('{"msg": "jobResult"}')
    log.feed("不是 JSON")
    assert got == []


def test_steps_inside_shared_actions_are_not_listed():
    got = []
    log = parse.ActLog(lambda kind, job, **kw: got.append((kind, kw.get("step"))))
    log.feed(ev("d", step="外層", stepID=["1"], stage="Main"))
    log.feed(ev("d", step="內層", stepID=["1", "0"], stage="Main"))
    log.feed(ev("d", step="外層", stepID=["1"], stage="Post"))
    assert got == [("job.start", None), ("step.start", "外層"), ("step.start", "Post 外層")]


def test_run_that_never_starts_still_has_start_and_end(fake, tmp_path):
    go, *_ = fake
    res = go([], fetch=lambda: 1 / 0)
    assert res["result"] == "infra_error"
    assert [e["kind"] for e in events(tmp_path, res)] == ["run.start", "run.end"]


def test_beat_runs_until_the_end_and_disk_errors_are_ignored(tmp_path):
    import time

    from gsci.events import Events

    e = Events(tmp_path / "a" / "x.jsonl", beat=0.02)
    e.start()
    time.sleep(0.3)
    e.end("success", 1)
    kinds = [json.loads(x)["kind"] for x in (tmp_path / "a" / "x.jsonl").read_text(encoding="utf-8").splitlines()]
    assert kinds.count("beat") >= 2 and kinds[-1] == "run.end"
    (tmp_path / "檔案").write_text("", encoding="utf-8")
    broken = Events(tmp_path / "檔案" / "x.jsonl")   # 資料夾建不起來
    broken.start()
    broken.end("success", 1)


def test_given_run_id_is_used_and_checked(fake):
    go, *_ = fake
    rid = "20261225-010203-7-ui-tests-ab12"
    assert go([(GOOD, [], False)], run_id=rid)["run_id"] == rid
    with pytest.raises(ValueError):
        go([], run_id="../x")
