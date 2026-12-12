"""本地可视化界面：python3 -m y2f gui

安全模型：
- 只绑定 127.0.0.1；每个会话随机 token，接口必须带 token（防本机其他网页 CSRF）。
- App Secret 只存在浏览器密码框与本进程内存，永不落盘、不进日志/事件。
- 删除类阶段（repair/cleanup）默认干跑预览；真执行必须先在本会话干跑过
  同一阶段、再二次确认，服务端强制，不靠前端自觉。
零第三方依赖：http.server + 内嵌单文件 HTML/CSS/JS。
"""
import json
import os
import secrets as _secrets
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import stages, wizard
from .config import Config, load_config

STAGES = stages.STAGE_ORDER


class _StdoutProxy:
    """按线程路由 print：GUI 任务线程的输出进事件流，其余照常。"""
    def __init__(self, real):
        self.real = real
        self.routes = {}  # thread ident -> callback(line)

    def write(self, s):
        cb = self.routes.get(threading.get_ident())
        if cb:
            for line in s.splitlines():
                if line.strip():
                    cb(line)
            return len(s)
        return self.real.write(s)

    def flush(self):
        self.real.flush()

    def isatty(self):
        return False


class GuiState:
    def __init__(self, config_path):
        self.config_path = config_path
        self.token = _secrets.token_urlsafe(24)
        self.secret = ""            # 只在内存
        self.events = []            # {seq, ts, kind, ...}
        self.seq = 0
        self.lock = threading.Lock()
        self.running = None         # {stage, book, started}
        self.last_rc = None
        self.dry_done = set()       # 本会话已干跑过的删除类阶段
        self.proxy = None

    def emit(self, kind, **kw):
        with self.lock:
            self.seq += 1
            self.events.append({"seq": self.seq, "ts": time.time(),
                                "kind": kind, **kw})
            if len(self.events) > 2000:
                self.events = self.events[-2000:]

    def log(self, line):
        # 双保险：secret 绝不进日志
        if self.secret and self.secret in line:
            line = line.replace(self.secret, "***")
        self.emit("log", line=line)

    def config_summary(self):
        if not os.path.exists(self.config_path):
            return {"exists": False, "books": []}
        try:
            cfg = load_config(self.config_path)
            return {"exists": True, "app_id": cfg.app_id,
                    "books": [{"slug": b.get("slug"),
                               "yuque_url": b.get("yuque_url", ""),
                               "expected_docs": b.get("expected_docs", 0)}
                              for b in cfg.books if isinstance(b, dict)],
                    "problems": cfg.validate()}
        except Exception as e:
            return {"exists": True, "books": [], "problems": [str(e)]}

    def save_config(self, data):
        books, seen = [], set()
        for i, b in enumerate(data.get("books") or []):
            yuque = (b.get("yuque_url") or "").strip()
            slug = (b.get("slug") or "").strip() or wizard.slug_from_yuque_url(yuque)
            token = wizard.parse_wiki_token(b.get("wiki_link") or
                                            b.get("wiki_root_token") or "")
            try:
                expected = int(b.get("expected_docs") or 0)
            except (TypeError, ValueError):
                expected = 0
            if not slug or slug in seen:
                return {"ok": False, "error": f"第 {i + 1} 个库 slug 无效或重复: {slug!r}"}
            if "yuque.com" not in yuque:
                return {"ok": False, "error": f"{slug}: 语雀地址不对"}
            if not token:
                return {"ok": False, "error": f"{slug}: 飞书 Wiki 链接解析不出 token"}
            if expected <= 0:
                return {"ok": False, "error": f"{slug}: 预期篇数必须填正整数（熔断依据）"}
            seen.add(slug)
            books.append({"slug": slug, "yuque_url": yuque,
                          "wiki_root_token": token, "expected_docs": expected})
        if not books:
            return {"ok": False, "error": "至少添加一个知识库"}
        app_id = (data.get("app_id") or "").strip()
        if not app_id.startswith("cli_"):
            return {"ok": False, "error": "App ID 形如 cli_xxxxxxxx"}
        raw = wizard.build_config(app_id, books,
                                  (data.get("export_cmd") or "").strip(),
                                  (data.get("import_cmd") or "").strip())
        cfg = Config(raw, base_dir=os.path.dirname(
            os.path.abspath(self.config_path)))
        problems = [p for p in cfg.validate() if "commands." not in p]
        if problems:
            return {"ok": False, "error": "；".join(problems)}
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False, indent=2)
            f.write("\n")
        try:
            os.chmod(self.config_path, 0o600)
        except OSError:
            pass
        if data.get("secret"):
            self.secret = str(data["secret"]).strip()  # 只进内存
        self.dry_done.clear()
        self.emit("config_saved", books=[b["slug"] for b in books])
        return {"ok": True, "books": [b["slug"] for b in books],
                "warnings": [p for p in cfg.validate() if "commands." in p]}

    def start_run(self, stage, book="", confirm=False):
        if stage not in STAGES + ["all"]:
            return {"ok": False, "error": f"未知阶段 {stage}"}
        with self.lock:
            if self.running:
                return {"ok": False, "error": f"已有任务在跑: {self.running['stage']}"}
        if stage in ("repair", "cleanup") and confirm and stage not in self.dry_done:
            return {"ok": False, "error": f"先干跑预览 {stage} 看清单，再二次确认真执行"}
        if not os.path.exists(self.config_path):
            return {"ok": False, "error": "先在上方表单保存配置"}
        t = threading.Thread(target=self._run, args=(stage, book, confirm),
                             daemon=True)
        with self.lock:
            self.running = {"stage": stage, "book": book, "confirm": confirm,
                            "started": time.time()}
        t.start()
        return {"ok": True, "stage": stage, "confirm": confirm}

    def _run(self, stage, book, confirm):
        ident = threading.get_ident()
        if self.proxy:
            self.proxy.routes[ident] = self.log
        stages.set_progress(lambda ev: self.emit("progress", **ev))
        rc = 2
        try:
            cfg = load_config(self.config_path)
            if book:
                cfg.books = [b for b in cfg.books
                             if isinstance(b, dict) and b.get("slug") == book]
                if not cfg.books:
                    self.log(f"✗ config 里没有 slug={book} 的知识库")
                    return
            if self.secret:
                cfg.set_secret(self.secret)
            problems = cfg.validate(need_feishu=stage != "preprocess")
            if stage not in ("export", "import", "all"):
                # 命令模板占位只挡真正用 wandao 的阶段，不挡对账/清理/备份
                problems = [p for p in problems if "commands." not in p]
            if problems and stage != "preflight":
                for p in problems:
                    self.log("配置问题: " + p)
                return
            self.emit("run_start", stage=stage, book=book, confirm=confirm)
            if stage == "all":
                rc = stages.stage_all(cfg)  # repair/cleanup 在 all 里只干跑
                if rc == 0:
                    self.dry_done.update(["repair", "cleanup"])
            elif stage == "repair":
                rc = stages.stage_repair(cfg, yes=bool(confirm))
                if not confirm:
                    self.dry_done.add("repair")
            elif stage == "cleanup":
                rc = stages.stage_cleanup(cfg, yes=bool(confirm))
                if not confirm:
                    self.dry_done.add("cleanup")
            elif stage == "preflight":
                rc = stages.stage_preflight(cfg)
            elif stage == "export":
                rc = stages.stage_export(cfg)
            elif stage == "preprocess":
                rc = stages.stage_preprocess(cfg)
            elif stage == "import":
                rc = stages.stage_import(cfg)
            elif stage == "verify":
                rc = stages.stage_verify(cfg)
            elif stage == "backup":
                rc = stages.stage_backup(cfg)
            if rc != 0 and stage in stages.STAGE_HINTS:
                self.log("下一步: " + stages.STAGE_HINTS[stage])
        except Exception as e:
            self.log(f"✗ 异常: {e}")
            rc = 2
        finally:
            stages.set_progress(None)
            if self.proxy:
                self.proxy.routes.pop(ident, None)
            with self.lock:
                self.running = None
                self.last_rc = rc
            self.emit("run_done", stage=stage, rc=rc)


