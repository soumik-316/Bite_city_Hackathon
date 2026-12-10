"""Single-worker Gemini request pacing. Allocation is atomic on the event loop."""
import asyncio
import math
import time
from email.utils import parsedate_to_datetime


class KeyPool:
    def __init__(self, keys, interval):
        self.ready = dict.fromkeys((k.strip() for k in keys.split(",") if k.strip()), 0.0)
        self.interval = float(interval)
        if not math.isfinite(self.interval) or self.interval <= 0:
            raise ValueError("GEMINI_KEY_MIN_INTERVAL must be positive")
        self.resume = 0.0

    async def acquire(self):
        while True:
            now = time.monotonic()
            key = min(self.ready, key=self.ready.get)
            wait = max(self.ready[key], self.resume) - now
            if wait <= 0:
                self.ready[key] = now + self.interval
                return key
            await asyncio.sleep(wait)

    def throttle(self, retry_after):
        try:
            delay = float(retry_after)
        except (TypeError, ValueError):
            try:
                delay = parsedate_to_datetime(retry_after).timestamp() - time.time()
            except (TypeError, ValueError, OverflowError):
                delay = 60
        self.resume = max(self.resume, time.monotonic() + max(self.interval, delay))
