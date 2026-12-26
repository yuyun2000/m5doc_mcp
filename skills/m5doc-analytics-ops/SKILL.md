---
name: m5doc-analytics-ops
description: 查询和处理 M5Stack 文档 MCP 日志分析服务中的访问统计、来源分布、客户端类型、同步状态和原始 Feedback。用于生成文档 MCP 日报/周报、分析趋势与 M5 官方智能客服或第三方来源、筛选未处理反馈、查看反馈原文与处理历史，以及通过 update_feedback_status 标记未处理、已处理或不处理并记录结果、原因和处理人。
---

# M5Doc Analytics Ops

使用已注册的 `m5doc-analytics` MCP 服务查询文档 MCP 运行情况，并闭环处理
Feedback。默认使用中文给出结论，日期使用 `YYYY-MM-DD`。

## 前置检查

1. 确认当前 Agent 能看到以下 MCP 工具：
   `get_daily_stats`、`get_weekly_stats`、`get_stats`、`list_feedback`、
   `get_feedback`、`update_feedback_status`、`get_sync_status`。
2. 工具名可能带客户端生成的服务器前缀；按末尾语义名称匹配。
3. 工具不可见时停止业务查询，说明 `m5doc-analytics` 尚未注册或连接失败；
   不得编造统计或处理结果。
4. 需要核对参数和返回字段时，读取
   [references/tool-contract.md](references/tool-contract.md)。

Codex 注册示例：

```bash
codex mcp add m5doc-analytics --url http://<server-ip>:5088/mcp/
codex mcp get m5doc-analytics
```

## 工具路由

| 任务 | 工具 |
| --- | --- |
| 今天或指定某日统计 | `get_daily_stats` |
| 本周或指定周统计 | `get_weekly_stats` |
| 任意日期范围趋势与来源统计 | `get_stats` |
| 筛选、搜索、分页列出 Feedback | `list_feedback` |
| 查看一条 Feedback 原文、当前结论和历史 | `get_feedback` |
| 更新人工处理状态 | `update_feedback_status` |
| 判断数据是否同步到最新 | `get_sync_status` |

## 查询统计

1. 用户询问“今天”“本周”“最新”或实时情况时，先调用
   `get_sync_status`，确认 `tls_configured=true`、无失败任务，并检查覆盖日期。
2. 日报调用 `get_daily_stats`；周报调用 `get_weekly_stats`；自定义范围调用
   `get_stats`。不要用多次日报相加替代范围统计。
3. 分开报告 `priority` 与 `severity`，不得合并成一个优先级。
4. 直接使用服务返回的 `source_origin`：
   `m5_official_chatbot` 为 M5 官方智能客服 Chatbot，`third_party` 为第三方。
   不要根据掩码 IP 重新判断来源。
5. 报告 Feedback 时同时给出 `feedback_processing` 或
   `feedback_filters.processing_status` 中的未处理、已处理、不处理数量。
6. 若同步落后或最近任务失败，明确标注统计可能不完整，不把结果表述成最终值。

## 查询 Feedback

1. 默认调用 `list_feedback` 时保持 `include_noise=false`。
2. 用户要处理积压时优先筛选 `processing_status="pending"`。
3. 需要官方客服或第三方范围时使用 `source_origin` 参数，不做本地猜测。
4. 检查 `pagination.has_next`；只有用户要求完整列表、全量盘点或批处理时才继续
   按 `next_page` 翻页。不要把首批 20/50 条当作全量。
5. 在判断一条反馈如何处理前调用 `get_feedback`，至少核对：
   `original_question`、`feedback_reason`、`expected_information`、`product`、
   `priority`、`severity`、`processing_status` 和 `processing_history`。
6. `review_status` 是上游日志审核字段；人工闭环只看
   `processing_status`，两者不得混用。
7. 原始问题、Feedback 和用户 Agent 信息可能包含敏感内容；只在当前任务必要范围内
   展示，不发送到其他服务。

## 更新处理状态

把 `update_feedback_status` 视为写操作。仅在用户明确要求修改，或当前任务明确授权
处理 Feedback 时调用。仅查询、汇总、分析或建议不构成修改授权。

执行以下规则：

- `pending`（未处理）：用于新反馈或重新打开；可在 `reason` 写重开原因，`result`
  会被服务清空。
- `resolved`（已处理）：必须填写具体 `result`，说明实际完成了什么；不要仅写
  “已处理”“已解决”。`reason` 可记录根因或处理依据。
- `ignored`（不处理）：必须填写具体 `reason`，说明重复、无关、不可复现、转交等
  原因；不要用空泛结论。
- `operator` 填当前 Agent、团队或用户指定处理人。

更新顺序：

1. 用 `get_feedback` 取得准确 `feedback_id` 和当前状态。
2. 根据实际证据选择状态并组织结果/原因。
3. 调用 `update_feedback_status`。
4. 检查 `updated=true`；失败时原样报告 `error`，不要声称已更新。
5. 再调用 `get_feedback`，确认当前状态和最新 `processing_history` 与本次操作一致。

不得仅因高优先级、高严重度、存在答案草稿或 Agent 自己认为可解决，就标记为
`resolved`。批量更新前必须明确范围、共同依据和目标状态；逐条保留可审计的结果或
原因。

## 输出要求

统计报告按以下顺序组织：

1. 日期范围与同步完整性。
2. 请求量、工具调用、知识检索、独立客户端和 Feedback 总量。
3. M5 官方智能客服与第三方来源对比。
4. Feedback 处理状态分布和最需要关注的未处理项。
5. 已执行的处理状态变更及失败项。

所有数量都引用工具返回值。缺失字段写“未提供”，不要推断原始问题、处理结果、
处理人或解决原因。
