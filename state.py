"""Crash-safe progress, measured in powered seconds, independent of calendar time."""

import json
import logging
import math
import os
import re
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import UUID, uuid4

log = logging.getLogger(__name__)
DAY = 24 * 60 * 60
GUARD = 180


def boot_id():
    try:
        return str(UUID(Path("/proc/sys/kernel/random/boot_id").read_text().strip()))
    except FileNotFoundError:  # Preview on non-Linux hosts
        return str(uuid4())


def atomic_write(path, write):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            write(tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def seconds(value, limit):
    return type(value) in (float, int) and 0 <= value <= limit and math.isfinite(value)


@dataclass
class State:
    boot: str
    at: float
    remaining: float = 0
    cooldown: float = 0
    cursor: str = ""
    digest: str = ""
    pending: bool = False
    cloud_cursor: str = ""

    @classmethod
    def load(cls, directory):
        boot, now = boot_id(), time.monotonic()
        try:
            data = json.loads((directory / "state.json").read_bytes())
            # Existing installations retain their timers and rendered frame.
            if data.keys() == cls.__dataclass_fields__.keys() - {"cloud_cursor"}:
                data["cloud_cursor"] = ""
            if data.keys() != cls.__dataclass_fields__.keys():
                raise ValueError
            state = cls(**data)
            if not (str(UUID(state.boot)) == state.boot
                    and seconds(state.at, 1e10)
                    and seconds(state.remaining, DAY)
                    and seconds(state.cooldown, GUARD)
                    and type(state.pending) is bool
                    and re.fullmatch(r"(?:[a-f0-9]{64})?", state.digest)
                    and isinstance(state.cursor, str)
                    and len(state.cursor.encode()) <= 255
                    and "/" not in state.cursor and "\0" not in state.cursor
                    and (not state.cursor or state.cursor.lower().endswith((".jpg", ".jpeg", ".png")))
                    and (state.cloud_cursor == "" or str(UUID(state.cloud_cursor)) == state.cloud_cursor)
                    and (state.digest or not (state.remaining or state.cursor or state.cloud_cursor))):
                raise ValueError
            if state.boot != boot or state.at > now or state.pending:
                # No trustworthy elapsed time across boots or interrupted draws.
                state.boot, state.at, state.cooldown = boot, now, GUARD
                state.pending = False
            else:
                state.advance()
            return state
        except FileNotFoundError:
            # Missing metadata beside a saved frame is not a fresh install.
            return cls(boot, now, cooldown=GUARD if (directory / "last.png").exists() else 0)
        except (AttributeError, ValueError, TypeError, RecursionError):
            log.warning("Invalid state, waiting before first refresh")
            return cls(boot, now, cooldown=GUARD)

    def advance(self):
        now = time.monotonic()
        elapsed = max(0, now - self.at)
        self.remaining = max(0, self.remaining - elapsed)
        self.cooldown = max(0, self.cooldown - elapsed)
        self.at = now

    def save(self, directory):
        payload = json.dumps(asdict(self), allow_nan=False).encode()
        atomic_write(directory / "state.json", lambda f: f.write(payload))
