# Daily Photo on Raspberry Pi

A boot-time viewer for Raspberry Pi Zero W, Raspberry Pi OS Lite **32-bit Trixie**
and the Waveshare **7.3-inch e-Paper HAT (F)**. The panel retains the picture
when asleep. No desktop, RTC, network mount or network-online boot dependency
is required.

## Offline operation

Preload a private directory with JPEG or PNG files (up to 32 megapixels each).
Number filenames with leading zeroes to choose the order. The viewer starts
with the first readable file, skips broken files and subdirectories, then
wraps in filename order every 24 powered hours. An empty or missing album
leaves the panel alone and is retried in five minutes.

Photos are EXIF-oriented, fitted inside 480×800 with white padding, rotated
into the native 800×480 buffer and Floyd–Steinberg dithered. Set `rotation`
to `cw` or `ccw` for the **image** turn from upright portrait to panel
coordinates (opposite the physical turn of the panel). The SHA-256 comparison
covers the final seven-colour indices. Identical frames advance the daily
schedule without powering the panel. A rotation change takes effect on the
next selection.

The [Waveshare manual](https://www.waveshare.com/wiki/7.3inch_e-Paper_HAT_%28F%29_Manual)
recommends at least 180 seconds between refreshes, sleep after refresh and
a daily refresh. This viewer prioritizes change-only draws even after 24 hours.
It never sends a clear or placeholder. Each draw uses one full refresh and
sleep. A physical interruption during a refresh can still affect the panel.

The service locks one state directory per panel. It atomically records a
pending attempt before GPIO, then the cursor, frame hash, cooldown and time
remaining after success. `last.png` is a private copy of the last rendered
frame. The panel itself holds the image through restarts. The monotonic
clock and Linux boot ID let restarts on the same boot count elapsed time.
After a reboot it resumes from the last five-minute checkpoint, discounting
time without power and potentially losing up to one interval plus processing
time. A reboot with prior state, interrupted draw or invalid state starts a
fresh 180-second guard. Invalid state restarts album selection. Don't delete
state, switch directories or run another display program on the same panel.

## Optional web sync

Omit `web` for offline-only operation. To enable sync, add this member to the
private config alongside `rotation`, replacing both placeholders locally.

```json
"web": {
  "device_id": "<device UUID>",
  "token": "<64 hexadecimal characters>"
}
```

Use one device grant scoped to `photo:read-active` per installation. Keep the
file readable only by the service account (0600). The service rejects malformed
credentials and group/world permissions at startup. Keep the token out of Git,
command lines, logs and the unit. To rotate, replace the local grant, restart
the service and revoke the old grant in the web app. Revocation blocks new
downloads. It does not erase the retained panel image or private frame copy.

The viewer checks at startup and about every five minutes, subject to the
refresh guard. It sends `GET https://daily-photo-mu.vercel.app/api/photo/<device UUID>`
with `Authorization: Bearer <token>`. The host is fixed. HTTPS uses system CA
verification and a 15-second socket timeout. Redirects are never followed.
Only a decodable 200 `image/jpeg` within the app limits (768 KiB, 1600 pixels
per edge) is eligible. Each successful poll downloads the active JPEG. The
viewer cannot list, upload, activate or delete photos.

- A changed web frame takes priority and starts a new 24-hour interval.
  Matching polls leave the deadline alone. An unchanged, available web photo
  at the deadline stays for another day without refreshing.
- On timeout, TLS failure (including an unset system clock), 401 (check the
  grant), 404 (no active photo), other errors or invalid data, the current
  frame stays until the next daily deadline. With no good frame the local
  album is tried immediately, subject to the guard.
- During a longer outage, daily album rotation continues from its own cursor.
  Web polling continues during fallback. A valid response resumes web display
  on the next eligible poll, even between daily deadlines.

### Keep the website's album on the SD card

After the compatible web API has deployed, explicitly provision the display
grant with `photo:read-album` scope (instead of `photo:read-active`) and add
`"album_sync": true` to the same private `web` object. Without this opt-in,
existing installations retain the active-JPEG-only behavior described above.
No new credentials go in the repo. New scope enables read-only access to
that owner's entire private album; it never allows uploads or admin actions.

- Each poll reads the ordered UUID manifest and current active ID. It downloads
  the active photo first if missing, then up to 12 missing photos per poll
  (a 30-second batch budget checked before each request, plus any in-flight
  request). Reconnect and subsequent five-minute polls fill the rest. Cached
  immutable IDs are not fetched again; a corrupt/missing copy is repaired.
- Photos live in `<state_dir>/cloud-album` (private mode 0700, JPEGs and index
  mode 0600; preview has its own state directory). Each download is size-,
  SHA-256- and JPEG-validated, atomically renamed and fsynced before inclusion
  in the atomic index. A partial download cannot be selected. Power loss
  before index commit can cause one re-download, not a broken frame.
- While online, **Set Active** and the website's daily selection still win.
  If internet goes away, the current frame stays until its existing daily
  deadline; then the viewer advances in cached website upload order,
  wrapping, before considering the separate preloaded folder. It persists
  that cursor and uses powered time across reboots. When online again, the
  site's current selection wins at the next eligible poll. If no selection
  has been made (or the selected starting photo was deleted), use the local
  fallback at the daily deadline, even with a downloaded gallery.
- Each authorized manifest removes deleted IDs from rotation and reconciles
  old files before fetching new ones. A 401/403 clears the cached album;
  old active-only servers/grants (404/403) use the existing active endpoint.
  A mere outage or invalid response is not a deletion. Revocation/deletion
  cannot reach an offline frame or erase the persistent physical image or
  `last.png`; that last good frame stays until the normal next selection.
  Switching device credentials does not reuse the previous grant's cache.
- The protocol supports at most 1,000 photos (768 KiB each, ~750 MiB maximum
  cached JPEGs), with a 64 MiB free-space reserve. Oversized manifests are
  rejected rather than truncated. The frame keeps its last good photo and
  available verified copies if additional downloads cannot complete.

Roll out the web API first, then the reviewed Pi code. If desired, change only
the intended device grant's scope and enable `album_sync` in its private
config; restart the service and check for a successful update before taking
it offline. To revert to the old viewer behavior, remove the optional flag
(or set false) and restart; removing private cached files should be done by
an administrator while the service is stopped. Do not remove `state.json`
or `last.png` to perform this upgrade.

## Deployment plan (on the Pi only)

1. With power off, mount the F panel and HAT per the manual. Enable SPI via
   `raspi-config`. Use the OS packages `python3`, `python3-pil`, `python3-gpiozero`,
   `python3-lgpio`, `python3-spidev` and `git` to avoid ARMv6 wheel builds.
2. Place the reviewed checkout at `/opt/daily-photo` and run
   `git submodule update --init --depth 1 lib/e-Paper` there. Check
   `git -C lib/e-Paper rev-parse HEAD` equals
   [d28b3c4cfc78eef1c6cd6e6e3013654e449d2864](https://github.com/waveshareteam/e-Paper/tree/d28b3c4cfc78eef1c6cd6e6e3013654e449d2864/RaspberryPi_JetsonNano/python/lib/waveshare_epd).
   The service uses gpiozero with lgpio and spidev. Keep the checkout read-only
   to the service.
3. Provision an unprivileged system user and group named `daily-photo`.
   The unit adds the `gpio` and `spi` groups and manages `/var/lib/daily-photo`
   (0700). Give that user read access to `/srv/daily-photo/album`. Copy
   `config.example.json` to `/etc/daily-photo/config.json` (owner
   `daily-photo`, mode 0600) and edit locally. Use absolute paths outside home
   directories. Keep the unit's state path. Restart the service to reload.
   Never add private images, config, previews or state to this public repo.
4. After hardware approval, install `daily-photo.service` in
   `/etc/systemd/system/`, run `sudo systemctl daemon-reload`, then
   `sudo systemctl enable --now daily-photo.service`. Check
   `journalctl -u daily-photo.service`. To stop boot activation and the loop,
   use `sudo systemctl disable --now daily-photo.service` between draws.
   This leaves the display and private data in place.

## Fixture checks without hardware

From the checkout with Python 3.9+ and Pillow 11 or later, initialize the
submodule as above and run `python3 -m unittest discover -s tests -v`.
The suite uses synthetic photos, mocks the HTTPS socket, runs the unit's command with substituted
paths and simulated time, and exercises the pinned driver with GPIO stubbed.

For a one-shot preview, copy the example to a private temporary config and
point both directories at absolute scratch paths with synthetic album images.
Omit `web` for this check. Preview still polls if a web grant is configured.
Run `python3 main.py --config /path/to/config.json --preview --once` and
inspect `<state_dir>/preview/last.png`. Preview isolates progress and never
imports GPIO. Reuse its state to exercise the timers. Without `--preview`
the command can operate real hardware. Without `--once` it keeps running.
