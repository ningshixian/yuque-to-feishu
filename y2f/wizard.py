"""交互式配置向导：无 config 时一条命令生成。

只问必须人填的：飞书 App ID、每库语雀地址、飞书 Wiki 链接、预期篇数。
slug 从语雀地址自动推导，wiki token 从链接自动解析。
App Secret 永不进 config：向导不问、不写，运行时隐藏输入。
"""
import json
import os
import re
import urllib.parse

from .config import SLUG_RE

WIKI_TOKEN_RE = re.compile(r"^[A-Za-z0-9]{10,}$")


def parse_wiki_token(text):
    """从飞书 Wiki 链接或裸 token 解析 wiki_root_token，解析不了返回 ''。"""
    s = (text or "").strip()
    if not s:
        return ""
    if "://" in s or "/" in s:
        path = urllib.parse.urlparse(s).path if "://" in s else s
        parts = [p for p in path.split("/") if p]
        # .../wiki/<token> 或 .../wiki/<token>/... 取 wiki 后一段
        if "wiki" in parts:
            i = parts.index("wiki")
            if i + 1 < len(parts):
                s = parts[i + 1]
            else:
                return ""
        elif parts:
            s = parts[-1]
    s = s.split("?")[0].split("#")[0]
    return s if WIKI_TOKEN_RE.match(s) else ""


def slug_from_yuque_url(url):
    """语雀地址末段作 slug 建议；不合法字符替换为 -。"""
    path = urllib.parse.urlparse((url or "").strip()).path
    parts = [p for p in path.split("/") if p]
    raw = parts[-1] if parts else ""
    slug = re.sub(r"[^A-Za-z0-9._-]", "-", raw).strip("-._")
    if not slug or not SLUG_RE.match(slug) or ".." in slug:
        return ""
    return slug


def build_config(app_id, books, export_cmd="", import_cmd=""):
    return {
        "feishu": {"app_id": app_id.strip(), "secret_env": "FEISHU_APP_SECRET"},
        "books": books,
        "commands": {
            "export": export_cmd or
            "python3 ./wandao/<按你的 wandao 版本填写导出命令> --skip-attachments --out {out_dir} {yuque_url}",
            "import": import_cmd or
            "python3 ./wandao/<按你的 wandao 版本填写导入命令> --image-max-width {image_max_width} --src {src_dir} --wiki {wiki_root_token}",
        },
        "paths": {"export_dir": "./data/export", "processed_dir": "./data/processed",
                  "backup_dir": "./data/backups", "state_dir": "./state",
                  "wandao_dir": "./wandao"},
        "options": {"image_max_width": 760, "import_parallel": 3, "keep_backups": 2,
                    "min_formal_ratio": 0.5, "max_root_items": 5000},
        "cleanup": {"extra_wiki_root_token": "", "duplicate_title_keywords": [],
                    "delete_all_root_md": False},
    }


def run_wizard(config_path, input_fn=input, print_fn=print):
    """交互生成 config.json。返回 0 成功，1 用户取消/输入无效。"""
    print_fn("== 配置向导（App Secret 不在这里填，运行时隐藏输入，不落盘）==")
    if os.path.exists(config_path):
        ans = input_fn(f"{config_path} 已存在，覆盖？[y/N] ").strip().lower()
        if ans != "y":
            print_fn("已取消，未修改现有配置。")
            return 1
    app_id = input_fn("飞书自建应用 App ID（cli_ 开头）: ").strip()
    if not app_id.startswith("cli_") or len(app_id) < 8:
        print_fn("✗ App ID 形如 cli_xxxxxxxx，在飞书开放平台应用详情页复制。")
        return 1
    books, seen = [], set()
    print_fn("逐个添加知识库。建议先只加一个小库试迁，跑通再加其余。")
    while True:
        yuque = input_fn("语雀知识库地址（https://www.yuque.com/用户名/库名）: ").strip()
        if "yuque.com" not in yuque:
            print_fn("✗ 这不像语雀地址，检查后重填。")
            continue
        slug = slug_from_yuque_url(yuque)
        ans = input_fn(f"本地目录名 slug [{slug or '必填'}]: ").strip()
        slug = ans or slug
        if not slug or not SLUG_RE.match(slug) or ".." in slug:
            print_fn("✗ slug 只许字母数字 ._-，重填本库。")
            continue
        if slug in seen:
            print_fn(f"✗ slug {slug} 已用过，换一个。")
            continue
        wiki = input_fn("飞书 Wiki 首页链接（粘贴整条链接即可，自动解析 token）: ").strip()
        token = parse_wiki_token(wiki)
        if not token:
            print_fn("✗ 解析不出 Wiki token：打开目标 Wiki 首页，复制浏览器地址栏整条链接。")
            continue
        exp_raw = input_fn("预期文档篇数（语雀里数一下，删除熔断依据）: ").strip()
        try:
            expected = int(exp_raw)
            if expected <= 0:
                raise ValueError
        except ValueError:
            print_fn("✗ 篇数必须是正整数，重填本库。")
            continue
        books.append({"slug": slug, "yuque_url": yuque,
                      "wiki_root_token": token, "expected_docs": expected})
        seen.add(slug)
        print_fn(f"  ✓ 已加 {slug}（预期 {expected} 篇）")
        more = input_fn("再加一个库？[y/N] ").strip().lower()
        if more != "y":
            break
    print_fn("wandao 导出/导入命令模板：参数随 wandao 版本变化，先手动跑通单库命令再填。")
    print_fn("现在不填可直接回车，之后编辑 config.json 的 commands 段（preflight 会提醒）。")
    export_cmd = input_fn("export 命令模板（占位符 {out_dir} {yuque_url}，须含 --skip-attachments）: ").strip()
    import_cmd = input_fn("import 命令模板（占位符 {src_dir} {wiki_root_token} {image_max_width}）: ").strip()
    cfg = build_config(app_id, books, export_cmd, import_cmd)
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    try:
        os.chmod(config_path, 0o600)
    except OSError:
        pass
    print_fn(f"✓ 已生成 {config_path}（{len(books)} 个库，权限 600）")
    if not export_cmd or not import_cmd:
        print_fn("⚠ wandao 命令模板还是占位：按 README 手动跑通单库命令后填进 commands 段。")
    print_fn("下一步: python3 -m y2f preflight 体检，绿了再 python3 -m y2f all")
    return 0
