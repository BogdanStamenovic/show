# show

`show` puts a picture, a video, a YouTube link, a web page, one window or a whole
desktop on a projector that speaks classic AirPlay. It was written for a HY350 Android
projector, which pretends to be an Apple TV 3, but it should work with any AirPlay v1
receiver.

```bash
show youtube https://www.youtube.com/watch?v=jNQXAC9IVRw
show stop
```

## How it works

Each `show` call starts a detached runner process and returns once the picture is up.
The runner:

1. finds the receiver: `--target`, then `$SHOW_TARGET`, then the last receiver seen
   (checked live), then mDNS `_airplay._tcp`. It speaks mDNS itself because
   avahi-daemon is not running on archserver.
2. serves the media from its own HTTP server. The server answers Range requests and
   holds back HLS segments that have not been written yet.
3. sends `POST /play` (or `PUT /photo`) and **keeps that TCP connection open**,
   polling `/playback-info`. The HY350 stops playing about a second after the
   sender hangs up.
4. on `show stop` (SIGTERM) it sends `/stop` and tears down everything it started.

| Mode | What reaches the receiver |
|---|---|
| `image` | `PUT /photo` with a JPEG scaled to fit 1920×1080. With `--as-video`, or when `/photo` is refused: a still H.264 MP4. |
| `video` | An MP4 with H.264 (8-bit 4:2:0, ≤1080p) and AAC or no audio is served as is. Anything else is transcoded to H.264/AAC HLS while it plays (NVENC when it works, otherwise libx264). |
| `youtube` | yt-dlp resolves the stream URLs (≤1080p, prefers avc1+m4a), and ffmpeg reads them directly into the same transcode. Nothing is downloaded first. |
| `screen` | Mutter ScreenCast → PipeWire → GStreamer openh264 (1280×720, 50 fps) + AAC → MPEG-TS → ffmpeg → live HLS, 1 s segments. |
| `window` | Same as `screen`, cropped to the window's box and letterboxed to 16:9. |
| `url` | Chrome in kiosk mode on show's own use-computer virtual desktop (`show`), captured like `screen`. |

Some choices that look odd:

- **Live modes run at 50 fps.** The HY350's panel refreshes at 50 Hz. In a wall test
  (2026-12-05), 30 fps stuttered most, 60 fps had frequent tiny stutters, 25 fps had
  none, and 50 fps looked clearly better than 25. 50 fps costs about 58% of one CPU
  core; `--fps 25` halves that. Video files keep their own frame rate, so a 30 or 60 fps
  file shows the same stutter the panel imposes.
- **The transcode playlist is written before the transcode starts.** ffmpeg forces a
  keyframe every 4 s, so its segments match the precomputed VOD playlist exactly (a test
  checks this). A growing EVENT playlist looks live to the player, which may start at
  the live edge and cannot seek.
- **Windows are cropped, not recorded.** Mutter can record a single window, but only by
  window id, and the only source of ids (`org.gnome.Shell.Introspect.GetWindows`)
  answers AccessDenied to anything except the desktop portal. Titles and boxes come
  from use-computer's accessibility listing instead.
- **Sound:** `url` routes Chrome into a private null sink (`show_cast`) and captures
  only that, so the room does not hear the page twice (once from the box, a few seconds
  later from the projector). `screen` and `window` capture the default output's
  monitor, which is whatever the box plays. `--audio none` or `--audio SOURCE`
  overrides this.
- **The `show` virtual desktop runs without a keyring daemon.** A locked keyring puts an
  unlock dialog over the wall. Chrome there uses its own profile
  (`~/.local/state/show/chrome-profile`, `--password-store=basic`), so it is not
  logged in to anything.

## Install

```bash
ownbox install show
```

`setup` builds a venv with `--system-site-packages` (GStreamer and PyGObject come from
the system) and reports any missing system pieces. It installs no system packages.
`update` reinstalls the package and keeps state. `remove` stops any cast, deletes the
cache and asks before deleting `~/.local/state/show`.

What it needs:

