# MCP 连接器鉴权完善方案

> 目标：连接器不再"让用户自己拼 `Authorization` 头"，而是像截图那样提供鉴权方式选择——
> **自动检测认证（含 OAuth）/ 无鉴权 / Bearer Token / API Key**，并把 OAuth 2.1 全流程、密钥
> 安全存储、失效重授权补齐。

## 1. 现状盘点

| 维度 | 现状 | 缺口 |
|---|---|---|
| 传输 | `MCPStdioClient`（子进程）、`MCPHttpClient`（streamable HTTP，纯 urllib） | 无——传输层不用动 |
| 协议版本 | `PROTOCOL_VERSION = "2024-11-05"`（`src/core/mcp.py:54`） | **该版本规范没有 OAuth 授权章节**，OAuth 是 2025-03-26 才引入 |
| 配置结构 | `~/.mini-agent/connectors.json` → `servers.{name}`，含 `headers` / `env` | 只有裸键值对，没有"鉴权方式"语义 |
| 鉴权能力 | 用户手写 `Authorization: Bearer xxx` 或 `X-API-Key: xxx` 塞进 `headers` | 不知道是哪种方式，无法校验、无法刷新、无法引导 |
| OAuth | 无 | 接不了 Cloudflare / Linear / Notion / GitHub 等要求浏览器授权的远端 MCP |
| 401 表现 | `MCPError("initialize HTTP 401 Unauthorized：<body>")`（`mcp.py:587-596`） | 错误原样上抛，用户不知道该填什么 |
| 密钥落盘 | `connectors.json` 明文；`mask_value()` 只在 API 响应与导出时脱敏 | 磁盘上仍是明文 |
| 预设 | `connector_presets.py` + `mcp/presets.json` | 预设不带默认鉴权方式 |

结论：传输与连接管理已经扎实，**这次只补"鉴权"这一层**，不重写客户端。

## 2. 目标模型

### 2.1 配置 schema（向后兼容新增）

```jsonc
{
  "servers": {
    "linear": {
      "transport": "http",
      "url": "https://mcp.linear.app/mcp",
      "auth": {
        "kind": "auto",              // none | bearer | api_key | oauth | auto
        // bearer
        "token": "…",
        // api_key
        "header": "X-API-Key",       // location=header 时的头名
        "location": "header",        // header | query
        "query_param": "api_key",    // location=query 时的参数名
        // oauth（可留空，走自动发现 + 动态注册）
        "client_id": "", "client_secret": "",
        "scopes": [],
        "authorization_server": "",  // 手动覆盖发现结果
        // 运行时写入，用户不可编辑
        "tokens": {
          "access_token": "", "refresh_token": "",
          "token_type": "Bearer", "expires_at": 0, "scope": ""
        }
      },
      "headers": {}                  // 继续保留：非鉴权类的自定义头
    }
  }
}
```

兼容策略——**老配置零迁移成本**：`normalize()` 里若没有 `auth`，从 `headers` 嗅探
（`Authorization: Bearer …` → `bearer`；`X-Api-Key` / `api-key` → `api_key`；都没有 → `none`），
嗅探到的键从 `headers` 里移除，避免重复注入。

### 2.2 四种方式的行为

| kind | 注入行为 | 校验时机 |
|---|---|---|
| `none` | 不注入 | 保存即生效 |
| `bearer` | `Authorization: Bearer <token>` | 保存时要求 token 非空 |
| `api_key` | 按 `location` 注入头或 query 参数 | 保存时要求 header/param 名与值非空 |
| `oauth` | 注入缓存 token，过期前刷新 | 首次连接触发授权流程 |
| `auto` | 先按 `none` 握手；401 时解析 `WWW-Authenticate` 自动升级（见 2.3） | 连接时 |

### 2.3 自动检测（`auto`）判定链

```
initialize → 200 ？→ 完成，记录实际方式为 none
            └ 401 → 读 WWW-Authenticate
                     ├ 含 resource_metadata="…"  → 走 OAuth 发现链（2.4）
                     ├ 只含 Bearer（无 metadata） → 提示「需要 Bearer Token」，并探测常见
                     │                              API Key 头（X-API-Key 等）用于给出建议
                     └ 无该头 / 其它 401 形态     → 提示「需要 API Key」
```

