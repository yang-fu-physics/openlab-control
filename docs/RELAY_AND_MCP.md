# Relay 与可选 MCP 适配器

两个工具只需 Python 3.11+ 标准库，均独立于 OpenLab 进程。先用模拟仪表验证。站点主动连接 Relay，无需开放本机 API 的端口。

## 启动 Relay

在专用目录保存 `relay.toml`（也支持同结构 JSON）。路径相对于配置文件。示例监听回环地址，供本机测试或同机 HTTPS 反向代理使用。

```toml
host = "127.0.0.1"
port = 8443
storage_dir = "relay-data"
offline_threshold_seconds = 30
command_timeout_seconds = 30
# 直接提供 HTTPS 时配置以下两项，并将 host 设为对外服务的地址
# tls_cert = "fullchain.pem"
# tls_key = "private.key"

[agent_tokens.lab_1]
token_env = "LAB1_AGENT"

[[client_tokens]]
name = "operator"
stations = ["lab_1"]
scopes = ["read", "preflight", "stage", "write", "control"]
token_env = "LAB1_OPERATOR"

[[client_tokens]]
name = "reviewer"
stations = ["lab_1"]
scopes = ["approve"]
token_file = "reviewer.token"
```

用 `python -c "import secrets; print(secrets.token_urlsafe(32))"` 分别生成独立凭据，安全分发给相应进程。令牌限 32–256 个无空白可打印 ASCII 字符。每项选用 `token_env` 或 `token_file`。保护配置、令牌文件和存储目录，仅允许运行 Relay 的账户写入。启动命令为 `python tools/relay_server.py --config relay.toml`。每个存储目录只运行一个实例。

未配置 TLS 时，Relay 仅允许监听 `127.0.0.1`、`::1` 或 `localhost`。跨主机使用受信任证书和 TLS 1.2+。反代保留 `/agent/v1/` 和 `/api/v1/` 路径、Authorization、Range 和 X-File-* 等请求头，转发明确的 Content-Length，禁用缓存和重定向，超时设为大于 30 秒。默认请求上限为 1 MiB。

## 连接站点

在站点的 `configs/general.toml` 配置下表并重启。将 `OPENLAB_RELAY_TOKEN` 设为对应的 agent 令牌。站点 ID 必须匹配 `[a-z][a-z0-9_-]{0,63}`。仅在同机测试时可使用 `http://127.0.0.1:8443`。

```toml
[api.relay]
mode = "approval_required"
endpoint = "https://relay.example.org"
station_id = "lab_1"
token_env = "OPENLAB_RELAY_TOKEN"
approval_secret_env = "LAB1_APPROVAL_SECRET"
upload_rawdata = false
upload_raw_module_settings = false
```

模式独立于 `[api.local]`，默认 `off`。建议先用 `preflight_only`。在 `auto_run` 下，具备写权限的调用方可以直接操作仪表。原始数据和原始模块设置默认不上传。站点出站前统一清空状态文件的 `*.Message` 列（历史运行即便修改过状态文件名也会按文件头识别），全通道脱敏 SEQ `Remark` 原文（覆盖 `sequence.sanitized.seq`、事件、`events.sanitized.dat`、运行进度及宽表 DAT `SequenceStep`）、系统与测量仪表 VISA 地址、带引号路径及模块命令选项/显示文本，并生成模块设置摘要 `module_settings.summary.json`。

## 远程 HTTP

请求携带 `Authorization: Bearer <client-token>`。通过 `GET /api/v1/stations` 查看可访问站点，`stations = ["*"]` 授权所有站点。将[本机 API](LOCAL_API.md) 的基址换为 `https://relay.example.org/api/v1/stations/lab_1`。各权限独立授予。

| 权限 | 操作 |
| --- | --- |
| read | 站点列表、状态、能力、事件、审计、作业查询、运行和文件 |
| preflight / stage | 分别允许 POST /jobs 的预检和保存草稿 |
| write | 提交运行、启停模块和写入设置 |
| control | 暂停、恢复和停止指定运行 |
| approve | GET /jobs/{job_id}/review，转发独立签名的批准或拒绝 |

模块设置损坏或能力上传失败会触发 `RELAY_CAPABILITIES_UNAVAILABLE` 警告，状态心跳和远程停止仍可用。此时缓存的能力可能过时。每轮同步优先处理活动运行和最新 20 次运行，再补传最多 20 次较早的运行，失败项会重试。

预检沿用[本机规则](LOCAL_API.md)，包括已启用模块的可选 `settings_schema`、`warnings`、`expected_columns` 和仅在运行目录顶层生效的保留目录限制。

