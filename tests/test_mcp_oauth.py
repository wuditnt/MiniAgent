"""MCP OAuth 2.1 测试（脚本型，全本地假授权服务器，不联网）。

覆盖：
  1. 发现     —— Protected Resource Metadata → AS Metadata
  2. 注册     —— 动态客户端注册（RFC 7591）
  3. PKCE     —— S256 challenge 与 verifier 对得上
  4. 换令牌   —— authorization_code + code_verifier → access/refresh token
  5. 端到端   —— 拿到 token 后用 MCPHttpClient 真正完成 initialize / tools/list
  6. 刷新     —— refresh_token 续期，未返回新 refresh_token 时沿用旧值
  7. 判断     —— needs_refresh 的过期边界

运行：`python tests/test_mcp_oauth.py`（或 `python tests/run_tests.py oauth`）。
"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import bootstrap  # noqa: F401  —— 必须最先导入：铺 sys.path + 定工作区

from core import mcp_oauth  # noqa: E402
from core.mcp import MCPHttpClient  # noqa: E402

if __name__ != "__main__":
    import pytest

    pytest.skip("脚本型用例：python tests/test_mcp_oauth.py", allow_module_level=True)

_PASSED: list[str] = []
_FAILED: list[tuple[str, Exception]] = []


def check(name: str, fn) -> None:
    try:
        fn()
        _PASSED.append(name)
        print(f"  \u2713 {name}")
    except Exception as e:  # noqa: BLE001
        _FAILED.append((name, e))
        print(f"  \u2717 {name}: {e}")


# ---------------------------------------------------------------- 假授权服务器

#: 服务端与客户端共享的临时状态（ThreadingHTTPServer 每个请求新建 handler 实例）
STATE: dict = {
    "base": "",
    "challenge": "",
    "code": "code-xyz",
    "client_id": "",
    "access": "at-1",
    "refresh": "rt-1",
    "token_calls": 0,
}


class _FakeAS(BaseHTTPRequestHandler):
    def _json(self, obj: dict, status: int = 200, headers: dict | None = None) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def do_GET(self) -> None:  # noqa: N802
        base = STATE["base"]
        path = urllib.parse.urlparse(self.path).path
        if path == "/.well-known/oauth-protected-resource":
            self._json({"authorization_servers": [base], "resource": f"{base}/mcp"})
            return
        if path == "/.well-known/oauth-authorization-server":
            self._json(
                {
                    "issuer": base,
                    "authorization_endpoint": f"{base}/authorize",
                    "token_endpoint": f"{base}/token",
                    "registration_endpoint": f"{base}/register",
                    "scopes_supported": ["read", "write"],
                }
            )
            return
        if path == "/authorize":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            STATE["challenge"] = (qs.get("code_challenge") or [""])[0]
            STATE["client_id"] = (qs.get("client_id") or [""])[0]
            redirect = (qs.get("redirect_uri") or [""])[0]
            state = (qs.get("state") or [""])[0]
            location = f"{redirect}?code={STATE['code']}&state={state}"
            self.send_response(302)
            self.send_header("Location", location)
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        base = STATE["base"]
        path = urllib.parse.urlparse(self.path).path
        if path == "/register":
            payload = json.loads(self._body() or b"{}")
            STATE["redirect_uris"] = payload.get("redirect_uris")
            self._json({"client_id": "cid-test", "client_secret": ""})
            return
        if path == "/token":
            form = urllib.parse.parse_qs(self._body().decode("utf-8"))
            STATE["token_calls"] += 1
            grant = (form.get("grant_type") or [""])[0]
            if grant == "authorization_code":
                verifier = (form.get("code_verifier") or [""])[0]
                digest = hashlib.sha256(verifier.encode("ascii")).digest()
                challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
                if challenge != STATE["challenge"]:
                    self._json({"error": "invalid_grant"}, 400)
                    return
                if (form.get("code") or [""])[0] != STATE["code"]:
                    self._json({"error": "invalid_grant"}, 400)
                    return
                self._json(
                    {
                        "access_token": STATE["access"],
                        "refresh_token": STATE["refresh"],
                        "token_type": "Bearer",
                        "expires_in": 3600,
                        "scope": "read write",
                    }
                )
                return
            if grant == "refresh_token":
                STATE["access"] = "at-2"
                # 刻意不返回 refresh_token：客户端应沿用旧的
                self._json(
                    {"access_token": "at-2", "token_type": "Bearer", "expires_in": 3600}
                )
                return
            self._json({"error": "unsupported_grant_type"}, 400)
            return
        if path == "/mcp":
            authz = self.headers.get("Authorization") or ""
            accepted = STATE.get("accept") or STATE["access"]
            if authz != f"Bearer {accepted}":
                # 真实服务会把 OAuth 的线索放进 WWW-Authenticate
                self._json(
                    {"error": "unauthorized"},
                    401,
                    {
                        "WWW-Authenticate": (
                            f'Bearer resource_metadata="{base}'
                            '/.well-known/oauth-protected-resource"'
                        )
                    },
                )
                return
            payload = json.loads(self._body() or b"{}")
            method = payload.get("method", "")
            rid = payload.get("id")
            if method == "initialize":
                self._json(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {
                            "protocolVersion": "2024-11-05",
                            "serverInfo": {"name": "fake-as", "version": "1"},
                            "capabilities": {},
                        },
                    }
                )
                return
            if method == "tools/list":
                self._json(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {"tools": [{"name": "echo", "description": "回声"}]},
                    }
                )
                return
            self._json({"jsonrpc": "2.0", "id": rid, "result": {}})
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """不跟随 302：测试要自己取 Location 里的 code。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


