"""Remote console for in-store Windows PCs (pc_console.py and its routes),
08/12/2026."""

import hashlib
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

import pc_console  # noqa: E402
import serve  # noqa: E402

# Other test files stub these on serve.Handler and then delete them, which
# removes the real methods for any test that runs later. Keep the real ones.
_REAL_AUTH = {n: serve.Handler.__dict__[n] for n in ("_current_user", "_require_perm")}

KEY = "A" * 43
OTHER = "B" * 43
PC = "web-test-store-ph-pc1"


def fp(key):
    return pc_console.fingerprint(hashlib.sha256(key.encode()).hexdigest())


def paired_hub():
    hub = pc_console.ConsoleHub()
    hub.poll(PC, KEY, "0.1.0", 0)
    hub.allow(PC, fp(KEY), "Ben")
    return hub


class Basics(unittest.TestCase):
    def test_fingerprint_matches_the_apps(self):
        h = hashlib.sha256(KEY.encode()).hexdigest()
        self.assertEqual(pc_console.fingerprint(h), f"{h[:4].upper()}-{h[4:8].upper()}")

    def test_keys(self):
        self.assertTrue(pc_console.valid_key(KEY))
        self.assertTrue(pc_console.valid_key("abc_DEF-" * 5 + "xyz"))
        self.assertFalse(pc_console.valid_key("A" * 42))
        self.assertFalse(pc_console.valid_key("A" * 42 + "="))
        self.assertFalse(pc_console.valid_key(None))

    def test_cap_text_keeps_whole_characters(self):
        text, cut = pc_console.cap_text("ab£", 3)
        self.assertEqual((text, cut), ("ab", True))
        self.assertEqual(pc_console.cap_text("ab£", 4), ("ab£", False))

    def test_clean_spec(self):
        self.assertEqual(pc_console.clean_spec({"command": " Get-Date "})[0],
                         {"kind": "run", "command": "Get-Date"})
        self.assertEqual(pc_console.clean_spec({"check": "system"})[0],
                         {"kind": "check", "check": "system"})
        self.assertEqual(pc_console.clean_spec({"action": "reboot"})[0],
                         {"kind": "action", "action": "reboot"})
        for bad in ({}, {"command": ""}, {"check": "nope"}, {"action": "format"},
                    {"command": "x", "check": "system"}, {"command": "x" * 8001}):
            self.assertIsNone(pc_console.clean_spec(bad)[0], bad)


class Pairing(unittest.TestCase):
    def test_unknown_key_waits_to_be_allowed(self):
        hub = pc_console.ConsoleHub()
        answer = hub.poll(PC, KEY, "0.1.0", 0)
        self.assertEqual(answer["status"], "pending")
        self.assertEqual(answer["fingerprint"], fp(KEY))
        self.assertEqual(hub.enqueue(PC, {"kind": "check", "check": "system"}, "Ben"), (None, "not_paired"))
        view = hub.view(PC, False)
        self.assertFalse(view["paired"])
        self.assertEqual([p["fingerprint"] for p in view["pending"]], [fp(KEY)])

    def test_allow_takes_the_code_shown_on_the_pc(self):
        hub = pc_console.ConsoleHub()
        hub.poll(PC, KEY, "0.1.0", 0)
        hub.poll(PC, OTHER, "0.1.0", 0)
        self.assertEqual(hub.allow(PC, "0000-0000", "Ben"), (None, "no_such_request"))
        done, err = hub.allow(PC, fp(KEY), "Ben")
        self.assertIsNone(err)
        self.assertEqual(hub.poll(PC, KEY, "0.1.0", 0)["status"], "ready")
        # The other key is still only a request.
        self.assertEqual(hub.poll(PC, OTHER, "0.1.0", 0)["status"], "pending")

    def test_only_the_allowed_key_counts_as_online(self):
        hub = paired_hub()
        t = 1_000_000.0
        hub.poll(PC, KEY, "0.1.0", 0, now=t)
        # A second key polls for hours; the allowed PC stays as last seen.
        hub.poll(PC, OTHER, "9.9.9", 0, now=t + 3600)
        view = hub.view(PC, False, now=t + 3600)
        self.assertEqual((view["online"], view["lastPollAt"], view["appVersion"]),
                         (False, t, "0.1.0"))
        self.assertEqual([p["fingerprint"] for p in view["pending"]], [fp(OTHER)])
        # The allowed PC polling doesn't hide the request...
        hub.poll(PC, KEY, "0.1.0", 0, now=t + 3601)
        self.assertEqual(len(hub.view(PC, False, now=t + 3601)["pending"]), 1)
        # ...but one not seen for 10 minutes goes.
        view = hub.view(PC, False, now=t + 3600 + pc_console.PENDING_SHOW_SEC + 1)
        self.assertEqual(view["pending"], [])

    def test_forget_stops_commands(self):
        hub = paired_hub()
        entry, _ = hub.enqueue(PC, {"kind": "check", "check": "logs"}, "Ben")
        self.assertTrue(hub.forget(PC, "Ben"))
        self.assertEqual(hub.poll(PC, KEY, "0.1.0", 0)["status"], "pending")
        statuses = {e["id"]: e["status"] for e in hub.view(PC, False)["entries"]}
        self.assertEqual(statuses[entry["id"]], "lost")


