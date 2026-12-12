"""飞书 Docx blocks → Markdown（backup 阶段用）。未转换块留 HTML 注释，可 grep 量化。"""
import collections
import re
import urllib.parse

def render_elements(elements, ctx):
    out = []
    for el in elements or []:
        if "text_run" in el:
            tr = el["text_run"]; s = tr.get("content", "")
            st = tr.get("text_element_style") or {}
            if st.get("inline_code"):
                s = "`" + s.replace("`", "'") + "`"
            else:
                core = s.strip()
                if core:
                    lead = s[:len(s) - len(s.lstrip())]
                    trail = s[len(s.rstrip()):]
                    if st.get("bold"): core = f"**{core}**"
                    if st.get("italic"): core = f"*{core}*"
                    if st.get("strikethrough"): core = f"~~{core}~~"
                    s = lead + core + trail
            link = (st.get("link") or {}).get("url")
            if link:
                s = f"[{s}]({urllib.parse.unquote(link)})"
            out.append(s)
        elif "equation" in el:
            out.append("$" + (el["equation"].get("content") or "").strip() + "$")
        elif "mention_doc" in el:
            md = el["mention_doc"]
            out.append(f"[{md.get('title') or '文档'}](https://my.feishu.cn/wiki/{md.get('token','')})")
        elif "mention_user" in el:
            out.append("@用户")
        elif "reminder" in el:
            out.append(el["reminder"].get("expire_time", ""))
        elif "file" in el:
            out.append("<!-- 附件（行内）未导出 -->")
        else:
            ctx["unknown_elements"] += 1
    return "".join(out)

TYPE_KEY = {1:"page",2:"text",12:"bullet",13:"ordered",14:"code",15:"quote",
            17:"todo",19:"callout",22:"divider",23:"file",24:"grid",25:"grid_column",
            27:"image",31:"table",32:"table_cell",34:"quote_container"}
for i in range(1, 10):
    TYPE_KEY[2 + i] = f"heading{i}"

def payload(block):
    key = TYPE_KEY.get(block.get("block_type"))
    if key and isinstance(block.get(key), dict):
        return key, block[key]
    for k, v in block.items():
        if k not in ("block_id","parent_id","children","block_type","comment_ids") and isinstance(v, dict):
            return k, v
    return key or "unknown", {}

def render_blocks(blocks, ctx, image_ref, file_ref):
    by_id = {b["block_id"]: b for b in blocks}
    page = next((b for b in blocks if b.get("block_type") == 1), None)
    roots = (page or {}).get("children") or [b["block_id"] for b in blocks
             if b.get("parent_id") in (None, "", (page or {}).get("block_id"))]
    lines = []
    def inline_of(b):
        _, p = payload(b)
        return render_elements(p.get("elements"), ctx)
    def walk(ids, depth):
        ordered_n = 0
        for bid in ids or []:
            b = by_id.get(bid)
            if not b:
                continue
            bt = b.get("block_type")
            key, p = payload(b)
            indent = "  " * depth
            if bt != 13:
                ordered_n = 0
            if bt == 2:  # text
                t = inline_of(b)
                lines.append(indent + t if t.strip() else "")
                walk(b.get("children"), depth)
            elif 3 <= bt <= 11:  # heading1-9
                lines.append("#" * min(bt - 2, 6) + " " + inline_of(b))
                walk(b.get("children"), depth)
            elif bt == 12:
                lines.append(indent + "- " + inline_of(b))
                walk(b.get("children"), depth + 1)
            elif bt == 13:
                ordered_n += 1
                lines.append(indent + f"{ordered_n}. " + inline_of(b))
                walk(b.get("children"), depth + 1)
            elif bt == 17:  # todo
                done = (p.get("style") or {}).get("done")
                lines.append(indent + f"- [{'x' if done else ' '}] " + inline_of(b))
                walk(b.get("children"), depth + 1)
            elif bt == 14:  # code
                code = "".join((e.get("text_run") or {}).get("content", "")
                               for e in p.get("elements") or [])
                fence = "````" if "```" in code else "```"
                lines.append(fence)
                lines.extend(code.split("\n"))
                lines.append(fence)
            elif bt in (15, 19, 34):  # quote / callout / quote_container
                start = len(lines)
                t = inline_of(b)
                if t.strip():
                    lines.append(t)
                walk(b.get("children"), depth)
                for i in range(start, len(lines)):
                    lines[i] = "> " + lines[i] if lines[i] else ">"
                lines.append("")
            elif bt == 22:
                lines.append("---")
            elif bt == 27:  # image
                lines.append(image_ref(p.get("token", "")))
            elif bt == 23:  # file
                lines.append(file_ref(p.get("token", ""), p.get("name", "")))
            elif bt == 31:  # table
                cells = p.get("cells") or []
                prop = p.get("property") or {}
                cols = prop.get("column_size") or 1
                rows = []
                for r in range(0, len(cells), cols):
                    row = []
                    for cid in cells[r:r + cols]:
                        cell = by_id.get(cid) or {}
                        parts = []
                        for ch in cell.get("children") or []:
                            cb = by_id.get(ch)
                            if cb:
                                parts.append(inline_of(cb))
                        row.append("<br>".join(parts).replace("|", "\\|").replace("\n", " "))
                    rows.append(row)
                if rows:
                    lines.append("| " + " | ".join(rows[0]) + " |")
                    lines.append("|" + " --- |" * len(rows[0]))
                    for row in rows[1:]:
                        lines.append("| " + " | ".join(row) + " |")
                    lines.append("")
            elif bt in (24, 25):  # grid / grid_column: 顺序展开
                walk(b.get("children"), depth)
            else:
                ctx["unknown_blocks"][bt] += 1
                t = inline_of(b)
                if t.strip():
                    lines.append(indent + t)
                lines.append(f"<!-- 飞书块类型 {bt} 未完全转换 -->")
                walk(b.get("children"), depth)
    walk(roots, 0)
    text = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"

