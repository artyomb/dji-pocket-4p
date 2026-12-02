"""Camera sources and local V4L2 output formats selectable from the remote."""
import asyncio
import json
import os
from pathlib import Path
import tempfile
import time


SOURCES = ("preview", "1080p25", "1080p30")
SIZES = ("640x360", "854x480", "1280x720", "1920x1080")
RATES = (15, 24, 25, 30, 50, 60)
DEFAULT = ("preview", "auto")


def output_format(value):
    if value == "auto":
        return None
    size, _, fps = value.partition("@")
    if size not in SIZES or fps not in {str(n) for n in RATES}:
        raise ValueError(f"Формат выхода: auto или {' / '.join(SIZES)} @ 15/24/25/30/50/60.")
    width, height = map(int, size.split("x"))
    return width, height, int(fps)


class VideoModes:
    def __init__(self):
        root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        self.path = root / "dji-pocket-webcam" / "video.json"
        self.current = DEFAULT
        if self.path.is_file():
            saved = json.loads(self.path.read_text())
            if saved["source"] not in SOURCES:
                raise ValueError("Unknown camera source in video.json")
            output_format(saved["output"])
            self.current = saved["source"], saved["output"]
        self.previous = self.current
        self.requested = self.current
        self.change = asyncio.Event()
        self.ready = False
        self.notice = None
        self.switch_started = None

    @property
    def switching_to_preview(self):
        return (self.change.is_set() and self.current[0] != "preview"
                and self.requested[0] == "preview")

    def select(self, field, value):
        if field == "source":
            if value not in SOURCES:
                raise ValueError("Источник: preview, 1080p25 или 1080p30.")
            new = value, self.current[1]
        else:
            output_format(value)
            new = self.current[0], value
        if self.change.is_set():
            raise ValueError("Переключение уже выполняется.")
        if new != self.current:
            self.notice = None
            self.requested = new
            self.switch_started = time.monotonic()
            self.change.set()

    def confirmed(self):
        if self.ready:
            return
        if self.previous != self.current or self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent, delete=False) as f:
                json.dump(dict(zip(("source", "output"), self.current)), f)
            os.replace(f.name, self.path)
        self.ready = True
