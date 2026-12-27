"""Open regular files and verify the final handle before reading any bytes."""

from __future__ import annotations

import json
import os
import secrets
import stat
from pathlib import Path

from .policy import checked, token_bytes


def open_read(root: Path, path: Path):
    checked(root, path)
    if os.name == "nt":
        from .windows import open_verified

        return open_verified(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    handle = os.fdopen(fd, "rb")
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or not os.path.samestat(info, path.stat())
        or path.resolve() != path
    ):
        handle.close()
        raise ValueError("Expected a regular file under the approved root")
    return handle


def load_secret(
    project_root: Path,
    env_name: str,
    file_path: str,
    *,
    required: bool = True,
    label: str = "API token",
) -> bytes | None:
    if env_name and env_name in os.environ:
        return token_bytes(os.environ[env_name])
    if file_path:
        path = (project_root / file_path).resolve()
        with open_read(path.parent, path) as f:
            raw = f.read(259).decode("ascii")
        return token_bytes(raw.removesuffix("\n").removesuffix("\r"))
    if env_name:
        raise ValueError(f"{label} environment variable {env_name} is not set")
    if required:
        raise ValueError(f"{label} is not configured")
    return None


def credentials(config, port: int) -> tuple[bytes, Path | None]:
    local = config.api.local
    secret = load_secret(config.project_root, local.token_env, local.token_file, required=False)
    if secret is not None:
        return secret, None
    token = secrets.token_hex(32)
    data = json.dumps({"host": local.host, "port": port, "token": token}).encode("ascii")
    name = f"local-api-{os.getpid()}.json"
    if os.name == "nt":
        from .windows import create_private

        path = Path(os.environ["LOCALAPPDATA"]) / "OpenLab" / name
        create_private(path, data)
    else:
        path = Path.home() / ".openlab" / name
        path.parent.mkdir(mode=0o700, exist_ok=True)
        info = path.parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("Insecure session directory")
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    return token.encode("ascii"), path
