# /// script
# requires-python = ">=3.10"
# dependencies = ["mcp>=1.2.0,<2"]
# ///
"""goploy_mcp 离线单元测试（全部 mock，不连真实 goploy 实例，不会触发锁号）。

运行： uv run test_goploy_mcp.py
"""

import contextlib
import hashlib
import json
import re
import sys
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent / "src"))

import goploy_mcp.server as g


# ---------------- 测试替身 ----------------

class FakeHeaders:
    def __init__(self, cookies):
        self.cookies = cookies

    def get_all(self, name):
        return self.cookies if name == "Set-Cookie" else []


class FakeSock:
    """替身 socket：预置接收数据，记录发送内容"""

    def __init__(self, rx=b"", empty_returns=None):
        self.rx = bytearray(rx)
        self.sent = bytearray()
        self.closed = False
        self.timeout = None
        self.empty_returns = empty_returns  # rx 耗尽时：None=抛 TimeoutError，否则返回该值

    def sendall(self, b):
        self.sent += b

    def settimeout(self, t):
        self.timeout = t

    def recv(self, n):
        if self.rx:
            out = bytes(self.rx[:n])
            del self.rx[:n]
            return out
        if self.empty_returns is not None:
            return self.empty_returns
        raise TimeoutError  # 3.10+ socket.timeout 即 TimeoutError

    def close(self):
        self.closed = True


class FakeWS:
    """替身 _WS：按脚本回放 recv_text，从发送的命令推导真实哨兵"""

    def __init__(self, script):
        self.script = list(script)
        self.i = 0
        self.sent = []
        self.handshake_head = b""

    def send_text(self, payload):
        self.sent.append(payload)

    def recv_text(self, timeout):
        if self.i < len(self.script):
            out = self.script[self.i]
            self.i += 1
            if callable(out):
                return out(self.sent[-1].decode("utf-8", "replace"))
            return out
        time.sleep(0.02)
        return ""

    def close(self):
        pass


def srv_frame(opcode: int, payload: bytes) -> bytes:
    """构造服务端未掩码帧"""
    n = len(payload)
    if n < 126:
        return bytes([0x80 | opcode, n]) + payload
    if n < 65536:
        return bytes([0x80 | opcode, 126]) + n.to_bytes(2, "big") + payload
    return bytes([0x80 | opcode, 127]) + n.to_bytes(8, "big") + payload


def parse_masked_frame(data: bytes, offset: int = 0):
    """解析客户端掩码帧，返回 (opcode, payload, 帧结束偏移)"""
    b1, b2 = data[offset], data[offset + 1]
    ln, off = b2 & 0x7F, offset + 2
    if ln == 126:
        ln, off = int.from_bytes(data[off:off + 2], "big"), off + 2
    elif ln == 127:
        ln, off = int.from_bytes(data[off:off + 8], "big"), off + 8
    assert b2 & 0x80, "客户端帧必须置掩码位"
    mask, off = data[off:off + 4], off + 4
    payload = bytes(b ^ mask[i % 4] for i, b in enumerate(data[off:off + ln]))
    return b1 & 0x0F, payload, off + ln


# ---------------- token 解析 ----------------

class TestExtractToken(unittest.TestCase):
    def test_from_set_cookie(self):
        self.assertEqual(g._extract_token(FakeHeaders(["goploy_token=abc; Path=/"])), "abc")
        self.assertEqual(g._extract_token(FakeHeaders(["a=1; Path=/", "goploy_token=xyz; HttpOnly"])), "xyz")
        self.assertEqual(g._extract_token(FakeHeaders(["other=1"])), "")
        self.assertEqual(g._extract_token(FakeHeaders([])), "")

    def test_from_ws_handshake_head(self):
        head = "HTTP/1.1 101 Switching Protocols\r\nset-cookie: goploy_token=t2; Path=/\r\n\r\n"
        self.assertEqual(g._extract_token_from_raw(head), "t2")
        self.assertEqual(g._extract_token_from_raw("HTTP/1.1 101\r\n\r\n"), "")


# ---------------- WebSocket 帧编解码 ----------------

class TestFrames(unittest.TestCase):
    def test_send_text_length_classes(self):
        for size in (5, 200, 70000):
            sock = FakeSock()
            g._WS(sock).send_text(b"x" * size)
            opcode, payload, _ = parse_masked_frame(bytes(sock.sent))
            self.assertEqual(opcode, 1)
            self.assertEqual(len(payload), size)

    def test_pong_short_payload(self):
        sock = FakeSock()
        g._WS(sock)._pong(b"ping")
        opcode, payload, _ = parse_masked_frame(bytes(sock.sent))
        self.assertEqual(opcode, 0xA)
        self.assertEqual(payload, b"ping")

    def test_pong_extended_length(self):
        """回归：>=126 字节 ping 载荷必须用扩展长度，不能塞进 7 位长度"""
        sock = FakeSock()
        g._WS(sock)._pong(b"p" * 130)
        self.assertEqual(sock.sent[1] & 0x7F, 126)  # 扩展长度标记
        opcode, payload, _ = parse_masked_frame(bytes(sock.sent))
        self.assertEqual(opcode, 0xA)
        self.assertEqual(len(payload), 130)

    def test_next_frame_length_classes(self):
        for size in (5, 300, 70000):
            ws = g._WS(FakeSock())
            ws.buf = srv_frame(1, b"y" * size)
            opcode, payload = ws._next_frame()
            self.assertEqual(opcode, 1)
            self.assertEqual(len(payload), size)

    def test_next_frame_fragmented(self):
        ws = g._WS(FakeSock())
        frame = srv_frame(1, b"hello world, fragmented")
        ws.buf = frame[:5]
        self.assertIsNone(ws._next_frame())
        ws.buf += frame[5:]
        opcode, payload = ws._next_frame()
        self.assertEqual(payload, b"hello world, fragmented")

    def test_recv_text_ping_pong_and_concat(self):
        sock = FakeSock(srv_frame(1, b"hello") + srv_frame(9, b"ping") + srv_frame(1, b"world"))
        ws = g._WS(sock)
        out = ws.recv_text(0.3)
        self.assertEqual(out, "helloworld")
        opcode, payload, _ = parse_masked_frame(bytes(sock.sent))
        self.assertEqual(opcode, 0xA)
        self.assertEqual(payload, b"ping")

    def test_recv_text_close_frame_stops(self):
        ws = g._WS(FakeSock(srv_frame(8, b"") + srv_frame(1, b"after")))
        self.assertEqual(ws.recv_text(0.3), "")


