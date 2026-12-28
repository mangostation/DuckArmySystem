"""Session log (JSON lines) and calibration log for dead-reckoning error measurements."""

from __future__ import annotations

import json
import time
from pathlib import Path

REDACT_KEYS = {"vision_token"}


def _redact(obj):
    if isinstance(obj, dict):
        return {k: ("<redacted>" if k in REDACT_KEYS else _redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v) for v in obj]
    return obj


class Recorder:
    def __init__(self, log_dir: Path | None):
        self.log_dir = log_dir
        self._f = None
        self.calibration_path: Path | None = None
        if log_dir is not None:
            log_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            self.session_path = log_dir / f"session-{stamp}.jsonl"
            self._f = self.session_path.open("a", encoding="utf-8")
            self.calibration_path = log_dir / "calibration.jsonl"

    def log(self, duck: str, direction: str, msg: dict) -> None:
        """direction: rx (from duck), tx (to duck) or event."""
        if self._f is None:
            return
        rec = {"wall": time.time(), "mono": time.monotonic(), "duck": duck, "dir": direction,
               "msg": _redact(msg)}
        self._f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def calibration(self, record: dict) -> None:
        if self.calibration_path is None:
            return
        with self.calibration_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"wall": time.time(), **record}, ensure_ascii=False) + "\n")

    def flush(self) -> None:
        if self._f is not None:
            self._f.flush()

    def close(self) -> None:
        if self._f is not None:
            self._f.close()
            self._f = None


class NullRecorder(Recorder):
    def __init__(self):
        super().__init__(None)
