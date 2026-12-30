# 系统架构

本文概览 OpenLab Control `0.20.10` 的进程结构、边界划分与核心运行机制，供系统维护者与核心贡献者参考。

## 1. 线程与进程拓扑

```text
GUI 主线程（PySide6）                    外部调用方（本机脚本 / AI / 远端客户端 / 薄 MCP）
├─ MainWindow / SEQ / Data Browser       ├─ 本机 HTTP（127.0.0.1）→ OpenLabLocalAPI（有界线程池）
├─ Modules Manager 与模块 Frontend       └─ 独立 Relay Server（tools/relay_server.py，HTTPS）
└─ RuntimeService（线程安全异步桥）               ▲ 仅主动出站 HTTPS（三线程 OpenLabRelayClient）
            │                                     │
            ▼                                     │
后台 asyncio 运行时线程（唯一事件循环）  ◄── ControlApiService（预检 / 权限 / SQLite WAL 幂等与审计）
├─ InstrumentManager      系统仪表调度、统一控制租约、限值校验、判稳、重连与事件响应
├─ SequenceEngine         SEQ 树解析执行、预验证扫描计划、Pause / Stop / Fault 收尾
├─ MeasurementModuleService 模块生命周期、并行测量与结果校验
├─ DatRunLogger           所有数据与日志文件的唯一写入者 + 跨 Run RunFileJournal 账本
└─ EventManager / AlarmReporter
            │ 严格 JSON IPC（单帧 ≤ 1 MiB，禁止 pickle 与 NaN）
            ├─ 每个物理 System Instrument 实例 → 独立 spawn 子进程
            └─ 每个 Enabled Measurement Module  → 独立 spawn 子进程
```

- **GUI 不碰硬件**：界面通过消息队列接收只读快照，不直接持有通讯句柄；
- **进程隔离的作用边界**：隔离的是驱动阻塞与崩溃，不是恶意代码沙箱（模块 `frontend.py` 仍在主 GUI 进程中运行），因此只应安装来源可信的代码。

## 2. 两类扩展与共享依赖

- **System Instrument（`system_instruments/`）**：管理主温控、主磁场、开关和常驻监视表。后端继承同步的 `SystemInstrument`，返回普通字典，核心负责子进程、串行队列、限值校验、判稳与断线恢复；驱动还可按需通过 `frontend.py` 提供自定义底部卡片（`template = "custom"`）或按需加载的 **Instrument Setup** 弹窗界面（`setup_widget`），所有硬件读写仍经 `InstrumentUIAPI` 走子进程串行队列。
- **Measurement Module（`modules/`）**：管理按需加载的测量方案。最小目录只需 `module.toml` + `backend.py`（无需继承基类），扫描发现时不导入源码，Enable 后在子进程实例化。
- **框架共享依赖**：`PySide6`、`QtAwesome`、`packaging`、`PyVISA` 和 `typing_extensions` 由框架统一锁定和打包，扩展不重复声明或维护第二套 Python 环境。

## 3. 配置与地址边界

```text
configs/general.default.toml         随发布包提供的通用配置默认模板（只作首次初始化与升级参考）
configs/general.toml                 本机通用设置（首次启动从默认模板自动复制，UI、日志、报警、超时、重连）
system_instruments/<id>/instrument.toml  作者模板（字段、控制端点、固定面板、读数、指令）
        ▼ Instrument Scanner
configs/instruments/<id>.toml        现场实例（[[instances]]、面板顺序、角色与限值）
configs/visa.resources.toml          未分配给系统仪表的 Measurement VISA（[[resources]]）
configs/module_instances.toml        可选的测量模块同源码多实例（[[instances]]）
configs/pid/<instance-id>.toml       首次复制、后续保留的独立现场 PID 文件
```

- 同一物理仪表的多个面板与控制回路共用同一个子进程和连接；
- `sample_temp` 和 `field` 角色全局各最多 1 个，其余面板为 `none`；没有任何系统面板也能启动；
- 扫描器保存时按预览全量原子重写生成文件并清理标为 `DELETE` 的文件，但不覆盖或删除现有 `configs/pid/`。

## 4. 调度、优先级与数据流

### 系统仪表优先级串行队列

每台物理系统仪表所有操作经过同一个优先串行入口，绝不并发访问同一端口，也不会中途强行打断已经发出的指令：

1. **安全联动响应（`EventResponseSpec`）** 优先级最高；
2. **手动/SEQ 控制写命令（`set_target` / `hold` / 系统指令）** 次之；
3. **测量专用即时读取（`read_measurement()`）** 优先于尚未开始的常规轮询；
4. **后台常规状态轮询（`read_status()`）** 最后。

