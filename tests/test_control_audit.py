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
from labcontrol.instruments.base import InstrumentError
from labcontrol.measurement.service import MeasurementModuleService
from labcontrol.models import InstrumentActivity, RunState, StabilityState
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

    async def test_stop_during_last_child_prevents_sweep_endpoint_write(self) -> None:
        scan = Command(
            CommandType.SCAN_TEMPERATURE,
            {"start": 300, "stop": 120, "steps": 2, "rate": 5, "mode": "Sweep"},
            [Command(CommandType.SET_FIELD, {"target": 100, "rate": 500})],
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
            Command(CommandType.SET_FIELD, {"target": 10, "rate": 0.1, "unit": "T"}),
            Command(CommandType.SCAN_FIELD, {"start": 0, "stop": 10, "steps": 2,
                                             "rate": 0.1, "unit": "T"}),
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
