import io
import json
import sys
from unittest.mock import Mock, patch

from PIL import Image
from test_viewer import ROOT, ViewerCase

from state import DAY, GUARD
from web import MAX_BYTES

DEVICE = "12345678-1234-4567-89ab-123456789abc"
TOKEN = "ab" * 32  # Synthetic fixture, never sent to the network.


def jpeg(color, width=100):
    data = io.BytesIO()
    Image.new("RGB", (width, 80), color).save(data, "JPEG")
    return data.getvalue()


def response(body=b"", status=200, mime="image/jpeg", length=None):
    size = len(body) if length is None else length
    return (f"HTTP/1.1 {status} Fixture\r\nContent-Type: {mime}\r\n"
            f"Location: https://example.invalid/elsewhere\r\nContent-Length: {size}\r\n"
            "Connection: close\r\n\r\n").encode() + body


class SyncTests(ViewerCase):
    def setUp(self):
        super().setUp()
        self.settings["web"] = {"device_id": DEVICE, "token": TOKEN}
        self.photo("a.png", "red")
        self.photo("b.png", "yellow")
        self.remote = response(jpeg("blue"))
        self.requests = []

        def connect(connection):
            # Exercise real http.client request serialization and response parsing,
            # replacing only its socket. No DNS, TLS or network operations.
            sock = Mock()
            connection.sock = sock
            reply = self.remote
            if isinstance(reply, Exception):
                raise reply
            sock.makefile.return_value = io.BytesIO(reply)
            sock.sendall.side_effect = lambda data: self.requests.append(
                (connection.host, connection.port, connection.timeout, data))

        transport = patch("http.client.HTTPSConnection.connect", connect)
        transport.start()
        self.addCleanup(transport.stop)

    def test_contract_repeated_poll_and_changed_frame(self):
        self.service(3)
        self.assertEqual(len(self.requests), 3)
        host, port, timeout, data = self.requests[0]
        self.assertEqual((host, port, timeout), ("daily-photo-mu.vercel.app", 443, 15))
        self.assertIn(f"GET /api/photo/{DEVICE} HTTP/1.1\r\n".encode(), data)
        self.assertIn(f"Authorization: Bearer {TOKEN}\r\n".encode(), data)
        self.draw.assert_called_once()
        self.assertEqual(self.saved()["remaining"], DAY - 600)
        self.assertEqual(self.saved()["cursor"], "")
        # Different bytes and same pixels.
        body = jpeg("blue")
        self.remote = response(body[:2] + b"\xff\xfe\x00\x05abc" + body[2:])
        self.service()
        self.draw.assert_called_once()
        self.remote = response(jpeg("green"))
        self.service()
        self.assertEqual(self.draw.call_count, 2)
        self.assertEqual(self.saved()["remaining"], DAY)
        self.assertNotIn(TOKEN, self.record.read_text())

    def test_outage_daily_fallback_rotation_and_recovery(self):
        self.service()
        self.now += DAY - 1
        self.remote = TimeoutError(TOKEN)
        self.service()
        self.draw.assert_called_once()
        self.assertEqual(self.saved()["remaining"], 1)
        self.now += 1
        self.remote = response(status=404)
        self.service()
        self.assertEqual(self.saved()["cursor"], "a.png")
        self.now += DAY
        self.remote = response(status=401)
        self.service()
        self.assertEqual(self.saved()["cursor"], "b.png")
        self.remote = response(jpeg("green"))
        self.now += GUARD - 1
        self.service()
        self.assertEqual(self.draw.call_count, 3)
        self.now += 1
        self.service()
        self.assertEqual(self.draw.call_count, 4)
        self.assertEqual(self.saved()["cursor"], "b.png")
        self.now += DAY
        self.remote = response(status=503)
        self.service()
        self.assertEqual(self.saved()["cursor"], "a.png")

    def test_first_failure_uses_album_and_retries_while_running(self):
        self.remote = response(status=404)
        self.service(2)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.saved()["cursor"], "a.png")
        self.draw.assert_called_once()
        self.remote = response(jpeg("blue"))
        self.service()
        self.assertEqual(self.draw.call_count, 2)

    def test_online_at_daily_boundary_earns_another_day_without_refresh(self):
        self.service()
        self.now += DAY
        self.service()
        self.remote = response(status=404)
        self.now += 300
        self.service()
        self.draw.assert_called_once()
        self.assertEqual(self.saved()["remaining"], DAY - 300)

    def test_failures_keep_last_good_without_redirects_or_secret_logs(self):
        self.service()
        old = self.saved()["digest"]
        cached = (self.state / "last.png").read_bytes()
        self.now += 300
        blue = jpeg("blue")
        failures = [
            TimeoutError(TOKEN), OSError(DEVICE), response(status=401),
            response(status=404), response(status=503), response(status=302),
            response(status=307), response(blue, mime="text/html"),
            response(b"<html>error</html>"), response(b"bad\xff\xd9"),
            response(blue[:-2]), response(blue, length=len(blue) + 1),
            response(blue, length=MAX_BYTES + 1), response(jpeg("red", 1601)),
            response((self.album / "a.png").read_bytes() + b"\xff\xd9"),
        ]
        with self.assertLogs(level="INFO") as logs:
            for index, reply in enumerate(failures):
                with self.subTest(index=index):
                    self.remote = reply
                    before = len(self.requests)
                    self.service()
                    self.assertLessEqual(len(self.requests) - before, 1)
                    self.assertEqual(self.saved()["digest"], old)
                    self.assertEqual((self.state / "last.png").read_bytes(), cached)
        self.draw.assert_called_once()
        self.assertNotIn(TOKEN, str(logs.output))
        self.assertNotIn(DEVICE, str(logs.output))

    def test_bad_config_exits_without_disclosing_values(self):
        for mode in (0o600, 0o644):
            self.settings["web"]["token"] = TOKEN + "\r\n" if mode == 0o600 else TOKEN
            self.config.write_text(json.dumps(self.settings))
            self.config.chmod(mode)
            # Never run a network-enabled subprocess, even with a synthetic token.
            with patch.object(sys, "argv", [str(ROOT / "main.py"), "--config",
                                             str(self.config), "--preview", "--once"]), \
                    self.assertLogs(level="ERROR") as logs:
                import main
                self.assertEqual(main.main(), 1)
            self.assertNotIn(TOKEN, str(logs.output))
            self.assertFalse(self.requests)
