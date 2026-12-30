---
name: openlab-local
description: 通过 OpenLab Control 本机 HTTP API 或远程 Relay 站点查询仪表与模块能力、预检 SEQ、保存草稿、提交模块操作与运行、暂停/恢复/停止指定运行，或下载和分析受管 DAT。支持 preflight_only、approval_required 和 auto_run。
---

# OpenLab API 操作（本机与 Relay）

只连接用户指定的实例，不猜测地址或凭据。使用 Python 标准库 `http.client` 直连，禁止代理转发与重定向，请求头携带 `Authorization: Bearer <token>`，绝不在回复或日志中输出凭据。

- **本机实例**：默认基址 `http://127.0.0.1:18765/api/v1`（或 IPv6 `[::1]`）。**必须使用数字回环地址，不要用 `http://localhost`**（本机 API 校验 `Host` 头，用 `localhost` 会返回 `403 ORIGIN_FORBIDDEN`）。从配置的环境变量、独立文件或 `%LOCALAPPDATA%\OpenLab\local-api-<pid>.json` 读取令牌。
- **Relay 远程站点**：使用验证证书的 `HTTPSConnection` 与站点客户端令牌。可先调用 `GET https://<host>/api/v1/stations` 查看授权站点与在线状态，再以 `https://<host>/api/v1/stations/{station_id}` 作为基址沿用相同 REST 路径。审批由独立审批人完成，本 Skill 绝不读取或使用审批密钥。详见 [Relay 与 MCP](../../docs/RELAY_AND_MCP.md)。
- **可选 MCP 适配器**提供 13 个工具，包括 `openlab_get_run` 和 `openlab_get_audit`。通过 `python tools/openlab_mcp.py` 启动。审批和原始文件下载不在 MCP 内，下载分析 DAT 时优先直连 HTTP API。

先读 `GET /capabilities` 和 `GET /status`，核对模式、在线态、控制面板角色、单位、限值、模块版本、启用状态和告警。默认只做只读查询、预检或保存草稿。

- Relay 常见 `503` 与告警处理：`503 STATION_OFFLINE` 时停止写/控/实时查询，仅查询离线缓存的 `/status`、`/capabilities`、`/runs`、`/runs/{run_id}`、`/runs/{run_id}/data/summary` 和 `/runs/{run_id}/files/{rel_path}`；`503 CAPABILITIES_STALE` 说明站点模式或能力正在刷新，稍等重试 `GET /capabilities`；`503 SERVER_BUSY` 表示并发转发已满，退避重试（写操作必须沿用原幂等键）。若出现 `RELAY_CAPABILITIES_UNAVAILABLE` 告警，说明模块配置损坏或能力上传失败导致缓存能力可能过时，但 `/status` 心跳和远程 `stop` 仍可用。

## 编写与预检 SEQ

向 `POST /jobs` 发送 UTF-8 JSON（`Content-Type: application/json`），最小预检请求：

```json
{"action":"preflight","name":"sample","sequence_text":"T Set Datafile create sample.dat\nT Measure\nT End Sequence\n"}
```

- 未提供 `modules` 时保持当前启用模块集合；指定时按模块 ID 传入完整设置对象，建议附带 `module_versions`。仅在明确要求停用未指定模块时设置 `sync_disable_unspecified: true`。
- 主 SEQ 的 `Call Sequence` 从项目根目录解析，子调用从调用方目录解析；仅使用白名单目录内的相对 `.seq` 路径。`Set Datafile` 须放在新运行目录内且以 `.dat` 结尾。
- `End Sequence` 后只允许空行。运行目录顶层的 `configuration/`、`module_settings/`、`rawdata/` 及序列、日志文件名保留，嵌套路径如 `day1/rawdata/hall.dat` 可写可下载。
- 按已启用模块的 `settings_schema.fields` 填写设置。检查 `deferred_checks` 中的 `settings:<模块ID>` 或 `configure:<模块ID>`，注明尚待复核的设置、命令和限值。`request_only` 仅代表请求已下发。
- 预检后报告 `ordered_execution_plan`、`deferred_checks`、`scan_points`、`approval_fingerprint`、`warnings` 和 `expected_columns`。列名为 `null` 表示仍有模块待启用。`NO_ENABLED_MODULES` 表示 Measure 只写系统列。
- 用户要求保存草稿时，沿用原请求把 `action` 改为 `stage` 并生成新 UUID `idempotency_key`。核对前后指纹是否变化，交付 `sequence_path` 供本机 GUI 打开审阅。
- 网络超时重试必须保留原 `idempotency_key` 与完全相同的请求体；若返回 `STAGE_RESULT_UNKNOWN`，按响应 `error.details.job_id` 查询并核对草稿目录；若返回 `IDEMPOTENCY_KEY_CONFLICT`（该错误不返回 `job_id`），立即停止自动重试并核对原请求（仅在已知原 `job_id` 时查询），禁止换键盲重发。

