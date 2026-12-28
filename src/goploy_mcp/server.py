"""goploy-mcp: goploy 运维平台 MCP server (stdio)

封装 goploy 的用户/分组/服务器/部署查询与远程命令执行：
  - user_info        当前登录用户信息
  - namespaces       分组(namespace)列表
  - servers          分组下的服务器列表（支持 server_id/server_name 寻址）
  - deploy_list      分组下的可部署项目列表（部署依据，支持按 name 过滤）
  - deploy_publish   发布（触发真实部署）项目，confirm 两段式确认闸门
  - deploy_progress  按发布令牌查询发布进度，状态归一 + 可选服务端阻塞等待
  - exec             在指定服务器上一次性执行 shell 命令
  - upload_file      上传本地文件到指定服务器目录（multipart/form-data）

所有工具返回结构化 dict（MCP structuredContent；旧客户端退化为 JSON 文本）。
「需要选择」（多分组/多服务器/多项目同名）为正常返回：{needSelect: true, ...候选}，
不抛异常；只有真正的失败才走 error 通道。

认证：账号密码自动登录换取 JWT cookie；每次响应的 Set-Cookie 新 token
即时持久化（goploy 为滑动续期，活跃状态下永不过期）。
"""

import base64
import hashlib
import json
import mimetypes
import os
import re
import socket
import ssl
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote, urlencode, urlsplit

from mcp.server.fastmcp import FastMCP
from pydantic import Field

STATE_DIR = Path("~/.cache/goploy-mcp").expanduser()
STATE_PATH = STATE_DIR / "state.json"

# 凭证来源的环境变量（推荐方式，可由 OpenCode 等宿主通过 mcp environment 注入）
ENV_HOST = "GOPLOY_HOST"
ENV_ACCOUNT = "GOPLOY_ACCOUNT"
ENV_PASSWORD = "GOPLOY_PASSWORD"

LOGIN_EXPIRED = 10086
ACCOUNT_DISABLED = 10000

# WAF 会拦截 Python-urllib 默认 UA（Python-urllib/3.x → HTTP 403），全链路统一伪装浏览器 UA
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36")

DEPLOY_STATE = {0: "未部署", 1: "部署中", 2: "部署成功", 3: "部署失败"}
# 状态归一枚举（所有 deploy_progress 返回统一带 status 字段）：
PROGRESS_STATUS = {0: "failed", 1: "running", 2: "success"}       # getPublishProgress 的 state
DEPLOY_STATE_TO_STATUS = {0: "unknown", 1: "running", 2: "success", 3: "failed"}  # getList 的 deployState（0=未部署→unknown）
PROGRESS_INTERVAL = 2  # deploy_progress 轮询间隔（秒）

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07]*(?:\x07|\x1b\\)|\x1b[=>]")
PROMPT_RE = re.compile(r"\][#$] ")


class GoployError(Exception):
    """业务错误，消息直接呈现给 LLM/用户"""


class WSRejectedError(GoployError):
    """WebSocket 握手被服务端拒绝（非 101），常见原因为 token 失效"""


def load_config() -> dict:
    """凭证加载：只读环境变量 GOPLOY_HOST/GOPLOY_ACCOUNT/GOPLOY_PASSWORD
    （由 OpenCode 等宿主通过 mcp environment 注入）。返回 {host, account, password}。"""
    cfg = {"host": os.environ.get(ENV_HOST, "").strip(),
           "account": os.environ.get(ENV_ACCOUNT, "").strip(),
           "password": os.environ.get(ENV_PASSWORD, "").strip()}
    missing = [k for k, v in cfg.items() if not v]
    if missing:
        raise GoployError(
            f"缺少凭证配置: {', '.join(missing)}。"
            f"请设置环境变量 {ENV_HOST}/{ENV_ACCOUNT}/{ENV_PASSWORD}"
        )
    return cfg


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    return {"token": "", "namespaces": []}


def save_state(**kwargs) -> dict:
    st = load_state()
    st.update(kwargs)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STATE_PATH)
    return st


def _extract_token(headers) -> str:
    """从 Set-Cookie 头里解析 goploy_token（滑动续期的新 token）"""
    for value in headers.get_all("Set-Cookie") or []:
        m = re.search(r"(?:^|;\s*)goploy_token=([^;]+)", value)
        if m:
            return m.group(1).strip()
    return ""