def make_handler(state):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _loopback(self):
            return self.client_address[0] in ("127.0.0.1", "::1")

        def _authed(self, qs):
            return (self.headers.get("X-Y2F-Token") == state.token
                    or qs.get("t", [""])[0] == state.token)

        def _json(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self._loopback():
                return self._json({"ok": False, "error": "forbidden"}, 403)
            u = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(u.query)
            if u.path == "/":
                if not self._authed(qs):
                    return self._json({"ok": False, "error": "缺少会话 token，"
                                       "请用终端打印的完整链接打开"}, 401)
                body = HTML.replace("__TOKEN__", state.token).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if not self._authed(qs):
                return self._json({"ok": False, "error": "unauthorized"}, 401)
            if u.path == "/api/state":
                return self._json({"ok": True, "config": state.config_summary(),
                                   "running": state.running,
                                   "last_rc": state.last_rc,
                                   "dry_done": sorted(state.dry_done),
                                   "stages": [{"name": s,
                                               "label": stages.STAGE_LABELS[s]}
                                              for s in STAGES]})
            if u.path == "/api/events":
                try:
                    since = int(qs.get("since", ["0"])[0])
                except ValueError:
                    since = 0
                with state.lock:
                    evs = [e for e in state.events if e["seq"] > since]
                return self._json({"ok": True, "events": evs,
                                   "running": state.running,
                                   "last_rc": state.last_rc,
                                   "dry_done": sorted(state.dry_done)})
            return self._json({"ok": False, "error": "not found"}, 404)

        def do_POST(self):
            if not self._loopback():
                return self._json({"ok": False, "error": "forbidden"}, 403)
            u = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(u.query)
            if not self._authed(qs):
                return self._json({"ok": False, "error": "unauthorized"}, 401)
            try:
                n = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(n) or b"{}")
            except Exception:
                return self._json({"ok": False, "error": "请求体不是 JSON"}, 400)
            if u.path == "/api/config":
                return self._json(state.save_config(data))
            if u.path == "/api/run":
                r = state.start_run(str(data.get("stage", "")),
                                    str(data.get("book", "")),
                                    bool(data.get("confirm")))
                return self._json(r, 200 if r.get("ok") else 409)
            return self._json({"ok": False, "error": "not found"}, 404)

    return Handler