# ---------------- _WS.connect 握手 ----------------

@mock.patch("goploy_mcp.server.socket.create_connection")
class TestConnect(unittest.TestCase):
    def test_handshake_ok_and_headers(self, create_conn):
        sock = FakeSock(b"HTTP/1.1 101 Switching Protocols\r\n"
                        b"set-cookie: goploy_token=t2; Path=/\r\n\r\n")
        create_conn.return_value = sock
        ws = g._WS.connect("http://goploy.test", "/ws/xterm", "goploy_token=t1")
        req = sock.sent.decode()
        self.assertIn("Upgrade: websocket", req)
        self.assertIn("Cookie: goploy_token=t1", req)
        self.assertIn("/ws/xterm", req)
        self.assertEqual(g._extract_token_from_raw(ws.handshake_head.decode("latin-1")), "t2")

    def test_rejected_raises_and_closes_socket(self, create_conn):
        """回归：握手被拒必须关闭 socket，不能泄漏 fd"""
        sock = FakeSock(b"HTTP/1.1 401 Unauthorized\r\n\r\n")
        create_conn.return_value = sock
        with self.assertRaises(g.WSRejectedError):
            g._WS.connect("http://goploy.test", "/ws/xterm", "goploy_token=t1")
        self.assertTrue(sock.closed)

    def test_closed_mid_handshake_closes_socket(self, create_conn):
        sock = FakeSock(b"", empty_returns=b"")
        create_conn.return_value = sock
        with self.assertRaises(g.GoployError):
            g._WS.connect("http://goploy.test", "/ws/xterm", "goploy_token=t1")
        self.assertTrue(sock.closed)

    def test_https_wraps_tls(self, create_conn):
        """回归：https 主机必须做 TLS 包装（Origin/Host 不受影响）"""
        raw = FakeSock()
        create_conn.return_value = raw
        wrapped = FakeSock(b"HTTP/1.1 101 Switching Protocols\r\n\r\n")
        ctx = mock.MagicMock()
        ctx.wrap_socket.return_value = wrapped
        with mock.patch.object(g.ssl, "create_default_context", return_value=ctx):
            g._WS.connect("https://goploy.test", "/ws/xterm", "goploy_token=t1")
        ctx.wrap_socket.assert_called_once_with(raw, server_hostname="goploy.test")

    def test_http_no_tls(self, create_conn):
        create_conn.return_value = FakeSock(b"HTTP/1.1 101 Switching Protocols\r\n\r\n")
        ctx = mock.MagicMock()
        with mock.patch.object(g.ssl, "create_default_context", return_value=ctx):
            g._WS.connect("http://goploy.test", "/ws/xterm", "goploy_token=t1")
        ctx.wrap_socket.assert_not_called()


# ---------------- login / state ----------------

class TestLogin(unittest.TestCase):
    def _run(self, code, data, cookie_token=""):
        captured = {}

        def fake_save(**kwargs):
            captured.update(kwargs)
            return dict(kwargs)

        with mock.patch.object(g, "_http", return_value=(code, "msg", data, cookie_token)), \
                mock.patch.object(g, "save_state", side_effect=fake_save), \
                mock.patch.object(g, "load_config",
                                  return_value={"host": "http://h", "account": "a", "password": "p"}):
            g.login()
        return captured

    def test_new_schema_and_cookie_token_preferred(self):
        data = {"token": "body-token",
                "namespaceList": [{"namespaceId": 1, "namespaceName": "A"},
                                  {"namespaceId": 2, "namespaceName": "B"}]}
        st = self._run(0, data, cookie_token="cookie-token")
        self.assertEqual(st["token"], "cookie-token")
        self.assertEqual(st["namespaces"],
                         [{"namespaceId": 1, "namespaceName": "A"},
                          {"namespaceId": 2, "namespaceName": "B"}])

    def test_legacy_schema_with_role(self):
        data = {"token": "t", "namespaceList": [{"id": 5, "name": "D", "role_id": 3}]}
        st = self._run(0, data)
        self.assertEqual(st["namespaces"], [{"namespaceId": 5, "namespaceName": "D", "roleId": 3}])

    def test_junk_entries_skipped(self):
        data = {"token": "t", "namespaceList": ["x", {"no_id": 1}, None, {"id": 9, "name": "ok"}]}
        st = self._run(0, data)
        self.assertEqual(st["namespaces"], [{"namespaceId": 9, "namespaceName": "ok"}])

    def test_login_failure_no_retry(self):
        with mock.patch.object(g, "_http", return_value=(1, "密码错误", None, "")), \
                mock.patch.object(g, "load_config",
                                  return_value={"host": "http://h", "account": "a", "password": "p"}):
            with self.assertRaises(g.GoployError) as cm:
                g.login()
        self.assertIn("登录失败", str(cm.exception))


