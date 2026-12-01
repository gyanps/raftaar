"""Keep the live feed on disk, so the model can be scored on days it has never seen.

    uv run python -m raftaar.live.record            # runs until stopped (Ctrl-C writes what it holds)
    uv run python -m raftaar.live.record --minutes 2

Every 30 seconds the feed gives the latest position of every bus. A position is kept once per
(bus, device timestamp), inside the NCR box, with the same columns as the October fixes
(vehicle_id, ts, lat, lng, route_id), so the offline matcher reads these days unchanged.

Files: data/live/fixes_YYYY_MM_DD/part-HHMMSS.parquet (IST date and time of the write), one every
five minutes. A stopped recorder loses at most the minutes since its last write; a gap in the
recording only means fewer trips to score, never wrong ones, because a trip needs unbroken fixes.
"""
from __future__ import annotations

import argparse
import datetime as dt
import signal
import time
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from ..calendar import IST_OFFSET_S
from ..config import DATA, LAT_MAX, LAT_MIN, LNG_MAX, LNG_MIN
from . import feed

LIVE_DIR = DATA / "live"
POLL_S = 30.0
FLUSH_S = 300.0
FORGET_S = 6 * 3600        # a bus silent this long is dropped from the "last seen" table


class Recorder:
    def __init__(self, out: Path = LIVE_DIR):
        self.out = out
        self.last_ts: dict[str, int] = {}
        self.rows: dict[str, list] = {k: [] for k in ("vehicle_id", "ts", "lat", "lng", "route_id")}
        self.kept = 0
        self.written = 0

    def add(self, batch: dict) -> int:
        """Keep each bus's position if it is newer than the last one kept for that bus."""
        new = 0
        for i, vid in enumerate(batch["vehicle"]):
            ts = int(batch["ts"][i])
            lat, lng = float(batch["lat"][i]), float(batch["lng"][i])
            if not (LAT_MIN <= lat <= LAT_MAX and LNG_MIN <= lng <= LNG_MAX):
                continue
            if ts <= self.last_ts.get(vid, 0):
                continue
            self.last_ts[vid] = ts
            r = self.rows
            r["vehicle_id"].append(vid)
            r["ts"].append(ts)
            r["lat"].append(lat)
            r["lng"].append(lng)
            r["route_id"].append(int(batch["route"][i]))
            new += 1
        self.kept += new
        return new

    def flush(self, now: float | None = None) -> Path | None:
        """Write what is held to one Parquet part. Returns its path, or None when there was nothing."""
        r = self.rows
        if not r["ts"]:
            return None
        now = time.time() if now is None else now
        stamp = dt.datetime.fromtimestamp(now + IST_OFFSET_S, dt.UTC)
        folder = self.out / f"fixes_{stamp:%Y_%m_%d}"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"part-{stamp:%H%M%S}.parquet"
        tmp = path.with_suffix(".parquet.tmp")
        pq.write_table(pa.table({
            "vehicle_id": pa.array(r["vehicle_id"], pa.string()),
            "ts": pa.array(r["ts"], pa.int64()),
            "lat": pa.array(np.asarray(r["lat"], dtype=np.float32)),
            "lng": pa.array(np.asarray(r["lng"], dtype=np.float32)),
            "route_id": pa.array(r["route_id"], pa.int32()),
        }), tmp, compression="zstd")
        tmp.rename(path)
        self.written += len(r["ts"])
        for v in r.values():
            v.clear()
        self.last_ts = {k: t for k, t in self.last_ts.items() if t >= now - FORGET_S}
        return path


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--minutes", type=float, default=0, help="stop after this long (default: run until stopped)")
    ap.add_argument("--out", type=Path, default=LIVE_DIR)
    args = ap.parse_args()

    rec = Recorder(args.out)
    breaker = feed.Breaker()
    stop = {"now": False}

    def _stop(*_):
        stop["now"] = True

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    started = last_flush = time.time()
    polls = failures = 0
    print(f"recording the live feed into {args.out} (a file every {FLUSH_S / 60:.0f} min)", flush=True)
    while not stop["now"]:
        t = time.time()
        if breaker.allow(t):
            try:
                rec.add(feed.parse(feed.fetch()))
                polls += 1
                breaker.ok()
            except Exception as exc:  # a feed outage is a gap in the recording, not a reason to stop
                failures += 1
                breaker.fail(t)
                print(f"{dt.datetime.now():%d %b %H:%M:%S}  feed failed: {type(exc).__name__}: {exc}"[:200], flush=True)
        if t - last_flush >= FLUSH_S:
            path = rec.flush(t)
            last_flush = t
            print(f"{dt.datetime.now():%d %b %H:%M:%S}  polls {polls}, failed {failures}, positions kept {rec.kept:,}"
                  f"{'  -> ' + path.name if path else '  (nothing new)'}", flush=True)
        if args.minutes and t - started >= args.minutes * 60:
            break
        while not stop["now"] and time.time() - t < POLL_S:
            time.sleep(0.5)
    rec.flush()
    print(f"stopped: {polls} polls, {failures} failed, {rec.written:,} positions written", flush=True)


if __name__ == "__main__":
    main()
