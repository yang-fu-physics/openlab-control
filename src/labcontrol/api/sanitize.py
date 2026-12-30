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
# Command labels (including numbered step paths) allow text immediately after Remark.
_REMARK = re.compile(
    r"(?:^\s*|(?<=\d:)|(?<=> )|(?<=Started: )|(?<=Completed: )"
    r"|(?<=Disabled: )|(?<=Skipped disabled command: )|\b[TF]\s+)Remark.*|\bRemark\b.*",
    re.I | re.S,
)
_REDACTED_REMARK = "[REDACTED_REMARK]"


def _redactor(project_root, addresses, *, remarks=False):
    # Compile station-specific literals once per snapshot or file.
    patterns = [_VISA]
    patterns.extend(re.escape(a) for a in sorted(set(addresses), key=len, reverse=True) if a)
    paths = [_PATH_START]
    if project_root:
        root = str(project_root).replace("\\", "/")
        paths.insert(0, re.escape(root).replace("/", r"[/\\]"))
    start = f"(?:{'|'.join(paths)})"
    pattern = re.compile(
        rf'(?P<VISA>{"|".join(patterns)})|(?P<PATH>"{start}[^"\r\n]*"|{start}{_PATH_TAIL})',
        re.I,
    )

    def redact(text):
        if remarks:
            text = _REMARK.sub(_REDACTED_REMARK, text)
        return pattern.sub(
            lambda m: '"[REDACTED_PATH]"' if m[0].startswith('"') else f"[REDACTED_{m.lastgroup}]",
            text,
        )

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


def _settings_fields(schema):
    fields = schema.get("fields") if isinstance(schema, dict) else None
    if isinstance(fields, list):
        return {
            field.get("name", field.get("key", field.get("id"))): field
            for field in fields
            if isinstance(field, dict)
        }
    return fields if isinstance(fields, dict) else None


def _settings(values, schema, upload_raw, redact, ids):
    if not isinstance(values, dict):
        return None
    if not upload_raw:
        fields = _settings_fields(schema)
        if fields is None:
            return None
        allowed = {
            key
            for key, field in fields.items()
            if isinstance(field, dict) and field.get("sensitive") is not True
        }
        values = {key: value for key, value in values.items() if key in allowed}
    return _clean(values, redact, ids)


def _display_fields(row, redact, *, include_name=False):
    fields = ("display_name", "label", "description", "default", "choices")
    if include_name:
        fields += ("name",)
    result = _clean_fields(row, fields, redact)
    for key in ("panels", "readings", "instrument_sequence_commands", "sequence_commands", "fields"):
        if key in row:
            result[key] = [
                _display_fields(item, redact, include_name=key == "panels") for item in row[key]
            ]
    if isinstance(row.get("reading"), dict):
        result["reading"] = _display_fields(row["reading"], redact)
    return result


def _module_resources(module, ids, redact):
    row = _display_fields(module, redact, include_name=True)
    for field in _HELD:
        row[field] = [
            ids.get(address.strip().upper(), "[REDACTED_VISA]") for address in module.get(field, ())
        ]
    return row


def sanitize_capabilities(
    caps: dict,
    *,
    upload_raw_module_settings: bool = False,
    addresses: Iterable[str] = (),
    project_root: Path | None = None,
) -> dict:
    resources = {r["id"]: r for r in caps["measurement_resources"]}
    ids = resource_address_map(resources)
    redact = _redactor(project_root, (*ids, *addresses))
    owners = {}
    modules = []
    for module in caps["modules"]:
        row = _module_resources(module, ids, redact)
        schema = module.get("settings_schema")
        if schema:
            clean_schema = _clean(schema, redact, ids)
            for field in _settings_fields(clean_schema).values():
                if field.get("sensitive"):
                    field.pop("default", None)
                    field.pop("choices", None)
            row["settings_schema"] = clean_schema
        for field in _HELD:
            owners.update(dict.fromkeys(row[field], module["id"]))
        for field in _SETTINGS:
            values = module.get(field)
            row[field + "_sha256"] = digest(values) if isinstance(values, dict) else None
            row[field] = _settings(values, schema, upload_raw_module_settings, redact, ids)
        modules.append(row)
    inventory = []
    for key, resource in resources.items():
        row = {k: v for k, v in resource.items() if k != "address"}
        if "identity" in row:
            row["identity"] = redact(row["identity"])
        row["in_use_by"] = owners.get(key)
        inventory.append(row)
    result = _display_fields(caps, redact)
    result.update(measurement_resources=inventory, modules=modules)
    if "logging" in caps:
        result["logging"] = _clean(caps["logging"], redact)
    return result


def _clean_fields(row, fields, redact):
    return {key: _clean(value, redact) if key in fields else value for key, value in row.items()}