class TestLoadConfig(unittest.TestCase):
    def _env(self, **kv):
        """清空 GOPLOY_* 后注入给定值"""
        base = {k: "" for k in ("GOPLOY_HOST", "GOPLOY_ACCOUNT", "GOPLOY_PASSWORD")}
        base.update(kv)
        return mock.patch.dict(g.os.environ, base, clear=False)

    def test_env_all_set(self):
        with self._env(GOPLOY_HOST="http://h", GOPLOY_ACCOUNT="a", GOPLOY_PASSWORD="p"):
            cfg = g.load_config()
        self.assertEqual(cfg, {"host": "http://h", "account": "a", "password": "p"})

    def test_env_values_stripped(self):
        with self._env(GOPLOY_HOST=" http://h \n", GOPLOY_ACCOUNT=" a ", GOPLOY_PASSWORD=" p "):
            cfg = g.load_config()
        self.assertEqual(cfg, {"host": "http://h", "account": "a", "password": "p"})

    def test_missing_raises_with_all_var_names(self):
        with self._env():
            with self.assertRaises(g.GoployError) as cm:
                g.load_config()
        msg = str(cm.exception)
        for fragment in ("GOPLOY_HOST", "GOPLOY_ACCOUNT", "GOPLOY_PASSWORD"):
            self.assertIn(fragment, msg)

    def test_partial_missing_lists_fields(self):
        with self._env(GOPLOY_HOST="http://h"):
            with self.assertRaises(g.GoployError) as cm:
                g.load_config()
        self.assertIn("account, password", str(cm.exception))


class TestState(unittest.TestCase):
    def test_save_load_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            with mock.patch.object(g, "STATE_PATH", path), mock.patch.object(g, "STATE_DIR", Path(td)):
                g.save_state(token="tok", namespaces=[{"namespaceId": 1}])
                st = g.load_state()
        self.assertEqual(st["token"], "tok")
        self.assertEqual(st["namespaces"], [{"namespaceId": 1}])

    def test_load_state_corrupt_file(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            path.write_text("{broken", encoding="utf-8")
            with mock.patch.object(g, "STATE_PATH", path):
                st = g.load_state()
        self.assertEqual(st, {"token": "", "namespaces": []})


# ---------------- pick_*（分组/服务器/项目解析） ----------------

class TestPickNamespace(unittest.TestCase):
    def _run(self, nss, ns_arg=None):
        with mock.patch.object(g, "get_namespaces", return_value=nss):
            return g.pick_namespace(ns_arg)

    def test_unique_autopick(self):
        self.assertEqual(self._run([{"namespaceId": 7, "namespaceName": "A"}]), 7)

    def test_multiple_returns_none(self):
        """回归：多分组未指定不再抛异常，返回 None 由工具层返回 needSelect"""
        self.assertIsNone(self._run([{"namespaceId": 7}, {"namespaceId": 9}]))

    def test_explicit_validated(self):
        self.assertEqual(self._run([{"namespaceId": 7}, {"namespaceId": 9}], 9), 9)
        with self.assertRaises(g.GoployError) as cm:
            self._run([{"namespaceId": 7}], 42)
        self.assertIn("不在可用分组", str(cm.exception))


class TestPickServer(unittest.TestCase):
    def test_explicit_server_skips_api(self):
        with mock.patch.object(g, "api_call") as api:
            self.assertEqual(g.pick_server(7, 3), (3, []))
        api.assert_not_called()

    def test_unique_server_autopick(self):
        data = {"list": [{"id": 9, "name": "s1", "ip": "1.2.3.4"}]}
        with mock.patch.object(g, "api_call", return_value=data):
            self.assertEqual(g.pick_server(7, None), (9, []))

    def test_multiple_servers_return_candidates(self):
        """回归：多台服务器未指定不再抛异常，返回候选列表"""
        data = {"list": [{"id": 9, "name": "s1", "ip": "1.1.1.1"},
                         {"id": 10, "name": "s2", "ip": "2.2.2.2"}]}
        with mock.patch.object(g, "api_call", return_value=data):
            sid, cands = g.pick_server(7, None)
        self.assertIsNone(sid)
        self.assertEqual([c["id"] for c in cands], [9, 10])

    def test_server_name_unique_match_case_insensitive(self):
        data = {"list": [{"id": 9, "name": "Web-01", "ip": "1.1.1.1"},
                         {"id": 10, "name": "db", "ip": "2.2.2.2"}]}
        with mock.patch.object(g, "api_call", return_value=data):
            self.assertEqual(g.pick_server(7, None, "web-01"), (9, []))

    def test_server_name_ambiguous_returns_candidates(self):
        data = {"list": [{"id": 9, "name": "web", "ip": "1.1.1.1"},
                         {"id": 10, "name": "WEB", "ip": "2.2.2.2"}]}
        with mock.patch.object(g, "api_call", return_value=data):
            sid, cands = g.pick_server(7, None, "web")
        self.assertIsNone(sid)
        self.assertEqual(len(cands), 2)

    def test_server_name_no_match_raises(self):
        data = {"list": [{"id": 9, "name": "web"}]}
        with mock.patch.object(g, "api_call", return_value=data):
            with self.assertRaises(g.GoployError) as cm:
                g.pick_server(7, None, "nope")
        self.assertIn("无匹配", str(cm.exception))


class TestPickProject(unittest.TestCase):
    PROJECTS = {"list": [
        {"id": 103, "name": "user", "branch": "master", "deployState": 2, "lastPublishToken": "t1"},
        {"id": 106, "name": "game", "branch": "master", "deployState": 0, "lastPublishToken": ""},
        {"id": 109, "name": "activity", "branch": "beta", "deployState": 1, "lastPublishToken": "t3"},
        {"id": 112, "name": "gama-admin", "branch": "master", "deployState": 2, "lastPublishToken": "t4"},
        {"id": 113, "name": "gama-admin", "branch": "beta", "deployState": 0, "lastPublishToken": ""},
    ]}

    def _run(self, pid=None, name=""):
        with mock.patch.object(g, "api_call", return_value=self.PROJECTS):
            return g.pick_project(11, pid, name)

    def test_by_id(self):
        p, c = self._run(pid=106)
        self.assertEqual(p["id"], 106)
        self.assertEqual(c, [])

    def test_by_id_not_found_raises_with_candidates(self):
        with self.assertRaises(g.GoployError) as cm:
            self._run(pid=999)
        self.assertIn("不存在", str(cm.exception))
        self.assertIn("game", str(cm.exception))  # 错误消息附可用项目

    def test_by_name_unique_case_insensitive(self):
        p, c = self._run(name="GAME")
        self.assertEqual(p["id"], 106)
        self.assertEqual(c, [])

    def test_by_name_ambiguous_returns_candidates(self):
        p, c = self._run(name="gama-admin")
        self.assertIsNone(p)
        self.assertEqual([x["id"] for x in c], [112, 113])

    def test_by_name_no_match_raises(self):
        with self.assertRaises(g.GoployError) as cm:
            self._run(name="nope")
        self.assertIn("无匹配", str(cm.exception))


# ---------------- deploy tools ----------------

PROJECTS = {"list": [
    {"id": 103, "name": "user", "repoType": "git", "branch": "beta", "deployState": 1,
     "lastPublishToken": "t-user", "updateTime": "2026-09-29 18:36:01", "publisherName": "ops",
     "script": {"afterDeploy": {"content": "secret"}}},
    {"id": 106, "name": "game", "repoType": "git", "branch": "master", "deployState": 2,
     "lastPublishToken": "t-game", "updateTime": "2026-10-16 12:00:00", "publisherName": "ops"},
]}


class TestDeployList(unittest.TestCase):
    def test_structured_output_and_state_desc(self):
        with mock.patch.object(g, "pick_namespace", return_value=11), \
                mock.patch.object(g, "api_call", return_value=PROJECTS) as api:
            out = g.deploy_list(None)
        api.assert_called_once_with("/deploy/getList", namespace_id=11)
        self.assertEqual(out["count"], 2)
        self.assertEqual(out["namespaceId"], 11)
        self.assertEqual(out["projects"][0]["id"], 103)
        self.assertEqual(out["projects"][0]["deployStateDesc"], "部署中")
        self.assertNotIn("script", out["projects"][0])  # 不泄露脚本内容

    def test_name_substring_filter(self):
        with mock.patch.object(g, "pick_namespace", return_value=11), \
                mock.patch.object(g, "api_call", return_value=PROJECTS):
            out = g.deploy_list(None, name="GAME")
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["projects"][0]["name"], "game")
        self.assertEqual(out["filter"], "GAME")

    def test_multi_namespace_need_select(self):
        """回归：多分组首调不再走 error 通道，正常返回结构化候选"""
        nss = [{"namespaceId": 15, "namespaceName": "prod"}, {"namespaceId": 11, "namespaceName": "dev"}]
        with mock.patch.object(g, "pick_namespace", return_value=None), \
                mock.patch.object(g, "get_namespaces", return_value=nss), \
                mock.patch.object(g, "api_call") as api:
            out = g.deploy_list(None)
        api.assert_not_called()
        self.assertTrue(out["needSelect"])
        self.assertEqual(out["type"], "namespace")
        self.assertEqual(out["namespaces"], nss)
        self.assertIn("namespace_id", out["hint"])


