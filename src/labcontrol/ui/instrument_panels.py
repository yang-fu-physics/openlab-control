"""由 System Instrument 清单选择的底部状态面板模板。"""

from __future__ import annotations

from collections.abc import Callable
import math
from typing import Any

from PySide6.QtCore import QObject, QPoint, Qt, Signal
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..config import (
    InstrumentConfig,
    InstrumentPanelConfig,
    InstrumentReadingConfig,
)
from ..units import rate_factor, rate_unit
from ..formatting import control_decimals, fixed_number
from ..instruments.frontend_api import InstrumentUIAPI
from ..instruments.manifest import SystemInstrumentDescriptor
from ..models import (
    InstrumentConnectionState,
    InstrumentKind,
    InstrumentSnapshot,
    StabilityState,
)
from ..package_support.loading import load_source_object
from ..sequence.model import SystemInstrumentCommandSpec
from .scaling import scaled, scaled_text


PANEL_MAX_HEIGHT = 106
HIGH_FIELD_WARNING_OE = 100.0

_FIELD_UNIT_TO_OE: dict[str, float] = {
    "oe": 1.0,
    "G": 1.0,
    "gauss": 1.0,
    "koe": 1000.0,
    "kG": 1000.0,
    "T": 10000.0,
    "tesla": 10000.0,
    "mt": 10.0,
    "ut": 0.01,
    "µt": 0.01,
}

_EXPLICIT_FIELD_UNIT_TO_OE: dict[str, float] = {
    **_FIELD_UNIT_TO_OE,
    "g": 1.0,
    "kg": 1000.0,
    "t": 10000.0,
}


def field_magnitude_oe(
    value: float | None,
    unit: str,
    *,
    allow_case_insensitive: bool = False,
) -> float | None:
    """把磁场读数的绝对值换算为 Oe；单位未知或读数无效时返回 None。"""

    if value is None or not math.isfinite(value):
        return None
    symbol = unit.strip()
    # 默认严格区分 G/kG/T 与质量单位 g/kg/t；明确指定 field 角色时保留大小写兼容。
    table = (
        _EXPLICIT_FIELD_UNIT_TO_OE
        if allow_case_insensitive
        else _FIELD_UNIT_TO_OE
    )
    factor = table.get(symbol)
    if factor is None:
        factor = table.get(symbol.lower())
    if factor is None:
        return None
    return abs(float(value)) * factor


