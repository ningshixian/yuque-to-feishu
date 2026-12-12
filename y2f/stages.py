"""流水线阶段：preflight → export → preprocess → import → verify → repair
→ cleanup → backup。每阶段可单独跑，写 manifest，失败给出可执行下一步。

删除/修改类阶段（repair/cleanup）默认干跑，--yes 才执行；manifest 先于
任何删除落盘；正式库文档 ID 全集永远排除在删除目标外；计数异常熔断。
"""
import collections
import concurrent.futures
import datetime
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time

from . import convert, formula, preprocess
from .feishu import KNOWN_TYPES, FeishuClient, FeishuError

REQUIRED_PERMISSIONS = [
    "drive:drive", "drive:file:upload", "docs:permission.member:create",
    "docs:document:import", "docx:document", "docx:document:write_only",
    "wiki:wiki", "wiki:node:create",
]

STAGE_ORDER = ["preflight", "export", "preprocess", "import",
               "verify", "repair", "cleanup", "backup"]
STAGE_LABELS = {"preflight": "体检", "export": "语雀导出", "preprocess": "预处理",
                "import": "导入飞书", "verify": "对账扫描", "repair": "公式修复（干跑）",
                "cleanup": "副产品清理（干跑）", "backup": "回导出备份"}
# 失败时给用户的下一步：修什么 + 重跑哪条
STAGE_HINTS = {
    "preflight": "按上面 ✗ 逐项修配置/权限，修完重跑: python3 -m y2f preflight",
    "export": "多半是 wandao 命令模板或语雀登录态问题。先手动跑通单库导出命令，"
              "改好 config.commands.export 后重跑: python3 -m y2f export"
              "（已导出的库自动跳过）",
    "preprocess": "检查 data/export 里该库导出是否完整，重跑: python3 -m y2f preprocess",
    "import": "检查飞书应用权限/Wiki 管理员/wandao 导入命令。重跑: python3 -m y2f import"
              "（已导入的库自动跳过，不会重复导入）",
    "verify": "对账发现待修项或飞书不可达。看上面报告，修复走 repair（先干跑），"
              "重跑: python3 -m y2f verify",
    "repair": "看上面失败项；先 repair --one 验证一块渲染，再 repair --yes。"
              "已修的块复跑不会重复改。",
    "cleanup": "看干跑清单逐项核对，确认后 cleanup --yes；删除进回收站可恢复，"
               "复跑干跑对账。",
    "backup": "看上面失败项（多为图片/附件下载失败），重跑: python3 -m y2f backup"
              "（图片硬链接复用上一份，不重下）。",
}

_progress_fn = None


def set_progress(fn):
    """GUI/外部进度回调：fn(event_dict)。None 恢复默认（只打印）。"""
    global _progress_fn
    _progress_fn = fn


def emit(kind, **kw):
    if _progress_fn:
        try:
            _progress_fn({"kind": kind, **kw})
        except Exception:
            pass


def stamp():
    return datetime.datetime.now().strftime("%Y%m%d-%H%M%S")


def write_manifest(cfg, stage, data):
    d = os.path.join(cfg.state_dir, "manifests")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"{stage}-{stamp()}-{os.getpid()}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, default=str)
    return path


def client(cfg):
    return FeishuClient(cfg.app_id, cfg.secret()).auth()


def collect_formal(cfg, cli):
    """正式库全集：{slug: nodes}、文档 ID 集、标题集、总节点数。"""
    per_book, objs, titles, total = {}, set(), set(), 0
    for b in cfg.books:
        _space, nodes = cli.collect_nodes(b["wiki_root_token"])
        per_book[b["slug"]] = nodes
        total += len(nodes)
        for n in nodes:
            if n.get("obj_token"):
                objs.add(n["obj_token"])
            if n.get("title"):
                titles.add(n["title"].strip())
        print(f"  {b['slug']}: {len(nodes)} 节点")
    return per_book, objs, titles, total


def circuit_break(cfg, total, executing=False):
    """正式库节点异常偏少 → 熔断。返回问题描述或 None。

    真执行删除/修复时 expected_docs 必须已填：没填就没有对账基准，
    熔断等于不存在，此时拒绝执行（干跑不受影响）。
    """
    expected = cfg.expected_docs_total()
    if executing and not expected:
        return ("expected_docs 未填（合计 0）：没有对账基准不许真执行删除/修复。"
                "在语雀数一下每库篇数填进 config 后再跑 --yes。干跑可先看清单。")
    if expected and total < expected * cfg.min_formal_ratio:
        return (f"正式库共 {total} 节点，低于预期文档数 {expected} 的 "
                f"{cfg.min_formal_ratio:.0%}，疑似权限/配置问题，中止，未做任何修改。")
    if total == 0:
        return "正式库节点数为 0，中止，未做任何修改。"
    return None


