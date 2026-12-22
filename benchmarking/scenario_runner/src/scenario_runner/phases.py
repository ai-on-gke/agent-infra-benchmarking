# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Wall-clock timers for a run's phases, recorded in run.json as ``phases``:
``{"<phase>_secs": seconds, ..., "total_secs": seconds}``. A phase may run
several times on a shared cluster (a warm-up and its repeats); its seconds
accumulate until ``snapshot_and_clear`` (which ``run_info.collect`` calls
when it writes a repeat's run-info), so each repeat's run.json carries only
its own phases. ``records`` keeps every repeat's record name, across clears,
so the runner can patch the last repeat's run.json with the phases that
happen after its snapshot: cleanup, the report download and the cluster's
destroy. Thread-safe, as the parallel asset copies time from threads."""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Callable, Iterator


class Recorder:
    def __init__(self, monotonic: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time):
        self._monotonic, self._wall = monotonic, wall
        self._lock = threading.Lock()
        self._secs: dict[str, float] = {}
        self._started_mono: float | None = None
        self._started_wall: float | None = None
        self.records: list[str] = []

    def note_record(self, record: str) -> None:
        """Remember a repeat run on this recorder's cluster, in run order."""
        with self._lock:
            if record not in self.records:
                self.records.append(record)

    def record(self, phase: str, secs: float) -> None:
        with self._lock:
            self._secs[phase] = self._secs.get(phase, 0.0) + secs
            if self._started_mono is None:
                self._started_mono, self._started_wall = self._monotonic(), self._wall()

    @contextmanager
    def phase(self, name: str) -> Iterator[None]:
        """Times the block into ``name``, whether it raised or not."""
        with self._lock:
            if self._started_mono is None:
                self._started_mono, self._started_wall = self._monotonic(), self._wall()
        started = self._monotonic()
        try:
            yield
        finally:
            self.record(name, self._monotonic() - started)

    def snapshot(self) -> dict:
        """The phases timed so far, without clearing them."""
        with self._lock:
            secs, started_mono, started_wall = dict(self._secs), self._started_mono, self._started_wall
        out = {f"{name}_secs": round(value, 3) for name, value in secs.items()}
        if started_mono is not None:
            out["started_at"] = datetime.fromtimestamp(started_wall, timezone.utc).isoformat()
            out["total_secs"] = round(self._monotonic() - started_mono, 3)
        return out

    def snapshot_and_clear(self) -> dict:
        """The phases timed so far, reset, so the next repeat on this cluster
        starts from nothing. ``records`` is kept."""
        out = self.snapshot()
        with self._lock:
            self._secs, self._started_mono, self._started_wall = {}, None, None
        return out


@contextmanager
def around(recorder: object, name: str) -> Iterator[None]:
    """``recorder.phase(name)``, or nothing timed when recorder is not one
    (a test's mock cluster): timing must never break the run it times."""
    if isinstance(recorder, Recorder):
        with recorder.phase(name):
            yield
    else:
        yield


def merged(existing: dict | None, adds: dict) -> dict:
    """Phases already in a run.json, updated with later ones, their total the
    sum of their seconds (``started_at`` of the earlier snapshot kept)."""
    out = {**(existing or {}), **adds}
    total = sum(value for key, value in out.items() if key.endswith("_secs") and key != "total_secs")
    if any(key.endswith("_secs") and key != "total_secs" for key in out):
        out["total_secs"] = round(total, 3)
    return out