class Commands(unittest.TestCase):
    def test_run_and_result(self):
        hub = paired_hub()
        entry, err = hub.enqueue(PC, {"kind": "run", "command": "Get-Date"}, "Ben")
        self.assertIsNone(err)
        answer = hub.poll(PC, KEY, "0.1.0", 0)
        self.assertEqual(answer["commands"], [
            {"id": entry["id"], "kind": "run", "command": "Get-Date", "timeoutSec": 60}])
        # Handed out once only.
        self.assertEqual(hub.poll(PC, KEY, "0.1.0", 0)["commands"], [])
        ok, err = hub.result(PC, KEY, {"id": entry["id"], "exitCode": 0, "output": "Monday",
                                       "truncated": False, "durationMs": 120, "error": None})
        self.assertTrue(ok, err)
        got = hub.wait_result(PC, entry["id"], 0)
        self.assertEqual((got["status"], got["output"], got["by"]), ("done", "Monday", "Ben"))

    def test_only_the_paired_key_can_report(self):
        hub = paired_hub()
        entry, _ = hub.enqueue(PC, {"kind": "check", "check": "system"}, "Ben")
        self.assertEqual(hub.result(PC, OTHER, {"id": entry["id"], "output": "fake"}), (False, "not_paired"))

    def test_timeout_and_failure(self):
        hub = paired_hub()
        a, _ = hub.enqueue(PC, {"kind": "run", "command": "Start-Sleep 99"}, "Ben")
        b, _ = hub.enqueue(PC, {"kind": "run", "command": "exit 3"}, "Ben")
        hub.result(PC, KEY, {"id": a["id"], "exitCode": None, "output": "", "error": "Timed out after 60 s"})
        hub.result(PC, KEY, {"id": b["id"], "exitCode": 3, "output": ""})
        self.assertEqual(hub.wait_result(PC, a["id"], 0)["status"], "timeout")
        self.assertEqual(hub.wait_result(PC, b["id"], 0)["status"], "failed")

    def test_long_output_is_kept_in_full_in_memory_only(self):
        hub = paired_hub()
        entry, _ = hub.enqueue(PC, {"kind": "check", "check": "logs"}, "Ben")
        long = "x" * 10_000
        hub.result(PC, KEY, {"id": entry["id"], "exitCode": 0, "output": long})
        self.assertEqual(hub.full_output(PC, entry["id"]), long)
        on_disk = json.loads(hub.dump_if_dirty())
        kept = [e for e in on_disk["audit"][PC] if e["id"] == entry["id"]][0]
        self.assertEqual(len(kept["output"]), pc_console.AUDIT_OUTPUT_KEEP)
        self.assertTrue(kept["shortened"])

    def test_held_poll_wakes_when_a_command_arrives(self):
        hub = paired_hub()
        hub.view(PC, True)          # panel open
        got = {}

        def poll():
            got["answer"] = hub.poll(PC, KEY, "0.1.0", 10)

        t = threading.Thread(target=poll)
        start = time.monotonic()
        t.start()
        time.sleep(0.2)
        hub.enqueue(PC, {"kind": "check", "check": "events"}, "Ben")
        t.join(5)
        self.assertLess(time.monotonic() - start, 3)
        self.assertTrue(got["answer"]["open"])
        self.assertEqual(got["answer"]["commands"][0]["check"], "events")

    def test_closed_panel_answers_at_once(self):
        hub = paired_hub()
        start = time.monotonic()
        answer = hub.poll(PC, KEY, "0.1.0", 10)
        self.assertLess(time.monotonic() - start, 1)
        self.assertFalse(answer["open"])

    def test_screenshots_only_while_open(self):
        hub = paired_hub()
        jpeg = b"\xff\xd8\xff\xe0" + b"0" * 100
        self.assertEqual(hub.screenshot(PC, KEY, jpeg), "closed")
        hub.view(PC, True)
        self.assertIsNone(hub.screenshot(PC, KEY, jpeg))
        self.assertEqual(hub.latest_shot(PC)[0], jpeg)
        self.assertEqual(hub.screenshot(PC, OTHER, jpeg), "not_paired")

    def test_restart_marks_unanswered_commands_lost(self):
        hub = paired_hub()
        entry, _ = hub.enqueue(PC, {"kind": "check", "check": "system"}, "Ben")
        text = hub.dump_if_dirty()
        fresh = pc_console.ConsoleHub()
        fresh.load(text)
        self.assertTrue(fresh.is_paired(PC))
        got = [e for e in fresh.view(PC, False)["entries"] if e["id"] == entry["id"]][0]
        self.assertEqual(got["status"], "lost")


