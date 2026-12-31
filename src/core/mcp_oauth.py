"""MCP OAuth 2.1 授权 —— 零依赖（urllib + hashlib + secrets）。

MCP 从 2025-03-26 版规范起把鉴权定为 OAuth 2.1，链路是：

    401 + WWW-Authenticate: Bearer resource_metadata="…"
      → Protected Resource Metadata（RFC 9728）→ authorization_servers[0]
      → Authorization Server Metadata（RFC 8414 / OIDC discovery）
      → 动态客户端注册（RFC 7591）拿 client_id
      → Authorization Code + PKCE(S256) + resource（RFC 8707）
      → token endpoint 换 access/refresh token
      → 过期前用 refresh_token 续期

这里只实现这条链上必须的几步，不引入第三方库。上层（webui）负责把状态
落进 connectors.json，本模块只做纯函数式的协议交互，方便用假授权服务器测试。
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

#: Protected Resource Metadata 的两种拼法（RFC 9728 允许挂在路径前或后）
_PR_SUFFIX = "/.well-known/oauth-protected-resource"
#: 授权服务器元数据的两种发现路径
_AS_SUFFIXES = (
    "/.well-known/oauth-authorization-server",
    "/.well-known/openid-configuration",
)

_DEFAULT_TIMEOUT = 15.0


class OAuthError(RuntimeError):
    """授权流程里的可展示错误（消息直接给用户看）。"""


def _origin(url: str) -> str:
    """取 scheme://host[:port]，丢掉路径：well-known 挂在 origin 上。"""
    parsed = urllib.parse.urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        raise OAuthError(f"服务地址不合法：{url}")
    return f"{parsed.scheme}://{parsed.netloc}"


def _fetch_json(url: str, timeout: float = _DEFAULT_TIMEOUT) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        raise OAuthError(f"获取 {url} 失败：HTTP {e.code}") from e
    except urllib.error.URLError as e:
        raise OAuthError(f"无法连接 {url}：{e.reason}") from e
    try:
        data = json.loads(raw.decode("utf-8", "replace") or "{}")
    except json.JSONDecodeError as e:
        raise OAuthError(f"{url} 返回的不是 JSON") from e
    if not isinstance(data, dict):
        raise OAuthError(f"{url} 返回的 JSON 不是对象")
    return data


