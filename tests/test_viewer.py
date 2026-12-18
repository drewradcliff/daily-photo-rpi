import importlib
import json
import os
import runpy
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

import panel
from state import DAY, GUARD

ROOT = Path(__file__).resolve().parents[1]
BOOT = "00000000-0000-4000-8000-000000000001"


class StopService(BaseException):
    pass


class ViewerCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.album = self.root / "album"
        self.album.mkdir()
        self.state = self.root / "state"
        self.record = self.state / "state.json"
        self.config = self.root / "config.json"
        self.settings = {"state_dir": str(self.state), "album_dir": str(self.album), "rotation": "cw"}
        self.now = 2000
        self.boot = BOOT
        self.draw = Mock()
        self.addCleanup(os.umask, os.umask(0o077))

    def photo(self, name, color):
        Image.new("RGB", (60, 100), color).save(self.album / name)

    def saved(self):
        return json.loads(self.record.read_text())

    def service(self, ticks=1):
        """Execute the unit's main script and argv, substituting only install paths."""
        self.config.write_text(json.dumps(self.settings))
        unit = (ROOT / "daily-photo.service").read_text()
        command = shlex.split(next(line[10:] for line in unit.splitlines()
                                    if line.startswith("ExecStart=")))
        self.assertEqual(command, ["/usr/bin/python3", "/opt/daily-photo/main.py",
                                   "--config", "/etc/daily-photo/config.json"])
        command[1] = str(ROOT / "main.py")
        command[-1] = str(self.config)

        def sleep(delay):
            nonlocal ticks
            self.assertGreater(delay, 0)
            ticks -= 1
            if not ticks:
                raise StopService
            self.now += delay

        with patch.object(sys, "argv", command[1:]), patch("state.boot_id", return_value=self.boot), \
                patch("time.monotonic", lambda: self.now), patch("time.sleep", sleep), \
                patch("panel.display", self.draw), self.assertRaises(StopService):
            runpy.run_path(command[1], run_name="__main__")


