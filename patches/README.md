# wandao 补丁

本仓库不 vendor wandao 代码（AGPL-3.0）。自行克隆后应用补丁：

```bash
git clone https://github.com/tllovesxs/wandao
cd wandao
git apply ../patches/wandao-blockquote-formula.patch   # 失败则按下文手工改
```

## blockquote 公式空白（必打）

`plugins/yuque/backend/export_yuque.py` 的 blockquote 分支原本用
`text(el.innerText)` 取纯文本，绕过 `inline()` 的公式卡片处理（约 356 行），
导致**引用块里的公式导出为空白**，占位链接也丢失。

改法：引用块子节点递归走 `block()` / `inline()`（按节点类型分发），
结果逐行加 `> ` 前缀。函数名以你的版本为准，核心是「不要用 innerText
绕过公式处理」。改完跑 `python3 -m y2f preflight --offline`，它会检查
innerText 残留；再导出一篇带引用公式的文档人工确认。

## 其他已知问题（本仓库流水线已兜底，不用改 wandao）

| 问题 | 兜底位置 |
|---|---|
| 公式 LaTeX 双重转义 `\\frac` | preprocess 阶段 |
| `[yuqueinline](` / `[bookmarkInline](` 占位链接 | preprocess 阶段改名 |
| 图片默认最大宽 1460 | import 命令加 `--image-max-width 760` |
| WebP/TIF 尺寸解析失败致图片压扁 | preprocess 转 PNG |
| 附件下载卡死 | export 命令加 `--skip-attachments` |
| attachments 目录被导入成污染节点 | repair 阶段清理 |
| 云盘根目录残留导入源文件 | cleanup 阶段清理 |
