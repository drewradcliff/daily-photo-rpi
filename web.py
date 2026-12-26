"""Read the active JPEG directly from the one trusted Daily Photo origin."""

import http.client
import io
import logging
import re
from uuid import UUID

import panel

log = logging.getLogger(__name__)
HOST = "daily-photo-mu.vercel.app"
MAX_BYTES = 768 * 1024
TIMEOUT = 15


def validate(web):
    if (set(web) not in ({"device_id", "token"}, {"device_id", "token", "album_sync"})
            or type(web.get("album_sync", False)) is not bool
            or str(UUID(web["device_id"])) != web["device_id"].lower()
            or not re.fullmatch("[0-9a-fA-F]{64}", web["token"])):
        raise ValueError("Invalid web configuration")


def fetch(web, rotation):
    # HTTPSConnection uses certificate verification and never follows redirects.
    # Keep every error path free of URLs, headers, bodies and exception text.
    try:
        conn = http.client.HTTPSConnection(HOST, timeout=TIMEOUT)
        try:
            conn.request("GET", "/api/photo/" + web["device_id"], headers={
                "Authorization": "Bearer " + web["token"],
                "Accept": "image/jpeg",
            })
            with conn.getresponse() as response:
                if response.status == 401:
                    log.warning("Photo access denied")
                    return None
                if response.status == 404:
                    log.info("No active photo")
                    return None
                if response.status != 200 or response.headers.get_content_type() != "image/jpeg":
                    raise ValueError
                length = response.getheader("Content-Length")
                if length is not None and not 0 < int(length) <= MAX_BYTES:
                    raise ValueError
                data = response.read(MAX_BYTES + 1)
                if (len(data) > MAX_BYTES or not data.endswith(b"\xff\xd9")
                        or (length is not None and len(data) != int(length))):
                    raise ValueError
        finally:
            conn.close()
        return panel.render(io.BytesIO(data), rotation, formats=("JPEG",), max_edge=1600)
    except Exception:  # noqa: BLE001 - isolate transport and image decoder errors
        log.warning("Photo unavailable or invalid")
        return None