def local_md_count(book_dir):
    n = 0
    for dirpath, dirs, files in os.walk(book_dir):
        dirs[:] = [d for d in dirs if d not in ("attachments", "assets")]
        n += sum(1 for f in files if f.endswith(".md"))
    return n


# ---------------- preflight ----------------

def stage_preflight(cfg, offline=False):
    print("== preflight（逐项体检，✗ 必须修，⚠ 建议处理）==")
    problems = cfg.validate(need_feishu=True)
    for p in problems:
        print("  ✗", p)
    print(f"  Python {sys.version.split()[0]}")
    if sys.version_info < (3, 10):
        problems.append(f"Python {sys.version.split()[0]} 太旧，需要 3.10+")
        print("  ✗ Python 需要 3.10+")
    for stage in ("export", "import"):
        if not cfg.commands.get(stage):
            print(f"  ⚠ commands.{stage} 未配置，{stage} 阶段跑不了（见 README 填 wandao 命令）")
    tpl = cfg.commands.get("export", "")
    if tpl and "--skip-attachments" not in tpl:
        print("  ⚠ export 模板缺 --skip-attachments，附件下载可能卡死整库导出")
    tpl = cfg.commands.get("import", "")
    if tpl and "{image_max_width}" not in tpl and "760" not in tpl:
        print("  ⚠ import 模板未见图片宽度参数，建议 --image-max-width 760")
    if not cfg.expected_docs_total():
        print("  ⚠ expected_docs 合计为 0：repair/cleanup 真执行会被熔断拒绝，先数篇数填上")
    if os.environ.get(cfg.secret_env):
        print(f"  ✓ 环境变量 {cfg.secret_env} 已设置（不显示值）")
    else:
        print(f"  · {cfg.secret_env} 未设置，运行时隐藏输入 App Secret（正常）")
    try:
        free = shutil.disk_usage(cfg.base_dir).free
        print(f"  磁盘可用 {free / 1e9:.1f} GB" +
              ("  ⚠ 偏紧，图片多的库建议预留 5GB+" if free < 5e9 else ""))
    except OSError:
        pass
    browsers = ["/Applications/Google Chrome.app", "/Applications/Microsoft Edge.app",
                shutil.which("google-chrome") or "", shutil.which("chromium") or "",
                shutil.which("microsoft-edge") or ""]
    if any(b and os.path.exists(b) for b in browsers):
        print("  ✓ 检测到 Chrome/Edge（语雀隔离登录用）")
    else:
        print("  ⚠ 未检测到 Chrome/Edge，export 登录阶段需要装一个")
    print(f"  知识库 {len(cfg.books)} 个，预期文档合计 {cfg.expected_docs_total() or '未填'}")
    # wandao 补丁检查：blockquote 用 innerText 是已知公式空白 bug
    exporter = os.path.join(cfg.wandao_dir, "plugins/yuque/backend/export_yuque.py")
    if os.path.exists(exporter):
        src = open(exporter, encoding="utf-8", errors="replace").read()
        if "innerText" in src and "blockquote" in src:
            print("  ⚠ wandao 导出器疑似未打 blockquote 公式补丁（见 patches/），"
                  "引用块内公式会空白")
        else:
            print("  ✓ wandao 导出器未检出 innerText 引用块问题")
    else:
        print(f"  ⚠ 未找到 wandao 源码（{cfg.wandao_dir}），export/import 阶段需要它，"
              "克隆方式见 README")
    if offline:
        print("  （离线模式，未联网验证飞书）")
        return 1 if problems else 0
    if problems:
        print("先修配置再联网验证。")
        return 1
    print("  飞书应用需具备权限:", ", ".join(REQUIRED_PERMISSIONS))
    print("  且已启用机器人能力、已加为每个 Wiki 的管理员。")
    cli = client(cfg)
    print("  ✓ tenant token 获取成功")
    for b in cfg.books:
        _space, nodes = cli.collect_nodes(b["wiki_root_token"])
        print(f"  ✓ {b['slug']}: Wiki 可访问，{len(nodes)} 节点")
        if len(nodes) > 1:
            print(f"    ⚠ {b['slug']} 目标 Wiki 非空：重复导入会产生重复文档，"
                  "确认这是已迁过的库或换个空 Wiki")
    return 0


# ---------------- export / import（wandao 命令模板） ----------------

def _render_cmd(template, cfg, book, **extra):
    values = {"slug": book["slug"], "yuque_url": book.get("yuque_url", ""),
              "wiki_root_token": book.get("wiki_root_token", ""),
              "image_max_width": cfg.image_max_width, "state_dir": cfg.state_dir,
              "export_dir": cfg.export_dir, "processed_dir": cfg.processed_dir}
    values.update(extra)
    try:
        return [tok.format(**values) for tok in shlex.split(template)]
    except (KeyError, IndexError, ValueError) as e:
        raise FeishuError(f"命令模板占位符写错了: {e}（可用占位符 "
                          "{slug} {yuque_url} {out_dir} {src_dir} {wiki_root_token} "
                          "{image_max_width} {state_dir}）")