心跳超时后 `/status` 返回最后状态和 `online: false`。状态和能力缓存在内存中。在线站点的能力摘要变化后，`/capabilities` 在新快照到达前返回 `503 CAPABILITIES_STALE`。离线时仍可查看最后的快照。并发转发到站点的请求超过服务端配额时快速返回 `503 SERVER_BUSY`（保留心跳与指令回传余量）；其余实时请求离线返回 `503 STATION_OFFLINE`，不会等待重连后补发。提交运行、模块写入与控制指令均会扣除在 Relay 的排队时长计入 `ttl_seconds`。

同步文件和删除记录保存在磁盘及 `relay.sqlite`，离线仍可查询 `/runs`、DAT 摘要及按代际续传文件。Relay 按代际分文件存储并在提交 SQLite 后再清理旧代；首次访问旧版存储中的文件时，会按数据库中的代际为磁盘文件名添加 `.g<generation>` 后缀，API 路径保持不变。站点重启后，客户端先发首个分块探测已提交偏移，对未变化的已封口历史文件随后以 0 字节终态确认复用原代际与 ETag，避免重传剩余分块；投影内容缩短或变化时自动升代同步。

尚未上传完毕的文件每次最多下载 1 MiB。收到 `206` 和 `X-Next-Offset` 时，用该偏移量设置 `Range: bytes=<offset>-`，并将原 ETag 作为 `If-Range` 续传。下载或 DAT 摘要返回 412 时，重新读取新一代文件。

收到 504 或连接中断时，操作可能已派发。核对作业，仅用原请求和原幂等键重试。遇到 `409 COMMAND_RESULT_UNKNOWN` 时停止自动重试，现场核实。

## 独立审批

使用仅有 `approve` 权限的令牌请求 `GET /jobs/{job_id}/review`，无需 `read`。只可查看本站仍待审批的 Relay 作业。响应包含指纹、到期时间、计划、待检查项、警告和 `previews` 中的脱敏主序列、子序列及模块设置摘要。序列作业还包含 `expected_columns` 和 `scan_points`。设置默认仅展示声明为非敏感的字段，开启原始设置上传后审批预览仍隐藏已标记的敏感值。未知作业返回 404，已处理或过期返回 409，预览超过请求体上限返回 `413 REVIEW_TOO_LARGE`（需在本机审阅）。普通作业查询和状态查询仍需 `read`。

仅站点和独立审批程序持有相同的 `LAB1_APPROVAL_SECRET`，与所有令牌分开生成。Relay 和 MCP 均不持有此密钥。审批人核对目标站点、作业、完整 SEQ、执行计划和指纹后，由独立程序使用已审阅的 `awaiting_approval` 响应 `job` 生成签名。保持时间戳原始数值类型和精度，每次使用新 nonce。

```python
import hmac, json, os, secrets

station_id, decision = "lab_1", "approve"  # 或 "reject"
fields = [station_id, job["job_id"], decision, job["approval_fingerprint"],
          secrets.token_hex(16), job["expires_at"]]
data = json.dumps(fields, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
signature = hmac.digest(os.environ["LAB1_APPROVAL_SECRET"].encode("ascii"), data, "sha256").hex()
body = dict(zip(("station_id", "job_id", "decision", "approval_fingerprint", "nonce", "expires_at"), fields))
body["signature"] = signature
```

在截止时间前用审批客户端令牌将 `body` 作为 JSON 发往站点基址的 `POST /jobs/{job_id}/{decision}`。站点校验签名、指纹、时限和 nonce。本机 HTTP 不提供审批端点。

## MCP stdio

适配器的 HTTP 地址只接受数字回环地址 `127.0.0.1` 或 `[::1]`，不接受 `http://localhost`。其他地址须使用 HTTPS。

让 MCP 客户端以 `python tools/openlab_mcp.py` 启动子进程，通过进程环境设置 `OPENLAB_API_URL`、`OPENLAB_API_TOKEN` 和可选的 `OPENLAB_API_TIMEOUT`（秒，默认 35）。仅传入该客户端所需权限的令牌，不传审批密钥、审批令牌或 agent 凭据。也可指定参数。

```text
python tools/openlab_mcp.py --url http://127.0.0.1:18765/api/v1 --token-env OPENLAB_LOCAL_API_TOKEN
python tools/openlab_mcp.py --url https://relay.example.org/api/v1/stations/lab_1 --token-file operator.token --timeout 35
```

每行一条 UTF-8 JSON-RPC 消息（自动忽略空行，兼容显式 `"params": null` 和 `"arguments": null`）。13 个工具覆盖状态、能力、事件、审计（`openlab_get_audit`，可选 `limit` 为 1–500）、运行列表、运行详情（`openlab_get_run`，传 `run_id`）、DAT 摘要（最多 200 行）、预检、保存、运行、作业查询、模块写入及控制。无审批和原始文件下载工具。适配器拒绝重定向及超过 2 MiB 的响应。
