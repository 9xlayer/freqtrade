"""Vietnamese message templates for Telegram alerts."""

import json
from pathlib import Path


WATCH_TEXT: dict[str, str] = json.loads(
    Path(__file__).with_name("watch_vi.json").read_text(encoding="utf-8")
)

REJECTION_TEXT: dict[str, str] = json.loads(
    Path(__file__).with_name("rejection_vi.json").read_text(encoding="utf-8")
)
