"""Tablet log uploads (/api/logs) answer at once and are written by a
background thread (05/12/2026). On Cloud Run the log files are on gcsfuse,
where each append re-uploads the whole file: about 256 ms the tablet used
to wait for."""

import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_STATE = tempfile.mkdtemp(prefix="screens-test-state-")
os.environ.setdefault("SCREENS_LIBRARY_PATH", os.path.join(_STATE, "library.json"))
os.environ.setdefault("SCREENS_USERS_PATH", os.path.join(_STATE, "users.json"))

import serve  # noqa: E402


class DeviceLogs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._saved = (serve.LOGS_DIR, serve._append_device_log)
        serve.LOGS_DIR = Path(tempfile.mkdtemp(prefix="device-logs-"))
        cls.httpd = serve.ThreadedServer(("127.0.0.1", 0), serve.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        serve.LOGS_DIR, serve._append_device_log = cls._saved

    def _post(self, body):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", "/api/logs", body=json.dumps(body), headers={"Content-Type": "application/json"})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r, json.loads(data)

    def test_the_upload_does_not_wait_for_storage(self):
        real = self._saved[1]

        def slow_append(target, data):
            time.sleep(0.5)                       # a slow gcsfuse append
            real(target, data)

        serve._append_device_log = slow_append
        try:
            entries = [{"time": 1, "level": "W", "tag": "T", "message": f"m{i}"} for i in range(3)]
            started = time.monotonic()
            r, got = self._post({"deviceId": "dev-slow", "appVersion": "0.2.26", "entries": entries})
            elapsed = time.monotonic() - started
            self.assertEqual((r.status, got), (200, {"ok": True, "wrote": 3}))
            self.assertLess(elapsed, 0.4)
            serve._DEVICE_LOG_QUEUE.join()
        finally:
            serve._append_device_log = real
        lines = (serve.LOGS_DIR / "dev-slow.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(x)["message"] for x in lines], ["m0", "m1", "m2"])
        self.assertEqual(json.loads(lines[0])["appVersion"], "0.2.26")

    def test_batches_stay_in_order_and_keep_the_cause(self):
        for n in range(5):
            self._post({"deviceId": "dev-order", "entries": [
                {"time": n, "level": "E", "tag": "T", "message": f"batch{n}", "cause": "boom" if n == 4 else None}]})
        serve._DEVICE_LOG_QUEUE.join()
        lines = [json.loads(x) for x in (serve.LOGS_DIR / "dev-order.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([x["message"] for x in lines], [f"batch{n}" for n in range(5)])
        self.assertEqual(lines[-1]["cause"], "boom")
        self.assertNotIn("cause", lines[0])

    def test_a_big_file_is_trimmed_to_its_newest_lines(self):
        target = serve.LOGS_DIR / "dev-big.jsonl"
        line = json.dumps({"message": "x" * 200}) + "\n"
        target.write_text(line * (serve._DEVICE_LOG_MAX_BYTES // len(line) + 50), encoding="utf-8")
        self._post({"deviceId": "dev-big", "entries": [{"message": "newest"}]})
        serve._DEVICE_LOG_QUEUE.join()
        text = target.read_text(encoding="utf-8")
        self.assertLess(len(text), serve._DEVICE_LOG_MAX_BYTES)
        self.assertTrue(text.startswith('{"message": "xx'))   # whole lines only
        self.assertEqual(json.loads(text.splitlines()[-1])["message"], "newest")


if __name__ == "__main__":
    unittest.main()