检测结果写回 `auth.kind`（`auto` → 实际方式），下次连接不再重复探测；保持 `auto` 时也可
手动「重新检测」。

### 2.4 OAuth 2.1 流程（MCP Authorization 规范）

```
1. 401 + WWW-Authenticate: Bearer resource_metadata="https://srv/.well-known/oauth-protected-resource"
2. GET resource_metadata        → authorization_servers[0]
3. GET AS metadata              → /.well-known/oauth-authorization-server 或 openid-configuration
4. 动态客户端注册（RFC 7591）     → client_id（已有 client_id 时跳过）
5. 浏览器打开 authorization endpoint
     ?response_type=code&code_challenge=…&code_challenge_method=S256
     &redirect_uri=http://127.0.0.1:<port>/api/connectors/oauth/callback
     &resource=<MCP URL>&scope=…
6. loopback 回调收 code → POST token endpoint（client_id + code_verifier）→ access/refresh token
7. 落盘 auth.tokens，后续注入 Authorization: Bearer
8. 过期前 60s 主动 refresh；refresh 失败 → status=needs_reauth，界面出「重新授权」
```

要点：

- **协议版本必须同步升级**：`PROTOCOL_VERSION` 2024-11-05 → `2025-06-18`，并在 `initialize`
  后按服务端返回的 `protocolVersion` 做协商降级（服务端只支持旧版时保留旧行为，但不做 OAuth）。
- loopback 回调端口复用 `ThreadingHTTPServer`（项目已有），**不需要引入第三方 OAuth 库**。
- `resource` 参数（RFC 8707）必须带，否则部分 AS 签出的 token 会被 MCP 服务端拒。
- PKCE 只用 S256；拒收 `plain`。
- 刷新必须**单飞**：多线程同时遇 401 时用一把锁 + 一次刷新，其余线程等结果（否则会把
  refresh token 用废）。

## 3. 分阶段计划

### M1 · 鉴权语义化 + 自动检测骨架（P0）

改动点：

- `src/core/connector_store.py`：`normalize()` 增 `auth` 子对象校验与老配置嗅探；`auth` 内
  密钥字段纳入 `mask_value` / `merge_masked_env` 口径。
- `src/core/mcp.py`：`MCPHttpClient` 接收 `auth`，`_http_headers()` 按 kind 注入；
  新增 `AuthRequired(MCPError)` 携带 `kind_hint` / `resource_metadata` / `realm`；
  `_post()` 捕获 401 时抛它而不是裸 `MCPError`。
- `src/core/webui.py`：`/api/connectors/test` 响应增 `auth_required` 字段（含建议方式与
  challenge 原文），前端据此给可操作提示。
- `web/src/components/ConnectorsPage.tsx`：`Draft` 增 `authKind` 与各方式的动态字段；
  下拉四项与截图一致；`stdio` 连接器隐藏鉴权区（仍走 `env`）。
- 测试：`tests/test_connector_auth.py` —— 老配置嗅探、四种 kind 的头/参数注入、
  401 challenge 解析、掩码回填。

验收：`auto` 对「无鉴权」与「Header 里已写 Bearer」的旧配置行为不变；选 `bearer` / `api_key`
能连上自建服务；401 时界面提示落到具体方式。

### M2 · OAuth 2.1 全流程（P0）

- 新文件 `src/core/mcp_oauth.py`：`discover()`（RFC 9728 + 8414）、`register_client()`（DCR）、
  `build_authorize_url()`（PKCE + resource）、`exchange_code()`、`refresh()`。
- `src/core/webui.py`：`POST /api/connectors/oauth/start`（返回授权 URL 并拉起浏览器）、
  `GET /api/connectors/oauth/callback`（收 code 换 token 并热加载）、
  `GET /api/connectors/oauth/status`（前端轮询/或 SSE 推送）。
- `mcp.py`：连接前 `ensure_token()`（含单飞刷新）；`MCPServerState` 增加 `needs_reauth`。
- 前端：`oauth` 方式下显示「授权」「重新授权」按钮 + 过期时间；授权中给出"请在浏览器完成"状态。
- 测试：`tests/test_mcp_oauth.py` 起一个 stdlib 假 AS（发现 / DCR / token 端点），
  跑通 发现 → 注册 → 授权码 → 换 token → 带 token 调 `tools/list` → 过期刷新。