def _http(path: str, method: str = "GET", body: dict | None = None,
          token: str = "", namespace_id: int = 0,
          raw_body: bytes | None = None, content_type: str = "",
          timeout: int = 15) -> tuple[int, str, object, str]:
    """返回 (code, message, data, set_cookie_token)

    body 走 JSON；raw_body 用于 multipart 等原始字节请求（此时 content_type 必填）。
    """
    cfg = load_config()
    url = cfg["host"].rstrip("/") + path
    if raw_body is not None:
        data = raw_body
    elif body is not None:
        data = json.dumps(body).encode()
    else:
        data = None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("User-Agent", USER_AGENT)
    req.add_header("Accept", "application/json")
    req.add_header("G-N-ID", str(namespace_id))
    if data is not None:
        req.add_header("Content-Type", content_type or "application/json")
    if token:
        req.add_header("Cookie", f"goploy_token={token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            new_token = _extract_token(resp.headers)
    except urllib.error.HTTPError as e:
        raise GoployError(f"HTTP {e.code}: {path} {e.reason}")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise GoployError(f"请求 goploy 失败: {e}（检查 GOPLOY_HOST/网络连通性）")
    except json.JSONDecodeError:
        raise GoployError(f"响应不是 JSON: {path}")
    return int(payload.get("code", -1)), payload.get("message", ""), payload.get("data"), new_token


def login() -> dict:
    """账号密码登录；成功返回最新 state（含 token 与分组列表）。失败不重试（防锁号）。"""
    cfg = load_config()
    code, msg, data, cookie_token = _http(
        "/user/login", "POST",
        {"account": cfg["account"], "password": cfg["password"]},
    )
    if code != 0:
        raise GoployError(
            f"goploy 登录失败: {msg}（连续失败会锁号 15 分钟，请检查 GOPLOY_* 环境变量后再试）"
        )
    token = ""
    namespaces = []
    if isinstance(data, dict):
        token = data.get("token", "")
        # 兼容两种 schema：新版 {"namespaceId","namespaceName"} / 部署版 {"id","name","role_id"}
        raw = data.get("namespaceList") or []
        for n in raw:
            if not isinstance(n, dict):
                continue
            ns_id = n.get("namespaceId", n.get("id"))
            if ns_id is None:
                continue
            item = {"namespaceId": int(ns_id),
                    "namespaceName": n.get("namespaceName", n.get("name", ""))}
            if n.get("role_id") is not None:
                item["roleId"] = n["role_id"]
            namespaces.append(item)
    token = cookie_token or token
    if not token:
        raise GoployError("登录成功但未返回 token")
    return save_state(token=token, namespaces=namespaces)


def api_call(path: str, method: str = "GET", body: dict | None = None,
             namespace_id: int | None = None) -> object:
    """带自动登录/续期的 API 调用。LoginExpired 自动重登一次。"""
    st = load_state()
    if not st.get("token"):
        st = login()

    def once(token: str, ns: int):
        code, msg, data, new_token = _http(path, method, body, token, ns)
        if new_token:
            save_state(token=new_token)
        return code, msg, data

    ns = namespace_id if namespace_id is not None else 0
    code, msg, data = once(st["token"], ns)
    if code == LOGIN_EXPIRED:
        st = login()
        code, msg, data = once(st["token"], ns)
    if code == ACCOUNT_DISABLED:
        raise GoployError("账号已被禁用，请联系管理员")
    if code != 0:
        raise GoployError(f"goploy 接口错误 code={code}: {msg} ({path})")
    return data


def get_namespaces() -> list[dict]:
    """分组列表：由登录响应提供。"""
    st = load_state()
    if not st.get("token") or not st.get("namespaces"):
        st = login()
    if st.get("namespaces"):
        return st["namespaces"]
    raise GoployError("登录响应不含分组列表，当前 goploy 版本不受支持")


def _need_select(kind: str, key: str, items: list[dict]) -> dict:
    """「请选择」结构化返回：成功语义（附全量候选），不走异常通道"""
    kind_cn = {"namespace": "分组", "server": "服务器", "project": "项目"}[kind]
    id_field = {"namespace": "namespace_id", "server": "server_id 或 server_name",
                "project": "project_id 或 project_name"}[kind]
    return {"needSelect": True, "type": kind, key: items,
            "hint": f"存在多个{kind_cn}，请选定后带 {id_field} 参数重试（候选见 {key}）"}


def pick_namespace(namespace_id: int | None) -> int | None:
    """选定分组 id：显式指定则校验；未指定时唯一分组自动选、多分组返回 None（待选）"""
    nss = get_namespaces()
    if namespace_id is not None:
        known = {ns["namespaceId"] for ns in nss}
        if nss and namespace_id not in known:
            raise GoployError(
                f"namespace_id={namespace_id} 不在可用分组中: "
                + json.dumps(nss, ensure_ascii=False))
        return namespace_id
    return nss[0]["namespaceId"] if len(nss) == 1 else None


def _server_brief(servers: list[dict]) -> list[dict]:
    return [{"id": s.get("id"), "name": s.get("name"), "ip": s.get("ip")} for s in servers]


def pick_server(ns_id: int, server_id: int | None, server_name: str = "") -> tuple[int | None, list[dict]]:
    """选定服务器 id：server_id 显式优先；server_name 唯一匹配自动解析。
    返回 (server_id, 候选)；server_id 为 None 时候选非空（多义或未指定且多台）"""
    if server_id is not None:
        return server_id, []
    data = api_call("/server/getOption", namespace_id=ns_id)
    servers = (data or {}).get("list") or []
    if server_name:
        low = server_name.strip().lower()
        hits = [s for s in servers if str(s.get("name", "")).strip().lower() == low]
        if len(hits) == 1:
            return int(hits[0]["id"]), []
        if not hits:
            raise GoployError(f"server_name={server_name!r} 无匹配。可用服务器: "
                              + json.dumps(_server_brief(servers), ensure_ascii=False))
        return None, _server_brief(hits)
    if len(servers) == 1:
        return int(servers[0]["id"]), []
    return None, _server_brief(servers)


def _project_brief(projects: list[dict]) -> list[dict]:
    return [{"id": p.get("id"), "name": p.get("name"), "branch": p.get("branch"),
             "deployStateDesc": DEPLOY_STATE.get(p.get("deployState"), "未知")}
            for p in projects]


def pick_project(ns_id: int, project_id: int | None, project_name: str = "") -> tuple[dict | None, list[dict]]:
    """选定项目（返回 getList 原始条目）：project_id 显式优先（校验存在）；
    project_name 唯一匹配自动解析。返回 (项目, 候选)；项目为 None 时候选非空（多义）"""
    projects = deploy_list_raw(ns_id)
    if project_id is not None:
        for p in projects:
            if p.get("id") == int(project_id):
                return p, []
        raise GoployError(f"project_id={project_id} 不存在。可用项目: "
                          + json.dumps(_project_brief(projects), ensure_ascii=False))
    if project_name:
        low = project_name.strip().lower()
        hits = [p for p in projects if str(p.get("name", "")).strip().lower() == low]
        if len(hits) == 1:
            return hits[0], []
        if not hits:
            raise GoployError(f"project_name={project_name!r} 无匹配。可用项目: "
                              + json.dumps(_project_brief(projects), ensure_ascii=False))
        return None, _project_brief(hits)
    return None, _project_brief(projects)


def deploy_list_raw(namespace_id: int) -> list[dict]:
    """原始项目列表（/deploy/getList 的 data.list）"""
    data = api_call("/deploy/getList", namespace_id=namespace_id)
    return (data or {}).get("list") or []


def project_summary(p: dict) -> dict:
    """单个项目的状态摘要（publish 兜底 / progress 回退共用）"""
    return {"projectId": p.get("id"), "name": p.get("name"), "branch": p.get("branch"),
            "deployState": p.get("deployState"),
            "deployStateDesc": DEPLOY_STATE.get(p.get("deployState"), "未知"),
            "publisherName": p.get("publisherName"),
            "updateTime": p.get("updateTime"),
            "lastPublishToken": p.get("lastPublishToken")}


# ---------------- WebSocket 一次性终端执行 ----------------

class _WS:
    """极简 RFC6455 客户端：握手 + 收发文本帧（仅服务 goploy /ws/xterm）"""

    def __init__(self, sock: socket.socket):
        self.s = sock
        self.buf = b""
        self.handshake_head = b""

    @classmethod
    def connect(cls, host: str, path: str, cookie: str) -> "_WS":
        parts = urlsplit(host)
        hostname, port = parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)
        sock = socket.create_connection((hostname, port), timeout=15)
        try:
            if parts.scheme == "https":
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=hostname)
            key = base64.b64encode(os.urandom(16)).decode()
            req = (f"GET {path} HTTP/1.1\r\nHost: {hostname}:{port}\r\n"
                   f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                   f"Origin: {parts.scheme}://{hostname}:{port}\r\n"
                   f"Cookie: {cookie}\r\nUser-Agent: {USER_AGENT}\r\n\r\n")
            sock.sendall(req.encode())
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = sock.recv(4096)
                if not chunk:
                    raise GoployError("WebSocket 握手失败: 连接被关闭")
                head += chunk
            status = head.split(b"\r\n", 1)[0].decode(errors="replace")
            if " 101 " not in status + " ":
                raise WSRejectedError(f"WebSocket 握手被拒绝: {status}（token 可能已失效）")
        except Exception:
            try:
                sock.close()
            except OSError:
                pass
            raise
        ws = cls(sock)
        ws.buf = head.split(b"\r\n\r\n", 1)[1]
        ws.handshake_head = head  # 供上层解析 Set-Cookie
        return ws

    def _send_frame(self, first_byte: int, payload: bytes):
        """发送客户端掩码帧（text/pong/close 共用）"""
        header = bytearray([first_byte])
        mask = os.urandom(4)
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += n.to_bytes(2, "big")
        else:
            header.append(0x80 | 127)
            header += n.to_bytes(8, "big")
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.s.sendall(bytes(header) + mask + masked)

    def send_text(self, payload: bytes):
        self._send_frame(0x81, payload)

    def _next_frame(self):
        """解析 buf 中的下一帧；数据不足返回 None"""
        if len(self.buf) < 2:
            return None
        b1, b2 = self.buf[0], self.buf[1]
        ln = b2 & 0x7F
        off = 2
        if ln == 126:
            if len(self.buf) < 4:
                return None
            ln = int.from_bytes(self.buf[2:4], "big")
            off = 4
        elif ln == 127:
            if len(self.buf) < 10:
                return None
            ln = int.from_bytes(self.buf[2:10], "big")
            off = 10
        if b2 & 0x80:
            off += 4  # 服务端帧按规范不带掩码，防御性跳过
        if len(self.buf) < off + ln:
            return None
        opcode = b1 & 0x0F
        payload = bytes(self.buf[off:off + ln])
        self.buf = self.buf[off + ln:]
        return opcode, payload

    def _pong(self, payload: bytes):
        self._send_frame(0x8A, payload)

    def recv_text(self, timeout: float) -> str:
        """读一段时间内的所有文本帧，拼接返回"""
        deadline = time.time() + timeout
        out = bytearray()
        while time.time() < deadline:
            frame = self._next_frame()
            if frame is None:
                self.s.settimeout(max(0.05, deadline - time.time()))
                try:
                    chunk = self.s.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                self.buf += chunk
                continue
            opcode, payload = frame
            if opcode in (1, 2, 0):
                out += payload
            elif opcode == 9:  # ping -> pong
                try:
                    self._pong(payload)
                except OSError:
                    break
            elif opcode == 8:  # close
                break
        return out.decode("utf-8", "replace")

    def close(self):
        try:
            self._send_frame(0x88, b"")
        except OSError:
            pass
        try:
            self.s.close()
        except OSError:
            pass


