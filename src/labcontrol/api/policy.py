"""Configuration and path policy shared by preflight, staging and downloads."""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass, fields
from pathlib import Path, PureWindowsPath
from urllib.parse import urlsplit

MODES = ("off", "preflight_only", "approval_required", "auto_run")


@dataclass(frozen=True, slots=True)
class LocalConfig:
    mode: str = "off"
    host: str = "127.0.0.1"
    port: int = 18765
    token_env: str = "OPENLAB_LOCAL_API_TOKEN"
    token_file: str = ""


@dataclass(frozen=True, slots=True)
class RelayConfig:
    mode: str = "off"
    endpoint: str = ""
    station_id: str = ""
    token_env: str = "OPENLAB_RELAY_TOKEN"
    token_file: str = ""
    approval_secret_env: str = ""
    approval_secret_file: str = ""
    heartbeat_interval_seconds: float = 5.0
    heartbeat_timeout_seconds: float = 5.0
    sync_interval_seconds: float = 5.0
    sync_timeout_seconds: float = 10.0
    command_poll_wait_seconds: float = 20.0
    command_poll_timeout_seconds: float = 30.0
    upload_rawdata: bool = False
    upload_raw_module_settings: bool = False


@dataclass(frozen=True, slots=True)
class ApiConfig:
    local: LocalConfig = LocalConfig()
    relay: RelayConfig = RelayConfig()
    inbox_directory: str = "sequences/inbox"
    sequence_directories: tuple[str, ...] = ("sequences", "examples")
    state_directory: str = ".openlab_api"
    max_body_bytes: int = 1048576
    allow_external_seq_paths: bool = False
    job_ttl_seconds: int = 300
    approval_ttl_seconds: int = 900


def token_bytes(value: str) -> bytes:
    if not re.fullmatch(r"[!-~]{32,256}", value):
        raise ValueError("API token must contain 32..256 printable ASCII characters without spaces")
    return value.encode("ascii")


def relative(value: str) -> Path:
    if not isinstance(value, str) or PureWindowsPath(value).anchor:
        raise ValueError("Expected a relative path")
    parts = re.split(r"[/\\]", value)
    for part in parts:
        if (
            not part
            or part.endswith((" ", "."))
            or re.search(r'[\x00-\x1f<>:"|?*]', part)
            or re.fullmatch(
                r"(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9¹²³])",
                part.split(".")[0].rstrip(),
                re.I,
            )
        ):
            raise ValueError("Invalid path component")
    return Path(*parts)


def run_dat(path: Path) -> bool:
    return path.suffix.lower() == ".dat" and path.parts[0].casefold() not in (
        "configuration", "module_settings", "rawdata"
    )


