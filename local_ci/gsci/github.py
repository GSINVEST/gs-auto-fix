"""讀取 open PR 與抓取 commit。以 ci-ctl 執行，只讀不寫；token 不進命令列、log 或 git 設定檔。"""

import base64
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

from . import parse, workspace

SHA = re.compile(r"[0-9a-f]{40}")
BAD_REF = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{")
PER_PAGE, MAX_PAGES = 100, 50


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):   # 跟著轉址會把 token 送到別的主機
        return None


def pull(d, repo):
    """整理一筆 PR；fork 來的回傳 None。格式不對就報錯。"""
    if ((d["head"]["repo"] or {}).get("full_name") or "").lower() != repo.lower():
        return None
    p = {"pr": int(d["number"]), "title": str(d.get("title") or ""), "body": str(d.get("body") or ""),
         "head": d["head"]["sha"], "base_ref": d["base"]["ref"]}
    if not SHA.fullmatch(p["head"]) or not p["base_ref"] or BAD_REF.search(p["base_ref"]):
        raise ValueError("PR 資料格式不正確")
    return p


class Api:
    def __init__(self, cfg, token):
        self.base, self.repo, self.token = cfg.api_url.rstrip("/"), cfg.repo, token
        self.opener = urllib.request.build_opener(NoRedirect)

    def get(self, path):
        req = urllib.request.Request(f"{self.base}/repos/{self.repo}/{path}", headers={
            "Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json", "User-Agent": "local-ci"})
        try:
            with self.opener.open(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"GitHub API 回應 {e.code}") from None
        except (OSError, ValueError) as e:
            raise RuntimeError(f"GitHub API 讀取失敗：{type(e).__name__}") from None

    def open_prs(self):
        """任何一頁失敗就整個失敗，不回傳不完整的清單。"""
        out = {}
        for page in range(1, MAX_PAGES + 1):
            rows = self.get(f"pulls?state=open&sort=created&direction=asc&per_page={PER_PAGE}&page={page}")
            if not isinstance(rows, list):
                raise RuntimeError("GitHub API 回應格式不正確")
            for d in rows:
                try:
                    p = pull(d, self.repo)
                except (KeyError, TypeError, ValueError, AttributeError):
                    raise RuntimeError("GitHub API 回應格式不正確") from None
                if p:
                    out[p["pr"]] = p
            if len(rows) < PER_PAGE:
                return list(out.values())
        raise RuntimeError("open PR 超過可讀取的頁數")

    def is_closed(self, pr):
        d = self.get(f"pulls/{int(pr)}")
        if not isinstance(d, dict) or d.get("state") not in ("open", "closed"):
            raise RuntimeError("GitHub API 回應格式不正確")
        return d["state"] == "closed"


class Mirror:
    """ci-ctl 自己的鏡像；ci-run 只能讀。"""

    def __init__(self, cfg, token):
        self.path, self.main, self.token = cfg.state_dir / "mirror.git", cfg.default_branch, token
        local = Path(cfg.git_url).is_absolute()
        self.url = cfg.git_url if local else f"{cfg.git_url.rstrip('/')}/{cfg.repo}.git"
        self.auth = {}
        if not local:
            cred = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            self.auth = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"http.{self.url}.extraHeader",
                         "GIT_CONFIG_VALUE_0": f"Authorization: Basic {cred}"}
        if not (self.path / "HEAD").exists():
            workspace.git(self.path.parent, "init", "-q", "--bare", str(self.path))

    def fetch(self, pr, head, base_ref):
        """回傳 (目標分支最新的 commit, 預設分支最新的 commit)。"""
        ref = f"refs/gsci/pr/{int(pr)}"
        workspace.clear_locks(self.path)
        cmd = ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "gc.auto=0", "-c", "maintenance.auto=false", "-c", "http.followRedirects=false",
               "-C", str(self.path), "fetch", "-q", "--no-tags", "--no-write-fetch-head", self.url, f"+{head}:{ref}/head",
               f"+refs/heads/{base_ref}:{ref}/base", f"+refs/heads/{self.main}:refs/gsci/main"]
        env = {**workspace.ENV, "PATH": os.environ.get("PATH", workspace.ENV["PATH"]), **self.auth}
        try:
            r = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=600)
        except subprocess.TimeoutExpired:   # 例外會帶完整指令，換成自己的訊息
            raise RuntimeError("git fetch 逾時") from None
        if r.returncode:
            raise RuntimeError("git fetch 失敗：" + self.hide(r.stderr.decode("utf-8", "replace"))[-300:])
        return self.sha(f"{ref}/base"), self.sha("refs/gsci/main")

    def hide(self, text):
        for s in (self.token, self.auth.get("GIT_CONFIG_VALUE_0", "").rpartition(" ")[2]):
            if s:
                text = text.replace(s, "****")
        return parse.clean(text)

    def sha(self, ref):
        return workspace.git(self.path, "rev-parse", "--verify", f"{ref}^{{commit}}").stdout.decode().strip()

    def changed(self, base, head):
        return workspace.changed_files(self.path, base, head)

    def workflow(self, main, name):
        return workspace.git(self.path, "show", f"{main}:.github/workflows/{name}.yml").stdout.decode("utf-8")