空闲时按 `poll_interval_seconds` 轮询；SEQ 控制期间按 `control_poll_interval_seconds` 采样判稳，而发给前端和 Live Trend 的快照仍按常规周期节流。

### 测量模块执行与收尾

```text
Enable  → 启动子进程 → 验证列/指令元数据 → open(api) → 注册自定义指令
Apply   → 校验跨模块 VISA 地址占用 → configure(settings, api)
Run     → 冻结已启用模块与 slots → on_event("run_start")
Measure → 按逻辑槽位并集并行调用各参与模块 measure(slot, api) → 合并写行
Finish  → completed / stopped / error 统一调用 on_event("run_end", reason)
Disable → close(api) → 有界回收子进程
```

- SEQ 完成、Stop、Error 或取消都不会主动给系统仪表发 `Set` 或 `Hold`；只有明确注册的事件响应才触发跨仪表联动；
- 系统仪表读链路普通失联后进入自动重连窗（默认 60 秒）并在恢复后核对状态；写命令超时属于结果不确定，直接进入 Faulted，绝不重发；
- 同一 `Source + Code + Context` 活动事件自动去重，Warning 继续、Error 中止 SEQ。

## 5. 外部控制、中转与可选 MCP 分层（默认关闭）

外部控制以统一 HTTP/JSON API 为唯一核心协议，零新增第三方依赖（全部基于 Python 3.11+ 标准库）：

- **本机通道（`OpenLabLocalAPI`）**：有界线程池回环 HTTP 服务，强制数字回环 `Host`、禁 CORS、ASCII Bearer Token 校验与 Windows 创建时私有 DACL，支持 `preflight_only` / `approval_required` / `auto_run` 三档在线模式（详见 [本机 API](LOCAL_API.md)）。
- **核心编排与强一致读取（`ControlApiService` + `RunFileJournal`）**：所有写操作（SEQ 运行、独立模块启停/设置、`Pause`/`Resume`/`Stop`）共享 `RuntimeService` 统一控制租约与 `RuntimePhase` 原子互斥；硬件写前必须先在 SQLite WAL（`.openlab_api/journal.sqlite`）提交 `DISPATCHED`，进程重启后绝不自动重放遗留写操作。活动 DAT 读取通过跨 Run 规范路径账本（代际锁 + 200 行尾部环形缓存）提供 O(1) 摘要和 `<= 1 MiB` 原子切片。
- **出站中转与脱敏边界（`OpenLabRelayClient` + `tools/relay_server.py`）**：主进程内拆分为独立的心跳、同步与指令长轮询三线程，实验机绝不开放入站端口；状态心跳（`PUT /state`）与能力构建/上传解耦，模块配置损坏时仅触发 `RELAY_CAPABILITIES_UNAVAILABLE` 告警而不影响在线状态与远程停止；同步线程优先处理活动运行与最新 20 次运行，并按游标分页补传较早历史运行。默认配置下（`upload_rawdata = false`、`upload_raw_module_settings = false`）所有同步投影均经 `sanitize.py` 脱敏（`Remark`、VISA 地址、绝对路径、状态 `*.Message` 列及衍生脱敏视图），若显式开启这两个选项则会分别原样上传 `rawdata` 字节或保留原始模块设置字段（可能包含敏感字段）。独立 `RelayServer` 不持有站点审批密钥；远程审批通过仅需 `approve` 权限的 `GET /jobs/{job_id}/review` 获取绑定指纹的脱敏预览（不落盘 SQLite，隐藏审批创建时已加载 schema 中标记为 `sensitive` 的字段），并采用站点与独立审批人共享的 HMAC-SHA256 签名与 SQLite `nonce` 防重放。
- **可选薄 MCP 适配层（`tools/openlab_mcp.py`）**：独立于主进程的纯标准库 stdio 桥接器，映射 13 个只读/预检/草稿/运行/控制工具（含 `openlab_get_run` 与 `openlab_get_audit`），不暴露审批与无界大文件下载（详见 [Relay 与 MCP](RELAY_AND_MCP.md)）。

## 6. 硬件安全边界

2026-11-05 已现场确认完成 Lake Shore 340 温控、ZLAN 压缩机控制和 Keithley 6221 + 2182A Delta 测量的实机测试（仅覆盖已测接线与配置）。软件隔离和限值不能替代仪表本机保护、硬件联锁和人工急停。
