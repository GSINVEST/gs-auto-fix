"""重建 GitHub 測試的內容：PR 合併進 base 後的 commit，HEAD^1 是 base。"""

import os
import subprocess
import time

ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": os.path.expanduser("~"), "LC_ALL": "C.UTF-8",
    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
    "GIT_AUTHOR_NAME": "local-ci", "GIT_AUTHOR_EMAIL": "local-ci@example.invalid",
    "GIT_COMMITTER_NAME": "local-ci", "GIT_COMMITTER_EMAIL": "local-ci@example.invalid",
}
WORKFLOWS = ("sandbox-tests", "ui-tests", "feature-catalog")
# 本地 CI 只執行這三個 workflow 與 repo 內的共用 action；PR 改到它們就要由人看過。其他 workflow 不會被執行。
GUARDED_FILES = {f".github/workflows/{w}.{ext}" for w in WORKFLOWS for ext in ("yml", "yaml")}
GUARDED_DIR = ".github/actions/"


class Conflict(Exception):
    pass


def git(repo, *args, ok=(0,), env=None):
    env = {**ENV, "PATH": os.environ.get("PATH", ENV["PATH"]), **(env or {})}
    r = subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, "-C", str(repo), *args],
                       capture_output=True, env=env, timeout=600)
    if r.returncode not in ok:
        raise RuntimeError(f"git {args[0]} 失敗（{r.returncode}）：{r.stderr.decode('utf-8', 'replace')[-400:]}")
    return r


def clear_locks(repo, age=900):
    """斷電或強制結束會留下 ref 鎖檔，之後每次抓取都失敗。git 最多跑 600 秒，超過就一定是殘留。"""
    for f in [*repo.glob("*.lock"), *(repo / "refs").rglob("*.lock")]:
        try:
            if time.time() - f.stat().st_mtime > age:
                f.unlink()
        except FileNotFoundError:
            pass


def collect_garbage(repo):
    """兩週內的物件不動，所以可以和正在進行的抓取與執行同時做。"""
    if (repo / "HEAD").exists():
        git(repo, "gc", "-q", "--prune=2.weeks.ago")


def merge_commit(mirror, base, head, number):
    """在鏡像裡建立合併 commit，不需要工作目錄。衝突時丟出 Conflict。"""
    r = git(mirror, "merge-tree", "--write-tree", "--name-only", base, head, ok=(0, 1))
    if r.returncode == 1:
        raise Conflict("PR 和 base 有衝突")
    tree = r.stdout.decode().split("\n", 1)[0].strip()
    msg = f"Merge {head} into {base} (PR {int(number)})"
    return git(mirror, "commit-tree", tree, "-p", base, "-p", head, "-m", msg).stdout.decode().strip()


def changed_files(mirror, base, head):
    """GitHub 判斷 paths 用的是三點差異：PR 分支相對於共同祖先改了什麼。"""
    out = git(mirror, "diff", "--name-only", "-z", "--no-renames", f"{base}...{head}").stdout
    return [p for p in out.decode("utf-8", "surrogateescape").split("\0") if p]


def touches_ci(files):
    return any(f in GUARDED_FILES or f.startswith(GUARDED_DIR) for f in files)


def checkout(mirror, commit, dest, branch, run_id):
    """完整複製一份給容器用；不和鏡像共用物件，容器內改不到鏡像。"""
    ref = f"refs/gsci/{run_id}"   # 同一秒建立的合併 commit 會相同，不能用 commit 當名稱
    git(mirror, "update-ref", ref, commit)
    try:
        subprocess.run(["git", "init", "-q", "-b", "gsci", str(dest)], check=True, env={**ENV, "PATH": os.environ.get("PATH", ENV["PATH"])})
        git(dest, "fetch", "-q", "--no-tags", str(mirror), f"{ref}:refs/remotes/pull/{branch}/merge")
        git(dest, "checkout", "-q", "--detach", commit)
    finally:
        git(mirror, "update-ref", "-d", ref)