验收：对一个真实需要 OAuth 的远端（如 Linear）能完成一次完整授权并列出工具；刷新失效时界面
显示「重新授权」而非报 401 原文。

### M3 · 密钥安全与运维（P1）

- 落盘加密：Windows 走 DPAPI（`ctypes` 调 `CryptProtectData`，零依赖）；macOS/Linux fallback
  到文件权限 600 + 明确提示。加密内容为 `auth.token` / `client_secret` / `auth.tokens.*`。
- 导出/导入：token 永不出现在导出文件；`client_id` 可导、`client_secret` 掩码；导入时
  `***` 开头视为"保留原值"。
- 连接器卡片显示：鉴权方式图标 + token 到期剩余时间 + 「测试连接」。
- 文档：`docs/03-features/mcp.md` 增加「鉴权」章节；`known-issues.md` 移除相关缺口。

### M4 · 健壮性与体验（P2）

- 401/403 分类：`401 + token 过期` → 自动 refresh 后**重试一次**；`403 insufficient_scope` →
  提示增量授权（把缺失 scope 追加后重新走授权）。
- SSE 通知长连接复用 `_http_headers()`，需处理"长连接期间 token 过期"的重连与重签。
- 预设带默认鉴权：`mcp/presets.json` 增加 `"auth": {"kind": "oauth"}`，新建连接器时预填。
- 远程访问模式：loopback 回调不可用，改为「粘贴授权码」兜底（或用 `MINI_AGENT_HOST` 推导的
  外部回调地址）。

## 4. 关键取舍

1. **不引第三方依赖**：OAuth 全部用 `urllib` + `hashlib` + `secrets` 手写。代价是要自己处理
   AS metadata 的多种字段缺失形态，收益是继续保持零依赖、桌面打包不变复杂。
2. **协议版本升级是一步险棋**：2025-06-18 与现状 2024-11-05 在 streamable HTTP 上兼容性较好，
   但仍需做「服务端回什么版本就用什么版本」的降级，避免老服务端直接握手失败。
3. **`auto` 不猜太狠**：只做"401 + challenge 驱动"，不做"盲试一堆常见 API Key 头"的暴力探测，
   否则会对第三方服务产生无谓的错误请求。
4. **stdio 连接器不参与**：本地子进程鉴权走 `env`（现状已够），鉴权区只对 `http` 展示。

## 5. 测试策略

| 层 | 用例 |
|---|---|
| 配置 | `normalize` 四类 kind 校验、老配置嗅探、非法值报错、密钥掩码回填 |
| 注入 | bearer / api_key(header) / api_key(query) 实际发到请求上的头与 URL |
| OAuth | 假 AS 全链路、PKCE 校验、单飞刷新（并发 5 线程只刷 1 次）、refresh 失效置 needs_reauth |
| 回归 | `tests/test_connectors.py`、`tests/test_mcp_http.py` 必须全绿（老配置行为不变） |
| UI | 连接器页四种方式切换、字段显隐、401 提示文案（手动验证 + 构建通过） |

## 6. 建议的落地顺序

先做 M1（只动配置与注入层，风险最低，且能立刻把「Bearer / API Key / 无鉴权」三档做成截图
那样的下拉），再上 M2（OAuth 是独立新模块，不改现有传输）；M3/M4 视实际接入的远端需求推进。

## 7. 实施状态（已完成）

M1–M4 已落地，并在飞书 MCP（`https://uih.feishuapp.com/mcp/app_17gvnns7vns`）上完成真实授权验证
（发现 → 授权 → 回调 → 17 个工具可用）。

实施中补充的、规划里没写到的两点：

1. **协议版本没有升级**。实践下来飞书等网关按 `2024-11-05` 也能完成 OAuth 握手，
   贸然升级会与老服务端不兼容，所以暂时保留旧版本号，仅按需使用 OAuth 语义。
2. **发现链必须先探测 401**。直接按路径猜 well-known 可能拿到「不带路径」的那份元数据，
   其中没有服务端预置的 `client_id`，会误走动态注册并拿到无效 client_id；
   现在优先用 401 的 `resource_metadata`，带路径的 well-known 次之。

未做：`403 insufficient_scope` 的自动增量授权、远程访问模式的「粘贴授权码」兜底
（均记录在 `docs/04-operations/known-issues.md`）。
