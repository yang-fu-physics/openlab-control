---
name: openlab-local
description: 在 OpenLab Control 本机 API 上查询仪表与模块能力、预检 SEQ、保存草稿、提交模块操作和运行、暂停、恢复或停止指定运行，或下载和分析受管 DAT。支持 preflight_only、approval_required 和 auto_run。
---

# OpenLab 本机操作

只用用户指定的实例。本机默认地址为 `http://127.0.0.1:18765/api/v1`。使用 Python 标准库 `http.client.HTTPConnection` 直连，不转发代理或重定向。请求携带 `Authorization: Bearer <token>`。从配置指定的环境变量、独立文件或当前实例的私有会话文件读取令牌，不要输出凭据。

用户指定 Relay 时，使用 `https://<host>/api/v1/stations/{station_id}` 作为基址，使用验证证书的 `HTTPSConnection` 和该站点的客户端令牌，沿用相同的 HTTP 接口。离线时仅查询缓存和同步数据。审批由独立审批人完成，不读取审批密钥。详见 [Relay 与 MCP](../../docs/RELAY_AND_MCP.md)。

先读 `GET /capabilities` 和 `GET /status`，核对模式、控制面板角色、单位、限值、版本、启用状态和告警。默认只做预检、保存草稿或查询数据。

## 编写 SEQ

向 `POST /jobs` 发送 UTF-8 JSON，Content-Type 为 `application/json`。最小预检请求如下。

```json
{"action":"preflight","name":"sample","sequence_text":"T Set Datafile create sample.dat\nT Measure\nT End Sequence\n"}
```

- 未提供 `modules` 时保持当前模块集合。指定时按模块 ID 传入完整设置对象，建议同时给出 `module_versions`。只有明确要求停用未指定模块时才设置 `sync_disable_unspecified`。
- 主 SEQ 的 Call Sequence 从项目根目录解析，子调用从调用方目录解析。只使用白名单内相对路径。数据文件放在新运行目录内，使用 `.dat` 扩展名。
- 报告 `ordered_execution_plan`、`deferred_checks`、`scan_points` 和 `approval_fingerprint`。说明有待启用后检查的命令。request_only 只说明请求已提交，不能推断实际设置。
- 用户要求保存时，沿用请求内容把 action 改为 `stage`。比较两次指纹，变化时说明配置、模块或文件已变，重新审阅。交付 `sequence_path` 供本机 GUI 打开。运行由操作员决定。
- 每次独立保存使用新的 UUID 作为 `idempotency_key`。网络超时重试时保留原键及请求内容。若返回 `STAGE_RESULT_UNKNOWN`，按 `job_id` 查询并核对草稿目录。遇到键冲突或结果未知时停止自动重试，不要换键重发。

## 提交运行和模块写入

仅在用户明确要求且能力报告显示 `approval_required` 或 `auto_run` 时提交。将已预检的请求改为 `action: "run"`，报告停用、启用、Apply 顺序及待复核项。未启用模块的扫描暂按一次迭代计数。独立操作使用 `POST /modules/{id}/enable`、`/disable`、`/settings`，可带 `module_version`。启用不会自动 Apply，设置请求须针对已启用模块并带完整 `settings` 对象。

每次提交使用新 UUID 幂等键，可给出 1 至 900 秒的整数 `ttl_seconds`。报告 `job_id`、指纹和截止时间。

- `approval_required` 使用 `[api]` 的 `approval_ttl_seconds`（默认 900）。收到 `202 awaiting_approval` 后提示操作员确认可能丢失的 GUI 编辑，禁止代点审批。
- `auto_run` 使用 `job_ttl_seconds`（默认 300）。无需 GUI，提交即可操作硬件。`202 preparing` 已含 `run_instance_id`。遇到 `409 GUI_UNAPPLIED_EDITS` 时报告 `error.details.modules`，等待操作员处理。

按 `GET /jobs/{job_id}` 查询。网络超时仅用原键原请求重试。出错时报告已完成步骤、失败步骤和受影响模块，硬件变更不会回滚。结果未知、需人工恢复或硬件已应用但保存失败时停止并提示现场核查。

## 暂停、恢复与停止

仅在用户明确要求且模式为 `approval_required` 或 `auto_run` 时操作。核对 `GET /status` 的 `run_instance_id` 和可用的 `job_id`。向 `POST /control` 发送这两个标识（无作业时省略 `job_id`）、新幂等键、1 至 900 的整数 `ttl_seconds` 和 `action`。仅 running 可 `pause`，准备、启动、运行或暂停时可 `stop`。暂停仍保持模块输出。仅 `auto_run` 在 paused 时允许 `resume`，审批模式须在 GUI 恢复。核实返回阶段和后续状态，禁止以新运行标识自动重试。

## 分析数据

用 `GET /runs` 找到 run_id 和相对路径，再查询 `GET /runs/{run_id}/data/summary?file=sample.dat&tail=20`。从返回的 columns 和 header_lines 识别单位与时间基准。文件名和 run_id 分段 URL 编码。

完整数据用 `GET /runs/{run_id}/files/{rel_path}`。固定首次响应的 ETag 和 X-Committed-Bytes。收到 206 时从 X-Next-Offset 继续，设置 Range 和 If-Range，读取到首次承诺的字节数即结束。遇到 412 丢弃已拼接的旧代数据，重新获取快照。events.dat 和 rawdata 使用文件端点。分析时注明 Run、文件、代际、有效样本数与缺失数据。