@contextlib.contextmanager
def _ns11(api=None):
    """部署类工具的公共 mock 环境：pick_namespace 固定解析为 11，可选 api_call side_effect"""
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(g, "pick_namespace", return_value=11))
        if api is not None:
            stack.enter_context(mock.patch.object(g, "api_call", side_effect=api))
        yield


class TestDeployPublish(unittest.TestCase):
    def test_confirm_gate_blocks_publish(self):
        """回归：不带 confirm=true 只返回摘要，绝不触发 /deploy/publish"""
        def fake_api(path, method="GET", body=None, namespace_id=None):
            assert path == "/deploy/getList"
            return PROJECTS

        with mock.patch.object(g, "pick_namespace", return_value=11), \
                mock.patch.object(g, "api_call", side_effect=fake_api) as api:
            out = g.deploy_publish(106)
        paths = [c.args[0] for c in api.call_args_list]
        self.assertEqual(paths, ["/deploy/getList"])  # 只查了列表，没发 publish
        self.assertTrue(out["confirmRequired"])
        self.assertEqual(out["project"]["name"], "game")
        self.assertEqual(out["publishParams"]["projectId"], 106)
        self.assertIn("confirm=true", out["hint"])

    def test_missing_both_id_and_name_raises(self):
        with mock.patch.object(g, "pick_namespace", return_value=11):
            with self.assertRaises(g.GoployError) as cm:
                g.deploy_publish(None, "")
        self.assertIn("其一", str(cm.exception))

    def test_confirmed_body_and_token(self):
        captured = {}

        def fake_api(path, method="GET", body=None, namespace_id=None):
            if path == "/deploy/getList":
                return PROJECTS
            captured.update(path=path, method=method, body=body, ns=namespace_id)
            return {"token": "tok-1"}

        with _ns11(fake_api):
            out = g.deploy_publish(106, confirm=True, commit="abc123", branch="dev", server_ids=[3, 5])
        self.assertEqual(captured, {"path": "/deploy/publish", "method": "POST",
                                    "body": {"projectId": 106, "commit": "abc123",
                                             "branch": "dev", "serverIds": [3, 5]},
                                    "ns": 11})
        self.assertEqual(out["token"], "tok-1")
        self.assertEqual(out["tokenSource"], "publish")
        self.assertEqual(out["project"]["name"], "game")

    def test_confirmed_minimal_body(self):
        captured = {}

        def fake_api(path, method="GET", body=None, namespace_id=None):
            if path == "/deploy/getList":
                return PROJECTS
            captured.update(body=body)
            return {"token": "t"}

        with _ns11(fake_api):
            g.deploy_publish(106, confirm=True)
        self.assertEqual(captured["body"], {"projectId": 106, "commit": "", "branch": ""})

    def test_publish_by_name_resolves_id(self):
        captured = {}

        def fake_api(path, method="GET", body=None, namespace_id=None):
            if path == "/deploy/getList":
                return PROJECTS
            captured.update(body=body)
            return {"token": "tok-name"}

        with _ns11(fake_api):
            out = g.deploy_publish(project_name="GAME", confirm=True)
        self.assertEqual(captured["body"]["projectId"], 106)
        self.assertEqual(out["token"], "tok-name")

    def test_publish_by_name_ambiguous_returns_candidates(self):
        dup = {"list": [{"id": 1, "name": "admin", "branch": "m", "deployState": 2},
                        {"id": 2, "name": "admin", "branch": "b", "deployState": 0}]}

        def fake_api(path, method="GET", body=None, namespace_id=None):
            assert path == "/deploy/getList"
            return dup

        with _ns11(), mock.patch.object(g, "api_call", side_effect=fake_api) as api:
            out = g.deploy_publish(project_name="admin", confirm=True)
        self.assertEqual([c.args[0] for c in api.call_args_list], ["/deploy/getList"])
        self.assertTrue(out["needSelect"])
        self.assertEqual(out["type"], "project")
        self.assertEqual([p["id"] for p in out["projects"]], [1, 2])

    def test_publish_unknown_id_raises_before_publish(self):
        """回归：confirm=true 也先校验 id 存在，防误发"""
        def fake_api(path, method="GET", body=None, namespace_id=None):
            assert path == "/deploy/getList"
            return PROJECTS
        with _ns11(), mock.patch.object(g, "api_call", side_effect=fake_api) as api:
            with self.assertRaises(g.GoployError) as cm:
                g.deploy_publish(999, confirm=True)
        self.assertIn("不存在", str(cm.exception))
        self.assertEqual([c.args[0] for c in api.call_args_list], ["/deploy/getList"])

    def test_fallback_token_when_empty(self):
        """回归：自建服务端 publish 不回 token 时，自动查 getList 兜底"""
        phase = {"n": 0}

        def fake_api(path, method="GET", body=None, namespace_id=None):
            if path == "/deploy/getList":
                phase["n"] += 1
                if phase["n"] == 1:  # 闸门前置校验
                    return PROJECTS
                return {"list": [{"id": 103, "name": "user", "branch": "beta", "deployState": 1,
                                  "lastPublishToken": "fb-tok", "updateTime": "2026-09-29 18:36:01"}]}
            return {"token": ""}  # publish 响应空 token

        with _ns11(fake_api):
            out = g.deploy_publish(103, confirm=True)
        self.assertEqual(out["token"], "fb-tok")
        self.assertEqual(out["tokenSource"], "getList")
        self.assertEqual(out["project"]["deployStateDesc"], "部署中")

    def test_fallback_no_match_keeps_empty(self):
        state = {"n": 0}

        def counting(path, method="GET", body=None, namespace_id=None):
            if path == "/deploy/publish":
                return {"token": ""}
            state["n"] += 1
            return PROJECTS if state["n"] == 1 else {"list": []}  # 兜底那次列表为空

        with _ns11(counting):
            out = g.deploy_publish(106, confirm=True)
        self.assertEqual(out["token"], "")
        self.assertIn("deploy_list", out["hint"])  # hint 引导改用 deploy_list