_srv = ThreadingHTTPServer(("127.0.0.1", 0), _FakeAS)
BASE = f"http://127.0.0.1:{_srv.server_address[1]}"
STATE["base"] = BASE
threading.Thread(target=_srv.serve_forever, daemon=True).start()

SERVER_URL = f"{BASE}/mcp"
REDIRECT = "http://127.0.0.1:8799/api/connectors/oauth/callback"


# ---------------------------------------------------------------- 1-4. 发现到换令牌

print("授权链路")


def t_discover() -> None:
    endpoints = mcp_oauth.discover(SERVER_URL)
    assert endpoints["authorization_endpoint"] == f"{BASE}/authorize", endpoints
    assert endpoints["token_endpoint"] == f"{BASE}/token", endpoints
    assert endpoints["registration_endpoint"] == f"{BASE}/register", endpoints
    assert endpoints["resource"] == SERVER_URL, endpoints


def t_register() -> None:
    endpoints = mcp_oauth.discover(SERVER_URL)
    reg = mcp_oauth.register_client(
        endpoints["registration_endpoint"], REDIRECT, scopes=["read"]
    )
    assert reg["client_id"] == "cid-test", reg
    assert STATE["redirect_uris"] == [REDIRECT], STATE["redirect_uris"]


def t_pkce_pair() -> None:
    verifier, challenge = mcp_oauth.make_pkce()
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    assert base64.urlsafe_b64encode(digest).decode().rstrip("=") == challenge
    assert len(verifier) >= 43  # RFC 7636 要求 verifier 至少 43 字符


def t_authorize_url() -> None:
    endpoints = mcp_oauth.discover(SERVER_URL)
    url = mcp_oauth.build_authorize_url(
        endpoints, "cid-test", REDIRECT, "st-1", "ch-1", scopes=["read"]
    )
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    assert qs["code_challenge_method"] == ["S256"], qs
    assert qs["state"] == ["st-1"], qs
    assert qs["resource"] == [SERVER_URL], qs
    assert qs["redirect_uri"] == [REDIRECT], qs


def _run_authorization() -> tuple[dict, dict, str]:
    """走一遍：发现 → 注册 → 授权码 → 换令牌。返回 (endpoints, tokens, verifier)。"""
    endpoints = mcp_oauth.discover(SERVER_URL)
    client_id = STATE["client_id"] or mcp_oauth.register_client(
        endpoints["registration_endpoint"], REDIRECT
    )["client_id"]
    verifier, challenge = mcp_oauth.make_pkce()
    url = mcp_oauth.build_authorize_url(
        endpoints, client_id, REDIRECT, "st-9", challenge
    )
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        opener.open(url, timeout=10)
    except urllib.error.HTTPError as e:
        location = e.headers.get("Location", "")
    else:
        raise AssertionError("授权端点应当返回 302")
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(location).query)
    code = qs["code"][0]
    tokens = mcp_oauth.exchange_code(
        endpoints, client_id, "", code, verifier, REDIRECT
    )
    return endpoints, tokens, verifier


def t_exchange() -> None:
    _, tokens, _ = _run_authorization()
    assert tokens["access_token"] == "at-1", tokens
    assert tokens["refresh_token"] == "rt-1", tokens
    assert tokens["token_type"] == "Bearer", tokens
    assert tokens["expires_at"] > 0, tokens


