# M5Doc Analytics MCP 工具契约

服务名建议注册为 `m5doc-analytics`，Streamable HTTP 地址为
`http://<server-ip>:5088/mcp/`。服务默认免鉴权，具体网络访问范围由部署环境控制。

## 只读工具

### `get_sync_status`

无参数。返回：

- `tls_configured`：火山 TLS 凭据是否配置。
- `active`：当前同步任务及日期；无任务时为 `null`。
- `latest_run`：最近同步结果、抓取数、入库数、Feedback 数和错误。
- `coverage`：已完成历史日的起止日期与天数。
- `stored_logs`、`stored_feedback`：当前库存数量。

### `get_daily_stats`

参数：`day` 可选，格式 `YYYY-MM-DD`；省略表示服务端当天。

返回单日统计、趋势、来源、工具、客户端、Feedback 前 20 条、
`feedback_pagination` 和 `feedback_filters`。若
`feedback_pagination.has_next=true`，使用 `list_feedback` 继续取数。

### `get_weekly_stats`

参数：`week_start` 可选，必须为周一且格式 `YYYY-MM-DD`；省略表示本周周一。

返回该周统计、`week_label`、`calendar_week`、Feedback 前 50 条及分页信息。

### `get_stats`

必填参数：

- `start_date`
- `end_date`

返回范围汇总、逐日趋势、工具、客户端、状态码、IP 来源、来源归属、Feedback
分类和 `feedback_processing`。起止日期均包含在范围内。

### `list_feedback`

可选筛选参数：

| 参数 | 值 |
| --- | --- |
| `start_date`、`end_date` | `YYYY-MM-DD` |
| `query` | 搜索问题、反馈原因、期望内容、产品、处理结果和原因 |
| `category` | 上游分类原值 |
| `priority` | 上游优先级原值 |
| `severity` | 上游严重度原值 |
| `source_origin` | `m5_official_chatbot` 或 `third_party` |
| `processing_status` | `pending`、`resolved` 或 `ignored` |
| `include_noise` | 默认 `false` |
| `page` | 从 1 开始 |
| `page_size` | 1 到 100，默认 50 |
| `limit` | 旧客户端兼容参数，存在时覆盖 `page_size` |

始终检查 `pagination.total`、`has_next` 和 `next_page`。

### `get_feedback`

参数：`feedback_id`。

成功返回 `found=true` 和 `item`；不存在返回 `found=false`。`item` 包含原文、上游
元数据、当前 `processing_*` 字段和倒序的 `processing_history`。

## 写工具

### `update_feedback_status`

参数：

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `feedback_id` | 是 | 必须来自列表或详情查询 |
| `status` | 是 | `pending`、`resolved`、`ignored` |
| `result` | resolved 时 | 具体完成内容；pending 时会被清空 |
| `reason` | ignored 时 | 不处理原因；pending 时可写重开原因 |
| `operator` | 否 | Agent、团队或处理人，默认 `MCP Agent` |

成功返回：

```json
{
  "updated": true,
  "item": {
    "feedback_id": "...",
    "processing_status": "resolved",
    "processing_status_label": "已处理",
    "processing_result": "已补充缺失章节并发布",
    "processing_reason": "原文档缺少接口说明",
    "processing_updated_by": "文档组",
    "processing_updated_at": "...",
    "processing_history": []
  }
}
```

失败返回 `updated=false` 和 `error`。不得把失败响应解释成状态已经更新。

## 字段边界

- `priority` 和 `severity` 是两个独立上游字段。
- `review_status` 和 `manual_review` 来自原始日志，不表示人工处理闭环。
- `processing_status` 及相关字段由本分析系统维护，日志重同步不会覆盖。
- `source_origin` 已由服务按原始 IP 判定；API 是否显示完整 IP 不影响归属。
- Feedback 原文和处理内容均可能敏感，不应复制到任务范围以外的位置。
