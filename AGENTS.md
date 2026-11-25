# AGENTS.md

goploy 运维平台 stdio MCP server：实现为单模块包 `src/goploy_mcp/server.py`（标准 src 布局，入口 `goploy-mcp`，形态与 showdoc-mcp 等统一）。无 CI、无 lint 配置；离线单测在 `test_goploy_mcp.py`。

## 运行

- 无需本地代码：`uv tool run --from git+https://github.com/Linuxea/goploy-mcp.git goploy-mcp`（每次运行跟随 master 最新提交）；本地开发 `uv sync && uv run goploy-mcp`
- 凭证只从环境变量 `GOPLOY_HOST/GOPLOY_ACCOUNT/GOPLOY_PASSWORD` 读取（宿主通过 mcp `environment` 注入，参考各项目 `.opencode/opencode.json`）；缺失时 server 能启动，但所有 tool 调用报错。token 与分组缓存在 `~/.cache/goploy-mcp/state.json`
- 测试：`uv run test_goploy_mcp.py`（测试文件自带 PEP 723 头，全 mock 离线，不连真实实例）
- 改动后最低验证：`uv run test_goploy_mcp.py` + `uv build`；功能验证只能连真实 goploy 实例手动测

## 关键约束

- **登录失败绝不重试**：goploy 连续错 5 次锁号 15 分钟。不要对真实实例反复测登录逻辑；token 失效仅自动重登一次后重试（HTTP code 10086 与 WS 握手被拒 `WSRejectedError` 两条路径都是），这是有意为之，勿再加第二次
- **依赖只用 stdlib + mcp SDK**：HTTP 走 urllib、WebSocket 是手写 RFC6455 客户端（`_WS` 类，https 走 `ssl.wrap_socket`），有意不引入 requests/websockets（pydantic 的 `Field` 仅用于 tool 参数描述，是 mcp SDK 自带依赖，不算新增）
- 所有已鉴权请求必带 `G-N-ID` 头（值为 namespace id）
- token 滑动续期：每个响应 Set-Cookie 里的新 token 必须即时 `save_state` 持久化，漏掉会导致 token 过期
- `ws_exec` 哨兵用引号拆分（`__MCP_"DONE_xx"__`）区分回显与真实输出，避免 pty 回显导致提前截断——改这块逻辑时保持该技巧
- 登录响应兼容两种分组 schema：新版 `namespaceId/namespaceName` 与部署版 `id/name/role_id`，解析处勿只留一种
- 注释、docstring、tool 描述与错误信息均为中文（错误消息直接呈现给 LLM/用户）

## 交互约定（2026-10 实战反馈重构，勿回退）

- **「需要选择」不走 error 通道**：多分组/多服务器/项目同名时，工具正常返回 `{needSelect: true, type, 候选列表, hint}`（`_need_select` + `pick_*` 系列），agent 可直接从结构化字段拿候选；只有真失败才 raise。勿改回抛异常
- **全部工具返回 `dict[str, Any]`**（含 `exec` 包成 `{serverId, output}`）：mcp SDK 据此自动生成 structuredContent（旧客户端退化为 JSON 文本）。返回注解必须是 `dict[str, Any]`，写成裸 `dict` 不会生成 outputSchema
- **deploy_publish 两段式确认闸门**：`confirm` 缺省/false 时只返回待发布项目摘要（`confirmRequired: true`）不触发发布；`confirm=true` 才真发。且发布前必经 `pick_project` 校验项目存在（防误传 id 直接发布），勿删这次前置 getList
- **deploy_progress 状态归一**：无论 getPublishProgress 正常路径还是 getList 回退路径，统一返回 `status: running|success|failed|unknown`（回退口径 deployState=0「未部署」归 unknown，不算 failed）+ 原始字段透传；`wait_seconds`（0–120，clamp）服务端阻塞轮询到终态（`done` 标志 + `waitedSeconds`），供无 sleep 的调用环境一次拿结果
- **name 寻址**：`deploy_publish` 支持 `project_name`、`exec` 支持 `server_name`（大小写不敏感唯一匹配；零匹配 raise 附全量候选，多义返回 needSelect）；id 显式传时优先于 name
- `deploy_list` 支持 `name` 子串过滤（大小写不敏感）

## 已知坑

- 交互式命令（top 等）会被 `timeout_s` 切断；`timeout_s` 被 clamp 到 1–120 秒
- 多 namespace / 多 server 时未显式传 id 会返回 `needSelect` 结构化候选（正常返回，非 error），这是设计行为，不是 bug
- 提示符探测 `PROMPT_RE`（`\][#$] `）依赖 PS1 含 `]# `/`]$ `：不匹配的主机（zsh 默认提示符等）阶段 1 每次耗满 5s，横幅不被截掉——已知限制，非 bug
- mock 测试 `socket.create_connection` 时必须给 FakeSock 返回真实的 101 响应；返回 MagicMock 会让握手 while 循环死循环挂死测试
- 目标实例（hiloconn 自建 goploy）缺 `/deploy/getPublishProgress` 路由（报 No such method），且 `/deploy/publish` 响应不带 token——所以 `deploy_publish` 空 token 时用 `/deploy/getList` 兜底取 `lastPublishToken`，`deploy_progress` 失败时回退 getList 按令牌匹配 `deployState`，勿删这两个兜底
- 两套状态语义易混：project 的 `deployState` 0=未部署/1=部署中/2=成功/3=失败（`DEPLOY_STATE` 表）；getPublishProgress 的 `state` 0=失败/1=进行中/2=完成。MCP 层已用 `status` 归一枚举屏蔽差异（`DEPLOY_STATE_TO_STATUS` 把 0 归 unknown），调用方只需读 `status`
