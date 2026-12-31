"""连接器鉴权（M1）测试（脚本型，不联网、不需要 API Key）。

覆盖：
  1. normalize   —— auth 默认值、老配置从 headers 嗅探、非法输入
  2. 注入        —— Bearer / API Key(header) / API Key(query) 生成的请求头与 URL
  3. 401         —— AuthRequired 按 WWW-Authenticate 给出建议的鉴权方式
  4. 掩码        —— mask_auth / merge_auth_masked / export_payload

和其它连接器用例一样是脚本型：`python tests/test_connector_auth.py`
（或 `python tests/run_tests.py auth`）。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import bootstrap  # noqa: F401  —— 必须最先导入：铺 sys.path + 定工作区

from core import connector_store  # noqa: E402
from core.mcp import (  # noqa: E402
    AuthRequired,
    MCPHttpClient,
    auth_hint_from_challenge,
    parse_www_authenticate,
)

if __name__ != "__main__":
    import pytest

    pytest.skip(
        "脚本型用例：python tests/test_connector_auth.py",
        allow_module_level=True,
    )

_PASSED: list[str] = []
_FAILED: list[tuple[str, Exception]] = []


def check(name: str, fn) -> None:
    try:
        fn()
        _PASSED.append(name)
        print(f"  \u2713 {name}")
    except Exception as e:  # noqa: BLE001 —— 一条挂了不影响后面的用例
        _FAILED.append((name, e))
        print(f"  \u2717 {name}: {e}")


def http_spec(**extra) -> dict:
    spec = {"transport": "http", "url": "https://example.com/mcp"}
    spec.update(extra)
    return spec


def expect_error(spec: dict) -> str:
    try:
        connector_store.normalize("demo", spec)
    except connector_store.ConnectorError as e:
        return str(e)
    raise AssertionError("应当报 ConnectorError")


# ---------------------------------------------------------------- 1. 配置规范化

print("配置规范化")


def t_default_auto() -> None:
    """没写 auth 也没有可识别的鉴权头：交给连接时自动检测。"""
    spec = connector_store.normalize("demo", http_spec())
    assert spec["auth"]["kind"] == "auto", spec["auth"]
    assert spec["auth"]["token"] == ""


def t_sniff_bearer() -> None:
    """老配置把令牌写在 headers 里：认领成 bearer，并从 headers 摘掉。"""
    spec = connector_store.normalize(
        "demo", http_spec(headers={"Authorization": "Bearer abc123"})
    )
    assert spec["auth"]["kind"] == "bearer", spec["auth"]
    assert spec["auth"]["token"] == "abc123"
    assert "Authorization" not in spec["headers"], spec["headers"]


def t_sniff_api_key() -> None:
    spec = connector_store.normalize("demo", http_spec(headers={"X-Api-Key": "k-9"}))
    assert spec["auth"]["kind"] == "api_key", spec["auth"]
    assert spec["auth"]["header"] == "X-Api-Key"
    assert spec["auth"]["token"] == "k-9"
    assert "X-Api-Key" not in spec["headers"]


def t_keep_basic_header() -> None:
    """Basic 之类的自定义头不在鉴权模型里：原样保留，不当成可识别的 auth。"""
    spec = connector_store.normalize(
        "demo", http_spec(headers={"Authorization": "Basic dTpw"})
    )
    assert spec["auth"]["kind"] == "auto", spec["auth"]
    assert spec["headers"]["Authorization"] == "Basic dTpw", spec["headers"]


def t_bearer_requires_token() -> None:
    msg = expect_error(http_spec(auth={"kind": "bearer"}))
    assert "令牌" in msg, msg


def t_api_key_requires_token() -> None:
    msg = expect_error(http_spec(auth={"kind": "api_key"}))
    assert "密钥" in msg, msg


def t_bad_kind() -> None:
    msg = expect_error(http_spec(auth={"kind": "token"}))
    assert "鉴权方式" in msg, msg


def t_bad_location() -> None:
    msg = expect_error(
        http_spec(auth={"kind": "api_key", "token": "k", "location": "body"})
    )
    assert "header 或 query" in msg, msg


def t_stdio_ignores_auth() -> None:
    """stdio 的凭据走 env，auth 一律规整成 none。"""
    spec = connector_store.normalize(
        "demo",
        {"transport": "stdio", "command": "python", "auth": {"kind": "bearer", "token": "x"}},
    )
    assert spec["auth"]["kind"] == "none", spec["auth"]


def t_scopes_and_oauth_fields() -> None:
    spec = connector_store.normalize(
        "demo",
        http_spec(
            auth={
                "kind": "oauth",
                "client_id": "cid",
                "scopes": "read, write  admin",
                "authorization_server": "https://as.example",
            }
        ),
    )
    assert spec["auth"]["scopes"] == ["read", "write", "admin"], spec["auth"]
    assert spec["auth"]["client_id"] == "cid"
    assert spec["auth"]["authorization_server"] == "https://as.example"


check("默认 auto", t_default_auto)
check("嗅探 Authorization: Bearer", t_sniff_bearer)
check("嗅探 X-Api-Key", t_sniff_api_key)
check("Basic 头保持原样", t_keep_basic_header)
check("bearer 缺令牌报错", t_bearer_requires_token)
check("api_key 缺密钥报错", t_api_key_requires_token)
check("非法 kind 报错", t_bad_kind)
check("非法 location 报错", t_bad_location)
check("stdio 不参与鉴权", t_stdio_ignores_auth)
check("scopes 拆分与 oauth 字段", t_scopes_and_oauth_fields)


# ---------------------------------------------------------------- 2. 请求注入

print("请求注入")


def t_inject_bearer() -> None:
    c = MCPHttpClient("t", "https://x.dev/mcp", auth={"kind": "bearer", "token": "tok"})
    assert c._http_headers()["Authorization"] == "Bearer tok"


def t_inject_api_key_header() -> None:
    c = MCPHttpClient(
        "t",
        "https://x.dev/mcp",
        auth={"kind": "api_key", "token": "k1", "header": "X-Api-Key", "location": "header"},
    )
    assert c._http_headers()["X-Api-Key"] == "k1"
    assert c._request_url() == "https://x.dev/mcp"


def t_inject_api_key_query() -> None:
    c = MCPHttpClient(
        "t",
        "https://x.dev/mcp?x=1",
        auth={"kind": "api_key", "token": "k 1", "location": "query", "query_param": "key"},
    )
    assert c._request_url() == "https://x.dev/mcp?x=1&key=k%201", c._request_url()
    assert "key" not in {k.lower() for k in c._http_headers()}


def t_oauth_uses_cached_token() -> None:
    """OAuth 方式优先用运行时缓存 token，而不是手填字段。"""
    c = MCPHttpClient(
        "t",
        "https://x.dev/mcp",
        auth={
            "kind": "oauth",
            "token": "manual",
            "tokens": {"access_token": "cached", "token_type": "Bearer"},
        },
    )
    assert c._http_headers()["Authorization"] == "Bearer cached"


def t_manual_header_wins() -> None:
    """手写的同名头优先，不被 auth 覆盖。"""
    c = MCPHttpClient(
        "t",
        "https://x.dev/mcp",
        headers={"Authorization": "Bearer custom"},
        auth={"kind": "bearer", "token": "from-auth"},
    )
    assert c._http_headers()["Authorization"] == "Bearer custom"


check("注入 Bearer", t_inject_bearer)
check("注入 API Key 头", t_inject_api_key_header)
check("API Key 放进 query", t_inject_api_key_query)
check("OAuth 用缓存 token", t_oauth_uses_cached_token)
check("手写头优先", t_manual_header_wins)


# ---------------------------------------------------------------- 3. 401 提示

print("401 鉴权提示")


def t_parse_challenge() -> None:
    parsed = parse_www_authenticate(
        'Bearer realm="mcp", resource_metadata="https://as.example/meta"'
    )
    assert parsed["scheme"] == "bearer", parsed
    assert parsed["realm"] == "mcp", parsed
    assert parsed["resource_metadata"] == "https://as.example/meta", parsed


def t_hint_rules() -> None:
    assert auth_hint_from_challenge({"scheme": "bearer"}) == "bearer"
    assert auth_hint_from_challenge({"resource_metadata": "https://x"}) == "oauth"
    assert auth_hint_from_challenge({}) == "api_key"


class _Unauthorized(BaseHTTPRequestHandler):
    """最小 401 服务：只为验证 challenge 解析与提示文案。"""

    challenge = ""

    def do_POST(self) -> None:  # noqa: N802 —— 基类命名
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self.send_response(401)
        if type(self).challenge:
            self.send_header("WWW-Authenticate", type(self).challenge)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, format: str, *args) -> None:  # noqa: A002, D401 —— 静音访问日志
        pass


def _serve(challenge: str) -> ThreadingHTTPServer:
    cls = type("H", (_Unauthorized,), {"challenge": challenge})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _unauthorized(challenge: str) -> AuthRequired:
    srv = _serve(challenge)
    try:
        port = srv.server_address[1]
        client = MCPHttpClient("t", f"http://127.0.0.1:{port}/mcp", auth={"kind": "auto"})
        try:
            client.start()
        except AuthRequired as e:
            return e
        raise AssertionError("应当抛 AuthRequired")
    finally:
        srv.shutdown()
        srv.server_close()


def t_401_oauth() -> None:
    err = _unauthorized(
        'Bearer resource_metadata="https://as.example/.well-known/oauth-protected-resource"'
    )
    assert err.hint == "oauth", err.hint
    assert err.resource_metadata.startswith("https://as.example"), err.to_dict()
    assert "OAuth" in str(err), str(err)


def t_401_bearer() -> None:
    err = _unauthorized('Bearer realm="mcp"')
    assert err.hint == "bearer", err.hint
    assert "Bearer Token" in str(err), str(err)


def t_401_api_key() -> None:
    err = _unauthorized("")
    assert err.hint == "api_key", err.hint
    assert "API Key" in str(err), str(err)


check("解析 WWW-Authenticate", t_parse_challenge)
check("提示规则", t_hint_rules)
check("401 → 建议 OAuth", t_401_oauth)
check("401 → 建议 Bearer", t_401_bearer)
check("401 无 challenge → 建议 API Key", t_401_api_key)


# ---------------------------------------------------------------- 4. 掩码与导出

print("掩码与导出")


def t_mask_auth() -> None:
    masked = connector_store.mask_auth(
        {"kind": "oauth", "token": "secret-1234", "client_secret": "cs-9999",
         "tokens": {"access_token": "at-5555", "refresh_token": "rt-7777"}}
    )
    assert masked["token"] == "***1234", masked
    assert masked["client_secret"] == "***9999", masked
    assert masked["tokens"]["access_token"] == "***5555", masked
    assert masked["tokens"]["refresh_token"] == "***7777", masked


def t_merge_masked() -> None:
    merged, lost = connector_store.merge_auth_masked(
        {"token": "real-token", "tokens": {"access_token": "real-at"}},
        {"token": "***oken", "tokens": {"access_token": "***l-at", "refresh_token": ""}},
    )
    assert merged["token"] == "real-token", merged
    assert merged["tokens"]["access_token"] == "real-at", merged
    assert lost == [], lost


def t_merge_masked_lost() -> None:
    """导入文件里没有原值可回填：清空并报告，避免把 *** 当真令牌发出去。"""
    merged, lost = connector_store.merge_auth_masked({}, {"token": "***oken"})
    assert merged["token"] == "", merged
    assert "令牌" in lost, lost


def t_merge_keeps_tokens() -> None:
    """界面上点保存时表单根本不带 tokens：必须保留授权拿到的令牌。

    这条是回归用例——早期版本会把 tokens 重建为空，等于「授权成功后再点一次
    保存就把凭据抹掉」，表现为连接莫名其妙失效。
    """
    merged, lost = connector_store.merge_auth_masked(
        {
            "kind": "oauth",
            "client_id": "cli_x",
            "tokens": {"access_token": "at-1", "refresh_token": "rt-1"},
        },
        {
            "kind": "oauth",
            "token": "",
            "client_id": "",
            "client_secret": "",
            "scopes": [],
        },
    )
    assert merged["tokens"]["access_token"] == "at-1", merged
    assert merged["tokens"]["refresh_token"] == "rt-1", merged
    # client_id 是授权时服务端写入的，表单留空也保留
    assert merged["client_id"] == "cli_x", merged
    assert lost == [], lost


def t_merge_clears_when_explicit() -> None:
    """显式传了 tokens（导入文件）时按值覆盖，不误留旧令牌。"""
    merged, _lost = connector_store.merge_auth_masked(
        {"tokens": {"access_token": "at-old"}},
        {"tokens": {"access_token": "", "refresh_token": ""}},
    )
    assert merged["tokens"]["access_token"] == "", merged


def t_export_masks_auth() -> None:
    """手填令牌不进导出文件（M3 起），避免一导出就泄露。"""
    origin = connector_store.load
    spec = connector_store.normalize(
        "demo", http_spec(auth={"kind": "bearer", "token": "abc123"})
    )
    connector_store.load = lambda: {
        "version": 1,
        "servers": {"demo": spec},
        "defaults": {"connectors": None},
    }
    try:
        payload = connector_store.export_payload()
    finally:
        connector_store.load = origin
    assert payload["servers"]["demo"]["auth"]["token"] == "", payload


check("mask_auth 脱敏", t_mask_auth)
check("merge 回填原值", t_merge_masked)
check("merge 无法回填时分项报告", t_merge_masked_lost)
check("保存不丢 tokens 与 client_id", t_merge_keeps_tokens)
check("显式传 tokens 时按值覆盖", t_merge_clears_when_explicit)
check("导出不含手填令牌", t_export_masks_auth)


# ---------------------------------------------------------------- 5. 凭据加密落盘

print("凭据加密")


def t_seal_roundtrip() -> None:
    """Windows 上必须真的加密；其它平台允许明文回退。"""
    sealed = connector_store.seal("secret-token")
    if sys.platform.startswith("win"):
        assert sealed.startswith(connector_store.SEALED_PREFIX), sealed
        assert "secret-token" not in sealed
        assert connector_store.unseal(sealed) == "secret-token"
    else:
        assert sealed == "secret-token", sealed


def t_unseal_garbage() -> None:
    """解不开（换机器/换用户）时返回空串：绝不能把密文当令牌发出去。"""
    assert connector_store.unseal("enc:v1:bm90LWEtcmVhbC1ibG9i") == ""


def t_file_has_no_plaintext() -> None:
    tmpdir = tempfile.mkdtemp(prefix="ma-auth-")
    origin = connector_store.data_dir
    connector_store.data_dir = lambda: tmpdir
    try:
        connector_store.upsert(
            "demo", http_spec(auth={"kind": "bearer", "token": "plain-token-1234"})
        )
        with open(os.path.join(tmpdir, "connectors.json"), encoding="utf-8") as f:
            raw = f.read()
        spec = connector_store.load()["servers"]["demo"]
    finally:
        connector_store.data_dir = origin
        shutil.rmtree(tmpdir, ignore_errors=True)
    if sys.platform.startswith("win"):
        assert "plain-token-1234" not in raw, "落盘文件里不应出现明文令牌"
    # 无论是否加密，读回来必须是原始明文
    assert spec["auth"]["token"] == "plain-token-1234", spec["auth"]


def t_export_has_no_token() -> None:
    origin = connector_store.load
    spec = connector_store.normalize(
        "demo",
        http_spec(
            auth={
                "kind": "oauth",
                "client_id": "cid",
                "client_secret": "cs-1234",
                "tokens": {"access_token": "at-1234", "refresh_token": "rt-1234"},
            }
        ),
    )
    connector_store.load = lambda: {
        "version": 1,
        "servers": {"demo": spec},
        "defaults": {"connectors": None},
    }
    try:
        auth = connector_store.export_payload()["servers"]["demo"]["auth"]
    finally:
        connector_store.load = origin
    assert auth["tokens"]["access_token"] == "", auth
    assert auth["tokens"]["refresh_token"] == "", auth
    assert auth["token"] == "", auth
    # client_id 可以导出（换台机器不用重新注册），client_secret 只留掩码
    assert auth["client_id"] == "cid", auth
    assert auth["client_secret"] == "***1234", auth


check("加密往返", t_seal_roundtrip)
check("解不开时返回空", t_unseal_garbage)
check("落盘无明文", t_file_has_no_plaintext)
check("导出不含令牌", t_export_has_no_token)


# ---------------------------------------------------------------- 汇总

print()
print(f"{len(_PASSED)} 通过，{len(_FAILED)} 失败")
if _FAILED:
    for name, err in _FAILED:
        print(f"  - {name}: {err!r}")
    raise SystemExit(1)