def _run_books(cfg, stage, template, guard):
    if not template:
        print(f"config.commands.{stage} 未配置。wandao 命令行参数随版本变化，"
              f"按 README 把你验证过的命令填成模板（占位符见 config.example.json）。")
        return 1
    state_path = os.path.join(cfg.state_dir, f"{stage}-state.json")
    os.makedirs(cfg.state_dir, exist_ok=True)
    done = {}
    if os.path.exists(state_path):
        try:
            done = json.load(open(state_path, encoding="utf-8"))
        except Exception:
            print(f"✗ 断点状态文件损坏: {state_path}（删掉它重跑本阶段，"
                  "注意 import 重跑可能重复导入，先 verify 对账）")
            return 1
    todo = [b for b in cfg.books if done.get(b["slug"]) != "done"]
    for b in cfg.books:
        if b not in todo:
            print(f"  {b['slug']}: 已完成，跳过（断点续跑；重跑删 {state_path} 对应项）")
    results = {}

    def run_one(book):
        cmd = _render_cmd(template, cfg, book,
                          out_dir=os.path.join(cfg.export_dir, book["slug"]),
                          src_dir=os.path.join(cfg.processed_dir, book["slug"]))
        shown = " ".join(cmd).replace(book.get("wiki_root_token", "\0"), "<wiki_token>")
        print(f"  {book['slug']}: {shown}", flush=True)
        env = dict(os.environ, WANDAO_DATA_DIR=os.path.join(cfg.state_dir, "wandao"),
                   FEISHU_APP_ID=cfg.app_id)
        if stage == "import":
            env[cfg.secret_env] = cfg.secret()  # 隐藏输入的密钥也要传给 wandao
        else:
            env.pop(cfg.secret_env, None)  # export 不需要密钥，不扩散给第三方进程
        try:
            r = subprocess.run(cmd, env=env)
        except FileNotFoundError:
            print(f"  {book['slug']}: 命令不存在: {cmd[0]}（检查 commands.{stage} 模板）")
            return book["slug"], 127
        if r.returncode == 0 and stage == "export":
            out = os.path.join(cfg.export_dir, book["slug"])
            if not os.path.isdir(out) or local_md_count(out) == 0:
                print(f"  {book['slug']}: 导出命令退出码 0 但 {out} 里没有 Markdown，"
                      "不记完成。检查 wandao 命令参数/登录态")
                return book["slug"], 1
        return book["slug"], r.returncode

    parallel = cfg.import_parallel if stage == "import" else 1
    with concurrent.futures.ThreadPoolExecutor(max_workers=parallel) as ex:
        futs = {ex.submit(run_one, b): b["slug"] for b in todo}
        for fut in concurrent.futures.as_completed(futs):
            slug = futs[fut]
            try:
                _slug, rc = fut.result()
            except Exception as e:
                print(f"  {slug}: 执行异常 {e}")
                rc = 1
            results[slug] = rc
            emit("book_done", stage=stage, slug=slug, rc=rc,
                 done=len(results), total=len(todo))
            print(f"  [{stage} {len(results)}/{len(todo)}] {slug} "
                  + ("✓" if rc == 0 else f"✗ rc={rc}"), flush=True)
            if rc == 0:
                done[slug] = "done"
                with open(state_path, "w", encoding="utf-8") as f:
                    json.dump(done, f, ensure_ascii=False, indent=2)
    failed = [s for s, rc in results.items() if rc != 0]
    write_manifest(cfg, stage, {"results": results, "failed": failed})
    if failed:
        print(f"失败: {failed}。修好后重跑本阶段，已完成的库自动跳过。")
        return 1
    print(f"{stage} 全部完成。")
    return 0


def stage_export(cfg, allow_attachments=False):
    print("== export（语雀 → 本地 Markdown，经 wandao 隔离登录态）==")
    template = cfg.commands.get("export", "")
    if template and "--skip-attachments" not in template and not allow_attachments:
        print("✗ export 命令模板缺 --skip-attachments：附件下载会卡死整库导出，"
              "且去掉 --download-attachments 无效（默认 true）。"
              "加上该开关，或明确传 --allow-attachments。")
        return 1
    return _run_books(cfg, "export", template, None)


def stage_import(cfg):
    print("== import（本地 Markdown → 飞书 Wiki，经自建应用 OpenAPI）==")
    template = cfg.commands.get("import", "")
    if template and "{image_max_width}" not in template and "760" not in template:
        print(f"⚠ import 命令模板未见图片宽度参数：默认 1460px 在飞书排版差，"
              f"建议 --image-max-width {cfg.image_max_width}")
    print("⚠ 导入非幂等：重复导入同一库会产生重复文档。断点状态在 state/，"
          "确认目标 Wiki 为空或已对账后再跑。")
    return _run_books(cfg, "import", template, None)