class TestDeployProgress(unittest.TestCase):
    def _env(self):
        return mock.patch.object(g, "pick_namespace", return_value=11), mock.patch.object(g, "api_call")

    def test_normalizes_state_running(self):
        def fake_api(path, method="GET", body=None, namespace_id=None):
            assert "getPublishProgress" in path
            return {"state": 1, "stage": "Pull", "message": ""}

        with _ns11(), mock.patch.object(g, "api_call", side_effect=fake_api) as api:
            out = g.deploy_progress("uuid-token-9")
        self.assertIn("lastPublishToken=uuid-token-9", api.call_args.args[0])
        self.assertEqual(api.call_args.kwargs.get("namespace_id"), 11)
        self.assertEqual(out["status"], "running")
        self.assertEqual(out["stateDesc"], "进行中")
        self.assertEqual(out["stage"], "Pull")
        self.assertFalse(out["done"])
        self.assertEqual(out["source"], "getPublishProgress")

    def test_normalizes_state_failed_done(self):
        with _ns11(), mock.patch.object(g, "api_call", return_value={"state": 0, "message": "boom"}):
            out = g.deploy_progress("tk")
        self.assertEqual(out["status"], "failed")
        self.assertTrue(out["done"])

    def test_fallback_normalizes_deploystate(self):
        """回归：缺 getPublishProgress 路由时回退 getList，状态归一透明"""
        def fake_api(path, method="GET", body=None, namespace_id=None):
            if "getPublishProgress" in path:
                raise g.GoployError("goploy 接口错误 code=1: No such method")
            return {"list": [{"id": 103, "name": "user", "deployState": 2,
                              "lastPublishToken": "tk-9", "updateTime": "t"}]}

        with _ns11(), mock.patch.object(g, "api_call", side_effect=fake_api):
            out = g.deploy_progress("tk-9")
        self.assertEqual(out["status"], "success")
        self.assertTrue(out["done"])
        self.assertEqual(out["deployStateDesc"], "部署成功")
        self.assertEqual(out["source"], "fallback:getList")

    def test_fallback_undeployed_is_unknown_not_failed(self):
        """deployState=0（未部署）归 unknown，不算 failed"""
        def fake_api(path, method="GET", body=None, namespace_id=None):
            if "getPublishProgress" in path:
                raise g.GoployError("goploy 接口错误 code=1: No such method")
            return {"list": [{"id": 1, "name": "x", "deployState": 0, "lastPublishToken": "tk"}]}

        with _ns11(), mock.patch.object(g, "api_call", side_effect=fake_api):
            out = g.deploy_progress("tk")
        self.assertEqual(out["status"], "unknown")
        self.assertFalse(out["done"])

    def test_fallback_no_match_reraises(self):
        def fake_api(path, method="GET", body=None, namespace_id=None):
            if "getPublishProgress" in path:
                raise g.GoployError("goploy 接口错误 code=1: No such method")
            return {"list": []}

        with _ns11(), mock.patch.object(g, "api_call", side_effect=fake_api):
            with self.assertRaises(g.GoployError) as cm:
                g.deploy_progress("nope")
        self.assertIn("No such method", str(cm.exception))

    def test_wait_seconds_polls_until_terminal(self):
        """回归：wait_seconds 服务端阻塞轮询，无 sleep 环境一次调用拿终态"""
        import itertools
        replies = [{"state": 1}, {"state": 1}, {"state": 2}]

        with _ns11(), \
                mock.patch.object(g, "api_call", side_effect=replies), \
                mock.patch.object(g.time, "sleep") as sl, \
                mock.patch.object(g.time, "monotonic", side_effect=itertools.count(0, 2)):
            out = g.deploy_progress("tk", wait_seconds=60)
        self.assertEqual(out["status"], "success")
        self.assertTrue(out["done"])
        self.assertEqual(out["waitedSeconds"], 6)
        self.assertEqual(sl.call_count, 2)  # 三轮查询，中间两次等待
        self.assertTrue(all(c.args == (g.PROGRESS_INTERVAL,) for c in sl.call_args_list))

    def test_wait_seconds_timeout_returns_running(self):
        import itertools
        with _ns11(), \
                mock.patch.object(g, "api_call", return_value={"state": 1}), \
                mock.patch.object(g.time, "sleep") as sl, \
                mock.patch.object(g.time, "monotonic", side_effect=itertools.count(0, 2)):
            out = g.deploy_progress("tk", wait_seconds=3)
        self.assertEqual(out["status"], "running")
        self.assertFalse(out["done"])
        self.assertEqual(out["waitedSeconds"], 4)
        self.assertEqual(sl.call_count, 1)  # t=2 未到超时等一轮，t=4 达超时返回


