# OpenLab Control 本机 API 试用说明

本机 API 默认为 `off`。`preflight_only` 支持验证 SEQ、保存草稿、读取运行状态和实验数据。`approval_required` 增加由本机 GUI 逐次批准的运行和模块写入。`auto_run` 允许持令牌的客户端直接执行这些写入，可在无 GUI 的运行时使用。两种写入模式都可能改变仪表输出。主程序启动仍会按本机仪表配置正常连接和轮询。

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
[api]
job_ttl_seconds = 300
approval_ttl_seconds = 900

[api.local]
mode = "preflight_only"
host = "127.0.0.1"
port = 18765
token_env = ""
token_file = ""
```

从项目根目录用 `python run.py` 启动。本机接口仅接受与监听地址一致的数字回环 `Host` 头（`127.0.0.1:<port>` 或 `[::1]:<port>`，不接受 `localhost`），并拒绝带 `Origin` 或 `Sec-Fetch-Site: cross-site` 的请求。Windows 上会话文件保存在 `%LOCALAPPDATA%\OpenLab\local-api-<pid>.json`，正常退出时删除。已有目录的所有者或 ACL 不符合要求会阻止接口启动。也可以设置 `token_env = "OPENLAB_LOCAL_API_TOKEN"`，在启动前提供 32 到 256 个无空白的可打印 ASCII 字符，或通过独立的 `token_file` 指定密钥文件。不要把令牌放入项目配置、运行目录或脚本。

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

预检成功不保证仪表就绪。查看 `deferred_checks` 中待复核的模块配置、命令、扫描和软件限值。尚未启用的模块扫描暂按一次迭代计数，启用后才会核实参数、总点数和步数。

`End Sequence` 后只允许空行。预检报告的 `expected_columns` 给出预计 DAT 列名，尚有模块待启用时为 `null`。若有效的 `Measure` 没有启用的测量模块，`warnings` 会列出 `NO_ENABLED_MODULES`，运行仍写入系统列。

模块启用后，`GET /capabilities` 可返回后端声明的 `settings_schema.fields`。字段按 `name` 和 `type`（`float`、`int`、`bool`、`string`、`choice`）校验，可声明必填、上下界、选项、默认值、单位、标签、说明与敏感标记。提交时已加载 schema 的序列或独立设置写入遇到未知字段、类型或范围错误会同步返回 `422 INVALID_MODULE_SETTINGS`；对首次启用才加载 schema 的模块，运行受理后（先返回 `202`）会在所有 `enable` 完成后、任意 `Apply` 和写入 `settings.toml` 前补做校验，失败时通过 `GET /jobs/{job_id}` 返回 `failed` 及错误码 `INVALID_MODULE_SETTINGS`。无声明时，待应用的设置在 `deferred_checks` 中标为 `settings:<模块ID>`，已有 `configure:<模块ID>` 时不重复标记。

`Set Datafile` 仅可写入当次运行目录内的相对 `.dat` 路径，禁止 Custom folder 和顶层序列、事件及仪表状态文件名。写入和下载都只在顶层保留 `configuration/`、`module_settings/` 和 `rawdata/`，例如 `day1/rawdata/hall.dat` 可写可下载。顶层 `rawdata/*.rawdata` 只供下载。

可选的 `ttl_seconds` 必须是正整数，当前同步预检和保存草稿只检查这个字段的格式。若本地模块设置文件损坏或包含不支持的 TOML 值（如日期或 `NaN`/`Inf`），`GET /capabilities` 返回 `500 INVALID_SAVED_SETTINGS`，可根据 `error.details.module_id` 定位需要修复的 `settings.toml`。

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

## 提交运行

先在模拟环境使用。将 `[api.local]` 的 `mode` 改成所需的写入模式，重启并重新读取会话凭据。每个状态目录只能有一个写入实例。如模块状态未知或故障后仍占用资源，先在现场处理 `409 MANUAL_RECOVERY_REQUIRED`。

将已预检的原始 JSON 的 `action` 改为 `"run"`，为本次运行分配新的 `Idempotency-Key` 请求头或 `idempotency_key` 字段，向 `POST /jobs` 提交。运行和独立模块写入的默认有效期由 `[api]` 配置。`auto_run` 使用 `job_ttl_seconds`（默认 300），`approval_required` 使用 `approval_ttl_seconds`（默认 900），均须为 1 至 900 的整数。请求可用 `ttl_seconds` 覆盖，最多 900 秒。从提交算起，须在期限内启动，运行中不会因过期而停止。

### 本机审批（approval_required）

1. 响应 `202 awaiting_approval` 带有 `job_id` 和 Unix 秒数 `expires_at`。等待审批时不占用控制权，`run_instance_id` 为空。运行和独立模块写入共用一个审批名额。
2. 在本机对话框检查主 SEQ、子文件、指纹、执行顺序、待复核项、目标设置及当前确认状态。对话框列出将因停用或 Apply 而丢失未应用编辑的模块。勾选确认后点击 **Approve and Run**，关闭或点击 **Reject** 即拒绝。控制繁忙、其他启用模块有未应用编辑或批准时出现未提示的编辑会拒绝批准。
### 自动运行（auto_run）

通过预检和实时就绪检查后直接返回 `202 preparing`，此时已取得独占控制权。可立即用响应中的 `run_instance_id` 停止作业。无需 GUI 确认，两种模式都禁止通过 HTTP 批准或拒绝作业。

任一启用模块有用户手动修改或导入 SEQ 产生的未应用 GUI 编辑时，运行请求返回 `409 GUI_UNAPPLIED_EDITS`，详见 `error.details.modules`。独立写入只检查目标模块；刚通过 API 启用但未在 GUI 修改的模块不会阻断 `auto_run` 继续提交设置。经 API 应用的精确模块设置在用户未改动窗口时会在后续 GUI 运行、停用和关闭保存中保持原值，避免控件精度舍入覆盖。受理前因编辑、控制繁忙（`RUNTIME_BUSY`）或就绪检查失败而拒绝时，原键仍可使用。

### 执行、查询和重试

通过 `GET /jobs/{job_id}` 查询。进入准备阶段后，两种模式都复核配置、模块及子文件。按 `ordered_execution_plan` 依次停用、启用、按 VISA 迁移顺序 Apply。每次 Apply 后保存模块的 `settings.toml`。使用冻结的 SEQ 和子文件复核就绪状态、命令和扫描参数，软件限值必须有模块确认的有效值。通过后才启动 SEQ。运行目录创建后可按 `run_id` 查询数据。

网络超时只重发完全相同的请求和键，未结束返回 202，已结束返回 200。重启后，派发前中断的作业为 `cancelled_on_restart`，已派发且缺少终态的作业为 `result_unknown`。后者重试返回 `409 COMMAND_RESULT_UNKNOWN`，须在现场核查仪表状态和数据，禁止换键自动重试。

首次硬件操作前必须提交派发记录。没有模块变更时在启动 SEQ 前提交。准备出错立即停止，不回滚，查看 `completed_steps`、`failed_step`、`mutated_modules` 和 `unknown_state_modules`。出现 `MODULE_SETTINGS_SAVE_FAILED` 时，`hardware_applied=true`、`disk_persisted=false`，硬件已应用但磁盘未更新，须在现场核对。

### 独立模块操作

`POST /modules/{module_id}/enable`、`/disable`、`/settings` 沿用上述模式、幂等键、有效期、查询和恢复规则。请求体可传 `module_version` 和 `ttl_seconds`。启用不会自动 Apply。设置端点要求模块已启用，另须传完整的 `settings` 对象。检查版本、可配置性、TOML 和 VISA 资源，成功后不启动 SEQ。

### 暂停、恢复和停止

两种写入模式都可向 `POST /control` 发送下例格式的请求。使用 `GET /status` 的当前 `run_instance_id`，可附加该运行的 `job_id` 交叉核对。必须提供幂等键和 1 至 900 秒的整数有效期。

```json
{"action":"pause","run_instance_id":"<active-run>","ttl_seconds":10,"idempotency_key":"<new-uuid>"}
```

- `pause` 仅限 running，冻结调度和判稳计时，模块输出仍活跃。
- `resume` 仅在 `auto_run` 下且运行时与引擎均为 paused 时可用。`approval_required` 返回 403，须在本机 GUI 恢复。
- `stop` 允许 preparing、starting、running 和 paused。控制操作无需弹窗，不向系统仪表发送 Set 或 Hold。200 响应含本次控制的独立 `job_id`、`action`、`state`、`run_instance_id` 和 `phase`。停止请求已受理时仍可能正在清理。
- 目标不符、状态不允许或超时分别返回 409 和 `RUN_TARGET_MISMATCH`、`INVALID_CONTROL_STATE` 或 `CONTROL_EXPIRED`。仅用原键原请求重试，不会重复执行。上述写入在 `preflight_only` 下均返回 403。

## 查询和数据读取

| 路径，相对于 /api/v1 | 用途 |
| --- | --- |
| GET /status、GET /capabilities | 仪表、模块、采样状态和静态配置摘要 |
| GET /events?active_only=false&limit=100 | 进程内最近 500 条事件或变更，默认只列活动告警 |
| POST /jobs、GET /jobs/{job_id} | 预检、草稿、提交运行及查询作业 |
| GET /audit?limit=100 | SQLite WAL 保存最近 5,000 条作业记录，含预检失败 |
| GET /runs?limit=50、GET /runs/{run_id} | 运行目录与可下载文件，后续页传入 cursor |
| GET /runs/{run_id}/data/summary?file=sample.dat&tail=20 | DAT 表头、列名、已提交行数与最多 200 行末尾记录；支持 If-Range 和 If-Match（代际失配返 412） |
| GET /runs/{run_id}/files/{rel_path} | DAT、events.dat 和 rawdata 的字节下载，支持单段 Range、If-Range 和 If-Match |

`GET /status` 的 `phase` 可能为 `idle`、`preparing`、`starting`、`running`、`paused` 或 `stopping`。GUI 的 Apply and Run 从准备到结束独占控制权。手动写入尚未完成时不能启动，在准备期间按 Stop 会等待当前调用结束并跳过后续步骤，已生效的设置不会回滚。准备失败的事件保留在事件历史中，不会写入下一次实验的 events.dat。

本机操作员每次启动时，引擎在后台检查当前 SEQ 和子序列，生成仅供本次运行使用的扫描计划。GUI 的 Apply and Run 会先完成这一步，再应用模块设置。预检失败或在校验扫描点时停止，不会执行后续 Apply 和移动目标；这类序列校验错误记入事件历史后不会永久锁死后续已修正的运行（真实仪表和模块故障仍保持锁存）。相同的子序列只读取一次，场扫描的两种候选极性路径预先校验，运行到该步时根据新鲜读数选取路径。HTTP 预检结果不能直接用于启动。GUI 运行的 `Set Datafile` 仅禁止覆写 `runs/` 下其他已存在的历史受管运行目录，仍可写入 `runs/` 根目录或普通自定义子目录；API 提交的 SEQ 仍限定写入当次运行目录内的 `.dat` 文件。

模块扫描默认仍向旧模块发送完整的点列表。模块声明 `omit_scan_points_on_execute = true` 后，逐点调用会去掉 `points_field` 指定的列表，保留当前点和其他参数，包括通道列表。此声明只适用于不依赖完整列表的模块。

本机 API 启用时会在写完每行后刷新文件，可能增加写盘开销。活动文件单次最多返回 1 MiB，收到 206 时按 X-Next-Offset 续传，代际变化返回 412。已关闭的文件按 64 KiB 流式传输。历史摘要按顺序扫描 CSV，以正确处理带换行的引号字段。进程重启后旧文件清单中的行数为 null，可通过摘要查询。代际只在本次进程内跟踪，重启后应重新下载。

## 本次范围

- 可选的 `[api]` 字段包括 `sequence_directories`、`inbox_directory`、`state_directory`、`max_body_bytes` 和固定为 false 的 `allow_external_seq_paths`。默认目录依次为 sequences 与 examples、sequences/inbox、.openlab_api。请求上限 1 MiB，最多 16 个子文件、8 层调用、10 万扫描点、20 万步。预检在 HTTP 工作线程检查 5 秒预算，无法强制中断单次阻塞的文件操作。
- 只在可信本机目录试用。Windows 对下载及子序列读取核对最终句柄，对会话凭据使用创建时私有 DACL。草稿和 SQLite 目录依赖本机文件系统权限，尚未完成所有并发路径替换攻击场景的验证。
- Phase 2 已支持 [Relay、独立远程审批和可选 MCP 适配器](RELAY_AND_MCP.md)。本机和 Relay 模式独立配置，关闭相应通道时设为 `mode = "off"` 后重启。
- 配套 OpenLab Skill 位于仓库的 `skills/openlab-local/SKILL.md`（[GitHub 查看](https://github.com/yang-fu-physics/openlab-control/blob/main/skills/openlab-local/SKILL.md)），随源码提供，不会自动安装到用户全局目录。
