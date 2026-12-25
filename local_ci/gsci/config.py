"""設定檔由 root 擁有，不放金鑰。"""

import re
import tomllib
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

PATH = Path("/etc/gs-ci/config.toml")
DEFAULTS = {
    "default_branch": "main", "api_url": "https://api.github.com", "git_url": "https://github.com", "poll_seconds": 60,
    "token_file": "/home/ci-ctl/github-token", "state_dir": "/var/lib/gsci", "root": "/home/ci-run/gs-ci",
    "image": "/srv/gs-ci/image.json", "gitconfig": "/etc/gs-ci/gitconfig", "blocked_targets": [],
}


def check_url(url):
    """token 會跟著請求送出，所以只准 https；http 只給本機的測試伺服器。"""
    u = urlsplit(url)
    if u.scheme != "https" and not (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1")):
        raise ValueError("位址必須是 https")
    if u.username or u.password or u.query or u.fragment:
        raise ValueError("位址不可帶帳號或參數")


def load(path=PATH):
    data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    if set(data) - set(DEFAULTS) - {"repo"}:
        raise ValueError("設定檔有不認得的項目")
    c = SimpleNamespace(**{**DEFAULTS, **data})
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", getattr(c, "repo", "")):
        raise ValueError("設定檔的 repo 不正確")
    check_url(c.api_url)
    if not Path(c.git_url).is_absolute():   # 測試時可用本機的 repo
        check_url(c.git_url)
    if any(not re.fullmatch(r"[\w.-]+:\d{1,5}", t) for t in c.blocked_targets):
        raise ValueError("blocked_targets 的格式是 位址:埠")
    if not isinstance(c.poll_seconds, int) or c.poll_seconds < 1:
        raise ValueError("poll_seconds 不正確")
    for k in ("token_file", "state_dir", "root", "image", "gitconfig"):
        setattr(c, k, Path(getattr(c, k)))
    return c
