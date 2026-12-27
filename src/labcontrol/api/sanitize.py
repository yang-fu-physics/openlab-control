"""Relay projections. Keep local planning inputs and committed run files intact."""

from __future__ import annotations

import csv
import io
import json
import re
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path, PureWindowsPath
from typing import Any

from .files import open_read
from .planning import digest
from .policy import checked

_VISA = r'\b(?:(?:GPIB|TCPIP|ASRL|USB|PXI)[^\s,;"\']*?::(?:INSTR|SOCKET|RAW)|COM\d+)\b'
_PATH_START = (
    r"[A-Za-z]:[/\\]|\\\\|(?<![\w./])/{1,2}(?:[\w.~-]+/)+[\w.~-]*"
    r"|(?<![\w./])/(?:home|Users|etc|var|tmp|opt|root|srv|mnt|usr|private|Volumes)\b"
)
_PATH_TAIL = (
    r"""[^\s,;"'<>)]*(?: (?![/\\])[^\s,;"'<>()]*"""
    r"""(?:[/\\]|\.[A-Za-z_][A-Za-z0-9_]*)[^\s,;"'<>()]*)*"""
)
_HELD = ("active_resources", "failure_retained_resources")
_SETTINGS = ("saved_settings", "last_applied_request", "confirmed_settings")


def _redactor(project_root, addresses):
    # Compile station-specific literals once per snapshot or file.
    patterns = [_VISA]
    patterns.extend(re.escape(a) for a in sorted(set(addresses), key=len, reverse=True) if a)
    paths = [_PATH_START]
    if project_root:
        root = str(project_root).replace("\\", "/")
        paths.insert(0, re.escape(root).replace("/", r"[/\\]"))
    pattern = re.compile(
        rf"(?P<VISA>{'|'.join(patterns)})|(?P<PATH>(?:{'|'.join(paths)}){_PATH_TAIL})", re.I
    )

    def redact(text):
        return pattern.sub(lambda m: f"[REDACTED_{m.lastgroup}]", text)

    return redact


def sanitize_text(
    text: str,
    *,
    project_root: Path | None = None,
    addresses: Iterable[str] = (),
) -> str:
    return _redactor(project_root, addresses)(text)