def ws_exec(command: str, server_id: int, namespace_id: int, timeout_s: int) -> str:
    """一次性连接 /ws/xterm：等提示符 -> 发命令 -> 哨兵判完成 -> 清洗输出"""
    st = load_state()
    if not st.get("token"):
        st = login()
    cfg = load_config()
    ws_path = f"/ws/xterm?G-N-ID={namespace_id}&serverId={server_id}&rows=50&cols=200"
    try:
        ws = _WS.connect(cfg["host"], ws_path, f"goploy_token={st['token']}")
    except WSRejectedError:
        # 与 api_call 一致：token 失效自动重登一次后重试（登录失败不会重试）
        st = login()
        ws = _WS.connect(cfg["host"], ws_path, f"goploy_token={st['token']}")
    try:
        new_token = _extract_token_from_raw(ws.handshake_head.decode("latin-1", "replace"))
        if new_token:
            save_state(token=new_token)
        # 阶段1：等 shell 提示符（登录横幅之后），最多 5s
        banner = ""
        deadline = time.time() + 5
        while time.time() < deadline:
            banner += ws.recv_text(0.4)
            if PROMPT_RE.search(ANSI_RE.sub("", banner)):
                break
        # 阶段2：发命令 + 哨兵，读到哨兵或超时
        # 注意：回显行里哨兵带引号（__MCP_"DONE_xx"__），只有真实输出行才是完整哨兵，
        # 避免 find(sentinel) 命中回显导致提前截断
        mark = os.urandom(3).hex()
        sentinel = f"__MCP_DONE_{mark}__"
        ws.send_text(f'{command}; echo __MCP_"DONE_{mark}"__\n'.encode())
        raw = ""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            raw += ws.recv_text(0.5)
            if sentinel in ANSI_RE.sub("", raw):
                break
    finally:
        ws.close()

    clean = ANSI_RE.sub("", banner + raw).replace("\r", "")
    # 截掉哨兵及其后内容（新提示符）
    pos = clean.find(sentinel)
    if pos >= 0:
        clean = clean[:pos]
    # 截掉首个提示符之前的内容（登录横幅 + 提示符 + 回显命令头）
    m = PROMPT_RE.search(clean)
    if m:
        clean = clean[m.end():]
    # 去掉回显的哨兵命令行与空行噪音
    lines = [ln for ln in clean.split("\n") if "echo __MCP_" not in ln]
    return "\n".join(lines).strip("\n")


