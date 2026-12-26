import hashlib
import io
import json
import re
from collections import Counter
from types import SimpleNamespace
from unittest.mock import Mock, patch

import album
from state import DAY, GUARD
from test_sync import DEVICE, TOKEN, jpeg, response
from test_viewer import BOOT, ViewerCase

A, B, C, D = ("00000000-0000-4000-8000-00000000000" + n for n in "1234")


def manifest(ids, active):
    return response(json.dumps({"version": 1, "activeId": active, "photos": ids}).encode(),
                    mime="application/json")


def image(body, checksum=None):
    checksum = checksum or hashlib.sha256(body).hexdigest()
    return response(body).replace(b"\r\n\r\n", b"\r\nX-Photo-SHA256: " + checksum.encode() + b"\r\n\r\n", 1)


class AlbumSyncTests(ViewerCase):
    def setUp(self):
        super().setUp()
        self.settings["web"] = {"device_id": DEVICE, "token": TOKEN, "album_sync": True}
        self.photo("local.png", "yellow")
        self.cache = self.state / "cloud-album"
        self.index = self.cache / "manifest.json"
        self.prefix = "/api/photo/" + DEVICE
        self.responses = {
            self.prefix + "/album": manifest([A, B, C], A),
            self.prefix + "/album/" + A: image(jpeg("blue")),
            self.prefix + "/album/" + B: image(jpeg("green")),
            self.prefix + "/album/" + C: image(jpeg("red")),
            self.prefix + "/album/" + D: image(jpeg("black")),
        }
        self.requests = []
        self.offline = False

        def connect(connection):
            sock = Mock()
            connection.sock = sock

            def send(data):
                path = re.search(rb"GET (\S+) HTTP/1.1", data).group(1).decode()
                self.assertEqual(connection.host, "daily-photo-mu.vercel.app")
                self.assertIn(("Authorization: Bearer " + self.settings["web"]["token"]).encode(), data)
                self.requests.append(path)
                if self.offline:
                    raise TimeoutError(TOKEN)
                reply = self.responses[path]
                if isinstance(reply, Exception):
                    raise reply
                sock.makefile.return_value = io.BytesIO(reply)
            sock.sendall.side_effect = send

        transport = patch("http.client.HTTPSConnection.connect", connect)
        transport.start()
        self.addCleanup(transport.stop)

    def cached(self):
        return json.loads(self.index.read_text())["files"]

    def set_manifest(self, ids, active):
        self.responses[self.prefix + "/album"] = manifest(ids, active)

    def tick(self, elapsed=300):
        self.now += elapsed
        self.service()

    def test_initial_sync_only_downloads_once_and_cycles_offline_across_reboot(self):
        self.service()
        self.assertEqual(set(self.cached()), {A, B, C})
        self.assertEqual(self.saved()["cloud_cursor"], A)
        self.assertEqual(self.saved()["cursor"], "")
        self.draw.assert_called_once()
        self.assertNotIn(TOKEN, self.index.read_text())
        self.assertEqual(self.index.stat().st_mode & 0o077, 0)
        for item in (A, B, C):
            self.assertEqual((self.cache / (item + ".jpg")).stat().st_mode & 0o077, 0)
        self.tick()
        request_counts = Counter(self.requests)
        for item in (A, B, C):
            self.assertEqual(request_counts[self.prefix + "/album/" + item], 1)
        self.offline = True
        self.tick(DAY - 301)
        self.draw.assert_called_once()
        self.tick(1)
        self.assertEqual(self.saved()["cloud_cursor"], B)
        self.boot = BOOT[:-1] + "2"
        self.now = 10
        self.service()
        self.assertEqual(self.saved()["cooldown"], GUARD)
        self.tick(DAY)
        self.assertEqual(self.saved()["cloud_cursor"], C)
        self.tick(DAY)
        self.assertEqual(self.saved()["cloud_cursor"], A)
        self.assertEqual(self.saved()["cursor"], "")
        self.assertEqual(self.draw.call_count, 4)
        self.offline = False
        self.set_manifest([A, B, C], B)
        self.tick()
        self.assertEqual(self.saved()["cloud_cursor"], B)
        self.assertEqual(self.draw.call_count, 5)
        self.assertEqual(Counter(self.requests)[self.prefix + "/album/" + B], 1)

    def test_partial_batch_resume_no_half_download_and_checksum_failure(self):
        bad = self.prefix + "/album/" + B
        self.responses[bad] = image(jpeg("green"), "0" * 64)
        self.service()
        self.assertEqual(set(self.cached()), {A, C})
        self.assertFalse((self.cache / (B + ".jpg")).exists())
        self.responses[bad] = image(jpeg("green"))
        self.tick()
        self.assertEqual(set(self.cached()), {A, B, C})
        self.assertEqual(Counter(self.requests)[self.prefix + "/album/" + A], 1)
        self.offline = True
        self.tick(DAY)
        self.assertEqual(self.saved()["cloud_cursor"], B)

    def test_interruption_after_image_write_before_manifest_commit(self):
        self.set_manifest([A], A)
        self.service()
        original = album.atomic
        self.set_manifest([A, B], A)

        def interrupt(path, value):
            if path.name == "manifest.json" and B in json.loads(value)["files"]:
                raise KeyboardInterrupt
            return original(path, value)
        with patch("album.atomic", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.tick()
        self.assertEqual(set(self.cached()), {A})
        self.assertTrue((self.cache / (B + ".jpg")).exists())
        self.offline = True
        self.tick(DAY)
        self.assertEqual(self.saved()["cloud_cursor"], A)
        self.offline = False
        self.tick()
        self.assertEqual(set(self.cached()), {A, B})
        self.assertEqual(Counter(self.requests)[self.prefix + "/album/" + B], 2)

    def test_deleted_photo_removed_even_if_new_download_interrupted(self):
        self.service()
        self.set_manifest([B, C, D], B)
        self.responses[self.prefix + "/album/" + D] = TimeoutError()
        self.tick()
        self.assertEqual(set(self.cached()), {B, C})
        self.assertFalse((self.cache / (A + ".jpg")).exists())
        self.assertTrue((self.album / "local.png").exists())
        self.assertEqual(self.saved()["cloud_cursor"], B)
        self.offline = True
        self.tick(DAY)
        self.assertEqual(self.saved()["cloud_cursor"], C)
        self.tick(DAY)
        self.assertEqual(self.saved()["cloud_cursor"], B)

    def test_manifest_failures_keep_eligible_cache_and_last_good(self):
        self.service()
        old = self.index.read_bytes()
        for reply in [
            response(status=503),
            response(status=302),
            response(status=413),
            manifest([A, A], A),
            manifest(["../secret"], None),
            manifest([A], B),
            response(b"{}", mime="application/json"),
            response(b" " * (album.MAX_MANIFEST + 1), mime="application/json"),
            response(b'{"version":1,"activeId":null,"photos":[]}', mime="text/html"),
        ]:
            self.responses[self.prefix + "/album"] = reply
            self.tick()
            self.assertEqual(self.index.read_bytes(), old)
        self.draw.assert_called_once()
        self.tick(DAY)
        self.assertEqual(self.saved()["cloud_cursor"], B)

    def test_revocation_purges_downloads_and_keeps_physical_frame_until_deadline(self):
        self.service()
        last = (self.state / "last.png").read_bytes()
        self.responses[self.prefix + "/album"] = response(status=401)
        self.tick()
        self.assertFalse(self.index.exists())
        self.assertFalse(list(self.cache.glob("*.jpg")))
        self.assertEqual((self.state / "last.png").read_bytes(), last)
        self.draw.assert_called_once()
        self.offline = True
        self.tick(DAY)
        self.assertEqual(self.saved()["cursor"], "local.png")
        self.assertEqual(self.draw.call_count, 2)

    def test_denial_during_individual_fetch_also_purges(self):
        self.responses[self.prefix + "/album/" + B] = response(status=401)
        self.service()
        self.assertFalse(self.index.exists())
        self.assertFalse(list(self.cache.glob("*.jpg")))
        self.assertEqual(self.saved()["cursor"], "local.png")

    def test_budget_batch_and_disk_reserve(self):
        self.set_manifest([A, B, C, D], C)
        with patch("album.DOWNLOADS_PER_POLL", 2):
            self.service()
            self.assertEqual(set(self.cached()), {C, A})
            self.assertEqual(self.saved()["cloud_cursor"], C)
            with patch("shutil.disk_usage", return_value=SimpleNamespace(free=0)):
                self.tick()
                self.assertEqual(set(self.cached()), {C, A})
            self.tick()
            self.assertEqual(set(self.cached()), {A, B, C, D})
        self.draw.assert_called_once()

    def test_same_size_corruption_is_not_displayed_and_repaired(self):
        self.service()
        corrupted = self.cache / (B + ".jpg")
        corrupted.write_bytes(b"x" * corrupted.stat().st_size)
        self.offline = True
        self.tick(DAY)
        self.assertEqual(self.saved()["cloud_cursor"], C)
        self.assertFalse(corrupted.exists())
        self.offline = False
        self.set_manifest([A, B, C], B)
        self.tick()
        self.assertEqual(self.saved()["cloud_cursor"], B)
        self.assertTrue(corrupted.exists())

    def test_no_selection_and_empty_album_fall_back_to_local(self):
        self.service()
        self.set_manifest([B, C], None)
        self.tick()
        self.assertEqual(set(self.cached()), {B, C})
        self.draw.assert_called_once()
        self.tick(DAY)
        self.assertEqual(self.saved()["cursor"], "local.png")
        self.set_manifest([], None)
        self.tick()
        self.assertFalse(list(self.cache.glob("*.jpg")))
        self.assertEqual(self.cached(), {})

    def test_legacy_scope_falls_back_to_active_endpoint(self):
        for code in (404, 403):
            self.responses[self.prefix + "/album"] = response(status=code)
            self.responses[self.prefix] = response(jpeg("blue"))
            self.service()
            self.assertIn(self.prefix, self.requests)
            self.assertFalse(self.index.exists())
            self.now += 300
        self.draw.assert_called_once()

    def test_replacement_grant_never_uses_previous_cache(self):
        self.service()
        self.offline = True
        self.settings["web"]["token"] = "cd" * 32
        self.tick(DAY)
        self.assertEqual(self.saved()["cursor"], "local.png")
        self.assertFalse(list(self.cache.glob("*.jpg")))

    def test_legacy_state_is_migrated_without_resetting_daily_timer(self):
        del self.settings["web"]
        self.service()
        old = self.saved()
        del old["cloud_cursor"]
        self.record.write_text(json.dumps(old))
        self.tick()
        self.assertEqual(self.saved()["remaining"], DAY - 300)
        self.assertEqual(self.saved()["cursor"], "local.png")
        self.draw.assert_called_once()
