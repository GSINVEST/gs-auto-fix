"""解析 act 的 JSON 輸出，找出每個 job 的結果與失敗的測試。"""

import json
import re
import time

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
SECRETS = re.compile(
    r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}"
    r"|sk-[A-Za-z0-9_-]{20,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"
)
KEY_BEGIN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?!.*-----END )")
KEY_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")
KEY_LINES = 100   # 沒看到 END 時最多遮這麼多行，避免整份 log 都被遮掉

# 依序是 cargo test、node --test、pytest、unittest、gateway 腳本盤點。
FAILED = [
    re.compile(r"^test (\S+)(?: - .*)? \.\.\. FAILED$"),
    re.compile(r"^\s*✖ (.+?) \(\d+(?:\.\d+)?ms\)$"),
    re.compile(r"^(?:FAILED|ERROR) (\S+\.py(?:::\S+)?)(?: - .*)?$"),
    re.compile(r"^(?:FAIL|ERROR): (\S+ \([\w.]+\))$"),
    re.compile(r"(test_\w+) (?:失敗|逾時|超過總時限沒跑到)（不在已知失敗清單內）"),
]

# 這些訊息代表環境出錯，不是程式碼的問題。只在安裝或準備步驟失敗時採用，避免把測試自己印的字當成環境問題。
INFRA = re.compile(
    r"Could not resolve host|Temporary failure (?:in name resolution|resolving)|Failed to fetch http|Unable to locate package"
    r"|EAI_AGAIN|ECONNRESET|ETIMEDOUT|ENOTFOUND|Connection timed out|Read timed out|network is unreachable"
    r"|No space left on device|Cannot connect to the Docker daemon|failed to download|spurious network error|TLS handshake timeout",
    re.I,
)
SETUP = re.compile(r"set up job|安裝|系統套件|取得 |apt|npm ci|actions/|rust-cache|快取", re.I)
KILLED = re.compile(r"exit(?:ed with|code)?\D{0,12}137\b|signal: 9, SIGKILL|out of memory", re.I)


def clean(text):
    return SECRETS.sub("****", ANSI.sub("", text)).rstrip("\r\n")


def failed_tests(lines):
    out = []
    for line in lines:
        for rx in FAILED:
            m = rx.search(line)
            if m and m.group(1) not in out:
                out.append(m.group(1))
    return out


class ActLog:
    """逐行餵入 act --json 的輸出。job 以 workflow 裡的 job ID 為鍵。"""

    def __init__(self, emit=None):
        self.emit = emit   # emit(kind, job, **欄位)
        self.jobs = {}
        self.stray = []
        self.seen = {}   # job → 已送出的步驟事件
        self.key = {}   # job → 還要遮的行數

    def mask(self, jid, raw):
        """遮掉機密；跨多行的私鑰整段遮掉。"""
        left = self.key.get(jid, 0)
        if left:
            self.key[jid] = 0 if KEY_END.search(raw) else left - 1
            return "****"
        if KEY_BEGIN.search(raw):
            self.key[jid] = KEY_LINES
        return clean(raw)

    def feed(self, line):
        """回傳 (job ID 或 None, 要寫進 log 的文字)。"""
        try:
            e = json.loads(line)
        except ValueError:
            e = None
        if not isinstance(e, dict):
            text = self.mask(None, line)
            self.stray.append(text)
            return None, text
        jid = e.get("jobID")
        text = self.mask(jid, str(e.get("msg", "")))
        if not jid:
            if text:
                self.stray.append(text)
            return None, text
        j = self.jobs.setdefault(jid, {"result": None, "failed_step": None, "lines": []})
        if e.get("raw_output"):
            j["lines"].append((e.get("step") or "", text))
        elif e.get("stepResult") == "failure" and not j["failed_step"]:
            j["failed_step"] = clean(str(e.get("step") or "Set up job"))
        if e.get("jobResult"):
            j["result"] = str(e["jobResult"])
        if self.emit and not e.get("raw_output"):   # 測試自己印的內容再像事件也不算
            self.events(jid, e)
        return jid, text

    def events(self, jid, e):
        t = time.monotonic()
        steps = self.seen.get(jid)
        if steps is None:
            steps = self.seen[jid] = {"start": t}
            self.emit("job.start", jid)
        sid = e.get("stepID") or e.get("stepid")
        if isinstance(sid, list) and len(sid) == 1 and e.get("step"):   # 共用 action 內部的小步驟不另外列
            stage = str(e.get("stage") or "Main")
            key = (stage, str(sid[0]))
            name = clean(str(e["step"])) if stage == "Main" else f"{stage} {clean(str(e['step']))}"
            if key not in steps:
                steps[key] = [len(steps), t, False]
                self.emit("step.start", jid, step_no=steps[key][0], step=name)
            if e.get("stepResult") and not steps[key][2]:
                steps[key][2] = True
                self.emit("step.end", jid, step_no=steps[key][0], step=name, result=str(e["stepResult"]), ms=round((t - steps[key][1]) * 1000))
        if e.get("jobResult"):
            self.emit("job.end", jid, result=str(e["jobResult"]), ms=round((t - steps["start"]) * 1000))

    def attempt(self, jid, seconds):
        """一個 job 的結果。分不清楚時一律不算通過。"""
        j = self.jobs[jid]
        texts = [t for _, t in j["lines"]]
        r = {"result": "infra_error", "seconds": round(seconds), "failed_step": j["failed_step"], "failed_tests": []}
        if j["result"] == "success":
            r["result"] = "success"
        elif j["result"] == "failure":
            r["result"] = "failure"
            r["failed_tests"] = failed_tests(texts)
            step = j["failed_step"] or ""
            in_step = [t for s, t in j["lines"] if s == step]
            # 沒有任何步驟失敗，代表是 act 自己出錯。
            if step in ("", "Set up job") or (not r["failed_tests"] and any(KILLED.search(t) for t in in_step[-20:])):
                r["result"] = "infra_error"
            elif not r["failed_tests"] and SETUP.search(step) and any(INFRA.search(t) for t in in_step):
                r["result"] = "infra_error"
        return r


def combine(jobs):
    """整個 workflow 的結果。jobs：[{"name", "attempts": [...]}]"""
    if not jobs:
        return "infra_error"
    finals = []
    for j in jobs:
        a = [x["result"] for x in j["attempts"]]
        if not a or a[-1] not in ("success", "failure", "infra_error", "cancelled"):
            finals.append("infra_error")
        elif a[-1] == "success":
            # 第一次因環境問題失敗、重跑通過，不算測試不穩定。
            finals.append("flaky" if "failure" in a[:-1] else "success")
        else:
            finals.append(a[-1])
    for r in ("cancelled", "failure", "infra_error", "flaky"):
        if r in finals:
            return r
    return "success"
