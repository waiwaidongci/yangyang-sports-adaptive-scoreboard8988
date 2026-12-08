# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 赛前版本影子评估

- `run-pre-event-shadow-evaluation`：入参 `event`、`scope`、`cutoff`、`editions`
  （必须包含当前活跃版本，共 2–3 个唯一版本号），可选 `risk_threshold_pct`（0–100，默认 25）
  与 `accept_risk`（布尔）。返回推荐版本、各版本综合排序与可播/失去画面的赛段，以及
  `deferred_evidence` 中截止后才到达、留待下一条评估的帧和反馈。同一 `event` 重跑回读原记录，
  响应里 `replayed` 为 `true`，不会新增记录。
- `read-pre-event-shadow-evaluation`：入参 `event`，只读回已落库的评估记录；不存在时返回 404。
- 影子评估属于业务读取，不使用 Idempotency-Key，其唯一性由赛事 `event` 在服务端保证。
- 帧入库动作 `ingest-scoreboard-frame` 支持可选 `received` 字段声明实际到达秒值，缺省取帧时间
  `at`；影子评估据此区分截止前证据与晚到更正。
