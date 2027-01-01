from __future__ import annotations

import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from labcontrol.sequence.model import SPECS_BY_TYPE, Command, CommandType  # noqa: E402
from labcontrol.sequence.parser import (  # noqa: E402
    format_command,
    load_sequence,
    parse_temperature_points,
    parse_sequence,
    serialize_sequence,
)


class SequenceParserTests(unittest.TestCase):
    def test_only_whitespace_may_follow_end_sequence(self):
        result = parse_sequence("T Remark sample\nT End Sequence\n \t\nT Measure\nT End Sequence")
        self.assertEqual(result.document.count_commands(), 1)
        self.assertEqual([issue.line_number for issue in result.issues], [4, 5])
        for issue in result.issues:
            self.assertEqual(issue.level, "error")
            self.assertEqual(issue.message, "Unexpected content after End Sequence")
        self.assertFalse(parse_sequence("T End Sequence\n \t\n").issues)

    def test_original_legacy_template_is_preserved_but_rejected(self) -> None:
        result = load_sequence(ROOT / "examples" / "template_original.seq")
        self.assertTrue(result.has_errors)
        self.assertIn("Initialize is no longer", result.issues[0].message)
        self.assertEqual(result.document.commands[0].type, CommandType.UNKNOWN)
        self.assertEqual(result.document.commands[2].children[0].type, CommandType.MEASURE)
        self.assertEqual(result.document.count_commands(), 4)

    def test_new_module_measurement_example_parses_without_issues(self) -> None:
        result = load_sequence(ROOT / "examples" / "module_measurement.seq")
        self.assertFalse(result.has_errors)
        self.assertEqual(result.issues, ())
        self.assertEqual(result.document.commands[2].children[0].params, {})

    def test_template_round_trip_preserves_lines(self) -> None:
        source = (ROOT / "examples" / "template_original.seq").read_text(encoding="utf-8")
        result = parse_sequence(source, "template.seq")
        self.assertEqual(serialize_sequence(result.document), source)

    def test_arbitrary_nested_scans(self) -> None:
        result = load_sequence(ROOT / "examples" / "nested_scan.seq")
        self.assertFalse(result.has_errors)
        temperature_scan = next(
            item for item in result.document.commands if item.type is CommandType.SCAN_TEMPERATURE
        )
        self.assertEqual(temperature_scan.children[0].type, CommandType.SCAN_FIELD)
        self.assertEqual(temperature_scan.children[0].children[0].type, CommandType.MEASURE)

    def test_unknown_line_is_retained_as_warning(self) -> None:
        result = parse_sequence("T Vendor Specific Command 1 2 3\nT End Sequence\n")
        self.assertFalse(result.has_errors)
        self.assertEqual(result.document.commands[0].type, CommandType.UNKNOWN)
        self.assertEqual(len(result.issues), 1)
        self.assertIn("Vendor Specific", serialize_sequence(result.document))

    def test_unbalanced_scan_is_error(self) -> None:
        result = parse_sequence("T Scan Time 1.0 secs in 2 steps\nT Measure\nT End Sequence\n")
        self.assertTrue(result.has_errors)

    def test_disabled_f_lines_round_trip_and_disable_nested_block(self) -> None:
        source = (
            "F Scan Time 1.0 secs in 2 steps\n"
            "T     Measure\n"
            "T End Scan\n"
            "F Remark disabled note\n"
            "T Wait For 0.0 secs\n"
            "T End Sequence\n"
        )
        result = parse_sequence(source, "disabled.seq")
        self.assertEqual(result.issues, ())
        self.assertFalse(result.document.commands[0].enabled)
        self.assertTrue(result.document.commands[0].children[0].enabled)
        self.assertFalse(result.document.commands[1].enabled)
        self.assertTrue(result.document.commands[2].enabled)
        self.assertEqual(result.document.count_commands(), 4)
        self.assertEqual(result.document.count_commands(enabled_only=True), 1)
        self.assertEqual(serialize_sequence(result.document), source)

    def test_new_field_commands_default_to_oe_with_two_decimals(self) -> None:
        command = SPECS_BY_TYPE[CommandType.SCAN_FIELD].create()
        self.assertEqual(command.params["unit"], "Oe")
        self.assertFalse(command.params["nearest_polarity"])
        self.assertEqual(
            format_command(command),
            "Scan Field 0.00 Oe to 10000.00 Oe in 11 steps at 50.00 Oe/s, Settle",
        )

    def test_field_commands_reject_per_minute_rates(self) -> None:
        for line in ("Set Field 1 T at 0.5 T/min", "Scan Field 0 Oe to 1 Oe in 2 steps at 1 Oe/min, Settle"):
            self.assertTrue(parse_sequence(f"T {line}\nT End Sequence\n").issues)

    def test_field_scan_nearest_polarity_round_trips(self) -> None:
        source = (
            "T Scan Field 9.000000 T to 3.000000 T in 4 steps at "
            "1.000000 T/s, Settle, Nearest +/- Polarity\n"
            "T     Measure\n"
            "T End Scan\n"
            "T End Sequence\n"
        )
        result = parse_sequence(source, "nearest-polarity.seq")
        self.assertEqual(result.issues, ())
        command = result.document.commands[0]
        self.assertTrue(command.params["nearest_polarity"])
        self.assertNotIn("instrument_id", command.params)
        self.assertEqual(serialize_sequence(result.document), source)

        command.update_params(dict(command.params))
        self.assertEqual(
            format_command(command),
            "Scan Field 9.000000 T to 3.000000 T in 4 steps at "
            "1.000000 T/s, Settle, Nearest +/- Polarity",
        )

    def test_field_scan_accepts_unicode_plus_minus_alias(self) -> None:
        result = parse_sequence(
            "T Scan Field 9 T to 3 T in 2 steps at 1 T/s, "
            "Sweep, Nearest ± Polarity\n"
            "T End Scan\n"
            "T End Sequence\n"
        )
        self.assertEqual(result.issues, ())
        command = result.document.commands[0]
        self.assertTrue(command.params["nearest_polarity"])
        command.update_params(dict(command.params))
        self.assertIn("Nearest +/- Polarity", format_command(command))

    def test_temperature_and_legacy_t_command_precision(self) -> None:
        temperature = SPECS_BY_TYPE[CommandType.SET_TEMPERATURE].create()
        self.assertNotIn("mode", temperature.params)
        self.assertEqual(
            format_command(temperature),
            "Set Temperature 300.000 K at 5.000 K/min",
        )
        legacy_t = Command(
            CommandType.SET_FIELD,
            {"target": 0.001234, "unit": "T", "rate": 0.000567},
        )
        self.assertEqual(
            format_command(legacy_t),
            "Set Field 0.001234 T at 0.000567 T/s",
        )

    def test_wait_conditions_and_delay_parse_and_round_trip(self) -> None:
        cases = (
            (
                "T Wait For 10.0 secs\nT End Sequence\n",
                {"wait_temperature": False, "wait_field": False, "seconds": 10.0},
                "Wait For 10.0 secs",
            ),
            (
                "T Wait For Temperature\nT End Sequence\n",
                {"wait_temperature": True, "wait_field": False, "seconds": 0.0},
                "Wait For Temperature",
            ),
            (
                "T Wait For Field\nT End Sequence\n",
                {"wait_temperature": False, "wait_field": True, "seconds": 0.0},
                "Wait For Field",
            ),
            (
                "T Wait For Temperature, Field\nT End Sequence\n",
                {"wait_temperature": True, "wait_field": True, "seconds": 0.0},
                "Wait For Temperature, Field",
            ),
            (
                "T Wait For Temperature, Delay 30.0 secs\nT End Sequence\n",
                {"wait_temperature": True, "wait_field": False, "seconds": 30.0},
                "Wait For Temperature, Delay 30.0 secs",
            ),
            (
                "T Wait For Field, Delay 5.5 secs\nT End Sequence\n",
                {"wait_temperature": False, "wait_field": True, "seconds": 5.5},
                "Wait For Field, Delay 5.5 secs",
            ),
            (
                "T Wait For Temperature, Field, Delay 60.0 secs\nT End Sequence\n",
                {"wait_temperature": True, "wait_field": True, "seconds": 60.0},
                "Wait For Temperature, Field, Delay 60.0 secs",
            ),
        )
        for source, expected_params, expected_formatted in cases:
            with self.subTest(expected=expected_formatted):
                result = parse_sequence(source)
                self.assertEqual(result.issues, ())
                command = result.document.commands[0]
                self.assertEqual(command.type, CommandType.WAIT)
                self.assertEqual(command.params, expected_params)
                self.assertEqual(serialize_sequence(result.document), source)
                command.update_params(dict(command.params))
                self.assertEqual(format_command(command), expected_formatted)

        reordered = parse_sequence(
            "T Wait For Field, Temperature, 12.5 seconds\nT End Sequence\n"
        )
        self.assertEqual(reordered.issues, ())
        command = reordered.document.commands[0]
        self.assertEqual(
            command.params,
            {"wait_temperature": True, "wait_field": True, "seconds": 12.5},
        )
        command.update_params(dict(command.params))
        self.assertEqual(
            format_command(command),
            "Wait For Temperature, Field, Delay 12.5 secs",
        )

        zero_delay = parse_sequence(
            "T Wait For Temperature, Delay 0.0 secs\nT End Sequence\n"
        )
        self.assertEqual(zero_delay.issues, ())
        zero_cmd = zero_delay.document.commands[0]
        zero_cmd.update_params(dict(zero_cmd.params))
        self.assertEqual(format_command(zero_cmd), "Wait For Temperature")

    def test_invalid_wait_syntax_is_a_parse_error(self) -> None:
        cases = (
            ("T Wait\nT End Sequence\n", "Invalid Wait command"),
            ("T Wait For\nT End Sequence\n", "Invalid Wait command"),
            ("T Wait For Banana\nT End Sequence\n", "Invalid Wait condition"),
            ("T Wait For Temperature, \nT End Sequence\n", "empty wait condition"),
            ("T Wait For Temperature, Temperature\nT End Sequence\n", "Duplicate Wait condition"),
            ("T Wait For Field, Field\nT End Sequence\n", "Duplicate Wait condition"),
            ("T Wait For Temperature, Delay 5 secs, Delay 10 secs\nT End Sequence\n", "Duplicate Wait delay"),
            ("T Wait For Temperature, Delay -1 secs\nT End Sequence\n", "at least 0"),
            ("T Wait For Temperature, Delay 0.04 secs\nT End Sequence\n", "decimal places"),
        )
        for source, expected in cases:
            with self.subTest(source=source.splitlines()[0]):
                result = parse_sequence(source)
                self.assertTrue(result.has_errors)
                self.assertIn(expected, result.issues[0].message)

    def test_temperature_list_scan_parses_and_round_trips(self) -> None:
        source = (
            "T Scan Temperature List [300, 250.50, 250.50, 20.000] K at 5.000 K/min, Settle\n"
            "T     Measure\n"
            "T End Scan\n"
            "T End Sequence\n"
        )
        result = parse_sequence(source, "temperature-list.seq")
        self.assertEqual(result.issues, ())
        command = result.document.commands[0]
        self.assertEqual(command.type, CommandType.SCAN_TEMPERATURE)
        self.assertEqual(command.params["point_mode"], "List")
        self.assertEqual(
            command.params["points"],
            "[300, 250.50, 250.50, 20.000]",
        )
        self.assertEqual(
            parse_temperature_points(command.params["points"]),
            (300.0, 250.5, 250.5, 20.0),
        )
        self.assertEqual(command.children[0].type, CommandType.MEASURE)
        self.assertEqual(serialize_sequence(result.document), source)

    def test_temperature_log_scan_round_trips(self) -> None:
        source = (
            "T Scan Temperature Log 300.000 K to 3.000 K in 5 steps at 5.000 K/min, Settle\n"
            "T     Measure\n"
            "T End Scan\n"
            "T End Sequence\n"
        )
        result = parse_sequence(source, "temperature-log.seq")
        self.assertEqual(result.issues, ())
        command = result.document.commands[0]
        self.assertEqual(command.type, CommandType.SCAN_TEMPERATURE)
        self.assertEqual(command.params["point_mode"], "Log")
        self.assertEqual(command.params["start"], 300.0)
        self.assertEqual(command.params["stop"], 3.0)
        self.assertEqual(command.params["steps"], 5)
        self.assertEqual(serialize_sequence(result.document), source)
        command.update_params(command.params)
        self.assertEqual(
            format_command(command),
            "Scan Temperature Log 300.000 K to 3.000 K in 5 steps at 5.000 K/min, Settle",
        )
        bad = parse_sequence("T Scan Temperature Log bad K\nT End Sequence\n")
        self.assertTrue(bad.has_errors)

    def test_measure_parameters_are_rejected(self) -> None:
        result = parse_sequence("T Measure instruments=transport\nT End Sequence\n")
        self.assertTrue(result.has_errors)
        self.assertEqual(result.document.commands[0].type, CommandType.UNKNOWN)
        self.assertIn("has no parameters", result.issues[0].message)

    def test_temperature_list_command_is_canonicalized_when_edited(self) -> None:
        command = Command(
            CommandType.SCAN_TEMPERATURE,
            {
                "point_mode": "List",
                "points": "300, 299.9, 300",
                "rate": 10.0,
                "mode": "Sweep",
            },
        )
        self.assertEqual(
            format_command(command),
            "Scan Temperature List [300, 299.9, 300] K at 10.000 K/min, Sweep",
        )

    def test_legacy_temperature_list_keeps_source_but_uses_new_format_after_edit(self) -> None:
        source = (
            "T Scan Temperature List 300.00, 299.9, 20 K at 5 K/min, Settle\n"
            "T End Scan\n"
            "T End Sequence\n"
        )
        result = parse_sequence(source)
        self.assertEqual(result.issues, ())
        command = result.document.commands[0]

        # 未编辑的旧文件继续逐字往返，避免一次 Load/Save 产生无关改动。
        self.assertEqual(serialize_sequence(result.document), source)
        command.update_params(command.params)
        self.assertEqual(
            format_command(command),
            "Scan Temperature List [300.00, 299.9, 20] K at 5.000 K/min, Settle",
        )

    def test_invalid_temperature_list_is_a_parse_error(self) -> None:
        result = parse_sequence(
            "T Scan Temperature List 300,,20 K at 5 K/min, Settle\nT End Sequence\n"
        )
        self.assertTrue(result.has_errors)
        self.assertEqual(result.document.commands[0].type, CommandType.UNKNOWN)
        self.assertIn("point 2 is empty", result.issues[0].message)

        mismatched = parse_sequence(
            "T Scan Temperature List [300,20 K at 5 K/min, Settle\n"
            "T End Sequence\n"
        )
        self.assertTrue(mismatched.has_errors)
        self.assertIn("matching square brackets", mismatched.issues[0].message)

    def test_custom_datafile_folder_marker_round_trips(self) -> None:
        source = (
            "T Set Datafile open|create external C:\\Experiment Data\\sample.dat\n"
            "T End Sequence\n"
        )
        result = parse_sequence(source, "custom-data.seq")
        self.assertEqual(result.issues, ())
        command = result.document.commands[0]
        self.assertEqual(command.params["path_scope"], "Custom folder")
        self.assertEqual(command.params["path"], "C:\\Experiment Data\\sample.dat")
        self.assertEqual(serialize_sequence(result.document), source)

        command.update_params(command.params)
        self.assertEqual(
            format_command(command),
            "Set Datafile open|create external C:\\Experiment Data\\sample.dat",
        )

    def test_invalid_datafile_mode_is_a_parse_error(self) -> None:
        result = parse_sequence(
            "T Set Datafile typo experiment.dat\nT End Sequence\n"
        )
        self.assertTrue(result.has_errors)
        self.assertEqual(result.document.commands[0].type, CommandType.UNKNOWN)
        self.assertIn("mode must be", result.issues[0].message)

    def test_nonfinite_control_number_is_a_parse_error(self) -> None:
        result = parse_sequence(
            "T Set Temperature 1e999 K at 5 K/min\n"
            "T End Sequence\n"
        )
        self.assertTrue(result.has_errors)
        self.assertIn("non-finite", result.issues[0].message)

    def test_out_of_range_numeric_parameters_are_parse_errors(self) -> None:
        cases = (
            ("T Wait For -1 secs\nT End Sequence\n", "at least 0"),
            (
                "T Scan Time -1 secs in 0 steps\nT End Scan\nT End Sequence\n",
                "Duration (s) must be at least 0",
            ),
            (
                "T Scan Field 0 Oe to 1 Oe in 100001 steps at 1 Oe/s, Settle\n"
                "T End Scan\nT End Sequence\n",
                "no more than 100000",
            ),
            (
                "T Set Temperature 20 K at 0 K/min\n"
                "T End Sequence\n",
                "at least 1e-06",
            ),
        )
        for source, expected in cases:
            with self.subTest(source=source.splitlines()[0]):
                result = parse_sequence(source)
                self.assertTrue(result.has_errors)
                self.assertIn(expected, result.issues[0].message)

    def test_instrument_suffix_is_rejected_but_remark_text_is_unchanged(self) -> None:
        for line in (
            "T Set Temperature 20.000 K at 5.000 K/min "
            'using instrument "cryostat temperature"',
            "T Scan Field 0.00 Oe to 100.00 Oe in 2 steps at "
            "50.00 Oe/s, Sweep using instrument magnet_primary",
        ):
            with self.subTest(line=line):
                result = parse_sequence(line + "\nT End Sequence\n")
                self.assertTrue(result.has_errors)
                self.assertEqual(
                    result.document.commands[0].type,
                    CommandType.UNKNOWN,
                )
                self.assertIn("not supported", result.issues[0].message)

        remark = parse_sequence(
            "T Remark calibrated using instrument field\n"
            "T End Sequence\n"
        )
        self.assertFalse(remark.has_errors)
        self.assertEqual(
            remark.document.commands[0].params["text"],
            "calibrated using instrument field",
        )

    def test_removed_set_mode_and_invalid_scan_mode_are_parse_errors(self) -> None:
        for line in (
            "T Set Temperature 20 K at 5 K/min in Settle mode",
            "T Set Temperature 20 K at 5 K/min in Sweep mode",
            "T Set Temperature 20 K at 5 K/min in Unsafe mode",
            "T Set Field 1000 Oe at 500 Oe/s in Settle mode",
            "T Set Field 1 T at 0.005 T/s in Sweep mode",
        ):
            with self.subTest(line=line):
                result = parse_sequence(line + "\nT End Sequence\n")
                self.assertTrue(result.has_errors)
                self.assertEqual(result.document.commands[0].type, CommandType.UNKNOWN)
                self.assertIn("no longer accept a mode", result.issues[0].message)

        bad_scan = parse_sequence(
            "T Scan Temperature 300 K to 20 K in 5 steps at 5 K/min, Unsafe\n"
            "T End Scan\n"
            "T End Sequence\n"
        )
        self.assertTrue(bad_scan.has_errors)
        self.assertIn("mode", bad_scan.issues[0].message)


if __name__ == "__main__":
    unittest.main()
