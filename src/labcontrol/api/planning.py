"""Read-only module planning against a single runtime snapshot."""

from __future__ import annotations

import hashlib
import json
import tomllib
from graphlib import TopologicalSorter, CycleError

from ..measurement.settings import render_settings, valid_setting
from ..sequence.module_settings import module_settings_equal


class ApiError(Exception):
    def __init__(self, code, message, status=422, details=None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.details = details


def digest(value):
    raw = json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def validate_settings(key, values, schema=None):
    if not isinstance(values, dict):
        raise ApiError("INVALID_MODULE_SETTINGS_PERSISTENCE", key)
    if schema is not None:
        fields = {field["name"]: field for field in schema["fields"]}
        unknown = values.keys() - fields.keys()
        if unknown:
            raise ApiError("INVALID_MODULE_SETTINGS", f"Unknown setting: {key}.{min(unknown)}")
        for name, field in fields.items():
            if name not in values:
                if field.get("required", False):
                    raise ApiError("INVALID_MODULE_SETTINGS", f"Missing setting: {key}.{name}")
            elif not valid_setting(field, values[name]):
                raise ApiError("INVALID_MODULE_SETTINGS", f"Invalid setting: {key}.{name}")
    try:
        tomllib.loads(render_settings(values))
    except (ValueError, TypeError, RecursionError) as exc:
        raise ApiError("INVALID_MODULE_SETTINGS_PERSISTENCE", str(exc)) from exc


def setting_addresses(key, values, resources):
    addresses = set()
    for name, resource in values.items():
        if not (
            name == "resource" or name.startswith("resource_") or name.endswith("_resource")
        ):
            continue
        if name == "resource_switcher" and values.get("switcher_type") == "none":
            continue
        if not isinstance(resource, str) or resource.strip() not in resources:
            raise ApiError("UNKNOWN_MEASUREMENT_RESOURCE", f"{key}.{name}")
        addresses.add(resources[resource.strip()]["address"].strip().upper())
    return addresses


def plan_module_write(job, modules, resources):
    key, action = job["module_id"], job["action"]
    if key not in modules:
        raise ApiError("MODULE_UNAVAILABLE", key)
    module = modules[key]
    if module["failure_retained_resources"] or module["settings_state"] == "unknown":
        raise ApiError("MANUAL_RECOVERY_REQUIRED", key, 409)
    if "module_version" in job and job["module_version"] != module["version"]:
        raise ApiError("MODULE_VERSION_MISMATCH", key)
    enabled = {k for k, m in modules.items() if m["enabled"]}
    settings = {}
    steps = []
    if action == "settings":
        values = job.get("settings")
        validate_settings(key, values, module.get("settings_schema"))
        if module["configurable"] is False:
            raise ApiError("MODULE_NOT_CONFIGURABLE", key)
        addresses = setting_addresses(key, values, resources)
        for other, record in modules.items():
            if other != key:
                conflict = addresses.intersection(
                    record["active_resources"] + record["failure_retained_resources"]
                )
                if conflict:
                    raise ApiError("VISA_RESOURCE_CONFLICT", min(conflict), 409)
        if not module["enabled"]:
            raise ApiError("MODULE_DISABLED", key, 409)
        settings[key] = values
        steps.append(dict(module_id=key, action="required_apply", settings_sha256=digest(values)))
    elif action == "enable":
        enabled.add(key)
    else:
        enabled.discard(key)
    return dict(
        to_disable=[key] if action == "disable" else [],
        to_enable=[key] if action == "enable" else [],
        ordered_apply_steps=steps,
        final_enabled=sorted(enabled),
    ), settings


def plan_modules(job, modules, resources):
    supplied = job.get("modules")
    sync = job.get("sync_disable_unspecified", False)
    versions = job.get("module_versions", {})
    if (
        type(sync) is not bool
        or not isinstance(versions, dict)
        or (supplied is not None and not isinstance(supplied, dict))
    ):
        raise ApiError("INVALID_JOB", "Invalid module selection")
    targets = {} if supplied is None else supplied
    for key in sorted(set(targets) | set(versions)):
        if key not in modules:
            raise ApiError("MODULE_UNAVAILABLE", key)
        if key in versions and versions[key] != modules[key]["version"]:
            raise ApiError("MODULE_VERSION_MISMATCH", key)
    enabled = {k for k, m in modules.items() if m["enabled"]}
    disable = enabled - targets.keys() if sync and supplied is not None else set()
    enable = targets.keys() - enabled
    final = sorted(enabled - disable | enable)
    settings = {}
    actions = {}
    owners = {}
    held = {}
    for key, m in modules.items():
        if key in disable or key in final:
            if m["failure_retained_resources"] or m["settings_state"] == "unknown":
                raise ApiError("MANUAL_RECOVERY_REQUIRED", key, 409)
        for address in m["failure_retained_resources"]:
            owners[address] = key
        if key not in disable:
            for address in m["active_resources"]:
                held[address] = key
    for key in final:
        m = modules[key]
        base = m["confirmed_settings"]
        if base is None:
            base = m["last_applied_request"]
        values = targets.get(key, base if base is not None else m["saved_settings"])
        validate_settings(key, values, m.get("settings_schema") if key in targets else None)
        settings[key] = values
        if key not in targets:
            if m["settings_state"] == "unapplied":
                raise ApiError("MODULE_SETTINGS_UNAPPLIED", key)
        elif m["configurable"] is False:
            if values:
                raise ApiError("MODULE_NOT_CONFIGURABLE", key)
        elif key in enable and m["configurable"] is None and not values:
            actions[key] = "conditional_apply_if_configurable"
        elif (
            key in enable
            or m["settings_state"] != "applied"
            or not module_settings_equal(base, values)
        ):
            actions[key] = "required_apply"
        addresses = set()
        if key not in actions:
            addresses.update(m["active_resources"])
        addresses.update(setting_addresses(key, values, resources))
        for address in sorted(addresses):
            if address in owners:
                raise ApiError("VISA_RESOURCE_CONFLICT", address, 409)
            owners[address] = key
    graph = TopologicalSorter()
    for key in actions:
        graph.add(key)
    for address, key in owners.items():
        if key in actions and address in held and held[address] != key:
            graph.add(key, held[address])
    try:
        order = list(graph.static_order())
    except CycleError as exc:
        raise ApiError("VISA_SWAP_REQUIRES_DISABLE", "Cyclic VISA reassignment", 409) from exc
    return {
        "to_disable": sorted(disable),
        "to_enable": sorted(enable),
        "ordered_apply_steps": [
            {"module_id": key, "action": actions[key], "settings_sha256": digest(settings[key])}
            for key in order
        ],
        "final_enabled": final,
    }, settings
