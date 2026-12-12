"""导出后预处理（代码块外、跳过 attachments/）。

规则全部来自真实迁移验证：
- 公式 LaTeX 双重转义：$...$ 内 \\\\ → \\（如 \\\\frac → \\frac）
- 占位链接 [yuqueinline]( → [语雀内链]( ，[bookmarkInline]( → [外链](
- [hr] → --- ；**** 删除；**text** 去粗（导入器对粗体残留处理差，宁可去粗）
- $ 前补空格（前一字符非空白非 $ 时）
- 保留首个 H1：删了导入标题会坏，重复标题是已知取舍
- WebP/TIF 图片转 PNG 并改引用：导入器解析不了其尺寸，会把图片压扁
"""
import collections
import os
import re
import shutil
import subprocess

IMG_RE = re.compile(r"(!\[[^\]]*\]\()([^)\s]+)(\))")
BOLD_RE = re.compile(r"\*\*([^*\n]{1,120})\*\*")
FORMULA_RE = re.compile(r"\$([^$\n]+)\$")


def preprocess_text(text, stats):
    out_lines, in_fence = [], False
    for line in text.split("\n"):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            out_lines.append(line)
            continue
        if in_fence:
            out_lines.append(line)
            continue
        orig = line
        line = line.replace("[yuqueinline](", "[语雀内链](")
        line = line.replace("[bookmarkInline](", "[外链](")
        if line.strip() == "[hr]":
            line = "---"
        line = line.replace("****", "")
        line = BOLD_RE.sub(r"\1", line)
        line = FORMULA_RE.sub(lambda m: "$" + m.group(1).replace("\\\\", "\\") + "$", line)
        # 只给开公式的 $ 前补空格（奇数个 $ 为开），闭合 $ 不动
        parts, seen = [], 0
        for i, ch in enumerate(line):
            if ch == "$":
                seen += 1
                if seen % 2 == 1 and i > 0 and not line[i - 1].isspace() and line[i - 1] != "$":
                    parts.append(" ")
            parts.append(ch)
        line = "".join(parts)
        if line != orig:
            stats["lines_changed"] += 1
        out_lines.append(line)
    return "\n".join(out_lines)


def _convert_image(src, dst):
    """WebP/TIF → PNG。优先 macOS sips，其次 ImageMagick；都没有返回 False。"""
    for cmd in (["sips", "-s", "format", "png", src, "--out", dst],
                ["magick", src, dst], ["convert", src, dst]):
        if shutil.which(cmd[0]):
            r = subprocess.run(cmd, capture_output=True)
            if r.returncode == 0 and os.path.exists(dst):
                return True
    return False


def preprocess_book(src_dir, dst_dir):
    stats = collections.Counter()
    src_abs, dst_abs = os.path.abspath(src_dir), os.path.abspath(dst_dir)
    # rmtree 护栏：目标不能是源本身/源的祖先/根目录/家目录，slug 写错也不能删家
    if dst_abs in (src_abs, "/", os.path.expanduser("~")) or \
            src_abs.startswith(dst_abs + os.sep):
        raise ValueError(f"预处理目标目录危险: src={src_abs} dst={dst_abs}，中止")
    if os.path.exists(dst_dir):
        shutil.rmtree(dst_dir)
    shutil.copytree(src_dir, dst_dir)
    for dirpath, dirs, files in os.walk(dst_dir):
        if "attachments" in dirs and os.path.basename(dirpath) != "attachments":
            pass  # attachments 目录本身不处理其内 md，但图片转换也跳过
        in_attach = "attachments" in os.path.relpath(dirpath, dst_dir).split(os.sep)
        for fn in files:
            path = os.path.join(dirpath, fn)
            if fn.lower().endswith((".webp", ".tif", ".tiff")) and not in_attach:
                png = os.path.splitext(path)[0] + ".png"
                if _convert_image(path, png):
                    os.remove(path)
                    stats["images_converted"] += 1
                else:
                    stats["images_convert_failed"] += 1
            elif fn.endswith(".md") and not in_attach:
                text = open(path, encoding="utf-8").read()
                new = preprocess_text(text, stats)
                # 图片引用同步 .webp/.tif → .png（仅已成功转换的同名文件存在时）
                def fix_ref(m):
                    ref = m.group(2)
                    if ref.lower().endswith((".webp", ".tif", ".tiff")):
                        png_ref = os.path.splitext(ref)[0] + ".png"
                        if os.path.exists(os.path.join(dirpath, png_ref)):
                            stats["image_refs_fixed"] += 1
                            return m.group(1) + png_ref + m.group(3)
                    return m.group(0)
                new = IMG_RE.sub(fix_ref, new)
                if new != text:
                    with open(path, "w", encoding="utf-8") as f:
                        f.write(new)
                    stats["files_changed"] += 1
                stats["md_files"] += 1
    return stats