def sanitize_status(
    status: dict,
    *,
    resources: Mapping[str, Mapping[str, Any]] = (),
    addresses: Iterable[str] = (),
    project_root: Path | None = None,
) -> dict:
    ids = resource_address_map(resources)
    redact = _redactor(project_root, (*ids, *addresses), remarks=True)
    result = _display_fields(status, redact)
    if status.get("control_block_reason"):
        result["control_block_reason"] = redact(status["control_block_reason"])
    result["modules"] = [_module_resources(m, ids, redact) for m in status.get("modules", ())]
    if "progress" in status:
        result["progress"] = _clean_fields(status["progress"], ("message", "step_path"), redact)
    return result


def sanitize_events(
    events: list[dict],
    *,
    addresses: Iterable[str] = (),
    project_root: Path | None = None,
) -> list[dict]:
    redact = _redactor(project_root, addresses, remarks=True)
    # EventManager includes context in the deduplication key.
    result = []
    for event in events:
        row = _clean_fields(event, ("message", "context", "key"), redact)
        if event.get("code") == "REMARK":
            row["message"] = _REDACTED_REMARK
            if event.get("context") and not _REMARK.search(event["context"]):
                row["context"] = _REDACTED_REMARK
            if "key" in row:
                row["key"] = _REDACTED_REMARK
        result.append(row)
    return result


def _relative_path(value, project_root):
    # A relay view may be produced on a different OS than the station.
    if value.startswith('"') and value.endswith('"'):
        value = value[1:-1]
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
    redact = _redactor(project_root, addresses, remarks=True)
    result = _clean_fields(report, ("message", "error", "details", "expected_columns"), redact)
    if "progress" in report:
        result["progress"] = _clean_fields(report["progress"], ("message", "step_path"), redact)
    for key in ("bundle_directory", "sequence_path"):
        if result.get(key):
            result[key] = redact(_relative_path(result[key], project_root))
    return result


def sanitize_run_info(info: dict) -> dict:
    return {key: value for key, value in info.items() if key != "local_directory"}


def _dat(raw, sections, redact, clear_messages, keep_messages=False):
    # Universal newlines also normalize line endings within quoted CSV fields.
    source = io.StringIO(raw.decode("utf-8-sig"), newline=None)
    if source.readline().rstrip("\n") != "[Header]":
        raise ValueError("Expected a DAT [Header]")
    output = io.StringIO(newline="")
    output.write("[Header]\n")
    for line in source:
        if line.strip() == "; OpenLab Control Instrument Status Log":
            clear_messages = True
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
    messages = {
        i for i, col in enumerate(columns)
        if clear_messages and not keep_messages and col.endswith(".Message")
    }
    code = columns.index("Code") if "[Events]" in sections and "Code" in columns else None
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(map(redact, columns))
    for row in rows:
        if len(row) != len(columns):
            raise ValueError("DAT row width differs from column count")
        remark = code is not None and row[code] == "REMARK"
        for i, cell in enumerate(row):
            if remark and i == code:
                continue
            if remark and columns[i] in ("Message", "Context"):
                row[i] = _REDACTED_REMARK
                continue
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
        _redactor(project_root, addresses, remarks=True),
        is_instrument_status,
        keep_messages,
    )


def build_events_sanitized_dat(
    raw: bytes,
    *,
    addresses: Iterable[str] = (),
    project_root: Path | None = None,
) -> bytes:
    return _dat(raw, ("[Events]", "[Data]"), _redactor(project_root, addresses, remarks=True), False)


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


def sanitize_review_previews(review, *, resources, upload_raw_module_settings, addresses, project_root):
    ids = resource_address_map(resources)
    addresses = (*ids, *addresses)
    redact = _redactor(project_root, addresses)
    previews = []
    for title, content in review.previews:
        if title == "Active modules":
            modules = json.loads(content)
            for key, row in modules.items():
                values = row["settings"]
                row["settings_sha256"] = digest(values) if values is not None else None
                schema = review.settings_schemas.get(key)
                # Even an opted-in reviewer must not receive explicitly sensitive values.
                if schema and values is not None:
                    for name, field in _settings_fields(schema).items():
                        if field.get("sensitive"):
                            values.pop(name, None)
                row["settings"] = _settings(values, schema, upload_raw_module_settings, redact, ids)
            content = json.dumps(modules, ensure_ascii=False, indent=2)
        elif title == "Execution plan":
            content = redact(content)
        else:
            content = build_sequence_sanitized_seq(
                content, addresses=addresses, project_root=project_root
            ).decode()
        previews.append(dict(title=redact(title), content=content))
    return previews


def build_module_settings_summary(
    run_dir: Path,
    modules: Sequence[Mapping[str, Any]],
    *,
    resources: Mapping[str, Mapping[str, Any]] = (),
    upload_raw_module_settings: bool = False,
    addresses: Iterable[str] = (),
    project_root: Path | None = None,
) -> bytes | None:
    directory = checked(run_dir, run_dir / "module_settings")
    by_id = {m["id"]: m for m in modules}
    ids = resource_address_map(resources)
    redact = _redactor(project_root, (*ids, *addresses))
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
