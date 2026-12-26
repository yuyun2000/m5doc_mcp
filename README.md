# M5Stack 文档 MCP 日志分析

从火山引擎日志服务读取文档 MCP 主题，生成访问统计、独立 Feedback 工作台，并把同一份实时数据通过 MCP Streamable HTTP 提供给 Codex 和其他 Agent。

- TLS 主题默认为 `mcp`，主题 ID 通过 `VOLCENGINE_TOPIC_ID` 指定。
- 新数据库默认从 `2026-08-01` 开始回填
- Web：`http://<ubuntu-ip>:5088/`
- Feedback：`http://<ubuntu-ip>:5088/feedback`
- MCP：`http://<ubuntu-ip>:5088/mcp/`

## 统计口径

系统把协议运输日志与业务调用分开统计，避免把 MCP 的 `ping`、`/messages/` 和初始化请求误算为知识检索。

| 指标 | 日志条件 |
| --- | --- |
| HTTP 请求 | `event=http_request` |
| 工具调用 | `event=mcp_tool_call` |
| 知识检索 | `event=mcp_tool_call, tool_name=knowledge_search` |
| Feedback | `event=knowledge_feedback`，按 `feedback_id` 去重 |
| 独立客户端 | 优先使用 `client_fingerprint`，再回退到 IP 或 User-Agent |
| 来源归属 | `47.113.125.164` 为 M5 官方智能客服 Chatbot；其他 IP 为第三方来源 |
| 异常事件 | 工具调用失败或 HTTP 5xx；常见协议探测 404/405 只进入状态分布 |
| Agent 类型（页面） | 按 `mcp_tool_call` 计数，优先使用自报 MCP 客户端名称，回退到 User-Agent；`tool_clients` 字段 |
| HTTP 客户端类型（API） | `clients` 继续按 HTTP 请求计数，保持接口兼容 |

HTTP 状态保留全部真实响应；“HTTP 诊断”另列 OAuth/OIDC 发现探测 404、旧 SSE 地址的 POST 405、其他 404、限流与服务端错误，并显示 404 路径及判定。只有 GET/HEAD 且精确匹配已知发现路径的 404 被标为预期探测；`/messages/`、`/mcp` 等业务路径的错误不会被隐藏。404 路径表最多显示请求最多的 30 组，汇总包含全部记录。来源与状态均是已同步日志的计数，成功 `/messages/` 遥测在上游有采样，不能当作完整网络访问量。

分类支持 Node.js（node、undici）、Python httpx2、CodeBuddy、Claude-User、Go 客户端等常见标识。SDK 标签仅表示运行库，不能据此认定具体 Agent；身份不足仍保留 Unknown。`clientInfo` 为客户端自报，不用于安全判断。升级首次启动会在 SQLite 事务内一次性重新分类历史日志和 Feedback 的客户端类型，保留原始日志、记录 ID、人工处理结果和历史，无需重新下载 TLS；数据量较大时首次启动可能稍慢。

Feedback 页面保留原始问题、反馈原因、期望补充内容、产品、分类、优先级、严重度、来源归属、来源工具和审核状态。每条反馈另有独立的人工处理状态：默认“未处理”，可改为“已处理”或“不处理”，并记录处理结果、原因、处理人、时间和完整变更历史。`mcp_tool_call` 中的 `knowledge_feedback` 只是调用镜像，不会重复显示。空问题、空反馈、XSS/红队/测试词条会标记为噪声并默认隐藏，可在页面中打开“显示噪声”复核。所有日志文本和人工处理内容均按纯文本渲染。

来源归属在原始 IP 上判断：`M5_OFFICIAL_CHATBOT_IP`（默认 `47.113.125.164`）标记为 `m5_official_chatbot`，其他 IP 标记为 `third_party`。统计页按来源分别给出 HTTP 请求、工具调用和有效 Feedback；该判断先于 IP 掩码，因此 `EXPOSE_FULL_IPS=false` 不影响统计和 Feedback 筛选。