def t_wrong_verifier() -> None:
    """code_verifier 对不上必须失败：否则 PKCE 形同虚设。"""
    endpoints = mcp_oauth.discover(SERVER_URL)
    mcp_oauth.make_pkce()  # 只为了让 challenge 有值
    try:
        mcp_oauth.exchange_code(endpoints, "cid-test", "", STATE["code"], "bad-verifier", REDIRECT)
    except mcp_oauth.OAuthError as e:
        assert "400" in str(e), str(e)
        return
    raise AssertionError("错误 verifier 应当失败")


check("发现端点", t_discover)
check("动态注册", t_register)
check("PKCE 对得上", t_pkce_pair)
check("授权 URL 参数", t_authorize_url)
check("授权码换令牌", t_exchange)
check("错误 verifier 被拒", t_wrong_verifier)


# ---------------------------------------------------------------- 5. 端到端调工具

print("端到端")


def t_client_with_token() -> None:
    """拿到 token 后 MCPHttpClient 能真正握手并列出工具。"""
    _, tokens, _ = _run_authorization()
    client = MCPHttpClient(
        "fake", SERVER_URL, auth={"kind": "oauth", "tokens": tokens}
    )
    try:
        client.start()
        tools = client.list_tools()
    finally:
        client.stop()
    assert [t["name"] for t in tools] == ["echo"], tools


def t_client_without_token_gets_hint() -> None:
    """没带 token 时 401 应给出「去授权」的提示，而不是裸 HTTP 错误。"""
    from core.mcp import AuthRequired

    client = MCPHttpClient("fake", SERVER_URL, auth={"kind": "oauth"})
    try:
        client.start()
    except AuthRequired as e:
        assert e.hint in ("oauth", "bearer"), e.to_dict()
        return
    raise AssertionError("应当抛 AuthRequired")


check("带 token 完成握手与列工具", t_client_with_token)
check("无 token 得到授权提示", t_client_without_token_gets_hint)


def t_401_then_refresh_retry() -> None:
    """令牌被服务端作废（401）时，用回调续期并自动重试一次，用户无感。"""
    STATE["accept"] = "at-fresh"
    calls = {"n": 0}

    def refresher() -> dict:
        calls["n"] += 1
        return {"access_token": "at-fresh", "token_type": "Bearer", "expires_at": 0.0}

    client = MCPHttpClient(
        "fake",
        SERVER_URL,
        auth={"kind": "oauth", "tokens": {"access_token": "at-stale"}},
        on_unauthorized=refresher,
    )
    try:
        client.start()
        tools = client.list_tools()
    finally:
        client.stop()
        STATE["accept"] = ""
    assert calls["n"] == 1, calls
    assert [t["name"] for t in tools] == ["echo"], tools


check("401 自动续期并重试", t_401_then_refresh_retry)


# ---------------------------------------------------------------- 6-7. 刷新与过期判断

print("刷新")


def t_refresh_keeps_old_token() -> None:
    endpoints = mcp_oauth.discover(SERVER_URL)
    tokens = mcp_oauth.refresh(endpoints, "cid-test", "", "rt-1")
    assert tokens["access_token"] == "at-2", tokens
    # 服务端没给新 refresh_token：必须沿用旧的，否则下次就刷不动了
    assert tokens["refresh_token"] == "rt-1", tokens


def t_refresh_without_token() -> None:
    endpoints = mcp_oauth.discover(SERVER_URL)
    try:
        mcp_oauth.refresh(endpoints, "cid-test", "", "")
    except mcp_oauth.OAuthError as e:
        assert "重新授权" in str(e), str(e)
        return
    raise AssertionError("没有 refresh_token 应当报错")


def t_needs_refresh() -> None:
    import time

    now = time.time()
    assert mcp_oauth.needs_refresh({"tokens": {"expires_at": now + 10}}) is True
    assert mcp_oauth.needs_refresh({"tokens": {"expires_at": now + 3600}}) is False
    # 没有过期时间（部分服务不发 expires_in）时不主动刷新
    assert mcp_oauth.needs_refresh({"tokens": {"expires_at": 0}}) is False


check("刷新沿用旧 refresh_token", t_refresh_keeps_old_token)
check("无 refresh_token 报错", t_refresh_without_token)
check("过期边界判断", t_needs_refresh)


# ---------------------------------------------------------------- 汇总

_srv.shutdown()
_srv.server_close()

print()
print(f"{len(_PASSED)} 通过，{len(_FAILED)} 失败")
if _FAILED:
    for name, err in _FAILED:
        print(f"  - {name}: {err!r}")
    raise SystemExit(1)