class ControllerPanel(QFrame):
    """显示温度或磁场的当前值、目标、速率和稳定状态。"""

    controlRequested = Signal(str, str)

    def __init__(
        self,
        config: InstrumentConfig,
        panel: InstrumentPanelConfig,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self.panel = panel
        self.reading = config.reading(panel.reading)
        self.high_field_active = False
        self.setObjectName("instrumentPanel")
        self.setMinimumWidth(scaled(205))
        self.setMaximumHeight(scaled(PANEL_MAX_HEIGHT))
        self.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Preferred,
        )
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        layout = _panel_layout(self)
        (
            self.title_label,
            self.field_warning_label,
            self.state_label,
        ) = _controller_panel_header(
            layout,
            panel.display_name,
        )
        body = _panel_body(layout)
        self.value_label = _value_label(body)
        self.detail_label = _detail_label(
            body,
            "Double-click to control",
        )
        self._set_state_style("disconnected")

    def update_snapshot(self, snapshot: InstrumentSnapshot) -> None:
        if not snapshot.connected:
            self.high_field_active = False
            self.field_warning_label.setVisible(False)
            self.value_label.setText("—")
            self.state_label.setText(_connection_state_text(snapshot))
            self.detail_label.setText(
                snapshot.message
                or (
                    "Instrument communication unavailable"
                )
            )
            self._set_state_style(snapshot.connection_state.value)
            return

        kind = {
            "sample_temp": InstrumentKind.TEMPERATURE,
            "field": InstrumentKind.FIELD,
        }.get(self.panel.role, snapshot.kind)
        precision = (
            self.reading.decimals
            if self.reading.decimals is not None
            else control_decimals(kind, self.reading.unit)
        )
        state = snapshot.controls[self.panel.id]
        current = (
            "—"
            if state.current is None
            else f"{fixed_number(state.current, precision)} {self.reading.unit}"
        )
        target = (
            "—"
            if state.target is None
            else f"{fixed_number(state.target, precision)} {self.reading.unit}"
        )
        rate = (
            "—"
            if state.rate_per_minute is None
            else f"{fixed_number(state.rate_per_minute / rate_factor(self.reading.unit), precision)} "
            f"{rate_unit(self.reading.unit)}"
        )
        self.value_label.setText(current)
        detail = f"Target {target}"
        if state.rate_per_minute is not None:
            detail += f"  ·  {rate}"
        self.detail_label.setText(detail)
        self.state_label.setText(
            {
                StabilityState.STABLE: "Stable",
                StabilityState.SETTLING: "Settling",
                StabilityState.MOVING: "Moving",
                StabilityState.TIMED_OUT: "Timed Out",
                StabilityState.STALE: "Stale",
            }.get(state.stability, state.activity.value)
        )
        mag_oe = field_magnitude_oe(
            state.current,
            self.reading.unit,
            allow_case_insensitive=self.panel.role == "field",
        )
        high_field = mag_oe is not None and mag_oe > HIGH_FIELD_WARNING_OE
        self.high_field_active = high_field
        self.field_warning_label.setVisible(high_field)
        self._set_state_style(state.stability.value, high_field=high_field)

    def mouseDoubleClickEvent(
        self,
        event: QMouseEvent,
    ) -> None:  # noqa: N802
        if (
            event.button() == Qt.MouseButton.LeftButton
        ):
            self.controlRequested.emit(self.config.id, self.panel.id)
        super().mouseDoubleClickEvent(event)

    def _set_state_style(
        self,
        state: str,
        *,
        high_field: bool = False,
    ) -> None:
        self.setStyleSheet(
            _instrument_panel_style(
                state,
                show_badge=True,
                high_field=high_field,
            )
        )


class ReadoutPanel(QFrame):
    """直接显示一个只读值，不添加标题栏或状态说明。"""

    def __init__(
        self,
        reading: InstrumentReadingConfig,
        main_reading: str | None = None,
        title: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.reading = reading
        self.main_reading = main_reading or reading.key
        self.high_field_active = False
        self.setObjectName("instrumentPanel")
        self.setMinimumWidth(scaled(205))
        self.setMaximumHeight(scaled(PANEL_MAX_HEIGHT))
        self.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Preferred,
        )
        self.setCursor(Qt.CursorShape.ArrowCursor)

        layout = _panel_layout(self)
        self.title_label = _panel_title(
            layout,
            title or reading.display_name,
        )
        body = _panel_body(layout)
        body.addStretch(1)
        self.value_label = QLabel("—")
        self.value_label.setObjectName("panelValue")
        self.value_label.setAlignment(
            Qt.AlignmentFlag.AlignLeft
            | Qt.AlignmentFlag.AlignVCenter
        )
        body.addWidget(self.value_label)
        body.addStretch(1)
        self._set_state_style("disconnected")

    def update_snapshot(self, snapshot: InstrumentSnapshot) -> None:
        if not snapshot.connected:
            self.high_field_active = False
            self.value_label.setText("—")
            self.setToolTip(snapshot.message)
            self._set_state_style(snapshot.connection_state.value)
            return
        self.setToolTip("")
        decimals = (
            self.reading.decimals
            if self.reading.decimals is not None
            else 3
        )
        value = (
            snapshot.current
            if self.reading.key == self.main_reading
            else (
                None
                if self.reading.key not in snapshot.metrics
                else snapshot.metrics[self.reading.key].value
            )
        )
        self.value_label.setText(
            _formatted_reading(
                value,
                self.reading.unit,
                decimals,
            )
        )
        mag_oe = (
            field_magnitude_oe(float(value), self.reading.unit)
            if isinstance(value, (int, float))
            and not isinstance(value, bool)
            else None
        )
        high_field = mag_oe is not None and mag_oe > HIGH_FIELD_WARNING_OE
        self.high_field_active = high_field
        self._set_state_style(
            "stable" if value is not None else "stale",
            high_field=high_field,
        )

    def _set_state_style(
        self,
        state: str,
        *,
        high_field: bool = False,
    ) -> None:
        self.setStyleSheet(
            _instrument_panel_style(state, high_field=high_field)
        )


