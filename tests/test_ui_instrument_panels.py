from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QCheckBox, QFrame  # noqa: E402

from labcontrol.config import (  # noqa: E402
    InstrumentPanelConfig,
    InstrumentReadingConfig,
)
from labcontrol.models import (  # noqa: E402
    InstrumentActivity,
    InstrumentConnectionState,
    InstrumentControlState,
    InstrumentKind,
    InstrumentMetric,
    InstrumentSnapshot,
    LabEvent,
    Severity,
    StabilityState,
)
from labcontrol.sequence.model import (  # noqa: E402
    SPECS_BY_TYPE,
    CommandType,
    SystemInstrumentCommandSpec,
)
from labcontrol.ui.dialogs import (  # noqa: E402
    AlertDialog,
    CommandDialog,
    ManualControlDialog,
)
from labcontrol.ui.main_window import MainWindow  # noqa: E402
from labcontrol.ui.trend import TrendCanvas, TrendDialog  # noqa: E402
from tests.configuration_fixtures import load_simulated_config  # noqa: E402
from labcontrol.ui.instrument_panels import (  # noqa: E402
    HIGH_FIELD_WARNING_OE,
    PANEL_MAX_HEIGHT,
    ControllerPanel,
    InstrumentPanelHost,
    ReadoutGridPanel,
    ReadoutPanel,
    SwitchPanel,
    field_magnitude_oe,
)


class InstrumentPanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_monitor_readout_panel_is_display_only(self) -> None:
        config = load_simulated_config()
        instrument = config.instrument("second_stage")
        host = InstrumentPanelHost((instrument,), instrument.panels)
        panel = host.panels["second_stage.main"]
        self.assertIsInstance(panel, ReadoutPanel)
        emitted: list[str] = []
        host.controlRequested.connect(emitted.append)
        snapshot = InstrumentSnapshot(
            instrument_id="second_stage",
            display_name="2nd Stage",
            kind=InstrumentKind.MONITOR,
            timestamp=time.monotonic(),
            unit="K",
            current=4.2345,
            activity=InstrumentActivity.IDLE,
        )
        host.update_snapshot(snapshot)
        panel.show()
        QTest.mouseDClick(panel, Qt.MouseButton.LeftButton)
        self.assertEqual(emitted, [])
        self.assertEqual(panel.value_label.text(), "4.234 K")
        self.assertEqual(
            panel.title_label.text(),
            instrument.panel("main").display_name,
        )
        self.assertIsInstance(panel, QFrame)
        self.assertEqual(panel.minimumWidth(), 205)
        self.assertEqual(panel.maximumHeight(), PANEL_MAX_HEIGHT)
        self.assertEqual(
            panel.value_label.objectName(),
            "panelValue",
        )
        self.assertEqual(panel.title_label.objectName(), "panelTitle")
        self.assertFalse(hasattr(panel, "state_label"))
        self.assertFalse(hasattr(panel, "detail_label"))
        self.assertEqual(
            panel.findChildren(QFrame, "readoutCell"),
            [],
        )
        self.assertEqual(panel.cursor().shape(), Qt.CursorShape.ArrowCursor)
        trend = TrendCanvas()
        trend.add_snapshots({"second_stage": snapshot})
        self.assertEqual(len(trend.history["2nd Stage"]), 1)
        self.assertEqual(
            trend.history["2nd Stage"][0][0],
            snapshot.timestamp,
        )
        self.assertFalse(trend._redraw_timer.isActive())
        trend.close()
        host.close()

    def test_controller_auxiliary_readings_share_four_value_panel(self) -> None:
        config = load_simulated_config()
        base = config.instrument("temperature")
        auxiliary_panel = InstrumentPanelConfig(
            id="auxiliary",
            instrument_id=base.id,
            display_name="Auxiliary",
            template="readout_grid",
            enabled=True,
            order=2,
            readings=(
                "second_stage",
                "heater_output",
                "heater_range",
            ),
        )
        instrument = replace(
            base,
            readings=(
                base.reading(base.main_reading),
                InstrumentReadingConfig("second_stage", "2nd Stage", "K", 3),
                InstrumentReadingConfig("heater_output", "Heater", "%", 2),
                InstrumentReadingConfig("heater_range", "Range"),
            ),
            panels=(*base.panels, auxiliary_panel),
        )
        host = InstrumentPanelHost((instrument,), instrument.panels)
        panel = host.panels["temperature.main"]
        snapshot = InstrumentSnapshot(
            instrument_id="temperature",
            display_name="Temperature",
            kind=InstrumentKind.TEMPERATURE,
            timestamp=time.monotonic(),
            unit="K",
            current=4.2,
            target=4.0,
            rate_per_minute=1.0,
            controls={
                "main": InstrumentControlState(
                    current=4.2,
                    target=4.0,
                    rate_per_minute=1.0,
                )
            },
            metrics={
                "second_stage": InstrumentMetric(
                    "2nd Stage", 20.1254, "K", 3
                ),
                "heater_output": InstrumentMetric(
                    "Heater", 12.345, "%", 2
                ),
                "heater_range": InstrumentMetric("Range", "LOW"),
            },
        )
        host.update_snapshot(snapshot)

        self.assertEqual(
            list(host.panels),
            ["temperature.main", "temperature.auxiliary"],
        )
        readout = host.panels["temperature.auxiliary"]
        self.assertIsInstance(readout, ReadoutGridPanel)
        self.assertEqual(
            readout.value_labels["second_stage"].text(),
            "20.125 K",
        )
        self.assertEqual(
            readout.value_labels["heater_output"].text(),
            "12.35 %",
        )
        self.assertEqual(
            readout.value_labels["heater_range"].text(),
            "LOW",
        )
        self.assertEqual(panel.maximumHeight(), PANEL_MAX_HEIGHT)

        host.update_snapshot(
            InstrumentSnapshot(
                instrument_id="temperature",
                display_name="Temperature",
                kind=InstrumentKind.TEMPERATURE,
                timestamp=time.monotonic(),
                unit="K",
                connection_state=InstrumentConnectionState.DISCONNECTED,
            )
        )
        self.assertEqual(
            readout.value_labels["second_stage"].text(),
            "—",
        )
        self.assertEqual(len(host.panels), 2)
        host.close()

    def test_controller_uses_titled_explicit_auxiliary_sections(self) -> None:
        config = load_simulated_config()
        base = config.instrument("temperature")
        auxiliary = (
            "auxiliary_temperature",
            "loop_1_output",
            "loop_1_range",
            "loop_1_setpoint",
            "loop_1_ramping",
            "loop_2_output",
            "loop_2_setpoint",
            "loop_2_ramping",
        )
        temperature_panel_config = InstrumentPanelConfig(
            id="temperature_b",
            instrument_id=base.id,
            display_name="Temp B",
            template="readout",
            enabled=True,
            order=2,
            readings=("auxiliary_temperature",),
        )
        loop_1_panel_config = InstrumentPanelConfig(
            id="loop_1",
            instrument_id=base.id,
            display_name="Loop 1 - Temp A",
            template="readout_grid",
            enabled=True,
            order=3,
            readings=(
                "loop_1_output",
                "loop_1_range",
                "loop_1_setpoint",
                "loop_1_ramping",
            ),
        )
        loop_2_panel_config = InstrumentPanelConfig(
            id="loop_2",
            instrument_id=base.id,
            display_name="Loop 2 - Temp B",
            template="readout_grid",
            enabled=False,
            order=4,
            readings=(
                "loop_2_output",
                "loop_2_setpoint",
                "loop_2_ramping",
            ),
        )
        instrument = replace(
            base,
            readings=(
                base.reading(base.main_reading),
                InstrumentReadingConfig(
                    "auxiliary_temperature",
                    "Auxiliary Temperature",
                    "K",
                    3,
                ),
                InstrumentReadingConfig("loop_1_output", "Output", "%", 1),
                InstrumentReadingConfig("loop_1_range", "Range"),
                InstrumentReadingConfig("loop_1_setpoint", "Setpoint", "K", 3),
                InstrumentReadingConfig("loop_1_ramping", "Ramping"),
                InstrumentReadingConfig("loop_2_output", "Output 2", "%", 1),
                InstrumentReadingConfig("loop_2_setpoint", "Setpoint 2", "K", 3),
                InstrumentReadingConfig("loop_2_ramping", "Ramping 2"),
            ),
            panels=(
                *base.panels,
                temperature_panel_config,
                loop_1_panel_config,
                loop_2_panel_config,
            ),
        )
        host = InstrumentPanelHost(
            (instrument,),
            tuple(panel for panel in instrument.panels if panel.enabled),
        )
        host.update_snapshot(
            InstrumentSnapshot(
                instrument_id="temperature",
                display_name="Temperature",
                kind=InstrumentKind.TEMPERATURE,
                timestamp=time.monotonic(),
                unit="K",
                current=4.2,
                target=4.0,
                controls={
                    "main": InstrumentControlState(
                        current=4.2,
                        target=4.0,
                    )
                },
                metrics={
                    key: InstrumentMetric(
                        instrument.reading(key).display_name,
                        {
                            "auxiliary_temperature": 20.125,
                            "loop_1_output": 12.3,
                            "loop_1_range": 4,
                            "loop_1_setpoint": 4.0,
                            "loop_1_ramping": True,
                        }.get(key),
                        instrument.reading(key).unit,
                        instrument.reading(key).decimals,
                    )
                    for key in auxiliary
                },
            )
        )

        self.assertEqual(
            list(host.panels),
            [
                "temperature.main",
                "temperature.temperature_b",
                "temperature.loop_1",
            ],
        )
        temperature_panel = host.panels["temperature.temperature_b"]
        self.assertIsInstance(temperature_panel, ReadoutPanel)
        self.assertEqual(temperature_panel.title_label.text(), "Temp B")
        self.assertEqual(temperature_panel.value_label.text(), "20.125 K")
        loop_1_panel = host.panels["temperature.loop_1"]
        self.assertIsInstance(loop_1_panel, ReadoutGridPanel)
        self.assertEqual(loop_1_panel.title_label.text(), "Loop 1 - Temp A")
        self.assertEqual(
            loop_1_panel.value_labels["loop_1_ramping"].text(),
            "On",
        )
        self.assertNotIn("temperature.loop_2", host.panels)
        controller = host.panels["temperature.main"]
        self.assertEqual(controller.detail_label.text(), "Target 4.000 K")
        host.close()

    def test_explicit_readout_grids_keep_fifth_value_to_the_right(self) -> None:
        config = load_simulated_config()
        base = config.instrument("second_stage")
        first_config = replace(
            base.panel("main"),
            template="readout_grid",
            readings=("value", "a", "b", "c"),
        )
        second_config = InstrumentPanelConfig(
            id="remaining",
            instrument_id=base.id,
            display_name="Remaining",
            template="readout_grid",
            enabled=True,
            order=4,
            readings=("d",),
        )
        instrument = replace(
            base,
            readings=(
                base.reading(base.main_reading),
                InstrumentReadingConfig("a", "A", "K", 1),
                InstrumentReadingConfig("b", "B", "K", 1),
                InstrumentReadingConfig("c", "C", "K", 1),
                InstrumentReadingConfig("d", "D", "K", 1),
            ),
            panels=(first_config, second_config),
        )
        host = InstrumentPanelHost((instrument,), instrument.panels)
        first = host.panels["second_stage.main"]
        second = host.panels["second_stage.remaining"]

        self.assertEqual(
            list(first.value_labels),
            ["value", "a", "b", "c"],
        )
        self.assertEqual(list(second.value_labels), ["d"])
        self.assertLess(host._row.indexOf(first), host._row.indexOf(second))
        self.assertEqual(host._row.count(), len(host.panels) + 1)
        self.assertIsNotNone(
            host._row.itemAt(host._row.count() - 1).spacerItem()
        )
        host.close()

    def test_single_readout_does_not_display_auxiliary_readings(self) -> None:
        config = load_simulated_config()
        base = config.instrument("second_stage")
        instrument = replace(
            base,
            readings=(
                base.reading(base.main_reading),
                InstrumentReadingConfig("extra", "Extra", "K", 2),
            ),
        )
        host = InstrumentPanelHost((instrument,), instrument.panels)

        panel = host.panels["second_stage.main"]
        self.assertIsInstance(panel, ReadoutPanel)
        self.assertEqual(
            panel.title_label.text(),
            instrument.panel("main").display_name,
        )
        self.assertEqual(list(host.panels), ["second_stage.main"])
        host.close()

    def test_switch_panel_displays_state_and_emits_declared_action(self) -> None:
        config = load_simulated_config()
        base = config.instrument("second_stage")
        switch = InstrumentPanelConfig(
            id="main",
            instrument_id="compressor",
            display_name="Compressor",
            template="switch",
            enabled=True,
            order=1,
            reading=base.main_reading,
            commands=("compressor_on", "compressor_off"),
        )
        instrument = replace(
            base,
            id="compressor",
            display_name="Compressor",
            panels=(switch,),
        )
        commands = (
            SystemInstrumentCommandSpec(
                "compressor",
                "compressor_on",
                "Compressor On",
            ),
            SystemInstrumentCommandSpec(
                "compressor",
                "compressor_off",
                "Compressor Off",
            ),
        )
        host = InstrumentPanelHost((instrument,), (switch,), commands)
        panel = host.panels["compressor.main"]
        self.assertIsInstance(panel, SwitchPanel)
        self.assertFalse(panel.buttons["compressor_on"].isEnabled())
        requested: list[tuple[str, str]] = []
        host.actionRequested.connect(
            lambda instrument_id, command_id: requested.append(
                (instrument_id, command_id)
            )
        )

        host.update_snapshot(
            InstrumentSnapshot(
                instrument_id="compressor",
                display_name="Compressor",
                kind=InstrumentKind.MONITOR,
                timestamp=time.monotonic(),
                current=1.0,
            )
        )
        self.assertEqual(panel.value_label.text(), "On")
        self.assertTrue(panel.buttons["compressor_on"].isEnabled())
        QTest.mouseClick(
            panel.buttons["compressor_off"],
            Qt.MouseButton.LeftButton,
        )
        self.assertEqual(
            requested,
            [("compressor", "compressor_off")],
        )

        host.set_actions_enabled(False)
        self.assertFalse(panel.buttons["compressor_on"].isEnabled())
        host.close()

    def test_status_cards_use_flat_telemetry_hierarchy(self) -> None:
        config = load_simulated_config()
        instrument = config.instrument("temperature")
        panel = ControllerPanel(instrument, instrument.panel("main"))
        self.assertEqual(
            panel.title_label.text(),
            instrument.panel("main").display_name,
        )
        self.assertEqual(panel.state_label.objectName(), "stateBadge")
        self.assertEqual(panel.value_label.objectName(), "panelValue")
        self.assertEqual(panel.detail_label.objectName(), "panelDetail")
        self.assertIsNotNone(panel.findChild(QFrame, "panelHeader"))
        self.assertIsNotNone(panel.findChild(QFrame, "panelBody"))
        style = panel.styleSheet()
        self.assertIn("background-color: #ffffff", style)
        self.assertIn("font-family", style)
        self.assertIn("background-color: #f0f2f4", style)
        self.assertIn("border-bottom: 3px solid #d5dbe2", style)
        panel.close()

    def test_status_card_type_ignores_global_font_scale(self) -> None:
        config = load_simulated_config()
        instrument = config.instrument("temperature")
        previous_ui_scale = self.app.property("openlabUiScale")
        previous_font_scale = self.app.property("openlabFontScale")
        try:
            self.app.setProperty("openlabUiScale", 1.2)
            self.app.setProperty("openlabFontScale", 0.8)
            small = ControllerPanel(instrument, instrument.panel("main"))
            small_style = small.styleSheet()
            small_geometry = (small.minimumWidth(), small.maximumHeight())
            small.close()

            self.app.setProperty("openlabFontScale", 1.5)
            large = ControllerPanel(instrument, instrument.panel("main"))

            self.assertEqual(large.styleSheet(), small_style)
            self.assertEqual(
                (large.minimumWidth(), large.maximumHeight()),
                small_geometry,
            )
            large.close()
        finally:
            self.app.setProperty("openlabUiScale", previous_ui_scale)
            self.app.setProperty("openlabFontScale", previous_font_scale)

    def test_live_trend_coalesces_visible_redraws_and_stops_them_when_hidden(
        self,
    ) -> None:
        trend = TrendCanvas()
        snapshot = InstrumentSnapshot(
            instrument_id="temperature",
            display_name="Temperature",
            kind=InstrumentKind.TEMPERATURE,
            timestamp=123.0,
            unit="K",
            current=4.2,
        )
        trend.add_snapshots({"temperature": snapshot})
        self.assertFalse(trend._redraw_timer.isActive())

        trend.show()
        self.app.processEvents()
        self.assertTrue(trend._redraw_timer.isActive())
        QTest.qWait(trend.REDRAW_INTERVAL_MS + 50)
        self.assertFalse(trend._redraw_timer.isActive())

        for index in range(50):
            snapshot.timestamp += 0.2
            snapshot.current = 4.2 + index / 1000
            trend.add_snapshots({"temperature": snapshot})
        self.assertEqual(len(trend.history["Temperature"]), 51)
        self.assertTrue(trend._redraw_timer.isActive())

        trend.hide()
        self.app.processEvents()
        self.assertFalse(trend._redraw_timer.isActive())
        trend.close()

    def test_live_trend_supports_trace_selection_legend_and_click_inspection(
        self,
    ) -> None:
        from PySide6.QtCore import QPointF

        dialog = TrendDialog()
        try:
            dialog.resize(860, 560)
            dialog.show()
            self.app.processEvents()

            for step in range(5):
                ts = 100.0 + step * 1.0
                temp_snap = InstrumentSnapshot(
                    instrument_id="temperature",
                    display_name="Temperature",
                    kind=InstrumentKind.TEMPERATURE,
                    timestamp=ts,
                    unit="K",
                    current=4.0 + step * 0.5,
                    metrics={
                        "ch_b": InstrumentMetric(
                            display_name="CH B",
                            value=40.0 + step * 2.0,
                            unit="K",
                            decimals=2,
                        ),
                        "heater_range": InstrumentMetric(
                            display_name="Heater Range",
                            value="LOW",
                        ),
                    },
                )
                field_snap = InstrumentSnapshot(
                    instrument_id="field",
                    display_name="Field",
                    kind=InstrumentKind.FIELD,
                    timestamp=ts,
                    unit="Oe",
                    current=1000.0 + step * 250.0,
                )
                dialog.add_snapshots({"temperature": temp_snap, "field": field_snap})

            self.app.processEvents()
            # 主读数与数值型辅助指标可选（辅助指标用稳定键），非数值文本指标不进入曲线列表。
            ch_b_key = "temperature.metric:ch_b"
            self.assertIn("Temperature", dialog.trace_checkboxes)
            self.assertIn("Field", dialog.trace_checkboxes)
            self.assertIn(ch_b_key, dialog.trace_checkboxes)
            self.assertNotIn("temperature.metric:heater_range", dialog.trace_checkboxes)
            self.assertTrue(dialog.trace_checkboxes["Temperature"].isChecked())
            self.assertTrue(dialog.trace_checkboxes["Field"].isChecked())
            self.assertFalse(dialog.trace_checkboxes[ch_b_key].isChecked())
            self.assertIn("K", dialog.trace_checkboxes["Temperature"].text())
            self.assertIn("CH B", dialog.trace_checkboxes[ch_b_key].text())
            self.assertIn("Oe", dialog.trace_checkboxes["Field"].text())

            # 勾选辅助曲线、取消 Field 后，固定配色不变且仅绘制当前选中曲线。
            field_color = dialog.canvas.series_meta["Field"].color
            dialog.trace_checkboxes[ch_b_key].setChecked(True)
            dialog.trace_checkboxes["Field"].setChecked(False)
            self.assertEqual(dialog.canvas.series_meta["Field"].color, field_color)
            self.assertEqual(
                [key for key, _ in dialog.canvas.visible_series()],
                ["Temperature", ch_b_key],
            )

            # 在画布中间点击拾取精确数值，返回所有可见曲线的该时刻值并刷新底部读数栏。
            dialog.canvas.repaint()
            plot = dialog.canvas._last_plot_rect
            click_pos = QPointF(plot.center().x(), plot.center().y())
            inspection = dialog.canvas.inspect_at(click_pos)
            self.assertIsNotNone(inspection)
            assert inspection is not None
            by_key = {entry.key: entry for entry in inspection.entries}
            self.assertEqual(set(by_key), {"Temperature", ch_b_key})
            self.assertAlmostEqual(by_key["Temperature"].value, 5.0)
            self.assertAlmostEqual(by_key[ch_b_key].value, 44.0)
            self.assertIn("Temperature", dialog.inspection_label.text())
            self.assertIn("44.00 K", dialog.inspection_label.text())
            self.assertTrue(dialog.clear_inspection_button.isEnabled())

            # 清除检视标线后恢复提示。
            dialog.clear_inspection_button.click()
            self.assertIsNone(dialog.canvas.current_inspection())
            self.assertFalse(dialog.clear_inspection_button.isEnabled())
        finally:
            dialog.close()

    def test_live_trend_keeps_sampling_wall_time_stable_and_separates_same_name_metrics(
        self,
    ) -> None:
        from datetime import datetime

        wall_base = 1_700_000_000.0
        now_state = {"wall": wall_base + 100.0, "mono": 100.0}
        with (
            patch("labcontrol.ui.trend.time.time", side_effect=lambda: now_state["wall"]),
            patch("labcontrol.ui.trend.time.monotonic", side_effect=lambda: now_state["mono"]),
        ):
            dialog = TrendDialog()
            try:
                # 1) 延迟 10 秒到达的快照，其墙钟时间应对应采样时刻（90 s），而非接收时刻（100 s），
                #    且后续新快照到达后同一历史点显示时间不能漂移。
                delayed_ts = 90.0
                dialog.add_snapshots(
                    {
                        "temperature": InstrumentSnapshot(
                            instrument_id="temperature",
                            display_name="Temperature",
                            kind=InstrumentKind.TEMPERATURE,
                            timestamp=delayed_ts,
                            unit="K",
                            current=4.2,
                            metrics={
                                "sensor_a": InstrumentMetric(
                                    display_name="Sensor",
                                    value=4.2,
                                    unit="K",
                                    decimals=2,
                                ),
                                "sensor_b": InstrumentMetric(
                                    display_name="Sensor",
                                    value=42.0,
                                    unit="K",
                                    decimals=2,
                                ),
                            },
                        )
                    }
                )
                expected_delayed_time = datetime.fromtimestamp(
                    wall_base + delayed_ts
                ).strftime("%H:%M:%S.%f")[:-5]
                self.assertEqual(
                    dialog.canvas._format_wall_time(delayed_ts),
                    expected_delayed_time,
                )

                now_state["wall"] = wall_base + 105.0
                now_state["mono"] = 105.0
                dialog.add_snapshots(
                    {
                        "temperature": InstrumentSnapshot(
                            instrument_id="temperature",
                            display_name="Temperature",
                            kind=InstrumentKind.TEMPERATURE,
                            timestamp=105.0,
                            unit="K",
                            current=4.3,
                            metrics={
                                "sensor_a": InstrumentMetric(
                                    display_name="Sensor",
                                    value=4.3,
                                    unit="K",
                                    decimals=2,
                                ),
                                "sensor_b": InstrumentMetric(
                                    display_name="Sensor",
                                    value=43.0,
                                    unit="K",
                                    decimals=2,
                                ),
                            },
                        )
                    }
                )
                # 历史点显示时间保持不变。
                self.assertEqual(
                    dialog.canvas._format_wall_time(delayed_ts),
                    expected_delayed_time,
                )

                # 2) 同名辅助读数按稳定 metric_key 分离成独立历史与独立复选框，并自动带键名区分。
                key_a = "temperature.metric:sensor_a"
                key_b = "temperature.metric:sensor_b"
                self.assertIn(key_a, dialog.trace_checkboxes)
                self.assertIn(key_b, dialog.trace_checkboxes)
                self.assertEqual(
                    [value for _, value in dialog.canvas.history[key_a]],
                    [4.2, 4.3],
                )
                self.assertEqual(
                    [value for _, value in dialog.canvas.history[key_b]],
                    [42.0, 43.0],
                )
                self.assertIn("[sensor_a]", dialog.trace_checkboxes[key_a].text())
                self.assertIn("[sensor_b]", dialog.trace_checkboxes[key_b].text())
            finally:
                dialog.close()

    def test_tile_distinguishes_reconnecting_and_faulted_states(
        self,
    ) -> None:
        config = load_simulated_config()
        instrument = config.instrument("temperature")
        panel = ControllerPanel(instrument, instrument.panel("main"))
        snapshot = InstrumentSnapshot(
            "temperature",
            "Temperature",
            InstrumentKind.TEMPERATURE,
            time.monotonic(),
            "K",
            message="Retrying for up to 60 seconds",
            connection_state=InstrumentConnectionState.RECONNECTING,
        )
        panel.update_snapshot(snapshot)
        self.assertEqual(panel.state_label.text(), "Reconnecting")
        self.assertIn("Retrying", panel.detail_label.text())
        snapshot.connection_state = InstrumentConnectionState.FAULTED
        snapshot.message = "Reconnect deadline exceeded"
        panel.update_snapshot(snapshot)
        self.assertEqual(panel.state_label.text(), "Faulted")
        self.assertIn("deadline", panel.detail_label.text())
        panel.close()

    def test_secondary_temperature_readout_is_display_only(self) -> None:
        config = load_simulated_config()
        instrument = config.instrument("temperature")
        readout_config = InstrumentPanelConfig(
            id="secondary",
            instrument_id=instrument.id,
            display_name="Secondary Temperature",
            template="readout",
            enabled=True,
            readings=(instrument.main_reading,),
            reading=instrument.main_reading,
        )
        host = InstrumentPanelHost((instrument,), (readout_config,))
        panel = host.panels["temperature.secondary"]
        emitted: list[tuple[str, str]] = []
        host.controlRequested.connect(
            lambda instrument_id, panel_id: emitted.append(
                (instrument_id, panel_id)
            )
        )
        host.update_snapshot(
            InstrumentSnapshot(
                instrument.id,
                instrument.display_name,
                instrument.kind,
                time.monotonic(),
                instrument.unit,
                10.0,
                10.0,
                1.0,
            )
        )
        panel.show()
        QTest.mouseDClick(panel, Qt.MouseButton.LeftButton)
        self.assertEqual(emitted, [])
        self.assertEqual(panel.cursor().shape(), Qt.CursorShape.ArrowCursor)
        with self.assertRaises(ValueError):
            ManualControlDialog(instrument, readout_config)
        host.close()

    def test_alert_dialog_is_deleted_after_close(self) -> None:
        dialog = AlertDialog(
            LabEvent(
                key="instrument|FAULT|",
                severity=Severity.ERROR,
                source="instrument",
                code="FAULT",
                message="fault",
            )
        )
        self.assertTrue(
            dialog.testAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        )
        dialog.close()

    def test_temperature_and_oe_field_use_requested_precision(self) -> None:
        now = time.monotonic()
        temperature = InstrumentSnapshot(
            "temperature", "Temperature", InstrumentKind.TEMPERATURE, now, "K",
            300.1236, 299.9, 10.0, InstrumentActivity.MOVING,
            controls={
                "main": InstrumentControlState(
                    current=300.1236,
                    target=299.9,
                    rate_per_minute=10.0,
                    activity=InstrumentActivity.MOVING,
                    stability=StabilityState.MOVING,
                )
            },
        )
        field = InstrumentSnapshot(
            "field", "Magnetic Field", InstrumentKind.FIELD, now, "Oe",
            123.456, 200.0, 5000.0, InstrumentActivity.MOVING,
            controls={
                "main": InstrumentControlState(
                    current=123.456,
                    target=200.0,
                    rate_per_minute=5000.0,
                    activity=InstrumentActivity.MOVING,
                    stability=StabilityState.MOVING,
                )
            },
        )
        config = load_simulated_config()
        temperature_config = config.instrument("temperature")
        field_config = config.instrument("field")
        temperature_panel = ControllerPanel(
            temperature_config,
            temperature_config.panel("main"),
        )
        field_panel = ControllerPanel(
            field_config,
            field_config.panel("main"),
        )
        temperature_panel.update_snapshot(temperature)
        field_panel.update_snapshot(field)
        self.assertEqual(temperature_panel.value_label.text(), "300.124 K")
        self.assertIn("Target 299.900 K", temperature_panel.detail_label.text())
        self.assertEqual(field_panel.value_label.text(), "123.456 Oe")
        self.assertIn("Target 200.000 Oe", field_panel.detail_label.text())
        self.assertIn("83.333 Oe/s", field_panel.detail_label.text())
        temperature_panel.close()
        field_panel.close()

    def test_control_dialogs_match_unit_precision_and_convert_field_unit(self) -> None:
        config = load_simulated_config()
        temperature_config = next(
            instrument
            for instrument in config.instrument_instances
            if instrument.id == "temperature"
        )
        field_config = next(
            instrument
            for instrument in config.instrument_instances
            if instrument.id == "field"
        )
        temperature_dialog = ManualControlDialog(
            temperature_config,
            temperature_config.panel("main"),
        )
        field_dialog = ManualControlDialog(
            field_config,
            field_config.panel("main"),
        )
        self.assertEqual(temperature_dialog.target_input.decimals(), 3)
        self.assertEqual(field_dialog.target_input.decimals(), 2)
        self.assertEqual(field_dialog.rate_input.suffix(), " Oe/s")
        self.assertEqual(field_dialog.rate_input.maximum(), 166.66)
        exact_limit = ManualControlDialog(
            field_config, replace(field_config.panel("main"), max_rate_per_minute=17.4)
        )
        self.assertEqual(exact_limit.rate_input.maximum(), 0.29)
        requests = []
        exact_limit.setRequested.connect(lambda *args: requests.append(args))
        exact_limit.rate_input.setValue(0.27)
        exact_limit._emit_set()
        self.assertEqual(requests[0][-1], 16.2)
        exact_limit.close()
        self.assertEqual(temperature_dialog.rate_input.suffix(), " K/min")
        requests = []
        field_dialog.setRequested.connect(lambda *args: requests.append(args))
        field_dialog.rate_input.setValue(50)
        field_dialog._emit_set()
        self.assertEqual(requests[0][-1], 3000)

        spec = SPECS_BY_TYPE[CommandType.SET_FIELD]
        command = spec.create()
        command.params["target"] = 10000.0
        command_dialog = CommandDialog(command, spec)
        self.assertEqual(command_dialog.inputs["target"].decimals(), 2)
        command_dialog.inputs["unit"].setCurrentText("T")
        self.assertEqual(command_dialog.inputs["target"].decimals(), 6)
        self.assertAlmostEqual(command_dialog.inputs["target"].value(), 1.0)

        scan_spec = SPECS_BY_TYPE[CommandType.SCAN_FIELD]
        scan_dialog = CommandDialog(scan_spec.create(), scan_spec)
        scan_dialog.inputs["unit"].setCurrentText("T")
        self.assertAlmostEqual(scan_dialog.inputs["start"].value(), 0.0)
        self.assertAlmostEqual(scan_dialog.inputs["stop"].value(), 1.0)
        self.assertAlmostEqual(scan_dialog.inputs["rate"].value(), 0.005)
        polarity = scan_dialog.inputs["nearest_polarity"]
        self.assertIsInstance(polarity, QCheckBox)
        self.assertFalse(polarity.isChecked())
        polarity.setChecked(True)
        self.assertTrue(scan_dialog.values()["nearest_polarity"])
        temperature_dialog.close()
        field_dialog.close()
        command_dialog.close()
        scan_dialog.close()

    def test_wait_and_set_command_dialogs_expose_updated_fields(self) -> None:
        for kind in (CommandType.SET_TEMPERATURE, CommandType.SET_FIELD):
            spec = SPECS_BY_TYPE[kind]
            dialog = CommandDialog(spec.create(), spec)
            self.assertNotIn("mode", dialog.inputs)
            dialog.close()

        wait_spec = SPECS_BY_TYPE[CommandType.WAIT]
        wait_cmd = wait_spec.create()
        wait_dialog = CommandDialog(wait_cmd, wait_spec)
        self.assertIsInstance(wait_dialog.inputs["wait_temperature"], QCheckBox)
        self.assertIsInstance(wait_dialog.inputs["wait_field"], QCheckBox)
        self.assertFalse(wait_dialog.inputs["wait_temperature"].isChecked())
        self.assertFalse(wait_dialog.inputs["wait_field"].isChecked())
        wait_dialog.inputs["wait_temperature"].setChecked(True)
        wait_dialog.inputs["wait_field"].setChecked(True)
        wait_dialog.inputs["seconds"].setValue(30.0)
        wait_cmd.update_params(wait_dialog.values())
        self.assertEqual(
            wait_cmd.params,
            {"wait_temperature": True, "wait_field": True, "seconds": 30.0},
        )
        wait_dialog.close()

    def test_temperature_scan_dialog_switches_between_linear_and_list_points(self) -> None:
        spec = SPECS_BY_TYPE[CommandType.SCAN_TEMPERATURE]
        dialog = CommandDialog(spec.create(), spec)
        self.assertFalse(dialog.inputs["start"].isHidden())
        self.assertFalse(dialog.inputs["stop"].isHidden())
        self.assertFalse(dialog.inputs["steps"].isHidden())
        self.assertTrue(dialog.inputs["points"].isHidden())

        dialog.inputs["point_mode"].setCurrentText("List")
        self.assertTrue(dialog.inputs["start"].isHidden())
        self.assertTrue(dialog.inputs["stop"].isHidden())
        self.assertTrue(dialog.inputs["steps"].isHidden())
        self.assertFalse(dialog.inputs["points"].isHidden())
        dialog.inputs["points"].setText("300, 299.9, 300")
        dialog.accept()
        values = dialog.values()
        self.assertEqual(values["point_mode"], "List")
        self.assertEqual(values["points"], "[300, 299.9, 300]")
        dialog.close()

    def test_sequence_dialog_uses_configured_target_and_rate_limits(self) -> None:
        config = load_simulated_config()

        temperature_spec = SPECS_BY_TYPE[CommandType.SET_TEMPERATURE]
        temperature_dialog = CommandDialog(
            temperature_spec.create(),
            temperature_spec,
            instrument_configs=config.instrument_instances,
        )
        self.assertAlmostEqual(temperature_dialog.inputs["target"].minimum(), 1.8)
        self.assertAlmostEqual(temperature_dialog.inputs["target"].maximum(), 400.0)
        self.assertAlmostEqual(temperature_dialog.inputs["rate"].maximum(), 30.0)
        self.assertIn(
            "Configured limits (temperature.main)",
            temperature_dialog.limit_label.text(),
        )

        temperature_scan_spec = SPECS_BY_TYPE[CommandType.SCAN_TEMPERATURE]
        temperature_scan_dialog = CommandDialog(
            temperature_scan_spec.create(),
            temperature_scan_spec,
            instrument_configs=config.instrument_instances,
        )
        for name in ("start", "stop"):
            self.assertAlmostEqual(temperature_scan_dialog.inputs[name].minimum(), 1.8)
            self.assertAlmostEqual(temperature_scan_dialog.inputs[name].maximum(), 400.0)
        self.assertAlmostEqual(temperature_scan_dialog.inputs["rate"].maximum(), 30.0)

        field_spec = SPECS_BY_TYPE[CommandType.SET_FIELD]
        field_dialog = CommandDialog(
            field_spec.create(),
            field_spec,
            instrument_configs=config.instrument_instances,
        )
        self.assertAlmostEqual(field_dialog.inputs["target"].minimum(), -90000.0)
        self.assertAlmostEqual(field_dialog.inputs["target"].maximum(), 90000.0)
        self.assertAlmostEqual(field_dialog.inputs["rate"].maximum(), 166.66)
        field_dialog.inputs["unit"].setCurrentText("T")
        self.assertAlmostEqual(field_dialog.inputs["target"].minimum(), -9.0)
        self.assertAlmostEqual(field_dialog.inputs["target"].maximum(), 9.0)
        self.assertAlmostEqual(field_dialog.inputs["rate"].maximum(), 0.016666)
        self.assertIn("-9.000000 to 9.000000 T", field_dialog.limit_label.text())

        field_scan_spec = SPECS_BY_TYPE[CommandType.SCAN_FIELD]
        field_scan_dialog = CommandDialog(
            field_scan_spec.create(),
            field_scan_spec,
            instrument_configs=config.instrument_instances,
        )
        for name in ("start", "stop"):
            self.assertAlmostEqual(field_scan_dialog.inputs[name].minimum(), -90000.0)
            self.assertAlmostEqual(field_scan_dialog.inputs[name].maximum(), 90000.0)
        self.assertAlmostEqual(field_scan_dialog.inputs["rate"].maximum(), 166.66)

        temperature_dialog.close()
        temperature_scan_dialog.close()
        field_dialog.close()
        field_scan_dialog.close()

    def test_sequence_dialog_selects_role_bound_panel_and_its_limits(self) -> None:
        config = load_simulated_config()
        temperature = next(
            instrument for instrument in config.instrument_instances
            if instrument.kind is InstrumentKind.TEMPERATURE
        )
        primary_panel = replace(
            temperature.panel("main"),
            instrument_id="cryostat_primary",
        )
        backup_panel = replace(
            temperature.panel("main"),
            instrument_id="cryostat_backup",
            role="none",
            min_value=2.0,
            max_value=350.0,
            max_rate_per_minute=12.0,
        )
        custom_instruments = (
            replace(
                temperature,
                id="cryostat_backup",
                panels=(backup_panel,),
            ),
            replace(
                temperature,
                id="cryostat_primary",
                panels=(primary_panel,),
            ),
        )
        spec = SPECS_BY_TYPE[CommandType.SET_TEMPERATURE]
        dialog = CommandDialog(
            spec.create(),
            spec,
            instrument_configs=custom_instruments,
        )
        self.assertNotIn("instrument_id", dialog.inputs)
        self.assertEqual(dialog.inputs["target"].maximum(), 400.0)
        self.assertIn(primary_panel.key, dialog.limit_label.text())
        dialog.close()

    def test_set_datafile_dialog_uses_native_file_chooser_for_save_and_open(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            spec = SPECS_BY_TYPE[CommandType.SET_DATAFILE]
            dialog = CommandDialog(
                spec.create(),
                spec,
                data_directory=directory,
            )
            self.assertIsNotNone(dialog.datafile_browse_button)

            chosen_without_suffix = directory / "new measurement"
            with patch(
                "labcontrol.ui.dialogs.QFileDialog.getSaveFileName",
                return_value=(
                    str(chosen_without_suffix),
                    "Data (*.dat)",
                ),
            ) as save_dialog:
                dialog._browse_datafile()
            self.assertEqual(
                dialog.inputs["path"].text(),
                str(chosen_without_suffix.with_suffix(".dat").resolve()),
            )
            self.assertEqual(
                dialog.inputs["path_scope"].currentText(),
                "Custom folder",
            )
            save_dialog.assert_called_once()

            existing = directory / "existing.dat"
            existing.write_text("[Data]\n", encoding="utf-8")
            dialog.inputs["mode"].setCurrentText("open")
            with patch(
                "labcontrol.ui.dialogs.QFileDialog.getOpenFileName",
                return_value=(str(existing), "Data (*.dat)"),
            ) as open_dialog:
                dialog.datafile_browse_button.click()
            self.assertEqual(
                dialog.inputs["path"].text(),
                str(existing.resolve()),
            )
            open_dialog.assert_called_once()
            dialog.close()

    def test_temperature_list_dialog_rejects_points_outside_configured_limits(self) -> None:
        config = load_simulated_config()
        spec = SPECS_BY_TYPE[CommandType.SCAN_TEMPERATURE]
        dialog = CommandDialog(
            spec.create(),
            spec,
            instrument_configs=config.instrument_instances,
        )
        dialog.inputs["point_mode"].setCurrentText("List")
        dialog.inputs["points"].setText("300, 500")

        with patch("labcontrol.ui.dialogs.QMessageBox.warning") as warning:
            dialog.accept()

        self.assertEqual(dialog.result(), dialog.DialogCode.Rejected)
        warning.assert_called_once()
        self.assertIn("outside the configured range", warning.call_args.args[2])
        dialog.inputs["points"].setText("300, 1.8")
        dialog.accept()
        self.assertEqual(dialog.result(), dialog.DialogCode.Accepted)
        dialog.close()

    def test_scan_temperature_dialog_supports_log_and_step_points_sync(self) -> None:
        config = load_simulated_config()
        spec = SPECS_BY_TYPE[CommandType.SCAN_TEMPERATURE]
        dialog = CommandDialog(
            spec.create(),
            spec,
            instrument_configs=config.instrument_instances,
        )
        try:
            dialog.inputs["start"].setValue(300.0)
            dialog.inputs["stop"].setValue(10.0)
            dialog.step_input.setText("10")
            dialog._on_step_editing_finished()
            self.assertEqual(dialog.inputs["steps"].value(), 30)
            self.assertEqual(dialog.step_input.text(), "-10")

            dialog.inputs["point_mode"].setCurrentText("Log")
            dialog.inputs["start"].setValue(300.0)
            dialog.inputs["stop"].setValue(3.0)
            dialog.step_input.setText("5")
            dialog._on_step_editing_finished()
            self.assertEqual(dialog.inputs["steps"].value(), 11)
            dialog.accept()
            self.assertEqual(dialog.result(), dialog.DialogCode.Accepted)
            self.assertEqual(dialog.values()["point_mode"], "Log")
            self.assertEqual(dialog.values()["steps"], 11)

            # Focus-out on an invalid step must not silently restore the old step or allow accept.
            dialog.inputs["point_mode"].setCurrentText("Linear")
            dialog.inputs["steps"].setValue(10)
            for bad_step in ("0", "abc", ""):
                dialog.reject()
                dialog.step_input.setText(bad_step)
                dialog._on_step_editing_finished()
                self.assertEqual(dialog.step_input.text(), bad_step)
                with patch("labcontrol.ui.dialogs.QMessageBox.warning") as warn:
                    dialog.accept()
                warn.assert_called_once()
                self.assertEqual(dialog.result(), dialog.DialogCode.Rejected)
        finally:
            dialog.close()

    def test_secondary_field_on_temperature_instrument_warns_on_card_and_toolbar(self) -> None:
        config = load_simulated_config()
        temp = config.instrument("temperature")
        field = replace(
            config.instrument("field").panel("main"),
            id="magnet", instrument_id=temp.id, control_id="magnet",
            role="none", reading="field", readings=("field",),
        )
        reading = InstrumentReadingConfig("field", "Magnet", "Oe", 1)
        instrument = replace(
            temp, panels=(*temp.panels, field), readings=(*temp.readings, reading),
        )
        window = Mock(config=replace(config, instrument_instances=(instrument,)))
        snapshot = InstrumentSnapshot(
            temp.id, temp.display_name, InstrumentKind.TEMPERATURE, time.monotonic(),
            "K", 300, controls={
                "main": InstrumentControlState(current=300),
                "magnet": InstrumentControlState(current=-250),
            },
            metrics={"field": InstrumentMetric("Magnet", -250, "Oe")},
        )
        card = ControllerPanel(instrument, field)
        readout = ReadoutPanel(reading, instrument.main_reading)
        self.addCleanup(card.deleteLater)
        self.addCleanup(readout.deleteLater)
        card.update_snapshot(snapshot)
        readout.update_snapshot(snapshot)
        self.assertTrue(card.high_field_active)
        self.assertTrue(readout.high_field_active)
        MainWindow._update_high_field_indicator(window, {temp.id: snapshot})
        window.high_field_action.setVisible.assert_called_with(True)
        self.assertEqual(window._high_field_target, (temp.id, "magnet"))
        snapshot.controls["magnet"].current = 100
        MainWindow._update_high_field_indicator(window, {temp.id: snapshot})
        window.high_field_action.setVisible.assert_called_with(False)

    def test_field_controller_panel_highlights_above_100_oe_and_preserves_fault_priority(
        self,
    ) -> None:
        self.assertAlmostEqual(field_magnitude_oe(-250.0, "Oe"), 250.0)
        self.assertAlmostEqual(field_magnitude_oe(0.02, "T"), 200.0)
        self.assertAlmostEqual(field_magnitude_oe(-15.0, "mT"), 150.0)
        self.assertAlmostEqual(field_magnitude_oe(0.5, "kOe"), 500.0)
        for unit in ("K", "kg", "g", "t"):
            self.assertIsNone(field_magnitude_oe(300.0, unit))
        self.assertEqual(field_magnitude_oe(200, "G"), 200)
        self.assertEqual(field_magnitude_oe(0.2, "kG"), 200)
        self.assertEqual(HIGH_FIELD_WARNING_OE, 100.0)

        config = load_simulated_config()
        field_cfg = config.instrument("field")
        temp_cfg = config.instrument("temperature")
        field_panel = ControllerPanel(field_cfg, field_cfg.panel("main"))
        temp_panel = ControllerPanel(temp_cfg, temp_cfg.panel("main"))
        try:
            now = time.monotonic()
            # Temperature at 300 K must never trigger high-field caution.
            temp_panel.update_snapshot(
                InstrumentSnapshot(
                    "temperature",
                    "Temperature",
                    InstrumentKind.TEMPERATURE,
                    now,
                    "K",
                    300.0,
                    300.0,
                    10.0,
                    controls={
                        "main": InstrumentControlState(
                            current=300.0,
                            target=300.0,
                            stability=StabilityState.STABLE,
                        )
                    },
                )
            )
            self.assertFalse(temp_panel.high_field_active)
            self.assertTrue(temp_panel.field_warning_label.isHidden())

            # Boundary at exactly 100.0 Oe stays calm white.
            field_panel.update_snapshot(
                InstrumentSnapshot(
                    "field",
                    "Magnetic Field",
                    InstrumentKind.FIELD,
                    now,
                    "Oe",
                    100.0,
                    100.0,
                    controls={
                        "main": InstrumentControlState(
                            current=100.0,
                            target=100.0,
                            stability=StabilityState.STABLE,
                        )
                    },
                )
            )
            self.assertFalse(field_panel.high_field_active)
            self.assertTrue(field_panel.field_warning_label.isHidden())
            self.assertIn("background-color: #ffffff", field_panel.styleSheet())

            # Above 100 Oe (including negative field while Stable) activates amber caution.
            field_panel.update_snapshot(
                InstrumentSnapshot(
                    "field",
                    "Magnetic Field",
                    InstrumentKind.FIELD,
                    now,
                    "Oe",
                    -5000.0,
                    -5000.0,
                    controls={
                        "main": InstrumentControlState(
                            current=-5000.0,
                            target=-5000.0,
                            stability=StabilityState.STABLE,
                        )
                    },
                )
            )
            self.assertTrue(field_panel.high_field_active)
            self.assertFalse(field_panel.field_warning_label.isHidden())
            self.assertIn("background-color: #fff8e1", field_panel.styleSheet())
            self.assertIn("border: 1px solid #d97706", field_panel.styleSheet())

            # Timed Out keeps red fault border priority while retaining the >100 Oe badge.
            field_panel.update_snapshot(
                InstrumentSnapshot(
                    "field",
                    "Magnetic Field",
                    InstrumentKind.FIELD,
                    now,
                    "Oe",
                    2500.0,
                    5000.0,
                    controls={
                        "main": InstrumentControlState(
                            current=2500.0,
                            target=5000.0,
                            stability=StabilityState.TIMED_OUT,
                        )
                    },
                )
            )
            self.assertTrue(field_panel.high_field_active)
            self.assertFalse(field_panel.field_warning_label.isHidden())
            self.assertIn("border: 1px solid #cf222e", field_panel.styleSheet())

            # Disconnected clears caution state.
            field_panel.update_snapshot(
                InstrumentSnapshot(
                    "field",
                    "Magnetic Field",
                    InstrumentKind.FIELD,
                    now,
                    "Oe",
                    connection_state=InstrumentConnectionState.DISCONNECTED,
                )
            )
            self.assertFalse(field_panel.high_field_active)
            self.assertTrue(field_panel.field_warning_label.isHidden())
        finally:
            field_panel.close()
            temp_panel.close()

    def test_readout_grid_high_field_warning_in_non_first_cell_and_toolbar(self) -> None:
        from types import SimpleNamespace
        from labcontrol.config import InstrumentReadingConfig
        from labcontrol.ui.main_window import MainWindow

        config = load_simulated_config()
        temp = config.instrument("temperature")
        aux_field_reading = InstrumentReadingConfig(
            key="aux_field",
            display_name="Aux Field",
            unit="Oe",
            decimals=1,
        )
        grid_panel_cfg = InstrumentPanelConfig(
            id="aux_grid",
            instrument_id=temp.id,
            display_name="Aux Grid",
            template="readout_grid",
            enabled=True,
            order=2,
            readings=(temp.main_reading, "aux_field"),
        )
        temp_with_grid = replace(
            temp,
            readings=(*temp.readings, aux_field_reading),
            auxiliary_readings=("aux_field",),
            panels=(*temp.panels, grid_panel_cfg),
        )
        grid_config = replace(config, instrument_instances=(temp_with_grid,))

        grid_panel = ReadoutGridPanel(
            readings=(temp_with_grid.reading(temp.main_reading), aux_field_reading),
            main_reading=temp.main_reading,
            title="Aux Grid",
        )
        try:
            snapshot = InstrumentSnapshot(
                instrument_id=temp.id,
                display_name=temp.display_name,
                kind=InstrumentKind.TEMPERATURE,
                timestamp=time.monotonic(),
                unit="K",
                current=300.0,
                metrics={
                    "aux_field": InstrumentMetric("Aux Field", 250.0, "Oe", 1),
                },
            )
            grid_panel.update_snapshot(snapshot)
            self.assertTrue(grid_panel.high_field_active)
            self.assertIn("background-color: #fff8e1", grid_panel.styleSheet())

            class _FakeAction:
                def __init__(self) -> None:
                    self.visible = False
                    self.text = ""
                    self.tooltip = ""

                def setVisible(self, value: bool) -> None:
                    self.visible = value

                def setText(self, value: str) -> None:
                    self.text = value

                def setToolTip(self, value: str) -> None:
                    self.tooltip = value

            fake_window = SimpleNamespace(
                config=grid_config,
                _high_field_target=None,
                high_field_action=_FakeAction(),
            )
            MainWindow._update_high_field_indicator(fake_window, {temp.id: snapshot})
            self.assertTrue(fake_window.high_field_action.visible)
            self.assertEqual(fake_window.high_field_action.text, "Field 250.0 Oe")
            self.assertIsNone(fake_window._high_field_target)
        finally:
            grid_panel.close()

    def test_explicit_field_role_supports_lowercase_tesla_without_matching_mass_units(
        self,
    ) -> None:
        from types import SimpleNamespace

        self.assertIsNone(field_magnitude_oe(0.02, "t"))
        self.assertAlmostEqual(
            field_magnitude_oe(0.02, "t", allow_case_insensitive=True) or 0.0,
            200.0,
        )

        config = load_simulated_config()
        base_field = config.instrument("field")
        lowercase_t_reading = replace(base_field.reading(base_field.main_reading), unit="t")
        field_cfg = replace(
            base_field,
            unit="t",
            readings=(lowercase_t_reading,),
        )
        non_field_panel_cfg = replace(field_cfg.panel("main"), id="mass", role="none")
        non_field_cfg = replace(
            field_cfg,
            id="mass_scale",
            display_name="Mass Scale",
            panels=(non_field_panel_cfg,),
        )
        field_panel = ControllerPanel(field_cfg, field_cfg.panel("main"))
        non_field_panel = ControllerPanel(non_field_cfg, non_field_panel_cfg)
        readout_panel = ReadoutPanel(lowercase_t_reading, field_cfg.main_reading)
        try:
            now = time.monotonic()
            field_snapshot = InstrumentSnapshot(
                "field",
                "Magnetic Field",
                InstrumentKind.FIELD,
                now,
                "t",
                0.02,
                0.02,
                controls={
                    "main": InstrumentControlState(
                        current=0.02,
                        target=0.02,
                        stability=StabilityState.STABLE,
                    )
                },
            )
            non_field_snapshot = InstrumentSnapshot(
                "mass_scale",
                "Mass Scale",
                InstrumentKind.FIELD,
                now,
                "t",
                0.02,
                0.02,
                controls={
                    "mass": InstrumentControlState(
                        current=0.02,
                        target=0.02,
                        stability=StabilityState.STABLE,
                    )
                },
            )
            field_panel.update_snapshot(field_snapshot)
            non_field_panel.update_snapshot(non_field_snapshot)
            readout_panel.update_snapshot(field_snapshot)
            self.assertTrue(field_panel.high_field_active)
            self.assertFalse(field_panel.field_warning_label.isHidden())
            self.assertFalse(non_field_panel.high_field_active)
            self.assertTrue(non_field_panel.field_warning_label.isHidden())
            self.assertFalse(readout_panel.high_field_active)

            class _FakeAction:
                def __init__(self) -> None:
                    self.visible = False
                    self.text = ""
                    self.tooltip = ""

                def setVisible(self, value: bool) -> None:
                    self.visible = value

                def setText(self, value: str) -> None:
                    self.text = value

                def setToolTip(self, value: str) -> None:
                    self.tooltip = value

            field_window = SimpleNamespace(
                config=replace(config, instrument_instances=(field_cfg,)),
                _high_field_target=None,
                high_field_action=_FakeAction(),
            )
            MainWindow._update_high_field_indicator(field_window, {"field": field_snapshot})
            self.assertTrue(field_window.high_field_action.visible)
            self.assertEqual(field_window._high_field_target, ("field", "main"))

            non_field_window = SimpleNamespace(
                config=replace(config, instrument_instances=(non_field_cfg,)),
                _high_field_target=None,
                high_field_action=_FakeAction(),
            )
            MainWindow._update_high_field_indicator(
                non_field_window, {"mass_scale": non_field_snapshot}
            )
            self.assertFalse(non_field_window.high_field_action.visible)
            self.assertIsNone(non_field_window._high_field_target)
        finally:
            field_panel.close()
            non_field_panel.close()
            readout_panel.close()


if __name__ == "__main__":
    unittest.main()
