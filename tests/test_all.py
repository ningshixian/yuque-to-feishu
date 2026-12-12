"""离线测试：mock 飞书 API，零联网。运行: python3 -m unittest discover tests -v"""
import collections
import json
import os
import sys
import tempfile
import unittest
import urllib.parse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from y2f import convert, formula, preprocess, stages
from y2f.config import Config
from y2f.feishu import FeishuClient

# ---- mock 飞书 ----
# 正式库 rootA: 首页 + 60 篇文档 + attachments 污染子树(2 节点)
# 测试库 rootT: 首页 + A + B(子)
# 云盘根目录: md 源文件/中间文档/重复文档/正式库文档(须排除)/普通文件(保留)/同名前缀文件夹(保留)

def make_transport(formal_children=60, calls=None):
    calls = calls if calls is not None else []

    def node(token, obj, title, has_child=False):
        return {"node_token": token, "obj_token": obj, "obj_type": "docx",
                "title": title, "has_child": has_child}

    def transport(method, url, body, headers, timeout):
        path = urllib.parse.urlparse(url).path
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
        calls.append((method, path))
        def resp(obj, ctype="application/json"):
            return 200, ctype, json.dumps(obj).encode()
        if path.endswith("/auth/v3/tenant_access_token/internal"):
            return resp({"code": 0, "tenant_access_token": "tok"})
        if path.endswith("/wiki/v2/spaces/get_node"):
            t = q["token"]
            return resp({"code": 0, "data": {"node": dict(
                node(t, "rootobj-" + t, "首页", True), space_id="space-" + t)}})
        if "/wiki/v2/spaces/space-" in path and path.endswith("/nodes"):
            root = path.split("space-")[1].split("/")[0]
            parent = q.get("parent_node_token", "")
            if root == "rootT":
                items = {"rootT": [node("tA", "objA", "A", True)],
                         "tA": [node("tB", "objB", "B")]}.get(parent, [])
            elif parent == root:
                items = [node(f"{root}-n{i}", f"{root}-o{i}", f"Doc{i}")
                         for i in range(formal_children)]
                items.append(node("att1", "attobj1", "attachments", True))
            elif parent == "att1":
                items = [node("att2", "attobj2", "nested.md")]
            else:
                items = []
            return resp({"code": 0, "data": {"items": items, "has_more": False}})
        if "/docx/v1/documents/" in path and path.endswith("/blocks"):
            doc = path.split("/documents/")[1].split("/")[0]
            blocks = [{"block_id": "p", "block_type": 1, "children": ["t1", "c1"]},
                      {"block_id": "t1", "block_type": 2, "parent_id": "p",
                       "text": {"elements": [
                           {"text_run": {"content": "公式 $x^2 \\ $ 与 "}},
                           {"equation": {"content": "y=1 \\ "}}]}},
                      {"block_id": "c1", "block_type": 14, "parent_id": "p",
                       "code": {"elements": [{"text_run": {"content": "print('$a\\\\$')"}}]}}]
            if doc != "rootA-o0":
                blocks = blocks[:1]
            return resp({"code": 0, "data": {"items": blocks, "has_more": False}})
        if path.endswith("/drive/v1/files") and method == "GET":
            files = [
                {"token": "f1", "name": "Doc1.md", "type": "file"},
                {"token": "f6", "name": "my-own-notes.md", "type": "file"},
                {"token": "f2", "name": "wandao-import-x", "type": "docx"},
                {"token": "f3", "name": "Doc0", "type": "docx"},
                {"token": "f4", "name": "keep.pdf", "type": "file"},
                {"token": "f5", "name": "wandao-import-folder", "type": "folder"},
                {"token": "rootA-o0", "name": "Doc0", "type": "docx"},
            ]
            return resp({"code": 0, "data": {"files": files, "has_more": False}})
        if method in ("DELETE", "PATCH"):
            return resp({"code": 0, "data": {}})
        if "/drive/v1/medias/" in path:
            return 200, "image/png", b"\x89PNG"
        return resp({"code": 404, "msg": "not found"})

    return transport


def make_cfg(tmp, expected=60):
    raw = {"feishu": {"app_id": "cli_test"},
           "paths": {"export_dir": tmp + "/export", "processed_dir": tmp + "/processed",
                     "backup_dir": tmp + "/backups", "state_dir": tmp + "/state",
                     "wandao_dir": tmp + "/wandao"},
           "books": [{"slug": "a", "wiki_root_token": "rootA", "expected_docs": expected}],
           "cleanup": {"extra_wiki_root_token": "rootT"}}
    return Config(raw, base_dir=tmp)


