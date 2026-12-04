"""验证寄出服务是“独立进程 + 持久 SQLite”的接收端：

启动 -> 收包裹 -> 确认寄出 -> kill -TERM -> 用同一状态目录重启 ->
历史包裹与 sent 确认仍在；重复投递幂等。
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class MailingStdioProcessTests(unittest.TestCase):
    def _start(self, state_dir: Path) -> subprocess.Popen:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT)
        return subprocess.Popen(
            [sys.executable, "-m", "pottery.mailing_stdio", "--state-dir", str(state_dir)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=str(ROOT), env=env, text=True, bufsize=1)

    def _call(self, p: subprocess.Popen, req: dict, timeout: float = 15.0) -> dict:
        assert p.stdin is not None and p.stdout is not None
        p.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
        p.stdin.flush()
        # readline 在管道无数据时阻塞；服务对每条请求立即应答
        line = p.stdout.readline()
        if not line:
            err = p.stderr.read() if p.stderr else ""
            raise RuntimeError(f"mailing 进程无响应；stderr={err}")
        return json.loads(line)

    def _stop(self, p: subprocess.Popen) -> None:
        p.terminate()
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait(timeout=10)
        for stream in (p.stdin, p.stdout, p.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass

    def test_persistence_across_process_restart(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "mail-state"
            state.mkdir()
            db = state / "mail.db"

            p1 = self._start(state)
            try:
                ping = self._call(p1, {"id": 1, "op": "ping"})
                self.assertTrue(ping["result"]["pong"])

                parcel_blue = {
                    "parcel_id": "parcel-test-app-blue", "order_id": "test-app",
                    "color": "blue", "ws_addr": "ws_jia", "ws_id": "jia",
                    "ws_name": "甲", "piece_id": "jia-blue-1", "hold_id": "hold-jia-1",
                    "price_locked": 2,
                }
                parcel_white = dict(parcel_blue, parcel_id="parcel-test-app-white",
                                    color="white", ws_id="ding", ws_name="丁",
                                    piece_id="ding-white-1", hold_id="hold-ding-1",
                                    price_locked=2)
                r1 = self._call(p1, {"id": 2, "op": "receive", "parcel": parcel_blue})
                self.assertTrue(r1["result"]["ok"], r1)
                r2 = self._call(p1, {"id": 3, "op": "receive", "parcel": parcel_white})
                self.assertTrue(r2["result"]["ok"], r2)
                # 重复接收同一包裹 → 幂等
                r1_dup = self._call(p1, {"id": 4, "op": "receive", "parcel": parcel_blue})
                self.assertTrue(r1_dup["result"].get("duplicate"))

                st = self._call(p1, {"id": 5, "op": "order_status", "order_id": "test-app"})
                self.assertEqual(set(st["result"]["parcels"].keys()), {"blue", "white"})
                self.assertFalse(st["result"]["all_sent"])

                c1 = self._call(p1, {"id": 6, "op": "confirm_sent",
                                     "parcel_id": "parcel-test-app-blue"})
                self.assertEqual(c1["result"]["status"], "sent")
                c2 = self._call(p1, {"id": 7, "op": "confirm_sent",
                                     "parcel_id": "parcel-test-app-white"})
                self.assertEqual(c2["result"]["status"], "sent")
            finally:
                self._stop(p1)

            self.assertTrue(db.exists(), "SQLite 数据库文件应已创建")

            # 全新进程、同一状态目录：持久化必须仍在
            p2 = self._start(state)
            try:
                st2 = self._call(p2, {"id": 1, "op": "order_status", "order_id": "test-app"})
                self.assertTrue(st2["result"]["all_sent"], st2)
                self.assertEqual(st2["result"]["parcels"]["blue"]["locked_price"], 2)
                self.assertEqual(st2["result"]["parcels"]["white"]["status"], "sent")
                allp = self._call(p2, {"id": 2, "op": "all_parcels"})
                self.assertEqual(len(allp["result"]["parcels"]), 2)
                # 再次确认已寄出包裹幂等
                again = self._call(p2, {"id": 3, "op": "confirm_sent",
                                        "parcel_id": "parcel-test-app-blue"})
                self.assertEqual(again["result"]["status"], "sent")
            finally:
                self._stop(p2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
