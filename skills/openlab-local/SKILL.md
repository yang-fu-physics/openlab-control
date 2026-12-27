---
name: openlab-local
description: 在 OpenLab Control 本机 API 上查询仪表与模块能力、预检 SEQ、保存供人工审核的草稿包，或下载和分析受管 DAT。支持 preflight_only 模式和需本机审核的 approval_required 模式。
---

# OpenLab 本机操作

只用用户指定的本机实例。默认地址为 `http://127.0.0.1:18765/api/v1`。使用 Python 标准库 `http.client.HTTPConnection` 直连，不转发代理或重定向。请求携带 `Authorization: Bearer <token>`。从配置指定的环境变量、独立文件或当前实例的私有会话文件读取令牌，不要输出凭据。

先读 `GET /capabilities` 和 `GET /status`，核对控制面板角色、单位、限值、版本、启用状态和告警。默认只做预检、保存草稿或查询数据。API 禁止直接启动、审批、写模块或控制仪表。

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

## 提交本机审批

仅在用户明确要求提交运行且能力报告显示 `approval_required` 时，将已预检的请求改为 `action: "run"`，使用新的 UUID 作为幂等键。需要启停模块或更改设置时，请操作员先在 GUI 完成，再重新预检。报告 `job_id`、指纹、截止时间与状态。收到 `202 awaiting_approval` 后等待本机操作员决定，禁止代点审批。按 `GET /jobs/{job_id}` 查询结果。网络超时只用原请求原键重试。遇到 `result_unknown` 或 `COMMAND_RESULT_UNKNOWN` 时停止并提示人工核实仪表状态。

## 分析数据

用 `GET /runs` 找到 run_id 和相对路径，再查询 `GET /runs/{run_id}/data/summary?file=sample.dat&tail=20`。从返回的 columns 和 header_lines 识别单位与时间基准。文件名和 run_id 分段 URL 编码。

完整数据用 `GET /runs/{run_id}/files/{rel_path}`。固定首次响应的 ETag 和 X-Committed-Bytes。收到 206 时从 X-Next-Offset 继续，设置 Range 和 If-Range，读取到首次承诺的字节数即结束。遇到 412 丢弃已拼接的旧代数据，重新获取快照。events.dat 和 rawdata 使用文件端点。分析时注明 Run、文件、代际、有效样本数与缺失数据。
