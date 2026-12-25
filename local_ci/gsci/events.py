"""每次執行的事件檔（JSON Lines），給監控畫面判斷進度與是否還活著。寫檔失敗不影響測試結果。"""

import json
import threading
from datetime import datetime, timezone

BEAT = 20


def mend(path):
    """斷電後檔尾可能是空位元組或半行，接著寫會黏成讀不懂的一行；先截到最後一個完整的行。"""
    try:
        with open(path, "r+b") as f:
            data = f.read()
            good = data.split(b"\0", 1)[0]
            good = good[:good.rfind(b"\n") + 1]
            if len(good) < len(data):
                f.truncate(len(good))
    except OSError:
        pass


class Events:
    def __init__(self, path, beat=BEAT):
        self.lock, self.done, self.file = threading.Lock(), threading.Event(), None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.file = open(path, "a", encoding="utf-8", newline="\n")
        except OSError:
            return
        self.beat = beat
        self.thread = threading.Thread(target=self._beat, daemon=True)

    def _beat(self):
        while not self.done.wait(self.beat):
            self.emit("beat")

    def start(self, **info):
        self.emit("run.start", **info)
        if self.file:
            self.thread.start()

    def emit(self, kind, attempt=None, job=None, step_no=None, step=None, result=None, ms=None, **more):
        with self.lock:
            if not self.file:
                return
            row = {"v": 1, "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), "attempt": attempt, "job": job,
                   "kind": kind, "step_no": step_no, "step": step, "result": result, "ms": ms, **more}
            try:
                self.file.write(json.dumps(row, ensure_ascii=False) + "\n")
                self.file.flush()
            except (OSError, ValueError):
                self._close()

    def _close(self):
        f, self.file = self.file, None
        try:
            f.close()
        except OSError:
            pass

    def end(self, result, ms):
        self.done.set()
        self.emit("run.end", result=result, ms=ms)
        with self.lock:
            if self.file:
                self._close()