## 提交运行与模块写入

独立审批人可用 `approve` 权限访问 Relay 的 `GET /jobs/{job_id}/review`，核对待审批作业的脱敏预览和指纹（预览超过请求体上限时返回 `413 REVIEW_TOO_LARGE`，须切回本机审阅，不做截断）。禁止代审批。

仅在用户明确要求且 `GET /capabilities` 显示 `approval_required` 或 `auto_run` 时执行。将已预检的请求改为 `action: "run"`，或调用独立端点 `POST /modules/{id}/enable`、`/disable`、`/settings`（可带 `module_version`；启用不自动 Apply；`/settings` 需针对已启用模块传完整 `settings` 对象）。

每次新操作使用新 UUID 幂等键，可选 `ttl_seconds`（1–900 整数；Relay 会扣除排队耗时）。向用户报告 `job_id`、指纹和截止时间：

- **`approval_required`**（默认 `approval_ttl_seconds = 900`）：返回 `202 awaiting_approval` 后提示操作员核对 SEQ、计划、指纹及可能被覆盖的 GUI 编辑，禁止代审批。本机通道提交的作业**只能由本机 GUI 审批**；Relay 通道提交的作业除本机 GUI 外，仅在站点配置了独立 `approval_secret_*` 时才支持由独立审批端签名批准。
- **`auto_run`**（默认 `job_ttl_seconds = 300`）：无须 GUI 即可直接操作硬件，返回 `202 preparing`（含 `run_instance_id`）。若返回 `409 GUI_UNAPPLIED_EDITS`，说明用户在 GUI 改动了或导入了未应用设置，报告 `error.details.modules` 并等待操作员处理。

通过 `GET /jobs/{job_id}` 跟踪执行。超时只允许用原键原请求重试；出错时如实报告 `completed_steps`、`failed_step`、`mutated_modules` 和 `unknown_state_modules`（硬件变更不回滚）。遇到 `COMMAND_RESULT_UNKNOWN`、`MANUAL_RECOVERY_REQUIRED` 或 `MODULE_SETTINGS_SAVE_FAILED` 时立即停止自动重试并提示现场核查。

## 暂停、恢复与停止

仅在用户明确要求且模式为 `approval_required` 或 `auto_run` 时操作。先核对 `GET /status` 的 `run_instance_id` 及对应 `job_id`，向 `POST /control` 发送 `action`、`run_instance_id`、可选 `job_id`、新 UUID `idempotency_key` 和 `ttl_seconds`（1–900）。

- `pause` 仅限 `running`（冻结调度与判稳计时，模块输出仍保持）；
- `resume` 仅限 `auto_run` 且处于 `paused`（`approval_required` 返回 `403`，须在本机 GUI 恢复）；
- `stop` 允许 `preparing`、`starting`、`running`、`paused`（不向系统仪表发 `Set`/`Hold`）。

核实返回阶段与后续状态，禁止更换新 `run_instance_id` 自动重试。

## 获取与分析数据

先调 `GET /runs`（支持 `limit` / `cursor`）获取 `run_id` 和文件列表，再查 `GET /runs/{run_id}/data/summary?file=sample.dat&tail=20`（`tail <= 200`）快速确认表头、列名、单位、时间基准与最近行数；该端点同样支持 `If-Match` / `If-Range`（代际变化返 `412`）。`run_id` 和文件路径分段 URL 编码。

完整数据用 `GET /runs/{run_id}/files/{rel_path}`：固定首次响应的 `ETag` 与 `X-Committed-Bytes`，收到 `206` 时按 `X-Next-Offset` 携带 `Range: bytes=<offset>-` 与 `If-Range: <etag>` 续传，读满首次承诺字节数即止；遇到 `412` 丢弃旧代拼接数据并从头拉取。

- **本机通道**：事件与原始采样分别位于 `events.dat` 与 `rawdata/*.rawdata`。
- **Relay 通道**：事件、序列与模块摘要为脱敏衍生文件 `events.sanitized.dat`、`sequence.sanitized.seq`、`module_settings.summary.json`（`Remark`、VISA 地址与本机路径均已脱敏；`rawdata/` 仅在站点开启 `upload_rawdata = true` 时同步）。

分析结论须注明站点（Relay 时）、`run_id`、文件名、代际、有效样本数与缺失数据。
