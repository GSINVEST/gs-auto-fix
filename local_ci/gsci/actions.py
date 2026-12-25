"""準備 workflow 用到的 GitHub action。

act 會把 action 下載到共用資料夾，兩次執行同時下載會互相弄壞。這裡在鎖內依固定的 commit 下載並核對，
每次執行再各複製一份，act 只用離線模式讀自己那份。
"""

import os
import re
import shutil
import tempfile

from . import workspace

USES = re.compile(r"""^\s*(?:-\s*)?uses:\s*["']?([^\s"'#]+)""", re.M)
PINNED = re.compile(r"([\w.-]+/[\w.-]+)(?:/[\w./-]+)?@([0-9a-f]{40})")
URL = "https://github.com/{}"


def wanted(tree, workflow):
    """回傳 {資料夾名稱: (repo, sha)}。沒有固定 commit 的 action 一律拒絕。"""
    files = [tree / ".github" / "workflows" / f"{workflow}.yml", *sorted((tree / ".github" / "actions").rglob("action.y*ml"))]
    out = {}
    for f in files:
        for use in USES.findall(f.read_text(encoding="utf-8")):
            if use.startswith("./.github/workflows/"):   # 會執行到沒有受保護的檔案
                raise RuntimeError(f"不支援呼叫其他 workflow：{use}")
            if use.startswith("./") or use.startswith("actions/checkout@"):   # 前者在 repo 內；後者由 act 直接複製工作目錄
                continue
            m = PINNED.fullmatch(use)
            if not m:
                raise RuntimeError(f"action 沒有固定 commit：{use}")
            out[re.sub(r'[<>:"/\\|?*]', "-", use)] = m.groups()
    return out


def fetch(cache, name, repo, sha):
    tmp = tempfile.mkdtemp(prefix=".tmp-", dir=cache)
    try:
        workspace.git(tmp, "init", "-q", "-b", "gsci")
        workspace.git(tmp, "remote", "add", "origin", URL.format(repo))
        workspace.git(tmp, "fetch", "-q", "--depth", "1", "--no-tags", "origin", sha)
        workspace.git(tmp, "checkout", "-q", "--detach", sha)
        os.rename(tmp, cache / name)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def prepare(tree, workflow, cache, dest):
    import fcntl   # 只有 Linux 有

    cache.mkdir(parents=True, exist_ok=True)
    dest.mkdir()
    for name, (repo, sha) in wanted(tree, workflow).items():
        with open(cache / ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not (cache / name).exists():
                fetch(cache, name, repo, sha)
        shutil.copytree(cache / name, dest / name, symlinks=True)
        if workspace.git(dest / name, "rev-parse", "HEAD").stdout.decode().strip() != sha:
            raise RuntimeError(f"action 版本不符：{repo}")
