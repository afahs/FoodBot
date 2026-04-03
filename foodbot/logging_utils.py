from __future__ import annotations

import logging


def configure_logging(level_name: str = "INFO") -> None:
    normalized = level_name.upper()
    level = getattr(logging, normalized, None)
    if not isinstance(level, int):
        raise ValueError(f"Unsupported log level: {level_name}")

    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=level,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
        return

    root.setLevel(level)
    for handler in root.handlers:
        handler.setLevel(level)
