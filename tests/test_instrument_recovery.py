from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from labcontrol.instruments.base import InstrumentError  # noqa: E402
from labcontrol.instruments.manifest import discover_system_instruments  # noqa: E402
from labcontrol.events import EventManager  # noqa: E402
from labcontrol.models import (  # noqa: E402
    InstrumentActivity,
    InstrumentConnectionState,
    Severity,
)
from labcontrol.instrument_manager import InstrumentManager  # noqa: E402
from tests.configuration_fixtures import load_simulated_config  # noqa: E402


def _write_instrument(
    directory: Path,
    source: str,
    *,
    kinds: str = '"temperature"',
) -> None:
    directory.mkdir(parents=True)
    monitor = kinds == '"monitor"'
    panel = (
        '[[panels]]\nid = "main"\nlabel = "Value"\n'
        'template = "readout"\nreadings = ["value"]\n'
        if monitor
        else (
            '[[controls]]\nid = "main"\nlabel = "Value"\n'
            '[[panels]]\nid = "main"\nlabel = "Value"\n'
            'template = "controller"\ncontrol = "main"\n'
            'reading_options = ["value"]\ndefault_reading = "value"\n'
            'min_value = 1.0\nmax_value = 400.0\n'
            'default_rate_per_minute = 1.0\nmax_rate_per_minute = 30.0\n'
            'stability_tolerance = 0.1\n'
            'stability_max_slope_per_minute = 0.1\n'
            'stability_dwell_seconds = 1.0\n'
            'stability_timeout_seconds = 10.0\n'
            'stability_window_seconds = 1.0\n'
        )
    )
    (directory / "instrument.toml").write_text(
        (
            'id = "recovery_test"\n'
            'name = "Recovery Test"\n'
            'version = "0.1.0"\n'
            'api_version = "4"\n'
            'backend = "backend:RecoveryInstrument"\n'
            f"kinds = [{kinds}]\n"
            f"{panel}"
            '[readings.value]\nlabel = "Value"\nunit = "K"\n'
        ),
        encoding="utf-8",
    )
    (directory / "backend.py").write_text(source, encoding="utf-8")


def _source(
    *,
    failure_file: Path,
    marker_file: Path | None = None,
    command_file: Path | None = None,
) -> str:
    marker_setup = ""
    connect_body = "        self.connected = True\n"
    if marker_file is not None:
        marker_setup = f"MARKER = Path({str(marker_file)!r})\n"
        connect_body = (
            "        self.connected = True\n"
            "        if MARKER.exists():\n"
            "            self.target = self.config.initial_value + 1.0\n"
            "        else:\n"
            "            MARKER.write_text('started', encoding='utf-8')\n"
        )
    set_body = (
        "        self.target = value\n"
        if command_file is None
        else (
            f"        with Path({str(command_file)!r}).open('a', encoding='utf-8') as stream:\n"
            "            stream.write(f'{value}\\n')\n"
            "        time.sleep(5.0)\n"
        )
    )
    return (
        "import time\n"
        "from pathlib import Path\n"
        "from labcontrol.instruments.base import InstrumentError, SystemInstrument\n"
        f"FAILURE = Path({str(failure_file)!r})\n"
        f"{marker_setup}"
        "class RecoveryInstrument(SystemInstrument):\n"
        "    def __init__(self, config):\n"
        "        super().__init__(config)\n"
        "        self.connected = False\n"
        "        self.target = config.initial_value\n"
        "        self.rate = config.default_rate_per_minute\n"
        "    def open(self):\n"
        f"{connect_body}"
        "    def close(self):\n"
        "        self.connected = False\n"
        "    def read_status(self):\n"
        "        if FAILURE.exists():\n"
        "            raise InstrumentError('temporary link failure', 'LINK_LOST')\n"
        "        return {'value': self.target, 'target': self.target, 'rate': self.rate}\n"
        "    def set_target(self, value, rate_per_minute, mode='Settle', *, control):\n"
        "        del mode, control\n"
        f"{set_body}"
        "        self.rate = rate_per_minute\n"
        "    def hold(self, *, control):\n"
        "        del control\n"
        "        if not self.connected:\n"
        "            raise InstrumentError('not connected', 'NOT_CONNECTED')\n"
    )


