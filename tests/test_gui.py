"""GUI 接口测试：本机绑定、token、secret 不落盘、删除二次确认强制。零联网。"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from y2f import gui, stages


class GuiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg_path = os.path.join(self.tmp, "config.json")
        self.server, self.state = gui.make_server(self.cfg_path, port=0)
        self.port = self.server.server_address[1]
        self.t = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.t.start()
        self.orig = {n: getattr(stages, f"stage_{n}")
                     for n in ("repair", "cleanup", "verify")}
        self.calls = []
        for n in self.orig:
            setattr(stages, f"stage_{n}",
                    (lambda name: lambda cfg, **kw: self.calls.append((name, kw)) or 0)(n))

    def tearDown(self):
        for n, fn in self.orig.items():
            setattr(stages, f"stage_{n}", fn)
        self.server.shutdown()

    def req(self, method, path, body=None, token=True):
        r = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json",
                     **({"X-Y2F-Token": self.state.token} if token else {})})
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def wait_idle(self):
        for _ in range(100):
            if not self.state.running:
                return
            time.sleep(0.05)
        self.fail("job did not finish")

    def save(self):
        code, d = self.req("POST", "/api/config", {
            "app_id": "cli_test123456", "secret": "s3cr3t-value",
            "books": [{"yuque_url": "https://www.yuque.com/someone/notes",
                       "wiki_link": "https://my.feishu.cn/wiki/AbC123xYz9Qw",
                       "expected_docs": 10}]})
        self.assertEqual(code, 200, d)
        self.assertTrue(d["ok"], d)

    def test_bind_loopback_and_token_required(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        code, _ = self.req("GET", "/api/state", token=False)
        self.assertEqual(code, 401)
        code, d = self.req("GET", "/api/state")
        self.assertEqual(code, 200)
        self.assertFalse(d["config"]["exists"])

    def test_secret_not_on_disk(self):
        self.save()
        raw = open(self.cfg_path, encoding="utf-8").read()
        self.assertNotIn("s3cr3t-value", raw)
        self.assertEqual(self.state.secret, "s3cr3t-value")  # 只在内存
        # 日志脱敏
        self.state.log("leak s3cr3t-value here")
        self.assertNotIn("s3cr3t-value", json.dumps(self.state.events))

    def test_delete_requires_dry_run_first(self):
        self.save()
        code, d = self.req("POST", "/api/run",
                           {"stage": "cleanup", "confirm": True})
        self.assertEqual(code, 409)  # 没干跑过，服务端拒绝真删
        self.assertEqual(self.calls, [])
        code, d = self.req("POST", "/api/run", {"stage": "cleanup"})
        self.assertEqual(code, 200, d)
        self.wait_idle()
        self.assertEqual(self.calls, [("cleanup", {"yes": False})])  # 默认干跑
        code, d = self.req("POST", "/api/run",
                           {"stage": "cleanup", "confirm": True})
        self.assertEqual(code, 200, d)
        self.wait_idle()
        self.assertEqual(self.calls[-1], ("cleanup", {"yes": True}))

    def test_bad_config_rejected(self):
        code, d = self.req("POST", "/api/config", {
            "app_id": "nope",
            "books": [{"yuque_url": "https://example.com/x",
                       "wiki_link": "junk", "expected_docs": 0}]})
        self.assertFalse(d["ok"])
        self.assertFalse(os.path.exists(self.cfg_path))


if __name__ == "__main__":
    unittest.main()