class Routes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._saved = (serve.OPERATOR_KEY, serve._console)
        for name, fn in _REAL_AUTH.items():
            setattr(serve.Handler, name, fn)
        serve.OPERATOR_KEY = "op-" + "k" * 40
        serve._console = pc_console.ConsoleHub()
        with serve._STATE_LOCK:
            serve._screens[PC] = {"deviceId": PC, "name": "PH.PC1"}
        cls.httpd = serve.ThreadedServer(("127.0.0.1", 0), serve.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        serve.OPERATOR_KEY, serve._console = cls._saved
        with serve._STATE_LOCK:
            serve._screens.pop(PC, None)

    def call(self, method, path, body=None, headers=None, raw=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        data = raw if raw is not None else (json.dumps(body) if body is not None else None)
        c.request(method, path, data, {"Content-Type": "application/json", **(headers or {})})
        r = c.getresponse()
        out = r.read()
        c.close()
        try:
            return r.status, json.loads(out)
        except ValueError:
            return r.status, out

    def op(self):
        return {"Authorization": f"Bearer {serve.OPERATOR_KEY}"}

    def test_end_to_end_with_the_operator_key(self):
        pc = {"X-Console-Key": KEY}
        status, answer = self.call("POST", "/api/console/poll", {"deviceId": PC, "appVersion": "0.1.0"}, pc)
        self.assertEqual((status, answer["status"]), (200, "pending"))
        # Nobody signed in, and the operator key can't allow a PC.
        self.assertEqual(self.call("GET", f"/api/console/{PC}")[0], 401)
        self.assertEqual(self.call("POST", f"/api/console/{PC}/pairing",
                                   {"action": "allow", "fingerprint": answer["fingerprint"]}, self.op())[0], 401)
        serve._console.allow(PC, answer["fingerprint"], "Ben")

        status, view = self.call("GET", f"/api/console/{PC}?watch=1", headers=self.op())
        self.assertEqual(status, 200)
        self.assertTrue(view["paired"] and view["open"])

        status, queued = self.call("POST", f"/api/console/{PC}/run", {"check": "system"}, self.op())
        self.assertEqual(status, 200)
        entry_id = queued["entry"]["id"]
        self.assertEqual(queued["entry"]["by"], "Operator key")

        status, answer = self.call("POST", "/api/console/poll", {"deviceId": PC, "waitSec": 0}, pc)
        self.assertEqual(answer["commands"][0]["id"], entry_id)
        status, _ = self.call("POST", "/api/console/result",
                              {"deviceId": PC, "id": entry_id, "exitCode": 0, "output": "Windows 11 Pro"}, pc)
        self.assertEqual(status, 200)

        jpeg = b"\xff\xd8\xff\xe0" + b"0" * 100
        status, _ = self.call("POST", f"/api/console/screenshot?deviceId={PC}", raw=jpeg,
                              headers={**pc, "Content-Type": "image/jpeg"})
        self.assertEqual(status, 200)
        status, shot = self.call("GET", f"/api/console/{PC}/screenshot", headers=self.op())
        self.assertEqual((status, shot), (200, jpeg))

        status, view = self.call("GET", f"/api/console/{PC}", headers=self.op())
        self.assertEqual(view["entries"][0]["output"], "Windows 11 Pro")

    def test_wrong_operator_key(self):
        self.assertEqual(self.call("GET", f"/api/console/{PC}",
                                   headers={"Authorization": "Bearer nope"})[0], 401)

    def test_unknown_pc_and_bad_key(self):
        self.assertEqual(self.call("POST", "/api/console/poll", {"deviceId": "web-nope"},
                                   {"X-Console-Key": KEY})[0], 404)
        self.assertEqual(self.call("POST", "/api/console/poll", {"deviceId": PC},
                                   {"X-Console-Key": "short"})[0], 400)


if __name__ == "__main__":
    unittest.main()
