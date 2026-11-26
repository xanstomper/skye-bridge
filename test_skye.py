#!/usr/bin/env python3
"""Integration tests for skye."""
import json
import os
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

_CFG_PATH = os.environ.get("SKYE_CONFIG") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "config.json"
)
with open(_CFG_PATH) as _f:
    CFG = json.load(_f)
PASSWORD = CFG["password"]
BASE = "http://127.0.0.1:%s" % CFG.get("port", "9123")
PUBLIC_URL = CFG.get("public_url", "")
_PU = urllib.parse.urlparse(PUBLIC_URL)
PUBLIC_ORIGIN = (_PU.scheme + "://" + _PU.netloc) if (_PU.scheme and _PU.netloc) else ""


def req(path, method="GET", data=None, headers=None):
    h = dict(headers or {})
    body = json.dumps(data).encode("utf-8") if data is not None else None
    if data is not None:
        h["Content-Type"] = "application/json"
    r = urllib.request.Request(BASE + path, data=body, headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            return resp.status, dict(resp.headers), resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode("utf-8")


class SkyeTests(unittest.TestCase):
    def auth_headers(self):
        return {"Authorization": "Bearer " + PASSWORD}

    def test_public_endpoints(self):
        s, _, b = req("/api/health")
        self.assertEqual(s, 200)
        j = json.loads(b)
        self.assertTrue(j["ok"])
        self.assertEqual(j["service"], "skye")
        self.assertIn("shell", j["runners"])

        s, _, _ = req("/api/info")
        self.assertEqual(s, 401)

        s, _, b = req("/api/info", headers=self.auth_headers())
        self.assertEqual(s, 200)
        self.assertIn("endpoints", json.loads(b))

        s, _, b = req("/llms.txt")
        self.assertEqual(s, 200)
        self.assertIn("/api/exec", b)
        self.assertNotIn(PASSWORD, b)

    def test_cors_and_auth_guards(self):
        if PUBLIC_ORIGIN:
            s, h, _ = req("/api/exec", "OPTIONS", headers={"Origin": PUBLIC_ORIGIN})
            self.assertEqual(s, 204)
            self.assertEqual(h.get("Access-Control-Allow-Origin"), PUBLIC_ORIGIN)

        s, h, _ = req("/api/exec", "OPTIONS", headers={"Origin": "https://untrusted.example"})
        self.assertEqual(s, 204)
        self.assertIsNone(h.get("Access-Control-Allow-Origin"))

        s, _, _ = req("/api/jobs")
        self.assertEqual(s, 401)

        s, _, _ = req("/api/exec", "POST", {"runner": "shell", "prompt": "echo x"}, {"Authorization": "Bearer wrong"})
        self.assertEqual(s, 401)

    def test_exec_sync_and_stdin_and_ansi(self):
        s, _, b = req(
            "/api/exec",
            "POST",
            {"runner": "shell", "prompt": "printf '\\033[32mok\\033[0m\\n'"},
            self.auth_headers(),
        )
        self.assertEqual(s, 200)
        j = json.loads(b)
        self.assertEqual(j["status"], "done")
        self.assertEqual(j["rc"], 0)
        self.assertEqual(j["output"], "ok\n")

        s, _, b = req(
            "/api/exec",
            "POST",
            {"runner": "shell", "prompt": "cat", "stdin": "skye_stdin_test"},
            self.auth_headers(),
        )
        self.assertEqual(s, 200)
        self.assertEqual(json.loads(b)["output"], "skye_stdin_test")

    def test_async_run_poll_offset_and_stop(self):
        s, _, b = req(
            "/api/run",
            "POST",
            {"runner": "shell", "prompt": "echo line1; sleep 5; echo line2"},
            self.auth_headers(),
        )
        self.assertEqual(s, 200)
        jid = json.loads(b)["id"]

        time.sleep(0.4)
        s, _, b = req("/api/job/%s?offset=0" % jid, headers=self.auth_headers())
        self.assertEqual(s, 200)
        j = json.loads(b)
        self.assertIn("line1", j["output"])
        self.assertGreaterEqual(j["next_offset"], len("line1"))

        s, _, _ = req("/api/stop/%s" % jid, "POST", headers=self.auth_headers())
        self.assertEqual(s, 200)

    def test_file_and_ls_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            fp = os.path.join(tmp, "sub", "hello.txt")
            s, _, b = req(
                "/api/file",
                "POST",
                {"path": fp, "content": "hello skye"},
                self.auth_headers(),
            )
            self.assertEqual(s, 200)
            self.assertTrue(json.loads(b)["ok"])

            s, _, b = req("/api/file?path=" + urllib.parse.quote(fp), headers=self.auth_headers())
            self.assertEqual(s, 200)
            self.assertEqual(json.loads(b)["content"], "hello skye")

            s, _, b = req("/api/ls?path=" + urllib.parse.quote(os.path.join(tmp, "sub")), headers=self.auth_headers())
            self.assertEqual(s, 200)
            names = [e["name"] for e in json.loads(b)["entries"]]
            self.assertEqual(names, ["hello.txt"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
