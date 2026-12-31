# Changelog

## Unreleased

- 温度和磁场控制面板新增 Check Slope，默认关闭。未声明 `stability_check_slope` 的配置也按关闭处理。需要沿用旧斜率检查的实验台，请在扫描器重新勾选并保存。

- 仪表扫描器支持指定一个 TCPIP SOCKET 地址，串口返回 `*IDN?` 回显时继续读取型号。配套仪表仓库新增 Cryomagnetics 4G 单模块磁场控制器。

- 加固外部 API、Relay 与可选 MCP 适配器：解耦 Relay 状态心跳与 `capabilities()`（含 `settings.toml` 损坏或不支持的 TOML 日期/`NaN` 值时保持在线与远程停止，仅上报 `RELAY_CAPABILITIES_UNAVAILABLE`）；拒绝 `End Sequence` 后的非空内容并返回精确行号；新增可选 `Module.settings_schema` 双向握手校验、预检及首次启用后 Apply 前补检（`422 INVALID_MODULE_SETTINGS` / `deferred_checks`）；预检返回基于一致性运行时快照的 `expected_columns` 与 `NO_ENABLED_MODULES` 告警；统一运行目录顶层保留目录规则使 `day1/rawdata/hall.dat` 读写下载一致；Relay 历史运行支持游标分页补传与逐目录权限容错；新增仅需 `approve` 权限的远程审批脱敏预览端点 `GET /jobs/{job_id}/review`（超限返 `413 REVIEW_TOO_LARGE`）；MCP 补充 `openlab_get_run` 与 `openlab_get_audit`（共 13 个工具）。

- 补全外部控制 API / Relay / MCP 文档、MkDocs 导航、`configs/general.default.toml` 默认配置模板与 `skills/openlab-local/SKILL.md`（修复在线文档站严格校验链接问题）。

- 完成本机 API、Relay 客户端与 Relay/MCP 服务端全量审计加固：修复 `Set Datafile` 仅拦截已有历史受管运行目录、序列预检错误不再永久锁死后续运行、纯列表模块扫描补齐硬件上下限校验、`auto_run` 区分 GUI 用户编辑并保留 API 高精度模块设置；补齐无空格 `Remark` 与系统仪表地址/引号路径/模块选项全通道脱敏、历史 Run 同步缓存跳过与重启代际/删除冲突自愈、Relay 增量哈希与无锁分代下载、多站点长轮询线程池余量、旧长轮询淘汰及 MCP `null` 参数与空行兼容。

- 新增独立的 [Relay 服务与可选 MCP 适配器](docs/RELAY_AND_MCP.md)，支持按站点授权、独立签名审批、脱敏文件同步和离线读取。两个工具只需 Python 标准库。

- 本机 API 新增 `auto_run`，支持无 GUI 运行 SEQ、写入模块和通过 `POST /control` 执行 `resume`。未应用的 GUI 编辑会阻止相关写入并返回 `409 GUI_UNAPPLIED_EDITS`。`[api]` 可配置 `job_ttl_seconds`（默认 300）和 `approval_ttl_seconds`（默认 900），范围均为 1 至 900 秒。

- 本机 API 的 `approval_required` 支持逐次审批模块启停和设置，运行前按计划应用模块并复核命令、扫描和软件限值。失败不回滚，作业记录已完成步骤和保存错误。可按运行实例直接暂停或停止，恢复仍需本机 GUI。

- 本机 API 新增可选的 `approval_required` 模式。操作员可审核主 SEQ、子序列和当前模块设置后启动一次运行。重复提交同一请求不会再次执行，进程重启不会自动续跑。

- 新增默认关闭的[本机 API](docs/LOCAL_API.md)，支持 SEQ 预检、保存草稿、读取运行状态及分片下载 DAT。
- 草稿可使用幂等键避免超时重试产生重复副本。GUI 的 Apply and Run 从准备到结束独占控制权，准备期间可停止，失败事件不会写入下次实验。
- SEQ 启动时在后台生成扫描计划，执行期间复用已校验的温度、磁场和模块扫描点。整份序列的参数校验先于 GUI 的首次 Apply，校验大规模温场扫描时仍可停止。
- 精简 DAT 按样品温度面板取值，缺失或无效时留空。多控制仪表按面板角色选择默认精度。
- 修复 Windows 上强制停止仪器进程时可能因提前关闭正在等待的管道句柄而崩溃的问题。

## 0.20.10 - 2026-11-27

- 保存 SEQ 时记录启用模块及设置页的待设置参数；打开 SEQ 时比较当前状态，存在差异则提示确认启停模块和填入参数，无差异时保持当前状态。
- 启动时恢复上次启用的模块和待设置参数，明确标记为未 Apply；恢复与导入不会自动调用 Apply Settings。
- 显式保存零模块状态，保留未安装第三方模块的关联配置；拒绝同步时保持当前模块和参数。
- 修复模块启停尚未完成时的目标状态收敛，以及重复打开 SEQ 丢失待加载或运行结束后延后加载参数的问题。
- 本次仅发布通用 Windows 程序包及 SHA-256 校验文件，不包含现场仪表预置配置。测量模块与系统仪表驱动沿用现有版本。

## 0.20.9 - 2026-11-26

- SEQ 支持拖放排序、多选移动和整组 Scan 移动，可将语句移入或移出嵌套扫描；提供缩进位置指示线、拖动预览和边缘滚动，阻止循环嵌套，支持单步撤销和重做。
- 右侧指令栏支持拖入 SEQ 指定位置，参数框在拖放结束后打开；移动 Set Datafile 后同步左侧 DAT 路径。
- 无参数的 Measure 语句支持双击或拖入后直接插入，双击已有 Measure 不再弹出空参数框。
- System Log 正在记录时采用绿色指示样式。
- 本次仅发布通用 Windows 程序包及 SHA-256 校验文件，不包含现场仪表预置配置。测量模块与系统仪表驱动沿用现有版本，无需重复更新。

## 0.20.8 - 2026-11-26

