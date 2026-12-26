"""Small, private, verified cache of the web album (never a second authority)."""

import hashlib
import http.client
import io
import json
import logging
import os
import re
import shutil
import time
from pathlib import Path

from PIL import Image

import panel
import web

log = logging.getLogger(__name__)
MAX_PHOTOS = 1000
MAX_MANIFEST = 256 * 1024
FREE_RESERVE = 64 * 1024 * 1024
DOWNLOADS_PER_POLL = 12
DOWNLOAD_BUDGET = 30
ID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
SHA = re.compile(r"[0-9a-f]{64}")


def valid_id(value):
    return isinstance(value, str) and ID.fullmatch(value) is not None


def valid_hash(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def validate_manifest(data):
    if (not isinstance(data, dict) or set(data) != {"version", "activeId", "photos"}
            or type(data["version"]) is not int or data["version"] != 1
            or not isinstance(data["photos"], list) or len(data["photos"]) > MAX_PHOTOS
            or not all(valid_id(item) for item in data["photos"])
            or len(set(data["photos"])) != len(data["photos"])
            or (data["activeId"] is not None and data["activeId"] not in data["photos"])):
        raise ValueError("Invalid album manifest")
    return data


def bounded_read(response, maximum):
    length = response.getheader("Content-Length")
    if length is not None and not 0 < int(length) <= maximum:
        raise ValueError
    data = response.read(maximum + 1)
    if not 0 < len(data) <= maximum or (length is not None and len(data) != int(length)):
        raise ValueError
    return data


def request(settings, photo_id=None):
    path = "/api/photo/" + settings["device_id"].lower() + "/album"
    mime, maximum = "application/json", MAX_MANIFEST
    if photo_id is not None:
        if not valid_id(photo_id):
            raise ValueError
        path += "/" + photo_id
        mime, maximum = "image/jpeg", web.MAX_BYTES
    connection = http.client.HTTPSConnection(web.HOST, timeout=web.TIMEOUT)
    try:
        connection.request("GET", path, headers={
            "Authorization": "Bearer " + settings["token"], "Accept": mime,
        })
        with connection.getresponse() as response:
            if response.status != 200:
                return response.status, None, None
            if response.headers.get_content_type() != mime:
                raise ValueError
            data = bounded_read(response, maximum)
            return 200, data, response.getheader("X-Photo-SHA256")
    finally:
        connection.close()


def atomic(path, data):
    # Known temporary filenames allow bounded cleanup after power loss. The
    # service's exclusive state lock ensures there is only one writer.
    partial = path.with_suffix(path.suffix + ".part")
    partial.unlink(missing_ok=True)
    try:
        with partial.open("xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(partial, path)
        fsync_directory(path.parent)
    finally:
        partial.unlink(missing_ok=True)


def fsync_directory(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Cache:
    def __init__(self, directory, settings):
        self.root = Path(directory) / "cloud-album"
        self.settings = settings
        # Bind cached photos to this specific device grant. No reusable token
        # or owner identifier is written to disk outside the private config.
        self.grant = hashlib.sha256(
            (settings["device_id"].lower() + ":" + settings["token"]).encode()
        ).hexdigest()
        self.snapshot = None
        self.root.mkdir(mode=0o700, exist_ok=True)
        if self.root.is_symlink() or self.root.stat().st_mode & 0o077:
            raise ValueError("Album cache must be private")
        self.index = self.root / "manifest.json"
        self.load()

    def path(self, photo_id):
        if not valid_id(photo_id):
            raise ValueError
        return self.root / (photo_id + ".jpg")

    def load(self):
        try:
            if self.index.is_symlink():
                raise ValueError
            with self.index.open("rb") as f:
                raw = f.read(MAX_MANIFEST + 1)
                if len(raw) > MAX_MANIFEST:
                    raise ValueError
                data = json.loads(raw)
            if (set(data) != {"grant", "manifest", "files"} or data["grant"] != self.grant
                    or not isinstance(data["files"], dict)):
                raise ValueError
            manifest = validate_manifest(data["manifest"])
            if not set(data["files"]).issubset(manifest["photos"]):
                raise ValueError
            for entry in data["files"].values():
                if (not isinstance(entry, dict) or set(entry) != {"sha256", "size"}
                        or not valid_hash(entry["sha256"]) or type(entry["size"]) is not int
                        or not 0 < entry["size"] <= web.MAX_BYTES):
                    raise ValueError
            self.snapshot = data
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            self.snapshot = None

    def save(self, manifest, files):
        data = {"grant": self.grant, "manifest": manifest, "files": files}
        if data != self.snapshot:
            atomic(self.index, json.dumps(data, separators=(",", ":")).encode())
        self.snapshot = data

    def cleanup(self, keep):
        # Only files in our private cache namespace; never the preloaded album
        # or last rendered frame. After manifest commit, remove stale objects.
        for path in self.root.iterdir():
            name = path.name
            if name == "manifest.json.part":
                path.unlink(missing_ok=True)
            elif name.endswith(".jpg.part") and valid_id(name[:-9]):
                path.unlink(missing_ok=True)
            elif name.endswith(".jpg") and valid_id(path.stem) and path.stem not in keep:
                path.unlink(missing_ok=True)

    def clear(self):
        self.snapshot = None
        self.index.unlink(missing_ok=True)
        fsync_directory(self.root)
        self.cleanup(set())

    def present(self, photo_id, meta):
        try:
            path = self.path(photo_id)
            return not path.is_symlink() and path.is_file() and path.stat().st_size == meta["size"]
        except OSError:
            return False

    def download(self, photo_id):
        if shutil.disk_usage(self.root).free < FREE_RESERVE + web.MAX_BYTES:
            raise OSError("Album storage reserve")
        status, data, checksum = request(self.settings, photo_id)
        if status != 200:
            return status, None
        if (not valid_hash(checksum) or hashlib.sha256(data).hexdigest() != checksum
                or not data.endswith(b"\xff\xd9")):
            raise ValueError
        # Force full decode, but don't dither every cached image in advance.
        try:
            with Image.open(io.BytesIO(data), formats=["JPEG"]) as image:
                if max(image.size) > 1600:
                    raise ValueError
                image.load()
        except OSError as exc:
            raise ValueError("Invalid cached JPEG") from exc
        atomic(self.path(photo_id), data)
        return 200, {"sha256": checksum, "size": len(data)}

    def sync(self):
        """Return ok, offline, legacy, active-only, or denied. Commit each verified batch."""
        try:
            # A missing, invalid or differently scoped index cannot authorize
            # files. Remove abandoned cache objects before allowing new ones.
            if self.snapshot is None:
                self.clear()
            status, data, _ = request(self.settings)
            if status in (401, 403):
                self.clear()
                log.warning("Album access denied")
                return "denied" if status == 401 else "active-only"
            if status == 404:
                return "legacy"
            if status != 200:
                raise ValueError
            manifest = validate_manifest(json.loads(data))
        except Exception:  # noqa: BLE001 - isolate disk, transport and malformed JSON failures
            log.warning("Album manifest unavailable")
            return "offline"

        # An authorized manifest removes deletions immediately, before any new
        # downloads. A crash leaves either the old index or the verified subset;
        # unindexed files are never selected. No need to redownload immutable IDs.
        old_files = self.snapshot["files"] if self.snapshot is not None else {}
        files = {photo_id: old_files[photo_id] for photo_id in manifest["photos"]
                 if photo_id in old_files and self.present(photo_id, old_files[photo_id])}
        try:
            self.save(manifest, files)
            self.cleanup(set(files))
        except OSError:
            # We have seen authoritative deletions but could not commit them.
            # Fail closed rather than rotatable stale data on a full disk.
            try:
                self.clear()
            except OSError:
                pass
            log.warning("Cannot commit album manifest")
            return "offline"

        ordered = manifest["photos"]
        active = manifest["activeId"]
        if active is not None:
            ordered = [active] + [photo_id for photo_id in ordered if photo_id != active]
        pending = [photo_id for photo_id in ordered if photo_id not in files]
        started = time.monotonic()
        for photo_id in pending[:DOWNLOADS_PER_POLL]:
            if time.monotonic() - started >= DOWNLOAD_BUDGET:
                break
            try:
                status, entry = self.download(photo_id)
                if status in (401, 403):
                    self.clear()
                    log.warning("Album access denied")
                    return "denied" if status == 401 else "active-only"
                if status == 404:
                    # Photo deleted after this manifest. Fetch a fresh manifest
                    # on the next normal poll; it wasn't eligible for rotation.
                    continue
                if status != 200:
                    log.warning("Album download deferred")
                    continue
                updated = {**files, photo_id: entry}
                self.save(manifest, updated)
                files = updated
            except ValueError:
                # One corrupt object must not permanently block the rest.
                log.warning("Album photo invalid")
                continue
            except Exception:  # noqa: BLE001 - retain only committed, verified copies
                log.warning("Album download deferred")
                break
        return "ok"

    def render(self, photo_id, rotation):
        if self.snapshot is None or photo_id not in self.snapshot["files"]:
            return None
        meta = self.snapshot["files"][photo_id]
        path = self.path(photo_id)
        try:
            if not self.present(photo_id, meta):
                raise ValueError
            with path.open("rb") as f:
                data = f.read(web.MAX_BYTES + 1)
            if len(data) != meta["size"] or hashlib.sha256(data).hexdigest() != meta["sha256"]:
                raise ValueError
            return panel.render(io.BytesIO(data), rotation, formats=("JPEG",), max_edge=1600)
        except Exception:  # noqa: BLE001 - discard and retry corrupted cache objects
            log.warning("Skipping unreadable cached photo")
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return None

    def active(self, rotation):
        if self.snapshot is None or self.snapshot["manifest"]["activeId"] is None:
            return None
        active = self.snapshot["manifest"]["activeId"]
        frame = self.render(active, rotation)
        return (frame, active) if frame is not None else None

    def next(self, cursor, rotation):
        if self.snapshot is None or self.snapshot["manifest"]["activeId"] is None:
            return None
        photos = self.snapshot["manifest"]["photos"]
        start = (photos.index(cursor) + 1) % len(photos) if cursor in photos else 0
        for photo_id in photos[start:] + photos[:start]:
            frame = self.render(photo_id, rotation)
            if frame is not None:
                return frame, photo_id
        return None
