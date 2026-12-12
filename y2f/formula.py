"""公式判定与修复（全部来自真实迁移踩坑）。

- 尾随单反斜杠（内容以 `\\ ` 结尾）使飞书报「无效公式」；普通尾随空格正常，
  只修单尾随反斜杠，双反斜杠（换行符）不动。
- 字面 $...$ 残留在 text_run 里时，拆成 文本+equation+文本；带链接的文本
  拆公式会丢链接，整块中止人工看。
- 代码块（block_type=14）永不碰。
"""
import copy
import re

FORMULA_RE = re.compile(r"\$([^$\n]+)\$")
KNOWN = {"text_run", "equation", "mention_user", "mention_doc", "inline_block", "reminder"}


def is_bad(content):
    s = (content or "").rstrip()
    return s.endswith("\\") and not s.endswith("\\\\")


def fix_content(content):
    s = (content or "").strip()
    if s.endswith("\\") and not s.endswith("\\\\"):
        s = s[:-1].rstrip()
    return s


def _clean_none(v):
    if isinstance(v, dict):
        return {k: _clean_none(val) for k, val in v.items() if val is not None}
    if isinstance(v, list):
        return [_clean_none(x) for x in v]
    return v


def rebuild_elements(elements):
    """修复一个块的 elements：equation 尾随反斜杠 + text_run 字面公式拆分。

    返回 (新elements或None, 修复处数)。None=无法安全重建，整块跳过人工看。
    无需修复时返回 (原elements, 0)。
    """
    out, fixed = [], 0
    for el in elements:
        if not isinstance(el, dict):
            return None, 0
        keys = [k for k in el if k in KNOWN]
        if len(keys) != 1 or set(el.keys()) != {keys[0]} or not isinstance(el[keys[0]], dict):
            return None, 0
        k = keys[0]
        v = _clean_none(copy.deepcopy(el[k]))
        style = v.get("text_element_style")
        if k != "text_run" and isinstance(style, dict) and style.get("link") is not None:
            return None, 0
        if k == "equation":
            if is_bad(v.get("content", "")):
                v["content"] = fix_content(v["content"])
                fixed += 1
            out.append({k: v})
            continue
        if k != "text_run":
            out.append({k: v})
            continue
        content = v.get("content") or ""
        if not isinstance(content, str):
            return None, 0
        matches = [m for m in FORMULA_RE.finditer(content) if "\\" in m.group(1)]
        if not matches:
            if content:
                out.append({k: v})
            continue
        if isinstance(style, dict) and style.get("link") is not None:
            return None, 0
        pos = 0
        for m in matches:
            if m.start() > pos:
                seg = copy.deepcopy(v)
                seg["content"] = content[pos:m.start()]
                out.append({"text_run": seg})
            eq = fix_content(m.group(1))
            if not eq:
                return None, 0
            out.append({"equation": {"content": eq}})
            fixed += 1
            pos = m.end()
        if pos < len(content):
            seg = copy.deepcopy(v)
            seg["content"] = content[pos:]
            out.append({"text_run": seg})
    if not out:
        return None, 0
    return (out, fixed) if fixed else (elements, 0)


def scan_block(block):
    """统计一个块的公式问题：(无效equation数, 字面残留数)。代码块恒为 0。"""
    if block.get("block_type") == 14:
        return 0, 0
    bad = literal = 0
    eq = block.get("equation")
    if isinstance(eq, dict) and is_bad(eq.get("content", "")):
        bad += 1
    for val in block.values():
        if not (isinstance(val, dict) and isinstance(val.get("elements"), list)):
            continue
        for el in val["elements"]:
            if not isinstance(el, dict):
                continue
            if isinstance(el.get("equation"), dict) and is_bad(el["equation"].get("content", "")):
                bad += 1
            tr = el.get("text_run")
            if isinstance(tr, dict):
                literal += sum(1 for m in FORMULA_RE.finditer(tr.get("content") or "")
                               if "\\" in m.group(1))
    return bad, literal


def block_element_arrays(block):
    return [val["elements"] for val in block.values()
            if isinstance(val, dict) and isinstance(val.get("elements"), list)]
