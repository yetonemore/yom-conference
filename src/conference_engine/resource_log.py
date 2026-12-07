"""Resource logging — Phase 4.

Per-round RAM/CPU sampling written as JSONL, to feed OI-4 (capacity planning
for the live host). Runs on a machine you choose. Stdlib only — no psutil / native deps
(brief red line 6). On Linux (deploy target) peak RSS comes from
`resource.getrusage`; on Windows (dev) RSS is reported as null and timing
still works, so the suite stays green cross-platform.

One record per completed round:

    {"ts": "...", "machine": "local", "session": "<id>", "round": 3,
     "experts": 3, "wall_s": 4.12, "cpu_s": 0.08, "rss_mb": 61.4}

The stenographer owns the human-readable minutes; this log is the machine
telemetry stream, written under `logs/resources/`. The log files are
gitignored (machine-local, grow unbounded); only the directory is tracked via
.gitkeep. It contains no secrets — just counts and timings.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

try:  # Unix only; absent on the Windows dev box
    import resource as _resource
except ImportError:  # pragma: no cover - platform dependent
    _resource = None


def _machine_alias() -> str:
    """Machine alias for filenames. Override with CONFERENCE_MACHINE; default local."""
    return os.environ.get("CONFERENCE_MACHINE", "local")


def sample_rss_mb() -> Optional[float]:
    """Peak resident set size in MB, or None where unavailable (Windows dev).

    `ru_maxrss` is kilobytes on Linux and bytes on macOS; the deploy target is
    Linux (KB). A large value (> 1e9) is treated as bytes to stay correct on
    macOS dev machines too.
    """
    if _resource is None:
        return None
    ru = _resource.getrusage(_resource.RUSAGE_SELF).ru_maxrss
    if ru <= 0:
        return None
    if ru > 10**9:  # bytes (macOS)
        return round(ru / (1024 * 1024), 1)
    return round(ru / 1024, 1)  # kilobytes (Linux)


class ResourceLogger:
    """Appends one JSONL telemetry record per round. Never raises into the loop."""

    def __init__(self, log_dir: str = "logs/resources", machine: Optional[str] = None):
        self.log_dir = Path(log_dir)
        self.machine = machine or _machine_alias()

    def _path(self) -> Path:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return self.log_dir / f"resources-{self.machine}-{day}.log"

    def record(
        self,
        *,
        session_id: str,
        round_number: int,
        experts: int,
        wall_s: float,
        cpu_s: float,
    ) -> dict:
        """Write one telemetry line; return the record (also handy for tests)."""
        rec = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "machine": self.machine,
            "session": session_id,
            "round": round_number,
            "experts": experts,
            "wall_s": round(wall_s, 3),
            "cpu_s": round(cpu_s, 3),
            "rss_mb": sample_rss_mb(),
        }
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            with open(self._path(), "a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
        except OSError:
            # Telemetry must never break the conference loop.
            pass
        return rec
