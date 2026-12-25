"""依 workflow 的 on.pull_request 決定要不要跑。看不懂的條件一律報錯，不猜。"""

import re

import yaml


def to_regex(pattern):
    """GitHub 的路徑樣式：* 不跨資料夾、** 跨資料夾、? 與 + 是前一個字元的次數、[] 是字元集合。"""
    out, i = "", 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i) and (i == 0 or pattern[i - 1] == "/"):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif c == "*":
            out, i = out + "[^/]*", i + 1
        elif c in "?+":
            if not out or pattern[i - 1] in "*?+":
                raise ValueError(f"看不懂的路徑樣式：{pattern}")
            out, i = out + c, i + 1
        elif c == "[":
            m = re.match(r"\[([A-Za-z0-9_-]+)\]", pattern[i:])
            if not m:
                raise ValueError(f"看不懂的路徑樣式：{pattern}")
            out, i = out + m.group(0), i + m.end()
        elif c == "\\":
            if i + 1 >= len(pattern):
                raise ValueError(f"看不懂的路徑樣式：{pattern}")
            out, i = out + re.escape(pattern[i + 1]), i + 2
        else:
            out, i = out + re.escape(c), i + 1
    return re.compile(out, re.S)


def matches(patterns, files):
    """有任何一個檔案符合就要跑。後面的樣式蓋過前面的，! 代表排除。"""
    rules = [(not p.startswith("!"), to_regex(p.removeprefix("!"))) for p in patterns]
    if not any(keep for keep, _ in rules):
        raise ValueError("paths 只有排除條件")

    def hit(f):
        ok = False
        for keep, rx in rules:
            if rx.fullmatch(f):
                ok = keep
        return ok

    return any(hit(f) for f in files)


def wanted(text, files):
    doc = yaml.safe_load(text)
    on = doc.get("on", doc.get(True))   # YAML 1.1 會把 on 讀成 True
    if isinstance(on, str):
        on = [on]
    if isinstance(on, list):
        on = dict.fromkeys(on)
    if not isinstance(on, dict) or "pull_request" not in on:
        raise ValueError("workflow 沒有 pull_request 觸發條件")
    pr = on["pull_request"] or {}
    if set(pr) - {"paths", "types"}:
        raise ValueError("workflow 用了本地 CI 不支援的觸發條件：" + "、".join(sorted(set(pr) - {"paths", "types"})))
    if "types" in pr and not {"opened", "synchronize"} <= set(pr["types"]):
        raise ValueError("workflow 的 types 沒有包含開啟與更新")
    return "paths" not in pr or matches(pr["paths"], files)
