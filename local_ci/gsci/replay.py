"""用歷史案例重播，逐個 job 和 GitHub 當時的結果比對（規格 R9）。

案例檔是 JSON 陣列，每筆：workflow、pr、head、base、run（GitHub 執行編號）、
jobs（{job: success|failure|skipped}），可選 failed_tests（{job: [名稱]}）、failed_steps（{job: 步驟}）與 body_file。
"""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .runner import HEAVY, run_workflow

SLOTS = {True: 3, False: 2}


def compare(case, res):
    """回傳 [(job, 預期, 實際, 判定)]。漏抓最嚴重：GitHub 失敗而本地通過。"""
    got = {j["name"]: j["attempts"][-1] for j in res["jobs"]}
    rows = []
    for name, want in case["jobs"].items():
        a = got.get(name)
        have = a["result"] if a else "skipped"
        if want == have:
            verdict = "相同"
            tests = set((case.get("failed_tests") or {}).get(name, []))
            if want == "failure" and tests and tests != set(a["failed_tests"]):
                verdict = "失敗測試不同"
            step = (case.get("failed_steps") or {}).get(name)
            if want == "failure" and not tests and step and step != a["failed_step"]:
                verdict = "失敗步驟不同"
        elif have == "infra_error" or (not a and res["result"] in ("infra_error", "conflict", "needs_human")):
            verdict = "環境問題"
        elif want == "failure" and have in ("success", "skipped"):
            verdict = "漏抓"
        elif want == "success" and have == "failure":
            verdict = "誤報"
        else:
            verdict = "不同"
        rows.append((name, want, have, verdict))
    rows += [(n, "無", a["result"], "多出的 job") for n, a in got.items() if n not in case["jobs"]]
    return rows


def replay(cases, *, on_done=lambda case, res, rows: None, base_dir=Path("."), **kw):
    """重型與輕型各用自己的名額同時執行。"""
    stop = threading.Event()

    def one(case):
        body = (base_dir / case["body_file"]).read_text(encoding="utf-8") if case.get("body_file") else ""
        res = run_workflow(pr=case["pr"], head=case["head"], base=case["base"], workflow=case["workflow"], body=body, trigger="replay", cancelled=stop.is_set, **kw)
        rows = compare(case, res)
        on_done(case, res, rows)
        return case, res, rows

    pools = {h: ThreadPoolExecutor(n) for h, n in SLOTS.items()}
    try:
        return [f.result() for f in [pools[c["workflow"] in HEAVY].submit(one, c) for c in cases]]
    except BaseException:   # 中斷時停掉正在跑的，不留下背景程序
        stop.set()
        raise
    finally:
        for p in pools.values():
            p.shutdown(cancel_futures=True)


def report(done):
    out = ["| workflow | PR | GitHub 執行 | job | GitHub | 本地 | 判定 | 秒 | 說明 |", "|---|---|---|---|---|---|---|---|---|"]
    count = {}
    for case, res, rows in done:
        secs = {j["name"]: "+".join(str(a["seconds"]) for a in j["attempts"]) for j in res["jobs"]}
        info = {j["name"]: j["attempts"][-1] for j in res["jobs"]}
        for name, want, have, verdict in rows:
            count[verdict] = count.get(verdict, 0) + 1
            a = info.get(name) or {}
            note = "；".join(a.get("failed_tests", [])[:3]) or (a.get("failed_step") or "") or (res["note"] or "")
            out.append(f"| {case['workflow']} | {case['pr']} | {case.get('run', '')} | {name} | {want} | {have} | {verdict} | {secs.get(name, '')} | "
                       + note.replace("|", "\\|").replace("\n", " ")[:160] + " |")
    return "\n".join(out + ["", "合計：" + "、".join(f"{k} {v}" for k, v in sorted(count.items()))])


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))