| For | Needs |
|---|---|
| everything | Python ≥ 3.10, `zeroconf` (pip) |
| `image`, `video`, `youtube` | `ffmpeg`/`ffprobe`; `yt-dlp` for `youtube` |
| `screen`, `window`, `url` | GNOME on Wayland, `python-gobject`, GStreamer with `pipewiresrc`, `openh264enc`, `fdkaacenc`, `mpegtsmux`, `pulsesrc`, `videocrop`; [use-computer](https://github.com/BogdanStamenovic/use-computer) for virtual desktops and window lookup; `pactl` |
| `url` | Google Chrome or Chromium |

Manual install:

```bash
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -q
```

## Usage

```
show [-t IP|NAME] [-v] [-q] COMMAND ...
```

| Command | |
|---|---|
| `image PATH\|URL [--as-video]` | a picture |
| `video PATH\|URL [--start S]` | a video file or URL |
| `youtube LINK [--start S]` | a YouTube (or any yt-dlp) link |
| `url URL` | a web page, with its sound |
| `window NAME [--desktop D] [--raise]` | one window, matched by title or app name (exact first, then substring) |
| `screen [DESKTOP]` | a whole desktop: `real` or a use-computer virtual desktop |
| `stop` | take it down |
| `status [--json]` | what is showing, position/duration, runner pid |
| `targets [--json]` | AirPlay receivers on the network (mDNS + cache) |
| `desktops` | desktops that `screen`/`window` can use |

`window`, `screen` and `url` also take `--audio auto|none|SOURCE`, `--no-cursor` and
`--fps 25|50`. `-v`, `-q` and `-t` work before or after the command.

Exit codes: `0` success, `1` the cast or command failed, `2` usage error. stdout
carries only `status`/`targets`/`desktops` output; progress and errors go to stderr.
Runner log: `~/.local/state/show/session.log`.

### Examples

```bash
show -v video ~/Videos/clip.webm          # transcoded on the fly
show image https://example.com/photo.png
show screen agent                         # the use-computer "agent" desktop, live
show window "Console" --desktop agent
show url https://www.youtube.com/embed/jNQXAC9IVRw?autoplay=1
show status
show stop
```

## Measured

### On the HY350 (2026-12-05, Bogdan watching)

| Test | Result |
|---|---|
| H.264 MP4, served as is | seen and heard |
| VP9/Opus WebM, transcoded | seen and heard |
| picture as AirPlay photo | shown in full, instantly |
| picture as still video (`--as-video`) | shown, after a few seconds of buffering |
| YouTube ("Me at the zoo", 19 s) | played to the end; 3.3 s to start |
| web page with sound | seen; its sound reached the projector |
| one window | only the window, letterboxed |
| whole desktop | seen |
| 24 / 25 / 30 / 50 / 60 fps ladder | 25 and 50 smooth; 30 and 60 stutter (50 Hz panel) |

### Start-up time

Time until `show` returns with the picture up. On the fake receiver
(`tests/fake_receiver.py`, which plays the stream with ffmpeg in real time) on
archserver, 2026-12-05:

| Mode | Time |
|---|---|
| `video`, H.264 MP4 (direct) | 0.3 s |
| `video`, VP9/Opus WebM (NVENC transcode) | 1.9 s |
| `youtube`, 19 s clip | 2.9 s |
| `screen agent` | 5.9 s |
| `url`, show desktop not yet running | 12.5 s |

Live modes lag about 3–5 s behind the desktop. That is the price of HLS; real
AirPlay mirroring would be faster but is a different, encrypted protocol.

## Limitations

- **The receiver has to be running, and its port is not fixed.** The HY350's AirPlay
  service lives in its cast app. One evening it listened on 7000 without advertising
  itself; after a power cycle it listened on 32017 and advertised over mDNS; once it was
  down entirely although the app said "Activated" (a power cycle fixed that). `show`
  finds the port through mDNS or SSDP. If the last-seen projector is up but refuses its
  port, `show` says so and suggests switching tabs in the cast app or power-cycling;
  it cannot restart the receiver itself.
- **Classic AirPlay only** (`/play`, `/photo`). No AirPlay 2, no screen-mirroring
  protocol, no Chromecast, no DLNA. The HY350's DLNA renderer accepts a URL but never
  plays it.
- **Live modes are 1280×720** (50 fps) and lag a few seconds.
- **`window` shows whatever is on top inside the window's box.** If another window
  covers it, the wall shows the cover (`show` warns about this). `--raise` brings it
  forward via use-computer's `open-app`, which moves focus on that desktop. The crop is
  fixed when the cast starts; moving or resizing the window afterwards is not followed.
- **The real desktop only works while a GNOME session is running.** archserver boots
  headless, so usually only use-computer virtual desktops exist.
- **Apps on a use-computer virtual desktop have no sound** except the ones `show url`
  starts: the virtual desktop has no PulseAudio socket. `screen` captures the box's
  default output instead.
- **`url` runs Chrome in a separate profile** that is not logged in anywhere.
- **One cast at a time** per machine; a new `show` stops the previous one.
- Transcodes run as fast as the encoder allows. A seek past the transcoded part waits
  for it, up to 120 s.