def _extract_token_from_raw(head: str) -> str:
    m = re.search(r"set-cookie:\s*goploy_token=([^;\r\n]+)", head, re.IGNORECASE)
    return m.group(1).strip() if m else ""


# ---------------- 文件上传 ----------------

def _build_multipart(filename: str, content: bytes) -> tuple[bytes, str]:
    """构造单文件 multipart/form-data 请求体，返回 (body, Content-Type 头)"""
    boundary = "----GoployMcp" + os.urandom(16).hex()
    ctype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    safe_name = filename.replace("\\", "\\\\").replace('"', '\\"')
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
        f"Content-Type: {ctype}\r\n\r\n"
    ).encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
    return head + content + tail, f"multipart/form-data; boundary={boundary}"


def upload_file_raw(local_path: str, remote_dir: str, filename: str,
                    server_id: int, namespace_id: int, timeout_s: int) -> dict:
    """执行 /server/uploadFile 上传（自动登录/续期，token 失效重登一次）"""
    p = Path(local_path).expanduser()
    if not p.is_file():
        raise GoployError(f"本地文件不存在或不是普通文件: {local_path}")
    content = p.read_bytes()
    body, ctype = _build_multipart(filename, content)
    query = urlencode([("G-N-ID", namespace_id), ("id", server_id), ("filePath", remote_dir)])
    path = f"/server/uploadFile?{query}"
    st = load_state()
    if not st.get("token"):
        st = login()

    def once(token: str):
        code, msg, data, new_token = _http(
            path, "POST", token=token, namespace_id=namespace_id,
            raw_body=body, content_type=ctype, timeout=timeout_s)
        if new_token:
            save_state(token=new_token)
        return code, msg, data

    code, msg, data = once(st["token"])
    if code == LOGIN_EXPIRED:
        st = login()
        code, msg, data = once(st["token"])
    if code == ACCOUNT_DISABLED:
        raise GoployError("账号已被禁用，请联系管理员")
    if code != 0:
        raise GoployError(f"goploy 接口错误 code={code}: {msg} ({path})")
    remote_path = "/" + filename if remote_dir == "/" else remote_dir + "/" + filename
    return {"namespaceId": namespace_id, "serverId": server_id,
            "localPath": str(p), "remoteDir": remote_dir, "filename": filename,
            "remotePath": remote_path, "size": len(content),
            "md5": hashlib.md5(content).hexdigest(), "uploaded": True}