# ---------------- preprocess ----------------

def stage_preprocess(cfg):
    print("== preprocess ==")
    all_stats = {}
    for b in cfg.books:
        src = os.path.join(cfg.export_dir, b["slug"])
        if not os.path.isdir(src):
            print(f"  {b['slug']}: 导出目录不存在 {src}，先跑 export")
            return 1
        stats = preprocess.preprocess_book(src, os.path.join(cfg.processed_dir, b["slug"]))
        all_stats[b["slug"]] = dict(stats)
        print(f"  {b['slug']}: md {stats['md_files']}，改文件 {stats['files_changed']}，"
              f"图片转PNG {stats['images_converted']}（失败 {stats['images_convert_failed']}）")
    write_manifest(cfg, "preprocess", all_stats)
    return 0


# ---------------- verify ----------------

def attachments_subtree(nodes):
    """attachments 污染节点及其全部子孙（最深优先排序）。"""
    by_parent = collections.defaultdict(list)
    for n in nodes:
        by_parent[n.get("_parent", "")].append(n)
    bad, stack = [], [n for n in nodes if (n.get("title") or "").strip().lower() == "attachments"]
    seen = set()
    while stack:
        n = stack.pop()
        if n["node_token"] in seen:
            continue
        seen.add(n["node_token"])
        bad.append(n)
        stack.extend(by_parent.get(n["node_token"], []))
    return sorted(bad, key=lambda n: -n.get("_depth", 0))


def stage_verify(cfg, strict=False):
    print("== verify（逐库对账 + 污染/公式扫描，只读）==")
    cli = client(cfg)
    per_book, _objs, _titles, total = collect_formal(cfg, cli)
    report, problems = {}, 0
    for b in cfg.books:
        nodes = per_book[b["slug"]]
        pollution = attachments_subtree(nodes)
        docs = [n for n in nodes if n.get("obj_type") == "docx" and n.get("obj_token")
                and n not in pollution]
        local_dir = os.path.join(cfg.processed_dir, b["slug"])
        if not os.path.isdir(local_dir):
            local_dir = os.path.join(cfg.export_dir, b["slug"])
        local = local_md_count(local_dir) if os.path.isdir(local_dir) else None
        bad_eq = literal = 0
        for n in docs:
            for blk in cli.doc_blocks(n["obj_token"]):
                x, y = formula.scan_block(blk)
                bad_eq += x
                literal += y
        titles = collections.Counter((n.get("title") or "").strip() for n in docs)
        dups = {t: c for t, c in titles.items() if c > 1}
        report[b["slug"]] = {"nodes": len(nodes), "docs": len(docs), "local_md": local,
                             "attachments_pollution": len(pollution),
                             "invalid_equations": bad_eq, "literal_formulas": literal,
                             "duplicate_titles": dups}
        print(f"  {b['slug']}: 节点{len(nodes)} 文档{len(docs)} 本地md {local} "
              f"污染{len(pollution)} 无效公式{bad_eq} 字面残留{literal} 重名{len(dups)}")
        problems += len(pollution) + bad_eq + literal
        if local is not None and local != len(docs):
            print(f"    ⚠ 本地 {local} ≠ 飞书文档 {len(docs)}（目录/首页节点会造成合理差额，"
                  "结合 expected_docs 人工判断）")
    write_manifest(cfg, "verify", report)
    if problems:
        print(f"共 {problems} 处待修，跑 repair（默认干跑）看清单。")
    else:
        print("✓ 无污染、无无效公式、无字面残留。")
    return 1 if (strict and problems) else 0


# ---------------- repair ----------------