def resource_address_map(resources: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
    return {
        row["address"].strip().upper(): row.get("id", key) for key, row in dict(resources).items()
    }


def _clean(value, redact, ids=None):
    if isinstance(value, str):
        if ids and value.strip().upper() in ids:
            return ids[value.strip().upper()]
        return redact(value)
    if isinstance(value, dict):
        return {key: _clean(item, redact, ids) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(item, redact, ids) for item in value]
    return value


def _settings(values, schema, upload_raw, redact, ids):
    if not isinstance(values, dict):
        return None
    if not upload_raw:
        fields = schema.get("fields") if isinstance(schema, dict) else None
        if isinstance(fields, list):
            fields = {
                field.get("name", field.get("key", field.get("id"))): field
                for field in fields
                if isinstance(field, dict)
            }
        if not isinstance(fields, dict):
            return None
        allowed = {
            key
            for key, field in fields.items()
            if isinstance(field, dict) and field.get("sensitive") is not True
        }
        values = {key: value for key, value in values.items() if key in allowed}
    return _clean(values, redact, ids)


def _module_resources(module, ids):
    row = dict(module)
    for field in _HELD:
        row[field] = [
            ids.get(address.strip().upper(), "[REDACTED_VISA]") for address in module.get(field, ())
        ]
    return row


def sanitize_capabilities(
    caps: dict,
    *,
    upload_raw_module_settings: bool = False,
    project_root: Path | None = None,
) -> dict:
    resources = {r["id"]: r for r in caps["measurement_resources"]}
    ids = resource_address_map(resources)
    redact = _redactor(project_root, ids)
    owners = {}
    modules = []
    for module in caps["modules"]:
        row = _module_resources(module, ids)
        for field in _HELD:
            owners.update(dict.fromkeys(row[field], module["id"]))
        for field in _SETTINGS:
            values = module.get(field)
            row[field + "_sha256"] = digest(values) if isinstance(values, dict) else None
            row[field] = _settings(
                values, module.get("settings_schema"), upload_raw_module_settings, redact, ids
            )
        modules.append(row)
    inventory = []
    for key, resource in resources.items():
        row = {k: v for k, v in resource.items() if k != "address"}
        if "identity" in row:
            row["identity"] = redact(row["identity"])
        row["in_use_by"] = owners.get(key)
        inventory.append(row)
    result = {**caps, "measurement_resources": inventory, "modules": modules}
    if "logging" in caps:
        result["logging"] = _clean(caps["logging"], redact)
    return result


def _clean_fields(row, fields, redact):
    return {key: _clean(value, redact) if key in fields else value for key, value in row.items()}


def sanitize_status(
    status: dict,
    *,
    resources: Mapping[str, Mapping[str, Any]] = (),
    project_root: Path | None = None,
) -> dict:
    ids = resource_address_map(resources)
    redact = _redactor(project_root, ids)
    result = _clean_fields(status, ("control_block_reason",), redact)
    result["modules"] = [_module_resources(m, ids) for m in status.get("modules", ())]
    if "progress" in status:
        result["progress"] = _clean_fields(status["progress"], ("message", "step_path"), redact)
    return result


def sanitize_events(
    events: list[dict],
    *,
    addresses: Iterable[str] = (),
    project_root: Path | None = None,
) -> list[dict]:
    redact = _redactor(project_root, addresses)
    # EventManager includes context in the deduplication key.
    return [_clean_fields(event, ("message", "context", "key"), redact) for event in events]


def _relative_path(value, project_root):
    # A relay view may be produced on a different OS than the station.
    path = PureWindowsPath(value)
    if ".." in path.parts:
        return "[REDACTED_PATH]"
    if project_root and path.is_relative_to(project_root):
        return path.relative_to(project_root).as_posix()
    return "[REDACTED_PATH]" if path.anchor else path.as_posix()


def sanitize_job_report(
    report: dict,
    *,
    addresses: Iterable[str] = (),
    project_root: Path | None = None,
) -> dict:
    redact = _redactor(project_root, addresses)
    result = _clean_fields(report, ("message", "error", "details"), redact)
    if "progress" in report:
        result["progress"] = _clean_fields(report["progress"], ("message", "step_path"), redact)
    for key in ("bundle_directory", "sequence_path"):
        if result.get(key):
            result[key] = redact(_relative_path(result[key], project_root))
    return result


def sanitize_run_info(info: dict) -> dict:
    return {key: value for key, value in info.items() if key != "local_directory"}


def _dat(raw, sections, redact, clear_messages):
    # Universal newlines also normalize line endings within quoted CSV fields.
    source = io.StringIO(raw.decode("utf-8-sig"), newline=None)
    if source.readline().rstrip("\n") != "[Header]":
        raise ValueError("Expected a DAT [Header]")
    output = io.StringIO(newline="")
    output.write("[Header]\n")
    for line in source:
        if line.rstrip("\n") in sections:
            output.write(line)
            break
        output.write(redact(line))
    else:
        raise ValueError("Missing DAT section")
    rows = csv.reader(source, strict=True)
    columns = next(rows, None)
    if not columns:
        raise ValueError("Missing DAT columns")
    messages = {i for i, col in enumerate(columns) if clear_messages and col.endswith(".Message")}
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(map(redact, columns))
    for row in rows:
        if len(row) != len(columns):
            raise ValueError("DAT row width differs from column count")
        for i, cell in enumerate(row):
            if i in messages:
                row[i] = ""
            else:
                try:
                    float(cell)
                except ValueError:
                    row[i] = redact(cell)
        writer.writerow(row)
    return output.getvalue().encode("utf-8")


def sanitize_dat_bytes(
    raw: bytes,
    *,
    is_instrument_status: bool = False,
    keep_messages: bool = False,
    addresses: Iterable[str] = (),
    project_root: Path | None = None,
) -> bytes:
    return _dat(
        raw,
        ("[Data]",),
        _redactor(project_root, addresses),
        is_instrument_status and not keep_messages,
    )


def build_events_sanitized_dat(
    raw: bytes,
    *,
    addresses: Iterable[str] = (),
    project_root: Path | None = None,
) -> bytes:
    return _dat(raw, ("[Events]", "[Data]"), _redactor(project_root, addresses), False)


def build_sequence_sanitized_seq(
    raw_text: str,
    *,
    addresses: Iterable[str] = (),
    project_root: Path | None = None,
) -> bytes:
    redact = _redactor(project_root, addresses)
    lines = []
    for line in raw_text.removeprefix("\ufeff").splitlines():
        remark = re.match(r"^(\s*(?:[TF]\s+)?Remark)", line, re.I)
        call = re.match(r"^(\s*(?:[TF]\s+)?Call Sequence\s+)(.+)$", line, re.I)
        if remark:
            line = remark[1] + " [REDACTED_REMARK]"
        elif call:
            line = call[1] + _relative_path(call[2].strip(), project_root)
        lines.append(redact(line))
    return ("\n".join(lines) + "\n").encode("utf-8")


def build_module_settings_summary(
    run_dir: Path,
    modules: Sequence[Mapping[str, Any]],
    *,
    resources: Mapping[str, Mapping[str, Any]] = (),
    upload_raw_module_settings: bool = False,
    project_root: Path | None = None,
) -> bytes | None:
    directory = checked(run_dir, run_dir / "module_settings")
    by_id = {m["id"]: m for m in modules}
    ids = resource_address_map(resources)
    redact = _redactor(project_root, ids)
    summary = []
    for path in sorted(directory.glob("*.settings.toml")):
        with open_read(run_dir, path) as handle:
            values = tomllib.load(handle)
        key = path.name.removesuffix(".settings.toml")
        module = by_id.get(key, {})
        used = set()
        for name, value in values.items():
            if not isinstance(value, str):
                continue
            if value.strip().upper() in ids:
                used.add(ids[value.strip().upper()])
            elif (
                name == "resource" or name.startswith("resource_") or name.endswith("_resource")
            ) and value.strip() in resources:
                used.add(value.strip())
        summary.append(
            dict(
                id=key,
                settings_sha256=digest(values),
                resources=sorted(used),
                settings=_settings(
                    values, module.get("settings_schema"), upload_raw_module_settings, redact, ids
                ),
            )
        )
    if not summary:
        return None
    return json.dumps({"modules": summary}, ensure_ascii=False, allow_nan=False).encode("utf-8")