class OfflineTests(ViewerCase):
    def test_real_preview_cli_without_driver_or_checkout_cwd(self):
        self.photo("1.jpg", "gray")
        self.config.write_text(json.dumps(self.settings))
        cmd = [sys.executable, str(ROOT / "main.py"), "--once", "--preview",
               "--config", str(self.config)]
        subprocess.run(cmd, cwd=self.root, check=True, timeout=10)
        self.assertFalse(self.record.exists())
        with Image.open(self.state / "preview/last.png") as frame:
            self.assertEqual(frame.size, (800, 480))
            self.assertTrue(1 < len(frame.getcolors()) <= 7)

    def test_daily_service_and_restart(self):
        self.photo("b.png", "red")
        self.photo("c.png", "blue")
        (self.album / "a.jpg").write_bytes(b"broken")
        self.service(3)
        self.assertEqual(self.saved()["remaining"], DAY - 600)
        self.now += DAY - 601
        self.service()
        self.draw.assert_called_once()
        self.assertEqual(self.saved()["cursor"], "b.png")
        self.now += 1
        self.service()
        self.assertEqual(self.saved()["cursor"], "c.png")
        self.assertEqual(self.draw.call_count, 2)
        self.now += DAY
        self.service()
        self.assertEqual(self.saved()["cursor"], "b.png")

    def test_power_cycle_preserves_checkpoint_and_ignores_rtc(self):
        self.photo("1.jpg", "red")
        self.photo("2.jpg", "yellow")
        self.service(2)
        self.now = 2
        self.boot = BOOT[:-1] + "2"
        with patch("time.time", return_value=4e9):
            self.service()
        self.assertEqual(self.saved()["remaining"], DAY - 300)
        self.assertEqual(self.saved()["cooldown"], GUARD)
        self.now += DAY - 300
        self.service()
        self.assertEqual(self.saved()["cursor"], "2.jpg")

    def test_empty_bad_or_duplicate_album_retains_frame(self):
        self.service()
        self.draw.assert_not_called()
        self.photo("1.png", "yellow")
        self.service()
        last = (self.state / "last.png").read_bytes()
        (self.album / "1.png").write_bytes(b"invalid")
        self.now += DAY
        self.service()
        self.assertEqual((self.state / "last.png").read_bytes(), last)
        self.photo("2.png", "yellow")
        self.service()
        self.draw.assert_called_once()
        self.assertEqual(self.saved()["cursor"], "2.png")

    def test_missing_metadata_beside_cache_still_guards_panel(self):
        self.photo("1.png", "red")
        self.service()
        self.record.unlink()
        self.photo("1.png", "blue")
        self.service()
        self.draw.assert_called_once()
        self.now += GUARD
        self.service()
        self.assertEqual(self.draw.call_count, 2)

    def test_cache_write_failure_does_not_repeat_successful_display(self):
        self.photo("1.png", "red")
        with patch("PIL.Image.Image.save", side_effect=OSError()):
            self.service(2)
        self.assertEqual(self.saved()["cursor"], "1.png")
        self.draw.assert_called_once()

    def test_corrupt_progress_waits_then_recovers(self):
        self.photo("1.png", "blue")
        self.service()
        good = self.saved()
        for bad in ({"remaining": float("nan")}, {"remaining": -1}, {"at": "bad"},
                    {"cooldown": 181}, {"cursor": "../a.png"}, {"cursor": True},
                    {"digest": "x"}, {"remaining": 2**60}, {"boot": ""}):
            with self.subTest(bad=bad):
                self.record.write_text(json.dumps({**good, **bad}))
                self.service()
                self.assertEqual(self.saved()["cooldown"], GUARD)
                self.assertEqual(self.saved()["cursor"], "")
        self.now += GUARD - 1
        self.service()
        self.draw.assert_called_once()
        self.now += 1
        self.service()
        self.assertEqual(self.draw.call_count, 2)

    def test_failed_and_interrupted_refresh_are_guarded(self):
        self.photo("1.png", "red")
        self.photo("2.png", "blue")
        self.service()
        old = self.saved()
        self.now += DAY
        self.draw.side_effect = OSError()
        self.service()
        self.assertEqual(self.saved()["digest"], old["digest"])
        self.assertEqual(self.saved()["cursor"], "1.png")
        self.now += GUARD - 1
        self.service()
        self.assertEqual(self.draw.call_count, 2)
        self.now += 1
        self.draw.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.service()
        self.assertTrue(self.saved()["pending"])
        self.draw.side_effect = None
        self.now += 60
        self.service()
        self.now += GUARD - 1
        self.service()
        self.assertEqual(self.draw.call_count, 3)
        self.now += 1
        self.service()
        self.assertEqual(self.saved()["cursor"], "2.png")

    def test_exif_portrait_padding_and_both_mounts(self):
        photo = Image.new("RGB", (80, 40), "blue")
        photo.paste("red", (0, 0, 40, 40))
        exif = Image.Exif()
        exif[274] = 6
        path = self.album / "side.png"
        photo.save(path, exif=exif)
        for rotation, left, right in (("cw", 3, 4), ("ccw", 4, 3)):
            frame = panel.render(path, rotation)
            self.assertEqual(frame.getpixel((20, 20)), 1)
            self.assertEqual(frame.getpixel((20, 50)), left)
            self.assertEqual(frame.getpixel((780, 50)), right)

    def test_pinned_driver_packing_and_sleep_without_gpio(self):
        self.photo("1.png", "gray")
        frame = panel.render(self.album / "1.png", "cw")
        driver = ROOT / "lib/e-Paper/RaspberryPi_JetsonNano/python/lib"
        if not driver.is_dir():
            self.skipTest("initialize submodule to test official driver")
        gpio = Mock()
        gpio.module_init.return_value = 0
        gpio.digital_read.return_value = 1
        with patch.object(sys, "path", [str(driver)] + sys.path), \
                patch.dict(sys.modules, {"waveshare_epd.epdconfig": gpio}):
            epd = importlib.import_module("waveshare_epd.epd7in3f")
            panel.display(frame)
            data = gpio.spi_writebyte2.call_args.args[0]
            gpio.spi_writebyte2.assert_called_once()
            pixels = frame.tobytes()
            self.assertEqual(data, [a * 16 + b for a, b in zip(pixels[::2], pixels[1::2])])
            gpio.module_exit.assert_called_once()
            with patch.object(epd.EPD, "display", side_effect=OSError()), \
                    patch.object(epd.EPD, "sleep") as sleep, self.assertRaises(OSError):
                panel.display(frame)
            sleep.assert_called_once()