def stage_repair(cfg, yes=False, one=False):
    print("== repair（公式修复 + attachments 污染清理）==" + ("" if yes or one else "（干跑）"))
    cli = client(cfg)
    per_book, _objs, _titles, total = collect_formal(cfg, cli)
    if (msg := circuit_break(cfg, total, executing=yes or one)):
        print("✗", msg)
        return 2
    patch_jobs, delete_jobs, skipped = [], [], []
    for b in cfg.books:
        nodes = per_book[b["slug"]]
        for n in attachments_subtree(nodes):
            if n.get("_depth", 0) == 0:
                continue  # 根节点删不掉（1061001），跳过
            delete_jobs.append({"slug": b["slug"], "title": n.get("title"),
                                "node_token": n["node_token"], "obj_token": n.get("obj_token"),
                                "obj_type": n.get("obj_type"), "depth": n.get("_depth", 0)})
        pollution_tokens = {n["node_token"] for n in attachments_subtree(nodes)}
        for n in nodes:
            if n.get("obj_type") != "docx" or not n.get("obj_token") \
                    or n["node_token"] in pollution_tokens:
                continue
            for blk in cli.doc_blocks(n["obj_token"]):
                if blk.get("block_type") == 14:
                    continue
                if isinstance(blk.get("equation"), dict) and \
                        formula.is_bad(blk["equation"].get("content", "")):
                    skipped.append((b["slug"], n.get("title"), blk.get("block_id")))
                    continue
                arrays = formula.block_element_arrays(blk)
                if not arrays:
                    continue
                if len(arrays) != 1:
                    if any(formula.scan_block(blk)):
                        skipped.append((b["slug"], n.get("title"), blk.get("block_id")))
                    continue
                new, fixed = formula.rebuild_elements(arrays[0])
                if new is None and any(formula.scan_block(blk)):
                    skipped.append((b["slug"], n.get("title"), blk.get("block_id")))
                elif fixed:
                    patch_jobs.append({"slug": b["slug"], "title": n.get("title"),
                                       "doc": n["obj_token"], "block": blk["block_id"],
                                       "fixed": fixed, "original": arrays[0], "new": new})
    print(f"  公式待修 {sum(j['fixed'] for j in patch_jobs)} 处 / {len(patch_jobs)} 块；"
          f"污染节点待删 {len(delete_jobs)}；无法安全重建跳过 {len(skipped)}")
    for j in patch_jobs[:50]:
        print(f"   待修公式: {j['slug']}《{j['title']}》{j['fixed']} 处")
    if len(patch_jobs) > 50:
        print(f"   …其余 {len(patch_jobs) - 50} 块见 manifest")
    for j in delete_jobs:
        print(f"   待删污染节点: {j['slug']}《{j['title']}》")
    for s in skipped[:20]:
        print("   跳过（人工看）:", s)
    if not (yes or one):
        path = write_manifest(cfg, "repair-dryrun",
                              {"patch": patch_jobs, "delete": delete_jobs,
                               "skipped": skipped})
        print("干跑清单已落盘:", path)
        print("干跑，未修改。先修一块验证渲染: repair --one；确认后 repair --yes")
        return 0
    if skipped:
        print(f"⚠ {len(skipped)} 块无法安全重建将跳过，其余照常修复，清单见 manifest。")
    todo_patch = patch_jobs[:1] if one else patch_jobs
    todo_delete = [] if one else delete_jobs
    path = write_manifest(cfg, "repair", {"patch": todo_patch, "delete": todo_delete,
                                          "skipped": skipped})
    print("修复清单已落盘:", path)
    ok = fail = unknown = 0
    for j in todo_patch:
        good, msg = cli.patch_block_elements(j["doc"], j["block"], j["new"])
        if good:
            ok += 1
        else:
            fail += 1
            print(f"  修块失败 {j['slug']}《{j['title']}》: {msg}")
            if ok == 0:
                print("首块即失败，中止其余。")
                break
        time.sleep(0.4)
    for j in sorted(todo_delete, key=lambda x: -x["depth"]):
        if j["obj_token"] and j["obj_type"] in KNOWN_TYPES:
            status, msg = cli.delete_file(j["obj_token"], j["obj_type"])
        else:
            status, msg = "fail", "未知类型节点"
        if status == "ok":
            ok += 1
        elif status == "unknown":
            unknown += 1
            print("  delete?", j["title"], msg)
        else:
            fail += 1
            print("  delete失败", j["title"], msg)
        time.sleep(0.1)
    print(f"结果: 成功{ok} 失败{fail} 待复查{unknown} 跳过{len(skipped)}。复跑 verify 对账。")
    return 3 if (fail or skipped) else 0


# ---------------- cleanup ----------------

def classify_root(files, formal_objs, formal_titles, keywords, delete_all_md=False):
    targets, keep, excluded = [], [], 0
    for f in files:
        token, name, typ = f.get("token"), (f.get("name") or ""), f.get("type")
        if token in formal_objs:
            excluded += 1
            continue
        cat = None
        if typ == "file" and name.lower().endswith(".md") and (
                delete_all_md or name[:-3].strip() in formal_titles
                or name.strip().lower() == "attachments.md"):
            cat = "md源文件"
        elif name.startswith("wandao-import") and typ in ("doc", "docx", "file"):
            cat = "wandao-import中间文档"
        elif typ in ("doc", "docx") and (name.strip() in formal_titles
                                         or name.strip().lower() == "attachments"
                                         or any(k in name for k in keywords)):
            cat = "重复文档"
        if cat and token and typ in KNOWN_TYPES:
            targets.append({"token": token, "name": name, "type": typ, "cat": cat})
        else:
            keep.append(f)
    return targets, keep, excluded