def _post_form(url: str, fields: dict, timeout: float = _DEFAULT_TIMEOUT) -> dict:
    body = urllib.parse.urlencode(
        {k: v for k, v in fields.items() if v not in (None, "")}
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
        except Exception:  # noqa: BLE001
            pass
        raise OAuthError(f"{url} HTTP {e.code}" + (f"：{detail}" if detail else "")) from e
    except urllib.error.URLError as e:
        raise OAuthError(f"无法连接 {url}：{e.reason}") from e
    try:
        data = json.loads(raw.decode("utf-8", "replace") or "{}")
    except json.JSONDecodeError as e:
        raise OAuthError(f"{url} 返回的不是 JSON") from e
    if not isinstance(data, dict):
        raise OAuthError(f"{url} 返回的 JSON 不是对象")
    return data


# ---------------------------------------------------------------- 发现

def discover(
    server_url: str,
    resource_metadata: str = "",
    authorization_server: str = "",
) -> dict:
    """找授权服务器与各端点。

    优先用 401 响应里给的 `resource_metadata`；没有就按 RFC 9728 猜标准位置。
    返回 {issuer, authorization_endpoint, token_endpoint, registration_endpoint,
          scopes_supported, resource}。
    """
    pr_urls: list[str] = []
    if resource_metadata:
        pr_urls.append(resource_metadata)
    origin = _origin(server_url)
    path = urllib.parse.urlparse(server_url).path.rstrip("/")
    # 带路径的端点优先：MCP 服务通常挂在 /mcp/xxx 上，元数据也按路径发布，
    # 里面的 client_id 等预置信息只在带路径的那份里才有。
    if path:
        pr_urls.append(f"{origin}{_PR_SUFFIX}{path}")
    pr_urls.append(origin + _PR_SUFFIX)

    meta: dict = {}
    errors: list[str] = []
    for url in pr_urls:
        try:
            meta = _fetch_json(url)
            break
        except OAuthError as e:
            errors.append(str(e))
    if not meta:
        raise OAuthError(
            "找不到 OAuth 保护资源元数据（已尝试 "
            + "、".join(pr_urls)
            + "）。请确认服务地址正确，或在「授权服务器」里手工填写。"
        )

    servers = meta.get("authorization_servers") or []
    if authorization_server:
        issuer = authorization_server.rstrip("/")
    elif isinstance(servers, list) and servers:
        issuer = str(servers[0]).rstrip("/")
    else:
        issuer = str(meta.get("issuer") or "").rstrip("/")
    if not issuer:
        raise OAuthError("保护资源元数据里没有 authorization_servers，无法继续")

    as_meta: dict = {}
    as_errors: list[str] = []
    for suffix in _AS_SUFFIXES:
        try:
            as_meta = _fetch_json(issuer + suffix)
            break
        except OAuthError as e:
            as_errors.append(str(e))
    if not as_meta:
        raise OAuthError(
            f"取不到授权服务器元数据（{issuer}）：" + "；".join(as_errors)
        )

    endpoints = {
        "issuer": as_meta.get("issuer") or issuer,
        "authorization_endpoint": str(as_meta.get("authorization_endpoint") or ""),
        "token_endpoint": str(as_meta.get("token_endpoint") or ""),
        "registration_endpoint": str(as_meta.get("registration_endpoint") or ""),
        "scopes_supported": list(as_meta.get("scopes_supported") or [])
        or list(meta.get("scopes_supported") or []),
        # RFC 8707：token 要绑定到这个 MCP 服务地址
        "resource": str(meta.get("resource") or server_url),
        # 少数网关（如飞书）在保护资源元数据里预置了 client_id：有就直接用，
        # 省掉一次动态注册，也避免对方 DCR 端点未开放时整个流程走不通。
        "client_id": str(meta.get("client_id") or ""),
    }
    if not endpoints["authorization_endpoint"] or not endpoints["token_endpoint"]:
        raise OAuthError("授权服务器元数据缺少 authorization_endpoint / token_endpoint")
    return endpoints


def register_client(
    registration_endpoint: str,
    redirect_uri: str,
    scopes: list[str] | None = None,
    client_name: str = "mini-agent",
) -> dict:
    """动态客户端注册（RFC 7591）。返回 {client_id, client_secret}。"""
    if not registration_endpoint:
        raise OAuthError("该授权服务器不支持动态注册，请手工填写客户端 ID")
    payload = {
        "client_name": client_name,
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    if scopes:
        payload["scope"] = " ".join(scopes)
    req = urllib.request.Request(
        registration_endpoint,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=_DEFAULT_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as e:
        raise OAuthError(f"动态注册失败：HTTP {e.code}") from e
    except urllib.error.URLError as e:
        raise OAuthError(f"动态注册失败：{e.reason}") from e
    except json.JSONDecodeError as e:
        raise OAuthError("动态注册返回的不是 JSON") from e
    if not isinstance(data, dict) or not data.get("client_id"):
        raise OAuthError("动态注册没有返回 client_id")
    return {
        "client_id": str(data["client_id"]),
        "client_secret": str(data.get("client_secret") or ""),
    }


# ---------------------------------------------------------------- PKCE

def make_pkce() -> tuple[str, str]:
    """生成 (verifier, challenge)。只用 S256，plain 一律不发。"""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


# ---------------------------------------------------------------- 授权与换令牌

def build_authorize_url(
    endpoints: dict,
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
    scopes: list[str] | None = None,
    resource: str = "",
) -> str:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    if scopes:
        params["scope"] = " ".join(scopes)
    resource = resource or str(endpoints.get("resource") or "")
    if resource:
        params["resource"] = resource
    sep = "&" if "?" in endpoints["authorization_endpoint"] else "?"
    return f"{endpoints['authorization_endpoint']}{sep}{urllib.parse.urlencode(params)}"


def _tokens_from(payload: dict) -> dict:
    """把 token 响应统一成 connectors.json 里 auth.tokens 的形态。"""
    expires_in = payload.get("expires_in")
    try:
        expires_at = time.time() + float(expires_in) if expires_in else 0.0
    except (TypeError, ValueError):
        expires_at = 0.0
    return {
        "access_token": str(payload.get("access_token") or ""),
        "refresh_token": str(payload.get("refresh_token") or ""),
        "token_type": str(payload.get("token_type") or "Bearer"),
        "expires_at": expires_at,
        "scope": str(payload.get("scope") or ""),
    }


def exchange_code(
    endpoints: dict,
    client_id: str,
    client_secret: str,
    code: str,
    code_verifier: str,
    redirect_uri: str,
    resource: str = "",
) -> dict:
    """授权码换令牌。公有客户端（无 secret）不传 client_secret。"""
    if not code:
        raise OAuthError("回调里没有 code")
    fields = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": code_verifier,
        "resource": resource or str(endpoints.get("resource") or ""),
    }
    if client_secret:
        fields["client_secret"] = client_secret
    payload = _post_form(endpoints["token_endpoint"], fields)
    tokens = _tokens_from(payload)
    if not tokens["access_token"]:
        raise OAuthError("token 端点没有返回 access_token")
    return tokens


def refresh(
    endpoints: dict,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    resource: str = "",
) -> dict:
    """用 refresh_token 续期。部分服务不返回新的 refresh_token，沿用旧的。"""
    if not refresh_token:
        raise OAuthError("没有 refresh_token，需要重新授权")
    fields = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
        "resource": resource or str(endpoints.get("resource") or ""),
    }
    if client_secret:
        fields["client_secret"] = client_secret
    payload = _post_form(endpoints["token_endpoint"], fields)
    tokens = _tokens_from(payload)
    if not tokens["access_token"]:
        raise OAuthError("刷新没有返回 access_token")
    if not tokens["refresh_token"]:
        tokens["refresh_token"] = refresh_token
    return tokens


# ---------------------------------------------------------------- 单飞刷新

class RefreshGate:
    """同一个连接器的刷新串行化。

    access token 快过期时可能有多个线程同时发现；各自去刷会把 refresh_token
    轮换用废（很多 AS 一次性失效旧 token）。这里按连接器名加锁，
    只有第一个线程真正发请求，其余等它写回结果后直接用新 token。
    """

    def __init__(self) -> None:
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def lock_for(self, name: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(name)
            if lock is None:
                lock = threading.Lock()
                self._locks[name] = lock
            return lock


def needs_refresh(auth: dict, skew: float = 60.0) -> bool:
    """距过期不足 skew 秒（或已过期）就该刷新；没有 expires_at 视为不需要。"""
    tokens = (auth or {}).get("tokens") or {}
    expires_at = float(tokens.get("expires_at") or 0)
    if not expires_at:
        return False
    return expires_at - time.time() <= skew
