# OpenLab Control 本机 API 试用说明

默认关闭本机 API。启用 `preflight_only` 后，可在同一台电脑上验证 SEQ、保存草稿、读取运行状态和实验数据。该模式不会执行 SEQ。另选 `approval_required` 时，本机操作员可以在 GUI 审核并启动一次运行，可能改变仪表输出。主程序启动仍会按本机仪表配置正常连接和轮询。

## 先用模拟环境验收

在仓库根目录使用已安装项目依赖的 Python 3.11+ 运行以下命令。测试在临时目录配置模拟仪表，启动随机回环端口，运行结束后关闭。无需先配置实机或令牌。

```powershell
$env:QT_QPA_PLATFORM = 'offscreen'
python -m unittest -v tests.test_local_api
Remove-Item Env:QT_QPA_PLATFORM
```

## 启用本机接口

按仓库 README 完成环境配置。在 `configs/general.toml` 末尾加入下表。如已有该表，修改已有值。下面使用每次启动生成的令牌。

```toml
[api.local]
mode = "preflight_only"
host = "127.0.0.1"
port = 18765
token_env = ""
token_file = ""
```

从项目根目录用 `python run.py` 启动。Windows 上会话文件保存在 `%LOCALAPPDATA%\OpenLab\local-api-<pid>.json`，正常退出时删除。已有目录的所有者或 ACL 不符合要求会阻止接口启动。也可以设置 `token_env = "OPENLAB_LOCAL_API_TOKEN"`，在启动前提供 32 到 256 个无空白的可打印 ASCII 字符，或通过独立的 `token_file` 指定密钥文件。不要把令牌放入项目配置、运行目录或脚本。

下例在只有一个会话文件时读取该实例的能力并预检一份 SEQ。多实例时按 PID 选取会话文件。示例不会启动测量。