def stage_cleanup(cfg, yes=False):
    print("== cleanup（云盘根目录副产品 + 额外测试 Wiki）==" + ("" if yes else "（干跑）"))
    cli = client(cfg)
    _per, formal_objs, formal_titles, total = collect_formal(cfg, cli)
    print(f"  正式库共 {total} 节点，{len(formal_objs)} 个文档 ID（删除目标永远排除）")
    if (msg := circuit_break(cfg, total, executing=yes)):
        print("✗", msg)
        return 2
    extra_targets = []
    if cfg.extra_wiki_root:
        _s, nodes = cli.collect_nodes(cfg.extra_wiki_root)
        print(f"  额外 Wiki: {len(nodes)} 节点")
        if len(nodes) > 100:
            print("✗ 额外 Wiki 节点数超预期（>100），疑似配错正式库，中止。")
            return 2
        if any(n.get("obj_token") in formal_objs for n in nodes):
            print("✗ 额外 Wiki 与正式库文档重合，中止。")
            return 2
        extra_targets = sorted([n for n in nodes if n.get("_depth", 0) > 0],
                               key=lambda n: -n.get("_depth", 0))
        if len(extra_targets) < len(nodes):
            print("  首页根节点跳过（删文档接口删不掉，留空壳，界面手动删空间）。")
    files = cli.drive_root_files()
    print(f"  云盘根目录共 {len(files)} 项")
    if len(files) > cfg.max_root_items:
        print(f"✗ 根目录项数超过熔断线 {cfg.max_root_items}，中止。先人工盘点。")
        return 2
    targets, keep, excluded = classify_root(files, formal_objs, formal_titles,
                                            cfg.duplicate_keywords,
                                            cfg.delete_all_root_md)
    cats = collections.Counter(t["cat"] for t in targets)
    print(f"  待删 {len(targets)} 项 {dict(cats)}；排除正式库 {excluded}；保留 {len(keep)}")
    for t in targets[:200]:
        print(f"   待删[{t['cat']}]: [{t['type']}] {t['name']}")
    if len(targets) > 200:
        print(f"   …其余 {len(targets) - 200} 项见 manifest")
    for f in keep[:100]:
        print(f"   保留: [{f.get('type')}] {f.get('name')}")
    total_del = len(targets) + len(extra_targets)
    if not yes:
        path = write_manifest(cfg, "cleanup-dryrun", {"root": targets, "extra_wiki": [
            {"title": n.get("title"), "node_token": n["node_token"]}
            for n in extra_targets]})
        print("干跑清单已落盘:", path)
        print(f"干跑，未删除。待删共 {total_del} 项。逐项核对上面清单，"
              "确认无误后 cleanup --yes（根目录与正式库无关的 .md 默认保留；"
              "确信全是副产品可在 config.cleanup.delete_all_root_md 打开）")
        return 0
    path = write_manifest(cfg, "cleanup", {"root": targets, "extra_wiki": [
        {"title": n.get("title"), "node_token": n["node_token"],
         "obj_token": n.get("obj_token"), "obj_type": n.get("obj_type")}
        for n in extra_targets]})
    print("删除清单已落盘:", path)
    ok = fail = unknown = 0

    def do_delete(token, typ, label):
        nonlocal ok, fail, unknown
        if not token or typ not in KNOWN_TYPES:
            fail += 1
            print("  跳过未知类型:", label, typ)
            return
        status, msg = cli.delete_file(token, typ)
        if status == "ok":
            ok += 1
        elif status == "unknown":
            unknown += 1
            print("  delete?", label, msg)
        else:
            fail += 1
            print("  delete失败", label, msg)
        time.sleep(0.1)

    for n in extra_targets:
        do_delete(n.get("obj_token"), n.get("obj_type"), n.get("title"))
    t0 = time.time()
    for i, t in enumerate(targets, 1):
        do_delete(t["token"], t["type"], t["name"])
        if i % 20 == 0 or i == len(targets):
            print(f"  进度 {i}/{len(targets)} 成功{ok} 失败{fail} 待复查{unknown} "
                  f"已用{int(time.time() - t0)}s", flush=True)
    print(f"删除结果: 成功{ok} 失败{fail} 待复查{unknown} / 共{total_del}。"
          "复跑干跑对账（删除进回收站，可恢复）。")
    return 3 if fail else 0


# ---------------- backup ----------------

EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif",
       "image/webp": ".webp", "image/bmp": ".bmp", "image/svg+xml": ".svg"}


def _safe_name(title):
    s = re.sub(r'[/\\:*?"<>|]', "_", (title or "未命名").strip()).strip(". ")
    return s[:120] or "未命名"


