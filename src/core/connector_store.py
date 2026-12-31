"""MCP 连接器的用户级配置存储。

为什么不能继续读安装目录里的 mcp/mcp_servers.json：
桌面版把应用文件放在 resources/app 下，安装到 Program Files 后是只读的，
用户在界面上加一个连接器就会写失败。这里统一落到 ~/.mini-agent/connectors.json，
首次启动时从旧的 mcp/mcp_servers.json 迁移一次（只补缺失，不覆盖用户已有配置）。
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from urllib.parse import urlparse

from core._paths import ROOT, data_dir

CONFIG_NAME = "connectors.json"
_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_PY_RE = re.compile(r"^python(?:\d+(?:\.\d+)?)?(?:\.exe)?$|^py(?:\.exe)?$", re.IGNORECASE)
_MAX_TEXT = 2000
_MAX_ARGS = 64
_MAX_ENV = 64
_MAX_DISABLED_TOOLS = 128
_MAX_SCOPES = 32

#: 鉴权方式。auto = 连接时按 401 的 WWW-Authenticate 自动判定（含 OAuth 发现）。
AUTH_KINDS = ("auto", "none", "bearer", "api_key", "oauth")
#: 嗅探老配置时认的 API Key 头（小写比较，写回时保留原始大小写）
_SNIFF_KEY_HEADERS = ("x-api-key", "api-key", "x-auth-token", "x-goog-api-key")

_lock = threading.RLock()


class ConnectorError(ValueError):
    """配置不合法（直接展示给用户，所以消息要写人话）。"""


def config_path() -> str:
    return os.path.join(data_dir(), CONFIG_NAME)


def _legacy_path() -> str:
    return os.path.join(ROOT, "mcp", "mcp_servers.json")


def _empty() -> dict:
    # defaults.connectors = None 表示「未设置」：新建会话继承全部已启用连接器。
    # 空列表则是用户显式选择「一个都不勾」。
    return {"version": 1, "servers": {}, "defaults": {"connectors": None}}


def _text(value, field: str, limit: int = _MAX_TEXT) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ConnectorError(f"{field} 必须是字符串")
    value = value.strip()
    if len(value) > limit:
        raise ConnectorError(f"{field} 太长（最多 {limit} 字符）")
    return value


# ---------------------------------------------------------------- 鉴权

def _empty_auth() -> dict:
    """鉴权配置的默认形态：kind=none，其余字段留空占位，字段名固定不随方式变化。"""
    return {
        "kind": "none",
        # bearer / api_key 共用的手填密钥
        "token": "",
        # api_key：注入位置与名称
        "header": "X-API-Key",
        "location": "header",
        "query_param": "api_key",
        # oauth：留空则走自动发现 + 动态注册
        "client_id": "",
        "client_secret": "",
        "scopes": [],
        "authorization_server": "",
        # oauth 运行时缓存，用户不可编辑
        "tokens": {
            "access_token": "",
            "refresh_token": "",
            "token_type": "Bearer",
            "expires_at": 0.0,
            "scope": "",
        },
    }


def sniff_auth(headers: dict) -> tuple[dict | None, dict]:
    """把老配置里手写的鉴权头认领成显式 auth，并从 headers 摘掉。

    返回 (auth 或 None, 剩余 headers)。认不出就原样返回 None，
    让调用方决定是 "none" 还是 "auto"，避免把 Basic 之类的自定义头吞掉。
    """
    for key in list(headers):
        low = key.lower()
        value = str(headers.get(key) or "").strip()
        if low == "authorization":
            scheme, _, token = value.partition(" ")
            if scheme.lower() == "bearer" and token.strip():
                auth = _empty_auth()
                auth["kind"] = "bearer"
                auth["token"] = token.strip()
                headers.pop(key, None)
                return auth, headers
        elif low in _SNIFF_KEY_HEADERS and value:
            auth = _empty_auth()
            auth["kind"] = "api_key"
            auth["header"] = key
            auth["token"] = value
            headers.pop(key, None)
            return auth, headers
    return None, headers


def _normalize_auth(raw, headers: dict, transport: str) -> tuple[dict, dict]:
    """规范化 auth 子对象；缺省时从 headers 嗅探，嗅不出就是 auto/none。"""
    auth = _empty_auth()
    if transport == "stdio":
        # 子进程的凭据走 env（现状已够），不参与 HTTP 鉴权模型
        return auth, headers

    if raw is None:
        sniffed, rest = sniff_auth(headers)
        if sniffed is not None:
            return sniffed, rest
        # 什么都没写：连接时自动检测（无鉴权服务连一次就知道）
        auth["kind"] = "auto"
        return auth, headers

    if not isinstance(raw, dict):
        raise ConnectorError("鉴权配置必须是对象")

    kind = _text(raw.get("kind"), "鉴权方式", 16).lower() or "auto"
    if kind not in AUTH_KINDS:
        raise ConnectorError("鉴权方式只能是 " + " / ".join(AUTH_KINDS))
    auth["kind"] = kind

    auth["token"] = _text(raw.get("token"), "令牌", 4000)
    auth["header"] = _text(raw.get("header"), "鉴权头名", 128) or "X-API-Key"
    location = _text(raw.get("location"), "密钥位置", 16).lower() or "header"
    if location not in ("header", "query"):
        raise ConnectorError("API Key 位置只能是 header 或 query")
    auth["location"] = location
    auth["query_param"] = _text(raw.get("query_param"), "查询参数名", 128) or "api_key"
    auth["client_id"] = _text(raw.get("client_id"), "客户端 ID", 512)
    auth["client_secret"] = _text(raw.get("client_secret"), "客户端密钥", 4000)
    auth["authorization_server"] = _text(
        raw.get("authorization_server"), "授权服务器", 2048
    )

    raw_scopes = raw.get("scopes") or []
    if isinstance(raw_scopes, str):
        raw_scopes = [s for s in re.split(r"[\s,]+", raw_scopes.strip()) if s]
    if not isinstance(raw_scopes, list) or len(raw_scopes) > _MAX_SCOPES:
        raise ConnectorError(f"授权范围必须是字符串列表（最多 {_MAX_SCOPES} 项）")
    scopes: list[str] = []
    for item in raw_scopes:
        scope = _text(item, "授权范围", 128)
        if scope and scope not in scopes:
            scopes.append(scope)
    auth["scopes"] = scopes

    raw_tokens = raw.get("tokens") or {}
    if not isinstance(raw_tokens, dict):
        raise ConnectorError("令牌缓存必须是对象")
    tokens = _empty_auth()["tokens"]
    tokens["access_token"] = _text(raw_tokens.get("access_token"), "访问令牌", 8000)
    tokens["refresh_token"] = _text(raw_tokens.get("refresh_token"), "刷新令牌", 8000)
    tokens["token_type"] = _text(raw_tokens.get("token_type"), "令牌类型", 32) or "Bearer"
    try:
        tokens["expires_at"] = max(0.0, float(raw_tokens.get("expires_at") or 0))
    except (TypeError, ValueError):
        tokens["expires_at"] = 0.0
    tokens["scope"] = _text(raw_tokens.get("scope"), "授权范围", 512)
    auth["tokens"] = tokens

    # 掩码值（***xxxx）在这里非空即可，真正的还原在 upsert 时做
    if kind == "bearer" and not auth["token"] and not tokens["access_token"]:
        raise ConnectorError("Bearer Token 鉴权需要填写令牌")
    if kind == "api_key" and not auth["token"]:
        raise ConnectorError("API Key 鉴权需要填写密钥")
    return auth, headers


def auth_token(auth: dict) -> str:
    """运行时实际要带的令牌：OAuth 用缓存 token，其它用手填值。"""
    auth = auth or {}
    tokens = auth.get("tokens") or {}
    return str(tokens.get("access_token") or auth.get("token") or "").strip()


def mask_auth(auth: dict) -> dict:
    """对外视图（GET / 导出）：密钥类字段只留末 4 位。"""
    out = json.loads(json.dumps(auth or _empty_auth()))
    out["token"] = mask_value(out.get("token", ""))
    out["client_secret"] = mask_value(out.get("client_secret", ""))
    tokens = out.get("tokens") or {}
    tokens["access_token"] = mask_value(tokens.get("access_token", ""))
    tokens["refresh_token"] = mask_value(tokens.get("refresh_token", ""))
    out["tokens"] = tokens
    return out


def export_auth(auth: dict) -> dict:
    """导出用的 auth 视图：令牌一律不带，client_secret 只留掩码。

    令牌是「本机授权过」的产物，换台机器本来也用不了；导出只保留
    「这个连接器怎么鉴权」的配置，拿到新机器重新填或重新授权即可。
    """
    out = mask_auth(auth)
    out["token"] = ""
    out["tokens"] = {
        "access_token": "",
        "refresh_token": "",
        "token_type": "Bearer",
        "expires_at": 0.0,
        "scope": "",
    }
    return out


def merge_auth_masked(old_auth: dict, new_auth: dict) -> tuple[dict, list[str]]:
    """把提交上来的掩码 auth 还原成原值，口径同 merge_masked_env。"""
    old = old_auth or {}
    out = dict(new_auth or {})
    lost: list[str] = []
    for field, label in (("token", "令牌"), ("client_secret", "客户端密钥")):
        if is_masked(out.get(field)):
            if old.get(field):
                out[field] = old[field]
            else:
                out[field] = ""
                lost.append(label)
    old_tokens = old.get("tokens") or {}
    # client_id 可能是授权时由服务端发现来的（用户没手填）：表单留空就保留旧值，
    # 否则授权成功后在界面上点一次保存，就把刚拿到的 client_id 冲掉了。
    if not str(out.get("client_id") or "").strip() and old.get("client_id"):
        out["client_id"] = old["client_id"]
    # tokens 是授权后由服务端写入的运行时产物，界面上没有对应输入框。
    # 提交里干脆没有这个键时保留旧值，否则「在界面上点一次保存」就会把令牌抹掉。
    if "tokens" not in out:
        out["tokens"] = dict(old_tokens)
        return out, lost
    tokens = dict(out.get("tokens") or {})
    for field, label in (("access_token", "访问令牌"), ("refresh_token", "刷新令牌")):
        if is_masked(tokens.get(field)):
            if old_tokens.get(field):
                tokens[field] = old_tokens[field]
            else:
                tokens[field] = ""
                lost.append(label)
    out["tokens"] = tokens
    return out, lost


def normalize(name: str, spec: dict) -> dict:
    """校验并补默认值。name 是连接器的稳定 id，也是工具命名空间。"""
    name = str(name or "").strip()
    if not _NAME_RE.match(name):
        raise ConnectorError("标识只能包含字母、数字、下划线或短横线，长度 1-40")
    if not isinstance(spec, dict):
        raise ConnectorError("连接器配置必须是对象")

    transport = str(spec.get("transport") or "stdio").strip().lower()
    if transport not in ("stdio", "http"):
        raise ConnectorError("传输方式只能是 stdio 或 http")

    if transport == "stdio":
        command = _text(spec.get("command"), "启动命令", 512)
        if not command:
            raise ConnectorError("启动命令不能为空")
        url = ""
        headers: dict[str, str] = {}
    else:
        command = ""
        url = _text(spec.get("url"), "服务地址", 2048)
        if not url:
            raise ConnectorError("HTTP 连接器必须填写服务地址")
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ConnectorError("服务地址必须是 http(s):// 开头的完整 URL")
        raw_headers = spec.get("headers") or {}
        if not isinstance(raw_headers, dict) or len(raw_headers) > _MAX_ENV:
            raise ConnectorError(f"请求头必须是键值对象（最多 {_MAX_ENV} 项）")
        headers = {}
        for k, v in raw_headers.items():
            key = _text(k, "请求头名", 128)
            if not key:
                continue
            headers[key] = _text(v, f"请求头 {key}", 4000)

    raw_args = spec.get("args") or []
    if isinstance(raw_args, str):
        raw_args = [line.strip() for line in raw_args.splitlines() if line.strip()]
    if not isinstance(raw_args, list) or len(raw_args) > _MAX_ARGS:
        raise ConnectorError(f"参数必须是字符串列表（最多 {_MAX_ARGS} 项）")
    args = [_text(a, "参数", 512) for a in raw_args]
    args = [a for a in args if a]

    raw_env = spec.get("env") or {}
    if not isinstance(raw_env, dict) or len(raw_env) > _MAX_ENV:
        raise ConnectorError(f"环境变量必须是键值对象（最多 {_MAX_ENV} 项）")
    env: dict[str, str] = {}
    for k, v in raw_env.items():
        key = _text(k, "环境变量名", 128)
        if not key:
            continue
        env[key] = _text(v, f"环境变量 {key}", 4000)

    raw_timeout = spec.get("timeout", 30)
    if raw_timeout is None or raw_timeout == "":
        raw_timeout = 30
    try:
        timeout = float(raw_timeout)
    except (TypeError, ValueError) as e:
        raise ConnectorError("超时必须是数字") from e
    if not 1 <= timeout <= 600:
        raise ConnectorError("超时范围是 1-600 秒")

    # 工具级开关：存服务端原始工具名（不是派生的 server__tool），
    # 这样改连接器标识 / 截断命名都不会让禁用列表失效。
    raw_disabled = spec.get("disabled_tools") or []
    if isinstance(raw_disabled, str):
        raw_disabled = [line.strip() for line in raw_disabled.splitlines() if line.strip()]
    if not isinstance(raw_disabled, list) or len(raw_disabled) > _MAX_DISABLED_TOOLS:
        raise ConnectorError(f"禁用工具必须是字符串列表（最多 {_MAX_DISABLED_TOOLS} 项）")
    disabled: list[str] = []
    for item in raw_disabled:
        tool_name = _text(item, "工具名", 128)
        if tool_name and tool_name not in disabled:
            disabled.append(tool_name)

    # 鉴权：老配置（只有 headers）在这里被嗅探成显式 auth，并从 headers 摘掉，
    # 避免同一份凭据既算 auth 又被当普通头重复注入。
    auth, headers = _normalize_auth(spec.get("auth"), headers, transport)

    return {
        "display_name": _text(spec.get("display_name"), "显示名称", 80) or name,
        "description": _text(spec.get("description"), "说明"),
        "transport": transport,
        "command": command,
        "args": args,
        "url": url,
        "headers": headers,
        "auth": auth,
        "cwd": _text(spec.get("cwd"), "工作目录", 1024),
        "env": env,
        "timeout": timeout,
        "enabled": bool(spec.get("enabled", True)),
        "dangerous": bool(spec.get("dangerous", True)),
        "disabled_tools": disabled,
    }


def _read_file(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ConnectorError("配置文件根节点必须是对象")
    return data


def _normalize_all(raw: dict) -> dict:
    servers = raw.get("servers") if isinstance(raw, dict) else None
    if not isinstance(servers, dict):
        raise ConnectorError('配置格式不对，应形如 {"servers": {...}}')
    out: dict[str, dict] = {}
    for name, spec in servers.items():
        try:
            out[str(name)] = normalize(str(name), spec)
        except ConnectorError:
            # 旧配置里可能有不合规的条目：保留给用户看不如直接跳过，
            # 否则一个坏条目会让整个连接器页面打不开。
            continue
    return {"version": 1, "servers": out, "defaults": _normalize_defaults(raw, out)}


def _normalize_defaults(raw: dict, servers: dict[str, dict]) -> dict:
    """规范化全局默认勾选；缺失/非法一律视为「未设置」（None）。"""
    defaults = raw.get("defaults") if isinstance(raw, dict) else None
    names = defaults.get("connectors") if isinstance(defaults, dict) else None
    if not isinstance(names, list):
        return {"connectors": None}
    out: list[str] = []
    for name in names:
        name = str(name).strip()
        # 连接器已被删除时顺手清掉，避免默认勾选里留着不存在的名字
        if name in servers and name not in out:
            out.append(name)
    return {"connectors": out}


def load() -> dict:
    """读取配置；首次运行时从安装目录的旧配置迁移。"""
    with _lock:
        path = config_path()
        if os.path.isfile(path):
            try:
                return _normalize_all(_unseal_all(_read_file(path)))
            except (OSError, json.JSONDecodeError, ConnectorError):
                # 配置坏了就回空表，不阻塞启动；用户可以在界面上重新添加。
                return _empty()

        data = _empty()
        legacy = _legacy_path()
        if os.path.isfile(legacy):
            try:
                data = _normalize_all(_unseal_all(_read_file(legacy)))
            except (OSError, json.JSONDecodeError, ConnectorError):
                data = _empty()
        if data["servers"]:
            try:
                _write(data)
            except OSError:
                pass
        return data


def _write(data: dict) -> None:
    path = config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    # 落盘前把凭据加密：磁盘上不留明文，内存里的对象保持原样（导出/掩码不受影响）
    sealed = _seal_all(json.loads(json.dumps(data)))
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(sealed, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def save(data: dict) -> dict:
    with _lock:
        clean = _normalize_all(data)
        _write(clean)
        return clean


def upsert(name: str, spec: dict) -> dict:
    with _lock:
        data = load()
        data["servers"][str(name)] = normalize(str(name), spec)
        _write(data)
        return data["servers"][str(name)]


def remove(name: str) -> bool:
    with _lock:
        data = load()
        existed = data["servers"].pop(str(name), None) is not None
        if existed:
            # 默认勾选里也顺手摘掉，避免别处读到已删除的名字
            names = data["defaults"]["connectors"]
            if isinstance(names, list) and name in names:
                data["defaults"]["connectors"] = [n for n in names if n != name]
            _write(data)
        return existed


def set_enabled(name: str, enabled: bool) -> dict:
    with _lock:
        data = load()
        if name not in data["servers"]:
            raise ConnectorError("连接器不存在")
        data["servers"][name]["enabled"] = bool(enabled)
        _write(data)
        return data["servers"][name]


def get_defaults() -> list[str] | None:
    """全局默认勾选：None = 未设置（新建会话继承全部已启用项）。"""
    return load()["defaults"]["connectors"]


def set_defaults(names: list[str]) -> list[str]:
    """写入全局默认勾选（只保留真实存在的连接器，顺序按传入顺序）。"""
    with _lock:
        data = load()
        out: list[str] = []
        for name in names:
            name = str(name).strip()
            if name in data["servers"] and name not in out:
                out.append(name)
        data["defaults"]["connectors"] = out
        _write(data)
        return out


def resolve_selection(selected: list[str] | None) -> list[str]:
    """把「会话勾选」解析成本轮实际可用的连接器名。

    - selected is None：跟全局默认；默认也没设置就继承全部已启用项；
    - 结果再与当前 enabled 求交集，禁用/已删除的连接器自动失效。
    """
    data = load()
    enabled = [n for n, spec in data["servers"].items() if spec.get("enabled", True)]
    if selected is None:
        pool = data["defaults"]["connectors"]
        if pool is None:
            pool = enabled
    else:
        pool = selected
    return [n for n in pool if n in enabled]


# ---------------------------------------------------------------- 凭据加密落盘

#: 密文前缀。没有该前缀的值按明文处理（老配置、非 Windows 平台）。
SEALED_PREFIX = "enc:v1:"


def _dpapi(data: bytes, protect: bool) -> bytes:
    """Windows DPAPI：密钥与「当前用户 + 本机」绑定，拷走文件也解不开。

    不引入第三方库（这是本项目一以贯之的取舍）；非 Windows 直接抛错，
    由上层回退成明文 + 文件权限 600。
    """
    if not sys.platform.startswith("win"):
        raise OSError("当前平台没有 DPAPI")
    import ctypes
    from ctypes import wintypes

    class _Blob(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    buffer = ctypes.create_string_buffer(data, len(data))
    blob_in = _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    blob_out = _Blob()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    fn.argtypes = [
        ctypes.POINTER(_Blob),
        ctypes.c_wchar_p,
        ctypes.POINTER(_Blob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_Blob),
    ]
    fn.restype = wintypes.BOOL
    if not fn(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
        raise OSError("DPAPI 调用失败")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def seal(value: str) -> str:
    """加密单个令牌；平台不支持或已加密时原样返回（功能优先于加密）。"""
    if not isinstance(value, str) or not value or value.startswith(SEALED_PREFIX):
        return value
    try:
        blob = _dpapi(value.encode("utf-8"), True)
    except Exception:  # noqa: BLE001 —— 非 Windows / DPAPI 不可用
        return value
    return SEALED_PREFIX + base64.b64encode(blob).decode("ascii")


def unseal(value: str) -> str:
    """解密；换了机器/用户解不开时返回空串，让用户重新填而不是把密文当令牌发出去。"""
    if not isinstance(value, str) or not value.startswith(SEALED_PREFIX):
        return value
    try:
        blob = base64.b64decode(value[len(SEALED_PREFIX):])
        return _dpapi(blob, False).decode("utf-8")
    except Exception:  # noqa: BLE001
        return ""


#: auth 里需要加密的字段（tokens 单独处理）
_AUTH_SECRETS = ("token", "client_secret")
_TOKEN_SECRETS = ("access_token", "refresh_token")


def _map_auth_secrets(auth, fn) -> dict:
    if not isinstance(auth, dict):
        return {}
    out = dict(auth)
    for field in _AUTH_SECRETS:
        if out.get(field):
            out[field] = fn(str(out[field]))
    tokens = dict(out.get("tokens") or {})
    for field in _TOKEN_SECRETS:
        if tokens.get(field):
            tokens[field] = fn(str(tokens[field]))
    out["tokens"] = tokens
    return out


def _seal_all(data: dict) -> dict:
    for spec in (data.get("servers") or {}).values():
        if isinstance(spec, dict) and isinstance(spec.get("auth"), dict):
            spec["auth"] = _map_auth_secrets(spec["auth"], seal)
    return data


def _unseal_all(data: dict) -> dict:
    for spec in (data.get("servers") or {}).values():
        if isinstance(spec, dict) and isinstance(spec.get("auth"), dict):
            spec["auth"] = _map_auth_secrets(spec["auth"], unseal)
    return data


# ---------------------------------------------------------------- 掩码与导入导出

#: 密钥掩码前缀。保存时值以它开头 = 「保持原值不变」。
MASK_PREFIX = "***"


def mask_value(value: str) -> str:
    """把密钥类值掩码成 ***末4位；空值原样返回空串。"""
    if not isinstance(value, str) or not value:
        return ""
    if len(value) <= 4:
        return MASK_PREFIX
    return MASK_PREFIX + value[-4:]


def is_masked(value) -> bool:
    return isinstance(value, str) and value.startswith(MASK_PREFIX)


def merge_masked_env(old_env: dict, new_env: dict) -> tuple[dict, list[str]]:
    """把提交上来的掩码 env 还原成原值。

    返回 (合并后的 env, 无法还原的键)。无法还原只发生在「导入文件里的新连接器」：
    导出时脱敏了，原来就没存过这个键，只能让用户手工补。
    """
    out: dict[str, str] = {}
    lost: list[str] = []
    for key, value in (new_env or {}).items():
        if is_masked(value):
            if key in old_env:
                out[key] = old_env[key]
            else:
                lost.append(key)
        else:
            out[key] = value
    return out, lost


def export_payload() -> dict:
    """导出全部连接器配置：env / headers / auth 里的密钥脱敏，不带会话勾选与全局默认。"""
    data = load()
    servers: dict[str, dict] = {}
    for name, spec in data["servers"].items():
        item = dict(spec)
        item["env"] = {
            k: mask_value(v) for k, v in (spec.get("env") or {}).items()
        }
        item["headers"] = {
            k: mask_value(v) for k, v in (spec.get("headers") or {}).items()
        }
        item["auth"] = export_auth(spec.get("auth") or {})
        servers[name] = item
    return {"version": 1, "servers": servers}


# ---------------------------------------------------------------- 运行环境

def _which(*names: str) -> str:
    for n in names:
        p = shutil.which(n)
        if p:
            return p
    return ""


def _node_candidates() -> list[str]:
    if os.name != "nt":
        return []
    roots = [
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        os.environ.get("LOCALAPPDATA", ""),
    ]
    out = []
    for r in roots:
        if r:
            out.append(os.path.join(r, "nodejs", "node.exe"))
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        out.append(os.path.join(local, "Programs", "nodejs", "node.exe"))
    return out


def _first_existing(paths: list[str]) -> str:
    for p in paths:
        if p and os.path.isfile(p):
            return p
    return ""


def _version(exe: str) -> str:
    if not exe:
        return ""
    try:
        kwargs = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        out = subprocess.run(
            [exe, "--version"], capture_output=True, text=True,
            timeout=5, encoding="utf-8", errors="replace", **kwargs,
        )
        return (out.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def command_available(command: str) -> bool:
    """界面提示用：这条启动命令现在能不能找到。"""
    cmd = str(command or "").strip().strip('"')
    if not cmd:
        return False
    if os.path.dirname(cmd):
        return os.path.exists(cmd)
    # MCP 会把 python/py 改写成应用自带的解释器，所以它们永远可用
    if _PY_RE.match(cmd):
        return True
    return shutil.which(cmd) is not None


def runtime_info() -> dict:
    node = _which("node") or _first_existing(_node_candidates())
    npx = _which("npx") or _first_existing([
        os.path.join(os.environ.get("APPDATA", ""), "npm", "npx.cmd")
    ])
    return {
        "node": {"found": bool(node), "path": node, "version": _version(node)},
        "npx": {"found": bool(npx), "path": npx},
    }
