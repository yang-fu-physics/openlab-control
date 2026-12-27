"""Configuration and path policy shared by preflight, staging and downloads."""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath


@dataclass(frozen=True, slots=True)
class LocalConfig:
    mode: str = "off"
    host: str = "127.0.0.1"
    port: int = 18765
    token_env: str = "OPENLAB_LOCAL_API_TOKEN"
    token_file: str = ""


@dataclass(frozen=True, slots=True)
class ApiConfig:
    local: LocalConfig = LocalConfig()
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
    if local.mode not in ("off", "preflight_only", "approval_required", "auto_run"):
        raise ValueError(
            "Expected off, preflight_only, approval_required or auto_run for api.local.mode"
        )
    if (
        local.host not in ("127.0.0.1", "::1")
        or type(local.port) is not int
        or not 0 <= local.port <= 65535
    ):
        raise ValueError("Invalid API loopback host or port")
    if not isinstance(local.token_env, str) or not re.fullmatch(
        r"(?:[A-Za-z_][A-Za-z_0-9]*)?", local.token_env
    ):
        raise ValueError("Invalid api.local.token_env")
    if not isinstance(local.token_file, str):
        raise ValueError("Invalid api.local.token_file")
    if "sequence_directories" in values:
        if not isinstance(values["sequence_directories"], list):
            raise ValueError("sequence_directories must be an array")
        values["sequence_directories"] = tuple(values["sequence_directories"])
    api = ApiConfig(local=local, **values)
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
    if local.mode != "off":
        protected = [root / "configs", (root / runs).resolve(), (root / module_data).resolve()]
        for directory in [state, inbox, *dirs]:
            checked(root, directory)
            if any(directory.is_relative_to(p) or p.is_relative_to(directory) for p in protected):
                raise ValueError("API directories overlap private project data")
        if any(d.is_relative_to(state) or state.is_relative_to(d) for d in [inbox, *dirs]):
            raise ValueError("API state must be separate from sequences")
        if local.token_env and local.token_env in os.environ:
            token_bytes(os.environ[local.token_env])
        if local.token_file:
            path = (root / local.token_file).resolve()
            if any(path.is_relative_to(p) for p in [*protected, inbox, state, *dirs]):
                raise ValueError("Token file must be outside project data directories")
    return api