class TestExecTool(unittest.TestCase):
    def test_structured_output_and_server_name(self):
        data = {"list": [{"id": 9, "name": "web-1"}, {"id": 10, "name": "db"}]}
        with mock.patch.object(g, "pick_namespace", return_value=11), \
                mock.patch.object(g, "api_call", return_value=data), \
                mock.patch.object(g, "ws_exec", return_value="LINE1\nLINE2") as we:
            out = g.exec("uptime", server_name="DB")
        we.assert_called_once_with("uptime", 10, 11, 8)
        self.assertEqual(out, {"serverId": 10, "output": "LINE1\nLINE2"})

    def test_multi_server_need_select(self):
        data = {"list": [{"id": 9, "name": "a"}, {"id": 10, "name": "b"}]}
        with mock.patch.object(g, "pick_namespace", return_value=11), \
                mock.patch.object(g, "api_call", return_value=data), \
                mock.patch.object(g, "ws_exec") as we:
            out = g.exec("uptime")
        we.assert_not_called()
        self.assertTrue(out["needSelect"])
        self.assertEqual(out["type"], "server")
        self.assertEqual(len(out["servers"]), 2)

    def test_timeout_clamped(self):
        data = {"list": [{"id": 9, "name": "only"}]}
        with mock.patch.object(g, "pick_namespace", return_value=11), \
                mock.patch.object(g, "api_call", return_value=data), \
                mock.patch.object(g, "ws_exec", return_value="ok") as we:
            g.exec("sleep 999", timeout_s=9999)
        self.assertEqual(we.call_args.args[3], 120)


# ---------------- _http raw multipart ----------------

class TestHttpRawBody(unittest.TestCase):
    def test_raw_body_content_type_and_timeout(self):
        captured = {}

        class Resp:
            headers = FakeHeaders(["goploy_token=t2; Path=/"])

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"code":0,"message":"","data":null}'

        def fake_urlopen(req, timeout=15):
            captured.update(req=req, timeout=timeout)
            return Resp()

        with mock.patch.object(g, "load_config",
                               return_value={"host": "http://h", "account": "a", "password": "p"}), \
                mock.patch.object(g.urllib.request, "urlopen", side_effect=fake_urlopen):
            code, msg, data, tok = g._http(
                "/server/uploadFile?G-N-ID=11&id=14&filePath=%2Ftmp", "POST",
                token="t1", namespace_id=11, raw_body=b"--b--",
                content_type="multipart/form-data; boundary=b", timeout=42)
        req = captured["req"]
        self.assertEqual((code, tok), (0, "t2"))
        self.assertEqual(req.data, b"--b--")
        self.assertEqual(req.get_header("Content-type"), "multipart/form-data; boundary=b")
        self.assertEqual(req.get_header("G-n-id"), "11")
        self.assertEqual(req.get_header("Cookie"), "goploy_token=t1")
        self.assertEqual(captured["timeout"], 42)


