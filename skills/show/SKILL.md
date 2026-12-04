---
name: show
description: Put something on the projector in Bogdan's room - a picture, a video file or URL, a YouTube link, a web page, one window, or a whole desktop (real or a use-computer virtual desktop), with sound. Use whenever a task says show / project / cast / put on the wall / put on the big screen / play on the projector, or when a result (a chart, a render, a page, a video) would be better seen on the wall than described. Also `show stop` to take it down and `show status` to see what is up.
---

# show

`show` sends things to the projector (a HY350 Android projector that acts as a
classic AirPlay receiver; any AirPlay v1 receiver works). It returns once the picture
is up; a background runner keeps it there until it ends or `show stop`.

```bash
show image PATH|URL          # a picture (AirPlay photo; --as-video if refused)
show video PATH|URL          # a video; H.264/AAC MP4 plays as is, anything else is transcoded
show youtube LINK            # anything yt-dlp understands
show url URL                 # a web page, in Chrome on show's own virtual desktop, with sound
show window NAME             # one window, by title or app name, cropped from its desktop
show screen [DESKTOP]        # a whole desktop live: 'real' or a use-computer virtual desktop
show stop                    # take it down
show status [--json]         # what is on the wall, position/duration
show targets                 # AirPlay receivers on the network
show desktops                # desktops screen/window can use
```

Global `-t IP|NAME` (or `SHOW_TARGET`) picks a receiver; default is the last one
seen, then mDNS. `-v` prints progress while it starts.

## Rules

- **The projector is in his room.** Before putting anything on it unasked, think about
  whether he wants it there now. Test with short, harmless clips; never loud audio.
- Only one thing shows at a time; a new `show` replaces the old one.
- `show screen` / `show window` only watch a desktop; they send no input. `--raise`
  on `show window` does move focus on that desktop: don't use it on another agent's
  desktop without a reason.
- Live desktops lag by about 3-5 s (HLS). Fine for showing, bad for anything interactive.
- Exit codes: 0 up, 1 failed (message on stderr), 2 usage error.

## When it fails

- `no AirPlay receiver found`: the projector is off, or its cast app is not open.
  Port 7000 on 192.168.1.106 (last known) must be open. Ask him to open the
  projector's mirroring/cast app.
- `the real desktop is not running`: archserver boots headless; name a virtual
  desktop (`show desktops`) or use `show url`.
- Logs: `~/.local/state/show/session.log`.
