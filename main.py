"""Daily Photo viewer. Run continuously under systemd or make one decision."""

import argparse
import fcntl
import hashlib
import json
import logging
import os
import time
from bisect import bisect
from pathlib import Path

import album
import panel
import web
from state import DAY, GUARD, State, atomic_write

log = logging.getLogger(__name__)
CHECK = 300


def next_local(album, cursor, rotation):
    try:
        names = sorted(p.name for p in album.iterdir()
                       if p.suffix.lower() in (".jpg", ".jpeg", ".png"))
    except OSError:
        log.warning("Album unavailable")
        return None
    start = bisect(names, cursor)
    for name in names[start:] + names[:start]:
        try:
            path = album / name
            if path.is_file() and not path.is_symlink():
                return panel.render(path, rotation), name
        except Exception:  # noqa: BLE001 - isolate individual image decoder failures
            log.warning("Skipping unreadable album image")
    log.warning("No usable album photos")
    return None


def save_frame(directory, frame):
    atomic_write(directory / "last.png", lambda f: frame.save(f, "PNG"))


def update(state, directory, config, preview):
    state.advance()
    if state.cooldown:
        return state.cooldown

    cursor, cloud_cursor = state.cursor, state.cloud_cursor
    frame, cache = None, None
    if "web" in config:
        settings = config["web"]
        if settings.get("album_sync"):
            try:
                cache = album.Cache(directory, settings)
                status = cache.sync()
                if status == "ok":
                    choice = cache.active(config["rotation"])
                    if choice is not None:
                        frame, cloud_cursor = choice
                elif status in ("legacy", "active-only"):
                    frame = web.fetch(settings, config["rotation"])
            except (OSError, ValueError):
                log.warning("Album cache unavailable")
        else:
            frame = web.fetch(settings, config["rotation"])
        state.advance()
    if frame is None:
        if state.remaining:
            return min(state.remaining, CHECK)
        if cache is not None:
            choice = cache.next(cloud_cursor, config["rotation"])
            if choice is not None:
                frame, cloud_cursor = choice
        if frame is None:
            choice = next_local(Path(config["album_dir"]), cursor, config["rotation"])
            if choice is None:
                return CHECK
            frame, cursor = choice

    digest = hashlib.sha256(frame.tobytes()).hexdigest()
    if digest != state.digest:
        # Persist intent before the first GPIO operation. A killed process leaves
        # an uncertain completion time and must wait a full guard on restart.
        state.pending = True
        state.save(directory)
        try:
            if preview:
                save_frame(directory, frame)
            else:
                panel.display(frame)
        except Exception:  # noqa: BLE001 - vendor drivers raise backend-specific errors
            log.error("Display failed")
            return GUARD
        finally:
            state.advance()
            state.cooldown = GUARD
            state.pending = False
        if not preview:
            try:
                save_frame(directory, frame)
            except OSError:
                # A full disk must not turn a successful display into a repeat draw.
                log.warning("Could not save frame copy")
        state.digest = digest
        state.remaining = DAY
        log.info("Updated frame")

    # Identical online polls must not postpone tomorrow's fallback. At the
    # daily boundary an available, unchanged web frame wins another day.
    state.cursor = cursor
    state.cloud_cursor = cloud_cursor
    if not state.remaining:
        state.remaining = DAY
    return min(state.remaining, CHECK)


def run(config, once, preview):
    directory = Path(config["state_dir"])
    if preview:
        directory = directory / "preview"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = State.load(directory)
        while True:
            delay = update(state, directory, config, preview)
            state.save(directory)
            if once:
                return
            time.sleep(delay)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--preview", action="store_true", help="isolated state, no GPIO")
    parser.add_argument("--once", action="store_true", help="check once, respecting timers")
    args = parser.parse_args()
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        config = json.loads(args.config.read_text())
        if config["rotation"] not in ("cw", "ccw") or not all(
                Path(config[key]).is_absolute() for key in ("album_dir", "state_dir")):
            raise ValueError
        if "web" in config:
            if args.config.stat().st_mode & 0o077:
                log.error("Web configuration must be private (mode 0600)")
                return 1
            web.validate(config["web"])
        run(config, args.once, args.preview)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        log.error("Viewer stopped. Check configuration, state storage and lock.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