def make_server(config_path, port=0):
    state = GuiState(config_path)
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(state))
    state.proxy = _StdoutProxy(sys.stdout)
    return server, state


def serve(config_path="config.json", port=0, open_browser=True):
    server, state = make_server(config_path, port)
    sys.stdout = state.proxy
    url = f"http://127.0.0.1:{server.server_address[1]}/?t={state.token}"
    print(f"本地界面已启动: {url}")
    print("只绑定 127.0.0.1；Secret 只在内存。Ctrl+C 退出。")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出。")
    finally:
        server.shutdown()
    return 0


HTML = r"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>语雀 → 飞书迁移</title>
<style>
:root{--bg:#0f1115;--card:#171a21;--line:#262b36;--text:#e8eaf0;--muted:#9aa3b2;
--accent:#4f8cff;--ok:#3fb97c;--warn:#e0a63c;--bad:#e05c5c}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font:15px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif}
header{padding:22px 28px 6px}h1{font-size:22px;margin:0}
header p{color:var(--muted);margin:4px 0 0}
main{display:grid;grid-template-columns:400px 1fr;gap:16px;padding:18px 28px 28px;
max-width:1280px;margin:auto}
@media(max-width:900px){main{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px}
.card h2{font-size:16px;margin:0 0 12px}
label{display:block;color:var(--muted);font-size:13px;margin:10px 0 4px}
input{width:100%;padding:9px 11px;border-radius:9px;border:1px solid var(--line);
background:#10131a;color:var(--text);font-size:14px}
input:focus{outline:2px solid var(--accent);border-color:transparent}
.book{border:1px dashed var(--line);border-radius:11px;padding:10px 12px;margin-top:10px}
button{border:0;border-radius:9px;padding:9px 16px;font-size:14px;cursor:pointer;
background:#232936;color:var(--text)}button:hover{filter:brightness(1.15)}
button:disabled{opacity:.45;cursor:not-allowed}
.primary{background:var(--accent);color:#fff;font-weight:600}
.danger{background:#5a2b2b;color:#ffb4b4}
.row{display:flex;gap:8px;flex-wrap:wrap;margin-top:14px}
.stages{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin-bottom:12px}
.stage{border:1px solid var(--line);border-radius:11px;padding:9px 10px;text-align:left;
background:#12151d}.stage b{display:block;font-size:14px}
.stage span{color:var(--muted);font-size:12px}
.stage.run{border-color:var(--accent)}.stage.done{border-color:var(--ok)}
.stage.fail{border-color:var(--bad)}
#bar{height:8px;background:#10131a;border-radius:99px;overflow:hidden;margin:8px 0}
#fill{height:100%;width:0;background:linear-gradient(90deg,var(--accent),var(--ok));
transition:width .4s}
#log{background:#0b0d11;border:1px solid var(--line);border-radius:11px;padding:12px;
height:420px;overflow:auto;font:13px/1.55 ui-monospace,Menlo,monospace;white-space:pre-wrap}
.note{color:var(--muted);font-size:13px}.warn{color:var(--warn)}
select{padding:9px;border-radius:9px;background:#10131a;color:var(--text);
border:1px solid var(--line)}
</style></head><body>
<header><h1>语雀 → 飞书迁移</h1>
<p>本地界面 · 只在本机运行 · 删除类操作先干跑预览、二次确认才执行</p></header>
<main>
<section class="card"><h2>① 配置</h2>
<label>飞书 App ID</label><input id="app_id" placeholder="cli_xxxxxxxx">
<label>App Secret（只在内存，不落盘）</label>
<input id="secret" type="password" autocomplete="off" placeholder="••••••••">
<div id="books"></div>
<div class="row"><button onclick="addBook()">+ 添加知识库</button></div>
<label>wandao export 命令模板（可后填）</label><input id="export_cmd" placeholder="含 --skip-attachments">
<label>wandao import 命令模板（可后填）</label><input id="import_cmd" placeholder="含 {image_max_width}">
<div class="row"><button class="primary" onclick="saveConfig()">保存配置</button></div>
<p class="note" id="cfgmsg"></p>
<p class="note">先只加一个小库试迁，跑通再加其余。目标 Wiki 必须是新建空 Wiki。</p>
</section>
<section class="card"><h2>② 运行</h2>
<div class="stages" id="stages"></div>
<div id="bar"><div id="fill"></div></div>
<div class="row">
<button class="primary" id="btnAll" onclick="run('all')">▶ 一键全流程</button>
<select id="bookSel"><option value="">全部库</option></select>
<button onclick="run('preflight')">体检</button>
<button onclick="run('verify')">对账</button>
<button onclick="run('backup')">备份</button>
</div>
<div class="row">
<button onclick="run('repair')">公式修复·干跑预览</button>
<button class="danger" id="btnRepairYes" disabled onclick="confirmRun('repair')">确认真修</button>
<button onclick="run('cleanup')">副产品清理·干跑预览</button>
<button class="danger" id="btnCleanupYes" disabled onclick="confirmRun('cleanup')">确认真删</button>
</div>
<p class="note warn">真修/真删按钮在对应干跑预览完成后才解锁；删除进回收站，可恢复。</p>
<div id="log"></div>
</section></main>
<script>
const TOKEN="__TOKEN__";let since=0,stageNames=[];
const H={"Content-Type":"application/json","X-Y2F-Token":TOKEN};
const $=id=>document.getElementById(id);
function bookHTML(){return `<div class="book">
<label>语雀知识库地址</label><input class="b_yuque" placeholder="https://www.yuque.com/用户名/库名">
<label>飞书 Wiki 首页链接</label><input class="b_wiki" placeholder="粘贴整条链接">
<label>预期篇数</label><input class="b_exp" type="number" min="1" placeholder="语雀里数一下">
<label>slug（留空自动推导）</label><input class="b_slug"></div>`}
function addBook(){$("books").insertAdjacentHTML("beforeend",bookHTML())}
addBook();
async function saveConfig(){
 const books=[...document.querySelectorAll(".book")].map(el=>({
  yuque_url:el.querySelector(".b_yuque").value,
  wiki_link:el.querySelector(".b_wiki").value,
  expected_docs:el.querySelector(".b_exp").value,
  slug:el.querySelector(".b_slug").value}));
 const r=await fetch("/api/config",{method:"POST",headers:H,body:JSON.stringify({
  app_id:$("app_id").value,secret:$("secret").value,books,
  export_cmd:$("export_cmd").value,import_cmd:$("import_cmd").value})});
 const d=await r.json();
 $("cfgmsg").textContent=d.ok?("✓ 已保存: "+d.books.join("、")+
  (d.warnings&&d.warnings.length?"；⚠ "+d.warnings.join("；"):"")):("✗ "+d.error);
 refreshState();
}
async function run(stage,confirm=false){
 const r=await fetch("/api/run",{method:"POST",headers:H,body:JSON.stringify(
  {stage,book:$("bookSel").value,confirm})});
 const d=await r.json();
 if(!d.ok)appendLog("✗ "+d.error);
}
function confirmRun(stage){
 if(confirm("已看过干跑清单？确认真执行 "+stage+"？删除进回收站可恢复。"))
  run(stage,true);
}
function appendLog(line){const el=$("log");el.textContent+=line+"\n";
 el.scrollTop=el.scrollHeight}
async function refreshState(){
 const d=await(await fetch("/api/state",{headers:H})).json();
 if(d.config.app_id)$("app_id").value=d.config.app_id;
 const sel=$("bookSel"),cur=sel.value;
 sel.innerHTML='<option value="">全部库</option>'+d.config.books.map(
  b=>`<option value="${b.slug}">${b.slug}（试迁）</option>`).join("");
 sel.value=cur;
 stageNames=d.stages.map(s=>s.name);
 $("stages").innerHTML=d.stages.map((s,i)=>
  `<button class="stage" id="st_${s.name}" onclick="run('${s.name}')">
   <b>${i+1}. ${s.name}</b><span>${s.label}</span></button>`).join("");
 $("btnRepairYes").disabled=!d.dry_done.includes("repair")||!!d.running;
 $("btnCleanupYes").disabled=!d.dry_done.includes("cleanup")||!!d.running;
 $("btnAll").disabled=!!d.running;
}
async function poll(){
 const d=await(await fetch("/api/events?since="+since,{headers:H})).json();
 for(const e of d.events){since=Math.max(since,e.seq);
  if(e.kind==="log")appendLog(e.line);
  if(e.kind==="progress"&&e.stage){
   const el=$("st_"+e.stage);
   if(e.index)$("fill").style.width=(e.index/e.total*100)+"%";
   if(el&&e.kind==="progress")el.classList.add("run");}
  if(e.kind==="run_done"){$("fill").style.width=e.rc===0?"100%":"0";
   appendLog(e.rc===0?"✓ 完成":"✗ 结束 rc="+e.rc);refreshState();}}
 setTimeout(poll,600);
}
refreshState();poll();
</script></body></html>
"""
