"""Stdlib logging setup with rate-limited exception reporting for field daemons."""

import logging
import os
import threading
import time

_DEFAULT_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"


def get_logger(name):
    """Return a stdlib logger configured with a concise stream handler if none exists."""
    logger = logging.getLogger(name)
    root = logging.getLogger()
    if not root.handlers and not logger.handlers:
        level_name = os.environ.get("DECK_LOG_LEVEL", "WARNING").upper()
        level = getattr(logging, level_name, logging.WARNING)
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(_DEFAULT_FORMAT))
        logger.addHandler(handler)
        logger.setLevel(level)
        logger.propagate = False
    return logger


class RateLimitedLogger:
    """Rate-limits repeated log messages keyed by (context, exc_type) to protect flash storage."""

    def __init__(self, name, interval=60.0):
        self.logger = get_logger(name)
        self.interval = float(interval)
        self._lock = threading.Lock()
        self._state = {}

    def log(self, key, exc, level=logging.WARNING, context=""):
        """Emit a structured log line at most once per interval per (key, exc_type)."""
        now = time.monotonic()
        exc_type = type(exc).__name__
        bucket = (key, exc_type)
        with self._lock:
            entry = self._state.get(bucket)
            if entry is not None:
                last_ts, suppressed = entry
                if now - last_ts < self.interval:
                    self._state[bucket] = (last_ts, suppressed + 1)
                    return False
                self._state[bucket] = (now, 0)
            else:
                suppressed = 0
                self._state[bucket] = (now, 0)
        suffix = f" (suppressed {suppressed} similar)" if suppressed else ""
        ctx = f" {context}" if context else ""
        self.logger.log(level, "%s%s: %s: %s%s", key, ctx, exc_type, exc, suffix)
        return True

    def debug(self, key, exc, context=""):
        return self.log(key, exc, level=logging.DEBUG, context=context)

    def warning(self, key, exc, context=""):
        return self.log(key, exc, level=logging.WARNING, context=context)

    def error(self, key, exc, context=""):
        return self.log(key, exc, level=logging.ERROR, context=context)