# ---------------- MCP tools ----------------

mcp = FastMCP("goploy-mcp")

_NS_DESC = ("分组(namespace) id；多分组账号必须指定，合法值用 namespaces 工具查看"
            "（多分组时不传会返回 needSelect 提示与候选列表）")


@mcp.tool()
def user_info() -> dict[str, Any]:
    """获取当前 goploy 登录用户信息（用户名/角色/权限）。"""
    nss = get_namespaces()
    ns_id = nss[0]["namespaceId"] if nss else 0
    data = api_call("/user/info", namespace_id=ns_id)
    return {"userInfo": data}


@mcp.tool()
def namespaces() -> dict[str, Any]:
    """列出当前账号可用的所有分组(namespace)，供其他工具指定 namespace_id。"""
    return {"namespaces": get_namespaces()}


@mcp.tool()
def servers(namespace_id: Annotated[int | None, Field(description=_NS_DESC)] = None) -> dict[str, Any]:
    """列出分组下的服务器（id/name/ip/负责人）。namespace_id 不传时：唯一分组自动选择，
    多分组返回 needSelect 与候选列表。"""
    ns_id = pick_namespace(namespace_id)
    if ns_id is None:
        return _need_select("namespace", "namespaces", get_namespaces())
    data = api_call("/server/getOption", namespace_id=ns_id)
    servers_ = (data or {}).get("list") or []
    brief = [{"id": s.get("id"), "name": s.get("name"), "ip": s.get("ip"),
              "owner": s.get("owner"), "description": s.get("description")} for s in servers_]
    return {"namespaceId": ns_id, "count": len(brief), "servers": brief}