class ReadoutGridPanel(QFrame):
    """在一个 2×2 面板内直接显示一至四个读数。"""

    def __init__(
        self,
        readings: tuple[InstrumentReadingConfig, ...],
        main_reading: str,
        title: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        if not 1 <= len(readings) <= 4:
            raise ValueError(
                "A readout grid panel requires one to four readings"
            )
        self.readings = readings
        self.main_reading = main_reading
        self.high_field_active = False
        self.name_labels: dict[str, QLabel] = {}
        self.value_labels: dict[str, QLabel] = {}
        self.setObjectName("instrumentPanel")
        self.setMinimumWidth(scaled(280))
        self.setMaximumHeight(scaled(PANEL_MAX_HEIGHT))
        self.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Preferred,
        )
        self.setCursor(Qt.CursorShape.ArrowCursor)

        layout = _panel_layout(self)
        self.title_label = _panel_title(layout, title)
        body = _panel_body(layout)
        readings_layout = QGridLayout()
        readings_layout.setContentsMargins(0, 0, 0, 0)
        readings_layout.setHorizontalSpacing(scaled(10))
        readings_layout.setVerticalSpacing(scaled(2))
        for index, reading in enumerate(readings):
            cell = QWidget(self)
            cell_layout = QVBoxLayout(cell)
            cell_layout.setContentsMargins(
                scaled(2),
                0,
                scaled(2),
                0,
            )
            cell_layout.setSpacing(0)
            name_label = QLabel(reading.display_name)
            name_label.setObjectName("readoutName")
            name_label.setAlignment(Qt.AlignmentFlag.AlignLeft)
            value_label = QLabel("—")
            value_label.setObjectName("readoutValue")
            value_label.setAlignment(Qt.AlignmentFlag.AlignLeft)
            cell_layout.addWidget(name_label)
            cell_layout.addWidget(value_label)
            readings_layout.addWidget(cell, index // 2, index % 2)
            self.name_labels[reading.key] = name_label
            self.value_labels[reading.key] = value_label
        readings_layout.setColumnStretch(0, 1)
        readings_layout.setColumnStretch(1, 1)
        readings_layout.setRowStretch(0, 1)
        readings_layout.setRowStretch(1, 1)
        body.addLayout(readings_layout)
        self._set_state_style("disconnected")

    def update_snapshot(self, snapshot: InstrumentSnapshot) -> None:
        if not snapshot.connected:
            for value_label in self.value_labels.values():
                value_label.setText("—")
            self.high_field_active = False
            self.setToolTip(snapshot.message)
            self._set_state_style(snapshot.connection_state.value)
            return
        self.setToolTip("")
        has_reading = False
        high_field = False
        for reading in self.readings:
            if reading.key == self.main_reading:
                value = snapshot.current
                decimals = (
                    reading.decimals
                    if reading.decimals is not None
                    else 3
                )
            else:
                metric = snapshot.metrics.get(reading.key)
                value = None if metric is None else metric.value
                decimals = reading.decimals
            self.value_labels[reading.key].setText(
                _formatted_reading(value, reading.unit, decimals)
            )
            mag_oe = (
                field_magnitude_oe(float(value), reading.unit)
                if isinstance(value, (int, float))
                and not isinstance(value, bool)
                else None
            )
            if mag_oe is not None and mag_oe > HIGH_FIELD_WARNING_OE:
                high_field = True
            has_reading = has_reading or value is not None
        self.high_field_active = high_field
        self._set_state_style(
            "stable" if has_reading else "stale",
            high_field=high_field,
        )

    def _set_state_style(
        self,
        state: str,
        *,
        high_field: bool = False,
    ) -> None:
        self.setStyleSheet(
            _instrument_panel_style(state, high_field=high_field)
        )


class SwitchPanel(QFrame):
    """显示一个开关状态，并调用该仪表声明的无参数指令。"""

    actionRequested = Signal(str, str)

    def __init__(
        self,
        config: InstrumentConfig,
        panel: InstrumentPanelConfig,
        commands: tuple[SystemInstrumentCommandSpec, ...],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        if not commands:
            raise ValueError("A switch panel requires at least one command")
        self.config = config
        self.panel = panel
        self.reading = config.reading(panel.reading)
        self.buttons: dict[str, QPushButton] = {}
        self._actions_enabled = True
        self._connected = False
        self.setObjectName("instrumentPanel")
        self.setMinimumWidth(scaled(265))
        self.setMaximumHeight(scaled(PANEL_MAX_HEIGHT))
        self.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Preferred,
        )

        layout = _panel_layout(self)
        self.title_label, self.state_label = _panel_header(
            layout,
            panel.display_name,
        )
        body = _panel_body(layout)
        button_row = QHBoxLayout()
        button_row.setContentsMargins(0, 0, 0, 0)
        button_row.setSpacing(scaled(5))
        for command in commands:
            button = QPushButton(command.label)
            button.clicked.connect(
                lambda checked=False, command_id=command.command_id: (
                    self.actionRequested.emit(config.id, command_id)
                )
            )
            button.setEnabled(False)
            button_row.addWidget(button)
            self.buttons[command.command_id] = button
        if len(commands) <= 2:
            body.addStretch(1)
            inline_row = QHBoxLayout()
            inline_row.setContentsMargins(0, 0, 0, 0)
            inline_row.setSpacing(scaled(10))
            self.value_label = QLabel("—")
            self.value_label.setObjectName("panelValue")
            self.value_label.setAlignment(
                Qt.AlignmentFlag.AlignLeft
                | Qt.AlignmentFlag.AlignVCenter
            )
            inline_row.addWidget(self.value_label)
            inline_row.addStretch(1)
            inline_row.addLayout(button_row)
            body.addLayout(inline_row)
            body.addStretch(1)
        else:
            self.value_label = _value_label(body)
            body.addLayout(button_row)
        self._set_state_style("disconnected")

    def set_actions_enabled(self, enabled: bool) -> None:
        self._actions_enabled = enabled
        for button in self.buttons.values():
            button.setEnabled(enabled and self._connected)

    def update_snapshot(self, snapshot: InstrumentSnapshot) -> None:
        self._connected = snapshot.connected
        for button in self.buttons.values():
            button.setEnabled(
                self._actions_enabled and self._connected
            )
        if not snapshot.connected:
            self.value_label.setText("—")
            self.state_label.setText(_connection_state_text(snapshot))
            self.setToolTip(snapshot.message)
            self._set_state_style(snapshot.connection_state.value)
            return
        self.setToolTip("")
        value = _snapshot_reading(
            snapshot,
            self.reading.key,
            self.config.main_reading,
        )
        if value is None:
            self.value_label.setText("—")
            self.state_label.setText("No Reading")
            self._set_state_style("stale")
            return
        self.value_label.setText(
            "On"
            if value is True or value == 1.0
            else "Off"
            if value is False or value == 0.0
            else str(value)
        )
        self.state_label.setText("Monitoring")
        self._set_state_style("stable")

    def _set_state_style(self, state: str) -> None:
        self.setStyleSheet(
            _instrument_panel_style(state, show_badge=True)
        )


class CustomPanel(QFrame):
    """承载 System Instrument 驱动在 ``frontend.py`` 提供的自定义底部卡片。"""

    setupRequested = Signal(str)

    def __init__(
        self,
        config: InstrumentConfig,
        panel: InstrumentPanelConfig,
        descriptor: SystemInstrumentDescriptor | None,
        api: InstrumentUIAPI | None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self.panel = panel
        self.api = api
        self.content: QWidget | None = None
        self._actions_enabled = True
        self._connected = False
        self.setObjectName("instrumentPanel")
        self.setMinimumWidth(scaled(220))
        self.setMaximumHeight(scaled(PANEL_MAX_HEIGHT))
        self.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Preferred,
        )

        layout = _panel_layout(self)
        self.title_label, self.state_label = _panel_header(
            layout,
            panel.display_name,
        )
        body = _panel_body(layout)

        if api is not None:
            api.setupRequested.connect(self.setupRequested)

        error_message = ""
        if descriptor is None or not panel.widget:
            error_message = f"Custom panel {panel.id!r} has no widget entry point."
        elif api is None:
            error_message = f"Custom panel {panel.id!r} requires a runtime UI bridge."
        else:
            try:
                loaded = load_source_object(
                    descriptor.path,
                    panel.widget,
                    f"instrument_panel_{descriptor.id}_{config.id}_{panel.id}",
                )
                if not isinstance(loaded, type):
                    raise TypeError(f"{panel.widget} is not a class")
                widget: Any = loaded(api)
                if not isinstance(widget, QWidget):
                    raise TypeError(f"{panel.widget} must return a QWidget")
                if not callable(getattr(widget, "update_snapshot", None)):
                    raise TypeError(
                        f"{panel.widget} must implement update_snapshot(snapshot)"
                    )
                self.content = widget
                body.addWidget(widget, 1)
            except Exception as exc:
                error_message = f"Failed to load custom panel: {exc}"

        if error_message:
            fallback = _detail_label(body, error_message)
            fallback.setToolTip(error_message)
        self._set_state_style("disconnected")

    def set_actions_enabled(self, enabled: bool) -> None:
        self._actions_enabled = bool(enabled)
        if self.api is not None:
            self.api.set_runtime_editable(self._actions_enabled)
        setter = (
            getattr(self.content, "set_actions_enabled", None)
            if self.content is not None
            else None
        )
        if callable(setter):
            setter(bool(self._actions_enabled and self._connected))

    def update_snapshot(self, snapshot: InstrumentSnapshot) -> None:
        was_connected = self._connected
        self._connected = bool(snapshot.connected)
        if self.api is not None:
            self.api.update_snapshot(snapshot)
        if not snapshot.connected:
            self.state_label.setText(_connection_state_text(snapshot))
            self.setToolTip(snapshot.message)
            self._set_state_style(snapshot.connection_state.value)
        else:
            self.state_label.setText("Connected")
            self.setToolTip("")
            self._set_state_style("stable")
        if self.content is not None:
            self.content.update_snapshot(snapshot)
            if self._connected != was_connected:
                setter = getattr(self.content, "set_actions_enabled", None)
                if callable(setter):
                    setter(bool(self._actions_enabled and self._connected))

    def _set_state_style(self, state: str) -> None:
        self.setStyleSheet(_instrument_panel_style(state, show_badge=True))


class InstrumentPanelHost(QWidget):
    """按全局顺序创建面板，并把物理实例快照扇出到全部面板。"""

    controlRequested = Signal(str, str)
    actionRequested = Signal(str, str)
    setupRequested = Signal(str)

    def __init__(
        self,
        instruments: tuple[InstrumentConfig, ...],
        panels: tuple[InstrumentPanelConfig, ...],
        instrument_commands: tuple[
            SystemInstrumentCommandSpec,
            ...,
        ] = (),
        parent: QWidget | None = None,
        *,
        descriptors: tuple[SystemInstrumentDescriptor, ...] = (),
        ui_api_factory: Callable[[InstrumentConfig, QObject | None], InstrumentUIAPI] | None = None,
    ) -> None:
        super().__init__(parent)
        instrument_by_id = {
            instrument.id: instrument for instrument in instruments
        }
        descriptors_by_id = {
            descriptor.id: descriptor for descriptor in descriptors
        }
        self.panels: dict[
            str,
            ControllerPanel
            | ReadoutPanel
            | ReadoutGridPanel
            | SwitchPanel
            | CustomPanel,
        ] = {}
        self._panels_by_instrument: dict[
            str,
            list[
                ControllerPanel
                | ReadoutPanel
                | ReadoutGridPanel
                | SwitchPanel
                | CustomPanel
            ],
        ] = {}
        self._row = QHBoxLayout(self)
        self.setObjectName("instrumentPanelHost")
        self.setStyleSheet(
            "QWidget#instrumentPanelHost { "
            "background-color: #eceff3; border: none; "
            "border-top: 1px solid #cfd7e0; }"
        )
        self._row.setContentsMargins(
            scaled(6),
            scaled(4),
            scaled(6),
            scaled(4),
        )
        self._row.setSpacing(scaled(6))
        self._row.addStretch(1)
        self.setSizePolicy(
            QSizePolicy.Policy.MinimumExpanding,
            QSizePolicy.Policy.Preferred,
        )

        for panel_config in panels:
            instrument = instrument_by_id[panel_config.instrument_id]
            descriptor = descriptors_by_id.get(instrument.backend)
            if panel_config.template == "controller":
                panel: Any = ControllerPanel(
                    instrument,
                    panel_config,
                    self,
                )
                panel.controlRequested.connect(self.controlRequested)
            elif panel_config.template == "readout":
                panel = ReadoutPanel(
                    instrument.reading(panel_config.readings[0]),
                    instrument.main_reading,
                    panel_config.display_name,
                    parent=self,
                )
            elif panel_config.template == "readout_grid":
                panel = ReadoutGridPanel(
                    tuple(
                        instrument.reading(key)
                        for key in panel_config.readings
                    ),
                    instrument.main_reading,
                    panel_config.display_name,
                    self,
                )
            elif panel_config.template == "switch":
                panel = SwitchPanel(
                    instrument,
                    panel_config,
                    tuple(
                        command
                        for command in instrument_commands
                        if command.instrument_id == instrument.id
                        and command.command_id in panel_config.commands
                    ),
                    self,
                )
                panel.actionRequested.connect(self.actionRequested)
            elif panel_config.template == "custom":
                api = (
                    ui_api_factory(instrument, self)
                    if ui_api_factory is not None
                    else None
                )
                panel = CustomPanel(
                    instrument,
                    panel_config,
                    descriptor,
                    api,
                    self,
                )
                panel.setupRequested.connect(self.setupRequested)
            else:
                raise ValueError(
                    f"Unknown instrument panel template: {panel_config.template}"
                )
            if descriptor is not None and descriptor.setup_widget:
                panel.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
                panel.customContextMenuRequested.connect(
                    lambda pos, target_panel=panel, inst_id=instrument.id: (
                        self._show_panel_context_menu(target_panel, inst_id, pos)
                    )
                )
            self.panels[panel_config.key] = panel
            self._panels_by_instrument.setdefault(
                instrument.id,
                [],
            ).append(panel)
            self._row.insertWidget(self._row.count() - 1, panel)

    def _show_panel_context_menu(
        self,
        panel: QWidget,
        instrument_id: str,
        position: QPoint,
    ) -> None:
        menu = QMenu(panel)
        setup_action = menu.addAction("Instrument Setup…")
        setup_action.triggered.connect(
            lambda _checked=False, inst_id=instrument_id: self.setupRequested.emit(inst_id)
        )
        menu.exec(panel.mapToGlobal(position))

    def update_snapshot(self, snapshot: InstrumentSnapshot) -> None:
        for panel in self._panels_by_instrument.get(
            snapshot.instrument_id,
            (),
        ):
            panel.update_snapshot(snapshot)

    def set_actions_enabled(self, enabled: bool) -> None:
        for panel in self.panels.values():
            if isinstance(panel, (SwitchPanel, CustomPanel)):
                panel.set_actions_enabled(enabled)


def _panel_layout(panel: QFrame) -> QVBoxLayout:
    layout = QVBoxLayout(panel)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    return layout


def _panel_header_layout(layout: QVBoxLayout) -> QHBoxLayout:
    header = QFrame()
    header.setObjectName("panelHeader")
    header.setMinimumHeight(scaled(24))
    header_layout = QHBoxLayout(header)
    header_layout.setContentsMargins(
        scaled(8),
        scaled(2),
        scaled(8),
        scaled(2),
    )
    header_layout.setSpacing(scaled(6))
    layout.addWidget(header)
    return header_layout


def _panel_header(
    layout: QVBoxLayout,
    title: str,
) -> tuple[QLabel, QLabel]:
    header = _panel_header_layout(layout)
    title_label = QLabel(title)
    title_label.setObjectName("panelTitle")
    state_label = QLabel("Disconnected")
    state_label.setObjectName("stateBadge")
    state_label.setAlignment(Qt.AlignmentFlag.AlignRight)
    header.addWidget(title_label)
    header.addStretch(1)
    header.addWidget(state_label)
    return title_label, state_label


def _controller_panel_header(
    layout: QVBoxLayout,
    title: str,
) -> tuple[QLabel, QLabel, QLabel]:
    header = _panel_header_layout(layout)
    title_label = QLabel(title)
    title_label.setObjectName("panelTitle")
    warning_label = QLabel("⚠ >100 Oe")
    warning_label.setObjectName("fieldWarningBadge")
    warning_label.setVisible(False)
    warning_label.setToolTip("Magnetic field exceeds 100 Oe")
    state_label = QLabel("Disconnected")
    state_label.setObjectName("stateBadge")
    state_label.setAlignment(Qt.AlignmentFlag.AlignRight)
    header.addWidget(title_label)
    header.addStretch(1)
    header.addWidget(warning_label)
    header.addWidget(state_label)
    return title_label, warning_label, state_label


def _panel_title(layout: QVBoxLayout, title: str) -> QLabel:
    header = _panel_header_layout(layout)
    label = QLabel(title)
    label.setObjectName("panelTitle")
    header.addWidget(label)
    header.addStretch(1)
    return label


def _panel_body(layout: QVBoxLayout) -> QVBoxLayout:
    body = QFrame()
    body.setObjectName("panelBody")
    body_layout = QVBoxLayout(body)
    body_layout.setContentsMargins(
        scaled(8),
        scaled(4),
        scaled(8),
        scaled(4),
    )
    body_layout.setSpacing(scaled(2))
    layout.addWidget(body, 1)
    return body_layout


def _value_label(layout: QVBoxLayout) -> QLabel:
    label = QLabel("—")
    label.setObjectName("panelValue")
    label.setAlignment(
        Qt.AlignmentFlag.AlignLeft
        | Qt.AlignmentFlag.AlignVCenter
    )
    layout.addWidget(label)
    return label


def _detail_label(layout: QVBoxLayout, text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("panelDetail")
    label.setAlignment(Qt.AlignmentFlag.AlignLeft)
    label.setWordWrap(True)
    layout.addWidget(label)
    return label


def _connection_state_text(snapshot: InstrumentSnapshot) -> str:
    return {
        InstrumentConnectionState.STARTING: "Starting",
        InstrumentConnectionState.RECONNECTING: "Reconnecting",
        InstrumentConnectionState.FAULTED: "Faulted",
        InstrumentConnectionState.DISCONNECTED: "Disconnected",
    }.get(snapshot.connection_state, "Disconnected")


def _formatted_reading(
    value: float | int | str | bool | None,
    unit: str,
    decimals: int | None,
) -> str:
    if value is None:
        text = "—"
    elif isinstance(value, bool):
        text = "On" if value else "Off"
    elif isinstance(value, (int, float)):
        text = (
            fixed_number(float(value), decimals)
            if decimals is not None
            else f"{value:.9g}"
        )
    else:
        text = str(value)
    return text + (f" {unit}" if unit and value is not None else "")


def _snapshot_reading(
    snapshot: InstrumentSnapshot,
    reading_key: str,
    main_reading: str,
) -> float | int | str | bool | None:
    """从一份物理实例快照读取指定面板值。"""

    if reading_key == main_reading:
        return snapshot.current
    metric = snapshot.metrics.get(reading_key)
    return None if metric is None else metric.value


def _instrument_panel_style(
    state: str,
    *,
    show_badge: bool = False,
    high_field: bool = False,
) -> str:
    """返回与主界面一致、并带清晰遥测层级的固定浅色样式。"""

    color, badge_background = {
        "stable": ("#238636", "#eaf7ef"),
        "settling": ("#9a6700", "#fff6df"),
        "moving": ("#2f6fbb", "#eaf2fb"),
        "timed_out": ("#cf222e", "#fdecec"),
        "stale": ("#9a6700", "#fff6df"),
        "starting": ("#6e7781", "#f0f2f4"),
        "reconnecting": ("#9a6700", "#fff6df"),
        "faulted": ("#cf222e", "#fdecec"),
        "disconnected": ("#6e7781", "#f0f2f4"),
    }.get(state, ("#6e7781", "#f0f2f4"))
    title_size = scaled_text(12, font_scale=1.0)
    value_size = scaled_text(21, font_scale=1.0)
    detail_size = scaled_text(11, font_scale=1.0)
    readout_name_size = scaled_text(10, font_scale=1.0)
    readout_size = scaled_text(13, font_scale=1.0)
    badge_size = scaled_text(11, font_scale=1.0)
    warn_badge_size = scaled_text(10, font_scale=1.0)
    radius = scaled(5)
    badge_radius = scaled(3)
    badge_horizontal_padding = scaled(6)
    is_fault_state = state in {"timed_out", "faulted", "disconnected", "reconnecting"}
    if high_field and not is_fault_state:
        card_bg = "#fff8e1"
        card_border = "#d97706"
        header_bg = "#fef0c7"
        header_border = "#f0c869"
        bottom_color = "#d97706"
        title_color = "#92400e"
    elif high_field and state in {"timed_out", "faulted"}:
        card_bg = "#fff7f5"
        card_border = "#cf222e"
        header_bg = "#fdecec"
        header_border = "#f2b8bc"
        bottom_color = "#cf222e"
        title_color = "#7a1c22"
    else:
        card_bg = "#ffffff"
        card_border = "#ced6e0"
        header_bg = "#f5f7fa"
        header_border = "#e2e7ee"
        bottom_color = "#d5dbe2" if show_badge else color
        title_color = "#475467"
    return (
        f"QFrame#instrumentPanel {{ background-color: {card_bg}; "
        f"border: 1px solid {card_border}; "
        f"border-bottom: 3px solid {bottom_color}; "
        f"border-radius: {radius}px; }}"
        "QFrame#instrumentPanel QFrame#panelHeader { "
        f"background-color: {header_bg}; border: none; "
        f"border-bottom: 1px solid {header_border}; }}"
        "QFrame#instrumentPanel QFrame#panelBody { "
        "background: transparent; border: none; }"
        "QFrame#instrumentPanel QLabel { background: transparent; "
        "border: none; color: #1f2328; }"
        f"QFrame#instrumentPanel QLabel#panelTitle {{ color: {title_color}; "
        f"font-size: {title_size}px; font-weight: bold; }}"
        "QFrame#instrumentPanel QLabel#fieldWarningBadge { "
        "color: #ffffff; background-color: #d97706; border: 1px solid #b45309; "
        f"border-radius: {badge_radius}px; padding: 0px {scaled(5)}px; "
        f"font-size: {warn_badge_size}px; font-weight: bold; }}"
        f"QFrame#instrumentPanel QLabel#stateBadge {{ color: {color}; "
        f"background-color: {badge_background}; border: 1px solid {color}; "
        f"border-radius: {badge_radius}px; padding: 0px {badge_horizontal_padding}px; "
        f"font-size: {badge_size}px; font-weight: bold; }}"
        f"QFrame#instrumentPanel QLabel#panelValue {{ color: #101828; "
        f"font-size: {value_size}px; font-weight: bold; "
        "font-family: Consolas; }"
        f"QFrame#instrumentPanel QLabel#panelDetail {{ color: #667085; "
        f"font-size: {detail_size}px; }}"
        f"QFrame#instrumentPanel QLabel#readoutName {{ color: #667085; "
        f"font-size: {readout_name_size}px; }}"
        f"QFrame#instrumentPanel QLabel#readoutValue {{ color: #101828; "
        f"font-size: {readout_size}px; font-weight: bold; "
        "font-family: Consolas; }"
        f"QFrame#instrumentPanel QPushButton {{ background: #f8fafc; "
        "color: #1f2328; border: 1px solid #c5ced8; border-radius: 4px; "
        f"font-size: {detail_size}px; padding: 3px 8px; }}"
        "QFrame#instrumentPanel QPushButton:hover { background: #eef3f8; border-color: #9fb0c3; }"
        "QFrame#instrumentPanel QPushButton:pressed { background: #e2e8f0; }"
        "QFrame#instrumentPanel QPushButton:disabled { color: #8c959f; "
        "background: #f1f3f5; border-color: #dce1e7; }"
    )


__all__ = [
    "ControllerPanel",
    "CustomPanel",
    "HIGH_FIELD_WARNING_OE",
    "InstrumentPanelHost",
    "PANEL_MAX_HEIGHT",
    "ReadoutPanel",
    "ReadoutGridPanel",
    "SwitchPanel",
    "field_magnitude_oe",
]