def stage_backup(cfg):
    print("== backup（飞书 → 本地 Markdown+图片，保留最近 "
          f"{cfg.keep_backups} 份）==")
    cli = client(cfg)
    os.makedirs(cfg.backup_dir, exist_ok=True)
    name = "feishu-" + datetime.date.today().strftime("%Y%m%d")
    if os.path.exists(os.path.join(cfg.backup_dir, name)):
        name += "-" + datetime.datetime.now().strftime("%H%M%S")
    tmp = os.path.join(cfg.backup_dir, ".tmp-" + name)
    if os.path.exists(tmp):
        shutil.rmtree(tmp)
    os.makedirs(tmp)
    existing = sorted(d for d in os.listdir(cfg.backup_dir)
                      if re.fullmatch(r"feishu-\d{8}(-\d{4})?", d)
                      and os.path.isdir(os.path.join(cfg.backup_dir, d)))
    prev_assets = {}
    if existing:
        for b in cfg.books:
            adir = os.path.join(cfg.backup_dir, existing[-1], b["slug"], "assets")
            if os.path.isdir(adir):
                for fn in os.listdir(adir):
                    prev_assets.setdefault(fn.rsplit(".", 1)[0], os.path.join(adir, fn))
        print(f"  上一份 {existing[-1]}，可复用图片 {len(prev_assets)} 张（硬链接，不重下载）")
    stats, failures, manifest = collections.Counter(), [], []
    for b in cfg.books:
        _s, nodes = cli.collect_nodes(b["wiki_root_token"])
        print(f"  {b['slug']}: {len(nodes)} 节点")
        stats["nodes"] += len(nodes)
        book_dir = os.path.join(tmp, b["slug"])
        assets_dir = os.path.join(book_dir, "assets")
        attach_dir = os.path.join(book_dir, "attachments")
        os.makedirs(assets_dir, exist_ok=True)
        used, img_cache = set(), {}

        def image_ref(token, assets_dir=assets_dir, img_cache=img_cache, slug=b["slug"]):
            if not token:
                return "<!-- 图片无 token -->"
            if token in img_cache:
                return img_cache[token]
            prev = prev_assets.get(token)
            if prev and os.path.exists(prev):
                fn = os.path.basename(prev)
                dst = os.path.join(assets_dir, fn)
                if not os.path.exists(dst):
                    try:
                        os.link(prev, dst)
                    except OSError:
                        shutil.copy2(prev, dst)
                stats["images_reused"] += 1
                ref = f"![](assets/{fn})"
            else:
                safe_tok = re.sub(r"[^A-Za-z0-9._-]", "_", token)
                tmpf = os.path.join(assets_dir, safe_tok + ".part")
                import urllib.parse as _up
                ctype, err = cli.download(
                    f"/drive/v1/medias/{_up.quote(token, safe='')}/download", tmpf)
                if ctype:
                    fn = safe_tok + EXT.get(ctype.split(";")[0].strip(), ".bin")
                    os.replace(tmpf, os.path.join(assets_dir, fn))
                    stats["images_downloaded"] += 1
                    ref = f"![](assets/{fn})"
                else:
                    if os.path.exists(tmpf):
                        os.remove(tmpf)
                    stats["images_failed"] += 1
                    failures.append(f"图片 {slug} {token}: {err}")
                    ref = "<!-- 图片下载失败 -->"
            img_cache[token] = ref
            return ref

        def file_ref(token, fname, attach_dir=attach_dir, slug=b["slug"]):
            if not token:
                return "<!-- 附件无 token -->"
            os.makedirs(attach_dir, exist_ok=True)
            fn = _safe_name(fname or token)
            dst = os.path.join(attach_dir, fn)
            if not os.path.exists(dst):
                import urllib.parse as _up
                ctype, err = cli.download(
                    f"/drive/v1/files/{_up.quote(token, safe='')}/download", dst + ".part")
                if ctype:
                    os.replace(dst + ".part", dst)
                    stats["files_downloaded"] += 1
                else:
                    if os.path.exists(dst + ".part"):
                        os.remove(dst + ".part")
                    stats["files_failed"] += 1
                    failures.append(f"附件 {slug} {fname} {token}: {err}")
                    return f"<!-- 附件下载失败 {fname} token={token} -->"
            return f"[{fname or fn}](attachments/{fn})"

        for n in nodes:
            title = n.get("title") or "未命名"
            if n.get("obj_type") != "docx" or not n.get("obj_token"):
                stats["skipped_non_docx"] += 1
                continue
            base = _safe_name(title)
            fname, i = base + ".md", 2
            while fname in used:
                fname = f"{base} ({i}).md"
                i += 1
            used.add(fname)
            try:
                ctx = {"unknown_elements": 0, "unknown_blocks": collections.Counter()}
                md = convert.render_blocks(cli.doc_blocks(n["obj_token"]), ctx,
                                           image_ref, file_ref)
                stats["unknown_elements"] += ctx["unknown_elements"]
                for bt, c in ctx["unknown_blocks"].items():
                    stats[f"unknown_block_{bt}"] += c
                with open(os.path.join(book_dir, fname), "w", encoding="utf-8") as f:
                    f.write(f"# {title}\n\n" + md)
                stats["docs"] += 1
                manifest.append({"slug": b["slug"], "title": title,
                                 "node": n["node_token"], "file": fname})
            except Exception as e:
                stats["docs_failed"] += 1
                failures.append(f"文档 {b['slug']}《{title}》: {e}")
            time.sleep(0.05)
    with open(os.path.join(tmp, "_manifest.jsonl"), "w", encoding="utf-8") as f:
        for m in manifest:
            f.write(json.dumps(m, ensure_ascii=False) + "\n")
    with open(os.path.join(tmp, "_summary.json"), "w", encoding="utf-8") as f:
        json.dump({"date": name, "stats": dict(stats), "failures": failures[:50]},
                  f, ensure_ascii=False, indent=2)
    final = os.path.join(cfg.backup_dir, name)
    os.replace(tmp, final)
    write_manifest(cfg, "backup", {"dir": final, "stats": dict(stats),
                                   "failures": failures[:50]})
    print(f"  备份完成: {final}")
    print(f"  节点{stats['nodes']} 文档{stats['docs']} 失败{stats['docs_failed']} "
          f"非docx跳过{stats['skipped_non_docx']} "
          f"图片复用{stats['images_reused']} 新下载{stats['images_downloaded']} "
          f"失败{stats['images_failed']}")
    for x in failures[:20]:
        print("  失败:", x)
    expected = cfg.expected_docs_total()
    healthy = stats["docs_failed"] == 0 and (not expected or stats["docs"] >= expected * 0.9)
    if healthy:
        dirs = sorted(d for d in os.listdir(cfg.backup_dir)
                      if re.fullmatch(r"feishu-\d{8}(-\d{4})?", d)
                      and os.path.isdir(os.path.join(cfg.backup_dir, d)))
        trash = os.path.expanduser("~/.Trash")
        for old in dirs[:-cfg.keep_backups] if len(dirs) > cfg.keep_backups else []:
            dst = os.path.join(trash, old + "-" + datetime.datetime.now().strftime("%H%M%S"))
            if os.path.isdir(trash):
                shutil.move(os.path.join(cfg.backup_dir, old), dst)
                print(f"  旧备份移入废纸篓: {old}")
            else:
                print(f"  旧备份待手动删（无废纸篓目录）: {old}")
        print("  保留:", dirs[-cfg.keep_backups:])
    else:
        print("  导出未达标，不轮换旧备份。先看上面失败项。")
    return 0 if healthy else 3


