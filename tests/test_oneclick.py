"""一键流程测试：向导解析/生成、all 干跑保证与失败停点、CLI 无配置指引。"""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from y2f import cli, stages, wizard
from y2f.config import Config


class WizardParseTest(unittest.TestCase):
    def test_wiki_token_from_link(self):
        self.assertEqual(
            wizard.parse_wiki_token("https://my.feishu.cn/wiki/AbC123xYz9Qw"),
            "AbC123xYz9Qw")
        self.assertEqual(
            wizard.parse_wiki_token("https://my.feishu.cn/wiki/AbC123xYz9Qw?from=share"),
            "AbC123xYz9Qw")
        self.assertEqual(wizard.parse_wiki_token("AbC123xYz9Qw"), "AbC123xYz9Qw")
        self.assertEqual(wizard.parse_wiki_token("https://my.feishu.cn/wiki/"), "")
        self.assertEqual(wizard.parse_wiki_token("not a link!!"), "")
        self.assertEqual(wizard.parse_wiki_token(""), "")

    def test_slug_from_yuque(self):
        self.assertEqual(
            wizard.slug_from_yuque_url("https://www.yuque.com/someone/my-notes"),
            "my-notes")
        self.assertEqual(wizard.slug_from_yuque_url("https://www.yuque.com/a/"), "a")


class WizardRunTest(unittest.TestCase):
    def test_generates_config_without_secret(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "config.json")
        answers = iter([
            "cli_test123456",
            "https://www.yuque.com/someone/notes",
            "",  # slug 用推导值
            "https://my.feishu.cn/wiki/AbC123xYz9Qw",
            "42",
            "n", "", "",  # 不再加库，命令模板留空
        ])
        out = []
        rc = wizard.run_wizard(path, input_fn=lambda prompt="": next(answers),
                               print_fn=out.append)
        self.assertEqual(rc, 0)
        raw = json.load(open(path, encoding="utf-8"))
        self.assertEqual(raw["books"][0]["slug"], "notes")
        self.assertEqual(raw["books"][0]["wiki_root_token"], "AbC123xYz9Qw")
        self.assertEqual(raw["books"][0]["expected_docs"], 42)
        from y2f.config import _find_secret_keys
        self.assertEqual(_find_secret_keys(raw), [])
        # 生成的配置能过校验（除命令模板占位外）
        probs = Config(raw, base_dir=tmp).validate()
        self.assertTrue(all("commands." in p for p in probs), probs)

    def test_refuses_overwrite_without_confirm(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "config.json")
        open(path, "w").write("{}")
        rc = wizard.run_wizard(path, input_fn=lambda prompt="": "n",
                               print_fn=lambda *a: None)
        self.assertEqual(rc, 1)
        self.assertEqual(open(path).read(), "{}")


class StageAllTest(unittest.TestCase):
    def make_cfg(self):
        return Config({"feishu": {"app_id": "cli_test"},
                       "books": [{"slug": "a", "wiki_root_token": "rootA",
                                  "expected_docs": 1}]}, base_dir="/tmp")

    def test_all_never_yes_and_order(self):
        calls = []
        orig = {}
        for name in stages.STAGE_ORDER:
            orig[name] = getattr(stages, f"stage_{name}")
        try:
            for name in stages.STAGE_ORDER:
                def make(n):
                    def fn(cfg, **kw):
                        calls.append((n, kw))
                        return 0
                    return fn
                setattr(stages, f"stage_{name}", make(name))
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = stages.stage_all(self.make_cfg())
        finally:
            for name, fn in orig.items():
                setattr(stages, f"stage_{name}", fn)
        self.assertEqual(rc, 0)
        self.assertEqual([c[0] for c in calls], stages.STAGE_ORDER)
        for name, kw in calls:
            self.assertNotIn("yes", kw)  # all 绝不传 --yes
        self.assertIn("[8/8]", buf.getvalue())

    def test_all_stops_at_failure_with_hint(self):
        orig = {n: getattr(stages, f"stage_{n}") for n in stages.STAGE_ORDER}
        try:
            for name in stages.STAGE_ORDER:
                setattr(stages, f"stage_{name}",
                        (lambda rc: lambda cfg, **kw: rc)(1 if name == "import" else 0))
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = stages.stage_all(self.make_cfg())
        finally:
            for name, fn in orig.items():
                setattr(stages, f"stage_{name}", fn)
        self.assertEqual(rc, 1)
        out = buf.getvalue()
        self.assertIn("停在 [4/8] import", out)
        self.assertIn("python3 -m y2f import", out)  # 重跑指引
        self.assertIn("不会重做", out)


class CliNoConfigTest(unittest.TestCase):
    def test_missing_config_non_tty_guidance(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["--config", "/tmp/definitely-missing-y2f.json", "all"])
        self.assertEqual(rc, 2)
        self.assertIn("y2f init", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
