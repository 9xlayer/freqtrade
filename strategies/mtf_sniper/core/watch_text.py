"""Vietnamese message templates for Telegram watches."""

import json
from pathlib import Path


WATCH_TEXT: dict[str, str] = json.loads(
    Path(__file__).with_name("watch_vi.json").read_text(encoding="utf-8")
)
