# 语雀 → 飞书迁移流水线

把语雀知识库整库迁到飞书 Wiki，本地留一份 Markdown 备份（可直接当 Obsidian vault）。
一条命令跑完整流程，每步可验证，失败断点续跑，删除类操作默认干跑。

实战验证规模：10 个知识库、574 篇文档 → 10 个飞书 Wiki（607 节点），
含公式修复 79 处、污染节点清理 87 个、云盘副产品清理 738 项。

零第三方依赖，Python 3.10+ 标准库。导出/导入的底层搬运交给开源
[wandao](https://github.com/tllovesxs/wandao)（源码命令行路线），
本仓库负责编排、预处理、对账、修复、清理、回备份——也就是迁移里
真正容易翻车的部分。

## 流程

```mermaid
flowchart LR
    A[preflight<br/>环境/权限检查] --> B[export<br/>语雀导出]
    B --> C[preprocess<br/>公式/图片预处理]
    C --> D[import<br/>导入飞书 Wiki]
    D --> E[verify<br/>逐库对账扫描]
    E --> F[repair<br/>公式修复+污染清理]
    F --> G[cleanup<br/>云盘副产品清理]
    G --> H[backup<br/>回导出本地]
    F -. 干跑默认 .-> F
    G -. 干跑默认 .-> G
```

每阶段可单独跑：`python3 -m y2f <阶段>`；全流程：`python3 -m y2f all`。
每阶段写 manifest 到 `state/manifests/`；export/import 按库记断点，
重跑自动跳过已完成的库。

## 快速开始

> **先试迁一个小库**：config 里只配 1 个篇数少的库（或全程加 `--book <slug>`），
> 跑通 export→import→verify、人工抽查公式/图片/代码渲染，再配全部库。
> 导入非幂等，目标 Wiki 必须是新建的空 Wiki。

### 0. 克隆本仓库

```bash
git clone https://github.com/ningshixian/yuque-to-feishu
cd yuque-to-feishu
python3 --version   # 需要 3.10+
```

### 1. 准备 wandao（只用源码，禁止未签名安装包）

在本仓库目录内克隆（默认路径 `./wandao`，已被 .gitignore 排除）：

```bash
git clone https://github.com/tllovesxs/wandao
cd wandao && git apply ../patches/wandao-blockquote-formula.patch && cd ..
```

export 阶段会用隔离 Chrome profile 打开语雀登录页，扫码/登录由你本人完成；
需要本机装有 Chrome 或 Edge。

补丁修引用块公式空白，说明见 [patches/README.md](patches/README.md)。
**永远不要打开 wandao 插件中心**：插件无沙箱，等于任意代码执行。

### 2. 准备飞书自建应用

在[飞书开放平台](https://open.feishu.cn)建自建应用，启用机器人能力，
开通权限：`drive:drive`、`drive:file:upload`、`docs:permission.member:create`、
`docs:document:import`、`docx:document`、`docx:document:write_only`、
`wiki:wiki`、`wiki:node:create`。发布应用后，把应用加为**每个目标 Wiki 的管理员**。
目标 Wiki 先手动建好（空白模板即可），打开首页复制链接，
末段就是 `wiki_root_token`（形如 `https://my.feishu.cn/wiki/<这一段>`）。
应用要发布一个版本、可用范围包含你自己，机器人能力在应用功能里启用。

### 3. 一键跑（推荐）

```bash
python3 -m y2f all
```

没有 `config.json` 时自动进入**配置向导**：逐项问 App ID、语雀库地址、
飞书 Wiki 链接（粘贴整条链接自动解析 token）、预期篇数，生成配置后
直接跑八阶段全流程，进度按阶段/库实时显示。App Secret 运行时隐藏输入，
不进配置文件。先试迁单库：`python3 -m y2f --book <slug> all`。

全流程里 repair/cleanup **只干跑出清单，绝不自动删除**。跑完核对清单后依次：

```bash
python3 -m y2f repair --one   # 先修一块公式，人工看渲染
python3 -m y2f repair --yes   # 确认后全修
python3 -m y2f cleanup --yes  # 清云盘副产品（进回收站）
python3 -m y2f verify         # 最终对账：污染/无效公式/残留应为 0
```

中途失败会停在当前阶段并告诉你修什么、重跑哪条；已完成的阶段/库
靠断点状态跳过，重跑 `all` 即续，不会重复导入。

不想用向导也可手动配置：`cp config.example.json config.json` 后填写，
或单独跑向导 `python3 -m y2f init`；先体检用 `python3 -m y2f preflight`
（逐项 ✗/⚠ + 修复指引）。

### 4. 可视化界面（可选）

```bash
python3 -m y2f gui
```

只绑定 127.0.0.1、自动打开浏览器：表单填配置、点按钮跑阶段/全流程、
进度与日志实时显示，删除类操作先展示干跑清单、二次确认才执行。
Secret 只在浏览器密码框与本机进程内存，不落盘。截图位置：`docs/gui.png`
（界面定版后补图，见下方说明）。

### 配置说明

`expected_docs` 必填（语雀里数一下）：它是删除/修复熔断的对账基准，
没填时 `repair/cleanup --yes` 会被拒绝执行。
App Secret **不要**写进 config、也不要 `export X=明文`（进 shell 历史）：
不设环境变量时运行时会隐藏输入提示；要设就用 `read -s FEISHU_APP_SECRET; export FEISHU_APP_SECRET`。

`commands.export/import` 是 wandao 命令模板（占位符 `{slug}` `{yuque_url}`
`{out_dir}` `{src_dir}` `{wiki_root_token}` `{image_max_width}`），
按你的 wandao 版本实际参数填——**这是上手最大卡点**：wandao 命令行参数
随版本变化，本仓库不臆造命令。先在终端手动跑通一条单库导出/导入命令，
再把跑通的命令改成模板。占位符没填时 preflight 会直接报出来。
export 模板必须带 `--skip-attachments`
（流水线会强制检查）；import 建议 `--image-max-width 760`。

之后定期 `python3 -m y2f backup` 把飞书回导出本地（图片硬链接复用上一份，
保留最近两份），本地目录可直接用 Obsidian「打开文件夹作为仓库」。

## 安全红线（硬编码护栏）

- **删除/修改默认干跑**，`--yes` 才执行；删除清单先落盘 manifest 再动手。
- **正式库文档 ID 全集永远排除**在删除目标外；正式库节点数异常偏少直接熔断中止。
- 云盘根目录项数超熔断线、额外 Wiki 与正式库重合、无法安全重建的公式块——全部中止不硬干。
- DELETE 网络超时结果未知，**不盲目重试**，靠复跑干跑对账；删除进回收站可恢复。
- App Secret 只走环境变量/终端隐藏输入，不落盘、不进日志；写进 config.json
  会被校验拒绝。manifest 含文档标题/token，只存本地 state/，不要外发。
- cleanup 默认只删与正式库标题对应的 .md 源文件，根目录无关 .md 保留
  （确信全是副产品才开 `cleanup.delete_all_root_md`）。
- 语雀登录用隔离
  Chrome profile（`state/wandao`），登录 profile 本身就是凭证，迁移完删掉。
- 导入非幂等：重复导入会产生重复文档，靠断点状态 + verify 重名扫描兜底。

## 保真度（诚实版）

| 内容 | 结果 |
|---|---|
| 正文/标题/列表/代码（带语言）/图片 | 基本完整 |
| 行内公式 | 完整（尾随反斜杠、字面残留有 repair 兜底） |
| 块公式 | 降级为行内，多行推导变形 |
| 附件 | 文件留在本地备份，飞书内链接变死链 |
| 画板/思维导图/视频/卡片 | 降级为链接或占位 |
| 表格 | 合并单元格丢失；电子表格公式变文本 |
| 嵌套列表/引用格式 | 部分压平/丢失 |
| 粗体 | 预处理去粗（导入器残留处理差，主动取舍） |
| 飞书回导出 | 代码语言、`$$` 块公式可能丢失；目录层级压平为单层文件；电子表格/多维表等非 docx 节点跳过（计数会报告）；未转换块留 HTML 注释，可 grep 量化 |

## 踩坑表（每条都已变成护栏或文档）

| 坑 | 对策 |
|---|---|
| 引用块公式导出空白 | wandao 补丁（patches/） |
| 公式 `\\frac` 双重转义 | preprocess `$...$` 内 `\\`→`\` |
| `[yuqueinline](` 占位链接 | preprocess 改名 |
| 图片宽 1460 排版差 | import `--image-max-width 760` |
| WebP/TIF 图片压扁 | preprocess 转 PNG 并改引用 |
| `[hr]`/`****`/`**粗体**` 残留 | preprocess 清理（代码块外） |
| 删首个 H1 导入标题坏 | 保留 H1，重复标题是已知取舍 |
| 附件下载卡死；去掉 `--download-attachments` 无效（默认 true） | 必须 `--skip-attachments`，流水线强制检查 |
| attachments 目录导入成污染节点 | repair 子树最深优先删除 |
| 公式尾随 `\ ` 报「无效公式」 | repair 只修单尾随反斜杠，普通尾随空格不动 |
| 字面 `$...$` 残留 | repair 拆 text_run 建 equation；带链接的块中止人工看 |
| Wiki 节点分页上限 50 / blocks 500 | 客户端硬编码 |
| Wiki 节点 DELETE 接口不可用（131002） | 走 Drive 文件删除接口 |
| Wiki 根节点删不掉（1061001） | 跳过，界面手动删空壳空间 |
| 云盘根目录残留几百项源文件 | cleanup 分类清理，正式库 ID 排除 |
| DELETE 超时盲目重试 | 记 unknown，复跑干跑对账 |
| 凭证明文落盘 | 密钥不落盘、隔离目录、迁完删登录态 |

## FAQ

**语雀要付费 Token 吗？** 不用。wandao 用隔离 Chrome profile 登录后走
语雀网页内部接口导出。内部接口可能随语雀改版失效，这是主要维护风险。

**能增量同步吗？** 不能。这是迁移+定期全量备份，不是双向同步。
飞书当日常主力，本地备份对冲锁仓。

**导入一半失败怎么办？** 重跑 import，已完成的库自动跳过；
单库内失败看 wandao 自身 checkpoint。导入前确认目标 Wiki 为空。

**删错了怎么办？** cleanup/repair 的删除都进飞书回收站，manifest 里有完整清单。

**为什么不用 wandao 桌面版？** macOS Release 未签名未公证；源码命令行
路线可审计、无遥测、凭证位置可控。

## 测试

```bash
python3 -m unittest discover tests -v   # mock 飞书 API，零联网
```

覆盖：干跑不删、正式库排除、子节点先于父节点、计数熔断、公式判定与重建、
预处理规则、blocks→Markdown 转换、repair/verify/backup 全流程 mock。

## License

MIT，见 [LICENSE](LICENSE)。本仓库不含 wandao 代码（AGPL-3.0），仅编排调用，
使用时请同时遵守 wandao 的许可证。