class InstrumentRecoveryTests(unittest.TestCase):
    def test_only_communication_error_codes_are_recoverable(self) -> None:
        for code in (
            "INVALID_INSTRUMENT_READING", "CRYOCON_INVALID_READBACK",
            "CRYOCON_CONFIGURATION_FAULT", "LAKESHORE340_INVALID_RESPONSE",
            "ZLAN_INVALID_RESPONSE", "UNHANDLED_INSTRUMENT_EXCEPTION",
            "INSTRUMENT_WORKER_START_FAILED", "INSTRUMENT_IPC_INVALID_MESSAGE",
            "SOME_NEW_DRIVER_ERROR",
        ):
            with self.subTest(code=code):
                self.assertFalse(InstrumentManager._recoverable_read_error(InstrumentError("error", code)))
        for code in (
            "CRYOCON_COMMUNICATION_FAILED", "CRYOCON_NOT_CONNECTED",
            "LAKESHORE340_IO_ERROR", "ZLAN_STATUS_READ_FAILED",
            "INSTRUMENT_OPERATION_TIMEOUT", "INSTRUMENT_WORKER_DISCONNECTED",
        ):
            with self.subTest(code=code):
                self.assertTrue(InstrumentManager._recoverable_read_error(InstrumentError("error", code)))

    def test_invalid_readback_keeps_worker_and_resumes_polling_on_same_connection(self) -> None:
        async def scenario(root: Path) -> None:
            failure = root / "failure.flag"
            source = _source(failure_file=failure).replace(
                "raise InstrumentError('temporary link failure', 'LINK_LOST')",
                "raise InstrumentError('invalid readback', FAILURE.read_text(encoding='utf-8'))",
            )
            notices = []
            events = EventManager()
            events.subscribe(notices.append)
            manager = self._manager(root, source, events)
            try:
                await manager.connect_all()
                await manager.poll_all()
                original_pid = manager.instruments["temperature"].pid
                for code in (
                    "INVALID_INSTRUMENT_READING", "CRYOCON_INVALID_READBACK",
                    "CRYOCON_CONFIGURATION_FAULT", "LAKESHORE340_INVALID_RESPONSE",
                    "ZLAN_INVALID_RESPONSE", "UNHANDLED_INSTRUMENT_EXCEPTION",
                ):
                    for measurement in (False, True):
                        failure.write_text(code, encoding="utf-8")
                        if measurement:
                            self.assertEqual(await manager.poll_measurement_all(), {})
                        else:
                            await manager.poll_all()
                        self.assertEqual(manager.connection_state("temperature"), InstrumentConnectionState.CONNECTED)
                        self.assertTrue(manager.latest["temperature"].connected)
                        self.assertEqual(manager.latest["temperature"].activity, InstrumentActivity.FAULT)
                        self.assertFalse(manager.control_ready)
                        self.assertFalse(manager._recovery_tasks)
                        self.assertEqual(manager.instruments["temperature"].pid, original_pid)
                        self.assertIn(code, [notice.event.code for notice in notices])
                        failure.unlink()
                        recovered = await manager.poll_all()
                        self.assertNotEqual(recovered["temperature"].activity, InstrumentActivity.FAULT)
                        self.assertTrue(manager.control_ready)
                self.assertNotIn("INSTRUMENT_RECONNECTING", [notice.event.code for notice in notices])
            finally:
                await manager.disconnect_all()

        with tempfile.TemporaryDirectory() as temporary:
            asyncio.run(scenario(Path(temporary)))

    def test_connect_errors_are_reported_without_reconnect(self) -> None:
        async def scenario(root: Path, code: str) -> None:
            source = _source(failure_file=root / "unused.flag").replace(
                "        self.connected = True\n",
                f"        raise InstrumentError('invalid initial state', {code!r})\n",
            )
            notices = []
            events = EventManager()
            events.subscribe(notices.append)
            manager = self._manager(root, source, events)
            try:
                await manager.connect_all()
                self.assertFalse(manager._recovery_tasks)
                self.assertEqual(manager.connection_state("temperature"), InstrumentConnectionState.FAULTED)
                self.assertIn(code, [notice.event.code for notice in notices])
                self.assertNotIn("INSTRUMENT_RECONNECTING", [notice.event.code for notice in notices])
            finally:
                await manager.disconnect_all()

        for code in ("CRYOCON_INVALID_READBACK", "CRYOCON_IDENTITY_MISMATCH", "UNHANDLED_INSTRUMENT_EXCEPTION"):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as temporary:
                asyncio.run(scenario(Path(temporary), code))

    def test_reconnect_stops_on_invalid_readback_and_reports_original_error(self) -> None:
        async def scenario(root: Path) -> None:
            failure = root / "failure.flag"
            attempts = root / "open-attempts.txt"
            attempts.write_text("", encoding="utf-8")
            source = _source(failure_file=failure).replace(
                "raise InstrumentError('temporary link failure', 'LINK_LOST')",
                "raise InstrumentError('invalid readback', FAILURE.read_text(encoding='utf-8'))",
            ).replace(
                "        self.connected = True\n",
                f"        with Path({str(attempts)!r}).open('a', encoding='utf-8') as stream:\n"
                "            stream.write('open\\n')\n"
                "        self.connected = True\n",
            )
            notices = []
            events = EventManager()
            events.subscribe(notices.append)
            manager = self._manager(root, source, events)
            try:
                await manager.connect_all()
                await manager.poll_all()
                failure.write_text("LINK_LOST", encoding="utf-8")
                await manager.poll_all()
                failure.write_text("CRYOCON_INVALID_READBACK", encoding="utf-8")
                await asyncio.wait_for(manager._recovery_tasks["temperature"], timeout=7.0)
                self.assertEqual(attempts.read_text(encoding="utf-8").splitlines(), ["open", "open"])
                self.assertIn("CRYOCON_INVALID_READBACK", [notice.event.code for notice in notices])
                self.assertNotIn("INSTRUMENT_RECONNECT_FAILED", [notice.event.code for notice in notices])
            finally:
                await manager.disconnect_all()

        with tempfile.TemporaryDirectory() as temporary:
            asyncio.run(scenario(Path(temporary)))

    def _manager(
        self,
        root: Path,
        source: str,
        events: EventManager,
        *,
        monitor: bool = False,
        reconnect_timeout: float = 5.0,
        operation_timeout: float = 0.12,
    ) -> InstrumentManager:
        base = load_simulated_config()
        instrument_root = root / "instruments" / "recovery_test"
        _write_instrument(
            instrument_root,
            source,
            kinds='"monitor"' if monitor else '"temperature"',
        )
        if monitor:
            selected = replace(
                base.instrument("second_stage"),
                backend="recovery_test",
                control_enabled=False,
                operation_timeout_seconds=operation_timeout,
                shutdown_timeout_seconds=0.1,
            )
        else:
            selected = replace(
                base.instrument("temperature"),
                backend="recovery_test",
                control_enabled=True,
                operation_timeout_seconds=operation_timeout,
                shutdown_timeout_seconds=0.1,
            )
        config = replace(
            base,
            system_instruments=replace(
                base.system_instruments,
                directory=str(root / "instruments"),
                startup_timeout_seconds=3.0,
                reconnect_timeout_seconds=reconnect_timeout,
                reconnect_interval_seconds=0.02,
            ),
            instrument_instances=(selected,),
        )
        descriptors = discover_system_instruments(config)
        self.assertEqual(len(descriptors), 1)
        self.assertTrue(descriptors[0].can_load, descriptors[0].error)
        return InstrumentManager(config, events, descriptors)

    def test_transient_read_failure_restarts_worker_and_resolves_warning(
        self,
    ) -> None:
        async def scenario(root: Path) -> None:
            failure = root / "failure.flag"
            notices = []
            events = EventManager()
            events.subscribe(notices.append)
            manager = self._manager(
                root,
                _source(failure_file=failure),
                events,
            )
            try:
                await manager.connect_all()
                await manager.poll_all()
                original_pid = manager.instruments["temperature"].pid
                failure.write_text("offline", encoding="utf-8")
                snapshots = await manager.poll_all()
                self.assertEqual(
                    snapshots["temperature"].connection_state,
                    InstrumentConnectionState.RECONNECTING,
                )
                recovery = manager._recovery_tasks["temperature"]
                failure.unlink()
                await asyncio.wait_for(recovery, timeout=7.0)
                self.assertEqual(
                    manager.connection_state("temperature"),
                    InstrumentConnectionState.CONNECTED,
                )
                self.assertNotEqual(
                    manager.instruments["temperature"].pid,
                    original_pid,
                )
                self.assertTrue(manager.control_ready)
                self.assertIn(
                    "INSTRUMENT_RECONNECTING",
                    [notice.event.code for notice in notices],
                )
                self.assertTrue(
                    any(
                        notice.is_resolution
                        and notice.event.code == "INSTRUMENT_RECONNECTING"
                        for notice in notices
                    )
                )
            finally:
                await manager.disconnect_all()

        with tempfile.TemporaryDirectory() as temporary:
            asyncio.run(scenario(Path(temporary)))

    def test_reconnect_deadline_faults_primary_but_only_warns_monitor(
        self,
    ) -> None:
        async def scenario(root: Path, monitor: bool) -> None:
            failure = root / "failure.flag"
            notices = []
            events = EventManager()
            events.subscribe_occurrences(notices.append)
            manager = self._manager(
                root,
                _source(failure_file=failure),
                events,
                monitor=monitor,
                reconnect_timeout=0.18,
                operation_timeout=0.08,
            )
            try:
                await manager.connect_all()
                await manager.poll_all()
                instrument_id = (
                    "second_stage"
                    if monitor
                    else "temperature"
                )
                failure.write_text("offline", encoding="utf-8")
                await manager.poll_all()
                recovery = manager._recovery_tasks[instrument_id]
                await asyncio.wait_for(recovery, timeout=7.0)
                self.assertEqual(
                    manager.connection_state(instrument_id),
                    InstrumentConnectionState.FAULTED,
                )
                failures = [
                    notice.event
                    for notice in notices
                    if notice.event.code == "INSTRUMENT_RECONNECT_FAILED"
                ]
                self.assertTrue(failures)
                self.assertEqual(
                    failures[-1].severity,
                    Severity.WARNING if monitor else Severity.ERROR,
                )
            finally:
                await manager.disconnect_all()

        for monitor in (False, True):
            with self.subTest(monitor=monitor):
                with tempfile.TemporaryDirectory() as temporary:
                    asyncio.run(
                        scenario(Path(temporary), monitor)
                    )

    def test_worker_rejects_invalid_hold_before_serialization(self) -> None:
        async def scenario(root: Path) -> None:
            source = _source(failure_file=root / "unused.flag") + """
        cases = [
            {}, (300, 1), {"target": float("nan"), "rate": 1},
            {"target": 300, "rate": float("inf")}, {"target": 300, "rate": 0},
            {"target": 300, "rate": -1}, {"target": True, "rate": 1},
            {"target": 300, "rate": 1, "extra": 0},
        ]
        index = getattr(self, "index", 0)
        self.index = index + 1
        return cases[index]
"""
            manager = self._manager(root, source, EventManager())
            try:
                await manager.connect_all()
                await manager.poll_all()
                worker = manager.instruments["temperature"].pid
                for case in range(8):
                    with self.subTest(case=case):
                        with self.assertRaises(InstrumentError) as error:
                            await manager.hold_instrument("temperature", control="main")
                        self.assertEqual(error.exception.code, "HOLD_UNCONFIRMED")
                        self.assertFalse(manager.control_ready)
                        self.assertNotIn(("temperature", "main"), manager._expected_targets)
                        await manager.poll_all()
                        self.assertTrue(manager.control_ready)
                        self.assertEqual(worker, manager.instruments["temperature"].pid)
            finally:
                await manager.disconnect_all()

        with tempfile.TemporaryDirectory() as temporary:
            asyncio.run(scenario(Path(temporary)))

    def test_commanded_target_survives_worker_restart_and_hold(self) -> None:
        async def scenario(root: Path) -> None:
            failure = root / "failure.flag"
            source = f"""
from pathlib import Path
from labcontrol.instruments.base import InstrumentError, SystemInstrument

class RecoveryInstrument(SystemInstrument):
    def open(self):
        self.current = 300.0

    def close(self):
        pass

    def read_status(self):
        if Path({str(failure)!r}).exists():
            raise InstrumentError("offline", "LINK_LOST")
        return {{"value": self.current, "controls": {{"main": {{
            "use_commanded_target": True, "ready": True, "moving": False
        }}}}}}

    def set_target(self, value, rate_per_minute, mode="Settle", *, control):
        self.current = value

    def hold(self, *, control):
        return {{"target": self.current, "rate": 2.0}}
"""
            manager = self._manager(root, source, EventManager())
            try:
                await manager.connect_all()
                initial = (await manager.poll_all())["temperature"]
                self.assertIsNone(initial.target)
                await manager.set_target("temperature", 245, 5, control="main")
                commanded = (await manager.poll_all())["temperature"]
                self.assertEqual((commanded.target, commanded.rate_per_minute), (245, 5))
                failure.touch()
                await manager.poll_all()
                failure.unlink()
                await asyncio.wait_for(manager._recovery_tasks["temperature"], timeout=7)
                recovered = (await manager.poll_all())["temperature"]
                self.assertTrue(recovered.connected)
                self.assertEqual(recovered.current, 300)
                self.assertEqual((recovered.target, recovered.rate_per_minute), (245, 5))
                await manager.hold_instrument("temperature", control="main")
                held = (await manager.poll_all())["temperature"]
                self.assertEqual((held.target, held.rate_per_minute), (300, 2))
            finally:
                await manager.disconnect_all()

        with tempfile.TemporaryDirectory() as temporary:
            asyncio.run(scenario(Path(temporary)))

    def test_commanded_hold_non_comm_readback_error_recovers_or_blocks_reconnect(self) -> None:
        async def scenario(root: Path, *, poll_before_reconnect: bool) -> None:
            link_failure = root / "link.flag"
            read_glitch = root / "glitch.flag"
            notices = []
            events = EventManager()
            events.subscribe_occurrences(notices.append)
            source = f"""
from pathlib import Path
from labcontrol.instruments.base import InstrumentError, SystemInstrument

class RecoveryInstrument(SystemInstrument):
    def open(self):
        self.current = 298.5

    def close(self):
        pass

    def read_status(self):
        if Path({str(link_failure)!r}).exists():
            raise InstrumentError("offline", "LINK_LOST")
        if Path({str(read_glitch)!r}).exists():
            raise InstrumentError("temperature read glitch", "QD_TEMPERATURE")
        return {{"value": self.current, "controls": {{"main": {{
            "use_commanded_target": True, "ready": True, "moving": False
        }}}}}}

    def set_target(self, value, rate_per_minute, mode="Settle", *, control):
        self.target = value

    def hold(self, *, control):
        return {{"target": self.current, "rate": 2.0}}
"""
            manager = self._manager(root, source, events)
            try:
                await manager.connect_all()
                await manager.poll_all()
                await manager.set_target("temperature", 245.0, 5.0, control="main")
                await manager.poll_all()

                read_glitch.touch()
                with self.assertRaises(InstrumentError) as error:
                    await manager.hold_instrument("temperature", control="main")
                self.assertEqual(error.exception.code, "QD_TEMPERATURE")
                read_glitch.unlink()

                if poll_before_reconnect:
                    polled = (await manager.poll_all())["temperature"]
                    self.assertEqual((polled.target, polled.rate_per_minute), (298.5, 2.0))
                    self.assertNotIn(("temperature", "main"), manager._pending_hold_readbacks)

                link_failure.touch()
                await manager.poll_all()
                link_failure.unlink()
                await asyncio.wait_for(manager._recovery_tasks["temperature"], timeout=7)

                if poll_before_reconnect:
                    self.assertEqual(
                        manager.connection_state("temperature"),
                        InstrumentConnectionState.CONNECTED,
                    )
                    recovered = (await manager.poll_all())["temperature"]
                    self.assertEqual((recovered.target, recovered.rate_per_minute), (298.5, 2.0))
                else:
                    self.assertEqual(
                        manager.connection_state("temperature"),
                        InstrumentConnectionState.FAULTED,
                    )
                    self.assertNotIn(("temperature", "main"), manager._pending_hold_commands)
                    self.assertIn(
                        "HOLD_UNCONFIRMED",
                        [notice.event.code for notice in notices],
                    )
            finally:
                await manager.disconnect_all()

        for poll_before_reconnect in (True, False):
            with self.subTest(poll_before_reconnect=poll_before_reconnect):
                with tempfile.TemporaryDirectory() as temporary:
                    asyncio.run(
                        scenario(
                            Path(temporary),
                            poll_before_reconnect=poll_before_reconnect,
                        )
                    )

    def test_recovered_target_mismatch_is_a_terminal_fault(self) -> None:
        async def scenario(root: Path) -> None:
            failure = root / "failure.flag"
            marker = root / "started.flag"
            notices = []
            events = EventManager()
            events.subscribe_occurrences(notices.append)
            manager = self._manager(
                root,
                _source(
                    failure_file=failure,
                    marker_file=marker,
                ),
                events,
            )
            try:
                await manager.connect_all()
                await manager.poll_all()
                failure.write_text("offline", encoding="utf-8")
                await manager.poll_all()
                failure.unlink()
                recovery = manager._recovery_tasks["temperature"]
                await asyncio.wait_for(recovery, timeout=7.0)
                self.assertEqual(
                    manager.connection_state("temperature"),
                    InstrumentConnectionState.FAULTED,
                )
                self.assertIn(
                    "INSTRUMENT_STATE_MISMATCH_AFTER_RECONNECT",
                    [notice.event.code for notice in notices],
                )
            finally:
                await manager.disconnect_all()

        with tempfile.TemporaryDirectory() as temporary:
            asyncio.run(scenario(Path(temporary)))

    def test_timed_out_write_is_never_replayed(self) -> None:
        async def scenario(root: Path) -> None:
            failure = root / "unused.flag"
            commands = root / "commands.log"
            notices = []
            events = EventManager()
            events.subscribe_occurrences(notices.append)
            manager = self._manager(
                root,
                _source(
                    failure_file=failure,
                    command_file=commands,
                ),
                events,
                reconnect_timeout=0.2,
                operation_timeout=0.08,
            )
            try:
                await manager.connect_all()
                await manager.poll_all()
                with self.assertRaises(InstrumentError) as raised:
                    await manager.set_target(
                        "temperature",
                        250.0,
                        2.0,
                        control="main",
                    )
                self.assertEqual(
                    raised.exception.code,
                    "INSTRUMENT_WRITE_RESULT_UNKNOWN",
                )
                self.assertEqual(
                    manager.connection_state("temperature"),
                    InstrumentConnectionState.FAULTED,
                )
                self.assertEqual(
                    commands.read_text(encoding="utf-8").splitlines(),
                    ["250.0"],
                )
                self.assertFalse(manager._recovery_tasks)
                self.assertIn(
                    "INSTRUMENT_WRITE_RESULT_UNKNOWN",
                    [notice.event.code for notice in notices],
                )
            finally:
                await manager.disconnect_all()

        with tempfile.TemporaryDirectory() as temporary:
            asyncio.run(scenario(Path(temporary)))

    def test_queued_poll_cannot_revive_uncertain_write_fault(self) -> None:
        async def scenario(root: Path) -> None:
            hang_file = root / "hang_set.flag"
            source = f"""
import time
from pathlib import Path
from labcontrol.instruments.base import SystemInstrument

class RecoveryInstrument(SystemInstrument):
    def open(self):
        self.current = 290.0

    def close(self):
        pass

    def read_status(self):
        return {{"value": self.current, "controls": {{"main": {{
            "use_commanded_target": True, "ready": True, "moving": False
        }}}}}}

    def set_target(self, value, rate_per_minute, mode="Settle", *, control):
        if Path({str(hang_file)!r}).exists():
            time.sleep(0.4)
        self.current = value
"""
            notices = []
            events = EventManager()
            events.subscribe_occurrences(notices.append)
            manager = self._manager(
                root,
                source,
                events,
                reconnect_timeout=1.0,
                operation_timeout=0.1,
            )
            try:
                await manager.connect_all()
                await manager.poll_all()
                await manager.set_target("temperature", 290.0, 5.0, control="main")
                await manager.poll_all()
                self.assertEqual(manager.latest["temperature"].target, 290.0)

                hang_file.touch()
                write_task = asyncio.create_task(
                    manager.set_target("temperature", 250.0, 5.0, control="main")
                )
                await asyncio.sleep(0.02)
                poll_task = asyncio.create_task(manager.poll_all())

                with self.assertRaises(InstrumentError) as raised:
                    await write_task
                self.assertEqual(raised.exception.code, "INSTRUMENT_WRITE_RESULT_UNKNOWN")
                await poll_task
                await asyncio.sleep(0.1)

                self.assertEqual(
                    manager.connection_state("temperature"),
                    InstrumentConnectionState.FAULTED,
                )
                self.assertFalse(manager.control_ready)
                self.assertFalse(manager._recovery_tasks)
                self.assertNotIn(("temperature", "main"), manager._expected_targets)
            finally:
                await manager.disconnect_all()

        with tempfile.TemporaryDirectory() as temporary:
            asyncio.run(scenario(Path(temporary)))

    def test_worker_preserves_native_timeout_error_for_hold(self) -> None:
        async def scenario(root: Path) -> None:
            source = """
from labcontrol.instruments.base import SystemInstrument

class RecoveryInstrument(SystemInstrument):
    def open(self):
        self.current = 290.0

    def close(self):
        pass

    def read_status(self):
        return {"value": self.current, "controls": {"main": {
            "use_commanded_target": True, "ready": True, "moving": False
        }}}

    def set_target(self, value, rate_per_minute, mode="Settle", *, control):
        self.current = value

    def hold(self, *, control):
        raise TimeoutError("hardware hold reply timed out")
"""
            manager = self._manager(root, source, EventManager())
            try:
                await manager.connect_all()
                await manager.poll_all()
                await manager.set_target("temperature", 290.0, 5.0, control="main")
                await manager.poll_all()
                with self.assertRaises(InstrumentError) as raised:
                    await manager.hold_instrument("temperature", control="main")
                self.assertEqual(raised.exception.code, "INSTRUMENT_WRITE_RESULT_UNKNOWN")
                self.assertEqual(
                    manager.connection_state("temperature"),
                    InstrumentConnectionState.FAULTED,
                )
                self.assertFalse(manager.control_ready)
                self.assertNotIn(("temperature", "main"), manager._expected_targets)
                self.assertIn(("temperature", "main"), manager._pending_hold_readbacks)
            finally:
                await manager.disconnect_all()

        with tempfile.TemporaryDirectory() as temporary:
            asyncio.run(scenario(Path(temporary)))

    def test_worker_preserves_native_connection_reset_for_set_target_and_hold(self) -> None:
        async def scenario(root: Path, *, operation: str) -> None:
            commands = root / "commands.log"
            source = f"""
from pathlib import Path
from labcontrol.instruments.base import SystemInstrument

class RecoveryInstrument(SystemInstrument):
    def open(self):
        self.current = 290.0

    def close(self):
        pass

    def read_status(self):
        return {{"value": self.current, "controls": {{"main": {{
            "use_commanded_target": True, "ready": True, "moving": False
        }}}}}}

    def set_target(self, value, rate_per_minute, mode="Settle", *, control):
        with Path({str(commands)!r}).open("a", encoding="utf-8") as handle:
            handle.write(f"set:{{value}}\\n")
        if {operation == "set_target"!r} and value == 250.0:
            raise ConnectionResetError("peer reset connection")
        self.current = value

    def hold(self, *, control):
        with Path({str(commands)!r}).open("a", encoding="utf-8") as handle:
            handle.write("hold\\n")
        raise ConnectionResetError("peer reset connection")
"""
            manager = self._manager(root, source, EventManager())
            try:
                await manager.connect_all()
                await manager.poll_all()
                await manager.set_target("temperature", 290.0, 5.0, control="main")
                await manager.poll_all()
                with self.assertRaises(InstrumentError) as raised:
                    if operation == "set_target":
                        await manager.set_target("temperature", 250.0, 5.0, control="main")
                    else:
                        await manager.hold_instrument("temperature", control="main")
                self.assertEqual(raised.exception.code, "INSTRUMENT_WRITE_RESULT_UNKNOWN")
                self.assertEqual(
                    manager.connection_state("temperature"),
                    InstrumentConnectionState.FAULTED,
                )
                self.assertFalse(manager.control_ready)
                self.assertNotIn(("temperature", "main"), manager._expected_targets)
                recorded = commands.read_text(encoding="utf-8").splitlines()
                expected_log = ["set:290.0", "set:250.0"] if operation == "set_target" else ["set:290.0", "hold"]
                self.assertEqual(recorded, expected_log)
            finally:
                await manager.disconnect_all()

        for operation in ("set_target", "hold"):
            with self.subTest(operation=operation):
                with tempfile.TemporaryDirectory() as temporary:
                    asyncio.run(scenario(Path(temporary), operation=operation))


if __name__ == "__main__":
    unittest.main()
