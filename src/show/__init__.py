"""show: put a picture, a video, a YouTube link, a window, a screen or a web page on
the projector (any classic AirPlay receiver)."""

from __future__ import annotations

__version__ = "0.1.0"


class ShowError(Exception):
    """Raised when show cannot complete an operation."""


from .cli import main

__all__ = [
    "ShowError",
    "__version__",
    "main",
]