## Ubuntu 安装

需要 Python 3.11 或更新版本。下面假设部署目录为 `/opt/mcp-log-analytics`，服务用户为 `mcp-analytics`。

```bash
sudo useradd --system --home /opt/mcp-log-analytics --shell /usr/sbin/nologin mcp-analytics
sudo mkdir -p /opt/mcp-log-analytics
sudo chown mcp-analytics:mcp-analytics /opt/mcp-log-analytics

# 将仓库文件放到 /opt/mcp-log-analytics 后执行
cd /opt/mcp-log-analytics
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt
cp .env.example .env
mkdir -p data logs run
chmod 700 .env data
```

编辑 `.env`，至少填写：

```dotenv
VOLCENGINE_TOPIC_ID=<TLS topic ID>
VOLCENGINE_ACCESS_KEY=<TLS access key>
VOLCENGINE_SECRET_KEY=<TLS secret key>
AUTH_DISABLED=true
MCP_AUTH_DISABLED=true
MCP_API_TOKEN=
```

默认配置下网页、REST API 和 MCP 在局域网内均可直接访问，无需密码或 Token。
如果后续需要启用网页认证，设置 `AUTH_DISABLED=false`，并填写
`DASHBOARD_PASSWORD` 和 `SESSION_SECRET`。可用以下命令生成随机值，不要把输出提交到 Git：

```bash
openssl rand -hex 32
```

首次启动后，历史回填在后台从 `ANALYTICS_START_DATE=2026-08-01` 逐日执行；页面可立即打开，并在右上角显示同步状态。完整历史日写入 `sync_days` 后不会重复下载，当天数据按 15 分钟重叠窗口每 60 秒增量同步，SQLite 主键负责幂等去重。升级已有部署时直接覆盖代码并重启，服务会自动为现有 SQLite 增加 Feedback 处理字段和历史表，人工处理结果不会被后续日志同步覆盖。

## 服务管理

本地运行或小规模内网运行可直接使用仓库根目录的控制脚本：

```bash
./manage.sh start
./manage.sh status
./manage.sh open
./manage.sh logs
./manage.sh restart
./manage.sh stop
```

`start` 和 `restart` 会等待 `/api/health/ready` 返回成功；`stop` 只会操作 PID 文件中且工作目录属于本项目的进程。`resume` 等同于 `start`，`pause` 等同于 `stop`。

生产式常驻建议使用 systemd：

```bash
sudo cp deploy/mcp-log-analytics.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now mcp-log-analytics
sudo systemctl status mcp-log-analytics
journalctl -u mcp-log-analytics -f
```

若实际目录或用户不同，先修改 unit 中的 `User`、`Group`、`WorkingDirectory`、`EnvironmentFile`、`ExecStart` 和 `ReadWritePaths`。

## Codex 接入

MCP 默认在局域网内免鉴权访问，Codex 直接添加服务即可：

```bash
codex mcp add m5doc-analytics \
  --url http://<ubuntu-ip>:5088/mcp/
codex mcp get m5doc-analytics
```

如需重新启用 MCP Bearer 鉴权，设置 `MCP_AUTH_DISABLED=false`，填写
`MCP_API_TOKEN`，再在客户端配置相同 Token。

### 专属 Skill

仓库内置 `m5doc-analytics-ops` Skill，用于指导 Agent 查询日报/周报、来源与趋势，
筛选和查看 Feedback，并按可审计流程更新处理状态。把完整 Skill 目录安装到每台
Agent 工作站：

```bash
mkdir -p ~/.codex/skills/m5doc-analytics-ops
rsync -a skills/m5doc-analytics-ops/ ~/.codex/skills/m5doc-analytics-ops/
```

重新打开 Codex 任务后可直接使用：

```text
使用 $m5doc-analytics-ops 查询本周文档 MCP 统计，并整理未处理 Feedback。
```

