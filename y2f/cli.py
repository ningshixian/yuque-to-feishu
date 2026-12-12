import argparse
import sys

from . import stages
from .config import ConfigError, load_config
from .feishu import FeishuError


def main(argv=None):
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default="config.json", help="配置文件路径")
    common.add_argument("--book", default="", help="只跑指定 slug 的知识库（试迁用）")
    p = argparse.ArgumentParser(
        prog="y2f", parents=[common],
        description="语雀 → 飞书迁移流水线（删除类阶段默认干跑）",
        epilog="例: python3 -m y2f preflight / python3 -m y2f --book notes all / "
               "python3 -m y2f repair --one")
    sub = p.add_subparsers(dest="stage", required=True)
    sub.add_parser("preflight", parents=[common], help="环境/权限/配置检查").add_argument(
        "--offline", action="store_true", help="不联网，只查本地")
    sub.add_parser("export", parents=[common],
                   help="语雀导出（wandao 隔离登录态）").add_argument(
        "--allow-attachments", action="store_true", help="允许下载附件（可能卡死）")
    sub.add_parser("preprocess", parents=[common], help="公式/占位/图片预处理")
    sub.add_parser("import", parents=[common], help="导入飞书 Wiki（断点续跑）")
    sub.add_parser("verify", parents=[common],
                   help="逐库对账+污染/公式扫描（只读）").add_argument(
        "--strict", action="store_true", help="有问题时退出码非 0")
    r = sub.add_parser("repair", parents=[common], help="公式修复+污染清理（默认干跑）")
    r.add_argument("--yes", action="store_true", help="真执行")
    r.add_argument("--one", action="store_true", help="只修一块验证渲染（会真改一块）")
    c = sub.add_parser("cleanup", parents=[common], help="云盘副产品清理（默认干跑）")
    c.add_argument("--yes", action="store_true", help="真执行（进回收站）")
    sub.add_parser("backup", parents=[common], help="飞书回导出本地 Markdown")
    sub.add_parser("all", parents=[common],
                   help="一条命令跑完整流程（repair/cleanup 只干跑，确认后单独 --yes）")
    args = p.parse_args(argv)
    if getattr(args, "yes", False) and getattr(args, "one", False):
        print("✗ --yes 与 --one 不能同时用：先 --one 验证渲染，再 --yes 全修")
        return 2
    try:
        cfg = load_config(args.config)
        if args.book:
            cfg.books = [b for b in cfg.books
                         if isinstance(b, dict) and b.get("slug") == args.book]
            if not cfg.books:
                print(f"✗ config 里没有 slug={args.book} 的知识库")
                return 2
        problems = cfg.validate(need_feishu=args.stage not in ("preprocess",))
        if problems and args.stage != "preflight":
            for x in problems:
                print("配置问题:", x)
            return 1
        dispatch = {
            "preflight": lambda: stages.stage_preflight(cfg, offline=args.offline),
            "export": lambda: stages.stage_export(
                cfg, allow_attachments=args.allow_attachments),
            "preprocess": lambda: stages.stage_preprocess(cfg),
            "import": lambda: stages.stage_import(cfg),
            "verify": lambda: stages.stage_verify(cfg, strict=args.strict),
            "repair": lambda: stages.stage_repair(cfg, yes=args.yes, one=args.one),
            "cleanup": lambda: stages.stage_cleanup(cfg, yes=args.yes),
            "backup": lambda: stages.stage_backup(cfg),
            "all": lambda: stages.stage_all(cfg),
        }
        return dispatch[args.stage]()
    except (ConfigError, FeishuError) as e:
        print("✗", e)
        return 2
    except KeyboardInterrupt:
        print("\n已中断。已完成阶段有 manifest/断点状态，重跑同阶段即可续。")
        return 130


if __name__ == "__main__":
    sys.exit(main())