@mcp.tool()
def deploy_list(namespace_id: Annotated[int | None, Field(description=_NS_DESC)] = None,
                name: Annotated[str | None, Field(description="按项目名子串过滤（可选，大小写不敏感）")] = None) -> dict[str, Any]:
    """列出分组下的可部署项目（部署依据：项目 id/name、分支、部署状态、最近发布令牌等）。
    namespace_id 不传时：唯一分组自动选择，多分组返回 needSelect 与候选列表。"""
    ns_id = pick_namespace(namespace_id)
    if ns_id is None:
        return _need_select("namespace", "namespaces", get_namespaces())
    projects = deploy_list_raw(ns_id)
    if name:
        low = name.strip().lower()
        projects = [p for p in projects if low in str(p.get("name", "")).lower()]
    brief = [{"id": p.get("id"), "name": p.get("name"), "repoType": p.get("repoType"),
              "url": p.get("url"), "branch": p.get("branch"), "path": p.get("path"),
              "environment": p.get("environment"), "review": p.get("review"),
              "deployState": p.get("deployState"),
              "deployStateDesc": DEPLOY_STATE.get(p.get("deployState"), "未知"),
              "publisherName": p.get("publisherName"), "updateTime": p.get("updateTime"),
              "lastPublishToken": p.get("lastPublishToken")} for p in projects]
    return {"namespaceId": ns_id, "count": len(brief), "projects": brief,
            "filter": name or None}


@mcp.tool()
def deploy_publish(
    project_id: Annotated[int | None, Field(description="项目 id（deploy_list 里的 id）；与 project_name 二选一，优先于 project_name")] = None,
    project_name: Annotated[str, Field(description="项目名（与 project_id 二选一，大小写不敏感；须唯一匹配，多义会返回候选）")] = "",
    confirm: Annotated[bool, Field(description="发布确认闸门：不传或 false 时只返回待发布项目摘要不执行；确认无误后带 confirm=true 才真正触发发布")] = False,
    commit: Annotated[str, Field(description="要发布的 commit，留空用项目当前配置")] = "",
    branch: Annotated[str, Field(description="要发布的分支，留空用项目默认分支")] = "",
    server_ids: Annotated[list[int] | None, Field(description="可选，仅发布到项目绑定的部分服务器（灰度发布）")] = None,
    namespace_id: Annotated[int | None, Field(description=_NS_DESC)] = None,
) -> dict[str, Any]:
    """发布（触发真实部署）项目，两段式确认：
    1) 首次调用（不带 confirm=true）返回待发布项目摘要与参数（confirmRequired=true），不执行任何变更；
    2) 核对无误后带 confirm=true 重新调用，才真正发布。
    commit/branch 留空则使用项目配置的默认值；开启审核(review)的项目必须提供 commit。
    部分自建服务端 publish 不回 token，会自动查 deploy_list 兜底取 lastPublishToken 与初始状态。"""
    ns_id = pick_namespace(namespace_id)
    if ns_id is None:
        return _need_select("namespace", "namespaces", get_namespaces())
    if project_id is None and not project_name:
        raise GoployError("必须提供 project_id 或 project_name 其一（可用 deploy_list 查看项目）")
    project, candidates = pick_project(ns_id, project_id, project_name)
    if project is None:
        return _need_select("project", "projects", candidates)
    pid = int(project["id"])
    summary = project_summary(project)
    if not confirm:
        return {"confirmRequired": True, "project": summary,
                "publishParams": {"projectId": pid, "commit": commit or "(项目默认)",
                                  "branch": branch or "(项目默认)",
                                  "serverIds": [int(s) for s in server_ids] if server_ids else "(项目全部服务器)"},
                "hint": "以上为即将发布的项目与参数，确认无误后带 confirm=true 重新调用本工具触发发布"}
    body: dict = {"projectId": pid, "commit": commit, "branch": branch}
    if server_ids:
        body["serverIds"] = [int(s) for s in server_ids]
    data = api_call("/deploy/publish", "POST", body, namespace_id=ns_id)
    token = data.get("token", "") if isinstance(data, dict) else ""
    result: dict = {"token": token, "tokenSource": "publish", "project": summary}
    if not token:
        # 兜底：服务端不回 token 时立即查 getList 取 lastPublishToken 与初始状态
        for p in deploy_list_raw(ns_id):
            if p.get("id") == pid:
                result["project"] = project_summary(p)
                result["token"] = p.get("lastPublishToken") or ""
                result["tokenSource"] = "getList"
                break
    result["hint"] = ("发布已触发，可用 deploy_progress(last_publish_token=token, wait_seconds=60) 等待完成"
                      if result["token"]
                      else "发布已触发，但未能获取发布令牌；可用 deploy_list 轮询项目 deployState")
    return result


