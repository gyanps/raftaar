"""The live recorder keeps one row per (bus, device time) and writes files the matcher can read."""
import numpy as np
import pyarrow.parquet as pq

from raftaar.live.record import Recorder


def batch(rows):
    return {"vehicle": [r[0] for r in rows], "ts": np.array([r[1] for r in rows], dtype=np.int64),
            "lat": np.array([r[2] for r in rows]), "lng": np.array([r[3] for r in rows]),
            "route": np.array([r[4] for r in rows], dtype=np.int32)}


def test_a_repeated_or_older_position_is_not_kept_twice(tmp_path):
    rec = Recorder(tmp_path)
    assert rec.add(batch([("DL1PC1", 1000, 28.6, 77.2, 425), ("DL1PC2", 1000, 28.7, 77.1, -1)])) == 2
    assert rec.add(batch([("DL1PC1", 1000, 28.6, 77.2, 425), ("DL1PC2", 990, 28.7, 77.1, -1)])) == 0
    assert rec.add(batch([("DL1PC1", 1030, 28.61, 77.21, 425)])) == 1


def test_positions_outside_the_region_are_dropped(tmp_path):
    rec = Recorder(tmp_path)
    assert rec.add(batch([("DL1PC1", 1000, 200.0, 200.0, 425), ("DL1PC2", 1000, -28.6, 77.2, 1)])) == 0
    assert rec.flush() is None


def test_a_flush_writes_the_october_columns_under_the_ist_date(tmp_path):
    rec = Recorder(tmp_path)
    rec.add(batch([("DL1PC1", 1000, 28.6, 77.2, 425), ("DL1PC1", 1030, 28.61, 77.21, 425)]))
    path = rec.flush(now=1796150000.0 - 19800 + 23 * 3600)      # 23:00 UTC is already the next day in India
    tab = pq.read_table(path)
    assert tab.column_names == ["vehicle_id", "ts", "lat", "lng", "route_id"]
    assert tab.num_rows == 2 and tab["ts"].to_pylist() == [1000, 1030]
    assert path.parent.name.startswith("fixes_20") and path.name.startswith("part-")
    assert rec.flush() is None                                    # nothing is written twice