class FormulaTest(unittest.TestCase):
    def test_is_bad(self):
        self.assertTrue(formula.is_bad("x \\ "))
        self.assertTrue(formula.is_bad("x \\"))
        self.assertFalse(formula.is_bad("x "))          # 普通尾随空格正常
        self.assertFalse(formula.is_bad("x \\\\ "))     # 双反斜杠不动
        self.assertFalse(formula.is_bad(""))

    def test_rebuild_literal_and_trailing(self):
        els = [{"text_run": {"content": "前 $a^2 \\ $ 后"}},
               {"equation": {"content": "b=1 \\ "}}]
        new, fixed = formula.rebuild_elements(els)
        self.assertEqual(fixed, 2)
        self.assertEqual(new[1], {"equation": {"content": "a^2"}})
        self.assertEqual(new[3], {"equation": {"content": "b=1"}})

    def test_rebuild_refuses_linked(self):
        els = [{"text_run": {"content": "$a\\$",
                             "text_element_style": {"link": {"url": "https://x"}}}}]
        new, fixed = formula.rebuild_elements(els)
        self.assertIsNone(new)

    def test_scan_skips_code(self):
        blk = {"block_type": 14, "code": {"elements": [
            {"text_run": {"content": "$a\\$"}}]}}
        self.assertEqual(formula.scan_block(blk), (0, 0))


class PreprocessTest(unittest.TestCase):
    def test_rules(self):
        stats = collections.Counter()
        src = "# 标题\n[hr]\n****\n**粗体**与$\\\\frac{1}{2}$和[yuqueinline](x)\n```\n**不动**\n```\n"
        out = preprocess.preprocess_text(src, stats)
        self.assertIn("# 标题", out)                    # 首个 H1 保留
        self.assertIn("\n---\n", out)
        self.assertIn("粗体与 $\\frac{1}{2}$和", out)  # 去粗/开公式补空格/双转义修复
        self.assertIn("[语雀内链](x)", out)
        self.assertIn("**不动**", out)                  # 代码块不碰


class ConvertTest(unittest.TestCase):
    def test_render(self):
        ctx = {"unknown_elements": 0, "unknown_blocks": collections.Counter()}
        blocks = [
            {"block_id": "p", "block_type": 1, "children": ["h", "t", "b", "o1", "o2", "im"]},
            {"block_id": "h", "block_type": 3, "parent_id": "p",
             "heading1": {"elements": [{"text_run": {"content": "标题"}}]}},
            {"block_id": "t", "block_type": 2, "parent_id": "p",
             "text": {"elements": [{"equation": {"content": "E=mc^2"}}]}},
            {"block_id": "b", "block_type": 12, "parent_id": "p",
             "bullet": {"elements": [{"text_run": {"content": "项"}}]}},
            {"block_id": "o1", "block_type": 13, "parent_id": "p",
             "ordered": {"elements": [{"text_run": {"content": "一"}}]}},
            {"block_id": "o2", "block_type": 13, "parent_id": "p",
             "ordered": {"elements": [{"text_run": {"content": "二"}}]}},
            {"block_id": "im", "block_type": 27, "parent_id": "p", "image": {"token": "T1"}},
        ]
        md = convert.render_blocks(blocks, ctx, lambda t: f"![](assets/{t}.png)",
                                   lambda t, n: n)
        for want in ["# 标题", "$E=mc^2$", "- 项", "1. 一", "2. 二", "![](assets/T1.png)"]:
            self.assertIn(want, md)


class CleanupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.calls = []
        self.cfg = make_cfg(self.tmp)
        stages.client = lambda cfg: FeishuClient(
            "cli_test", "secret", transport=make_transport(calls=self.calls),
            sleep=lambda s: None).auth()

    def deletes(self):
        return [c for c in self.calls if c[0] == "DELETE"]

    def test_dry_run_deletes_nothing(self):
        self.assertEqual(stages.stage_cleanup(self.cfg, yes=False), 0)
        self.assertEqual(self.deletes(), [])

    def test_yes_excludes_formal_and_keeps(self):
        self.assertEqual(stages.stage_cleanup(self.cfg, yes=True), 0)
        deleted = {c[1].rsplit("/", 1)[1] for c in self.deletes()}
        # f1 md源 / f2 中间 / f3 重复 / objA objB 测试库子节点
        self.assertEqual(deleted, {"f1", "f2", "f3", "objA", "objB"})
        self.assertNotIn("rootA-o0", deleted)   # 正式库文档排除
        self.assertNotIn("f4", deleted)         # 普通文件保留
        self.assertNotIn("f5", deleted)         # wandao-import 文件夹保留
        self.assertNotIn("f6", deleted)         # 与正式库无关的 .md 默认保留
        # 子节点先于父节点
        order = [c[1].rsplit("/", 1)[1] for c in self.deletes()]
        self.assertLess(order.index("objB"), order.index("objA"))

    def test_circuit_breaker_small_formal(self):
        stages.client = lambda cfg: FeishuClient(
            "cli_test", "secret",
            transport=make_transport(formal_children=2, calls=self.calls),
            sleep=lambda s: None).auth()
        self.assertEqual(stages.stage_cleanup(self.cfg, yes=True), 2)
        self.assertEqual(self.deletes(), [])


class RepairVerifyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.calls = []
        self.cfg = make_cfg(self.tmp)
        stages.client = lambda cfg: FeishuClient(
            "cli_test", "secret", transport=make_transport(calls=self.calls),
            sleep=lambda s: None).auth()

    def test_verify_counts(self):
        self.assertEqual(stages.stage_verify(self.cfg), 0)

    def test_repair_dry_run(self):
        self.assertEqual(stages.stage_repair(self.cfg, yes=False), 0)
        self.assertEqual([c for c in self.calls if c[0] in ("DELETE", "PATCH")], [])

    def test_repair_yes(self):
        self.assertEqual(stages.stage_repair(self.cfg, yes=True), 0)
        patches = [c for c in self.calls if c[0] == "PATCH"]
        deletes = [c[1].rsplit("/", 1)[1] for c in self.calls if c[0] == "DELETE"]
        self.assertEqual(len(patches), 1)                    # 1 个公式块
        self.assertEqual(set(deletes), {"attobj1", "attobj2"})  # 污染子树
        self.assertLess(deletes.index("attobj2"), deletes.index("attobj1"))  # 最深优先


class BackupTest(unittest.TestCase):
    def test_backup_writes_docs(self):
        tmp = tempfile.mkdtemp()
        cfg = make_cfg(tmp)
        stages.client = lambda c: FeishuClient(
            "cli_test", "secret", transport=make_transport(), sleep=lambda s: None).auth()
        self.assertEqual(stages.stage_backup(cfg), 0)
        dirs = [d for d in os.listdir(cfg.backup_dir) if d.startswith("feishu-")]
        self.assertEqual(len(dirs), 1)
        mds = os.listdir(os.path.join(cfg.backup_dir, dirs[0], "a"))
        self.assertGreaterEqual(len([m for m in mds if m.endswith(".md")]), 60)


if __name__ == "__main__":
    unittest.main()


class ConfigGuardTest(unittest.TestCase):
    def cfg(self, raw):
        return Config(raw, base_dir="/tmp")

    def test_secret_in_config_rejected(self):
        c = self.cfg({"feishu": {"app_id": "cli_x", "app_secret": "leak"},
                      "books": [{"slug": "a", "wiki_root_token": "t",
                                 "expected_docs": 1}]})
        self.assertTrue(any("密钥不许" in p for p in c.validate()))

    def test_slug_traversal_rejected(self):
        c = self.cfg({"feishu": {"app_id": "cli_x"},
                      "books": [{"slug": "../evil", "wiki_root_token": "t",
                                 "expected_docs": 1}]})
        self.assertTrue(any("slug 不合法" in p for p in c.validate()))

    def test_placeholder_and_circuit_params_rejected(self):
        c = self.cfg({"feishu": {"app_id": "cli_xxxxxxxxxxxxxxxx"},
                      "books": [{"slug": "a", "wiki_root_token": "<填>",
                                 "yuque_url": "https://www.yuque.com/<你>/a",
                                 "expected_docs": 1}],
                      "options": {"min_formal_ratio": 0},
                      "commands": {"export": "wandao <填命令> --skip-attachments"}})
        probs = c.validate()
        self.assertGreaterEqual(len(probs), 4)

    def test_circuit_breaker_expected_zero_blocks_execution(self):
        c = self.cfg({"books": [{"slug": "a", "expected_docs": 0}]})
        self.assertIsNone(stages.circuit_break(c, 5))            # 干跑放行
        self.assertIsNotNone(stages.circuit_break(c, 5, executing=True))

    def test_preprocess_rmtree_guard(self):
        with self.assertRaises(ValueError):
            preprocess.preprocess_book("/tmp/x/src", "/tmp/x")
