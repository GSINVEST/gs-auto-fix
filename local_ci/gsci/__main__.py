"""local-ci 指令：run、replay、dispatch（自動觸發服務）、status、pause、resume。"""

import argparse
import json
import os
import signal
import sys
from pathlib import Path

from . import replay
from .runner import WORKFLOWS, run_workflow


def main(argv=None):
    ap = argparse.ArgumentParser(prog="local-ci")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="手動跑一次")
    r.add_argument("--pr", type=int, required=True)
    r.add_argument("--head", required=True)
    r.add_argument("--base", required=True)
    r.add_argument("--workflow", choices=WORKFLOWS, action="append")
    r.add_argument("--body-file", type=Path, help="PR 說明內容")
    s = sub.add_parser("replay", help="用歷史案例比對")
    s.add_argument("--set", type=Path, required=True)
    s.add_argument("--out", type=Path, help="比對表（Markdown）")
    d = sub.add_parser("dispatch", help="自動觸發服務，由 systemd 以 ci-ctl 啟動")
    d.add_argument("--config", type=Path)
    for name, text in (("status", "佇列、最近結果、磁碟與暫停狀態"), ("pause", "停止接新工作，執行中的會跑完"), ("resume", "恢復接新工作"),
                       ("hold", "重建用的暫停"), ("release", "解除重建用的暫停")):
        sub.add_parser(name, help=text).add_argument("--config", type=Path)
    for x in (r, s):
        x.add_argument("--repo", required=True)
        x.add_argument("--mirror", type=Path, required=True)
        x.add_argument("--root", type=Path, default=Path.home() / "gs-ci")
        x.add_argument("--image", type=Path, default=Path("/srv/gs-ci/image.json"))
        x.add_argument("--no-retry", action="store_true")
        x.add_argument("--allow-ci-changes", action="store_true", help="已由人看過：允許執行改到 workflow 或 action 的 PR")
    a = ap.parse_args(argv)
    if a.cmd == "dispatch":
        from . import config, dispatcher

        svc = dispatcher.build(config.load(a.config or config.PATH))
        for s in (signal.SIGTERM, signal.SIGINT):
            signal.signal(s, lambda *_: svc.stop.set())
        return svc.main()
    if a.cmd in ("status", "pause", "resume", "hold", "release"):
        from . import config, dispatcher

        os.umask(0o027)
        print(json.dumps(dispatcher.control(config.load(a.config or config.PATH), a.cmd), ensure_ascii=False, indent=2))
        return 0
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))   # 走正常的清理流程
    image = json.loads(a.image.read_text(encoding="utf-8"))
    common = {"mirror": a.mirror, "root": a.root, "image": image, "repo": a.repo, "retry": not a.no_retry, "allow_ci": a.allow_ci_changes}
    if a.cmd == "replay":
        done = replay.replay(replay.load(a.set), base_dir=a.set.parent, **common, on_done=lambda c, res, rows: print(
            c["workflow"], c["pr"], res["run_id"], res["result"], *(f"{n}:{w}->{h}({v})" for n, w, h, v in rows), flush=True))
        text = replay.report(done)
        print(text)
        if a.out:
            a.out.write_text(text + "\n", encoding="utf-8")
        return 0 if all(v == "相同" for _, _, rows in done for *_, v in rows) else 1
    body = a.body_file.read_text(encoding="utf-8") if a.body_file else ""
    bad = False
    for w in a.workflow or WORKFLOWS:
        res = run_workflow(pr=a.pr, head=a.head, base=a.base, workflow=w, body=body, **common)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        bad |= res["result"] not in ("success", "flaky")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
