#!/usr/bin/env bash
# Ownbox lifecycle for show: setup | update | remove.
#
# The venv uses --system-site-packages on purpose: desktop capture needs PyGObject
# (gi) and GStreamer, which come from the system, not from PyPI.
# System packages are only checked and reported, never installed: installing them
# is a system-wide change the owner approves.
set -euo pipefail

here=$(cd -- "$(dirname -- "$0")" && pwd)
cd "$here"
action=${1:-}
say() { printf 'show: %s\n' "$*" >&2; }
state=${XDG_STATE_HOME:-$HOME/.local/state}/show
cache=${XDG_CACHE_HOME:-$HOME/.cache}/show

check_deps() {
  local miss=()
  for c in ffmpeg ffprobe yt-dlp pactl gdbus; do command -v "$c" >/dev/null || miss+=("$c"); done
  [ ${#miss[@]} -eq 0 ] || say "missing commands: ${miss[*]} (video/youtube/audio need them)"
  if command -v gst-inspect-1.0 >/dev/null; then
    local el gmiss=()
    for el in pipewiresrc openh264enc fdkaacenc mpegtsmux pulsesrc videocrop h264parse; do
      gst-inspect-1.0 "$el" >/dev/null 2>&1 || gmiss+=("$el")
    done
    [ ${#gmiss[@]} -eq 0 ] || say "missing GStreamer elements: ${gmiss[*]} (screen/window/url need them; Arch: gst-plugin-pipewire gst-plugins-bad gst-plugins-good)"
  else
    say "GStreamer not found: screen/window/url will not work"
  fi
  command -v use-computer >/dev/null || say "use-computer not installed: screen/window/url need it (ownbox install use-computer)"
  command -v google-chrome-stable >/dev/null || command -v chromium >/dev/null || say "no Chrome/Chromium: \`show url\` will not work"
}

venv() {
  local py
  py=$(command -v /usr/bin/python3 || command -v python3)
  if [ ! -x .venv/bin/python ] || ! .venv/bin/python -c 'import sys' 2>/dev/null; then
    rm -rf .venv
    "$py" -m venv --system-site-packages .venv
  fi
  .venv/bin/python -m pip install -q --disable-pip-version-check -e .
  .venv/bin/python -c 'import gi' 2>/dev/null || say "PyGObject (gi) not importable: screen/window/url will not work (Arch: python-gobject)"
}

case "$action" in
  setup)
    venv
    mkdir -p "$state" "$cache"
    check_deps
    say "installed: $(.venv/bin/show --version)"
    ;;
  update)
    # A cast running from the old code keeps running; it is not interrupted.
    venv
    mkdir -p "$state" "$cache"
    check_deps
    say "updated: $(.venv/bin/show --version)"
    ;;
  remove)
    [ -x .venv/bin/show ] && .venv/bin/show stop -q || true
    rm -rf "$cache"
    if [ -t 0 ]; then
      read -r -p "show: also delete $state (last-seen projectors, Chrome profile for show url)? [y/N] " a
      [ "${a,,}" = y ] && rm -rf "$state" && say "deleted $state"
    else
      say "kept $state (no terminal to ask; delete it by hand if you want)"
    fi
    ;;
  *) echo "usage: $0 setup|update|remove" >&2; exit 2 ;;
esac
