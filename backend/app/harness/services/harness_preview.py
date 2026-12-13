"""Bounded, replaceable previews shared by the local API and its sole Worker."""

import hashlib
import json
import os
import re
import stat
import tempfile
import time
from pathlib import Path

from psycopg.conninfo import conninfo_to_dict

PREVIEW_BYTES = 8_192
FILE_BYTES = PREVIEW_BYTES * 6 + 1_024  # JSON escaping can expand control characters.
PREVIEW_TTL = 15
PREVIEW_POLL = 0.4
_BATCH_FILE = re.compile(r"[1-9][0-9]*(?:\.writing)?\Z")


class HarnessPreview:
    def __init__(self, conninfo: str):
        config = conninfo_to_dict(conninfo)
        identity = tuple(config.get(key) for key in ("host", "port", "dbname", "user"))
        namespace = hashlib.sha256(repr(identity).encode()).hexdigest()[:24]
        self.directory = (
            Path(tempfile.gettempdir()) / f"harness-preview-{os.getuid()}-{namespace}"
        )

    def _private_directory(self):
        self.directory.mkdir(mode=0o700, exist_ok=True)
        info = self.directory.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise PermissionError("Harness preview directory is not private")

    def publish(self, execution, text):
        self._private_directory()
        dest = self.directory / str(execution.run_id)
        draft = dest.with_suffix(".writing")
        batch = {
            "run_id": execution.run_id,
            "execution_id": str(execution.execution_id),
            "attempt": execution.attempt,
            "generation": execution.run_generation,
            "phase": "answer",
            "text": text.encode()[:PREVIEW_BYTES].decode(errors="ignore"),
        }
        payload = json.dumps(batch, ensure_ascii=False).encode()
        if len(payload) > FILE_BYTES:
            return
        fd = os.open(
            draft, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(fd, "wb") as file:
            file.write(payload)
        draft.replace(dest)

    def read(self, run_id):
        path = self.directory / str(run_id)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as file:
                info = os.fstat(file.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_mode & 0o077
                    or time.time() - info.st_mtime > PREVIEW_TTL
                ):
                    return None
                data = file.read(FILE_BYTES + 1)
        except FileNotFoundError:
            return None
        if len(data) > FILE_BYTES:
            return None
        batch = json.loads(data)
        if (
            not isinstance(batch, dict)
            or batch.get("run_id") != run_id
            or not isinstance(batch.get("generation"), int)
            or not isinstance(batch.get("execution_id"), str)
            or not isinstance(batch.get("attempt"), int)
            or not isinstance(batch.get("text"), str)
        ):
            return None
        return batch

    def clear(self, run_id):
        path = self.directory / str(run_id)
        path.unlink(missing_ok=True)
        path.with_suffix(".writing").unlink(missing_ok=True)

    def clear_previous_worker(self):
        # Only the elected Worker calls this before claiming a Run.
        self._private_directory()
        for path in self.directory.iterdir():
            if _BATCH_FILE.fullmatch(path.name):
                path.unlink(missing_ok=True)
