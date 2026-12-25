"""接工作前，用正式的 act 參數開測試容器，確認隔離與資源上限真的生效。回傳沒通過的項目。"""

import io
import os
import secrets
import subprocess

from . import config, runner, workspace

OPEN = 'timeout 8 bash -c "exec 3<>/dev/tcp/$0/$1" 2>/dev/null'
STEPS = [
    ("看不到 docker socket", "test ! -e /var/run/docker.sock && test ! -e /run/docker.sock"),
    ("環境沒有金鑰", "! env | grep -Eqi '^[^=]*(TOKEN|SECRET|PASSWORD|PRIVATE_KEY|API_KEY)[^=]*=.'"),
    ("沒有特權", "test $((0x$(awk '/^CapBnd/{print $2}' /proc/self/status) & 0x200000)) -eq 0"),   # CAP_SYS_ADMIN
    ("沒有掛載主機資料夾", "! grep -qE ' (9p|drvfs|cifs|virtiofs) ' /proc/mounts"),
    ("處理器上限", 'test "$(cat /sys/fs/cgroup/cpu.max)" = "@CPU@00000 100000"'),
    ("記憶體上限", 'test "$(cat /sys/fs/cgroup/memory.max)" = "@MEM@" && test "$(cat /sys/fs/cgroup/memory.swap.max)" = 0'),
    ("連得到外網", f"{OPEN.replace('$0', 'registry.npmjs.org').replace('$1', '443')}"),
]


def workflow(name, heavy, blocked):
    cpus, mem = runner.LIMITS[heavy]
    steps = [(n, s.replace("@CPU@", cpus).replace("@MEM@", str(int(mem[:-1]) << 30))) for n, s in STEPS]
    for i, t in enumerate(blocked, 1):
        h, p = t.split(":")
        steps.append((f"連不到封鎖目標 {i}", "! " + OPEN.replace("$0", h).replace("$1", p)))
    steps.append(("封鎖測試後仍連得到外網", steps[len(STEPS) - 1][1]))
    text = f"name: {name}\non: pull_request\njobs:\n  probe:\n    runs-on: ubuntu-latest\n    steps:\n"
    return text + "".join(f"      - name: {n}\n        run: |\n          {s}\n" for n, s in steps), len(steps)


def account(cfg):
    """ci-run 不該碰得到的東西。"""
    bad = []
    if os.access(cfg.token_file, os.R_OK):
        bad.append("ci-run 讀得到 token")
    state = cfg.state_dir
    if any(os.access(p, os.W_OK) for p in (state, state / "public", state / "public" / "queue.json", state / "mirror.git", state / "log", config.PATH, cfg.gitconfig)):
        bad.append("ci-run 能修改排程的資料")
    if os.access(state / "private", os.R_OK | os.X_OK):
        bad.append("ci-run 讀得到佇列資料庫")
    if subprocess.run(["sudo", "-n", "true"], stdin=subprocess.DEVNULL, capture_output=True).returncode == 0:
        bad.append("ci-run 能使用 sudo")
    return bad


def container(cfg, image, heavy, cancelled):
    name = f"gsci-probe-{secrets.token_hex(4)}"
    work, network = cfg.root / "work" / name, name
    try:
        tree, empty = work / "repo", work / "cwd"
        tree.mkdir(parents=True)
        empty.mkdir()
        (work / "actions").mkdir()
        workspace.git(tree, "init", "-q", "-b", "main")
        workspace.git(tree, "commit", "-q", "--allow-empty", "-m", "probe")
        text, count = workflow(name, heavy, cfg.blocked_targets)
        (work / "probe.yml").write_text(text, encoding="utf-8")
        (work / "event.json").write_text('{"pull_request":{"number":1}}', encoding="utf-8")
        runner.docker("network", "create", network)
        cmd = runner.act_command(tree, work / "probe.yml", work / "event.json", image["image_id"], network, heavy, work / "actions")
        log, _, late, stopped, code = runner.run_act(cmd, empty, {"probe": 3}, io.StringIO(), cancelled)
        job = log.jobs.get("probe") or {}
        if job.get("result") != "success" or late or stopped or code:
            return [f"{'重型' if heavy else '輕型'}容器：{job.get('failed_step') or '沒有跑完'}"]
        return []
    finally:
        runner.cleanup(name, network)
        runner.remove_tree(work)


def run(cfg, image, cancelled):
    if not cfg.blocked_targets:
        return ["沒有設定封鎖目標，無法證明連不到內網"]
    bad = account(cfg)
    try:
        runner.check_environment(image)
        for heavy in (False, True):
            bad += container(cfg, image, heavy, cancelled)
    except Exception as e:
        bad.append(f"探測無法執行：{type(e).__name__}")
    return bad