# ---------------- upload_file ----------------

class TestUploadFile(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.path = Path(self._td.name) / "敏感词.tar.gz"
        self.content = b"fake-tar-bytes\x00\x01"
        self.path.write_bytes(self.content)

    def _run(self, **kwargs):
        captured = {}

        def fake_http(path, method="GET", body=None, token="", namespace_id=0,
                      raw_body=None, content_type="", timeout=15):
            captured.update(path=path, method=method, token=token,
                            namespace_id=namespace_id, raw_body=raw_body,
                            content_type=content_type, timeout=timeout)
            return 0, "", None, "new-token"

        saved = {}
        with mock.patch.object(g, "pick_namespace", return_value=kwargs.pop("ns", 11)), \
                mock.patch.object(g, "api_call",
                                  return_value={"list": [{"id": 9, "name": "web-1"},
                                                         {"id": 10, "name": "db"}]}), \
                mock.patch.object(g, "load_state", return_value={"token": "old-token"}), \
                mock.patch.object(g, "save_state", side_effect=lambda **kw: saved.update(kw)), \
                mock.patch.object(g, "_http", side_effect=fake_http):
            out = g.upload_file(str(self.path), **kwargs)
        return out, captured, saved

    def test_upload_paths_multipart_and_response(self):
        out, cap, saved = self._run(remote_dir="/tmp/linuxea/", server_name="DB")
        self.assertEqual(out["serverId"], 10)
        self.assertEqual(out["namespaceId"], 11)
        self.assertEqual(out["remoteDir"], "/tmp/linuxea")
        self.assertEqual(out["remotePath"], "/tmp/linuxea/敏感词.tar.gz")
        self.assertEqual(out["size"], len(self.content))
        self.assertEqual(out["md5"], hashlib.md5(self.content).hexdigest())
        self.assertTrue(out["uploaded"])
        self.assertEqual(cap["method"], "POST")
        self.assertEqual(cap["token"], "old-token")
        self.assertEqual(cap["namespace_id"], 11)
        self.assertEqual(cap["timeout"], 60)
        self.assertEqual(saved, {"token": "new-token"})
        u = urllib.parse.urlsplit(cap["path"])
        self.assertEqual(u.path, "/server/uploadFile")
        q = urllib.parse.parse_qs(u.query)
        self.assertEqual(q["G-N-ID"], ["11"])
        self.assertEqual(q["id"], ["10"])
        self.assertEqual(q["filePath"], ["/tmp/linuxea"])
        self.assertTrue(cap["content_type"].startswith("multipart/form-data; boundary="))
        boundary = cap["content_type"].split("boundary=", 1)[1]
        body = cap["raw_body"]
        self.assertTrue(body.startswith(f"--{boundary}\r\n".encode()))
        self.assertIn('name="file"; filename="敏感词.tar.gz"'.encode(), body)
        self.assertIn(self.content, body)
        self.assertTrue(body.endswith(f"\r\n--{boundary}--\r\n".encode()))

    def test_custom_filename_root_dir_and_timeout_clamp(self):
        out, cap, _ = self._run(remote_dir="/", server_id=9, filename="x.bin", timeout_s=9999)
        self.assertEqual(out["remotePath"], "/x.bin")
        self.assertEqual(cap["timeout"], 120)
        self.assertIn(b'filename="x.bin"', cap["raw_body"])

    def test_multi_namespace_need_select(self):
        with mock.patch.object(g, "pick_namespace", return_value=None), \
                mock.patch.object(g, "get_namespaces", return_value=[{"namespaceId": 1}, {"namespaceId": 2}]), \
                mock.patch.object(g, "_http") as http:
            out = g.upload_file(str(self.path), "/tmp")
        http.assert_not_called()
        self.assertTrue(out["needSelect"])
        self.assertEqual(out["type"], "namespace")

    def test_multi_server_need_select(self):
        with mock.patch.object(g, "pick_namespace", return_value=11), \
                mock.patch.object(g, "api_call",
                                  return_value={"list": [{"id": 9, "name": "a"}, {"id": 10, "name": "b"}]}), \
                mock.patch.object(g, "_http") as http:
            out = g.upload_file(str(self.path), "/tmp")
        http.assert_not_called()
        self.assertTrue(out["needSelect"])
        self.assertEqual(out["type"], "server")
        self.assertEqual(len(out["servers"]), 2)

    def test_missing_local_file_raises_before_api(self):
        with mock.patch.object(g, "pick_namespace") as pn:
            with self.assertRaises(g.GoployError) as cm:
                g.upload_file(str(Path(self._td.name) / "nope.txt"), "/tmp")
        pn.assert_not_called()
        self.assertIn("不存在", str(cm.exception))

    def test_relative_remote_dir_and_bad_filename_raise(self):
        with self.assertRaises(g.GoployError) as cm:
            g.upload_file(str(self.path), "tmp")
        self.assertIn("绝对路径", str(cm.exception))
        with self.assertRaises(g.GoployError) as cm:
            g.upload_file(str(self.path), "/tmp", filename="../evil")
        self.assertIn("filename", str(cm.exception))

    def test_login_expired_relogin_once(self):
        tokens = []

        def fake_http(path, method="GET", body=None, token="", namespace_id=0,
                      raw_body=None, content_type="", timeout=15):
            tokens.append(token)
            if len(tokens) == 1:
                return g.LOGIN_EXPIRED, "expired", None, ""
            return 0, "", None, ""

        with mock.patch.object(g, "pick_namespace", return_value=11), \
                mock.patch.object(g, "load_state", return_value={"token": "old"}), \
                mock.patch.object(g, "login", return_value={"token": "new"}) as login, \
                mock.patch.object(g, "save_state"), \
                mock.patch.object(g, "_http", side_effect=fake_http):
            out = g.upload_file(str(self.path), "/tmp", server_id=9)
        self.assertTrue(out["uploaded"])
        login.assert_called_once()
        self.assertEqual(tokens, ["old", "new"])

    def test_login_expired_second_failure_raises(self):
        with mock.patch.object(g, "pick_namespace", return_value=11), \
                mock.patch.object(g, "load_state", return_value={"token": "old"}), \
                mock.patch.object(g, "login", return_value={"token": "new"}) as login, \
                mock.patch.object(g, "save_state"), \
                mock.patch.object(g, "_http",
                                  return_value=(g.LOGIN_EXPIRED, "expired", None, "")):
            with self.assertRaises(g.GoployError):
                g.upload_file(str(self.path), "/tmp", server_id=9)
        login.assert_called_once()

    def test_error_code_raises(self):
        with mock.patch.object(g, "pick_namespace", return_value=11), \
                mock.patch.object(g, "load_state", return_value={"token": "old"}), \
                mock.patch.object(g, "save_state"), \
                mock.patch.object(g, "_http", return_value=(1, "目录不存在", None, "")), \
                mock.patch.object(g, "login") as login:
            with self.assertRaises(g.GoployError) as cm:
                g.upload_file(str(self.path), "/tmp", server_id=9)
        login.assert_not_called()
        self.assertIn("目录不存在", str(cm.exception))


# ---------------- ws_exec ----------------

def _fake_terminal(_unused=""):
    """回放脚本：横幅+提示符 -> 回显命令+输出+真实哨兵+新提示符（提示符须含 ]# 以命中 PROMPT_RE）"""
    def phase2(sent_cmd: str) -> str:
        m = re.search(r'__MCP_"DONE_([0-9a-f]+)"__', sent_cmd)
        sentinel = f"__MCP_DONE_{m.group(1)}__"
        return f'{sent_cmd.rstrip(chr(10))}\r\nLINE1\r\nLINE2\r\n{sentinel}\r\n[root@host ~]# '
    return FakeWS(["Welcome!\r\n[root@host ~]# ", phase2])


class TestWsExec(unittest.TestCase):
    @contextlib.contextmanager
    def _patch_env(self):
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(g, "load_state", return_value={"token": "old"}))
            stack.enter_context(mock.patch.object(g, "load_config", return_value={"host": "http://goploy.test"}))
            yield

    def test_output_cleaning(self):
        ws = _fake_terminal("cat f")
        with mock.patch.object(g, "_WS") as Ws:
            Ws.connect.return_value = ws
            with self._patch_env():
                out = g.ws_exec("cat f", 1, 1, 2)
        self.assertEqual(out, "LINE1\nLINE2")
        cmd = ws.sent[0].decode()
        self.assertTrue(cmd.startswith("cat f; echo __MCP_"))
        self.assertIn('"DONE_', cmd)  # 哨兵引号拆分技巧仍在

    def test_relogin_once_on_rejection(self):
        """回归：token 失效被拒 -> 重登一次 -> 用新 token 重连"""
        cookies = []

        def fake_connect(host, path, cookie):
            cookies.append(cookie)
            if len(cookies) == 1:
                raise g.WSRejectedError("WebSocket 握手被拒绝: 401")
            return _fake_terminal("cat f")

        with mock.patch.object(g._WS, "connect", side_effect=fake_connect), \
                mock.patch.object(g, "login", return_value={"token": "new"}) as login:
            with self._patch_env():
                out = g.ws_exec("cat f", 1, 1, 2)
        self.assertEqual(out, "LINE1\nLINE2")
        login.assert_called_once()
        self.assertEqual(cookies, ["goploy_token=old", "goploy_token=new"])

    def test_second_rejection_propagates(self):
        with mock.patch.object(g._WS, "connect",
                               side_effect=g.WSRejectedError("WebSocket 握手被拒绝: 403")), \
                mock.patch.object(g, "login", return_value={"token": "new"}) as login:
            with self._patch_env():
                with self.assertRaises(g.WSRejectedError):
                    g.ws_exec("cat f", 1, 1, 2)
        login.assert_called_once()  # 只重登一次，绝不更多

    def test_no_relogin_on_other_errors(self):
        with mock.patch.object(g._WS, "connect",
                               side_effect=g.GoployError("WebSocket 握手失败: 连接被关闭")), \
                mock.patch.object(g, "login") as login:
            with self._patch_env():
                with self.assertRaises(g.GoployError):
                    g.ws_exec("cat f", 1, 1, 2)
        login.assert_not_called()

    def test_no_token_logs_in_first(self):
        ws = _fake_terminal("cat f")
        with mock.patch.object(g, "_WS") as Ws:
            Ws.connect.return_value = ws
            with mock.patch.object(g, "load_state", return_value={"token": ""}), \
                    mock.patch.object(g, "load_config", return_value={"host": "http://h"}), \
                    mock.patch.object(g, "login", return_value={"token": "fresh"}):
                g.ws_exec("cat f", 1, 1, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