def stage_all(cfg):
    """一条命令跑完整流程。repair/cleanup 只干跑：看完清单单独 --yes，
    不给 all 绕过人工确认的机会。失败停在当前阶段并给修复指引，
    已完成阶段/库靠断点状态跳过，重跑 all 即可续。"""
    books = "、".join(b["slug"] for b in cfg.books)
    print(f"== 一键全流程：{len(cfg.books)} 个库（{books}），共 {len(STAGE_ORDER)} 阶段 ==")
    print("repair/cleanup 在 all 里只干跑出清单，绝不自动删除；确认后单独 --yes。")
    fns = {"preflight": lambda: stage_preflight(cfg),
           "export": lambda: stage_export(cfg),
           "preprocess": lambda: stage_preprocess(cfg),
           "import": lambda: stage_import(cfg),
           "verify": lambda: stage_verify(cfg),
           "repair": lambda: stage_repair(cfg),
           "cleanup": lambda: stage_cleanup(cfg),
           "backup": lambda: stage_backup(cfg)}
    t_all = time.time()
    for i, name in enumerate(STAGE_ORDER, 1):
        print(f"\n── [{i}/{len(STAGE_ORDER)}] {name} {STAGE_LABELS[name]} ──", flush=True)
        emit("stage_start", stage=name, index=i, total=len(STAGE_ORDER))
        t0 = time.time()
        try:
            rc = fns[name]()
        except Exception as e:
            rc = 2
            print(f"✗ {name} 异常: {e}")
        emit("stage_done", stage=name, index=i, total=len(STAGE_ORDER), rc=rc,
             seconds=round(time.time() - t0, 1))
        if rc != 0:
            print(f"\n✗ 停在 [{i}/{len(STAGE_ORDER)}] {name}（返回 {rc}）。"
                  f"前面 {i - 1} 个阶段已完成，不会重做。")
            print("下一步:", STAGE_HINTS[name])
            print("修好后重跑 python3 -m y2f all 即可从断点续。")
            return rc
        print(f"✓ {name} 完成（{time.time() - t0:.0f}s）")
    print(f"\n🎉 全流程完成（共 {time.time() - t_all:.0f}s）。"
          "repair/cleanup 为干跑报告，核对清单后依次跑：")
    print("  python3 -m y2f repair --one   # 先修一块公式，人工看渲染")
    print("  python3 -m y2f repair --yes   # 确认后全修")
    print("  python3 -m y2f cleanup --yes  # 清云盘副产品（进回收站）")
    print("  python3 -m y2f verify         # 最终对账应为 0 待修")
    return 0