def _progress_once(ns_id: int, token: str) -> dict:
    """查询一次发布进度并归一状态（status 统一，原始口径字段透传）"""
    try:
        data = api_call(f"/deploy/getPublishProgress?lastPublishToken={quote(token)}",
                        namespace_id=ns_id)
    except GoployError as orig:
        # 回退：无 getPublishProgress 路由的自建服务端，用 getList 按令牌匹配项目状态
        try:
            projects = deploy_list_raw(ns_id)
        except GoployError:
            raise orig
        for p in projects:
            if p.get("lastPublishToken") == token:
                out = project_summary(p)
                out["status"] = DEPLOY_STATE_TO_STATUS.get(p.get("deployState"), "unknown")
                out["source"] = "fallback:getList"
                return out
        raise
    state = data.get("state") if isinstance(data, dict) else None
    out = dict(data) if isinstance(data, dict) else {"raw": data}
    out["status"] = PROGRESS_STATUS.get(state, "unknown")
    out["stateDesc"] = {0: "失败", 1: "进行中", 2: "完成"}.get(state, "未知")
    out["source"] = "getPublishProgress"
    return out


@mcp.tool()
def deploy_progress(
    last_publish_token: Annotated[str, Field(description="发布令牌，来自 deploy_publish 返回或 deploy_list 的 lastPublishToken")],
    namespace_id: Annotated[int | None, Field(description=_NS_DESC)] = None,
    wait_seconds: Annotated[int, Field(description="服务端阻塞等待直到部署到终态（success/failed）再返回，0-120 秒；无 sleep 的调用环境推荐传 60 一次拿结果")] = 0,
) -> dict[str, Any]:
    """按发布令牌查询发布进度。返回统一状态 status（归一枚举）：
    running=进行中 / success=成功 / failed=失败 / unknown=未知（如回退口径的「未部署」）。
    原始口径字段一并透传：getPublishProgress 路径为 state（1=进行中 2=完成 0=失败）+ stateDesc；
    自建服务端无该路由时自动回退 deploy_list 按令牌匹配（source=fallback:getList），
    透传 deployState（0=未部署 1=部署中 2=成功 3=失败）+ deployStateDesc，调用方无需区分两套口径。
    wait_seconds>0 时在服务端轮询直至终态或超时（超时返回当前状态且 done=false）。"""
    ns_id = pick_namespace(namespace_id)
    if ns_id is None:
        return _need_select("namespace", "namespaces", get_namespaces())
    wait_seconds = max(0, min(int(wait_seconds), 120))
    start = time.monotonic()
    while True:
        out = _progress_once(ns_id, last_publish_token)
        done = out.get("status") in ("success", "failed")
        elapsed = time.monotonic() - start
        if done or elapsed >= wait_seconds:
            out["done"] = done
            out["waitedSeconds"] = round(elapsed, 1)
            return out
        time.sleep(PROGRESS_INTERVAL)