def checked(root: Path, path: Path) -> Path:
    current = root
    for part in path.relative_to(root).parts:
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            break
        if (
            stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("Links and reparse points are forbidden")
    return path


def parse_config(raw: dict, root: Path, runs: str, module_data: str) -> ApiConfig:
    if not isinstance(raw, dict) or not isinstance(raw.get("local", {}), dict):
        raise ValueError("api and api.local must be tables")
    values = dict(raw)
    local = LocalConfig(**values.pop("local", {}))
    if local.mode not in MODES:
        raise ValueError(
            "Expected off, preflight_only, approval_required or auto_run for api.local.mode"
        )
    if (
        local.host not in ("127.0.0.1", "::1")
        or type(local.port) is not int
        or not 0 <= local.port <= 65535
    ):
        raise ValueError("Invalid API loopback host or port")
    options = values.pop("relay", {})
    if not isinstance(options, dict) or options.keys() - {f.name for f in fields(RelayConfig)}:
        raise ValueError("Expected an api.relay table with known options only")
    relay = RelayConfig(**options)
    if relay.mode not in MODES:
        raise ValueError("Invalid api.relay.mode")
    if type(relay.upload_rawdata) is not bool or type(relay.upload_raw_module_settings) is not bool:
        raise ValueError("Relay upload flags must be booleans")
    for name in (
        "heartbeat_interval_seconds",
        "heartbeat_timeout_seconds",
        "sync_interval_seconds",
        "sync_timeout_seconds",
        "command_poll_wait_seconds",
        "command_poll_timeout_seconds",
    ):
        value = getattr(relay, name)
        if type(value) not in (int, float) or not 0 < value <= 300:
            raise ValueError(f"Invalid api.relay.{name}")
    if relay.command_poll_timeout_seconds <= relay.command_poll_wait_seconds:
        raise ValueError("Relay poll timeout must exceed poll wait")
    secrets = (
        (local.mode, local.token_env, local.token_file),
        (relay.mode, relay.token_env, relay.token_file),
        (relay.mode, relay.approval_secret_env, relay.approval_secret_file),
    )
    for _, env, file in secrets:
        if not isinstance(env, str) or not re.fullmatch(r"(?:[A-Za-z_][A-Za-z_0-9]*)?", env):
            raise ValueError("Invalid API secret environment variable name")
        if not isinstance(file, str):
            raise ValueError("Expected an API secret file path")
    if relay.mode != "off":
        if not isinstance(relay.station_id, str) or not re.fullmatch(
            r"[a-z][a-z0-9_-]{0,63}", relay.station_id
        ):
            raise ValueError("Invalid api.relay.station_id")
        if not isinstance(relay.endpoint, str) or re.search(r"[\s\x00-\x1f?#\\]", relay.endpoint):
            raise ValueError("Invalid api.relay.endpoint")
        url = urlsplit(relay.endpoint)
        if (
            not url.hostname
            or url.username is not None
            or url.password is not None
            or url.port == 0
            or not (
                url.scheme == "https"
                or (
                    url.scheme == "http"
                    and re.fullmatch(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]+)?", url.netloc, re.I)
                )
            )
        ):
            raise ValueError("Expected HTTPS or loopback HTTP for api.relay.endpoint")
        if not (relay.token_env or relay.token_file):
            raise ValueError("Relay requires token_env or token_file")
    if "sequence_directories" in values:
        if not isinstance(values["sequence_directories"], list):
            raise ValueError("sequence_directories must be an array")
        values["sequence_directories"] = tuple(values["sequence_directories"])
    api = ApiConfig(local=local, relay=relay, **values)
    for field in ("job_ttl_seconds", "approval_ttl_seconds"):
        ttl = getattr(api, field)
        if type(ttl) is not int or not 1 <= ttl <= 900:
            raise ValueError(f"api.{field} must be an integer from 1 to 900")
    if type(api.max_body_bytes) is not int or not 1 <= api.max_body_bytes <= 1048576:
        raise ValueError("Invalid max_body_bytes")
    if api.allow_external_seq_paths is not False:
        raise ValueError("External SEQ paths are not supported")
    state = root / relative(api.state_directory)
    inbox = root / relative(api.inbox_directory)
    dirs = [root / relative(d) for d in api.sequence_directories]
    if local.mode != "off" or relay.mode != "off":
        protected = [root / "configs", (root / runs).resolve(), (root / module_data).resolve()]
        for directory in [state, inbox, *dirs]:
            checked(root, directory)
            if any(directory.is_relative_to(p) or p.is_relative_to(directory) for p in protected):
                raise ValueError("API directories overlap private project data")
        if any(d.is_relative_to(state) or state.is_relative_to(d) for d in [inbox, *dirs]):
            raise ValueError("API state must be separate from sequences")
        for mode, env, file in secrets:
            if mode == "off":
                continue
            if env and env in os.environ:
                token_bytes(os.environ[env])
            if file:
                path = (root / file).resolve()
                if any(path.is_relative_to(p) for p in [*protected, inbox, state, *dirs]):
                    raise ValueError("Secret file must be outside project data directories")
    return api
