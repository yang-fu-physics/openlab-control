"""SEQ 的执行状态机、任意嵌套扫描和 Pause/Stop 安全检查点。

SequenceEngine 只在核心 asyncio 线程运行。所有耗时等待都基于“活动逻辑时间”，主动
扣除用户 Pause 和主仪表重连等待，因此恢复后不会把暂停时间误判为 dwell/settle 已完成
或稳定超时。

Stop/Error 都沿协作路径退出当前命令，但不改变任何 System Instrument 的目标或状态。
强制取消仅用于应用关闭超时；所有退出路径仍会发送 Measurement Module 的 run_end。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import inspect
import json
import math
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TypeVar

from ..config import AppConfig, InstrumentPanelConfig
from ..datafile import DatRunLogger
from ..instruments.base import InstrumentError
from ..events import EventManager
from ..formatting import control_decimals, fixed_number
from ..models import InstrumentActivity, InstrumentKind, EventNotice, RunProgress, RunState, Severity, StabilityState
from ..measurement.service import MeasurementModuleService
from ..module_commands import estimate_module_scan_points, resolve_module_scan_points
from ..instrument_manager import InstrumentManager
from ..units import UnitConversionError, convert_value
from .model import (
    Command,
    CommandType,
    SequenceDocument,
    SystemInstrumentCommandSpec,
    validate_command_parameters,
)
from .parser import ParseResult, format_command, load_sequence, parse_temperature_points, serialize_sequence


class SequenceAbort(RuntimeError):
    """内部控制流：把用户 Stop 或已锁存 Error 从任意检查点带回 run()。"""


class _SequenceWriteDeferred(Exception):
    """内部控制流：排队等待仪表锁期间 SEQ 进入 Pause，释放锁后等待恢复。"""


@dataclass(frozen=True)
class _ConfirmedTarget:
    """记录某个控制面板通过判稳后的目标基准与目标变更版本快照。"""

    panel: InstrumentPanelConfig
    expected: float
    write_version: int | None
    change_version: int | None
    loss_count: int | None


ProgressCallback = Callable[[RunProgress], None]
_WriteResult = TypeVar("_WriteResult")


class SequenceEngine:
    """执行一个已解析的 SEQ，并协调仪表、模块、DAT 和事件状态。"""

    def __init__(
        self,
        config: AppConfig,
        instruments: InstrumentManager,
        events: EventManager,
        logger: DatRunLogger,
        modules: MeasurementModuleService | None = None,
        progress_callback: ProgressCallback | None = None,
        instrument_sequence_commands: tuple[
            SystemInstrumentCommandSpec,
            ...,
        ] = (),
    ) -> None:
        self.config = config
        self.instruments = instruments
        self.events = events
        self.logger = logger
        self.modules = modules or MeasurementModuleService((), events, instruments)
        self.progress_callback = progress_callback or (lambda _: None)
        self.instrument_sequence_commands = instrument_sequence_commands
        self.state = RunState.IDLE
        # gate 被 clear 时，所有经过 _checkpoint 的 SEQ 调度都停住。它不会主动关闭
        # 模块输出或仪表连接；这些物理策略由具体模块/仪表定义。
        self._pause_gate = asyncio.Event()
        self._pause_gate.set()
        # 以下累计量共同构成逻辑时钟：Pause 和主仪表恢复等待都不计入实验计时。
        self._paused_at: float | None = None
        self._paused_total = 0.0
        self._instrument_wait_total = 0.0
        self._waiting_for_instruments = False
        self._abort_requested = False
        self._fatal_abort = False
        self._shutting_down = False
        self._shutdown_timeout_seconds: float | None = None
        self._abort_message = ""
        self._completed_steps = 0
        self._total_steps = 0
        self._current_path = ""
        self._current_command_id = ""
        self._call_depth = 0
        self._call_stack: list[Path] = []
        self._requested_targets: dict[str, float] = {}
        self._requested_target_write_versions: dict[str, int] = {}
        self._requested_target_loss_baselines: dict[str, int] = {}
        self._confirmed_targets: dict[str, _ConfirmedTarget] = {}
        self._failed_sets: set[str] = set()
        self._delay_target_monitor: tuple[
            tuple[str, InstrumentPanelConfig], ...
        ] | None = None
        self._called_sequences: dict[Path, ParseResult] = {}
        self.events.subscribe_occurrences(self._on_event)

    def _on_event(self, notice: EventNotice) -> None:
        """把运行期间任意 Error 统一转换为 fatal Stop 请求。

        订阅 occurrence 而非只订阅“首次锁存”，因此一个在 Idle 已存在、运行中再次发生
        的 Error 仍能终止当前 SEQ。
        """

        if (
            not notice.is_resolution
            and notice.event.severity is Severity.ERROR
            and self.state in (RunState.RUNNING, RunState.PAUSED)
        ):
            self.request_stop(fatal=True, message=notice.event.message)

    async def run(
        self,
        document: SequenceDocument,
        module_settings: dict[str, dict[str, object]] | None = None,
    ) -> RunState:
        """执行一次完整 Run，并保证所有退出路径都经过模块收尾和日志关闭。"""

        if self.state in (RunState.RUNNING, RunState.PAUSED, RunState.STOPPING):
            raise RuntimeError("A sequence is already running")
        self._abort_requested = False
        self._fatal_abort = False
        self._shutting_down = False
        self._shutdown_timeout_seconds = None
        self._abort_message = ""
        self._pause_gate.set()
        self._set_stability_paused(False)
        self._paused_at = None
        self._paused_total = 0.0
        self._instrument_wait_total = 0.0
        self._waiting_for_instruments = False
        self._completed_steps = 0
        self._call_stack.clear()
        self._called_sequences.clear()
        self._requested_targets.clear()
        self._requested_target_write_versions.clear()
        self._requested_target_loss_baselines.clear()
        self._confirmed_targets.clear()
        self._failed_sets.clear()
        self._delay_target_monitor = None
        self._call_depth = 0
        self._current_command_id = ""
        if document.path is not None:
            self._call_stack.append(document.path.resolve())
        # 在连接仪表、创建运行目录或移动第一个设定点之前递归验证全部参数，防止后段的
        # 非法点让实验只执行一半。
        invalid_parameter = self._find_invalid_parameter(document.commands)
        if invalid_parameter is not None:
            command, parameter_issues = invalid_parameter
            self.state = RunState.FAULTED
            self._fatal_abort = True
            self._abort_message = (
                "Invalid sequence parameter: " + "; ".join(parameter_issues)
            )
            self.events.report(
                Severity.ERROR,
                "sequence",
                "INVALID_SEQUENCE_PARAMETER",
                self._abort_message,
                command.raw_text or command.type.value,
            )
            self._publish(self._abort_message)
            return self.state
        base_directory = (
            self._call_stack[-1].parent
            if self._call_stack
            else self.config.project_root
        )
        try:
            invalid_dynamic_command = self._find_invalid_dynamic_command(
                document.commands,
                base_directory,
                frozenset(self._call_stack),
            )
        except (InstrumentError, UnitConversionError) as exc:
            self.state = RunState.FAULTED
            self._fatal_abort = True
            self._abort_message = str(exc)
            self.events.report(
                Severity.ERROR, "sequence",
                exc.code if isinstance(exc, InstrumentError) else "INVALID_SEQUENCE_PARAMETER",
                str(exc),
                exc.context if isinstance(exc, InstrumentError) else "",
            )
            self._publish(self._abort_message)
            return self.state
        if invalid_dynamic_command is not None:
            command, issues = invalid_dynamic_command
            instrument_command = (
                command.type is CommandType.INSTRUMENT_COMMAND
            )
            self.state = RunState.FAULTED
            self._fatal_abort = True
            self._abort_message = (
                (
                    "Invalid System Instrument sequence command: "
                    if instrument_command
                    else "Invalid module sequence command: "
                )
                + "; ".join(issues)
            )
            self.events.report(
                Severity.ERROR,
                "sequence",
                (
                    "INSTRUMENT_SEQUENCE_COMMAND_INVALID"
                    if instrument_command
                    else "MODULE_SEQUENCE_COMMAND_INVALID"
                ),
                self._abort_message,
                format_command(command, preserve_raw=False),
            )
            self._publish(self._abort_message)
            return self.state
        self._total_steps = max(
            self._estimate_execution_steps(
                document.commands,
                base_directory,
                frozenset(self._call_stack),
            ),
            1,
        )
        try:
            # 新鲜读回预检确保 primary 温度/磁场可用，不能仅凭缓存的 Connected UI
            # 状态开始 Run。
            self.instruments.ensure_run_ready()
        except InstrumentError as exc:
            self.state = RunState.FAULTED
            self._fatal_abort = True
            self._abort_message = str(exc)
            self.events.report(
                Severity.ERROR,
                "sequence",
                exc.code,
                str(exc),
                exc.context,
            )
            self._publish(self._abort_message)
            return self.state
        self.state = RunState.RUNNING
        try:
            # prepare_sequence 冻结 Enabled 模块集合；open_run 同时写入本次实际 SEQ、
            # 配置、模块 desired settings 和 status-at-start。
            descriptors, module_status = await self.modules.prepare_sequence()
            run_paths = self.logger.open_run(
                document.name,
                serialize_sequence(document),
                descriptors,
                module_settings or {},
                module_status,
                self.instruments.snapshots(),
            )
            # 即使 SEQ 只有 End Sequence、尚未来得及等到下一次后台 poll，也保留
            # 一行通过 Run 前新鲜读回检查的初始仪表状态。
            self.logger.write_instrument_status(
                self.instruments.snapshots(),
                force=True,
            )
        except Exception as exc:
            self.state = RunState.FAULTED
            self._fatal_abort = True
            self._abort_message = str(exc)
            self.events.report(
                Severity.ERROR,
                "logging",
                "RUN_PREPARATION_FAILED",
                str(exc),
            )
            await self.modules.end_sequence("error")
            self._publish(self._abort_message)
            self.logger.close()
            return self.state
        self.events.report(
            Severity.INFO,
            "logging",
            "RUN_DIRECTORY",
            str(run_paths.directory),
            str(run_paths.data_file),
        )
        self._publish("Sequence started")
        self.events.report(Severity.INFO, "sequence", "RUN_STARTED", f"Running {document.name}")
        try:
            self._check_control()
            await self.modules.begin_sequence()
            await self._execute_commands(document.commands, [])
            self._check_control()
        except SequenceAbort:
            # 用户 Stop 和事件 Error 共用这里，区别只在最终 STOPPED/FAULTED。
            # SEQ 只结束 Measurement Module 的本次运行，不控制 System Instrument。
            self.state = RunState.FAULTED if self._fatal_abort else RunState.STOPPED
            code = "RUN_FAULTED" if self._fatal_abort else "RUN_STOPPED"
            self.events.report(
                Severity.INFO,
                "sequence",
                code,
                self._abort_message or ("Aborted due to error" if self._fatal_abort else "Stopped by user"),
            )
        except asyncio.CancelledError:
            # 只有应用关闭等待超时才应走强制 task cancellation。继续抛给
            # RuntimeService 完成资源回收，不向 System Instrument 发送控制指令。
            self._fatal_abort = True
            self._abort_message = (
                "Sequence task was cancelled during shutdown"
            )
            self.state = RunState.FAULTED
            self.events.report(
                Severity.ERROR,
                "sequence",
                "RUN_CANCELLED",
                self._abort_message,
            )
            raise
        except InstrumentError as exc:
            self._fatal_abort = True
            self._abort_message = str(exc)
            self.state = RunState.FAULTED
            self.events.report(Severity.ERROR, "sequence", exc.code, str(exc), exc.context)
        except Exception as exc:
            self._fatal_abort = True
            self._abort_message = str(exc)
            self.state = RunState.FAULTED
            self.events.report(Severity.ERROR, "sequence", "UNHANDLED_EXCEPTION", str(exc))
        else:
            self.state = RunState.COMPLETED
        finally:
            self._set_stability_paused(False)
            # run_end 对 completed/stopped/error 都发送。它不是 close：Stop 后模块
            # 保持 Enabled，只结束本次运行资源。
            reason = {
                RunState.COMPLETED: "completed",
                RunState.STOPPED: "stopped",
            }.get(self.state, "error")
            try:
                if self._shutting_down:
                    end_timeout = max(
                        0.05,
                        float(
                            self._shutdown_timeout_seconds
                            if self._shutdown_timeout_seconds is not None
                            else self.config.modules.shutdown_timeout_seconds
                        ),
                    )
                    cleanup_succeeded = await self._end_sequence_bounded(
                        reason,
                        end_timeout,
                    )
                else:
                    cleanup_succeeded = await self.modules.end_sequence(reason)
                if not cleanup_succeeded:
                    self.state = RunState.FAULTED
                    self._abort_message = "One or more modules failed to end the sequence safely"
                    self.events.report(
                        Severity.INFO,
                        "sequence",
                        "MODULE_END_SEQUENCE_FAILED",
                        self._abort_message,
                    )
                elif self.state is RunState.COMPLETED:
                    self.events.report(Severity.INFO, "sequence", "RUN_COMPLETED", "Sequence completed")
                self._publish(self._abort_message or self.state.value)
            finally:
                self.events.resolve_source("logging")
                self.logger.close()
        return self.state

    def _set_stability_paused(self, paused: bool) -> None:
        callback = getattr(self.instruments, "set_stability_paused", None)
        if callable(callback):
            callback(paused)

    async def _end_sequence_bounded(
        self,
        reason: str,
        timeout_seconds: float,
    ) -> bool:
        """关闭阶段使用有界超时结束模块序列，同时兼容仅接受 ``(reason)`` 的模块替身。"""

        end_sequence = self.modules.end_sequence
        accepts_timeout = False
        try:
            parameters = inspect.signature(end_sequence).parameters
            accepts_timeout = (
                "timeout_seconds" in parameters
                or any(
                    parameter.kind is inspect.Parameter.VAR_KEYWORD
                    for parameter in parameters.values()
                )
            )
        except (TypeError, ValueError):
            accepts_timeout = False
        if accepts_timeout:
            return await asyncio.wait_for(
                end_sequence(reason, timeout_seconds=timeout_seconds),
                timeout=timeout_seconds + 0.1,
            )
        return await asyncio.wait_for(
            end_sequence(reason),
            timeout=timeout_seconds,
        )

    def mark_shutting_down(
        self,
        *,
        timeout_seconds: float | None = None,
    ) -> None:
        """通知引擎应用正在关闭，使 run_end 使用有界的关闭超时。"""

        self._shutting_down = True
        self._shutdown_timeout_seconds = timeout_seconds

    def pause(self) -> None:
        """请求协作 Pause；冻结调度和模块计时，不改变仪表当前输出。"""

        if self.state is RunState.RUNNING:
            self.state = RunState.PAUSED
            self._paused_at = time.monotonic()
            self._pause_gate.clear()
            self._set_stability_paused(True)
            pause_modules = getattr(
                self.modules,
                "pause_operations",
                None,
            )
            if callable(pause_modules):
                pause_modules()
            self.events.report(Severity.INFO, "sequence", "RUN_PAUSED", "Sequence paused")
            self._publish("Paused")

    def resume(self) -> None:
        """结束 Pause，并把暂停时长从后续逻辑计时中扣除。"""

        if self.state is RunState.PAUSED:
            self.state = RunState.RUNNING
            self._finish_pause()
            self._pause_gate.set()
            self._set_stability_paused(False)
            resume_modules = getattr(
                self.modules,
                "resume_operations",
                None,
            )
            if callable(resume_modules):
                resume_modules()
            self.events.report(Severity.INFO, "sequence", "RUN_RESUMED", "Sequence resumed")
            self._publish("Resumed")

    def request_stop(self, fatal: bool = False, message: str = "Stopped by user") -> None:
        """设置 Stop 标志并唤醒所有 Pause checkpoint。

        本方法必须快速且不做仪表 I/O。模块通过 ``cancel_operations`` 在自己的
        checkpoint 收到协作取消。SEQ 退出不控制 System Instrument；正在阻塞的
        第三方驱动调用仍受模块操作总超时约束。
        """

        if self.state not in (RunState.RUNNING, RunState.PAUSED, RunState.STOPPING):
            return
        self._abort_requested = True
        self._fatal_abort = self._fatal_abort or fatal
        self._abort_message = message
        self.state = RunState.STOPPING
        cancel_modules = getattr(
            self.modules,
            "cancel_operations",
            None,
        )
        if callable(cancel_modules):
            cancel_modules()
        # Stop 发生在 Paused 时必须先打开 gate，否则 SEQ 永远到不了抛出
        # SequenceAbort 的下一次 _check_control。
        self._finish_pause()
        self._pause_gate.set()
        self._publish(message)

    def _set_current_command(self, command_id: str) -> None:
        """只在主文档层级更新执行行 ID，避免 Call Sequence 子序列覆盖主界面高亮。"""

        if self._call_depth == 0:
            self._current_command_id = command_id

    async def _execute_commands(self, commands: list[Command], prefix: list[str]) -> None:
        for index, command in enumerate(commands, start=1):
            # 每条命令（包括嵌套 Scan 子命令）前都有统一 Pause/Stop/仪表恢复检查点。
            await self._checkpoint()
            self._set_current_command(command.id)
            parameter_issues = validate_command_parameters(command)
            if parameter_issues:
                self._current_path = " / ".join(
                    prefix + [f"{index}:{command.type.value}"]
                )
                raise InstrumentError(
                    "Invalid sequence parameter: " + "; ".join(parameter_issues),
                    "INVALID_SEQUENCE_PARAMETER",
                    self._current_path,
                )
            label = format_command(command)
            path = prefix + [f"{index}:{label}"]
            self._current_path = " / ".join(path)
            if not command.enabled:
                self.events.report(
                    Severity.INFO,
                    "sequence",
                    "STEP_SKIPPED_DISABLED",
                    f"Skipped disabled command: {label}",
                    self._current_path,
                )
                self._publish(f"Disabled: {label}")
                continue
            self._publish(label)
            self.events.report(
                Severity.INFO,
                "sequence",
                "STEP_STARTED",
                label,
                self._current_path,
            )
            await self._execute_command(command, path)
            self._set_current_command(command.id)
            self._current_path = " / ".join(path)
            self._completed_steps += 1
            self.events.report(
                Severity.INFO,
                "sequence",
                "STEP_COMPLETED",
                label,
                self._current_path,
            )
            self._publish(label)

    async def _execute_command(self, command: Command, path: list[str]) -> None:
        p = command.params
        parameter_issues = validate_command_parameters(command)
        if parameter_issues:
            raise InstrumentError(
                "Invalid sequence parameter: " + "; ".join(parameter_issues),
                "INVALID_SEQUENCE_PARAMETER",
                self._current_path,
            )
        if command.type is CommandType.SET_DATAFILE:
            destination = self.logger.set_datafile(
                str(p.get("path", "experiment.dat")),
                str(p.get("mode", "open|create")),
                allow_external=str(p.get("path_scope", "Run folder")) == "Custom folder",
            )
            self.events.report(
                Severity.INFO,
                "logging",
                "DATAFILE_SELECTED",
                str(destination),
                self._current_path,
            )
            return
        if command.type is CommandType.WAIT:
            await self._execute_wait(command)
            return
        if command.type in (CommandType.SET_TEMPERATURE, CommandType.SET_FIELD):
            panel, target, rate = self._set_parameters(command)
            if await self._run_sequence_instrument_write(
                lambda: self.instruments.set_target(
                    panel.instrument_id, target, rate, control=panel.control_id
                )
            ):
                self._failed_sets.discard(panel.key)
                self._record_requested_target(panel, target)
            else:
                self._failed_sets.add(panel.key)
            return
        if command.type is CommandType.SCAN_TEMPERATURE:
            await self._scan_controlled(command, InstrumentKind.TEMPERATURE, path)
            return
        if command.type is CommandType.SCAN_FIELD:
            await self._scan_controlled(command, InstrumentKind.FIELD, path)
            return
        if command.type is CommandType.SCAN_TIME:
            await self._scan_time(command, path)
            return
        if command.type is CommandType.INSTRUMENT_COMMAND:
            await self._run_sequence_instrument_write(
                lambda: self.instruments.execute_sequence_command(
                    command.instrument_id,
                    command.instrument_command_id,
                )
            )
            await self._checkpoint()
            return
        if command.type is CommandType.MODULE_COMMAND:
            await self._execute_module_command(command)
            return
        if command.type is CommandType.MODULE_SCAN:
            await self._scan_module(command, path)
            return
        if command.type is CommandType.MEASURE:
            await self._measure()
            return
        if command.type is CommandType.REMARK:
            self.events.report(
                Severity.INFO, "sequence", "REMARK", str(p.get("text", "")), self._current_path
            )
            return
        if command.type is CommandType.CALL_SEQUENCE:
            await self._call_sequence(str(p.get("path", "")), path)
            return
        if command.type is CommandType.INJECT_WARNING:
            self.events.report(
                Severity.WARNING,
                "simulation",
                str(p.get("code", "SIM_WARNING")),
                str(p.get("message", "Simulated Warning")),
            )
            return
        if command.type is CommandType.INJECT_ERROR:
            self.events.report(
                Severity.ERROR,
                "simulation",
                str(p.get("code", "SIM_ERROR")),
                str(p.get("message", "Simulated Error")),
            )
            self._check_control()
            return
        self.events.report(
            Severity.WARNING,
            "sequence",
            "UNKNOWN_COMMAND",
            f"Skipped unknown command: {format_command(command)}",
            self._current_path,
        )

    def _require_control_unit(
        self,
        panel: InstrumentPanelConfig,
        kind: InstrumentKind,
    ) -> str:
        config = self.instruments.instrument_configs[panel.instrument_id]
        unit = config.reading(panel.reading).unit.strip()
        if not unit:
            raise UnitConversionError(
                f"{panel.display_name} ({kind.value}) must declare a non-empty reading unit"
            )
        return unit

    def _set_parameters(self, command: Command) -> tuple[InstrumentPanelConfig, float, float]:
        p = command.params
        is_temperature = command.type is CommandType.SET_TEMPERATURE
        kind = InstrumentKind.TEMPERATURE if is_temperature else InstrumentKind.FIELD
        panel = self.instruments.resolve_control_panel(kind)
        unit = self._require_control_unit(panel, kind)
        source = "K" if is_temperature else str(p.get("unit", unit)).strip()
        if not source:
            raise UnitConversionError(
                f"{panel.display_name} ({kind.value}) command unit must not be empty"
            )
        default_target = 300.0 if is_temperature else 0.0
        default_rate = 5.0 if is_temperature else 5000.0
        return (
            panel,
            convert_value(float(p.get("target", default_target)), source, unit),
            convert_value(float(p.get("rate", default_rate)), source, unit),
        )

    def _scan_parameters(
        self, command: Command, kind: InstrumentKind,
    ) -> tuple[InstrumentPanelConfig, float, list[float]]:
        p = command.params
        panel = self.instruments.resolve_control_panel(kind)
        instrument_id = panel.instrument_id
        instrument_unit = self._require_control_unit(panel, kind)
        source_unit = (
            "K"
            if kind is InstrumentKind.TEMPERATURE
            else str(p.get("unit", instrument_unit)).strip()
        )
        if not source_unit:
            raise UnitConversionError(
                f"{panel.display_name} ({kind.value}) scan unit must not be empty"
            )
        rate = convert_value(float(p.get("rate", panel.default_rate_per_minute)), source_unit, instrument_unit)
        point_mode = (
            str(p.get("point_mode", "Linear")).casefold()
            if kind is InstrumentKind.TEMPERATURE
            else "linear"
        )
        is_list_mode = point_mode == "list"
        if is_list_mode:
            try:
                source_points = parse_temperature_points(p.get("points", ""))
            except ValueError as exc:
                raise InstrumentError(
                    f"Invalid Scan Temperature list: {exc}",
                    "INVALID_TEMPERATURE_LIST",
                    instrument_id,
                ) from exc
            points = [convert_value(point, source_unit, instrument_unit) for point in source_points]
        elif point_mode == "log":
            start = convert_value(float(p.get("start", 0.0)), source_unit, instrument_unit)
            stop = convert_value(float(p.get("stop", 0.0)), source_unit, instrument_unit)
            steps = int(p.get("steps", 1))
            try:
                points = self._logspace(start, stop, steps)
            except ValueError as exc:
                raise InstrumentError(
                    f"Invalid Scan Temperature log range: {exc}",
                    "INVALID_TEMPERATURE_LOG_SCAN",
                    instrument_id,
                ) from exc
        else:
            start = convert_value(float(p.get("start", 0.0)), source_unit, instrument_unit)
            stop = convert_value(float(p.get("stop", 0.0)), source_unit, instrument_unit)
            steps = int(p.get("steps", 1))
            points = self._linspace(start, stop, steps)

        return panel, rate, points

    def _validate_scan_points(
        self, command: Command, panel: InstrumentPanelConfig, rate: float, points: list[float],
    ) -> tuple[list[float], int]:
        is_list_mode = str(command.params.get("point_mode", "Linear")).casefold() == "list"
        sweep = str(command.params.get("mode", "Settle")).casefold() == "sweep"
        # 仅量化自动生成的中间插值点；用户输入的起止端点与手写 List 点保留原值严格校验。
        if not is_list_mode and len(points) > 2:
            config = self.instruments.instrument_configs.get(panel.instrument_id)
            bound_panels = (
                tuple(
                    candidate
                    for candidate in config.panels
                    if (
                        candidate.enabled
                        and candidate.template == "controller"
                        and candidate.control_id == panel.control_id
                    )
                )
                if config is not None
                else (panel,)
            ) or (panel,)
            quantized: list[float] = [points[0]]
            for point in points[1:-1]:
                precisions = [
                    candidate_precision
                    for candidate in bound_panels
                    if (candidate_precision := candidate.target_precision(point)) is not None
                ]
                precision = min(precisions) if precisions else None
                if precision is not None:
                    rounded = round(point, precision)
                    point = 0.0 if rounded == 0.0 else rounded
                quantized.append(point)
            quantized.append(points[-1])
            points = quantized

        instrument_id = panel.instrument_id
        direction = 1 if points[-1] > points[0] else -1
        if sweep and any((b - a) * direction < 0 for a, b in zip(points, points[1:])):
            raise InstrumentError(
                "Sweep points must follow one direction toward the final target",
                "INVALID_SWEEP_SCAN",
                instrument_id,
            )

        # 在移动第一个设定点之前验证完整路径。后面的坏点不能让实验停在“已执行一半”
        # 的中间状态。
        for point in points:
            self.instruments.validate_target(
                instrument_id,
                point,
                rate,
                control=panel.control_id,
            )
        return points, direction

    async def _scan_controlled(
        self,
        command: Command,
        kind: InstrumentKind,
        path: list[str],
    ) -> None:
        panel, rate, points = self._scan_parameters(command, kind)
        instrument_id = panel.instrument_id
        config = self.instruments.instrument_configs[instrument_id]
        instrument_unit = config.reading(panel.reading).unit
        steps = len(points)
        p = command.params
        mode = str(p.get("mode", "Settle"))
        sweep = mode.casefold() == "sweep"
        if (
            kind is InstrumentKind.FIELD
            and p.get("nearest_polarity", False) is True
        ):
            # 极性必须在这条 Scan 真正运行到时决定。先经过统一 Pause/Stop/恢复检查，
            # 再取得后台仪表轮询刚发布的实际场；不能使用加载 SEQ 或启动 Run 时的值。
            # _checkpoint 已保证 primary 读数未超过配置的新鲜度期限，这里仍复核快照，
            # 防止自定义 InstrumentManager 或极短竞态把空值带入极性判断。
            await self._checkpoint()
            snapshot = self.instruments.snapshots().get(instrument_id)
            control_state = (
                None
                if snapshot is None
                else snapshot.controls.get(panel.id)
            )
            current = (
                None
                if control_state is None
                else control_state.current
            )
            snapshot_age = (
                math.inf
                if snapshot is None
                else max(0.0, time.monotonic() - snapshot.timestamp)
            )
            if (
                snapshot is None
                or not snapshot.connected
                or snapshot_age > config.stale_after_seconds
                or current is None
                or not math.isfinite(current)
            ):
                raise InstrumentError(
                    f"{config.display_name} has no fresh finite current field for "
                    "nearest-polarity scan",
                    "FIELD_SCAN_CURRENT_UNAVAILABLE",
                    instrument_id,
                )
            entered_start = points[0]
            inverted_start = -entered_start
            invert = abs(current - inverted_start) < abs(current - entered_start)
            if invert:
                # 整条扫描路径一起反号，不能只改变起点；显式消除 -0.0，避免日志和
                # 数据路径出现容易误读的负零。
                points = [0.0 if point == 0.0 else -point for point in points]
            decimals = control_decimals(InstrumentKind.FIELD, instrument_unit)
            chosen = "sign-inverted" if invert else "entered"
            self.events.report(
                Severity.INFO,
                "sequence",
                "FIELD_SCAN_POLARITY_SELECTED",
                f"{config.display_name} actual field "
                f"{fixed_number(current, decimals)} {instrument_unit}; selected "
                f"{chosen} path {fixed_number(points[0], decimals)} to "
                f"{fixed_number(points[-1], decimals)} {instrument_unit}",
                self._current_path,
            )

        points, direction = self._validate_scan_points(command, panel, rate, points)
        scan_label = format_command(command)
        decimals = control_decimals(kind, instrument_unit)
        executed_points = 0
        for point_index, point in enumerate(points, start=1):
            await self._checkpoint()
            point_label = (
                f"point {point_index}/{steps}="
                f"{fixed_number(point, decimals)} {instrument_unit}"
            )
            point_path = path + [point_label]
            self._set_current_command(command.id)
            self._current_path = " / ".join(point_path)
            self._publish(f"{scan_label} ({point_label})")
            sweep_end_reached = False
            if sweep and point_index > 1:
                sweep_end_reached = await self._wait_for_sweep_point(
                    instrument_id, panel, point, points[-1], direction
                )
                if sweep_end_reached and point_index < steps:
                    point_label = (
                        f"point {steps}/{steps}="
                        f"{fixed_number(points[-1], decimals)} {instrument_unit}"
                    )
                    point_path = path + [point_label]
                    self._current_path = " / ".join(point_path)
                    self._publish(f"{scan_label} ({point_label})")
            else:
                applied = await self._run_sequence_instrument_write(
                    lambda: self.instruments.set_target(
                        instrument_id,
                        point,
                        rate,
                        "Settle" if sweep else mode,
                        control=panel.control_id,
                    )
                )
                if not applied:
                    if sweep:
                        break
                    continue
                self._failed_sets.discard(panel.key)
                self._record_requested_target(panel, point)
                await self._wait_for_stability(instrument_id, panel)
            await self._execute_commands(command.children, point_path)
            executed_points += 1
            if sweep:
                if sweep_end_reached:
                    break
                if point_index == 1:
                    if points[0] == points[-1]:
                        break
                    # 首点最后一个子命令执行期间及等待仪表锁期间也可能收到 Pause、Stop 或 Error。
                    if not await self._run_sequence_instrument_write(
                        lambda: self.instruments.set_target(
                            instrument_id, points[-1], rate, mode, control=panel.control_id
                        )
                    ):
                        break
                    self._failed_sets.discard(panel.key)
                    self._record_requested_target(panel, points[-1])
                elif point_index < steps and self._at_sweep_end(
                    instrument_id, panel, points[-1], direction
                ):
                    self._report_sweep_end(instrument_id, panel)
                    break
        if sweep:
            base_directory = self._call_stack[-1].parent if self._call_stack else self.config.project_root
            self._total_steps -= (steps - executed_points) * self._estimate_execution_steps(
                command.children, base_directory, frozenset(self._call_stack)
            )

    async def _scan_time(self, command: Command, path: list[str]) -> None:
        duration = float(command.params.get("duration_seconds", 0.0))
        steps = int(command.params.get("steps", 1))
        offsets = self._linspace(0.0, duration, steps)
        await self._checkpoint()
        started = self._active_time()
        deadline = started + duration
        scan_label = format_command(command)
        executed_points = 0
        for index, offset in enumerate(offsets, start=1):
            await self._checkpoint()
            if duration > 0.0 and index > 1 and self._active_time() >= deadline:
                self._current_path = " / ".join(path)
                self.events.report(
                    Severity.INFO,
                    "sequence",
                    "SCAN_TIME_REACHED",
                    f"Scan Time reached {duration:g} s after {executed_points}/{steps} steps",
                    self._current_path,
                )
                break
            point_label = f"time {index}/{steps}={offset:g} s"
            point_path = path + [point_label]
            self._set_current_command(command.id)
            self._current_path = " / ".join(point_path)
            self._publish(f"{scan_label} ({point_label})")
            await self._sleep_until(started + offset)
            await self._execute_commands(command.children, point_path)
            executed_points += 1
        if executed_points < steps:
            base_directory = (
                self._call_stack[-1].parent
                if self._call_stack
                else self.config.project_root
            )
            self._total_steps -= (
                steps - executed_points
            ) * self._estimate_execution_steps(
                command.children,
                base_directory,
                frozenset(self._call_stack),
            )

    async def _execute_module_command(self, command: Command) -> bool:
        """执行一个不写 DAT 的模块动作，并在调用前后保留统一控制检查点。"""

        await self._checkpoint()
        completed = await self.modules.execute_sequence_command(command)
        await self._checkpoint()
        return completed

    async def _scan_module(self, command: Command, path: list[str]) -> None:
        """逐点调用模块动作；只有该点设置成功后才执行扫描子树。"""

        spec = self.modules.sequence_command_spec(
            command.module_id,
            command.module_command_id,
        )
        if spec is None or spec.kind != "scan":
            raise InstrumentError(
                f"Module scan is unavailable: {command.module_id}.{command.module_command_id}",
                "MODULE_SEQUENCE_COMMAND_UNAVAILABLE",
                f"{command.module_id}.{command.module_command_id}",
            )
        try:
            points = resolve_module_scan_points(spec, command.params)
        except ValueError as exc:
            raise InstrumentError(
                str(exc),
                "MODULE_SEQUENCE_COMMAND_INVALID",
                f"{command.module_id}.{command.module_command_id}",
            ) from exc
        total = len(points)
        scan_label = format_command(command)
        for index, point in enumerate(points, start=1):
            await self._checkpoint()
            point_text = json.dumps(
                point,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            )
            point_label = f"point {index}/{total}={point_text}"
            point_path = path + [point_label]
            self._set_current_command(command.id)
            self._current_path = " / ".join(point_path)
            self._publish(f"{scan_label} ({point_label})")
            parameters = dict(command.params)
            parameters[spec.point_parameter] = point
            completed = await self.modules.execute_sequence_command(
                command,
                parameters,
            )
            await self._checkpoint()
            if not completed:
                continue
            await self._execute_commands(
                command.children,
                point_path,
            )

    async def _ensure_measurement_targets_valid(self) -> None:
        """在采集槽位启动前及写 DAT 前复核控制目标和事件响应状态。"""

        self._check_requested_targets_available()
        self._check_confirmed_targets()
        active_response_checker = getattr(
            self.instruments, "has_active_event_response", None
        )
        if callable(active_response_checker):
            while any(
                active_response_checker(panel_key.split(".", 1)[0])
                for panel_key in (
                    set(self._confirmed_targets) | set(self._requested_targets)
                )
                if "." in panel_key
            ):
                await asyncio.sleep(self.config.control_poll_interval_seconds)
                self._check_requested_targets_available()
                self._check_confirmed_targets()

    async def _measure(self) -> None:
        # 前一个 checkpoint 防止 Pause 后启动新测量；后一个 checkpoint 让测量期间到达
        # 的 Stop/Error 在进入下一条 SEQ 命令前立即生效。
        await self._checkpoint()
        await self._ensure_measurement_targets_valid()
        set_guard = getattr(self.modules, "set_measurement_guard", None)
        if callable(set_guard):
            set_guard(self._ensure_measurement_targets_valid)
        try:
            await self.modules.measure_all(self.logger, self._current_path)
        finally:
            if callable(set_guard):
                set_guard(None)
        await self._checkpoint()

    def _load_called_sequence(self, source: Path) -> ParseResult:
        if source not in self._called_sequences:
            self._called_sequences[source] = load_sequence(
                source, instrument_commands=self.instrument_sequence_commands,
            )
        return self._called_sequences[source]

    async def _call_sequence(self, requested: str, path: list[str]) -> None:
        source = Path(requested)
        if not source.is_absolute():
            base = self._call_stack[-1].parent if self._call_stack else self.config.project_root
            source = (base / source).resolve()
        else:
            source = source.resolve()
        if source in self._call_stack:
            raise InstrumentError(f"Circular sequence call detected: {source}", "SEQUENCE_CALL_CYCLE", str(source))
        if source not in self._called_sequences and not source.exists():
            raise InstrumentError(f"Subsequence does not exist: {source}", "SEQUENCE_NOT_FOUND", str(source))
        try:
            result = self._load_called_sequence(source)
        except OSError as exc:
            raise InstrumentError(
                f"Subsequence could not be read: {source}: {exc}",
                "SEQUENCE_READ_ERROR",
                str(source),
            ) from exc
        if result.has_errors:
            details = "; ".join(issue.message for issue in result.issues if issue.level == "error")
            raise InstrumentError(f"Subsequence parsing failed: {details}", "SEQUENCE_PARSE_ERROR", str(source))
        self._call_stack.append(source)
        self._call_depth += 1
        try:
            await self._execute_commands(result.document.commands, path + [f"call {source.name}"])
        finally:
            self._call_depth -= 1
            self._call_stack.pop()

    def _estimate_execution_steps(
        self,
        commands: list[Command],
        base_directory: Path,
        call_stack: frozenset[Path],
    ) -> int:
        total = 0
        for command in commands:
            if not command.enabled:
                continue
            total += 1
            if command.type.is_container:
                try:
                    if command.type is CommandType.MODULE_SCAN:
                        spec = self.modules.sequence_command_spec(
                            command.module_id,
                            command.module_command_id,
                        )
                        iterations = (
                            0
                            if spec is None
                            else estimate_module_scan_points(spec, command.params)
                        )
                    elif (
                        command.type is CommandType.SCAN_TEMPERATURE
                        and str(
                            command.params.get("point_mode", "Linear")
                        ).casefold()
                        == "list"
                    ):
                        iterations = len(
                            parse_temperature_points(
                                command.params.get("points", "")
                            )
                        )
                    else:
                        iterations = max(
                            1,
                            int(command.params.get("steps", 1)),
                        )
                except (TypeError, ValueError):
                    iterations = 0
                child_steps = self._estimate_execution_steps(
                    command.children,
                    base_directory,
                    call_stack,
                )
                total += iterations * child_steps
            elif command.type is CommandType.CALL_SEQUENCE:
                source = Path(str(command.params.get("path", "")))
                if not source.is_absolute():
                    source = (base_directory / source).resolve()
                else:
                    source = source.resolve()
                if source in call_stack or not source.exists():
                    continue
                try:
                    result = self._load_called_sequence(source)
                except OSError:
                    continue
                if result.has_errors:
                    continue
                total += self._estimate_execution_steps(
                    result.document.commands,
                    source.parent,
                    call_stack | {source},
                )
        return total

    def _find_invalid_dynamic_command(
        self,
        commands: list[Command],
        base_directory: Path,
        call_stack: frozenset[Path],
        *,
        parent_enabled: bool = True,
    ) -> tuple[Command, tuple[str, ...]] | None:
        """在产生运行目录或移动仪表前递归验证所有会执行的动态指令。"""

        for command in commands:
            effective_enabled = parent_enabled and command.enabled
            if not effective_enabled:
                continue
            parameter_issues = validate_command_parameters(command)
            if parameter_issues:
                raise InstrumentError(
                    "Invalid sequence parameter: " + "; ".join(parameter_issues),
                    "INVALID_SEQUENCE_PARAMETER",
                    command.raw_text or command.type.value,
                )
            if command.type in (CommandType.SET_TEMPERATURE, CommandType.SET_FIELD):
                panel, target, rate = self._set_parameters(command)
                self.instruments.validate_target(
                    panel.instrument_id, target, rate, control=panel.control_id
                )
            elif command.type in (CommandType.SCAN_TEMPERATURE, CommandType.SCAN_FIELD):
                kind = (
                    InstrumentKind.FIELD if command.type is CommandType.SCAN_FIELD
                    else InstrumentKind.TEMPERATURE
                )
                panel, rate, points = self._scan_parameters(command, kind)
                self._validate_scan_points(command, panel, rate, points)
                # 执行时才知道实际极性，预检必须覆盖两种可能的路径。
                if kind is InstrumentKind.FIELD and command.params.get("nearest_polarity"):
                    self._validate_scan_points(
                        command,
                        panel,
                        rate,
                        [0.0 if v == 0.0 else -v for v in points],
                    )
            elif command.type is CommandType.WAIT:
                self._wait_panels(command)
            elif command.type is CommandType.INSTRUMENT_COMMAND:
                if not self.instruments.has_sequence_command(
                    command.instrument_id,
                    command.instrument_command_id,
                ):
                    return command, (
                        "command is not declared by the configured instrument: "
                        f"{command.instrument_id}."
                        f"{command.instrument_command_id}",
                    )
            elif command.type in {
                CommandType.MODULE_COMMAND,
                CommandType.MODULE_SCAN,
            }:
                issues = self.modules.sequence_command_issues(command)
                if issues:
                    return command, issues
            invalid_child = self._find_invalid_dynamic_command(
                command.children,
                base_directory,
                call_stack,
                parent_enabled=effective_enabled,
            )
            if invalid_child is not None:
                return invalid_child
            if command.type is not CommandType.CALL_SEQUENCE:
                continue
            source = Path(str(command.params.get("path", "")))
            if not source.is_absolute():
                source = (base_directory / source).resolve()
            else:
                source = source.resolve()
            if source in call_stack:
                raise InstrumentError(
                    f"Circular sequence call detected: {source}",
                    "SEQUENCE_CALL_CYCLE",
                    str(source),
                )
            if source not in self._called_sequences and not source.exists():
                raise InstrumentError(
                    f"Subsequence does not exist: {source}",
                    "SEQUENCE_NOT_FOUND",
                    str(source),
                )
            try:
                result = self._load_called_sequence(source)
            except OSError as exc:
                raise InstrumentError(
                    f"Subsequence could not be read: {source}: {exc}",
                    "SEQUENCE_READ_ERROR",
                    str(source),
                ) from exc
            if result.has_errors:
                details = "; ".join(
                    issue.message for issue in result.issues if issue.level == "error"
                )
                raise InstrumentError(
                    f"Subsequence parsing failed: {details}",
                    "SEQUENCE_PARSE_ERROR",
                    str(source),
                )
            invalid_called = self._find_invalid_dynamic_command(
                result.document.commands,
                source.parent,
                call_stack | {source},
            )
            if invalid_called is not None:
                return invalid_called
        return None

    def _find_invalid_parameter(
        self,
        commands: list[Command],
    ) -> tuple[Command, tuple[str, ...]] | None:
        for command in commands:
            issues = validate_command_parameters(command)
            if issues:
                return command, issues
            invalid_child = self._find_invalid_parameter(command.children)
            if invalid_child is not None:
                return invalid_child
        return None

    def _wait_panels(self, command: Command) -> tuple[InstrumentPanelConfig, ...]:
        return tuple(
            self.instruments.resolve_control_panel(kind)
            for option, kind in (
                ("wait_temperature", InstrumentKind.TEMPERATURE),
                ("wait_field", InstrumentKind.FIELD),
            )
            if command.params.get(option) is True
        )

    def _record_requested_target(
        self,
        panel: InstrumentPanelConfig,
        target: float,
    ) -> None:
        self._requested_targets[panel.key] = target
        self._confirmed_targets.pop(panel.key, None)
        write_version_getter = getattr(
            self.instruments, "target_write_version", None
        )
        if callable(write_version_getter):
            self._requested_target_write_versions[panel.key] = int(
                write_version_getter(panel.instrument_id, panel.control_id)
            )
        else:
            self._requested_target_write_versions.pop(panel.key, None)
        loss_count_getter = getattr(self.instruments, "target_loss_count", None)
        if callable(loss_count_getter):
            self._requested_target_loss_baselines[panel.key] = int(
                loss_count_getter(panel.instrument_id, panel.control_id)
            )
        else:
            self._requested_target_loss_baselines.pop(panel.key, None)

    def _record_confirmed_target(
        self,
        panel: InstrumentPanelConfig,
        expected: float,
    ) -> None:
        write_version_getter = getattr(
            self.instruments, "target_write_version", None
        )
        change_version_getter = getattr(
            self.instruments, "target_change_version", None
        )
        loss_count_getter = getattr(self.instruments, "target_loss_count", None)
        self._confirmed_targets[panel.key] = _ConfirmedTarget(
            panel=panel,
            expected=expected,
            write_version=(
                int(write_version_getter(panel.instrument_id, panel.control_id))
                if callable(write_version_getter)
                else None
            ),
            change_version=(
                int(change_version_getter(panel.instrument_id, panel.control_id))
                if callable(change_version_getter)
                else None
            ),
            loss_count=(
                int(loss_count_getter(panel.instrument_id, panel.control_id))
                if callable(loss_count_getter)
                else None
            ),
        )

    def _check_target_write_version(
        self,
        instrument_id: str,
        control_id: str,
        panel_key: str,
        display_name: str,
        expected: float | None,
        write_baseline: int | None,
    ) -> None:
        if write_baseline is None:
            return
        write_version_getter = getattr(
            self.instruments, "target_write_version", None
        )
        if not callable(write_version_getter):
            return
        if int(write_version_getter(instrument_id, control_id)) <= write_baseline:
            return
        commanded_getter = getattr(self.instruments, "commanded_target", None)
        commanded = (
            commanded_getter(instrument_id, control_id)
            if callable(commanded_getter)
            else None
        )
        if commanded is None:
            raise InstrumentError(
                f"{display_name} target was invalidated during sequence execution",
                "CONTROL_TARGET_UNAVAILABLE",
                panel_key,
            )
        if expected is not None and not math.isclose(
            commanded, expected, rel_tol=1e-9, abs_tol=1e-9
        ):
            raise InstrumentError(
                f"{display_name} target changed to {commanded:g}, "
                f"but SEQ expected {expected:g}",
                "CONTROL_TARGET_MISMATCH",
                panel_key,
            )
        if expected is not None:
            raise InstrumentError(
                f"{display_name} target was modified during sequence execution "
                f"(expected {expected:g})",
                "CONTROL_TARGET_MISMATCH",
                panel_key,
            )
        raise InstrumentError(
            f"{display_name} target was modified during sequence execution",
            "CONTROL_TARGET_MISMATCH",
            panel_key,
        )

    def _check_confirmed_target_entry(
        self,
        entry: _ConfirmedTarget,
    ) -> bool:
        """核对一条已判稳目标基准；违背时抛错，快照暂不可确认时返回 False。"""

        panel = entry.panel
        instrument_id = panel.instrument_id
        loss_count_getter = getattr(self.instruments, "target_loss_count", None)
        if callable(loss_count_getter) and entry.loss_count is not None:
            if int(loss_count_getter(instrument_id, panel.control_id)) > entry.loss_count:
                raise InstrumentError(
                    f"{panel.display_name} stopped reporting its target",
                    "CONTROL_TARGET_UNAVAILABLE",
                    panel.key,
                )
        self._check_target_write_version(
            instrument_id,
            panel.control_id,
            panel.key,
            panel.display_name,
            entry.expected,
            entry.write_version,
        )
        change_version_getter = getattr(
            self.instruments, "target_change_version", None
        )
        if callable(change_version_getter) and entry.change_version is not None:
            if (
                int(change_version_getter(instrument_id, panel.control_id))
                > entry.change_version
            ):
                raise InstrumentError(
                    f"{panel.display_name} target changed during sequence execution "
                    f"(expected {entry.expected:g})",
                    "CONTROL_TARGET_MISMATCH",
                    panel.key,
                )
        active_response_checker = getattr(
            self.instruments, "has_active_event_response", None
        )
        if callable(active_response_checker) and active_response_checker(
            instrument_id
        ):
            return False
        snapshot = self.instruments.latest.get(instrument_id)
        state = None if snapshot is None else snapshot.controls.get(panel.id)
        if (
            snapshot is None
            or not snapshot.connected
            or snapshot.activity is InstrumentActivity.FAULT
            or snapshot.stability is StabilityState.STALE
            or state is None
            or state.activity is InstrumentActivity.FAULT
            or state.stability is StabilityState.STALE
            or state.target_pending_readback
            or state.target_write_in_progress
            or state.hold_unconfirmed
        ):
            return False
        if state.target is None:
            raise InstrumentError(
                f"{panel.display_name} stopped reporting its target",
                "CONTROL_TARGET_UNAVAILABLE",
                panel.key,
            )
        if not math.isclose(
            state.target, entry.expected, rel_tol=1e-9, abs_tol=1e-9
        ):
            raise InstrumentError(
                f"{panel.display_name} reports target {state.target:g}, "
                f"but SEQ requested {entry.expected:g}",
                "CONTROL_TARGET_MISMATCH",
                panel.key,
            )
        return True

    def _check_confirmed_targets(self) -> None:
        """在检查点核对所有已通过判稳的目标通道是否仍保持基准。"""

        for entry in tuple(self._confirmed_targets.values()):
            self._check_confirmed_target_entry(entry)

    def _confirm_targets_snapshot(
        self,
        targets: tuple[tuple[str, InstrumentPanelConfig], ...],
    ) -> bool:
        """核对参与等待的通道当前快照与目标版本是否均已确认一致。"""

        all_confirmed = True
        for _instrument_id, panel in targets:
            entry = self._confirmed_targets.get(panel.key)
            if entry is None:
                all_confirmed = False
                continue
            if not self._check_confirmed_target_entry(entry):
                all_confirmed = False
        return all_confirmed

    async def _execute_wait(self, command: Command) -> None:
        """仅真正未设目标的通道可以跳过等待。"""

        p = command.params
        targets: list[tuple[str, InstrumentPanelConfig]] = []
        wait_expected: dict[str, float | None] = {}
        wait_write_baselines: dict[str, int] = {}
        wait_loss_baselines: dict[str, int] = {}
        write_version_getter = getattr(
            self.instruments, "target_write_version", None
        )
        loss_count_getter = getattr(self.instruments, "target_loss_count", None)
        commanded_getter = getattr(self.instruments, "commanded_target", None)
        for panel in self._wait_panels(command):
            snapshot = self.instruments.latest.get(panel.instrument_id)
            state = None if snapshot is None else snapshot.controls.get(panel.id)
            if state is None or panel.key in self._failed_sets or state.hold_unconfirmed:
                raise InstrumentError(
                    f"{panel.display_name} has no confirmed control state for Wait For",
                    "CONTROL_TARGET_UNAVAILABLE",
                    panel.key,
                )
            if (
                state.target is not None
                or state.target_pending_readback
                or panel.key in self._requested_targets
            ):
                targets.append((panel.instrument_id, panel))
                if panel.key in self._requested_targets:
                    wait_expected[panel.key] = self._requested_targets[panel.key]
                elif state.target is not None:
                    wait_expected[panel.key] = state.target
                elif callable(commanded_getter):
                    wait_expected[panel.key] = commanded_getter(
                        panel.instrument_id, panel.control_id
                    )
                else:
                    wait_expected[panel.key] = None
                if panel.key in self._requested_target_write_versions:
                    wait_write_baselines[panel.key] = (
                        self._requested_target_write_versions[panel.key]
                    )
                elif callable(write_version_getter):
                    wait_write_baselines[panel.key] = int(
                        write_version_getter(panel.instrument_id, panel.control_id)
                    )
                if panel.key in self._requested_target_loss_baselines:
                    wait_loss_baselines[panel.key] = (
                        self._requested_target_loss_baselines[panel.key]
                    )
                elif callable(loss_count_getter):
                    wait_loss_baselines[panel.key] = int(
                        loss_count_getter(panel.instrument_id, panel.control_id)
                    )
        if targets:
            await self._wait_for_all_stability(
                tuple(targets),
                expected_targets=wait_expected,
                write_baselines=wait_write_baselines,
                loss_baselines=wait_loss_baselines,
            )
            for instrument_id, panel in targets:
                if panel.key not in self._confirmed_targets:
                    expected = wait_expected.get(panel.key)
                    if expected is None:
                        snapshot = self.instruments.latest.get(instrument_id)
                        state = None if snapshot is None else snapshot.controls.get(panel.id)
                        expected = None if state is None else state.target
                    if expected is not None:
                        self._record_confirmed_target(panel, expected)
        delay_seconds = float(p.get("seconds", 0.0))
        if targets and delay_seconds > 0.0:
            self._publish(
                f"{format_command(command)} (Delay {fixed_number(delay_seconds, 1)} secs)"
            )
        if delay_seconds > 0.0 or not targets:
            checked_targets = tuple(targets)
            previous_monitor = self._delay_target_monitor
            if checked_targets:
                self._delay_target_monitor = checked_targets
            try:
                await self._interruptible_sleep(delay_seconds)
                while checked_targets and not self._confirm_targets_snapshot(
                    checked_targets
                ):
                    await self._interruptible_sleep(
                        self.config.control_poll_interval_seconds
                    )
            finally:
                self._delay_target_monitor = previous_monitor

    async def _wait_for_stability(
        self,
        instrument_id: str,
        panel: InstrumentPanelConfig,
    ) -> None:
        await self._wait_for_all_stability(((instrument_id, panel),))

    @staticmethod
    def _target_confirmed(
        panel: InstrumentPanelConfig,
        target: float | None,
        requested: float | None,
        timestamp: float,
        stable: bool,
        mismatches: dict[str, float],
    ) -> bool:
        """移动中允许一次回读滞后。重复检查同一份快照不算新样本。"""
        if target is None:
            raise InstrumentError(
                f"{panel.display_name} stopped reporting its target",
                "CONTROL_TARGET_UNAVAILABLE",
                panel.key,
            )
        if requested is None or math.isclose(target, requested, rel_tol=1e-9, abs_tol=1e-9):
            mismatches.pop(panel.key, None)
            return True
        if stable or timestamp != mismatches.setdefault(panel.key, timestamp):
            raise InstrumentError(
                f"{panel.display_name} reports target {target:g}, but SEQ requested {requested:g}",
                "CONTROL_TARGET_MISMATCH",
                panel.key,
            )
        return False

    async def _wait_for_all_stability(
        self,
        targets: tuple[tuple[str, InstrumentPanelConfig], ...],
        *,
        expected_targets: dict[str, float | None] | None = None,
        write_baselines: dict[str, int] | None = None,
        loss_baselines: dict[str, int] | None = None,
    ) -> None:
        """等待所有指定控制面板在同一时刻均处于 STABLE 状态。

        每个未稳定的面板按各自的 ``stability.timeout_seconds`` 独立计时；某个面板稳定后
        若在等待其他面板期间被扰动脱离稳定，会重新开始计入等待，直到所有面板同时稳定。
        驱动报告正在移动时暂停超时计时；超时只提示，继续等待所有面板稳定。
        """

        if not targets:
            return
        unstable_since: dict[str, float | None] = {
            panel.key: None for _, panel in targets
        }
        warned_keys: set[str] = set()
        mismatches: dict[str, float] = {}
        loss_count_getter = getattr(self.instruments, "target_loss_count", None)
        while True:
            await self._checkpoint()
            now = self._active_time()
            all_satisfied = True
            for instrument_id, panel in targets:
                expected = (
                    expected_targets.get(panel.key)
                    if expected_targets is not None
                    else self._requested_targets.get(panel.key)
                )
                write_baseline = (
                    write_baselines.get(panel.key)
                    if write_baselines is not None
                    else self._requested_target_write_versions.get(panel.key)
                )
                loss_baseline = (
                    loss_baselines.get(panel.key)
                    if loss_baselines is not None
                    else self._requested_target_loss_baselines.get(panel.key)
                )
                if callable(loss_count_getter) and loss_baseline is not None:
                    if (
                        int(loss_count_getter(instrument_id, panel.control_id))
                        > loss_baseline
                    ):
                        raise InstrumentError(
                            f"{panel.display_name} stopped reporting its target",
                            "CONTROL_TARGET_UNAVAILABLE",
                            panel.key,
                        )
                self._check_target_write_version(
                    instrument_id,
                    panel.control_id,
                    panel.key,
                    panel.display_name,
                    expected,
                    write_baseline,
                )
                snapshot = self.instruments.latest.get(instrument_id)
                control_state = (
                    None
                    if snapshot is None
                    else snapshot.controls.get(panel.id)
                )
                if snapshot is not None and control_state is not None:
                    self._target_confirmed(
                        panel,
                        control_state.target,
                        expected,
                        snapshot.timestamp,
                        control_state.stability is StabilityState.STABLE,
                        mismatches,
                    )
                if control_state is not None and control_state.stability is StabilityState.STABLE:
                    unstable_since[panel.key] = None
                    continue
                all_satisfied = False
                if control_state is not None and control_state.activity is InstrumentActivity.MOVING:
                    unstable_since[panel.key] = None
                    continue
                if panel.key in warned_keys:
                    continue
                started = unstable_since[panel.key]
                if started is None:
                    started = now
                    unstable_since[panel.key] = started
                if self._control_wait_timed_out(
                    instrument_id,
                    panel,
                    started,
                    "stabilize",
                ):
                    warned_keys.add(panel.key)
                    continue
                all_satisfied = False
            if all_satisfied:
                for instrument_id, panel in targets:
                    expected = (
                        expected_targets.get(panel.key)
                        if expected_targets is not None
                        else self._requested_targets.get(panel.key)
                    )
                    if expected is None:
                        snapshot = self.instruments.latest.get(instrument_id)
                        control_state = (
                            None
                            if snapshot is None
                            else snapshot.controls.get(panel.id)
                        )
                        expected = (
                            None if control_state is None else control_state.target
                        )
                    if expected is not None:
                        self._record_confirmed_target(panel, expected)
                return
            await self._interruptible_sleep(
                self.config.control_poll_interval_seconds
            )

    def _at_sweep_end(
        self,
        instrument_id: str,
        panel: InstrumentPanelConfig,
        final: float,
        direction: int,
    ) -> bool:
        tolerance = panel.stability.tolerance if panel.stability else 0.0
        snapshot = self.instruments.latest.get(instrument_id)
        state = None if snapshot is None else snapshot.controls.get(panel.id)
        return (
            state is not None
            and not state.target_pending_readback
            and state.target is not None
            and math.isclose(state.target, final, rel_tol=1e-9, abs_tol=1e-9)
            and state.current is not None
            and direction * (state.current - final) >= -tolerance
        )

    def _report_sweep_end(
        self,
        instrument_id: str,
        panel: InstrumentPanelConfig,
    ) -> None:
        snapshot = self.instruments.latest.get(instrument_id)
        state = None if snapshot is None else snapshot.controls.get(panel.id)
        current_text = (
            f"{state.current:g}"
            if state is not None and state.current is not None
            else "endpoint"
        )
        self.events.report(
            Severity.INFO,
            "sequence",
            "SWEEP_END_REACHED",
            f"{panel.display_name} reached sweep end at {current_text}",
            self._current_path,
        )

    async def _wait_for_sweep_point(
        self,
        instrument_id: str,
        panel: InstrumentPanelConfig,
        point: float,
        final: float,
        direction: int,
    ) -> bool:
        """按方向等待阈值或终点；返回 True 表示已达实际终点（执行末次采集后结束）。"""

        tolerance = panel.stability.tolerance if panel.stability else 0.0
        started = self._active_time()
        warned = False
        mismatches: dict[str, float] = {}
        while True:
            await self._checkpoint()
            snapshot = self.instruments.latest.get(instrument_id)
            state = None if snapshot is None else snapshot.controls.get(panel.id)
            if snapshot is None or state is None or state.target_pending_readback:
                await self._interruptible_sleep(self.config.control_poll_interval_seconds)
                continue
            if not self._target_confirmed(
                panel, state.target, final, snapshot.timestamp,
                state.stability is StabilityState.STABLE, mismatches,
            ):
                await self._interruptible_sleep(self.config.control_poll_interval_seconds)
                continue
            if panel.key not in self._confirmed_targets:
                self._record_confirmed_target(panel, final)
            if state is not None and state.current is not None:
                if direction * (state.current - final) >= -tolerance:
                    self._report_sweep_end(instrument_id, panel)
                    return True
                if direction * (state.current - point) >= 0:
                    return False
            if state is not None and state.activity is InstrumentActivity.MOVING:
                started = self._active_time()
            elif not warned and self._control_wait_timed_out(
                instrument_id, panel, started, "reach its sweep threshold"
            ):
                warned = True
            await self._interruptible_sleep(self.config.control_poll_interval_seconds)

    async def _wait_for_target(
        self,
        instrument_id: str,
        panel: InstrumentPanelConfig,
    ) -> None:
        tolerance = panel.stability.tolerance if panel.stability else 0.0
        started = self._active_time()
        warned = False
        while True:
            await self._checkpoint()
            snapshot = self.instruments.latest.get(instrument_id)
            control_state = (
                None
                if snapshot is None
                else snapshot.controls.get(panel.id)
            )
            if (
                control_state is not None
                and control_state.current is not None
                and control_state.target is not None
                and abs(control_state.current - control_state.target)
                <= tolerance
            ):
                return
            if control_state is not None and control_state.activity is InstrumentActivity.MOVING:
                started = self._active_time()
            elif not warned and self._control_wait_timed_out(instrument_id, panel, started, "reach its target"):
                warned = True
            await self._interruptible_sleep(
                self.config.control_poll_interval_seconds
            )

    def _control_wait_timed_out(
        self,
        instrument_id: str,
        panel: InstrumentPanelConfig,
        started: float,
        action: str,
    ) -> bool:
        timeout = (
            panel.stability.timeout_seconds
            if panel.stability is not None
            else self.instruments.instrument_configs[
                instrument_id
            ].operation_timeout_seconds
        )
        elapsed = self._active_time() - started
        if elapsed < timeout:
            return False
        self.events.report(
            Severity.WARNING,
            instrument_id,
            "STABILITY_TIMEOUT",
            f"{panel.display_name} did not {action} within {elapsed:.1f} seconds",
        )
        self._check_control()
        return True

    def _check_requested_targets_available(self) -> None:
        """检查本轮 SEQ 已下发目标的通道是否在已连接的新鲜回读中丢失了目标。"""

        if not self._requested_targets:
            return
        latest = getattr(self.instruments, "latest", None)
        configs = getattr(self.instruments, "instrument_configs", None)
        if not isinstance(latest, dict) or not isinstance(configs, dict):
            return
        loss_count_getter = getattr(self.instruments, "target_loss_count", None)
        now = time.monotonic()
        for panel_key, requested_value in self._requested_targets.items():
            if "." not in panel_key:
                continue
            instrument_id, panel_id = panel_key.split(".", 1)
            config = configs.get(instrument_id)
            if config is None:
                continue
            try:
                panel = config.panel(panel_id)
                display_name = panel.display_name
                control_id = panel.control_id
            except Exception:
                display_name = panel_key
                control_id = panel_id
            if callable(loss_count_getter):
                baseline = self._requested_target_loss_baselines.get(panel_key)
                if (
                    baseline is not None
                    and loss_count_getter(instrument_id, control_id) > baseline
                ):
                    raise InstrumentError(
                        f"{display_name} stopped reporting its target",
                        "CONTROL_TARGET_UNAVAILABLE",
                        panel_key,
                    )
            self._check_target_write_version(
                instrument_id,
                control_id,
                panel_key,
                display_name,
                requested_value,
                self._requested_target_write_versions.get(panel_key),
            )
            snapshot = latest.get(instrument_id)
            if (
                snapshot is None
                or not snapshot.connected
                or snapshot.activity is InstrumentActivity.FAULT
                or snapshot.stability is StabilityState.STALE
                or now - snapshot.timestamp > config.stale_after_seconds
            ):
                continue
            state = snapshot.controls.get(panel_id)
            if (
                state is None
                or state.activity is InstrumentActivity.FAULT
                or state.stability is StabilityState.STALE
                or state.target_pending_readback
                or state.hold_unconfirmed
            ):
                continue
            if state.target is None:
                raise InstrumentError(
                    f"{display_name} stopped reporting its target",
                    "CONTROL_TARGET_UNAVAILABLE",
                    panel_key,
                )

    async def _checkpoint(self) -> None:
        """统一等待用户 Pause 和 primary 仪表恢复，并随时响应 Stop/Error。

        先检查 Stop，再等待 pause gate，gate 打开后再检查一次，避免 Stop 与 Resume
        竞态漏过。主仪表恢复期间每 100 ms 检查 Stop；整段恢复等待累计到
        ``_instrument_wait_total``，不消耗 Settle/Wait/Scan Time 的逻辑时限。
        """

        while True:
            self._check_control()
            await self._pause_gate.wait()
            self._check_control()
            self._check_requested_targets_available()
            self._check_confirmed_targets()
            control_ready = bool(
                getattr(self.instruments, "control_ready", True)
            )
            if control_ready:
                if self._waiting_for_instruments:
                    self._waiting_for_instruments = False
                    self._publish(
                        "Primary instrument communication restored"
                    )
                if self._delay_target_monitor is not None:
                    self._confirm_targets_snapshot(self._delay_target_monitor)
                return
            if not self._waiting_for_instruments:
                self._waiting_for_instruments = True
                reason_callback = getattr(
                    self.instruments,
                    "control_block_reason",
                    None,
                )
                reason = (
                    reason_callback()
                    if callable(reason_callback)
                    else None
                )
                self._publish(
                    "Waiting for primary instrument recovery"
                    + (f": {reason}" if reason else "")
                )
            wait_started = time.monotonic()
            try:
                while (
                    self._pause_gate.is_set()
                    and not bool(
                        getattr(
                            self.instruments,
                            "control_ready",
                            True,
                        )
                    )
                ):
                    self._check_control()
                    self._check_requested_targets_available()
                    self._check_confirmed_targets()
                    await asyncio.sleep(0.1)
            finally:
                self._instrument_wait_total += max(
                    0.0,
                    time.monotonic() - wait_started,
                )

    def _ensure_sequence_write_allowed(self) -> None:
        """在取得仪表锁后、实际下发硬件写指令前复核 Stop/Error/Pause/就绪态与目标有效性。"""

        self._check_control()
        self._check_requested_targets_available()
        self._check_confirmed_targets()
        if not self._pause_gate.is_set() or not bool(
            getattr(self.instruments, "control_ready", True)
        ):
            raise _SequenceWriteDeferred()

    async def _run_sequence_instrument_write(
        self,
        action: Callable[[], Awaitable[_WriteResult]],
    ) -> _WriteResult:
        """把 SEQ 仪表写入包在检查点与持锁后守卫内，避免排队期间 Stop/Pause 后仍下发。"""

        set_guard = getattr(self.instruments, "set_sequence_write_guard", None)
        while True:
            await self._checkpoint()
            if callable(set_guard):
                set_guard(self._ensure_sequence_write_allowed)
            try:
                return await action()
            except _SequenceWriteDeferred:
                continue
            finally:
                if callable(set_guard):
                    set_guard(None)

    def _check_control(self) -> None:
        """在当前协程栈中同步抛出已请求的 Stop/Error。"""

        if self._abort_requested:
            raise SequenceAbort(self._abort_message)

    async def _interruptible_sleep(self, seconds: float) -> None:
        """按活动逻辑时间等待，最长约 100 ms 响应 Pause/Stop/仪表失联。"""

        deadline = self._active_time() + max(0.0, seconds)
        while True:
            await self._checkpoint()
            remaining = deadline - self._active_time()
            if remaining <= 0:
                return
            await asyncio.sleep(min(0.1, remaining))

    async def _sleep_until(self, deadline: float) -> None:
        await self._interruptible_sleep(max(0.0, deadline - self._active_time()))

    def _active_time(self) -> float:
        """返回扣除 Pause 与主仪表恢复等待后的单调逻辑时间。

        使用 ``time.monotonic`` 避免系统时钟校时影响实验时限。当前仍在进行的 Pause
        单独即时扣除，已结束 Pause 和仪表等待使用累计值扣除。
        """

        now = time.monotonic()
        current_pause = (
            max(0.0, now - self._paused_at)
            if self._paused_at is not None
            else 0.0
        )
        return (
            now
            - self._paused_total
            - current_pause
            - self._instrument_wait_total
        )

    def _finish_pause(self) -> None:
        """把当前 Pause 结算进累计量；可重复调用。"""

        if self._paused_at is None:
            return
        self._paused_total += max(0.0, time.monotonic() - self._paused_at)
        self._paused_at = None

    def _publish(self, message: str) -> None:
        self.progress_callback(RunProgress(
            state=self.state,
            step_path=self._current_path,
            message=message,
            completed_steps=self._completed_steps,
            total_steps=self._total_steps,
            command_id=self._current_command_id,
        ))

    @staticmethod
    def _linspace(start: float, stop: float, steps: int) -> list[float]:
        if steps <= 1:
            return [start]
        scale = max(abs(start), abs(stop), 1.0)
        points: list[float] = []
        for index in range(steps):
            if index == 0:
                value = start
            elif index == steps - 1:
                value = stop
            else:
                value = start + (stop - start) * index / (steps - 1)
                if abs(value) <= 1e-14 * scale:
                    value = 0.0
            points.append(0.0 if value == 0.0 else value)
        return points

    @staticmethod
    def _logspace(start: float, stop: float, steps: int) -> list[float]:
        if start == 0.0 or stop == 0.0 or (start > 0.0) != (stop > 0.0):
            raise ValueError("Log scan requires non-zero Start and Stop with the same sign")
        if steps <= 1:
            return [start]
        sign = -1.0 if start < 0.0 else 1.0
        log_a = math.log(abs(start))
        log_b = math.log(abs(stop))
        points: list[float] = []
        for index in range(steps):
            if index == 0:
                value = start
            elif index == steps - 1:
                value = stop
            else:
                value = sign * math.exp(log_a + (log_b - log_a) * index / (steps - 1))
            points.append(value)
        return points