```powershell
$files = @(Get-ChildItem "$env:LOCALAPPDATA\OpenLab\local-api-*.json")
if ($files.Count -ne 1) { throw "请按 OpenLab 进程 PID 选择会话文件" }
$session = Get-Content -LiteralPath $files[0].FullName -Raw | ConvertFrom-Json
$headers = @{ Authorization = "Bearer $($session.token)" }
$url = "http://127.0.0.1:$($session.port)/api/v1"
Invoke-RestMethod "$url/capabilities" -Headers $headers
$job = @{
    action = "preflight"
    name = "sample"
    sequence_text = "T Set Datafile create sample.dat`nT Measure`nT End Sequence`n"
}
Invoke-RestMethod "$url/jobs" -Method Post -ContentType "application/json" -Headers $headers -Body ($job | ConvertTo-Json)
```

预检成功不保证仪表就绪。`deferred_checks` 中的模块命令必须在本机启用模块后复核。未启用的模块扫描会被拒绝，因为无法从声明确认点数。

通过 API 提交的 `Set Datafile` 路径必须以 `.dat` 结尾，扩展名不区分大小写。可选的 `ttl_seconds` 必须是正整数，当前同步预检和保存草稿只检查这个字段的格式。若本地模块设置文件损坏，`GET /capabilities` 返回 `500 INVALID_SAVED_SETTINGS`，可根据 `error.details.module_id` 定位需要修复的 `settings.toml`。

## 保存草稿与重试

为本次保存生成一个键。如果请求超时，只重试最后一行，保留原键和请求内容。用 GUI 打开响应中的 `sequence_path`，检查模块配置、精度和待确认项目。

```powershell
$job.action = "stage"
$job.idempotency_key = [guid]::NewGuid().ToString()
Invoke-RestMethod "$url/jobs" -Method Post -ContentType "application/json" -Headers $headers -Body ($job | ConvertTo-Json)
```

- 保存草稿时可选用幂等键。键为 1 至 256 个不含空格的可打印 ASCII 字符，也可用 `Idempotency-Key` 请求头传入。两处同时提供时必须一致。省略键时每次都会创建新草稿。
- 同一键和相同请求会返回已保存的结果，即使原子序列文件已变化，也不会重新打包。换用同一键提交不同内容会得到 HTTP 409 和 `IDEMPOTENCY_KEY_CONFLICT`。需要重新保存时使用新键。
- 如果在登记键之后未能记录最终结果，重试会返回 HTTP 409 和 `STAGE_RESULT_UNKNOWN`。先按返回的 `job_id` 查询作业并核对草稿目录，避免重复生成。键摘要和对应结果保存在 SQLite 中，重启后仍有效，独立于最近 5,000 条审计记录的保留上限。
- 设置文件在登记键前校验格式和大小，校验失败可修改后沿用原键。保存时出现磁盘错误会返回 `500 STORAGE_ERROR`。已登记但无法确认发布结果的作业查询状态为 `result_unknown`。

## 提交给本机操作员审核

先在模拟环境使用。将 `[api.local]` 的 `mode` 改成 `"approval_required"`，重启 GUI，重新读取会话凭据。每个状态目录只能有一个审批实例。先在 GUI 启用所需模块并完成 Apply。涉及启停模块、改设置或需要人工恢复的作业将被拒绝。

将已预检的原始 JSON 的 `action` 改为 `"run"`，为本次运行分配新的 `Idempotency-Key` 请求头或 `idempotency_key` 字段，向 `POST /jobs` 提交。审批有效期 `ttl_seconds` 从提交算起，默认及上限均为 900 秒。批准后仍须在有效期内启动，运行中不会因审批过期而停止。

1. 响应 `202 awaiting_approval` 带有 `job_id` 和 Unix 秒数 `expires_at`。等待审批时不占用控制权，`run_instance_id` 为空。一次只接收一个尚未结束的运行请求。
2. 在本机对话框检查主 SEQ、所有子文件、模块设置和指纹。勾选确认后点击 **Approve and Run** 才能启动。关闭或点击 **Reject** 拒绝该请求。控制繁忙或启用模块存在未应用的编辑时会拒绝批准。HTTP 无权审批或控制仪表。
3. 通过 `GET /jobs/{job_id}` 查询状态。准备时取得控制权和 `run_instance_id`，重新核对配置、模块及子文件，再执行审核过的内存快照。派发记录提交失败不会启动。使用主窗口的 Stop 停止。运行目录创建后可按 `run_id` 查询数据。
4. 网络超时只重发完全相同的请求和键。重启审批实例后，派发前中断的作业为 `cancelled_on_restart`，已派发且缺少终态的作业为 `result_unknown`。后者重试返回 `409 COMMAND_RESULT_UNKNOWN`，须在现场核查仪表状态和数据，禁止换键自动重试。

## 查询和数据读取

| 路径，相对于 /api/v1 | 用途 |
| --- | --- |
| GET /status、GET /capabilities | 仪表、模块、采样状态和静态配置摘要 |
| GET /events?active_only=false&limit=100 | 进程内最近 500 条事件或变更，默认只列活动告警 |
| POST /jobs、GET /jobs/{job_id} | 预检、草稿、提交本机审批及查询作业 |
| GET /audit?limit=100 | SQLite WAL 保存最近 5,000 条作业记录，含预检失败 |
| GET /runs?limit=50、GET /runs/{run_id} | 运行目录与可下载文件，后续页传入 cursor |
| GET /runs/{run_id}/data/summary?file=sample.dat&tail=20 | DAT 表头、列名、已提交行数与最多 200 行末尾记录 |
| GET /runs/{run_id}/files/{rel_path} | DAT、events.dat 和 rawdata 的字节下载，支持单段 Range、If-Range 和 If-Match |

`GET /status` 的 `phase` 可能为 `idle`、`preparing`、`starting`、`running`、`paused` 或 `stopping`。GUI 的 Apply and Run 从准备到结束独占控制权。手动写入尚未完成时不能启动，在准备期间按 Stop 会等待当前调用结束并跳过后续步骤，已生效的设置不会回滚。准备失败的事件保留在事件历史中，不会写入下一次实验的 events.dat。

本机操作员每次启动时，引擎在后台检查当前 SEQ 和子序列，生成仅供本次运行使用的扫描计划。GUI 的 Apply and Run 会先完成这一步，再应用模块设置。预检失败或在校验扫描点时停止，不会执行后续 Apply 和移动目标。相同的子序列只读取一次，场扫描的两种候选极性路径预先校验，运行到该步时根据新鲜读数选取路径。HTTP 预检结果不能直接用于启动。

模块扫描默认仍向旧模块发送完整的点列表。模块声明 `omit_scan_points_on_execute = true` 后，逐点调用会去掉 `points_field` 指定的列表，保留当前点和其他参数，包括通道列表。此声明只适用于不依赖完整列表的模块。

本机 API 启用时会在写完每行后刷新文件，可能增加写盘开销。活动文件单次最多返回 1 MiB，收到 206 时按 X-Next-Offset 续传，代际变化返回 412。已关闭的文件按 64 KiB 流式传输。历史摘要按顺序扫描 CSV，以正确处理带换行的引号字段。进程重启后旧文件清单中的行数为 null，可通过摘要查询。代际只在本次进程内跟踪，重启后应重新下载。

## 本次范围

- 可选的 `[api]` 字段包括 `sequence_directories`、`inbox_directory`、`state_directory`、`max_body_bytes` 和固定为 false 的 `allow_external_seq_paths`。默认目录依次为 sequences 与 examples、sequences/inbox、.openlab_api。请求上限 1 MiB，最多 16 个子文件、8 层调用、10 万扫描点、20 万步。预检在 HTTP 工作线程检查 5 秒预算，无法强制中断单次阻塞的文件操作。
- 只在可信本机目录试用。Windows 对下载及子序列读取核对最终句柄，对会话凭据使用创建时私有 DACL。草稿和 SQLite 目录依赖本机文件系统权限，尚未完成所有并发路径替换攻击场景的验证。
- 未实现自动运行、通过 API 变更模块或暂停和恢复、远程审批、Relay 或 MCP。不要直接复制 RFC 中包含这些选项的完整 TOML。关闭时设为 `mode = "off"` 后重启。
- 配套 [OpenLab Skill](../skills/openlab-local/SKILL.md) 随源码提供，不会安装到用户全局目录。
