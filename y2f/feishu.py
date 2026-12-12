"""飞书 OpenAPI 客户端。transport 可注入，离线测试用 mock 替代网络。

已验证的接口事实（踩坑结论，勿改）：
- Wiki 节点分页 page_size 上限 50，Docx blocks 上限 500。
- 删除文档走 DELETE /drive/v1/files/{obj_token}?type={obj_type}；
  Wiki 节点 DELETE 接口不可用（返回 131002）。
- Wiki 根节点不能用删文档接口删（1061001），只能在界面手动删空间。
- DELETE 网络超时结果未知，禁止盲目重试，靠复跑干跑对账。
"""
import json
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://open.feishu.cn/open-apis"
KNOWN_TYPES = {"doc", "docx", "sheet", "bitable", "file", "folder", "mindnote", "slides"}


class FeishuError(Exception):
    pass


def _urllib_transport(method, url, body, headers, timeout):
    req = urllib.request.Request(
        url, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", "") if e.headers else "", e.read() or b"{}"


class FeishuClient:
    def __init__(self, app_id, secret, transport=None, sleep=time.sleep):
        self.app_id = app_id
        self._secret = secret
        self.transport = transport or _urllib_transport
        self.sleep = sleep
        self.token = None

    def request(self, method, path, body=None, auth=True, retry_unsafe=True, timeout=30,
                _refreshed=False):
        last = None
        for attempt in range(4):
            headers = {"Content-Type": "application/json"}
            if auth and self.token:
                headers["Authorization"] = "Bearer " + self.token
            try:
                status, _ctype, raw = self.transport(method, BASE + path, body, headers, timeout)
            except Exception:
                if retry_unsafe and attempt < 3:
                    self.sleep(2 ** attempt)
                    continue
                raise
            try:
                last = json.loads(raw or b"{}")
            except Exception:
                last = {"code": -status, "msg": (raw or b"")[:200].decode("utf-8", "replace")}
            if retry_unsafe and attempt < 3 and (
                    status == 429 or last.get("code") == 99991400 or status >= 500):
                self.sleep(2 ** attempt)
                continue
            if (auth and not _refreshed and self.token
                    and last.get("code") in (99991663, 99991664, 99991665)):
                self.token = None
                self.auth()  # 长任务 token 过期：刷新后原样重发一次
                return self.request(method, path, body, auth, retry_unsafe,
                                    timeout, _refreshed=True)
            return last
        return last

    def auth(self):
        d = self.request("POST", "/auth/v3/tenant_access_token/internal",
                         {"app_id": self.app_id, "app_secret": self._secret}, auth=False)
        if d.get("code") != 0 or not d.get("tenant_access_token"):
            raise FeishuError(f"取 tenant token 失败: {d.get('code')} {d.get('msg')}"
                              "（查 App ID/Secret、应用是否已发布、机器人能力是否启用）")
        self.token = d["tenant_access_token"]
        return self

    def paged(self, path, key="items"):
        page_size = 50 if "/wiki/" in path else 500
        out, page, seen = [], "", set()
        for _ in range(10000):
            sep = "&" if "?" in path else "?"
            q = urllib.parse.urlencode({"page_size": page_size,
                                        **({"page_token": page} if page else {})})
            d = self.request("GET", f"{path}{sep}{q}")
            if d.get("code") != 0:
                raise FeishuError(f"GET {path} 失败: {d.get('code')} {d.get('msg')}")
            data = d.get("data") or {}
            out += data.get(key) or []
            if not data.get("has_more"):
                return out
            page = data.get("page_token") or data.get("next_page_token") or ""
            if not page or page in seen:
                raise FeishuError(f"GET {path} 分页异常：has_more 但 page_token 无效")
            seen.add(page)
        raise FeishuError("分页过多，疑似接口异常")

    def space_id_of(self, root_token):
        d = self.request("GET", "/wiki/v2/spaces/get_node?token="
                         + urllib.parse.quote(root_token, safe=""))
        node = ((d.get("data") or {}).get("node")) or {}
        if d.get("code") != 0 or not node.get("space_id"):
            raise FeishuError(f"解析 Wiki 失败 token={root_token[:6]}…: {d.get('code')} {d.get('msg')}"
                              "（查 token 是否为 Wiki 首页链接末段、应用是否已加为该 Wiki 管理员）")
        return node["space_id"], node

    def collect_nodes(self, root_token):
        """返回 (space_id, 节点列表)。节点带 _depth/_parent，根节点 depth=0。"""
        space, root = self.space_id_of(root_token)
        root = dict(root, _depth=0, _parent="")
        alln, seen, stack = [root], {root_token}, [(root_token, 0)]
        while stack:
            parent, depth = stack.pop()
            path = (f"/wiki/v2/spaces/{space}/nodes?parent_node_token="
                    + urllib.parse.quote(parent, safe=""))
            for n in self.paged(path):
                nt = n.get("node_token")
                if not nt or nt in seen:
                    continue
                seen.add(nt)
                n = dict(n, _depth=depth + 1, _parent=parent)
                alln.append(n)
                if n.get("has_child"):
                    stack.append((nt, depth + 1))
        return space, alln

    def doc_blocks(self, obj_token):
        return self.paged(f"/docx/v1/documents/{urllib.parse.quote(obj_token, safe='')}/blocks")

    def drive_root_files(self):
        out, page, seen = [], "", set()
        while True:
            q = "/drive/v1/files?page_size=200" + (
                "&page_token=" + urllib.parse.quote(page, safe="") if page else "")
            d = self.request("GET", q)
            if d.get("code") != 0:
                raise FeishuError(f"列云盘根目录失败: {d.get('code')} {d.get('msg')}")
            data = d.get("data") or {}
            out += data.get("files") or []
            if not data.get("has_more"):
                return out
            page = data.get("next_page_token") or ""
            if not page or page in seen:
                raise FeishuError("云盘分页异常")
            seen.add(page)

    def delete_file(self, token, typ):
        """返回 ok/fail/unknown。网络异常=unknown，绝不重试。"""
        path = (f"/drive/v1/files/{urllib.parse.quote(token, safe='')}"
                f"?type={urllib.parse.quote(typ)}")
        try:
            r = self.request("DELETE", path, retry_unsafe=False, timeout=10)
        except Exception as e:
            return "unknown", f"网络异常结果未知: {e}"
        if r.get("code") == 0 and not (r.get("data") or {}).get("task_id"):
            return "ok", ""
        if r.get("code") == 0:
            return "unknown", "异步删除任务，靠复跑干跑确认"
        return "fail", f"{r.get('code')} {r.get('msg', '')}"

    def patch_block_elements(self, doc, block, elements):
        r = self.request(
            "PATCH",
            f"/docx/v1/documents/{urllib.parse.quote(doc, safe='')}"
            f"/blocks/{urllib.parse.quote(block, safe='')}",
            {"update_text_elements": {"elements": elements}}, retry_unsafe=False)
        return r.get("code") == 0, f"{r.get('code')} {r.get('msg', '')}"

    def download(self, path, dest):
        """下载二进制到 dest，返回 (content_type, error_dict)。"""
        for attempt in range(3):
            headers = {"Authorization": "Bearer " + (self.token or "")}
            try:
                status, ctype, raw = self.transport("GET", BASE + path, None, headers, 60)
            except Exception:
                if attempt < 2:
                    self.sleep(2 ** attempt)
                    continue
                raise
            if "application/json" in (ctype or "") or status >= 400:
                if attempt < 2 and (status == 429 or status >= 500):
                    self.sleep(2 ** attempt)
                    continue
                try:
                    return None, json.loads(raw or b"{}")
                except Exception:
                    return None, {"code": -status}
            with open(dest, "wb") as f:
                f.write(raw)
            return ctype, None
        return None, {"code": -1}
