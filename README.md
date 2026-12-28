# goploy-mcp

goploy 运维平台的 MCP server（stdio），提供用户/分组/服务器查询、远程命令执行与文件上传。

## 配置

凭证通过环境变量注入（推荐在 OpenCode 的 `.opencode/opencode.json` 里给 mcp server 配 `environment`）：

| 环境变量 | 说明 |
|---|---|
| `GOPLOY_HOST` | goploy 实例地址（含协议，如 `http://goploy.example.com:9001`） |
| `GOPLOY_ACCOUNT` | 登录账号 |
| `GOPLOY_PASSWORD` | 登录密码 |

三个变量缺任何一个，server 能启动但所有 tool 调用会报「缺少凭证配置」。示例：

```json
{
  "mcp": {
    "servers": {
      "goploy": {
        "type": "local",
        "command": ["uv", "tool", "run", "--from", "git+https://github.com/Linuxea/goploy-mcp.git", "goploy-mcp"],
        "environment": {
          "GOPLOY_HOST": "http://goploy.example.com:9001",
          "GOPLOY_ACCOUNT": "xxx",
          "GOPLOY_PASSWORD": "xxx"
        }
      }
    }
  }
}
```

> 旧版从 `~/.config/goploy-mcp/config.json` 读凭证，已移除：迁移时把三个字段填进 environment 即可。

## 运行

无需本地代码（推荐，OpenCode 等宿主即此方式）：

```bash
uv tool run --from git+https://github.com/Linuxea/goploy-mcp.git goploy-mcp
```

本地开发：

```bash
uv sync && uv run goploy-mcp
```

依赖在 `pyproject.toml` 声明（仅 `mcp` SDK）、`uv.lock` 锁定，包形态与 showdoc-mcp 等统一；单模块实现在 `src/goploy_mcp/server.py`。

## 测试

```bash
uv run test_goploy_mcp.py
```

离线单元测试（全部 mock，不连真实 goploy 实例，不会触发锁号）。

## Tools

所有工具返回结构化 JSON（MCP structuredContent；旧客户端退化为 JSON 文本）。
「需要选择」（多分组/多服务器/项目同名）为正常返回 `{needSelect: true, 候选列表}`，不抛异常。

| tool | 参数 | 说明 |
|---|---|---|
| `user_info` | - | 当前登录用户信息 |
| `namespaces` | - | 分组列表（登录响应自带，冷启动零配置） |
| `servers` | `namespace_id?` | 分组下服务器列表；分组唯一自动选，多分组返回 needSelect 候选 |
| `deploy_list` | `namespace_id?`、`name?` | 可部署项目列表（id/name、分支、deployState、lastPublishToken）；`name` 为子串过滤 |
| `deploy_publish` | `project_id?`/`project_name?`、`confirm`、`commit?`、`branch?`、`server_ids?`、`namespace_id?` | 两段式确认：不带 `confirm=true` 只返回待发布摘要；确认后才真发。项目可按 id 或唯一 name 寻址；`server_ids` 灰度 |
| `deploy_progress` | `last_publish_token`、`wait_seconds?`、`namespace_id?` | 发布进度，统一 `status: running/success/failed/unknown`（两套服务端口径已归一）；`wait_seconds` 服务端阻塞等到终态，无 sleep 环境推荐 `wait_seconds=60` 一次拿结果 |
| `exec` | `command`、`server_id?`/`server_name?`、`namespace_id?`、`timeout_s?`(默认8s) | 一次性 WS 连接执行命令，返回 `{serverId, output}`（已清理 ANSI 与登录横幅）；服务器可按 id 或唯一 name 寻址 |
| `upload_file` | `local_path`、`remote_dir`、`server_id?`/`server_name?`、`namespace_id?`、`filename?`、`timeout_s?`(默认60s) | 上传本地单文件到服务器绝对目录（`POST /server/uploadFile`，multipart 字段 `file`，目录需已存在、同名覆盖）；返回 `remotePath`/`size`/`md5` 等，可用 md5 在服务器上核对 |

## 认证机制

- 首次调用自动 `POST /user/login`，一次拿到 token + 分组列表
- goploy 对每个已鉴权请求都会重签 token（Set-Cookie 滑动续期），本服务即时把新 token
  持久化到 `~/.cache/goploy-mcp/state.json`，活跃状态下永不过期
- token 失效（10086）自动重登一次；`exec` 的 WS 握手被拒（token 失效）同样自动重登一次后重试；
  登录失败不重试（goploy 连续错 5 次锁号 15 分钟）

## 原理备注

- HTTP 走 `urllib`；`G-N-ID` 请求头带分组 ID（goploy 所有已鉴权接口必带）
- `upload_file` 走 `POST /server/uploadFile?G-N-ID=<ns>&id=<serverId>&filePath=<目标目录>`，
  multipart/form-data 字段名 `file`，文件名由 multipart `filename` 决定（目标目录需已存在）
- `exec` 走 `/ws/xterm` WebSocket（goploy 后端 SSH 到目标机开 pty），每次执行
  建立新连接、跑完即关（无会话残留）；用引号拆分哨兵 `echo __MCP_"DONE_xx"__`
  判断命令结束，规避 pty 回显造成的提前截断
