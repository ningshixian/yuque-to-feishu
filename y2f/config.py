"""配置加载与校验。密钥永不进配置文件：只从环境变量或终端隐藏输入读取。

校验原则：占位符、路径穿越 slug、把 secret 写进配置、熔断参数被调没，
全部在跑任何阶段之前拦下并说清怎么改。
"""
import getpass
import json
import os
import re

SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
SECRET_KEYS = {"app_secret", "secret", "password", "access_token",
               "tenant_access_token", "token_secret"}
PLACEHOLDER_RE = re.compile(r"<[^>]*>|你的|xxxx|placeholder", re.I)


class ConfigError(Exception):
    pass


def _is_placeholder(v):
    return isinstance(v, str) and bool(PLACEHOLDER_RE.search(v))


def _find_secret_keys(obj, path=""):
    hits = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k.lower() in SECRET_KEYS and v:
                hits.append(f"{path}{k}")
            hits += _find_secret_keys(v, path + k + ".")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            hits += _find_secret_keys(v, f"{path}[{i}].")
    return hits


class Config:
    def __init__(self, raw, base_dir="."):
        if not isinstance(raw, dict):
            raise ConfigError("config.json 顶层必须是 JSON 对象（对照 config.example.json）")
        self.raw = raw
        self.base_dir = base_dir
        self._secret_cache = None
        feishu = raw.get("feishu") or {}
        if not isinstance(feishu, dict):
            raise ConfigError("config.feishu 必须是对象")
        self.app_id = feishu.get("app_id", "")
        self.secret_env = feishu.get("secret_env", "FEISHU_APP_SECRET")
        paths = raw.get("paths") or {}
        self.export_dir = self._path(paths.get("export_dir", "./data/export"))
        self.processed_dir = self._path(paths.get("processed_dir", "./data/processed"))
        self.backup_dir = self._path(paths.get("backup_dir", "./data/backups"))
        self.state_dir = self._path(paths.get("state_dir", "./state"))
        self.wandao_dir = self._path(paths.get("wandao_dir", "./wandao"))
        self.books = raw.get("books") or []
        opts = raw.get("options") or {}
        try:
            self.image_max_width = int(opts.get("image_max_width", 760))
            self.import_parallel = int(opts.get("import_parallel", 3))
            self.keep_backups = int(opts.get("keep_backups", 2))
            self.min_formal_ratio = float(opts.get("min_formal_ratio", 0.5))
            self.max_root_items = int(opts.get("max_root_items", 5000))
        except (TypeError, ValueError) as e:
            raise ConfigError(f"config.options 数值字段写错了: {e}")
        self.commands = raw.get("commands") or {}
        cleanup = raw.get("cleanup") or {}
        self.extra_wiki_root = cleanup.get("extra_wiki_root_token", "")
        self.duplicate_keywords = cleanup.get("duplicate_title_keywords") or []
        # 默认只删与正式库标题对应的 .md 源文件；确信根目录 .md 全是副产品才开
        self.delete_all_root_md = bool(cleanup.get("delete_all_root_md", False))

    def _path(self, p):
        if not isinstance(p, str) or not p:
            raise ConfigError(f"config.paths 路径必须是字符串: {p!r}")
        p = os.path.expanduser(p)
        return p if os.path.isabs(p) else os.path.normpath(os.path.join(self.base_dir, p))

    def validate(self, need_feishu=True):
        problems = []
        for hit in _find_secret_keys(self.raw):
            problems.append(f"密钥不许写进配置文件（{hit}）：删掉它，改用环境变量 "
                            f"{self.secret_env} 或运行时隐藏输入")
        if not isinstance(self.books, list) or not self.books:
            problems.append("books 为空：至少配置一个知识库（先拿一个小库试迁）")
            return problems
        seen_slug, seen_wiki = set(), set()
        for i, b in enumerate(self.books):
            if not isinstance(b, dict):
                problems.append(f"books[{i}] 必须是对象: {b!r}")
                continue
            slug = b.get("slug", "")
            if not slug or not SLUG_RE.match(str(slug)) or ".." in str(slug):
                problems.append(f"books[{i}].slug 不合法: {slug!r}"
                                "（只许字母数字 ._-，不许路径分隔符/..，它会拼进本地目录）")
            if slug in seen_slug:
                problems.append(f"slug 重复: {slug}")
            seen_slug.add(slug)
            tok = b.get("wiki_root_token", "")
            if need_feishu and _is_placeholder(tok):
                problems.append(f"{slug} 的 wiki_root_token 还是占位符，填飞书 Wiki 首页链接末段")
            elif need_feishu and not tok:
                problems.append(f"{slug} 缺 wiki_root_token（飞书 Wiki 首页链接末段）")
            if tok and tok in seen_wiki:
                problems.append(f"{slug} 的 wiki_root_token 与其他库重复，疑似配错")
            seen_wiki.add(tok)
            if need_feishu and _is_placeholder(b.get("yuque_url", "")):
                problems.append(f"{slug} 的 yuque_url 还是占位符，填语雀知识库地址")
            exp = b.get("expected_docs", 0)
            if not isinstance(exp, int) or isinstance(exp, bool) or exp < 0:
                problems.append(f"{slug}.expected_docs 必须是非负整数（语雀里数一下篇数填上，"
                                "它是删除熔断的依据）")
        if need_feishu and _is_placeholder(self.app_id):
            problems.append("feishu.app_id 还是占位符，填自建应用的 App ID")
        elif need_feishu and not self.app_id:
            problems.append("feishu.app_id 未配置")
        if not (0.1 <= self.min_formal_ratio <= 1.0):
            problems.append("options.min_formal_ratio 必须在 0.1~1.0（调太低熔断失效）")
        if not (1 <= self.import_parallel <= 5):
            problems.append("options.import_parallel 必须在 1~5（飞书限流，并行太高只会失败）")
        if not (100 <= self.image_max_width <= 2000):
            problems.append("options.image_max_width 必须在 100~2000")
        if not (1 <= self.keep_backups <= 10):
            problems.append("options.keep_backups 必须在 1~10")
        if not (100 <= self.max_root_items <= 50000):
            problems.append("options.max_root_items 必须在 100~50000")
        for k in self.duplicate_keywords:
            if not isinstance(k, str) or not k.strip():
                problems.append("cleanup.duplicate_title_keywords 不能有空字符串"
                                "（空关键词会命中所有文档，误删）")
        for stage in ("export", "import"):
            tpl = self.commands.get(stage, "")
            if tpl and _is_placeholder(tpl):
                problems.append(f"commands.{stage} 还是占位模板：按你的 wandao 版本把真实命令"
                                "填进去（占位符 {slug} {yuque_url} {out_dir} {src_dir} "
                                "{wiki_root_token} {image_max_width}），见 README")
        return problems

    def set_secret(self, value):
        """GUI 密码框注入：只存进程内存，永不落盘/进日志。"""
        self._secret_cache = (value or "").strip() or None

    def secret(self):
        """环境变量优先，否则终端隐藏输入；进程内缓存，all 不重复索要。"""
        if self._secret_cache:
            return self._secret_cache
        s = os.environ.get(self.secret_env, "").strip()
        if not s:
            s = getpass.getpass("App Secret（不回显）: ").strip()
        if not s:
            raise ConfigError("App Secret 为空：设置环境变量 "
                              f"{self.secret_env} 或在提示时输入")
        self._secret_cache = s
        return s

    def expected_docs_total(self):
        total = 0
        for b in self.books:
            if isinstance(b, dict) and isinstance(b.get("expected_docs"), int):
                total += b["expected_docs"]
        return total


def load_config(path):
    if not os.path.exists(path):
        raise ConfigError(f"配置文件不存在: {path}（先 cp config.example.json config.json 并填写）")
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path} 不是合法 JSON：第 {e.lineno} 行第 {e.colno} 列 {e.msg}"
                          "（对照 config.example.json 检查逗号/引号）")
    return Config(raw, base_dir=os.path.dirname(os.path.abspath(path)))