- SEQ 增加剪切、撤销/重做与键盘快捷键，以及紧凑编辑工具栏、语义配色、嵌套参考线和长路径省略。撤销/重做、启停和移动 Set Datafile 时同步恢复 DAT 路径与 Run 状态。
- Data Browser 默认在中央 MDI 内显示，支持拖出或 Pop Out 为独立窗口、Dock 返回，并提供 Window 排列菜单。修复贴顶缩放边框误触发弹出。
- Data Browser 提供紧凑绘图区、悬停读数及复制文件路径；缓存基础绘图和自然范围，以二维屏幕索引处理大数据选点，保留恒定 X 曲线中部的悬停与双击原始行查看。
- System Log 可直接用 Data Browser 查看。Live Trend 支持选择曲线、辅助读数和点击检视，并修复延迟快照的时刻显示及同名辅助曲线混合问题。
- 主界面压缩仪表卡片和侧栏，命令栏随 SEQ/数据窗口切换展开或收起；增加 Run Log 未读提示和绝对磁场超过 100 Oe 的视觉提示。
- 发布包仅提供 configs/general.default.toml，首次启动生成本机 general.toml；就地升级保留已有通用配置、仪表实例、PID、VISA 清单和模块实例配置。
- Scan Time 达到时长后完成当前内部语句组并结束，不补跑剩余点；暂停和主仪表恢复等待不计入扫描时间。
- 同步发布 LR700 模块：专用 VISA 会话的 GET 与设置命令回读采用 100 ms 写后读延时，保留 EOI 及 5 s 重连等待，不修改框架通用 VISA 默认值。该延时有有限真机样本支持，尚未完成新版全测量/切换流程的长期真机验证，不据此宣称解决现场 GPIB 失联。
- System Instrument 驱动与 v0.20.7 相同；本次未追加真机整机测量。完整包包含 22C＋LR700 配置和压缩机驱动；压缩机未创建现场实例。
  [System Instruments v0.20.8](https://github.com/yang-fu-physics/openlab-control-Device/releases/tag/instruments-v0.20.8)；
  [Measurement Modules v0.20.8](https://github.com/yang-fu-physics/openlab-control-Module/releases/tag/modules-v0.20.8)。

## 0.20.7 - 2026-11-25

- PID 文件路径校验统一解析项目根目录，避免 Windows 短路径或等价路径误报文件越界。

- 顶部增加 Settings → Alarm Notifications，支持设备名称、服务地址、Token、接收 QQ、即时保存和异步测试 Warning；消息格式为 `[设备名][级别][来源]：错误内容`，QQ 留空关闭通知。凭据保存在本机独立文件中，发送请求携带 target_qq。

- SEQ 支持运行中编辑、下次 Run 生效；恢复上次保存的 SEQ 并显示其 DAT 路径，调用子序列也使用运行快照。
- 命令添加和粘贴插在选中行前；选中 End Scan 时追加到扫描内部。修改 Scan 上下限优先沿用 Increase，保留上下限并回写最近整数点数对应的实际步长。
- 数据浏览窗口可独立移动和缩窄；手动 Set 确认成功后关闭对应弹窗，Scanner 保存成功后关闭。
- 稳定超时提示后继续等待；仅驱动明确报告 moving 时暂停稳定超时计时，ready=False 仅阻止判稳。
- 温度和磁场 Sweep 先稳定并采集起点，再一次设置终点连续扫过；按阈值顺序追赶，到达实际终点时执行末次测量（若在当前组执行期间已达终点则完成该组）后继续 SEQ，不在终点补做跳过的中间轮次。
- 增加手动 System Log：按仪表实例分页选择记录项，默认 30 个整数秒，独立选择路径并同名续写；只记缓存，不增加查询或改变轮询，空闲及 SEQ 期间均可记录。


- 同步发布的 LR700 模块支持通用配置、独立固定量程/电流、自定义限流 Trace、按通道缓存量程和固定基准 ×10；可恢复的自动量程未稳警告不退出自动量程。
- LR700 设置写入后立即读至 EOI，取消 GET 的额外查询延时；异常关闭连接后等待 5 秒再重连，操作超时预算覆盖错误后的安全清理重连等待。
- Cryo-con 22C PID 表采用包含等号的温度上边界，保留现场确认的 PID 参数范围，并附操作者表格示例。
- 软件回归共 687 项通过。LR700 新版取消 GET 延时和故障恢复路径尚未通过实机故障复现验证，不据此宣称已解决现场 GPIB 失联。
- Windows 通用包、System Instruments 与 Measurement Modules 分别发布；另附 22C＋LR700＋压缩机完整预置包，配置方法及验证边界见包内说明。
  [System Instruments v0.20.7](https://github.com/yang-fu-physics/openlab-control-Device/releases/tag/instruments-v0.20.7)；
  [Measurement Modules v0.20.7](https://github.com/yang-fu-physics/openlab-control-Module/releases/tag/modules-v0.20.7)。


## 0.20.6 - 2026-11-21

- 合入核心、System Instrument 与 Measurement Module 三个仓库的 19 个审查修复 PR。
  即时测量返回新鲜读数，并保留未参与本次采样的目标、控制状态和辅助指标；仪表多控制端点
  的 IPC 校验与手动目标编辑也已修复。
- 修复线性扫描浮点精度、判稳超时与 Pause 计时；扫描器重新扫描时保留已保存但暂时离线的
  系统仪表。模块操作超时扣除已确认的暂停时间，正常通讯与调度耗时仍计入预算。
- 应用关闭共用总时间预算，依次结束序列、关闭模块、断开仪表并关闭日志；修复活动轮询任务
  取消时跳过后续清理的问题，超时清理失败明确报告。
- 同步发布的 OE1022D 模块包含软件 Auto Range 与动态储备搜索：保持时间常数和滤波斜率，
  设置 High Reserve 后等待稳定，按过载状态与幅值调整量程，再优化动态储备；保留仪表原生
  Auto Range 实现，但正常流程不调用。通道 B 支持使用 Channel-A 参考，长时间 Pause 后
  可继续搜索，不把暂停计入操作超时。
- 独立驱动与模块还包含 Lake Shore 340 故障处理、Cryo-con 地址与响应解析、ZLAN 开机
  失败即停、Delta 安全收尾与毫秒延时、6517B 响应解析，以及 372A/LR700 状态读回等修复。
- 重写使用和开发文档。发布前软件回归共 539 项通过；本轮未追加真机验证。
- 核心 Windows 包仍只附带内置模拟示例。真实仪表和测量模块分别下载
  [System Instruments v0.20.6](https://github.com/yang-fu-physics/openlab-control-Device/releases/tag/instruments-v0.20.6)
  与 [Measurement Modules v0.20.6](https://github.com/yang-fu-physics/openlab-control-Module/releases/tag/modules-v0.20.6)。
  两个 ZIP 均保留安装目录，可解压到主程序目录；更新前备份已有模块的自定义 `routing.toml`。
  新测量模块与核心 v0.20.6 一起更新，以使用暂停计时 API。

## 0.20.5 - 2026-11-13

- LabVIEW DLL 接入、调试窗口及开发模板移到 `dev-labview-dll`，暂不进入主线。
  现有 Python/VISA 驱动和 DAT 时间戳兼容行为不变。

## 0.20.4 - 2026-11-05

- System Instrument 的框架操作上限从 10 秒提高到 30 秒。单次 I/O、工作进程启动
  和通讯重连时限不变；I/O 设置超过完整操作预算时明确报配置错误，不尝试重连。
- 扫描器支持由仪表声明有序步骤和可留空的选项列表。独立 ZLAN 驱动支持四路／八路，
  开关分别配置步骤及固定延时；DI／DO 可在同一列表混选，所有条件满足才显示 On。
- 核心统一手动和 SEQ 温场输入精度及可编辑时间精度，拒绝会被静默舍入的外部参数。
- 据 2026-11-05 现场确认，已完成 Lake Shore 340 温控、ZLAN 压缩机控制和
  Keithley 6221 + 2182A Delta 测量的实机测试。记录仅覆盖实际测试的接线与配置。
- 核心 Windows ZIP 不附带真实仪表驱动。
  [ZLAN、Cryo-con 和 Lake Shore 340 驱动](https://github.com/yang-fu-physics/openlab-control-Device/releases/tag/instruments-v0.20.4.dev4)
  独立下载；更新 ZLAN 后用扫描器重新选择状态条件并保存。

## 0.20.4.dev4 - 2026-11-05

- System Instrument 的框架操作上限从 10 秒提高到 30 秒。各仪表单次 I/O、
  工作进程启动和通讯重连时限保持不变。
- ZLAN、Cryo-con 22C/24C 和 Lake Shore 340 的 I/O 超时设置超过操作预算时，
  明确报告 `INSTRUMENT_IO_TIMEOUT_TOO_HIGH`，不尝试通讯重连。
- ZLAN 将 DI／DO 合到一个可混选的 `Status Conditions` 列表，仍按与条件显示状态。
  更新驱动后，重新选择状态条件并保存；没有新增 ZLAN 专用扫描器代码。
- 核心 ZIP 不附带真实仪表驱动。需要的驱动请在
  [独立系统仪表测试发布](https://github.com/yang-fu-physics/openlab-control-Device/releases/tag/instruments-v0.20.4.dev4)
  下载并复制到 `system_instruments/`。
- 实机验证记录（2026-11-05，现场确认）：已完成 Lake Shore 340 温控、ZLAN 压缩机控制和
  Keithley 6221 + 2182A Delta 测量测试；不扩展到未测试的接线、型号或运行模式。

## 0.20.4.dev3 - 2026-11-05

- ZLAN 状态可选 DI、DO 或混选。所有已选位都是 1 才显示 On，任一为 0 则显示 Off。
  空条件不显示状态，通讯失败不显示 Off。状态不参与联锁，不改变开关顺序。
- 核心 Windows ZIP 不包含 ZLAN 驱动。另下载 [独立驱动预发布](https://github.com/yang-fu-physics/openlab-control-Device/releases/tag/zlan-v0.2.1.dev1)，
  将 `zlan_6408_compressor/` 放入 `system_instruments/`，然后在新扫描器中重新保存。
- 此版本仅供测试，未完成实机验证。

## 0.20.4.dev2 - 2026-11-05

- Dev 测试版：ZLAN 6408I（四路）与 6842（八路）共用驱动，Windows ZIP 已附带该驱动。
- 扫描器选择 4/8 路，分别配置开、关动作的通道顺序以及步骤间隔。手动和 SEQ 共用动作。
  扫描与保存不写继电器；面板只显示 DO 输出，不是压缩机运行反馈。
- 任一步未确认仍尝试余下步骤，最后报错；不会重发或回滚该步。
- 包含核心参数精度修复：可编辑时间一位小数，手动与 SEQ 温场精度一致，
  超精度外部设置明确报错。独立测量模块未随此包发布。
- 如使用旧 ZLAN 配置，先备份并在新扫描器里重新保存。尚未完成八路实机验证。

## 0.20.3 - 2026-11-02

- SEQ 的 Set Datafile 参数窗口首次宽度加倍，高度保持不变，仍可手动缩放。
- Measurement Module 窗口的关闭、Alt+F4 和最小化均隐藏窗口，不再留下最小化小窗。
  模块继续运行，左侧卡片显示 Hidden；点击卡片或管理器可重新打开原窗口，保留设置和状态。
- 同一 Release 附带 `keithley_6221_2182a_delta-0.2.0b6.zip`：默认 ±1 mA、compliance 1 V、
  delay 100 ms、count 10、2182A 量程 10 mV、1 PLC、滤波关闭、切换等待 0 秒；切换器仍为
  None，仅启用 CH1。已有保存设置不覆盖。Connected Channel 与 Last Measured Channel
  分别显示当前连接和最后完成测量的通道，无效结果清空电阻和标准差显示。
- Delta 模块源码对应 Measurement Module 仓库提交 `68678e8`。模块 ZIP 保留 `modules/`
  目录，可解压到主程序目录；更新已有模块前请备份自定义 `routing.toml`。本次未修改
  2182A 串口桥查询等待，`VOLT:NPLC?` 空回复仍需进一步实机排查。

## 0.20.2 - 2026-11-02

- Instrument Scanner 的 System Instrument VISA 下拉框显示已扫描的完整 IDN 返回内容，
  并提供悬停提示，方便按型号选择地址；继续复用扫描结果，不增加 `*IDN?` 查询。
- 固定文档高亮依赖版本，修复 GitHub 文档构建中与 mkdocstrings 1.0.6 不兼容导致的
  `Highlight.__init__()` 错误。

## 0.20.1 - 2026-09-10

- System Instrument 与 Measurement Module 仓库新增 LabVIEW DLL 开发模板及 C 调用接口。
  已有经过验证的 LabVIEW 驱动或测量 VI 时，优先复用原实现，避免重新翻译底层仪表协议；
  Measurement 模板同时附带一个普通 SEQ 指令和一个 Scan 指令。
- DLL 可通过 `OLC_Describe.manual_functions` 自描述额外调试函数。主菜单按已加载的 System
  Instrument 或 Enabled Measurement Module 自动生成输入/输出窗口，不需要另写 TOML 登记；
  同一函数可以打开多个独立窗口，枚举显示为下拉列表，数值输入保留科学计数法和精度。
- 手动函数复用原有 worker、DLL 和仪表连接，与同一后端的其他操作串行执行。仅允许 SEQ
  空闲时运行；函数尚未结束时阻止启动 SEQ。关闭窗口不会中断已发送的操作，返回值与
  Warning/Error 会显示并进入现有事件日志，不生成 DAT 测量行。
- 保持原有生命周期：SEQ 完成或停止不改变 System Instrument 控制状态；Measurement Module
  继续在 `run_end` 按各自约定处理输出。更新 README、教程网页和两类模板手册，说明 Runtime、
  位数、超时以及输出保持/关闭策略。
- 本轮测试覆盖 Python 包装、子进程串行调用、错误传播、启停边界和自动窗口；未替代真实
  LabVIEW DLL、匹配版本的 LabVIEW Runtime 与仪表联合验证。发布包不捆绑 LabVIEW Runtime。

## 0.20.0 - 2026-09-01

- 发行配置默认启用紧凑实验 DAT：每行只保存绝对 `Timestamp`、唯一 `sample_temp` 控制温度
  `Temp` 和 Measurement Module 声明列；目标、输出、量程、Ramp 与其他 System 状态继续写入
  独立 `instrument_status.dat`。多通道模块只填写当前通道字段，其他通道保持空单元格。
- 模块自行选择短列名前缀和数值状态列。单个 Delta 使用 `Delta_R1(ohm)`、
  `Delta_R1_StdDev(ohm)` 至 R4、共用 `Delta_Current` 和 `Delta_StatusCode`；同一次 Run 启用
  两个同名 Delta 时，核心只在实际冲突后生成 `DeltaA_*`、`DeltaB_*`。
- Data Browser 改为可重复创建的独立 MDI 窗口，每个窗口保持自己的 DAT 和绘图状态；关闭后
  再打开不再出现灰色空白。左侧数据区的 View 会把当前 Run 文件直接载入新窗口，菜单和拖放
  仍可打开任意其他 DAT。
- 底部 System Instrument 区删除外层标题，固定面板改为“标题栏 + 数据区”层级并适度增高；
  Controller/Switch 的状态使用独立 Badge。个人文字缩放不再单独放大固定高度面板中的文字，
  整体 UI 缩放仍同时改变面板尺寸和字体。
- 手动温控窗口删除对通用 Controller 无实际区别的 Settle/Sweep 选择，只发送目标与速率。
  关闭或隐藏模块窗口后仍可重新打开，窗口对象和后台模块生命周期保持有效。
- Keithley 6221/2182A Delta `0.2.0b5` 使用 GPIB EOI 而非换行结束符；读取 2182A 串口桥前
  等待 0.15 秒（现场最低值 0.12 秒），且只移除 Abort 产生的精确 `DCL\x11` 控制帧，不重发
  查询。Lake Shore 340 `0.2.1` 将未使用的无效输入视为不可用，并保留手册定义的 old reading
  数值；两个扩展均继续要求现场安全确认。

## 0.19.0 - 2026-08-29

- System Instrument API 升级为不兼容的 v4。作者清单只声明型号固定的字段、控制端点、读数和
  面板模板；Instrument Scanner 为每台物理实例保存连接参数、面板开关、全局顺序、SEQ 角色、
  控制限值和稳定参数。一台物理仪表只启动一个进程和一个通讯会话，其多个面板共享同一快照；
  多个 Controller 回路分别保存目标、速率、动作和判稳状态。
- 通用配置入口改为 `configs/general.toml`。未分配给 System Instrument 的 Measurement VISA
  地址单独保存在 `configs/visa.resources.toml`；System Instrument 实例由扫描器完整生成到
  `configs/instruments/<id>.toml`。删除 `site.local.toml`、旧内联 `[[instruments]]` 和旧配置
  兼容读取；全新安装没有 System 面板也能启动，三个仿真默认全部关闭。
- Instrument Scanner 改为面向操作者的多页流程：启动后自动执行一次有界 VISA 扫描；没有
  `*IDN?` 回复的已发现地址仍可保存；本次缺失的 Measurement 地址灰显并默认保留；被 System
  Instrument 选中的地址不能再分配给 Measurement。最后一页统一调整所有面板顺序、预览每个
  覆盖/删除动作并一次保存完整配置。
- PID 表从通用配置分离到 `configs/pid/<instance-id>.toml`。首次保存时复制仪表自带示例或
  操作者选择的文件，之后扫描器绝不覆盖或删除已有 PID；空示例会明确阻止对应仪表启动，直到
  填入现场验证值。
- 标准温度和磁场 SEQ 命令按唯一的 `sample_temp` / `field` 面板角色路由，并把具体 control ID
  通过 IPC 传给后台。删除旧 `using instrument` 语法；System Instrument 自己注册的无参数
  指令仍只在该实例存在时加入 System Commands。
- 每次 Run 的配置快照改为 `configuration/` 目录，包含 `general.toml`、可选
  `visa.resources.toml`、全部生成的 System Instrument 文件和 PID 文件。正式 Windows 包在
  干净环境中不携带任何现场地址、实例或 PID，GitHub Actions 会运行完整测试、严格文档构建和
  两个 EXE 的自动冒烟测试后覆盖 Release 资产。
- System Instrument 仓库同步升级 Cryocon 22C/24C、Lake Shore 340、ZLAN 6408 和示例；
  Lake Shore 340 的 Temp A/Temp B 选择、PID 与连接参数由扫描器生成。Measurement Module
  仓库保留独立资源选择，并修正 Keithley 6221/2182A Delta Apply Settings 的空回复问题。

## 0.18.1 - 2026-08-26

- 修正 0.18.0 遗漏的单文件现场配置：System 与 Measurement 物理地址记录现在直接位于
  `configs/site.local.toml` 的 `[[resources]]` 区块，不再由
  `[system_instruments].resource_file` 引用第二个 `instruments.local.toml`。
- Instrument Scanner 默认读取和更新 `site.local.toml`，只原子替换标记的资源区块；报警、
  日志、System Instrument 控制许可和安全范围保持不变。文件尚不存在时，以
  `default.toml` 为模板生成完整配置；主程序下次启动会自动优先加载现场配置。
- `purpose` 继续区分同一资源区块中的 System 与 Measurement 记录；现有 Measurement Module
  仍通过 `api.resources()` 和 `api.resource_address()` 选择扫描记录，不需要修改。
- 每次 Run 的 `configuration.toml` 已包含资源地址与安全范围，因此删除重复的
  `instrument-resources.toml` 快照。旧的双文件配置不提供兼容读取，继续使用
  `resource_file` 会在启动时明确报错。
- README、配置手册、扫描器教程、System Instrument 教程和发布检查已同步；完整核心测试
  现为 301 项。

## 0.18.0 - 2026-08-25

- SEQ 正常完成、Stop、Error、任务取消和应用关闭都不再向 System Instrument 发送 Set 或
  Hold；Measurement Module 仍按既有原因收到 `run_end`。已删除的 `[abort]` 配置会在启动时
  明确报错，不提供旧行为兼容。
- System Instrument 可用纯数据 `EventResponseSpec` 为自身 Warning/Error 代码注册核心响应。
  首版只提供磁场 `zero`：使用目标磁场的默认速率，并继续经过控制许可、上下限、超时、IPC
  和单仪表串行队列。
- 事件响应高于普通控制和读取；同一活动事件只执行一次并锁定目标。报警前已排队但尚未执行的
  Set、Hold 或 System Instrument 指令会在真正执行前再次检查锁，不能覆盖响应；源事件解除且
  响应完成后才允许人工复位。当前正式 System Instrument 没有注册任何响应。
- 主窗口关闭提示、README、配置说明、运维文档和开发教程已同步。源码完整测试通过 295 项，
  严格文档构建和嵌套扫描无界面示例通过。

## 0.17.2 - 2026-08-25

- 恢复 `controller` 面板的粗体标题、大号当前值和紧凑三层布局；修正通用面板对象名与主窗口
  字号样式不一致导致的普通字重、小字号和大片空白。
- 将只读显示明确分为两种清单模板：`readout` 只显示一个主读数，`readout_grid` 直接以
  2×2 显示最多四个读数，超过四个继续放在右侧；两者都不再重复显示外层标题、Monitoring
  状态或灰色内框。控制和开关面板的辅助读数继续使用相同网格。
- README、运维文档、System Instrument 教程和示例仓库说明已同步；清单校验正式接受
  `readout_grid`。源码完整测试通过 285 项，严格文档构建通过。
- Windows 资产继续由 GitHub Actions 构建，并检查目录结构、ZIP 内容和 SHA-256；按本次发布
  要求不再自动启动打包后的两个 EXE，实际 EXE 行为由下载后的独立测试确认。

## 0.17.1 - 2026-08-25

- 首个正式发布的 0.17 Windows 包，包含 0.17.0 源码标签中的 System Instrument API 3、
  清单驱动面板、System Instrument SEQ 指令、通用开关面板和 TCP 地址录入。
- Windows 发布测试先完成隔离仪表进程、timeout 和回收测试，再加载 PySide6 面板测试，避免
  Python 3.13.15 runner 在 Qt 已加载时结束超时 worker 导致测试进程直接退出。
- 发布工作流使用 verbose unittest 输出；若以后出现进程级退出，日志会保留最后开始执行的
  测试名，而不是只留下无法定位的点号。
- System Instrument 仓库中的 ZLAN 6408 压缩机实现与本版本兼容；DI1 显示状态，DO1 执行
  `Compressor On` / `Compressor Off`，仍需按现场接线和 Modbus TCP 配置独立验证。

## 0.17.0 - 2026-08-25

- System Instrument API 升级为不兼容的版本 3。`instrument.toml` 直接选择
  `controller`、`readout` 或 `switch` 面板模板；温控、磁场、只读监视和开关状态不再由核心
  为具体仪表硬编码界面。
- System Instrument 可声明无参数 SEQ 指令。只有现场配置中实际存在对应仪表时，指令才加入
  **System Commands**；SEQ 与前面板按钮共用同一隔离进程、timeout、错误上报和控制互斥。
- 新增通用 `switch` 面板。状态读数在 DAT/状态日志中保持数字，面板仅将 0/1 显示为 Off/On；
  SEQ 运行时禁用人工按钮，避免两条控制路径同时写仪表。
- Instrument Scanner 可人工录入 TCP 地址与端口，并保存为 `tcp://host:port`。TCP 录入不建立
  连接、不发送识别指令；VISA 扫描仍只发送一次只读 `*IDN?`。
- System Instrument 仓库新增 ZLAN 6408 压缩机实现：DI1 读取状态、DO1 控制开关，并提供
  `Compressor On` / `Compressor Off`。该实现仍需按现场接线和 Modbus TCP 配置独立验证。

## 0.16.0 - 2026-08-22

- System Instrument API 升级为不兼容的版本 2。作者只实现同步
  `open/read_status/read_measurement/set_target/hold/close`；读取返回普通字典，核心统一生成
  时间戳、连接状态、显示元数据和内部快照。
- `instrument.toml` 成为读数名称、单位、精度和主读数的唯一来源；除主读数外的 `[readings]`
  自动成为可选辅助读数，不再重复维护辅助键列表。
- `instruments.local.toml` 升级到 `schema_version = 2`，只保存物理地址、System Instrument 选择和勾选的辅助读数；外部
  `[[instruments]]` 只引用 `resource`，不再重复 `backend`、`unit` 或 `role`。
- 仪表自身状态字统一为简短的 `ready`。`instrument_status.dat` 删除与 `Connection` 重复的
  `Connected` 列，并把旧状态列改为 `Ready`。
- 核心模板、扫描器、Cryo-con 22C/24C 实现、测试、README 和开发网站同步到新接口；不提供
  旧配置或旧 System Instrument 的迁移兼容层。
- 真实 System Instrument 配置不再读取仿真的 `initial_value`；重复的读数元数据和清单中的
  未知字段会在启动前直接报错，不会作为自定义参数被静默忽略。

## 0.15.5 - 2026-08-22

- Instrument Scanner 使用英文仪表卡片和默认折叠的完整 `*IDN?`，自动载入已有
  `instruments.local.toml` 并在窗口打开后自动执行一次只读 VISA 扫描；唯一识别的 System
  Instrument 自动选择，主读数使用显示名称下拉框，辅助读数使用复选框。名称和读数来自
  `instrument.toml`，不执行第三方后台，也不选择 Measurement Module。保存确认明确列出新增、
  替换、删除及保持不变的资源，缺项时定位卡片；扫描失败弹窗提供 NI-VISA 官方下载链接。
- Instrument Status 恢复固定高度横向卡片。System Instrument 的每项附加监控值使用右侧
  独立卡片，卡片在失联时保留位置并显示不可用；背景、文字和边框颜色不跟随系统深色主题。

## 0.15.4 - 2026-08-12

- 正式打包冒烟测试继续运行完整的 `nested_scan.seq`，SEQ 自身允许 120 秒，外层进程保护
  限制为 180 秒；正常约 20 秒完成的多层扫描不再被错误的 5 秒上限中止。
- GitHub runner 会等待 `OpenLabControl.exe` 与 `InstrumentScanner.exe` 真正退出并检查
  退出码，随后再清理临时日志、检查 ZIP 内容和创建稳定 Release。
- 正式 Windows 资产只由 GitHub Actions 构建；本地只执行源码、文档、工作流语法和测试
  验证，不生成或上传 EXE/ZIP。
- 包根目录包含两个 EXE 与共享 `_internal`，不包含 `tools/`。真实仪表仍未完成现场验证。

## 0.15.3 - 2026-08-12

- GitHub Actions 现在以受控隐藏进程启动打包后的两个 EXE，显式等待结束、限制最长时间并
  检查退出码；GUI 子系统程序不再与后续 ZIP 清理和归档步骤竞态运行。
- 冒烟测试完成后才删除 `headless_demo.log`、临时运行内容和本地仪表地址文件；归档检查
  若仍发现本地文件，会在日志中直接列出具体路径。
- 正式 Windows 资产继续只由 GitHub 构建。包根目录包含 `OpenLabControl.exe`、
  `InstrumentScanner.exe` 和共享 `_internal`，不包含 `tools/`。
- 本版本包含 0.15.0–0.15.2 的 Instrument 资源架构、只读扫描器和 Windows runner 路径
  修复。真实仪表仍未完成现场验证。

## 0.15.2 - 2026-08-12

- 正式 Windows EXE 和 ZIP 只由 GitHub Actions 在干净的 Windows runner 中构建、测试并
  上传；本地不再生成或上传发布资产，避免本机环境与正式包不一致。
- 修正 GitHub Windows runner 同时使用用户目录长路径与 8.3 短路径时的测试比较；两种
  写法现在按同一真实目录处理，不再阻止云端发布。
- 发布包根目录同时提供 `OpenLabControl.exe` 与 `InstrumentScanner.exe`，并共享唯一的
  `_internal`；不包含 `tools/` 目录，也不重复打包 Python、PySide6 和 PyVISA 运行时。
- 本版本包含 0.15.0/0.15.1 的 Instrument 资源架构和只读扫描器变更。真实仪表仍未完成
  现场验证，首次接入必须保留仪表自身的硬件限值与安全状态。

## 0.15.1 - 2026-08-12

- Windows 发布包把 `OpenLabControl.exe` 与 `InstrumentScanner.exe` 放在根目录；两个 onedir
  程序共享唯一的 `_internal`，不再为扫描器重复打包 PySide6、PyVISA 和 Python 运行时。
- 发布包不再创建 `tools/`。源码仍保留 `tools/instrument_scanner.py`，继续复用主项目
  `.venv`；打包版的两个 EXE 都必须与 `_internal` 一起保留，不能只复制扫描器 EXE。
- 新增 Windows Stable Release GitHub Actions：标签与项目版本一致时，在 GitHub Windows
  Runner 上执行完整核心测试、严格文档构建、语法编译、双 EXE 打包、解压内容检查和
  冒烟测试，再由 GitHub 内部网络创建稳定 Release 并上传 ZIP 与 SHA-256。
- 本版本包含 `v0.15.0` 源码标签引入的不兼容 Instrument 资源架构、System Instrument
  API 1.2、统一 Measurement 资源选择和只读仪表扫描器。真实仪表仍未完成现场验证。

## 0.15.0 - 2026-08-12

- 采用不兼容的新命名：核心源码、配置、SEQ 参数、DAT 状态文件和公共 API 全部统一使用
  `instrument`。`labcontrol.devices`、`Device*` 类型、`device.toml`、`device_plugins/`、
  `[plugins]` 与 `plugin = ...` 均已删除，不提供旧名称映射。
- System Instrument 使用 `system_instruments/<id>/instrument.toml`、`[[instruments]]` 和
  `backend`；Measurement Module 继续使用独立的 `modules/<id>/module.toml` 与按需 Enable
  生命周期。两者不再共用旧的插件/扩展术语。
- 共用的哈希信任、离线额外依赖和受控 Python 加载代码移到中性的 `package_support`，
  但不会合并 System Instrument 与 Measurement Module 的接口、清单或生命周期。
- 重写 System Instrument 开发网站，增加第一个仪表、读取与状态日志、控制安全和现场测试
  四页初学者教程；同步 README、配置参考、模板、打包目录和三个仓库测试。
- System Instrument API 升级到 1.2：一个物理仪表实例使用一个地址和一个进程，附加读数
  改为有序 `metrics` 字典；监控卡自动扩展，多台物理仪表按可用宽度换行并并发轮询。
- 新增 `tools/instrument_scanner.py`。它只列出 VISA 资源并发送一次 `*IDN?`，由用户确认
  System/Measurement 用途、实现和主/辅助读数后，原子写入
  `configs/instruments.local.toml`。
- Windows 包新增独立的 `tools/InstrumentScanner.exe`；Release 的 `tools/` 不携带 Python
  源码。缺少 NI-VISA 等 VISA implementation 时会给出明确提示。
- 主配置通过稳定 `resource` ID 选择 System Instrument；Measurement Module 只获得
  Measurement 地址的只读深拷贝，不能取得或绕开 System Instrument 地址。每次 Run 会
  额外保存 `instrument-resources.toml`。
- 所有随附 Measurement Module 已移除各自的 VISA 枚举和地址刷新逻辑；设置页只选择扫描器
  确认过的 Measurement 资源 ID，后台在真正连接和重连时再由核心解析当前地址。
- 外部 System Instrument 必须引用资源表，主配置中的内联地址和未绑定资源都会在启动前
  被拒绝；资源表使用明确的 `system_instrument` 字段，不保留旧字段迁移。

## 0.14.1 - 2026-08-12

- Device Plugin 新增可选 `poll_measurement()`：写测量行和 Module `api.devices()` 时可只
  查询主测量值，常规 `poll()` 继续独立执行完整安全与监视读取。未同步读取的附加列保留
  固定 Schema 但写空，避免把旧监视值伪装成本次测量值。
- 同一台设备的所有访问仍严格串行；已经开始的完整仪表事务先执行完，随后控制/安全操作
  优先，测量专用 `poll_measurement()` 再优先于尚未开始的后台 `poll()`。
- Cryo-con 22C/24C 的测量快照只发送一次 `INPUT B:TEMPERATURE?`；TempA、A/B 报警、
  Loop 状态、加热输出和量程仍由控制轮询检查并写入 `device_status.dat`。

## 0.14.0 - 2026-08-12

- Device Plugin API 升级到 1.1。一个物理设备可以在同一连接、同一快照中返回辅助温度、
  加热输出和量程；这些值显示在设备卡片，并作为 Run 开始时冻结的固定列写入实验 DAT
  与 `device_status.dat`。
- 新增可选的仪表稳定状态。它只能作为核心误差、斜率和 dwell 判断的附加必要条件，不能
  绕过软件独立判稳；设备子进程抛出的 `SafetyViolation` 也会保留安全语义，不再误入普通
  通讯重连流程。
- 前面板常规设备轮询默认改为一秒；SEQ 运行、暂停和停止收尾期间仍以 0.2 秒独立采样
  用于安全检查与判稳，前面板和 Live Trend 不跟随加速。Measurement Module 的
  `api.devices()` 和每条测量行写入前会即时采样；并发请求合并，0.1 秒内刚取得的同一
  样本可以复用，避免连续敲击慢速温控器。
- 配套 Device 仓库新增 Beta Cryo-con 22C/24C 插件：B 为主温度、A 为只读二级冷头温度、
  不提供磁场；Loop 1 使用 Ramp-PID，按目标温度的严格上边界选择 PID，每次写入后立即
  回读确认，并记录实际加热输出 `%FS` 与加热量程。
- Cryo-con 插件连接和退出不改变已手动完成的仪表设置或关闭加热输出；A/B 报警、加热
  故障和 A 超过软件上限会立即停止，普通失联仍使用核心的一分钟恢复窗。该插件尚未经过
  真机验证，因此不随核心 Windows 包预装。
- README、DAT 格式、配置说明、Device Plugin 教程和开发者网站已同步 Device API 1.1、
  即时测量采样及同连接辅助读数的用法。

## 0.13.3 - 2026-08-11

- 新增 **View → Appearance**：整体界面可在 75%–200% 间调整，文字可独立在
  70%–150% 间调整；保存后在下次启动统一应用到核心界面和按需加载的模块窗口。
- 可选择记住窗口尺寸与位置、始终最大化或始终使用默认布局；主窗口、MDI 子窗口、
  Live Trend、手动控制和模块窗口分别保存，并可一键清除全部窗口位置。
- 左右固定侧栏不再显示关闭/浮出按钮；右侧命令栏降低硬最小宽度，辅助文字根据实际
  宽度自动换行，分隔线可在紧凑与宽布局之间自由调节。
- 外观偏好保存在当前 Windows 用户配置目录，不进入仪表配置、SEQ、DAT 或运行快照；
  离屏发布验证固定使用默认外观，避免个人设置污染发布截图。

## 0.13.2 - 2026-08-10

- 主窗口左侧在 `Sequence Status` 下方增加 Enabled Measurement Module 监视卡，显示
  运行/最小化/报警状态及模块选择的最近测量列；点击卡片可恢复独立模块窗口。
- 新增可选 `Module.display_columns` 列名声明。紧凑结果只复用已经通过 Schema 校验的
  测量返回值，不触发额外仪表访问；每轮 `Measure` 先清空旧缓存，空值不会沿用前一轮。

## 0.13.1 - 2026-08-10

- Keithley 2400、2614B 和 6517B Measurement Module 增加默认勾选的
  `Output OFF at SEQ end`。同时取消逐行关闭与 SEQ-end 关闭后，成功测量留下的连续偏置
  可跨 completed、Stop 或 Error 保持，下一次 `run_start` 不会制造短暂掉电。
- 连续偏置只在输出状态及全部关键设置读回一致时保留；前面板改值、读回失败、Measure
  异常、重新 Apply、Disable 或应用退出仍会强制进入各模块定义的安全关闭状态。
- 2614B 额外禁止 Disabled 通道保留输出；6517B 只接受完整的
  operate + zero-check OFF 或 standby + zero-check ON 状态组合。
- 修正 Lake Shore 372A、LR-700 与 Delta 模块的重新 Apply、部分连接失败、关闭失败等
  清理路径，避免旧会话、旧 Applied 状态或未确认的激励状态残留。
- 将开发规范改为“`run_end` 默认关闭；只有明确选择且读回确认后才可保持”，并补充连续
  偏置的测试要求和初学者说明。
- 开发者网站暂时只发布一个稳定入口；移除开发版菜单和 `dev` 发布目录，主分支文档检查
  通过后直接更新稳定站点。
- 重写开发者网站的初学者路线，用日常语言解释模块文件、通道、设置和测试；Measurement
  Module 与温度/磁场 Device Plugin 改为两条独立教程，不再在模块章节混讲。
- 新增基于 MkDocs Material 的中文开发者网站，包含首页、快速开始、Measurement Module、
  Device Plugin、仪表驱动分层、离线发布、排错、安全清单和自动公共 API 页面。
- 网站提供站内搜索、代码复制和 GitHub Pages 自动发布；
  严格构建会在链接、代码片段或 API 文档失效时阻止部署。
- 新增无硬件 `tutorial_resistance` 四通道教程模块及测试，展示 Settings/Status、稀疏
  测量行、数字状态码、rawdata、SI 电流写法和模块自定义普通/扫描 SEQ 指令。

## 0.13.0 - 2026-08-08

- Enabled Measurement Module 可按需声明自己的普通 SEQ 指令和扫描指令；完成 Enable 后
  才加入 Sequence Command Bar，Disable 或 worker 失效后立即移除。
- 模块指令使用稳定模块 ID、指令 ID 和受限 JSON 参数保存；模块缺失时仍可原样读取，
  但编辑器标红且 Run 预检拒绝执行，不会自动 Enable、Apply 或静默跳过。
- 模块 Scan 可与 Temperature、Field、Time 及其他模块 Scan 任意嵌套；核心逐点串行调用
  模块动作，成功后才运行子树，动作本身不生成 DAT 行。
- `Scan Field` 新增可选的近极性模式：运行到该命令时根据当前实际场选择输入路径或整条
  反号路径；距离相同时保留输入方向，选定路径在首个设定点前完成全部安全限制验证。
- 配套 Measurement Module 仓库将仪表协议指令拆分到每台仪表的独立 Python 文件，并把
  6221/2182A 的 7001 与 3706A 路由实现合并为一个按配置选择的 Delta 模块。

## 0.12.0 - 2026-08-08

- Measurement Module 改用不兼容的最小约定式接口：清单仅需 name/version，目录名作为
  ID，入口固定为 `backend.py:Module`，DAT 列由后端 `columns` 提供。
- 后端无需继承基类，只需 `open(api)`、`measure(slot, api)` 和 `close(api)`；Apply、SEQ
  开始/结束、Status 和手动动作统一为可选的 `configure` / `on_event`。
- 删除 manifest 调度模式和入口字段。可选 `slots` 属性声明逻辑槽位，未声明的模块自动
  跟随每个槽位；`measure` 直接返回一行或 `(row, raw_values)`，核心不解释状态码含义。
- Frontend 改为只需 `load` / `dump` 的普通 QWidget；精简模块规范和示例，删除重复的
  设计/验证报告，同时保留进程隔离、协议边界及全部仪表安全测试。

## 0.11.5 - 2026-08-01

- Measurement Module API 升级到 1.1。正式模块通过 manifest 显式声明
  `aligned_slots` 或 `once_per_slot`；缺少字段时 Modules Manager 显示 Warning，并按
  `once_per_slot` 兼容执行。
- 一条 `T Measure` 现在按所有扫描模块的启用逻辑槽位并集展开。CH1–CH4 分别写四行；
  同一槽位的扫描模块并行并合入该通道行，未启用的模块列留空。
- 2400 等单次模块会在每个逻辑槽位重新测量；没有扫描模块时使用唯一槽位 1，因此仍
  只测量并写入一次。
- 每次模块 `measure()` 调用必须恰好产生一行。无行、多行或同时 `emit_row` 与返回
  Mapping 都会被拒绝，避免第三方模块改变通道行数或破坏跨模块对齐。
- 同一逻辑槽位只采一份核心温度、磁场和 Monitor 快照；多个模块仍可把各自原始序列
  写入独立 rawdata sidecar。Stop 取消当前槽位时不写半成品行，前序通道行保留。

## 0.11.4 - 2026-07-31

- Measurement Module 的实验 DAT 状态统一使用整数 `StatusCode`：`0` 固定表示正常，
  其他非负数值及故障优先级由各模块自行定义；人类可读 Warning/Error 只进入界面、
  运行日志和 `events.dat`，不再写入模块数据列。
- 中央会拒绝缺失、文本、布尔或负数 `StatusCode`；示例模块同步移除文本
  `Status`/`Warning` 列并升级到 1.0.2。
- 所有现有模块在非零 `StatusCode` 行中不再保留当前通道的正式测量结果；故障通道和
  未测通道都写为空，仅保留状态码以及仍可信的温场、通道或诊断元数据。
- Measurement Module 的 `emit_row()` 可选携带有限数值 `raw_values`；中央在 Run 的
  `rawdata/` 中按“正式 DAT + 模块”写无表头 sidecar，并保持每条原始行与正式结果行
  顺序对应。
- rawdata 每行最多 32,768 个有限数值，以保证最坏 JSON 表示仍低于 1 MiB IPC
  上限；同名外部 DAT 使用路径摘要区分，`Set Datafile ... create` 会同步重建对应
  sidecar，避免旧行残留。
- Stop 恰好发生在 Measurement Module 的 `begin_sequence`/ARM 等待中时，协作取消
  现在保持正常 Stop 控制流，不再把模块误标为 Faulted 或额外产生 Error。

## 0.11.3 - 2026-07-29

- 修复首次信任并 Enable Measurement Module 时，运行时未重新载入信任记录、可能一直
  停在 Initializing，只有重启应用后才能正常 Enable 的问题。
- 模块初始化的状态轮询与 IPC 超时不再共用 100 ms 上限；所有 Enable 失败路径都会
  回收 worker、恢复 Disabled 状态和界面控件。
- 数值输入框和未展开的下拉框不再响应鼠标滚轮，滚轮继续滚动外层页面；下拉列表展开
  后仍可正常滚动浏览多页选项。
- Temperature List Scan 使用方括号显示显式温度点，并保留每个点输入时的小数位；
  旧版无方括号语法继续兼容且未编辑时保持原文。
- Device Plugin 文档只描述随设备变化的示例和扩展边界，不再写入具体私有仓库信息。

## 0.11.2 - 2026-07-27

- Data Browser 会把可确认来源的绝对时间戳显示为实际日期时间：Quantum Design DAT
  使用 `FILEOPENTIME` 校准，OpenLab DAT 使用新增的 `TIMESTAMP_EPOCH` 标记；
  双击详情同时保留原始秒值。
- 线性坐标主刻度改为 `1/2/5 × 10ⁿ`，时间轴改为整毫秒、秒、分钟、小时或日期，
  不再显示由等分边界产生的 `200.333` 一类刻度。
- `Set Datafile` 参数窗口增加 `Browse…`，按 Mode 直接调用 Windows 原生打开/保存窗口，
  自动补 `.dat` 后缀并保存明确授权的绝对路径。
- Live Trend 改用设备快照采样时间；隐藏时不重绘，可见时把高频快照合并为最多每
  250 ms 一次 GUI 重绘，避免曲线历史反复计算占用界面线程。
- 每个 Run 新增 `device_status.dat`，默认每秒记录全部配置设备的当前值、目标、速率、
  Activity、Stability、Connection、Connected、读数年龄和消息；极短 Run 也保留初始行。
- 数据、事件和设备状态三个默认文件名必须互不相同；`Set Datafile` 不能覆盖运行目录
  中的事件、状态、SEQ、配置或模块设置快照。
- 保存 SEQ 时把当前关联模块和所有 Enabled 模块的界面设置写入同名
  `<序列名>.modules.toml`；再次 Load SEQ 时一同导入。
- 导入模块设置不会自动 Enable 模块、连接仪表或 Apply Settings；已 Enabled 模块只更新
  Settings 页并明确标记为未 Apply。
- 打开运行目录内的标准 `sequence.seq` 时，兼容导入同目录
  `module_settings/*.settings.toml` 快照；旧 SEQ 没有伴随文件时行为不变。
- 伴随文件使用 1 MiB、128 个模块和纯 TOML 数据限制；结构错误时整体拒绝设置导入，
  但仍允许打开 SEQ 文本。

## 0.11.1 - 2026-07-26

- 修复正式 Windows 包中 Lake Shore 372A 被误判为需要私有 PyVISA runtime、因而首次
  Enable 前要求不存在的便携 Python 的问题。
- PySide6、QtAwesome、packaging、PyVISA 1.16.2 和 typing_extensions 4.16.0 改为
  主框架统一锁定并随源码/EXE 提供；模块和设备插件默认使用相同版本。
- manifest 中与框架版本兼容的依赖自动归为共享依赖，不再要求扩展携带重复 lock/wheel；
  不兼容范围在扩展源码导入前 fail-closed。
- `Install Dependencies` 只在所选模块存在真正额外依赖时显示；缺少 runtime marker
  改为明确报告“尚未安装”，不再把正常首次状态写成 invalid marker。
- Lake Shore 372A 升至 0.1.0b3，删除重复的 PyVISA/typing_extensions wheel，并要求
  OpenLab Control 0.11.1 或更新版本。硬件支持仍保持 Beta，未声称通过真机验证。

## 0.11.0 - 2026-07-26

- 将经过 Beta 2 完整仿真、源码端到端和 Windows 干净包验证的核心框架提升为稳定版本。
- 稳定范围包括 SEQ、设备/模块生命周期、DAT/Data Browser、扩展隔离、报警发送和
  Windows 打包契约；扩展 API 保持与 0.11.0 Beta 2 兼容。
- 默认设备仍为仿真；Lake Shore 372A 等未经过真实仪表验证的硬件扩展继续保留各自的
  Beta 版本和真机上线门槛。
- Windows 发布 staging 会移除外置模板、集成和示例中的 Python 缓存，不再把开发机
  运行测试产生的 `__pycache__`、`.pyc` 等文件带入发布 ZIP。

## 0.11.0b2 - 2026-07-26 (Beta 2)

- Measurement Module context 增加实时只读系统快照、Pause 冻结的可中断等待和 Stop
  协作取消；长 pause/dwell 不再阻止 SEQ 及时停止。
- 模块系统快照增加设备 role 与 control 状态，但仍不向模块暴露温度或磁场写入 API。
- 新增有界后台 HTTP 报警发射端；Warning 只路由给测试员，Error 路由给管理员和测试员，
  网络失败不阻塞或改变 SEQ 安全语义。
- 新增 fail-closed 的 NoneBot2 OneBot V11 接收端参考；Token 必填，收件人仅由服务端
  配置，并按稳定事件 ID 对部分重试去重。
- Measurement Module 仓库新增 Lake Shore 372A Beta 模块：GPIB 资源选择、R1-R4
  稀疏多行结果、两次温场平均、状态分类、设置回读和分流确认。
- 模块模板等待统一改用可中断 API；使用该 API 的模块清单要求 OpenLab Control
  0.11.0 Beta 2 或更新版本。

## 0.11.0b1 - 2026-07-26 (Beta 1)

- 新增外部 Device Plugin `device.toml` 发现、API/core 兼容检查、内容树指纹和首次加载信任；
  修改源码、清单、lock 或 wheel 后旧信任自动失效。
- 每个配置设备实例改为独立 spawn 子进程和受 1 MiB 限制的 JSON IPC；阻塞驱动可被
  terminate/kill，不再阻塞其他设备或主运行时。
- 温度/磁场增加 primary/secondary 角色和 `control_enabled`；每种最多一个 SEQ 主控，
  其他设备默认只读，Monitor 永远不可控。
- 读链路失联进入可配置恢复状态，默认每 2 秒尝试、最长 60 秒；SEQ 主设备恢复期间冻结
  活动计时，恢复后核对实际 target/rate。
- 写超时不自动重放；Run 预检要求 primary 已连接并具有新鲜读回；Stop/取消/关闭均尝试
  基于当前读回 Hold，不能确认时最终 Faulted。
- Measurement Module 增加内容指纹信任，Enable 前重新验证源码与依赖 runtime。
- 模块 IPC 从 pickle 改为受大小限制、拒绝 NaN/Infinity/复杂对象的 UTF-8 JSON。
- Device/Module 依赖改为按 type/ID/content fingerprint 隔离；不同扩展可以使用同一包
  的不同版本，依赖不会进入 GUI/核心进程或执行 `.pth`。
- 扩展依赖只允许完全离线安装：精确 `==`、SHA-256 `requirements.lock`、本地 wheels、
  `--no-index --only-binary --require-hashes`，并验证整个 runtime 摘要。
- 依赖安装使用 staging + 原子替换；缺失、版本不符、marker 异常或内容篡改均阻止加载。
- 模块关闭采用 abort + close 的单一总期限；abort 失败仍保留 Error，但有界强制回收本机
  worker 并明确不把进程关闭描述为仪表安全。
- 核心 `modules/` 与 `device_plugins/` 默认空；示例模块移入独立 Measurement Modules
  仓库模板，并新增正式 Device Plugins 私密共享仓库模板。
- 更换温控仪/磁体电源改为复制插件、修改一个配置文件并重启，不再建议为设备维护核心
  分支；首阶段安装流程完全离线且手动复制。
- 同步架构、配置、操作、插件开发、测试计划和安全边界；新增仓库模板与离线依赖契约测试。
- Windows 版本资源改用 PEP 440 解析，可正确构建 `0.11.0b1` 等预发布版本。

## 0.10.3 - 2026-07-26

- 修复活动 Error 被去重后不再中止后续 SEQ 的问题；Warning 仍继续运行并只提醒一次。
- Pause 现在冻结 Wait 与 Scan Time 的运行时钟，恢复后不会跳过尚未完成的等待或时间点。
- Stop/Error 后温度和磁场一律执行 Hold Current；任一控制设备未确认 Hold 时最终状态为 Faulted。
- 为 Connect/Poll/Set/Hold/Disconnect、模块 IPC 与工作进程退出增加有限超时、隔离和强制清理；控制等待在无新读数时也会按配置超时。
- 拒绝非有限设备读数、控制目标、速率和模块测量数值，避免 NaN/Inf 绕过安全比较或污染 DAT。
- 手写 SEQ 与运行时统一验证 Wait、Scan 持续时间、点数、速率和选择项边界，不再静默截断非法值。
- SEQ 温度/磁场命令绑定真实配置设备 ID；参数窗口按所选设备切换上下限和最大速率。
- 修复 DAT `open` 模式误建文件、动态列覆盖旧行、追加 Schema 不一致和多行结果写入完整性问题。
- 默认日志文件名限制在运行目录内，数据/事件文件禁止重名；并发创建同名运行目录时自动重试。
- 修复嵌套 Scan 与 Call Sequence 的进度总数；完成前不再提前显示 100%。
- 修复临时对话框与 Refresh 后模块窗口未及时销毁导致的信号累积和内存增长。
- 源码启动器不再误运行残留旧 EXE；Windows 包不再在 `_internal` 重复嵌入外部可维护资源。
- 新增精确依赖锁定和发布契约测试；Windows 文件版本由程序版本自动生成。
- 删除未被代码或文档引用的重复 DAT 摘录示例。

## 0.10.2 - 2026-07-23

- 模块窗口最小边界改用 Qt 的真实内容 `minimumSizeHint`，不再把包含空白的推荐尺寸锁为最小尺寸。
- 4K 下的固定尺寸下限进一步缩小，参数与按钮仍完整时允许窗口明显更紧凑。

## 0.10.1 - 2026-07-23

- `Apply Settings` 现在只位于模块的 Settings 页，切换到 Status 后不再显示。
- 模块窗口增加随 UI Scale 缩放的内容安全最小尺寸，达到完整布局边界后不能继续缩小。

## 0.10.0 - 2026-07-23

- 将测量仪表从温度/磁场/监视设备体系中完全拆分，移除旧 `measurement` 设备、Transport 状态块和旧 Measure 参数。
- 新增可配置 `modules/` 源码发现、`module.toml` 清单、API 版本检查、依赖检查与共享依赖目录。
- 每个已启用模块使用独立工作进程持有仪表通信；自定义 PySide6 前端留在主界面进程，二者通过受控 IPC 通信。
- 新增 Modules 工具栏按钮和管理器；每次启动全部 Disabled，Enable 成功后才勾选并打开模块窗口。
- 模块窗口为主窗口拥有的独立浮动窗口，固定 Settings/Status 两页、默认 Settings，用户不能直接关闭。
- 实现 `initialize / apply_settings / begin_sequence / measure / end_sequence / abort` 生命周期及失败语义。
- SEQ `Measure` 改为无参数单行，所有 Enabled 模块并行测量，中央程序等待全部完成后继续。
- 模块可流式返回多行结果；中央程序在每次结果到达时采集最新温度、磁场和 Monitor 快照并立即写 DAT。
- DAT 列由运行开始时的模块清单固定并自动加模块 ID 前缀；模块不能直接写实验 DAT。
- Run 前自动保存启用模块的设置，并在运行目录保存设置、实际状态、SEQ 与主配置快照。
- 新增设置未 Apply 时的 `Apply and Run / Run Without Applying / Cancel` 选择。
- 新增共享离线 wheels、显式在线安装确认和依赖冲突禁用规则。
- 修改共享依赖前必须 Disable 全部模块，避免运行中的模块进程加载到被替换文件。
- 新增完整 `simulated_transport` 示例模块：自定义界面、R1–R4 顺序流式四行、手动操作、状态/Warning 列和结束清理。
- 新增测量模块模板、专项自动测试、界面预览及模块开发/依赖/上线工作流文档。

## 0.9.2 - 2026-07-23

- SEQ 的 Set/Scan Temperature 与 Set/Scan Field 参数弹窗现在按 `device_id` 读取配置文件中的 `min_value`、`max_value` 和 `max_rate_per_minute`。
- 目标、扫描起止点和速率输入框直接使用配置范围，并在弹窗底部显示当前设备的有效限制及单位。
- 磁场参数在 Oe/T 间切换时同步换算当前数值和配置限制，例如默认 ±90000 Oe、10000 Oe/min 对应 ±9 T、1 T/min。
- Scan Temperature List 在弹窗确认时逐点检查配置上下限；越界点立即提示并阻止确认，执行器的整表预检仍作为第二道保护。
- 增加主窗口配置传递、四类控制命令范围、磁场限制换算和温度 List 越界拦截回归测试。

## 0.9.1 - 2026-07-22

- 左侧 `Change` 选择的 DAT 现在可直接写入用户指定文件夹，并在 SEQ 中以 `external` 标记持久化该次明确授权。
- `Set Datafile` 参数窗口增加 `Run folder / Custom folder`；旧 SEQ 中未标记的外部绝对路径仍按配置安全重定向，避免放宽全局路径策略。
- SEQ 和 DAT 文件对话框在当前会话内记住最近使用的目录；缺少 `.seq`/`.dat` 后缀时自动补齐。
- 左侧 DAT 路径与 SEQ 文件名改为单行中间省略，完整内容保存在悬停提示中，不再参与 Dock 最小宽度计算。
- 左侧栏基础最小宽度从 225 调整为 205 个缩放单位，长路径不会再把侧栏撑大后锁死。
- 增加自定义目录执行、旧路径安全重定向、`external` SEQ 往返以及长文件名侧栏布局回归测试。

## 0.9.0 - 2026-07-22

- `Scan Temperature` 参数窗口增加 `Linear` 与 `List` 两种点位定义；切换模式时只显示对应的起止点/点数或逗号分隔温度列表。
- 增加单行语法 `Scan Temperature List 300.000, 250.000, 20.000 K at 5.000 K/min, Settle`，仍可包含任意层级子命令。
- List 严格保留用户输入顺序和重复温度点，不自动排序、去重或插值；保存时统一为三位小数。
- 解析器拒绝空项、非数字、非有限数和超过 100,000 点的列表；弹窗在确认前直接提示输入错误。
- 执行器在移动设备前预检整份列表及速率，任一目标超出配置限值时以 Error 中止且不先执行部分列表。
- 增加可运行示例 `examples/temperature_list.seq` 及解析、界面、执行顺序、重复点和整表安全预检回归测试。

## 0.8.3 - 2026-07-22

- 修复关闭浮动 SEQ 子窗口后再点击 New/Open 只出现灰色区域、没有文本编辑器的问题。
- 新建或载入文档时同时恢复 MDI 子窗口与其内部编辑器，并把 SEQ 窗口置为当前活动窗口。
- 增加“关闭 SEQ → New → 编辑器和 End Sequence 重新出现”的 GUI 回归测试。

## 0.8.2 - 2026-07-22

- 将默认磁场设备的原生单位从 T 改为 Oe，并把范围、速率、判稳阈值和仿真噪声按 `1 T = 10000 Oe` 等比例换算，物理边界保持不变。
- 新建 Set/Scan Field 命令默认使用 Oe；Oe 磁场统一显示和保存两位小数，温度统一为三位小数。
- 参数窗口在 Oe/T 之间切换时自动换算目标、扫描端点和速率，避免仅改单位标签造成 10000 倍误差。
- 继续兼容旧 T 单位 SEQ；编辑 T 命令时保留六位小数，用户提供的原始模板仍逐行原样往返。
- DAT 控制列、状态卡、手动控制窗口和扫描路径采用一致精度，并增加默认单位、精度及弹窗换算回归测试。
- 修复并发轮询的旧快照可能覆盖刚设置目标的竞态，避免快速小步进 Scan 在旧目标处提前测量；固定小数格式不再显示负零。

## 0.8.1 - 2026-07-22

- 增加按屏幕原生分辨率自动计算的界面缩放：1080p 为 1.00×、2K 约 1.15×、4K 为 1.40×。
- 全局字体、工具栏图标、状态卡片、手动控制/告警弹窗、浮动窗口及数据图表边距同步缩放，避免仅放大字体造成裁切。
- 在 `[application]` 中增加 `ui_scale = "auto"`；也可设置 `0.75` 到 `2.0` 的数值手动覆盖。
- 状态栏和 About 窗口显示本次使用的缩放倍率及 Auto/Manual 模式。
- 增加自动缩放、手动覆盖和配置边界的回归测试，并完成 1.40× 主窗口与 Data Browser 视觉检查。

## 0.8.0 - 2026-07-22

- 整合新版桌面前端：工具栏使用 QtAwesome 矢量图标，状态区采用更清晰的浅色层级、状态徽章和强化数值显示。
- 将全局字体规范为 10pt，在保持设备读数醒目的同时避免菜单、命令栏和 SEQ 文本过度放大。
- 修复包含长命令时 SEQ 列表可能自动横向滚动、导致每行开头被截断的问题；每次重建后恢复到最左侧。
- 浮动 SEQ 和 Data Browser 窗口会在主窗口缩放后保持于中央工作区内，避免常见小屏分辨率下左边缘被裁掉。
- 保留 `open_env.bat` 和 `run_console.bat` 作为源码开发辅助入口。
- 移除已引入但未使用的 PyQtDarkTheme 依赖，仅保留实际使用的 QtAwesome。
- 恢复 Git 忽略规则并清理运行日志、冒烟截图和临时工作目录等生成文件。

## 0.7.0 - 2026-07-20

- 增加通用只读 `monitor` 设备类型，并在默认配置中加入 `2nd Stage` 温度监视器。
- `2nd Stage` 仅显示当前值和连接状态，可加入 Live Trend；不显示目标或速率，不打开手动控制窗口。
- Monitor 不属于主温度控制类型，不参与 Set/Scan Temperature、数值判稳、中止 Hold 或输运仿真的标准温度选择。
- 对任何 Monitor 发送目标都会以 `TARGET_NOT_CONTROLLABLE` 拒绝，避免配置或 SEQ 误操作。
- 增加真实只读仪表插件模板，并补充 Monitor 配置、插件工作流、界面和安全边界测试。

## 0.6.0 - 2026-07-20

- Data Browser 右键菜单以 `Select Y Series...` 打开持续显示的多选窗口，可连续勾选任意多列后一次确认，不再每选一列就关闭菜单。
- 增加独立 `X Scale` 和 `Y Scale` 菜单，可分别选择 Linear 或以 10 为底的 Logarithmic 显示。
- 对数坐标自动忽略非正数点，并在非正数区间断开曲线；若没有可绘制正值，图内显示明确提示。
- 对数坐标支持框选放大、数据点命中、多 Y Overlay 和 Stacked / Shared X。
- `.plt` 格式升级到版本 2，保存 X/Y 尺度；旧版版本 1 文件继续按 Linear 方式读取。
- 增加多 Y 批量选择、对数变换、非正值处理、PLT 往返和旧格式兼容测试。

## 0.5.0 - 2026-07-20

- SEQ 列表支持 Windows 标准多行选择：`Ctrl+Click` 增减单行，`Shift+Click` 连续选择。
- Disable、Enable、Delete 和 Copy 可一次作用于全部选中命令；键盘快捷键与右键菜单行为一致。
- 多行 Copy/Paste 保持文档中的原始顺序，并在粘贴后选中所有新建的顶层副本。
- 当父 Scan 与其后代、或 Scan 开始行与 End Scan 同时被选中时，结构性 Copy/Delete 只处理父节点一次，避免重复复制或删除。
- 右键已选中的任意行会保留整组选择；右键未选中行时切换为只选择该行。
- 增加多行批量编辑、层级去重、批量粘贴顺序与选择恢复的自动测试。

## 0.4.0 - 2026-07-20

- SEQ 窗口增加右键 `Disable`、`Enable`、`Delete`、`Copy` 和 `Paste`。
- 增加 `Ctrl+D` 禁用、`Ctrl+E` 启用、`Delete` 删除、`Ctrl+C` 复制、`Ctrl+V` 粘贴快捷键。
- Copy/Paste 以完整命令节点为单位；Scan 会连同任意层级子命令一起复制。
- 禁用行使用 MultiVu 风格 `F ` 前缀保存，启用行使用 `T `；重新加载后状态保持。
- 执行器跳过禁用命令；禁用 Scan 时整个子树不执行，并在事件日志记录一次跳过信息。
- 禁用命令及其受父 Scan 影响的子命令以灰色删除线显示。
- 增加解析往返、执行跳过、右键菜单、快捷键、编辑锁和 Scan 深复制测试。

## 0.3.0 - 2026-07-20

- Data Browser 支持在同一图中叠加任意多条 Y 曲线。
- 增加纵向多图布局：各 Y 子图独立纵轴范围，所有子图共享 X 轴和 X 缩放范围。
- 右键 `Y Series` 改为多选；布局可从顶部选择框或右键菜单切换。
- 轴选择、布局和缩放范围自动保存为 DAT 同目录的同名 `.plt` 文件，并在再次打开 DAT 时恢复。
- 兼容读取附加命名形式 `sample.dat.plt`，规范写出形式为 `sample.plt`。
- 增加 `.plt` 格式、叠加/纵向绘图、共享 X、独立 Y 和状态恢复的自动测试。

## 0.2.0 - 2026-07-20

- 增加与测量输出解耦的 MDI Data Browser，可打开或拖入任意 `.dat`。
- 增加 0.75 秒文件变化监视与自动刷新，并在刷新时保留人工缩放范围。
- 增加右键 X/Y 轴选择、Row Number 横轴、框选放大和 Reset Zoom。
- 增加数据点双击命中及完整行详情窗口。
- 增加通用 `[Data]` CSV 解析器、稀疏通道支持和对应自动测试。

## 0.1.1 - 2026-07-20

- 将菜单、命令栏、状态卡片、参数窗口、手动控制和告警界面统一为英文。
- 将默认设备显示名称和运行时用户消息调整为英文。
- 保留中文操作、技术和插件开发文档。

## 0.1.0 - 2026-07-20

- 建立设备能力接口和动态插件加载。
- 加入仿真温度、磁场和四通道电阻测量设备。
- 加入配置化判稳、安全限制和中止保持策略。
- 加入单行 `.seq` 编辑、解析、嵌套执行和 `.dat` 记录。
- 加入 Warning/Error 生命周期与弹窗去重。
- 加入 MultiVu 风格 PySide6 桌面界面和基础趋势图。
- 保留用户提供的 SEQ/DAT 原始模板，并加入兼容性示例。
- 提供免安装 Python 的 Windows x64 打包版本及发布验证报告。