Skill 的 canonical 副本保存在仓库中；后续更新应先修改仓库版本，再同步到各工作站。
Ubuntu MCP 服务端本身不需要安装 Skill。

服务提供以下工具：

| MCP 工具 | 用途 |
| --- | --- |
| `get_daily_stats` | 某日或今天的统计、首批反馈与反馈分页元数据 |
| `get_weekly_stats` | 从周一开始的周统计、首批反馈与反馈分页元数据 |
| `get_stats` | 自定义日期范围趋势、来源与工具统计 |
| `list_feedback` | 分页搜索原始 Feedback，可按处理状态、分类、优先级、严重度、来源归属和噪声筛选 |
| `get_feedback` | 按 `feedback_id` 查看原文、当前处理结论和完整处理历史 |
| `update_feedback_status` | 更新为未处理、已处理或不处理，并记录结果、原因与处理人；这是写操作 |
| `get_sync_status` | 查看同步覆盖、最近结果和当前进度 |

其他支持 Streamable HTTP 的 MCP 客户端直接使用相同 URL，无需附加鉴权头。

`list_feedback` 使用 `page` 和 `page_size` 翻页（单页最多 100 条），返回的
`pagination.has_next` 和 `pagination.next_page` 会明确指出是否还有后续数据。旧客户端的
`limit` 参数仍可使用，并作为当前页的 `page_size`。日报默认附带前 20 条、周报默认附带前
50 条反馈；当 `feedback_pagination.has_next=true` 时，继续调用 `list_feedback` 即可取全。

## REST API

默认情况下 REST API 在局域网内直接访问。若设置 `AUTH_DISABLED=false`，浏览器将改用
HttpOnly 会话 Cookie；自动化程序可通过 `MCP_API_TOKEN` 使用 Bearer Token。
MCP 是否免鉴权仍由 `MCP_AUTH_DISABLED` 独立控制。

```bash
curl "http://<ubuntu-ip>:5088/api/stats/overview?start_date=2026-08-01&end_date=2026-08-07"

curl "http://<ubuntu-ip>:5088/api/feedback?source_origin=m5_official_chatbot&page=1&page_size=50"
```

主要接口：

- `GET /api/health/live`：进程存活
- `GET /api/health/ready`：SQLite 可用性与 TLS 配置状态
- `GET /api/stats/overview`：范围统计
- `GET /api/feedback`、`GET /api/feedback/{id}`：Feedback 列表与详情
- `PATCH /api/feedback/{id}/processing`：更新处理状态、结果、原因和处理人
- `GET /api/sync/status`：同步状态
- `POST /api/admin/sync`：手动触发指定日期范围同步

## IP 隐私

原始 IP 只存放在本机 `data/analytics.sqlite3`，API 默认返回掩码 IP。设置 `EXPOSE_FULL_IPS=true` 才会在页面和 API 返回完整 IP。官方 Chatbot 来源识别始终使用未掩码原始 IP。

地理位置默认关闭。设置 `IP_GEO_ENABLED=true` 后，服务会把待解析的公网 IP 发送到 `https://ipwho.is` 并缓存结果；组织不允许第三方 IP 查询时应保持关闭，页面仍会显示掩码 IP 和公网/私网范围。

## 本地验证

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -q
.venv/bin/ruff check src tests server.py
bash -n manage.sh
```

本地不连接火山时可使用下面的开发配置，只验证页面、REST 和 MCP 协议：

```bash
AUTH_DISABLED=true SYNC_ON_STARTUP=false \
  VOLCENGINE_ACCESS_KEY='' VOLCENGINE_SECRET_KEY='' \
  .venv/bin/python server.py
```

免鉴权部署必须通过防火墙或安全组限制在可信局域网内。公开 MCP 包含 `update_feedback_status` 写工具，能访问端口的 Agent 都可以修改 Feedback 处理状态。数据库包含原始用户问题与反馈，备份、日志导出和服务器权限应按内部敏感数据处理。