@mcp.tool()
def exec(command: str,
         server_id: Annotated[int | None, Field(description="服务器 id（可用 servers 工具查看）；与 server_name 二选一，优先于 server_name")] = None,
         server_name: Annotated[str, Field(description="服务器名（与 server_id 二选一，大小写不敏感；须唯一匹配，多义会返回候选）")] = "",
         namespace_id: Annotated[int | None, Field(description=_NS_DESC)] = None,
         timeout_s: Annotated[int, Field(description="命令超时秒数 1-120，交互式命令会被切断")] = 8) -> dict[str, Any]:
    """在 goploy 管理的服务器上一次性执行 shell 命令，返回 {serverId, output}（output 已清理 ANSI）。
    适合 ps/df/cat/脚本等一次性命令；交互式命令(如 top)会在 timeout_s 秒后被切断。
    server_id/server_name 都不传时自动解析（唯一则自动选，多台返回 needSelect 与候选列表）。"""
    timeout_s = max(1, min(int(timeout_s), 120))
    ns_id = pick_namespace(namespace_id)
    if ns_id is None:
        return _need_select("namespace", "namespaces", get_namespaces())
    sid, candidates = pick_server(ns_id, server_id, server_name)
    if sid is None:
        return _need_select("server", "servers", candidates)
    output = ws_exec(command, sid, ns_id, timeout_s) or "(无输出)"
    return {"serverId": sid, "output": output}


@mcp.tool()
def upload_file(
    local_path: Annotated[str, Field(description="本地文件路径（仅支持单个文件，不支持目录）")],
    remote_dir: Annotated[str, Field(description="目标服务器上的绝对目录路径（如 /tmp，或 /www/wwwroot/app），目录需已存在")],
    server_id: Annotated[int | None, Field(description="服务器 id（可用 servers 工具查看）；与 server_name 二选一，优先于 server_name")] = None,
    server_name: Annotated[str, Field(description="服务器名（与 server_id 二选一，大小写不敏感；须唯一匹配，多义会返回候选）")] = "",
    namespace_id: Annotated[int | None, Field(description=_NS_DESC)] = None,
    filename: Annotated[str, Field(description="上传后的文件名（可选，默认用本地文件名；不能包含路径分隔符，同名文件会被覆盖）")] = "",
    timeout_s: Annotated[int, Field(description="上传 HTTP 请求超时秒数 1-120，默认 60")] = 60,
) -> dict[str, Any]:
    """上传本地文件到指定 goploy 服务器目录（POST /server/uploadFile，multipart/form-data 字段名 file）。
    remote_dir 需为已存在的绝对目录；返回 {namespaceId, serverId, localPath, remotePath, size, md5, uploaded}，
    可用返回的 md5 在服务器上 md5sum 核对。server_id/server_name 都不传时自动解析（唯一自动选，多台返回 needSelect）。"""
    local_path = (local_path or "").strip()
    remote_dir = (remote_dir or "").strip()
    if not local_path:
        raise GoployError("local_path 不能为空")
    if not remote_dir:
        raise GoployError("remote_dir 不能为空")
    if not remote_dir.startswith("/"):
        raise GoployError(f"remote_dir 必须是绝对路径: {remote_dir!r}")
    remote_dir = remote_dir.rstrip("/") or "/"
    p = Path(local_path).expanduser()
    if not p.is_file():
        raise GoployError(f"本地文件不存在或不是普通文件: {local_path}")
    name = (filename or "").strip() or p.name
    if not name or any(ch in name for ch in "/\\\r\n"):
        raise GoployError(f"filename 不合法: {name!r}（不能包含路径分隔符或换行）")
    timeout_s = max(1, min(int(timeout_s), 120))
    ns_id = pick_namespace(namespace_id)
    if ns_id is None:
        return _need_select("namespace", "namespaces", get_namespaces())
    sid, candidates = pick_server(ns_id, server_id, server_name)
    if sid is None:
        return _need_select("server", "servers", candidates)
    return upload_file_raw(local_path, remote_dir, name, sid, ns_id, timeout_s)


def main() -> None:
    """stdio MCP server 入口（pyproject [project.scripts] 指向这里）"""
    mcp.run()


if __name__ == "__main__":
    main()
