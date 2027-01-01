from __future__ import annotations

import asyncio
import csv
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from labcontrol.config import load_config
from labcontrol.datafile import DatRunLogger
from labcontrol.events import EventManager
from labcontrol.instrument_manager import InstrumentManager
from labcontrol.instruments.base import InstrumentError, InstrumentWarning
from labcontrol.measurement.service import MeasurementModuleService
from labcontrol.models import InstrumentActivity, InstrumentKind, RunState, Severity, StabilityState
from labcontrol.sequence.engine import SequenceEngine
from labcontrol.sequence.model import Command, CommandType, SequenceDocument
from labcontrol.ui.main_window import MainWindow
from tests.configuration_fixtures import write_simulated_configuration


class ControlAuditTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        config = load_config(write_simulated_configuration(Path(directory.name)))
        self.config = replace(
            config, logging=replace(config.logging, compact_measurement_data=True)
        )
        events = EventManager()
        self.codes = []
        events.subscribe_occurrences(lambda notice: self.codes.append(notice.event.code))
        self.manager = InstrumentManager(self.config, events, isolate_processes=False)
        self.addAsyncCleanup(self.manager.disconnect_all)
        await self.manager.connect_all()
        await self.manager.poll_all()
        self.temp = self.manager.instruments["temperature"]
        self.logger = DatRunLogger(self.config, events)
        self.modules = MeasurementModuleService((), events, self.manager)
        self.engine = SequenceEngine(self.config, self.manager, events, self.logger, self.modules)

    async def test_field_set_and_scan_use_seconds_with_per_minute_driver(self):
        for unit, speed in [("T", 0.005), ("Oe", 50.0)]:
            params = {"unit": unit, "rate": speed}
            panel, _, rate = self.engine._set_parameters(Command(CommandType.SET_FIELD, params))
            self.assertEqual(rate, 3000.0)
            scan = Command(CommandType.SCAN_FIELD, dict(params, start=0, stop=1, steps=2))
            _, rate, _ = self.engine._scan_parameters(scan, InstrumentKind.FIELD)
            self.assertEqual(rate, 3000.0)
            del scan.params["rate"]
            _, rate, _ = self.engine._scan_parameters(scan, InstrumentKind.FIELD)
            self.assertEqual(rate, panel.default_rate_per_minute)

    async def test_stop_during_last_child_prevents_sweep_endpoint_write(self) -> None:
        scan = Command(
            CommandType.SCAN_TEMPERATURE,
            {"start": 300, "stop": 120, "steps": 2, "rate": 5, "mode": "Sweep"},
            [Command(CommandType.SET_FIELD, {"target": 100, "rate": 5})],
        )
        field = self.manager.instruments["field"]
        field.set_target = AsyncMock(side_effect=lambda *a, **kw: self.engine.request_stop())
        self.engine._wait_for_stability = AsyncMock()
        with patch.object(self.temp, "set_target", wraps=self.temp.set_target) as write:
            state = await asyncio.wait_for(self.engine.run(SequenceDocument([scan])), 3)
        self.assertEqual(state, RunState.STOPPED)
        write.assert_awaited_once()
        self.assertEqual(write.await_args.args[0], 300)

    async def test_stable_at_another_target_does_not_start_measurement(self) -> None:
        def change_target(seconds):
            state = self.manager.latest["temperature"].controls["main"]
            state.target = state.current = 300
            state.stability = StabilityState.STABLE

        self.engine._interruptible_sleep = AsyncMock(side_effect=change_target)
        self.modules.measure_all = AsyncMock()
        scan = Command(
            CommandType.SCAN_TEMPERATURE,
            {"start": 120, "stop": 130, "steps": 2, "rate": 5},
            [Command(CommandType.MEASURE)],
        )
        result = await asyncio.wait_for(self.engine.run(SequenceDocument([scan])), 3)
        self.assertEqual(result, RunState.FAULTED)
        self.assertIn("CONTROL_TARGET_MISMATCH", self.codes)
        self.modules.measure_all.assert_not_awaited()

    async def test_wait_without_targets_only_runs_delay(self) -> None:
        for instrument in ("temperature", "field"):
            self.manager.latest[instrument].controls["main"].target = None
        self.engine._interruptible_sleep = AsyncMock()
        for seconds in (10.0, 0.0):
            command = Command(
                CommandType.WAIT,
                {"wait_temperature": True, "wait_field": True, "seconds": seconds},
            )
            await self.engine._execute_wait(command)
            self.engine._interruptible_sleep.assert_awaited_once_with(seconds)
            self.engine._interruptible_sleep.reset_mock()

    async def test_wait_skips_unset_temperature_but_waits_for_zero_field_before_delay(self) -> None:
        self.manager.latest["temperature"].controls["main"].target = None
        field = self.manager.latest["field"].controls["main"]
        field.target = 0.0
        field.stability = StabilityState.SETTLING
        delays = []

        async def advance(seconds):
            delays.append(seconds)
            self.assertLessEqual(len(delays), 2)
            field.stability = StabilityState.STABLE

        self.engine._interruptible_sleep = advance
        command = Command(
            CommandType.WAIT,
            {"wait_temperature": True, "wait_field": True, "seconds": 5.0},
        )
        await self.engine._execute_wait(command)
        self.assertEqual(delays, [self.config.control_poll_interval_seconds, 5.0])

    async def test_wait_does_not_skip_lost_sequence_target(self) -> None:
        self.engine._requested_targets["temperature.main"] = 300
        self.manager.latest["temperature"].controls["main"].target = None
        command = Command(CommandType.WAIT, {"wait_temperature": True})
        with self.assertRaises(InstrumentError) as error:
            await self.engine._execute_wait(command)
        self.assertEqual(error.exception.code, "CONTROL_TARGET_UNAVAILABLE")

    async def test_failed_measurement_leaves_dat_temperature_blank(self) -> None:
        paths = self.logger.open_run("test", "", instrument_snapshots=self.manager.snapshots())
        self.temp.read_measurement = AsyncMock(side_effect=InstrumentError("bad", "BAD_VALUE"))
        try:
            await self.modules.measure_all(self.logger, "Measure")
        finally:
            self.logger.close()
        data = paths.data_file.read_text(encoding="utf-8").split("[Data]\n", 1)[1]
        row, = csv.DictReader(data.splitlines())
        self.assertEqual(row["Temp"], "")
        self.assertTrue(self.manager.latest["temperature"].connected)

    async def test_missing_sample_restarts_stability_dwell(self) -> None:
        now = time.monotonic()
        with patch("labcontrol.instrument_manager.time") as clock:
            for tick in range(8):
                clock.monotonic.return_value = now + tick / 4
                await self.manager._poll_one("temperature")
            clock.monotonic.return_value = now + 2
            with patch.object(self.temp, "read_status", return_value={"value": None, "target": 300}):
                await self.manager._poll_one("temperature")
            clock.monotonic.return_value = now + 2.25
            sample = await self.manager._poll_one("temperature")
            self.assertEqual(sample.stability, StabilityState.SETTLING)
            for tick in range(10, 18):
                clock.monotonic.return_value = now + tick / 4
                sample = await self.manager._poll_one("temperature")
            self.assertEqual(sample.stability, StabilityState.STABLE)

    async def test_hold_uses_actual_target_and_rate_for_recovery(self) -> None:
        self.temp.backend._current = 301
        self.temp.backend._rate = 5
        await self.manager.hold_instrument("temperature", control="main")
        self.assertEqual(self.manager.latest["temperature"].target, 301)
        sample = await self.manager._poll_one("temperature")
        self.manager._validate_recovered_state("temperature", sample)

    async def test_invalid_hold_readback_keeps_connection(self) -> None:
        with patch.object(self.temp, "read_status", side_effect=InstrumentError("bad", "BAD_VALUE")):
            with self.assertRaises(InstrumentError) as error:
                await self.manager.hold_instrument("temperature", control="main")
        self.assertEqual(error.exception.code, "BAD_VALUE")
        self.assertTrue(self.manager.latest["temperature"].connected)
        self.assertFalse(self.manager.control_ready)
        await self.manager.poll_all()
        self.assertTrue(self.manager.control_ready)

    async def test_set_does_not_clear_invalid_status_until_poll(self) -> None:
        with patch.object(self.temp, "read_status", side_effect=InstrumentError("bad", "BAD_VALUE")):
            await self.manager.poll_all()
        self.assertEqual(self.manager.latest["temperature"].activity, InstrumentActivity.FAULT)
        await self.manager.set_target("temperature", 290, 1, control="main", origin="manual")
        self.assertFalse(self.manager.control_ready)
        await self.manager.poll_all()
        self.assertTrue(self.manager.control_ready)

    async def test_later_field_limits_are_checked_before_first_write(self) -> None:
        self.manager.set_target = AsyncMock(return_value=True)
        first = Command(CommandType.SET_TEMPERATURE, {"target": 290, "rate": 5})
        for invalid in (
            Command(CommandType.SET_FIELD, {"target": 10, "rate": 0.001, "unit": "T"}),
            Command(CommandType.SCAN_FIELD, {"start": 0, "stop": 10, "steps": 2,
                                             "rate": 0.001, "unit": "T"}),
        ):
            with self.subTest(command=invalid.type):
                result = await self.engine.run(SequenceDocument([first, invalid]))
                self.assertEqual(result, RunState.FAULTED)
                self.manager.set_target.assert_not_awaited()
                self.assertIn("TARGET_OUT_OF_RANGE", self.codes)
                self.codes.clear()

    async def test_run_button_matches_preflight_for_missing_and_stale_readings(self) -> None:
        window = SimpleNamespace(
            current_run_state=RunState.IDLE, TERMINAL_STATES=MainWindow.TERMINAL_STATES,
            _pending_run=None, config=self.config, current_snapshots=self.manager.latest,
            run_button=Mock(),
        )
        sample = self.manager.latest["temperature"]
        sample.controls["main"].current = None
        MainWindow._update_run_availability(window)
        window.run_button.setEnabled.assert_called_with(False)
        self.assertFalse(self.manager.control_ready)
        sample.controls["main"].current = 300
        sample.timestamp -= 60
        MainWindow._update_run_availability(window)
        window.run_button.setEnabled.assert_called_with(False)
        self.assertFalse(self.manager.control_ready)

    async def test_slow_polling_uses_instrument_stale_limit(self) -> None:
        temp = self.config.instrument("temperature")
        panel = temp.panel("main")
        slow = replace(
            temp, stale_after_seconds=10,
            panels=(replace(panel, stability=replace(panel.stability, window_seconds=15)),),
        )
        manager = InstrumentManager(
            replace(self.config, instrument_instances=(slow,)), EventManager(),
            isolate_processes=False,
        )
        evaluator = manager._stability[panel.key]
        for tick in range(5):
            result = evaluator.update(300, 300, 4 * tick)
        self.assertEqual(result.state, StabilityState.STABLE)
        self.assertEqual(evaluator.update(300, 300, 27).state, StabilityState.SETTLING)

    async def test_stale_resets_history_and_set_cannot_clear_it(self) -> None:
        sample = self.manager.latest["temperature"]
        evaluator = self.manager._stability["temperature.main"]
        for i in range(12):
            evaluator.update(300, 300, i / 4)
        self.manager._update_stale_state("temperature", sample.timestamp + 60, poll_succeeded=False)
        self.assertEqual(evaluator.update(300, 300, 3).state, StabilityState.SETTLING)
        await self.manager.set_target("temperature", 290, 1, control="main", origin="manual")
        self.assertEqual(sample.stability, StabilityState.STALE)
        self.assertEqual(sample.controls["main"].stability, StabilityState.STALE)
        self.assertFalse(self.manager.control_ready)

    async def test_panel_fault_or_stale_blocks_run(self) -> None:
        state = self.manager.latest["temperature"].controls["main"]
        state.activity = InstrumentActivity.FAULT
        self.assertFalse(self.manager.control_ready)
        state.activity = InstrumentActivity.HOLDING
        state.stability = StabilityState.STALE
        self.assertFalse(self.manager.control_ready)

    async def test_hold_uses_readback_instead_of_optional_command(self) -> None:
        self.temp.backend._current = 301
        self.temp.hold = AsyncMock(return_value={"target": 301.01, "rate": 5})
        await self.manager.hold_instrument("temperature", control="main")
        sample = self.manager.latest["temperature"]
        self.assertNotEqual(sample.target, 301.01)
        self.manager._validate_recovered_state("temperature", sample)

    async def test_commanded_hold_requires_confirmed_write(self) -> None:
        self.temp.hold = AsyncMock(return_value=None)
        self.temp.read_status = AsyncMock(return_value={
            "value": 298, "controls": {"main": {
                "use_commanded_target": True, "ready": True, "moving": False,
            }},
        })
        with self.assertRaises(InstrumentError) as error:
            await self.manager.hold_instrument("temperature", control="main")
        self.assertEqual(error.exception.code, "HOLD_UNCONFIRMED")
        self.assertFalse(self.manager.control_ready)

    async def test_hold_readback_exception_blocks_unverified_reconnect(self) -> None:
        before = self.manager.snapshots()["temperature"]
        with patch.object(self.temp, "read_status", side_effect=ValueError("malformed")):
            with self.assertRaises(InstrumentError):
                await self.manager.hold_instrument("temperature", control="main")
        self.assertIn("HOLD_UNCONFIRMED", self.codes)
        self.assertFalse(self.manager.control_ready)
        with self.assertRaises(InstrumentError):
            self.manager._validate_recovered_state("temperature", before)
        await self.manager.poll_all()
        self.manager._validate_recovered_state("temperature", self.manager.latest["temperature"])

    async def test_hold_link_loss_does_not_replay(self) -> None:
        self.temp.hold = AsyncMock(return_value=None)
        self.temp.read_status = AsyncMock(side_effect=InstrumentError("offline", "LINK_LOST"))
        with self.assertRaises(InstrumentError) as error:
            await self.manager.hold_instrument("temperature", control="main")
        self.assertEqual(error.exception.code, "INSTRUMENT_WRITE_RESULT_UNKNOWN")
        self.temp.hold.assert_awaited_once()

    async def test_missing_panel_or_rejected_set_cannot_skip_wait(self) -> None:
        wait = Command(CommandType.WAIT, {"wait_temperature": True})
        sample = self.manager.latest["temperature"]
        state = sample.controls.pop("main")
        with self.assertRaises(InstrumentError):
            await self.engine._execute_wait(wait)
        sample.controls["main"] = state
        state.target = None
        self.temp.set_target = AsyncMock(side_effect=InstrumentWarning("rejected"))
        command = Command(CommandType.SET_TEMPERATURE, {"target": 290, "rate": 5})
        await self.engine._execute_command(command, [])
        with self.assertRaises(InstrumentError) as error:
            await self.engine._execute_wait(wait)
        self.assertEqual(error.exception.code, "CONTROL_TARGET_UNAVAILABLE")

    async def test_wait_preflight_checks_nested_sequence_before_set(self) -> None:
        sub = self.config.project_root / "nested.seq"
        sub.write_text("T Wait For Field\nT End Sequence\n", encoding="utf-8")
        self.manager.config = replace(
            self.config, instrument_instances=(self.config.instrument("temperature"),)
        )
        self.manager.set_target = AsyncMock(return_value=True)
        commands = [
            Command(CommandType.SET_TEMPERATURE, {"target": 290, "rate": 5}),
            Command(CommandType.CALL_SEQUENCE, {"path": str(sub)}),
        ]
        result = await self.engine.run(SequenceDocument(commands))
        self.assertEqual(result, RunState.FAULTED)
        self.assertIn("INSTRUMENT_NOT_CONFIGURED", self.codes)
        self.manager.set_target.assert_not_awaited()

    async def test_sweep_waits_for_matching_target_before_measurement(self) -> None:
        panel = self.config.instrument("temperature").panel("main")
        sample = self.manager.latest["temperature"]
        state = sample.controls["main"]
        state.current = 295
        state.target = 300
        state.activity = InstrumentActivity.MOVING
        state.stability = StabilityState.MOVING

        async def advance(seconds):
            sample.timestamp += 1
            state.target = 290

        self.engine._interruptible_sleep = AsyncMock(side_effect=advance)
        self.assertFalse(await self.engine._wait_for_sweep_point("temperature", panel, 296, 290, -1))
        self.engine._interruptible_sleep.assert_awaited_once()
        state.target = None
        with self.assertRaises(InstrumentError) as error:
            await self.engine._wait_for_sweep_point("temperature", panel, 296, 290, -1)
        self.assertEqual(error.exception.code, "CONTROL_TARGET_UNAVAILABLE")

    async def test_moving_mismatch_counts_fresh_polls_only(self) -> None:
        sample = self.manager.latest["temperature"]
        state = sample.controls["main"]
        state.activity = InstrumentActivity.MOVING
        state.stability = StabilityState.MOVING
        state.target = 300
        self.engine._requested_targets["temperature.main"] = 290

        async def advance(seconds):
            if self.engine._interruptible_sleep.await_count == 2:
                sample.timestamp += 1
            self.assertLessEqual(self.engine._interruptible_sleep.await_count, 2)

        self.engine._interruptible_sleep = AsyncMock(side_effect=advance)
        with self.assertRaises(InstrumentError) as error:
            await self.engine._execute_wait(Command(CommandType.WAIT, {"wait_temperature": True}))
        self.assertEqual(error.exception.code, "CONTROL_TARGET_MISMATCH")
        self.assertEqual(self.engine._interruptible_sleep.await_count, 2)

    async def test_full_dat_and_api_omit_failed_temperature_only(self) -> None:
        config = replace(self.config, logging=replace(self.config.logging, compact_measurement_data=False))
        logger = DatRunLogger(config, EventManager())
        paths = logger.open_run("test", "", instrument_snapshots=self.manager.snapshots())
        self.temp.read_measurement = AsyncMock(side_effect=InstrumentError("bad", "BAD_VALUE"))
        try:
            fresh = await self.modules._fresh_system_payload()
            self.assertNotIn("temperature", fresh)
            self.assertIn("field", fresh)
            await self.modules.measure_all(logger, "Measure")
        finally:
            logger.close()
        data = paths.data_file.read_text(encoding="utf-8").split("[Data]\n", 1)[1]
        row, = csv.DictReader(data.splitlines())
        self.assertEqual(row["Temp(K)"], "")
        self.assertEqual(row["TempTarget(K)"], "")
        self.assertNotEqual(row["Field(Oe)"], "")

    async def test_nearest_polarity_preflight_checks_negative_path(self) -> None:
        scan = Command(CommandType.SCAN_FIELD, {
            "start": 100, "stop": 200, "steps": 2, "rate": 5,
            "unit": "Oe", "nearest_polarity": True,
        })
        validate = self.manager.validate_target

        def reject_negative(instrument_id, target, *args, **kwargs):
            if target < 0:
                raise InstrumentError("negative field disabled", "TARGET_OUT_OF_RANGE", "field.main")
            return validate(instrument_id, target, *args, **kwargs)

        self.manager.validate_target = Mock(side_effect=reject_negative)
        self.manager.set_target = AsyncMock(return_value=True)
        notices = []
        self.manager.events.subscribe_occurrences(notices.append)
        result = await asyncio.wait_for(self.engine.run(SequenceDocument([scan])), 3)
        self.assertEqual(result, RunState.FAULTED)
        self.manager.set_target.assert_not_awaited()
        self.assertIn(("TARGET_OUT_OF_RANGE", "field.main"),
                      [(n.event.code, n.event.context) for n in notices])

    async def test_in_process_invalid_hold_marks_snapshot_unavailable(self) -> None:
        with patch.object(self.temp.backend, "hold", return_value={}):
            with self.assertRaises(InstrumentError) as error:
                await self.manager.hold_instrument("temperature", control="main")
        self.assertEqual(error.exception.code, "HOLD_UNCONFIRMED")
        self.assertNotIn(("temperature", "main"), self.manager._expected_targets)
        self.assertFalse(self.manager.control_ready)

    async def test_commanded_hold_recovers_target_after_non_comm_readback_error(self) -> None:
        commanded_reading = {
            "value": 298.5,
            "controls": {
                "main": {
                    "use_commanded_target": True,
                    "ready": True,
                    "moving": False,
                }
            },
        }
        self.temp.read_status = AsyncMock(return_value=commanded_reading)
        await self.manager.set_target("temperature", 245.0, 5.0, control="main")
        before = (await self.manager.poll_all())["temperature"]
        self.assertEqual((before.target, before.rate_per_minute), (245.0, 5.0))

        self.temp.hold = AsyncMock(return_value={"target": 298.5, "rate": 1.0})
        self.temp.read_status = AsyncMock(
            side_effect=[
                InstrumentError("temperature sensor glitch", "QD_TEMPERATURE"),
                commanded_reading,
            ]
        )
        with self.assertRaises(InstrumentError) as error:
            await self.manager.hold_instrument("temperature", control="main")
        self.assertEqual(error.exception.code, "QD_TEMPERATURE")
        self.assertFalse(self.manager.control_ready)
        self.assertIn(("temperature", "main"), self.manager._pending_hold_readbacks)
        with self.assertRaises(InstrumentError) as reconnect_error:
            self.manager._validate_recovered_state("temperature", before)
        self.assertEqual(reconnect_error.exception.code, "HOLD_UNCONFIRMED")

        recovered = (await self.manager.poll_all())["temperature"]
        self.assertTrue(self.manager.control_ready)
        self.assertEqual((recovered.target, recovered.rate_per_minute), (298.5, 1.0))
        self.assertEqual(
            (recovered.controls["main"].target, recovered.controls["main"].rate_per_minute),
            (298.5, 1.0),
        )
        self.assertNotIn(("temperature", "main"), self.manager._pending_hold_readbacks)
        self.assertNotIn(("temperature", "main"), self.manager._pending_hold_commands)
        self.manager._validate_recovered_state("temperature", recovered)

    async def test_pending_hold_command_cleared_by_set_target_or_normal_readback(self) -> None:
        commanded_reading = {
            "value": 298.5,
            "controls": {
                "main": {
                    "use_commanded_target": True,
                    "ready": True,
                    "moving": False,
                }
            },
        }
        self.temp.hold = AsyncMock(return_value={"target": 298.5, "rate": 1.0})
        with patch.object(
            self.temp,
            "read_status",
            AsyncMock(side_effect=InstrumentError("glitch", "QD_TEMPERATURE")),
        ):
            with self.assertRaises(InstrumentError):
                await self.manager.hold_instrument("temperature", control="main")
        self.assertIn(("temperature", "main"), self.manager._pending_hold_commands)

        await self.manager.set_target("temperature", 250.0, 4.0, control="main")
        self.assertNotIn(("temperature", "main"), self.manager._pending_hold_commands)
        self.assertNotIn(("temperature", "main"), self.manager._pending_hold_readbacks)
        with patch.object(self.temp, "read_status", AsyncMock(return_value=commanded_reading)):
            after_set = (await self.manager.poll_all())["temperature"]
        self.assertEqual((after_set.target, after_set.rate_per_minute), (250.0, 4.0))

        # 普通回路在延迟轮询恢复时必须丢弃暂存命令，沿用硬件实际回读值。
        self.temp.backend._current = 301.0
        self.temp.backend._target = 301.0
        self.temp.hold = AsyncMock(return_value={"target": 301.01, "rate": 5.0})
        with patch.object(self.temp, "read_status", side_effect=ValueError("malformed")):
            with self.assertRaises(InstrumentError):
                await self.manager.hold_instrument("temperature", control="main")
        self.assertIn(("temperature", "main"), self.manager._pending_hold_commands)
        recovered = (await self.manager.poll_all())["temperature"]
        self.assertEqual(recovered.target, 301.0)
        self.assertNotIn(("temperature", "main"), self.manager._pending_hold_commands)
        self.assertNotIn(("temperature", "main"), self.manager._pending_hold_readbacks)

    async def test_unconfirmed_second_hold_does_not_reuse_previous_pending_command(self) -> None:
        commanded_reading = {
            "value": 298.5,
            "controls": {
                "main": {
                    "use_commanded_target": True,
                    "ready": True,
                    "moving": False,
                }
            },
        }
        self.temp.hold = AsyncMock(return_value={"target": 298.5, "rate": 1.0})
        self.temp.read_status = AsyncMock(
            side_effect=InstrumentError("glitch", "QD_TEMPERATURE")
        )
        with self.assertRaises(InstrumentError):
            await self.manager.hold_instrument("temperature", control="main")
        self.assertIn(("temperature", "main"), self.manager._pending_hold_commands)

        self.temp.hold = AsyncMock(return_value=None)
        self.temp.read_status = AsyncMock(return_value=commanded_reading)
        with self.assertRaises(InstrumentError) as error:
            await self.manager.hold_instrument("temperature", control="main")
        self.assertEqual(error.exception.code, "HOLD_UNCONFIRMED")
        self.assertNotIn(("temperature", "main"), self.manager._pending_hold_commands)

        polled = (await self.manager.poll_all())["temperature"]
        self.assertIsNone(polled.target)
        self.assertIn(("temperature", "main"), self.manager._pending_hold_readbacks)
        self.assertTrue(polled.controls["main"].hold_unconfirmed)
        self.assertFalse(self.manager.control_ready)
        with self.assertRaises(InstrumentError) as wait_error:
            await self.engine._execute_wait(Command(CommandType.WAIT, {"wait_temperature": True}))
        self.assertEqual(wait_error.exception.code, "CONTROL_TARGET_UNAVAILABLE")

    async def test_sweep_endpoint_queued_on_lock_respects_stop_pause_and_error(self) -> None:
        for trigger in ("stop", "error", "pause"):
            with self.subTest(trigger=trigger):
                gate = self.manager._operation_gates["temperature"]
                scan = Command(
                    CommandType.SCAN_TEMPERATURE,
                    {"start": 300, "stop": 120, "steps": 2, "rate": 5, "mode": "Sweep"},
                    [Command(CommandType.REMARK, {"text": "point1"})],
                )
                self.engine._wait_for_stability = AsyncMock()
                original_set_target = self.temp.set_target
                writes = []
                lock_held = asyncio.Event()
                release_lock = asyncio.Event()

                async def hold_lock() -> None:
                    await gate.acquire(20)
                    try:
                        lock_held.set()
                        await release_lock.wait()
                    finally:
                        gate.release()

                holder_task: asyncio.Task[None] | None = None

                async def record_write(value, rate, mode="Settle", *, control):
                    writes.append(value)
                    return await original_set_target(value, rate, mode, control=control)

                original_execute = self.engine._execute_commands

                async def execute_and_lock(commands, prefix):
                    nonlocal holder_task
                    await original_execute(commands, prefix)
                    if any(cmd.type is CommandType.REMARK for cmd in commands) and holder_task is None:
                        holder_task = asyncio.create_task(hold_lock())
                        await lock_held.wait()

                async def driver() -> RunState:
                    return await self.engine.run(SequenceDocument([scan]))

                with (
                    patch.object(self.temp, "set_target", side_effect=record_write),
                    patch.object(self.engine, "_execute_commands", side_effect=execute_and_lock),
                ):
                    run_task = asyncio.create_task(driver())
                    await lock_held.wait()
                    # 让终点写入进入仪表锁等待队列。
                    for _ in range(20):
                        if gate._waiters:
                            break
                        await asyncio.sleep(0.01)
                    self.assertTrue(gate._waiters)
                    if trigger == "stop":
                        self.engine.request_stop()
                    elif trigger == "error":
                        self.manager.events.report(
                            Severity.ERROR, "test", "SIM_FATAL", "fatal error during lock wait"
                        )
                    else:
                        self.engine.pause()
                    release_lock.set()
                    assert holder_task is not None
                    await holder_task
                    if trigger == "pause":
                        await asyncio.sleep(0.05)
                        self.assertEqual(writes, [300])
                        self.engine.request_stop()
                    state = await asyncio.wait_for(run_task, 3)
                expected_state = RunState.FAULTED if trigger == "error" else RunState.STOPPED
                self.assertEqual(state, expected_state)
                self.assertEqual(writes, [300])

    async def test_sweep_waits_for_post_write_readback_within_tolerance_and_duplicate_start(self) -> None:
        # 1) 0 -> 10 Oe 在默认 20 Oe 容差内：后端忽略写入时，必须等待真实回读并报目标不匹配。
        field = self.manager.instruments["field"]
        field.backend._current = 0.0
        field.backend._target = 0.0
        await self.manager.poll_all()
        self.engine._wait_for_stability = AsyncMock()
        self.modules.measure_all = AsyncMock()
        scan = Command(
            CommandType.SCAN_FIELD,
            {"start": 0.0, "stop": 10.0, "steps": 2, "rate": 5.0, "unit": "Oe", "mode": "Sweep"},
            [Command(CommandType.MEASURE)],
        )

        async def noop_endpoint(value, rate, mode="Settle", *, control):
            if value == 0.0:
                field.backend._target = 0.0
                field.backend._current = 0.0

        async def poll_once(_):
            await self.manager.poll_all()

        with (
            patch.object(field, "set_target", side_effect=noop_endpoint),
            patch.object(self.engine, "_interruptible_sleep", side_effect=poll_once) as sleep_mock,
        ):
            state = await asyncio.wait_for(self.engine.run(SequenceDocument([scan])), 3)
        self.assertEqual(state, RunState.FAULTED)
        self.assertIn("CONTROL_TARGET_MISMATCH", self.codes)
        self.assertGreaterEqual(sleep_mock.await_count, 1)
        self.assertEqual(self.modules.measure_all.await_count, 1)

        # 2) 重复起始阈值 List [300, 300, 290]：终点写入后必须等到至少一次新回读才触发第 2 点采集。
        self.temp.backend._current = 300.0
        self.temp.backend._target = 300.0
        await self.manager.poll_all()
        list_scan = Command(
            CommandType.SCAN_TEMPERATURE,
            {"point_mode": "List", "points": "[300, 300, 290]", "rate": 5.0, "mode": "Sweep"},
            [Command(CommandType.MEASURE)],
        )
        measure_timestamps = []

        async def record_measure(*args, **kwargs):
            measure_timestamps.append(self.manager.latest["temperature"].timestamp)

        poll_steps = iter((299.5, 290.0))

        async def advance_poll(_):
            self.temp.backend._current = next(poll_steps, 290.0)
            await self.manager.poll_all()
            self.manager.latest["temperature"].timestamp += 1.0

        self.modules.measure_all = AsyncMock(side_effect=record_measure)
        with patch.object(self.engine, "_interruptible_sleep", side_effect=advance_poll):
            state = await asyncio.wait_for(self.engine.run(SequenceDocument([list_scan])), 3)
        self.assertEqual(state, RunState.COMPLETED)
        self.assertEqual(len(measure_timestamps), 3)
        self.assertNotEqual(measure_timestamps[0], measure_timestamps[1])

    async def test_preflight_rejects_broken_missing_and_cyclic_called_sequences_before_write(self) -> None:
        root = self.config.project_root
        bad_sub = root / "bad_sub.seq"
        bad_sub.write_text("T Set Field 100 Oe at 0 Oe/s\nT End Sequence\n", encoding="utf-8")
        cycle_a = root / "cycle_a.seq"
        cycle_b = root / "cycle_b.seq"
        cycle_a.write_text("T Call Sequence cycle_b.seq\nT End Sequence\n", encoding="utf-8")
        cycle_b.write_text("T Call Sequence cycle_a.seq\nT End Sequence\n", encoding="utf-8")

        cases = [
            ("parse_error", str(bad_sub), "SEQUENCE_PARSE_ERROR"),
            ("missing", str(root / "missing.seq"), "SEQUENCE_NOT_FOUND"),
            ("cycle", str(cycle_a), "SEQUENCE_CALL_CYCLE"),
        ]
        for name, sub_path, expected_code in cases:
            with self.subTest(case=name):
                self.codes.clear()
                self.manager.set_target = AsyncMock(return_value=True)
                doc = SequenceDocument([
                    Command(CommandType.SET_TEMPERATURE, {"target": 290, "rate": 5}),
                    Command(CommandType.CALL_SEQUENCE, {"path": sub_path}),
                ])
                state = await asyncio.wait_for(self.engine.run(doc), 3)
                self.assertEqual(state, RunState.FAULTED)
                self.assertIn(expected_code, self.codes)
                self.manager.set_target.assert_not_awaited()

    async def test_set_temperature_rejects_incompatible_panel_unit_before_write(self) -> None:
        temp_cfg = self.config.instrument("temperature")
        mk_readings = tuple(
            replace(reading, unit="mK") if reading.key == temp_cfg.main_reading else reading
            for reading in temp_cfg.readings
        )
        self.manager.instrument_configs["temperature"] = replace(
            temp_cfg, unit="mK", readings=mk_readings
        )
        self.manager.set_target = AsyncMock(return_value=True)
        doc = SequenceDocument([
            Command(CommandType.SET_TEMPERATURE, {"target": 10.0, "rate": 1.0}),
        ])
        state = await asyncio.wait_for(self.engine.run(doc), 3)
        self.assertEqual(state, RunState.FAULTED)
        self.assertIn("INVALID_SEQUENCE_PARAMETER", self.codes)
        self.manager.set_target.assert_not_awaited()

    async def test_hold_call_link_loss_invalidates_target_and_faults_without_replay(self) -> None:
        before = self.manager.snapshots()["temperature"]
        self.temp.hold = AsyncMock(side_effect=InstrumentError("offline", "LINK_LOST"))
        with self.assertRaises(InstrumentError) as error:
            await self.manager.hold_instrument("temperature", control="main")
        self.assertEqual(error.exception.code, "INSTRUMENT_WRITE_RESULT_UNKNOWN")
        self.temp.hold.assert_awaited_once()
        self.assertFalse(self.manager.control_ready)
        self.assertNotIn(("temperature", "main"), self.manager._expected_targets)
        self.assertIn(("temperature", "main"), self.manager._pending_hold_readbacks)
        with self.assertRaises(InstrumentError) as reconnect_error:
            self.manager._validate_recovered_state("temperature", before)
        self.assertEqual(reconnect_error.exception.code, "HOLD_UNCONFIRMED")

    async def test_unconfirmed_commanded_hold_blocks_wait_and_run_until_confirmed(self) -> None:
        moving_reading = {
            "value": 298.0,
            "controls": {
                "main": {
                    "use_commanded_target": True,
                    "ready": False,
                    "moving": True,
                }
            },
        }
        self.temp.hold = AsyncMock(return_value=None)
        self.temp.read_status = AsyncMock(return_value=moving_reading)
        with self.assertRaises(InstrumentError) as error:
            await self.manager.hold_instrument("temperature", control="main")
        self.assertEqual(error.exception.code, "HOLD_UNCONFIRMED")

        polled = (await self.manager.poll_all())["temperature"]
        self.assertTrue(polled.controls["main"].hold_unconfirmed)
        self.assertFalse(self.manager.control_ready)
        with self.assertRaises(InstrumentError) as wait_error:
            await self.engine._execute_wait(Command(CommandType.WAIT, {"wait_temperature": True}))
        self.assertEqual(wait_error.exception.code, "CONTROL_TARGET_UNAVAILABLE")

        state = await asyncio.wait_for(
            self.engine.run(SequenceDocument([Command(CommandType.WAIT, {"wait_temperature": True})])),
            3,
        )
        self.assertEqual(state, RunState.FAULTED)
        self.assertIn("PRIMARY_INSTRUMENT_NOT_READY", self.codes)

        await self.manager.set_target("temperature", 250.0, 5.0, control="main")
        recovered = (await self.manager.poll_all())["temperature"]
        self.assertFalse(recovered.controls["main"].hold_unconfirmed)
        self.assertEqual(recovered.target, 250.0)
        self.assertTrue(self.manager.control_ready)

    async def test_transient_warning_poll_failure_invalidates_stable_before_stale(self) -> None:
        # 先在宽裕的 stale_after_seconds 下进入 STABLE。
        self.manager.instrument_configs["temperature"] = replace(
            self.manager.instrument_configs["temperature"], stale_after_seconds=60.0
        )
        evaluator = self.manager._stability["temperature.main"]
        sample = self.manager.latest["temperature"]
        for i in range(12):
            result = evaluator.update(300.0, 300.0, sample.timestamp + i * 0.25)
        self.assertEqual(result.state, StabilityState.STABLE)
        sample.stability = StabilityState.STABLE
        sample.controls["main"].stability = StabilityState.STABLE

        notices = []
        self.manager.events.subscribe_occurrences(notices.append)
        with patch.object(
            self.temp,
            "read_status",
            AsyncMock(side_effect=InstrumentWarning("temporary read failure", "TEMP_READ")),
        ):
            failed = (await self.manager.poll_all())["temperature"]
        self.assertEqual(failed.stability, StabilityState.SETTLING)
        self.assertEqual(failed.controls["main"].stability, StabilityState.SETTLING)
        self.assertTrue(
            any(
                n.event.code == "TEMP_READ" and n.event.severity is Severity.WARNING
                for n in notices
            )
        )

        # 恢复后的首份样本不能跳过重新积累直接回到 STABLE。
        recovered = (await self.manager.poll_all())["temperature"]
        self.assertEqual(recovered.controls["main"].stability, StabilityState.SETTLING)
        self.assertEqual(recovered.stability, StabilityState.SETTLING)

    async def test_warning_poll_failure_invalidates_stable_before_slow_sibling_finishes(self) -> None:
        self.manager.instrument_configs["temperature"] = replace(
            self.manager.instrument_configs["temperature"], stale_after_seconds=60.0
        )
        evaluator = self.manager._stability["temperature.main"]
        sample = self.manager.latest["temperature"]
        for i in range(12):
            result = evaluator.update(300.0, 300.0, sample.timestamp + i * 0.25)
        self.assertEqual(result.state, StabilityState.STABLE)
        sample.stability = StabilityState.STABLE
        sample.controls["main"].stability = StabilityState.STABLE

        field = self.manager.instruments["field"]
        original_field_poll = field.read_status
        temp_failed = asyncio.Event()
        release_field = asyncio.Event()

        async def fail_temp():
            temp_failed.set()
            raise InstrumentWarning("temporary read failure", "TEMP_READ")

        async def slow_field():
            await release_field.wait()
            return await original_field_poll()

        with (
            patch.object(self.temp, "read_status", side_effect=fail_temp),
            patch.object(field, "read_status", side_effect=slow_field),
        ):
            poll_task = asyncio.create_task(self.manager.poll_all())
            await temp_failed.wait()
            await asyncio.sleep(0)
            # 另一台仪表仍在轮询阻塞期间，温度缓存 STABLE 必须已经撤销，Wait For 不能放行。
            self.assertEqual(
                self.manager.latest["temperature"].controls["main"].stability,
                StabilityState.SETTLING,
            )
            self.assertEqual(
                self.manager.latest["temperature"].stability,
                StabilityState.SETTLING,
            )
            wait_task = asyncio.create_task(
                self.engine._execute_wait(Command(CommandType.WAIT, {"wait_temperature": True}))
            )
            await asyncio.sleep(0.05)
            self.assertFalse(wait_task.done())
            wait_task.cancel()
            await asyncio.gather(wait_task, return_exceptions=True)
            release_field.set()
            await poll_task

    async def test_set_target_link_loss_faults_and_clears_commanded_target(self) -> None:
        commanded_reading = {
            "value": 290.0,
            "controls": {
                "main": {
                    "use_commanded_target": True,
                    "ready": True,
                    "moving": False,
                }
            },
        }
        self.temp.read_status = AsyncMock(return_value=commanded_reading)
        await self.manager.set_target("temperature", 290.0, 5.0, control="main")
        polled = (await self.manager.poll_all())["temperature"]
        self.assertEqual(polled.target, 290.0)

        self.temp.set_target = AsyncMock(side_effect=InstrumentError("offline", "LINK_LOST"))
        with self.assertRaises(InstrumentError) as error:
            await self.manager.set_target("temperature", 250.0, 5.0, control="main")
        self.assertEqual(error.exception.code, "INSTRUMENT_WRITE_RESULT_UNKNOWN")
        self.assertFalse(self.manager.control_ready)
        self.assertNotIn(("temperature", "main"), self.manager._expected_targets)

        after_poll = (await self.manager.poll_all())["temperature"]
        self.assertFalse(after_poll.connected)
        self.assertFalse(self.manager.control_ready)

        state = await asyncio.wait_for(
            self.engine.run(SequenceDocument([Command(CommandType.REMARK, {"text": "blocked"})])),
            3,
        )
        self.assertEqual(state, RunState.FAULTED)
        self.assertIn("PRIMARY_INSTRUMENT_NOT_READY", self.codes)

    async def test_empty_panel_unit_rejected_for_set_and_scan_before_write(self) -> None:
        for instrument_id, command in (
            ("temperature", Command(CommandType.SET_TEMPERATURE, {"target": 10.0, "rate": 1.0})),
            (
                "temperature",
                Command(
                    CommandType.SCAN_TEMPERATURE,
                    {"start": 10.0, "stop": 20.0, "steps": 2, "rate": 1.0},
                ),
            ),
            (
                "field",
                Command(CommandType.SET_FIELD, {"target": 1.0, "rate": 0.005, "unit": "T"}),
            ),
            (
                "field",
                Command(
                    CommandType.SCAN_FIELD,
                    {"start": 0.0, "stop": 1.0, "steps": 2, "rate": 0.005, "unit": "T"},
                ),
            ),
        ):
            with self.subTest(instrument_id=instrument_id, command=command.type.value):
                self.codes.clear()
                original_cfg = self.manager.instrument_configs[instrument_id]
                empty_readings = tuple(
                    replace(reading, unit="") if reading.key == original_cfg.main_reading else reading
                    for reading in original_cfg.readings
                )
                self.manager.instrument_configs[instrument_id] = replace(
                    original_cfg, unit="", readings=empty_readings
                )
                try:
                    with patch.object(self.manager, "set_target", AsyncMock(return_value=True)) as write:
                        state = await asyncio.wait_for(
                            self.engine.run(SequenceDocument([command])), 3
                        )
                    self.assertEqual(state, RunState.FAULTED)
                    self.assertIn("INVALID_SEQUENCE_PARAMETER", self.codes)
                    write.assert_not_awaited()
                finally:
                    self.manager.instrument_configs[instrument_id] = original_cfg

    async def test_primary_poll_error_blocks_seq_write_before_slow_sibling_finishes(self) -> None:
        field = self.manager.instruments["field"]
        original_field_poll = field.read_status
        temp_failed = asyncio.Event()
        release_field = asyncio.Event()

        async def fail_temp():
            temp_failed.set()
            raise InstrumentError("malformed payload", "INVALID_INSTRUMENT_READING")

        async def slow_field():
            await release_field.wait()
            return await original_field_poll()

        with (
            patch.object(self.temp, "read_status", side_effect=fail_temp),
            patch.object(field, "read_status", side_effect=slow_field),
            patch.object(self.temp, "set_target", AsyncMock()) as write_mock,
        ):
            poll_task = asyncio.create_task(self.manager.poll_all())
            await temp_failed.wait()
            await asyncio.sleep(0)
            self.assertFalse(self.manager.control_ready)
            self.assertIn("INVALID_INSTRUMENT_READING", self.codes)
            state = await asyncio.wait_for(
                self.engine.run(
                    SequenceDocument([Command(CommandType.SET_TEMPERATURE, {"target": 290, "rate": 5})])
                ),
                3,
            )
            self.assertEqual(state, RunState.FAULTED)
            write_mock.assert_not_awaited()
            release_field.set()
            await poll_task

    async def test_hold_in_flight_blocks_concurrent_run_and_wait_until_readback(self) -> None:
        sample = self.manager.latest["temperature"]
        sample.stability = StabilityState.STABLE
        sample.controls["main"].stability = StabilityState.STABLE

        hold_sent = asyncio.Event()
        release_readback = asyncio.Event()
        original_read_status = self.temp.read_status

        async def slow_readback():
            hold_sent.set()
            await release_readback.wait()
            return await original_read_status()

        with patch.object(self.temp, "read_status", side_effect=slow_readback):
            hold_task = asyncio.create_task(
                self.manager.hold_instrument("temperature", control="main")
            )
            await hold_sent.wait()
            self.assertFalse(self.manager.control_ready)
            with self.assertRaises(InstrumentError) as run_error:
                self.manager.ensure_run_ready()
            self.assertEqual(run_error.exception.code, "PRIMARY_INSTRUMENT_NOT_READY")
            with self.assertRaises(InstrumentError) as wait_error:
                await self.engine._execute_wait(
                    Command(CommandType.WAIT, {"wait_temperature": True})
                )
            self.assertEqual(wait_error.exception.code, "CONTROL_TARGET_UNAVAILABLE")

            release_readback.set()
            await hold_task
        self.assertTrue(self.manager.control_ready)
        self.assertFalse(self.manager.latest["temperature"].controls["main"].hold_unconfirmed)

    async def test_in_process_connection_reset_faults_set_target_and_hold(self) -> None:
        commanded_reading = {
            "value": 290.0,
            "controls": {
                "main": {
                    "use_commanded_target": True,
                    "ready": True,
                    "moving": False,
                }
            },
        }
        self.temp.read_status = AsyncMock(return_value=commanded_reading)
        await self.manager.set_target("temperature", 290.0, 5.0, control="main")
        await self.manager.poll_all()
        with patch.object(self.temp.backend, "set_target", side_effect=ConnectionResetError("reset")):
            with self.assertRaises(InstrumentError) as error:
                await self.manager.set_target("temperature", 250.0, 5.0, control="main")
        self.assertEqual(error.exception.code, "INSTRUMENT_WRITE_RESULT_UNKNOWN")
        self.assertFalse(self.manager.control_ready)
        self.assertNotIn(("temperature", "main"), self.manager._expected_targets)

        # Hold 路径同样将原生 ConnectionResetError 转入写入结果不明故障态。
        field = self.manager.instruments["field"]
        with patch.object(field.backend, "hold", side_effect=ConnectionResetError("reset")):
            with self.assertRaises(InstrumentError) as hold_error:
                await self.manager.hold_instrument("field", control="main")
        self.assertEqual(hold_error.exception.code, "INSTRUMENT_WRITE_RESULT_UNKNOWN")
        self.assertNotIn(("field", "main"), self.manager._expected_targets)
        self.assertIn(("field", "main"), self.manager._pending_hold_readbacks)

    async def test_scan_endpoints_are_not_silently_rounded_before_validation(self) -> None:
        temp_cfg = self.config.instrument("temperature")
        panel = temp_cfg.panel("main")
        strict_panel = replace(
            panel,
            min_value=1.8,
            max_value=300.0,
            setpoint_decimals=3,
            fine_setpoint_below=None,
        )
        strict_temp = replace(
            temp_cfg,
            min_value=1.8,
            max_value=300.0,
            panels=tuple(strict_panel if p.id == "main" else p for p in temp_cfg.panels),
        )
        field_cfg = self.config.instrument("field")
        field_panel = field_cfg.panel("main")
        strict_field_panel = replace(
            field_panel,
            min_value=-500.0,
            max_value=90000.0,
            setpoint_decimals=1,
            fine_setpoint_below=None,
        )
        strict_field = replace(
            field_cfg,
            min_value=-500.0,
            max_value=90000.0,
            panels=tuple(strict_field_panel if p.id == "main" else p for p in field_cfg.panels),
        )
        self.manager.instrument_configs["temperature"] = strict_temp
        self.manager.instrument_configs["field"] = strict_field
        self.manager.config = replace(
            self.manager.config,
            instrument_instances=tuple(
                strict_temp
                if inst.id == "temperature"
                else (strict_field if inst.id == "field" else inst)
                for inst in self.manager.config.instrument_instances
            ),
        )

        cases = [
            (
                "linear_over_max",
                Command(
                    CommandType.SCAN_TEMPERATURE,
                    {"start": 300.0004, "stop": 10.0, "steps": 3, "rate": 5.0},
                ),
                "TARGET_OUT_OF_RANGE",
            ),
            (
                "linear_over_precision",
                Command(
                    CommandType.SCAN_TEMPERATURE,
                    {"start": 100.0, "stop": 10.1234, "steps": 3, "rate": 5.0},
                ),
                "SETPOINT_PRECISION",
            ),
            (
                "log_over_max",
                Command(
                    CommandType.SCAN_TEMPERATURE,
                    {"point_mode": "Log", "start": 10.0, "stop": 300.0004, "steps": 4, "rate": 5.0},
                ),
                "TARGET_OUT_OF_RANGE",
            ),
            (
                "nearest_polarity_over_precision",
                Command(
                    CommandType.SCAN_FIELD,
                    {
                        "start": 100.0,
                        "stop": 400.12,
                        "steps": 3,
                        "rate": 5.0,
                        "unit": "Oe",
                        "nearest_polarity": True,
                    },
                ),
                "SETPOINT_PRECISION",
            ),
            (
                "nearest_polarity_inverted_over_min",
                Command(
                    CommandType.SCAN_FIELD,
                    {
                        "start": 100.0,
                        "stop": 500.04,
                        "steps": 3,
                        "rate": 5.0,
                        "unit": "Oe",
                        "nearest_polarity": True,
                    },
                ),
                "SETPOINT_PRECISION",
            ),
            (
                "nearest_polarity_inverted_over_min_exact",
                Command(
                    CommandType.SCAN_FIELD,
                    {
                        "start": 100.0,
                        "stop": 500.1,
                        "steps": 3,
                        "rate": 5.0,
                        "unit": "Oe",
                        "nearest_polarity": True,
                    },
                ),
                "TARGET_OUT_OF_RANGE",
            ),
        ]
        for name, command, expected_code in cases:
            with self.subTest(case=name):
                self.codes.clear()
                with patch.object(self.manager, "set_target", AsyncMock(return_value=True)) as write:
                    state = await asyncio.wait_for(
                        self.engine.run(SequenceDocument([command])), 3
                    )
                self.assertEqual(state, RunState.FAULTED)
                self.assertIn(expected_code, self.codes)
                write.assert_not_awaited()

        # 合法端点在自动插值产生的非整除中间点上仍应正常通过预检。
        self.codes.clear()
        self.engine._wait_for_stability = AsyncMock()
        with patch.object(self.manager, "set_target", AsyncMock(return_value=True)) as write:
            state = await asyncio.wait_for(
                self.engine.run(
                    SequenceDocument([
                        Command(
                            CommandType.SCAN_TEMPERATURE,
                            {"start": 10.0, "stop": 20.0, "steps": 4, "rate": 5.0},
                        )
                    ])
                ),
                3,
            )
        self.assertEqual(state, RunState.COMPLETED)
        self.assertEqual(
            [call.args[1] for call in write.await_args_list],
            [10.0, 13.333, 16.667, 20.0],
        )

    async def test_shared_control_loop_enforces_primary_panel_limits_regardless_of_order(self) -> None:
        temp_cfg = self.config.instrument("temperature")
        primary_panel = replace(temp_cfg.panel("main"), min_value=1.8, max_value=305.0, order=2)
        looser_panel = replace(
            primary_panel,
            id="aux_control",
            display_name="Aux Control",
            role="none",
            min_value=1.8,
            max_value=400.0,
            order=1,
        )
        shared_temp = replace(
            temp_cfg,
            panels=(looser_panel, primary_panel),
        )
        self.manager.instrument_configs["temperature"] = shared_temp
        self.manager.config = replace(
            self.manager.config,
            instrument_instances=tuple(
                shared_temp if inst.id == "temperature" else inst
                for inst in self.manager.config.instrument_instances
            ),
        )
        for command in (
            Command(CommandType.SET_TEMPERATURE, {"target": 330.0, "rate": 5.0}),
            Command(
                CommandType.SCAN_TEMPERATURE,
                {"start": 300.0, "stop": 330.0, "steps": 2, "rate": 5.0},
            ),
        ):
            with self.subTest(command=command.type.value):
                self.codes.clear()
                with patch.object(self.temp, "set_target", AsyncMock()) as write:
                    state = await asyncio.wait_for(
                        self.engine.run(SequenceDocument([command])), 3
                    )
                self.assertEqual(state, RunState.FAULTED)
                self.assertIn("TARGET_OUT_OF_RANGE", self.codes)
                write.assert_not_awaited()

    async def test_hold_call_in_flight_blocks_concurrent_run_and_wait_and_restores_on_warning(self) -> None:
        sample = self.manager.latest["temperature"]
        sample.stability = StabilityState.STABLE
        sample.controls["main"].stability = StabilityState.STABLE

        hold_started = asyncio.Event()
        release_hold = asyncio.Event()
        original_hold = self.temp.hold

        async def blocking_hold(*, control):
            hold_started.set()
            await release_hold.wait()
            return await original_hold(control=control)

        with patch.object(self.temp, "hold", side_effect=blocking_hold):
            hold_task = asyncio.create_task(
                self.manager.hold_instrument("temperature", control="main")
            )
            await hold_started.wait()
            self.assertFalse(self.manager.control_ready)
            with self.assertRaises(InstrumentError) as run_error:
                self.manager.ensure_run_ready()
            self.assertEqual(run_error.exception.code, "PRIMARY_INSTRUMENT_NOT_READY")
            with self.assertRaises(InstrumentError) as wait_error:
                await self.engine._execute_wait(
                    Command(CommandType.WAIT, {"wait_temperature": True})
                )
            self.assertEqual(wait_error.exception.code, "CONTROL_TARGET_UNAVAILABLE")

            release_hold.set()
            await hold_task
        self.assertTrue(self.manager.control_ready)

        # 明确拒绝（InstrumentWarning）不会破坏原稳定状态或遗留 hold_unconfirmed。
        sample = self.manager.latest["temperature"]
        sample.stability = StabilityState.STABLE
        sample.controls["main"].stability = StabilityState.STABLE
        with patch.object(
            self.temp, "hold", AsyncMock(side_effect=InstrumentWarning("busy", "HOLD_REJECTED"))
        ):
            with self.assertRaises(InstrumentWarning):
                await self.manager.hold_instrument("temperature", control="main")
        self.assertTrue(self.manager.control_ready)
        self.assertFalse(sample.controls["main"].hold_unconfirmed)
        self.assertEqual(sample.controls["main"].stability, StabilityState.STABLE)

    async def test_slow_sibling_poll_still_reports_stale_reading_error(self) -> None:
        temp_cfg = replace(
            self.manager.instrument_configs["temperature"], stale_after_seconds=0.05
        )
        self.manager.instrument_configs["temperature"] = temp_cfg
        self.manager.config = replace(
            self.manager.config,
            instrument_instances=tuple(
                temp_cfg if inst.id == "temperature" else inst
                for inst in self.manager.config.instrument_instances
            ),
            alarms=replace(self.manager.config.alarms, stale_reading=Severity.ERROR),
        )
        field = self.manager.instruments["field"]
        original_field_poll = field.read_status

        async def slow_field():
            await asyncio.sleep(0.1)
            return await original_field_poll()

        notices = []
        self.manager.events.subscribe_occurrences(notices.append)
        with patch.object(field, "read_status", side_effect=slow_field):
            snapshots = await self.manager.poll_all()
        self.assertEqual(snapshots["temperature"].stability, StabilityState.STALE)
        stale_errors = [
            n
            for n in notices
            if n.event.code == "STALE_READING"
            and n.event.source == "temperature"
            and n.event.severity is Severity.ERROR
            and not n.is_resolution
        ]
        self.assertEqual(len(stale_errors), 1)

    async def test_in_process_poll_connection_reset_marks_unavailable_and_blocks_seq(self) -> None:
        with (
            patch.object(
                self.temp.backend, "read_status", side_effect=ConnectionResetError("reset")
            ),
            patch.object(self.temp, "set_target", AsyncMock()) as write,
        ):
            await self.manager.poll_all()
            self.assertFalse(self.manager.control_ready)
            state = await asyncio.wait_for(
                self.engine.run(
                    SequenceDocument([Command(CommandType.SET_TEMPERATURE, {"target": 290, "rate": 5})])
                ),
                3,
            )
        self.assertEqual(state, RunState.FAULTED)
        self.assertIn("PRIMARY_INSTRUMENT_NOT_READY", self.codes)
        write.assert_not_awaited()

    async def test_manual_set_target_in_flight_blocks_concurrent_seq_wait_and_measure(self) -> None:
        for scenario in ("unset_initial", "already_stable"):
            with self.subTest(scenario=scenario):
                self.codes.clear()
                sample = self.manager.latest["temperature"]
                if scenario == "unset_initial":
                    sample.target = None
                    sample.controls["main"].target = None
                    sample.stability = StabilityState.MOVING
                    sample.controls["main"].stability = StabilityState.MOVING
                else:
                    sample.target = 300.0
                    sample.controls["main"].target = 300.0
                    sample.stability = StabilityState.STABLE
                    sample.controls["main"].stability = StabilityState.STABLE

                write_entered = asyncio.Event()
                release_write = asyncio.Event()
                original_set_target = self.temp.set_target

                async def blocking_set(value, rate, mode="Settle", *, control):
                    write_entered.set()
                    await release_write.wait()
                    return await original_set_target(value, rate, mode, control=control)

                self.modules.measure_all = AsyncMock()
                with patch.object(self.temp, "set_target", side_effect=blocking_set):
                    manual_task = asyncio.create_task(
                        self.manager.set_target(
                            "temperature", 250.0, 5.0, control="main", origin="manual"
                        )
                    )
                    await write_entered.wait()
                    self.assertFalse(self.manager.control_ready)
                    seq = SequenceDocument([
                        Command(CommandType.WAIT, {"wait_temperature": True}),
                        Command(CommandType.MEASURE),
                    ])
                    state = await asyncio.wait_for(self.engine.run(seq), 3)
                    self.assertEqual(state, RunState.FAULTED)
                    self.assertIn("PRIMARY_INSTRUMENT_NOT_READY", self.codes)
                    self.modules.measure_all.assert_not_awaited()

                    release_write.set()
                    self.assertTrue(await manual_task)
                self.assertTrue(self.manager.control_ready)
                self.assertEqual(self.manager.latest["temperature"].target, 250.0)
                self.assertEqual(
                    self.manager.latest["temperature"].controls["main"].stability,
                    StabilityState.MOVING,
                )

    async def test_hold_unclassified_exception_invalidates_target_and_blocks_wait(self) -> None:
        commanded_reading = {
            "value": 298.0,
            "controls": {
                "main": {
                    "use_commanded_target": True,
                    "ready": True,
                    "moving": False,
                }
            },
        }
        self.temp.read_status = AsyncMock(return_value=commanded_reading)
        await self.manager.set_target("temperature", 290.0, 5.0, control="main")
        sample = (await self.manager.poll_all())["temperature"]
        self.assertEqual(sample.target, 290.0)
        self.manager.latest["temperature"].stability = StabilityState.STABLE
        self.manager.latest["temperature"].controls["main"].stability = StabilityState.STABLE

        with patch.object(
            self.temp,
            "hold",
            AsyncMock(
                side_effect=InstrumentError(
                    "RuntimeError: failed after writing hold",
                    "UNHANDLED_INSTRUMENT_EXCEPTION",
                    "hold",
                )
            ),
        ):
            with self.assertRaises(InstrumentError) as error:
                await self.manager.hold_instrument("temperature", control="main")
        self.assertEqual(error.exception.code, "UNHANDLED_INSTRUMENT_EXCEPTION")
        self.assertFalse(self.manager.control_ready)
        self.assertNotIn(("temperature", "main"), self.manager._expected_targets)
        self.assertIn(("temperature", "main"), self.manager._pending_hold_readbacks)

        # 后续轮询不得沿用旧命令目标 290 K，也不得放行 Wait For。
        polled = (await self.manager.poll_all())["temperature"]
        self.assertIsNone(polled.target)
        self.assertTrue(polled.controls["main"].hold_unconfirmed)
        self.assertFalse(self.manager.control_ready)
        with self.assertRaises(InstrumentError) as wait_error:
            await self.engine._execute_wait(
                Command(CommandType.WAIT, {"wait_temperature": True})
            )
        self.assertEqual(wait_error.exception.code, "CONTROL_TARGET_UNAVAILABLE")

    async def test_lost_current_and_target_on_connected_poll_raises_target_unavailable(self) -> None:
        panel = self.config.instrument("temperature").panel("main")
        sample = self.manager.latest["temperature"]
        state = sample.controls["main"]

        for mode in ("settle", "wait", "sweep"):
            with self.subTest(mode=mode):
                sample.timestamp = time.monotonic()
                sample.current = None
                sample.target = None
                sample.activity = InstrumentActivity.HOLDING
                sample.stability = StabilityState.MOVING
                state.current = None
                state.target = None
                state.activity = InstrumentActivity.HOLDING
                state.stability = StabilityState.MOVING
                state.target_pending_readback = False
                state.hold_unconfirmed = False
                self.engine._requested_targets[panel.key] = 290.0
                self.assertFalse(self.manager.control_ready)

                with self.assertRaises(InstrumentError) as error:
                    if mode == "settle":
                        await asyncio.wait_for(
                            self.engine._wait_for_stability("temperature", panel), 1
                        )
                    elif mode == "wait":
                        await asyncio.wait_for(
                            self.engine._execute_wait(
                                Command(CommandType.WAIT, {"wait_temperature": True})
                            ),
                            1,
                        )
                    else:
                        await asyncio.wait_for(
                            self.engine._wait_for_sweep_point(
                                "temperature", panel, 295.0, 290.0, -1
                            ),
                            1,
                        )
                self.assertEqual(error.exception.code, "CONTROL_TARGET_UNAVAILABLE")

    async def test_set_target_unclassified_error_invalidates_pending_hold_and_blocks_wait(self) -> None:
        commanded_reading = {
            "value": 290.0,
            "controls": {
                "main": {
                    "use_commanded_target": True,
                    "ready": False,
                    "moving": True,
                }
            },
        }
        self.temp.read_status = AsyncMock(return_value=commanded_reading)
        await self.manager.set_target("temperature", 290.0, 5.0, control="main")
        await self.manager.poll_all()

        # 先制造一个暂存的 Hold 命令（Hold 成功但非通信回读失败）。
        self.temp.hold = AsyncMock(return_value={"target": 298.5, "rate": 1.0})
        with patch.object(
            self.temp,
            "read_status",
            AsyncMock(side_effect=InstrumentError("glitch", "QD_TEMPERATURE")),
        ):
            with self.assertRaises(InstrumentError):
                await self.manager.hold_instrument("temperature", control="main")
        self.assertIn(("temperature", "main"), self.manager._pending_hold_commands)

        # 随后 Set 进入后端写入后抛出未分类异常：必须清除暂存 Hold 命令，且下次轮询保持未确认，不能放行 Wait For。
        with patch.object(
            self.temp,
            "set_target",
            AsyncMock(
                side_effect=InstrumentError(
                    "RuntimeError: failed after writing 240 K",
                    "UNHANDLED_INSTRUMENT_EXCEPTION",
                    "set_target",
                )
            ),
        ):
            with self.assertRaises(InstrumentError) as error:
                await self.manager.set_target("temperature", 240.0, 5.0, control="main")
        self.assertEqual(error.exception.code, "UNHANDLED_INSTRUMENT_EXCEPTION")
        self.assertNotIn(("temperature", "main"), self.manager._pending_hold_commands)
        self.assertIn(("temperature", "main"), self.manager._pending_hold_readbacks)
        self.assertFalse(self.manager.control_ready)

        polled = (await self.manager.poll_all())["temperature"]
        self.assertIsNone(polled.target)
        self.assertTrue(polled.controls["main"].hold_unconfirmed)
        self.assertFalse(self.manager.control_ready)
        with self.assertRaises(InstrumentError) as wait_error:
            await self.engine._execute_wait(
                Command(CommandType.WAIT, {"wait_temperature": True})
            )
        self.assertEqual(wait_error.exception.code, "CONTROL_TARGET_UNAVAILABLE")

    async def test_wait_delay_detects_target_change_and_prevents_measure(self) -> None:
        self.modules.measure_all = AsyncMock()
        sample = self.manager.latest["temperature"]
        state = sample.controls["main"]
        sample.current = 300.0
        sample.target = 300.0
        sample.stability = StabilityState.STABLE
        state.current = 300.0
        state.target = 300.0
        state.stability = StabilityState.STABLE

        async def mutate_during_delay() -> None:
            await asyncio.sleep(0.05)
            sample.timestamp = time.monotonic()
            sample.current = 290.0
            sample.target = 290.0
            sample.stability = StabilityState.STABLE
            state.current = 290.0
            state.target = 290.0
            state.stability = StabilityState.STABLE

        self.engine._wait_for_stability = AsyncMock()
        doc = SequenceDocument([
            Command(CommandType.SET_TEMPERATURE, {"target": 300.0, "rate": 5.0}),
            Command(CommandType.WAIT, {"wait_temperature": True, "seconds": 0.4}),
            Command(CommandType.MEASURE),
        ])
        # 让 Set 后的首次轮询确认 300 K 并进入 STABLE，再在 Delay 期间改设到 290 K。
        original_set = self.manager.set_target

        async def set_and_stabilize(*args, **kwargs):
            ok = await original_set(*args, **kwargs)
            sample.timestamp = time.monotonic()
            state.target_pending_readback = False
            sample.stability = StabilityState.STABLE
            state.stability = StabilityState.STABLE
            return ok

        mutator = asyncio.create_task(mutate_during_delay())
        try:
            with patch.object(self.manager, "set_target", side_effect=set_and_stabilize):
                result = await asyncio.wait_for(self.engine.run(doc), 3)
        finally:
            await mutator
        self.assertEqual(result, RunState.FAULTED)
        self.assertIn("CONTROL_TARGET_MISMATCH", self.codes)
        self.modules.measure_all.assert_not_awaited()

    async def test_queued_seq_write_rejects_target_lost_while_waiting_for_lock(self) -> None:
        gate = self.manager._operation_gates["temperature"]
        poll_holding = asyncio.Event()
        release_poll = asyncio.Event()
        original_read_status = self.temp.read_status

        async def blocking_poll_losing_target():
            poll_holding.set()
            await release_poll.wait()
            reading = dict(await original_read_status())
            reading["target"] = None
            return reading

        writes = []
        original_set = self.temp.set_target

        async def record_write(value, rate, mode="Settle", *, control):
            writes.append(value)
            return await original_set(value, rate, mode, control=control)

        doc = SequenceDocument([
            Command(CommandType.SET_TEMPERATURE, {"target": 300.0, "rate": 5.0}),
            Command(CommandType.SET_TEMPERATURE, {"target": 200.0, "rate": 5.0}),
        ])
        poll_task: asyncio.Task[object] | None = None
        original_manager_set = self.manager.set_target

        async def set_then_start_poll(instrument_id, value, rate, mode="Settle", *, control, origin="sequence"):
            nonlocal poll_task
            applied = await original_manager_set(
                instrument_id, value, rate, mode, control=control, origin=origin
            )
            if value == 300.0 and poll_task is None:
                poll_task = asyncio.create_task(self.manager.poll_all())
                await poll_holding.wait()
            return applied

        with (
            patch.object(self.temp, "read_status", side_effect=blocking_poll_losing_target),
            patch.object(self.temp, "set_target", side_effect=record_write),
            patch.object(self.manager, "set_target", side_effect=set_then_start_poll),
        ):
            run_task = asyncio.create_task(self.engine.run(doc))
            await poll_holding.wait()
            for _ in range(20):
                if gate._waiters:
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(gate._waiters)
            release_poll.set()
            assert poll_task is not None
            await poll_task
            state = await asyncio.wait_for(run_task, 3)

        self.assertEqual(state, RunState.FAULTED)
        self.assertIn("CONTROL_TARGET_UNAVAILABLE", self.codes)
        self.assertEqual(writes, [300.0])

    async def test_shared_control_block_reason_matches_runtime_during_manual_set(self) -> None:
        from concurrent.futures import Future
        from labcontrol.instrument_manager import control_block_reason

        write_entered = asyncio.Event()
        release_write = asyncio.Event()
        original_set = self.temp.set_target

        async def blocking_set(value, rate, mode="Settle", *, control):
            write_entered.set()
            await release_write.wait()
            return await original_set(value, rate, mode, control=control)

        with patch.object(self.temp, "set_target", side_effect=blocking_set):
            task = asyncio.create_task(
                self.manager.set_target(
                    "temperature", 250.0, 5.0, control="main", origin="manual"
                )
            )
            await write_entered.wait()
            # 写入进行中：共享函数与运行时检查都必须返回阻塞原因。
            runtime_reason = self.manager.control_block_reason()
            shared_reason = control_block_reason(self.config, self.manager.snapshots())
            self.assertIsNotNone(runtime_reason)
            self.assertEqual(shared_reason, runtime_reason)
            release_write.set()
            self.assertTrue(await task)

        # 写入完成后（即使尚未收到下一次状态轮询，target_pending_readback 仍为 True），非阻塞 Set 允许 Run。
        self.assertTrue(self.manager.latest["temperature"].controls["main"].target_pending_readback)
        self.assertFalse(self.manager.latest["temperature"].controls["main"].target_write_in_progress)
        self.assertIsNone(self.manager.control_block_reason())
        self.assertIsNone(control_block_reason(self.config, self.manager.snapshots()))

        # MainWindow 发起主控手动 Set 后立即禁用 Run，Future 完成后立即恢复可用。
        manual_future: Future[bool] = Future()
        fake_button = SimpleNamespace(
            enabled=True,
            tooltip="",
            setEnabled=lambda value: setattr(fake_button, "enabled", value),
            setToolTip=lambda text: setattr(fake_button, "tooltip", text),
        )
        fake_status_bar = SimpleNamespace(showMessage=lambda *args, **kwargs: None)
        fake_window = SimpleNamespace(
            config=self.config,
            TERMINAL_STATES=MainWindow.TERMINAL_STATES,
            current_run_state=RunState.IDLE,
            _pending_run=None,
            current_snapshots=self.manager.snapshots(),
            run_button=fake_button,
            _pending_manual_operations=[],
            _pending_primary_manual_writes=[],
            runtime=SimpleNamespace(set_target=lambda *a, **kw: manual_future),
            statusBar=lambda: fake_status_bar,
        )
        fake_window._primary_manual_write_label = MainWindow._primary_manual_write_label.__get__(fake_window)
        fake_window._update_run_availability = MainWindow._update_run_availability.__get__(fake_window)
        MainWindow._manual_set_target(fake_window, "temperature", "main", 250.0, 5.0, None)
        self.assertFalse(fake_button.enabled)
        self.assertIn("target change is in progress", fake_button.tooltip)
        manual_future.set_result(True)
        MainWindow._check_pending_manual_operations(fake_window)
        self.assertTrue(fake_button.enabled)

    async def test_wait_delay_waits_for_pending_readback_after_event_response_zeroes_field(
        self,
    ) -> None:
        self.modules.measure_all = AsyncMock()
        field = self.manager.instruments["field"]
        field.backend._current = 0.0
        field.backend._target = 0.0
        await self.manager.poll_all()
        doc = SequenceDocument([
            Command(CommandType.SET_FIELD, {"target": 500.0, "rate": 50.0, "unit": "Oe"}),
            Command(CommandType.WAIT, {"wait_field": True, "seconds": 0.2}),
            Command(CommandType.MEASURE),
        ])

        event_fired = asyncio.Event()
        delay_sleep_done = asyncio.Event()
        original_set = self.manager.set_target

        async def stabilize_after_seq_set(
            instrument_id, value, rate, mode="Settle", *, control, origin="sequence"
        ):
            ok = await original_set(
                instrument_id, value, rate, mode, control=control, origin=origin
            )
            if origin == "sequence" and instrument_id == "field" and value == 500.0:
                field.backend._current = 500.0
                field.backend._target = 500.0
                await self.manager.poll_all()
                snap = self.manager.latest["field"]
                snap.stability = StabilityState.STABLE
                snap.controls["main"].stability = StabilityState.STABLE
            return ok

        original_sleep = self.engine._interruptible_sleep
        sleep_calls = 0

        async def sleep_with_late_event_response(seconds: float) -> None:
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls == 1 and seconds >= 0.1:
                await original_sleep(seconds * 0.7)
                # Delay 最后一个周期内事件响应归零：写入完成但尚未轮询，target_pending_readback=True。
                await original_set(
                    "field", 0.0, 500.0, control="main", origin="event_response"
                )
                self.assertTrue(
                    self.manager.latest["field"].controls["main"].target_pending_readback
                )
                event_fired.set()
                await original_sleep(seconds * 0.3)
                delay_sleep_done.set()
                return
            await original_sleep(seconds)

        async def delayed_readback_poll() -> None:
            await delay_sleep_done.wait()
            await asyncio.sleep(0.02)
            # 模拟归零写入后的首次新鲜轮询：target=0 且仍在 MOVING。
            await self.manager.poll_all()

        poller = asyncio.create_task(delayed_readback_poll())
        try:
            with (
                patch.object(self.manager, "set_target", side_effect=stabilize_after_seq_set),
                patch.object(
                    self.engine,
                    "_interruptible_sleep",
                    side_effect=sleep_with_late_event_response,
                ),
            ):
                result = await asyncio.wait_for(self.engine.run(doc), 3)
        finally:
            if not poller.done():
                poller.cancel()
            try:
                await poller
            except asyncio.CancelledError:
                pass

        self.assertTrue(event_fired.is_set())
        self.assertEqual(result, RunState.FAULTED)
        self.assertIn("CONTROL_TARGET_MISMATCH", self.codes)
        self.modules.measure_all.assert_not_awaited()

    async def test_wait_delay_detects_preexisting_target_change_while_moving(self) -> None:
        self.modules.measure_all = AsyncMock()
        field = self.manager.instruments["field"]
        field.backend._current = 500.0
        field.backend._target = 500.0
        await self.manager.poll_all()
        field_snapshot = self.manager.latest["field"]
        field_snapshot.stability = StabilityState.STABLE
        field_snapshot.controls["main"].stability = StabilityState.STABLE

        # 本轮 SEQ 未调用 Set Field，沿用运行前已稳定的 500 Oe 目标。
        doc = SequenceDocument([
            Command(CommandType.WAIT, {"wait_field": True, "seconds": 0.3}),
            Command(CommandType.MEASURE),
        ])

        async def change_field_during_delay() -> None:
            await asyncio.sleep(0.05)
            await field.set_target(200.0, 100.0, control="main")
            await self.manager.poll_all()
            state = self.manager.latest["field"].controls["main"]
            self.assertEqual(state.target, 200.0)
            self.assertFalse(state.target_pending_readback)
            self.assertIs(state.activity, InstrumentActivity.MOVING)

        mutator = asyncio.create_task(change_field_during_delay())
        try:
            result = await asyncio.wait_for(self.engine.run(doc), 3)
        finally:
            if not mutator.done():
                mutator.cancel()
            try:
                await mutator
            except asyncio.CancelledError:
                pass

        self.assertEqual(result, RunState.FAULTED)
        self.assertIn("CONTROL_TARGET_MISMATCH", self.codes)
        self.modules.measure_all.assert_not_awaited()

    async def test_transient_target_loss_during_module_command_faults_before_measure(
        self,
    ) -> None:
        self.modules.measure_all = AsyncMock()
        self.modules.sequence_command_issues = lambda _cmd: ()
        field = self.manager.instruments["field"]
        original_read_status = field.read_status
        poll_phase = {"drop_target": False}

        async def status_with_optional_missing_target():
            reading = dict(await original_read_status())
            if poll_phase["drop_target"]:
                reading["target"] = None
            return reading

        async def long_module_command(_command, _parameters=None):
            poll_phase["drop_target"] = True
            await self.manager.poll_all()
            self.assertIsNone(self.manager.latest["field"].controls["main"].target)
            poll_phase["drop_target"] = False
            await self.manager.poll_all()
            self.assertEqual(self.manager.latest["field"].controls["main"].target, 500.0)
            return True

        self.modules.execute_sequence_command = AsyncMock(side_effect=long_module_command)
        doc = SequenceDocument([
            Command(CommandType.SET_FIELD, {"target": 500.0, "rate": 50.0, "unit": "Oe"}),
            Command(
                CommandType.MODULE_COMMAND,
                {},
                module_id="mock_module",
                module_command_id="long_step",
            ),
            Command(CommandType.MEASURE),
        ])

        with patch.object(
            field, "read_status", side_effect=status_with_optional_missing_target
        ):
            result = await asyncio.wait_for(self.engine.run(doc), 3)

        self.assertEqual(result, RunState.FAULTED)
        self.assertIn("CONTROL_TARGET_UNAVAILABLE", self.codes)
        self.modules.execute_sequence_command.assert_awaited_once()
        self.modules.measure_all.assert_not_awaited()

    async def test_failed_manual_primary_write_keeps_run_disabled_until_post_error_snapshot(
        self,
    ) -> None:
        from concurrent.futures import Future
        from labcontrol.runtime import RuntimeService

        healthy_snapshots = self.manager.snapshots()
        with patch.object(
            self.temp, "set_target", side_effect=RuntimeError("unclassified driver error")
        ):
            with self.assertRaises(RuntimeError):
                await self.manager.set_target(
                    "temperature", 250.0, 5.0, control="main", origin="manual"
                )
        self.assertFalse(self.manager.control_ready)
        fault_snapshots = self.manager.snapshots()

        # 验证 RuntimeService 在手动控制异常返回前也会主动推送最新故障快照。
        service = RuntimeService(self.config)
        service.instruments = self.manager
        with self.assertRaises(RuntimeError):
            await service._run_manual_control(self._raise_runtime_error())
        drained = service.drain_messages()
        self.assertEqual(len(drained), 1)
        self.assertEqual(drained[0].kind, "snapshots")

        # 验证 MainWindow 在 Future 异常完成但尚未收到故障快照前绝不把 Run 置为可用。
        manual_future: Future[bool] = Future()
        enabled_history: list[bool] = []

        class _FakeButton:
            def __init__(self) -> None:
                self.enabled = True
                self.tooltip = ""

            def setEnabled(self, value: bool) -> None:
                self.enabled = value
                enabled_history.append(value)

            def setToolTip(self, text: str) -> None:
                self.tooltip = text

        fake_button = _FakeButton()
        fake_status_bar = SimpleNamespace(showMessage=lambda *args, **kwargs: None)
        fake_window = SimpleNamespace(
            config=self.config,
            TERMINAL_STATES=MainWindow.TERMINAL_STATES,
            current_run_state=RunState.IDLE,
            _pending_run=None,
            current_snapshots=healthy_snapshots,
            run_button=fake_button,
            _pending_manual_operations=[],
            _pending_primary_manual_writes=[],
            _awaiting_snapshot_after_manual_error=None,
            runtime=SimpleNamespace(set_target=lambda *a, **kw: manual_future),
            statusBar=lambda: fake_status_bar,
            _runtime_connection_summary=None,
            ui_scale=1.0,
            ui_scale_mode="Auto",
            font_scale=1.0,
            status_panel=SimpleNamespace(update_snapshot=lambda _snap: None),
            manual_dialogs={},
            instrument_setup_dialog=None,
            trend_dialog=SimpleNamespace(add_snapshots=lambda _snaps: None),
            _update_high_field_indicator=lambda _snaps: None,
        )
        fake_window._primary_manual_write_label = MainWindow._primary_manual_write_label.__get__(
            fake_window
        )
        fake_window._update_run_availability = MainWindow._update_run_availability.__get__(
            fake_window
        )

        MainWindow._manual_set_target(fake_window, "temperature", "main", 250.0, 5.0, None)
        self.assertFalse(fake_button.enabled)
        enabled_history.clear()

        manual_future.set_exception(RuntimeError("unclassified driver error"))
        MainWindow._check_pending_manual_operations(fake_window)
        self.assertFalse(fake_button.enabled)
        self.assertNotIn(True, enabled_history)

        MainWindow._handle_snapshots(fake_window, fault_snapshots)
        self.assertFalse(fake_button.enabled)
        self.assertNotIn(True, enabled_history)

        MainWindow._handle_snapshots(fake_window, healthy_snapshots)
        self.assertTrue(fake_button.enabled)

    @staticmethod
    async def _raise_runtime_error() -> None:
        raise RuntimeError("manual control boom")

    async def test_wait_delay_blocks_measure_when_lagging_poll_reports_old_target_after_event_response_zero(
        self,
    ) -> None:
        self.modules.measure_all = AsyncMock()
        field = self.manager.instruments["field"]
        field.backend._current = 0.0
        field.backend._target = 0.0
        await self.manager.poll_all()
        doc = SequenceDocument([
            Command(CommandType.SET_FIELD, {"target": 500.0, "rate": 50.0, "unit": "Oe"}),
            Command(CommandType.WAIT, {"wait_field": True, "seconds": 0.2}),
            Command(CommandType.MEASURE),
        ])

        original_set = self.manager.set_target
        original_read_status = field.read_status
        lag_once = {"enabled": False}

        async def possibly_lagging_read_status():
            reading = dict(await original_read_status())
            if lag_once["enabled"]:
                lag_once["enabled"] = False
                reading["value"] = 500.0
                reading["target"] = 500.0
                reading["moving"] = False
            return reading

        async def stabilize_after_seq_set(
            instrument_id, value, rate, mode="Settle", *, control, origin="sequence"
        ):
            ok = await original_set(
                instrument_id, value, rate, mode, control=control, origin=origin
            )
            if origin == "sequence" and instrument_id == "field" and value == 500.0:
                field.backend._current = 500.0
                field.backend._target = 500.0
                await self.manager.poll_all()
                snap = self.manager.latest["field"]
                snap.stability = StabilityState.STABLE
                snap.controls["main"].stability = StabilityState.STABLE
                target_set.set()
            return ok

        async def zero_with_lagging_poll() -> None:
            await target_set.wait()
            await asyncio.sleep(0.05)
            await original_set(
                "field", 0.0, 500.0, control="main", origin="event_response"
            )
            lag_once["enabled"] = True
            await self.manager.poll_all()
            # 滞后回读仍返回旧目标 500 Oe 并清除了 target_pending_readback。
            state = self.manager.latest["field"].controls["main"]
            self.assertEqual(state.target, 500.0)
            self.assertFalse(state.target_pending_readback)

        target_set = asyncio.Event()
        trigger = asyncio.create_task(zero_with_lagging_poll())
        try:
            with (
                patch.object(self.manager, "set_target", side_effect=stabilize_after_seq_set),
                patch.object(field, "read_status", side_effect=possibly_lagging_read_status),
            ):
                result = await asyncio.wait_for(self.engine.run(doc), 3)
        finally:
            if not trigger.done():
                trigger.cancel()
            try:
                await trigger
            except asyncio.CancelledError:
                pass

        self.assertEqual(result, RunState.FAULTED)
        self.assertIn("CONTROL_TARGET_MISMATCH", self.codes)
        self.modules.measure_all.assert_not_awaited()

    async def test_confirmed_target_changed_during_module_command_blocks_subsequent_measure(
        self,
    ) -> None:
        from labcontrol.instruments.base import EventResponseSpec

        self.modules.measure_all = AsyncMock()
        self.modules.sequence_command_issues = lambda _cmd: ()
        self.manager._register_event_responses(
            "temperature",
            (EventResponseSpec(code="COLD_HEAD_WARN", action="zero"),),
        )
        field = self.manager.instruments["field"]
        field.backend._current = 0.0
        field.backend._target = 0.0
        await self.manager.poll_all()

        original_set = self.manager.set_target

        async def stabilize_after_seq_set(
            instrument_id, value, rate, mode="Settle", *, control, origin="sequence"
        ):
            ok = await original_set(
                instrument_id, value, rate, mode, control=control, origin=origin
            )
            if origin == "sequence" and instrument_id == "field" and value == 500.0:
                field.backend._current = 500.0
                field.backend._target = 500.0
                await self.manager.poll_all()
                snap = self.manager.latest["field"]
                snap.stability = StabilityState.STABLE
                snap.controls["main"].stability = StabilityState.STABLE
            return ok

        async def module_command_during_warning(_command, _parameters=None):
            self.engine.events.report(
                Severity.WARNING,
                "temperature",
                "COLD_HEAD_WARN",
                "Cold head warning",
            )
            response_tasks = tuple(self.manager._event_response_tasks.values())
            if response_tasks:
                await asyncio.gather(*response_tasks)
            await self.manager.poll_all()
            await self.manager.poll_all()
            self.assertEqual(self.manager.latest["field"].controls["main"].target, 0.0)
            return True

        self.modules.execute_sequence_command = AsyncMock(
            side_effect=module_command_during_warning
        )
        doc = SequenceDocument([
            Command(CommandType.SET_FIELD, {"target": 500.0, "rate": 50.0, "unit": "Oe"}),
            Command(CommandType.WAIT, {"wait_field": True, "seconds": 0.0}),
            Command(
                CommandType.MODULE_COMMAND,
                {},
                module_id="mock_module",
                module_command_id="slow_step",
            ),
            Command(CommandType.MEASURE),
        ])

        with patch.object(self.manager, "set_target", side_effect=stabilize_after_seq_set):
            result = await asyncio.wait_for(self.engine.run(doc), 3)

        self.assertEqual(result, RunState.FAULTED)
        self.assertIn("CONTROL_TARGET_MISMATCH", self.codes)
        self.modules.execute_sequence_command.assert_awaited_once()
        self.modules.measure_all.assert_not_awaited()

        # 单点非阻塞 Set Field（未经过 Wait For 判稳）在无异常改设时仍应直接放行 Measure。
        self.manager._latched_event_responses.clear()
        self.manager._event_response_target_locks.clear()
        self.modules.measure_all.reset_mock()
        non_blocking_doc = SequenceDocument([
            Command(CommandType.SET_FIELD, {"target": 300.0, "rate": 100.0, "unit": "Oe"}),
            Command(CommandType.MEASURE),
        ])
        non_blocking_result = await asyncio.wait_for(self.engine.run(non_blocking_doc), 3)
        self.assertEqual(non_blocking_result, RunState.COMPLETED)
        self.modules.measure_all.assert_awaited_once()

    async def test_wait_delay_detects_target_change_and_restore_during_pause(self) -> None:
        self.modules.measure_all = AsyncMock()
        field = self.manager.instruments["field"]
        field.backend._current = 500.0
        field.backend._target = 500.0
        await self.manager.poll_all()
        snap = self.manager.latest["field"]
        snap.stability = StabilityState.STABLE
        snap.controls["main"].stability = StabilityState.STABLE

        doc = SequenceDocument([
            Command(CommandType.WAIT, {"wait_field": True, "seconds": 0.3}),
            Command(CommandType.MEASURE),
        ])

        async def pause_mutate_and_resume() -> None:
            await asyncio.sleep(0.05)
            self.engine.pause()
            await asyncio.sleep(0.05)
            # 暂停期间完整轮询先看到 0 Oe，再恢复为 500 Oe，实际磁场已偏离至 191 Oe 且在移动。
            field.backend._target = 0.0
            field.backend._current = 191.0
            await self.manager.poll_all()
            self.assertEqual(self.manager.latest["field"].controls["main"].target, 0.0)
            field.backend._target = 500.0
            field.backend._current = 191.0
            await self.manager.poll_all()
            self.assertEqual(self.manager.latest["field"].controls["main"].target, 500.0)
            self.engine.resume()

        controller = asyncio.create_task(pause_mutate_and_resume())
        try:
            result = await asyncio.wait_for(self.engine.run(doc), 3)
        finally:
            if not controller.done():
                controller.cancel()
            try:
                await controller
            except asyncio.CancelledError:
                pass

        self.assertEqual(result, RunState.FAULTED)
        self.assertIn("CONTROL_TARGET_MISMATCH", self.codes)
        self.modules.measure_all.assert_not_awaited()

    async def test_wait_locks_preexisting_moving_target_before_stability(self) -> None:
        self.modules.measure_all = AsyncMock()
        field = self.manager.instruments["field"]
        field.backend._current = 100.0
        field.backend._target = 500.0
        field.backend._rate = 100.0
        await self.manager.poll_all()
        state = self.manager.latest["field"].controls["main"]
        self.assertEqual(state.target, 500.0)
        self.assertIs(state.activity, InstrumentActivity.MOVING)

        # 本轮 SEQ 未调用 Set Field，但进入 Wait For 时已有 500 Oe 目标正在移动。
        doc = SequenceDocument([
            Command(CommandType.WAIT, {"wait_field": True, "seconds": 0.0}),
            Command(CommandType.MEASURE),
        ])

        async def zero_during_stability_wait() -> None:
            await asyncio.sleep(0.05)
            await self.manager.set_target(
                "field", 0.0, 5000.0, control="main", origin="event_response"
            )
            field.backend._current = 0.0
            field.backend._target = 0.0
            await self.manager.poll_all()
            snap = self.manager.latest["field"]
            snap.stability = StabilityState.STABLE
            snap.controls["main"].stability = StabilityState.STABLE

        trigger = asyncio.create_task(zero_during_stability_wait())
        try:
            result = await asyncio.wait_for(self.engine.run(doc), 3)
        finally:
            if not trigger.done():
                trigger.cancel()
            try:
                await trigger
            except asyncio.CancelledError:
                pass

        self.assertEqual(result, RunState.FAULTED)
        self.assertIn("CONTROL_TARGET_MISMATCH", self.codes)
        self.modules.measure_all.assert_not_awaited()

    async def test_sweep_endpoint_confirmed_target_detects_external_change_before_measure(
        self,
    ) -> None:
        self.modules.measure_all = AsyncMock()
        self.modules.sequence_command_issues = lambda _cmd: ()
        field = self.manager.instruments["field"]
        field.backend._current = 0.0
        field.backend._target = 0.0
        await self.manager.poll_all()
        self.engine._wait_for_stability = AsyncMock()

        step_calls = 0

        async def module_step(_command, _parameters=None):
            nonlocal step_calls
            step_calls += 1
            if step_calls == 2:
                # 终点子命令期间仪表目标被外部改为 0 Oe 并完成完整轮询。
                field.backend._target = 0.0
                await self.manager.poll_all()
                self.assertEqual(self.manager.latest["field"].controls["main"].target, 0.0)
            return True

        self.modules.execute_sequence_command = AsyncMock(side_effect=module_step)

        async def advance_to_endpoint(_seconds: float) -> None:
            field.backend._current = 500.0
            await self.manager.poll_all()

        scan = Command(
            CommandType.SCAN_FIELD,
            {
                "start": 0.0,
                "stop": 500.0,
                "steps": 2,
                "rate": 50.0,
                "unit": "Oe",
                "mode": "Sweep",
            },
            [
                Command(
                    CommandType.MODULE_COMMAND,
                    {},
                    module_id="mock_module",
                    module_command_id="endpoint_step",
                ),
                Command(CommandType.MEASURE),
            ],
        )
        with patch.object(
            self.engine, "_interruptible_sleep", side_effect=advance_to_endpoint
        ):
            result = await asyncio.wait_for(self.engine.run(SequenceDocument([scan])), 3)

        self.assertEqual(result, RunState.FAULTED)
        self.assertIn("CONTROL_TARGET_MISMATCH", self.codes)
        self.assertEqual(step_calls, 2)
        self.assertEqual(self.modules.measure_all.await_count, 1)

    async def test_multi_slot_measure_stops_second_slot_and_drops_row_when_event_response_zeroes_field(
        self,
    ) -> None:
        from labcontrol.instruments.base import EventResponseSpec
        from labcontrol.measurement.manifest import ModuleColumn, ModuleDescriptor

        self.manager._register_event_responses(
            "temperature",
            (EventResponseSpec(code="COLD_HEAD_WARN", action="zero"),),
        )
        field = self.manager.instruments["field"]
        field.backend._current = 500.0
        field.backend._target = 500.0
        await self.manager.poll_all()
        snap = self.manager.latest["field"]
        snap.stability = StabilityState.STABLE
        snap.controls["main"].stability = StabilityState.STABLE

        measured_slots: list[int] = []
        loop = asyncio.get_running_loop()
        events = self.engine.events

        class _TwoSlotClient:
            def request(
                self,
                action: str,
                payload: dict[str, object] | None = None,
                event_handler=None,
                timeout_seconds: float = 120.0,
            ) -> dict[str, object]:
                del event_handler, timeout_seconds
                if action == "slots":
                    return {"slots": [1, 2]}
                if action == "measure":
                    assert payload is not None
                    slot = int(payload["slot"])
                    measured_slots.append(slot)
                    if slot == 1:
                        # 槽位 1 采集期间触发事件响应归零。
                        loop.call_soon_threadsafe(
                            events.report,
                            Severity.WARNING,
                            "temperature",
                            "COLD_HEAD_WARN",
                            "Cold head warning during slot 1",
                        )
                        time.sleep(0.05)
                    return {"values": {"Value": 10.0 + slot}}
                return {}

            def close(self, timeout_seconds: float = 3.0) -> None:
                del timeout_seconds

        descriptor = ModuleDescriptor(
            id="two_slot",
            name="Two Slot",
            version="1.0.0",
            path=self.config.project_root,
            columns=(ModuleColumn("Value", "V"),),
        )
        modules = MeasurementModuleService((descriptor,), events, self.manager)
        record = modules.records["two_slot"]
        record.enabled = True
        record.state = "enabled"
        record.client = _TwoSlotClient()  # type: ignore[assignment]
        engine = SequenceEngine(
            self.config, self.manager, events, self.logger, modules
        )

        written_rows: list[dict[str, dict[str, object]]] = []
        original_write_row = self.logger.write_measurement_row

        def spy_write_row(snapshots, module_rows, sequence_step, raw_values=None):
            written_rows.append(module_rows)
            return original_write_row(
                snapshots, module_rows, sequence_step, raw_values=raw_values
            )

        doc = SequenceDocument([
            Command(CommandType.WAIT, {"wait_field": True, "seconds": 0.0}),
            Command(CommandType.MEASURE),
        ])
        with patch.object(self.logger, "write_measurement_row", side_effect=spy_write_row):
            result = await asyncio.wait_for(engine.run(doc), 3)

        response_tasks = tuple(self.manager._event_response_tasks.values())
        if response_tasks:
            await asyncio.gather(*response_tasks)

        self.assertEqual(result, RunState.FAULTED)
        self.assertIn("CONTROL_TARGET_MISMATCH", self.codes)
        self.assertEqual(measured_slots, [1])
        self.assertEqual(written_rows, [])

    async def test_rejected_set_preserves_confirmed_preexisting_target_guard(
        self,
    ) -> None:
        from labcontrol.instruments.base import EventResponseSpec

        self.modules.measure_all = AsyncMock()
        self.manager._register_event_responses(
            "temperature",
            (EventResponseSpec(code="COLD_HEAD_WARN", action="zero"),),
        )
        field = self.manager.instruments["field"]
        field.backend._current = 500.0
        field.backend._target = 500.0
        await self.manager.poll_all()
        snap = self.manager.latest["field"]
        snap.stability = StabilityState.STABLE
        snap.controls["main"].stability = StabilityState.STABLE

        original_set_target = self.manager.set_target

        async def trigger_event_response_before_seq_set(
            instrument_id, value, rate, mode="Settle", *, control, origin="sequence"
        ):
            if origin == "sequence" and instrument_id == "field" and value == 300.0:
                self.engine.events.report(
                    Severity.WARNING,
                    "temperature",
                    "COLD_HEAD_WARN",
                    "Cold head warning locking field",
                )
                response_tasks = tuple(self.manager._event_response_tasks.values())
                if response_tasks:
                    await asyncio.gather(*response_tasks)
                await self.manager.poll_all()
            return await original_set_target(
                instrument_id, value, rate, mode, control=control, origin=origin
            )

        doc = SequenceDocument([
            Command(CommandType.WAIT, {"wait_field": True, "seconds": 0.0}),
            Command(CommandType.SET_FIELD, {"target": 300.0, "rate": 50.0, "unit": "Oe"}),
            Command(CommandType.MEASURE),
        ])
        with patch.object(
            self.manager, "set_target", side_effect=trigger_event_response_before_seq_set
        ):
            result = await asyncio.wait_for(self.engine.run(doc), 3)

        self.assertEqual(result, RunState.FAULTED)
        self.assertIn("CONTROL_TARGET_MISMATCH", self.codes)
        self.modules.measure_all.assert_not_awaited()
