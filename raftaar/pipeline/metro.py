"""Delhi Metro static GTFS -> the few arrays the journey planner needs to offer metro rides.

    uv run python -m raftaar.pipeline.metro          # reads data/metro_gtfs/*.txt, writes artifacts/metro.npz

The metro runs to its timetable, so nothing is learned here: the timetable is read as it is.

* A *line* is the colour in the route's name ("PINK_Shiv Vihar to Majlis Park" -> Pink Line).
* A *pattern* is one ordered list of stations on a line (each direction, and each short-turn, is its own).
* Ride time between two stations and the stop at each station are the median over that pattern's trips.
* Trains per hour, by day type and hour, are counted at the pattern's middle station.
* A *platform* is one (station, line). A station with two lines has two platforms, so changing lines there
  costs the walk between them (see planner/metro.py), not nothing.
"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path

import duckdb
import numpy as np

from ..calendar import N_DAYTYPES
from ..config import ART, DATA
from ..geo.planar import to_xy

METRO_GTFS_DIR = DATA / "metro_gtfs"
OUT = ART / "metro.npz"
MIN_TRAINS_PER_DAY = 4.0     # fewer than this on every kind of day: a depot run, not a service

LINES = {
    "RED": ("Red Line", "#d32f2f"), "YELLOW": ("Yellow Line", "#f9a825"), "BLUE": ("Blue Line", "#1565c0"),
    "GREEN": ("Green Line", "#2e7d32"), "VIOLET": ("Violet Line", "#6a1b9a"), "PINK": ("Pink Line", "#d81b60"),
    "MAGENTA": ("Magenta Line", "#ad1457"), "GRAY": ("Grey Line", "#757575"), "GREY": ("Grey Line", "#757575"),
    "ORANGE": ("Airport Express", "#ef6c00"), "AIRPORT": ("Airport Express", "#ef6c00"),
    "AQUA": ("Aqua Line", "#00838f"), "RAPID": ("Rapid Metro", "#0277bd"),
}
SHORT = {"R": "RED", "Y": "YELLOW", "B": "BLUE", "G": "GREEN", "V": "VIOLET", "P": "PINK", "M": "MAGENTA", "O": "ORANGE", "A": "AQUA"}


def line_of(long_name: str, short_name: str) -> tuple[str, str]:
    """(line name, colour) from a route's names."""
    head = (long_name or "").split("_")[0].strip().upper() if "_" in (long_name or "") else ""
    if head not in LINES:
        first = (short_name or "").split("_")[0].strip().upper()
        head = first if first in LINES else SHORT.get(first, head or first)
    if head in LINES:
        return LINES[head]
    return (f"{head.title()} Line" if head else "Metro"), "#455a64"


def _find(folder: Path, name: str) -> Path | None:
    hits = [p for p in folder.rglob(name) if "__MACOSX" not in p.parts]
    return hits[0] if hits else None


def _table(con, path: Path, columns: str) -> dict:
    return con.execute(f"SELECT {columns} FROM read_csv('{path}', header = true, all_varchar = true)").fetchnumpy()


def _secs(col: str) -> str:
    return (f"(CAST(split_part({col}, ':', 1) AS INTEGER) * 3600 + CAST(split_part({col}, ':', 2) AS INTEGER) * 60"
            f" + CAST(split_part({col}, ':', 3) AS INTEGER))")


def service_daytypes(con, folder: Path) -> dict[str, np.ndarray]:
    """service_id -> share of each day type's days it runs on (weekdays: out of five)."""
    out: dict[str, np.ndarray] = {}
    cal = _find(folder, "calendar.txt")
    if cal:
        c = _table(con, cal, "service_id, monday, tuesday, wednesday, thursday, friday, saturday, sunday")
        for i, sid in enumerate(c["service_id"]):
            wk = sum(int(c[d][i]) for d in ("monday", "tuesday", "wednesday", "thursday", "friday"))
            out[str(sid)] = np.array([wk / 5.0, float(int(c["saturday"][i])), float(int(c["sunday"][i]))])
    return out


def guess_daytypes(service_id: str) -> np.ndarray:
    s = service_id.lower()
    if "sat" in s:
        return np.array([0.0, 1.0, 0.0])
    if "sun" in s or "holiday" in s:
        return np.array([0.0, 0.0, 1.0])
    return np.array([1.0, 0.0, 0.0])


def build(folder: Path = METRO_GTFS_DIR, out: Path = OUT) -> dict:
    need = {n: _find(folder, n) for n in ("stops.txt", "routes.txt", "trips.txt", "stop_times.txt")}
    missing = [n for n, p in need.items() if p is None]
    if missing:
        raise SystemExit(f"Metro GTFS not found in {folder} (missing {', '.join(missing)}). "
                         "Download 'Delhi Metro: Static Data' from the Transport Stack portal and unzip it there.")
    con = duckdb.connect()
    s = _table(con, need["stops.txt"], "stop_id, stop_name, stop_lat, stop_lon")
    stop_name = {str(i): re.sub(r"\s+", " ", str(n)).strip() for i, n in zip(s["stop_id"], s["stop_name"])}
    stop_ll = {str(i): (float(a), float(b)) for i, a, b in zip(s["stop_id"], s["stop_lat"], s["stop_lon"])}
    r = _table(con, need["routes.txt"], "route_id, route_short_name, route_long_name")
    route_line = {str(i): line_of(str(ln or ""), str(sn or "")) for i, sn, ln in zip(r["route_id"], r["route_short_name"], r["route_long_name"])}
    t = _table(con, need["trips.txt"], "trip_id, route_id, service_id, shape_id")
    trip = {str(i): (str(ro), str(se), str(sh or "")) for i, ro, se, sh in zip(t["trip_id"], t["route_id"], t["service_id"], t["shape_id"])}
    days = service_daytypes(con, folder)

    st = con.execute(f"""
        SELECT trip_id, stop_id, CAST(stop_sequence AS INTEGER) AS seq, {_secs('arrival_time')} AS arr, {_secs('departure_time')} AS dep,
               TRY_CAST(shape_dist_traveled AS DOUBLE) AS dist
        FROM read_csv('{need["stop_times.txt"]}', header = true, all_varchar = true)
        WHERE arrival_time IS NOT NULL AND departure_time IS NOT NULL
        ORDER BY trip_id, seq""").fetchnumpy()
    tid = st["trip_id"]
    bounds = np.r_[0, np.flatnonzero(tid[1:] != tid[:-1]) + 1, len(tid)]
    dist = np.ma.filled(st["dist"], np.nan) if np.ma.isMaskedArray(st["dist"]) else st["dist"]

    pats: dict[tuple, dict] = {}
    for a, b in zip(bounds[:-1], bounds[1:]):
        info = trip.get(str(tid[a]))
        if info is None or b - a < 2:
            continue
        route, service, shape = info
        line = route_line.get(route, ("Metro", "#455a64"))
        stops = tuple(str(x) for x in st["stop_id"][a:b])
        if any(x not in stop_ll for x in stops) or len(set(stops)) != len(stops):
            continue
        p = pats.setdefault((line[0], stops), {"line": line, "runs": [], "dwells": [], "mid": [], "shapes": Counter(), "dist": []})
        arr, dep = st["arr"][a:b].astype(np.float64), st["dep"][a:b].astype(np.float64)
        p["runs"].append(arr[1:] - dep[:-1])
        p["dwells"].append(dep - arr)
        p["mid"].append((service, float(dep[(b - a) // 2])))
        p["shapes"][shape] += 1
        p["dist"].append(dist[a:b])

    # trains per hour and the timetable's own times, pattern by pattern
    keep = []
    for key, p in pats.items():
        f = np.zeros((N_DAYTYPES, 24))
        for service, when in p["mid"]:
            f[:, int(when % 86400 // 3600)] += days.get(service, guess_daytypes(service))
        if f.sum(axis=1).max() < MIN_TRAINS_PER_DAY:
            continue
        p["freq"] = f
        p["run"] = np.maximum(np.median(np.vstack(p["runs"]), axis=0), 20.0)
        p["dwell"] = np.clip(np.median(np.vstack(p["dwells"]), axis=0), 0.0, 600.0)
        keep.append(key)
    keep.sort(key=lambda k: (k[0], -pats[k]["freq"][0].sum()))
    if not keep:
        raise SystemExit("The metro GTFS has no pattern with regular service.")

    # platforms: one per (station, line)
    node_of: dict[tuple[str, str], int] = {}
    for line, stops in keep:
        for sid in stops:
            node_of.setdefault((sid, line), len(node_of))
    station_ids = sorted({sid for sid, _ in node_of})
    station_idx = {sid: i for i, sid in enumerate(station_ids)}
    n_nodes = len(node_of)
    node_station = np.zeros(n_nodes, dtype=np.int32)
    node_lat, node_lng = np.zeros(n_nodes), np.zeros(n_nodes)
    node_name, node_line, node_sid = [""] * n_nodes, [""] * n_nodes, [""] * n_nodes
    for (sid, line), i in node_of.items():
        node_station[i] = station_idx[sid]
        node_lat[i], node_lng[i] = stop_ll[sid]
        node_name[i], node_line[i], node_sid[i] = stop_name[sid], line, sid
    node_x, node_y = to_xy(node_lat, node_lng)

    # shapes, where the feed has them with distances that line up with the stop times
    shapes: dict[str, tuple] = {}
    sh_file = _find(folder, "shapes.txt")
    if sh_file:
        sh = con.execute(f"""SELECT shape_id, CAST(shape_pt_lat AS DOUBLE) AS lat, CAST(shape_pt_lon AS DOUBLE) AS lng,
                                    TRY_CAST(shape_dist_traveled AS DOUBLE) AS d
                             FROM read_csv('{sh_file}', header = true, all_varchar = true)
                             ORDER BY shape_id, CAST(shape_pt_sequence AS INTEGER)""").fetchnumpy()
        sid = sh["shape_id"]
        d = np.ma.filled(sh["d"], np.nan) if np.ma.isMaskedArray(sh["d"]) else sh["d"]
        cut = np.r_[0, np.flatnonzero(sid[1:] != sid[:-1]) + 1, len(sid)]
        for a, b in zip(cut[:-1], cut[1:]):
            if not np.isnan(d[a:b]).any():
                shapes[str(sid[a])] = (sh["lat"][a:b], sh["lng"][a:b], d[a:b])

    ps_off, ps_node, ps_run, ps_dist = [0], [], [], []
    pat_line, pat_towards, pat_colour, freq = [], [], [], []
    sh_off, sh_lat, sh_lng, sh_d = [0], [], [], []
    dwell_by_node: dict[int, list[float]] = defaultdict(list)
    for line, stops in keep:
        p = pats[(line, stops)]
        nodes = [node_of[(sid, line)] for sid in stops]
        ps_node += nodes
        ps_run += p["run"].tolist() + [0.0]
        for n, dw in zip(nodes, p["dwell"]):
            dwell_by_node[n].append(float(dw))
        pat_line.append(line)
        pat_colour.append(p["line"][1])
        pat_towards.append(stop_name[stops[-1]])
        freq.append(p["freq"])
        stop_d = np.nanmedian(np.vstack(p["dist"]), axis=0) if not np.isnan(np.vstack(p["dist"])).all(axis=0).any() else None
        shape = shapes.get(p["shapes"].most_common(1)[0][0])
        if shape is not None and stop_d is not None and np.all(np.diff(stop_d) > 0):
            sh_lat += shape[0].tolist()
            sh_lng += shape[1].tolist()
            sh_d += shape[2].tolist()
            ps_dist += stop_d.tolist()
        else:
            ps_dist += [np.nan] * len(stops)
        sh_off.append(len(sh_lat))
        ps_off.append(len(ps_node))

    node_dwell = np.array([float(np.median(dwell_by_node[i])) if dwell_by_node[i] else 20.0 for i in range(n_nodes)])
    freq = np.array(freq, dtype=np.float32)
    out.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        out, node_name=np.array(node_name), node_line=np.array(node_line), node_stop_id=np.array(node_sid),
        node_station=node_station, node_lat=node_lat, node_lng=node_lng, node_x=node_x, node_y=node_y, node_dwell=node_dwell,
        ps_off=np.array(ps_off, dtype=np.int64), ps_node=np.array(ps_node, dtype=np.int64), ps_run_s=np.array(ps_run),
        ps_dist=np.array(ps_dist), pat_line=np.array(pat_line), pat_towards=np.array(pat_towards), pat_colour=np.array(pat_colour),
        freq=freq, sh_off=np.array(sh_off, dtype=np.int64), sh_lat=np.array(sh_lat), sh_lng=np.array(sh_lng), sh_d=np.array(sh_d))
    lines = sorted(set(pat_line))
    summary = {
        "stations": len(station_ids), "platforms": n_nodes, "lines": lines, "patterns": len(keep),
        "patterns_with_track_shape": int(sum(1 for i in range(len(keep)) if sh_off[i + 1] > sh_off[i])),
        "weekday_trains_per_day": round(float(freq[:, 0, :].sum())),
        "weekday_peak_trains_per_hour_by_line": {
            ln: round(float(max(freq[i, 0, 8:11].mean() for i in range(len(keep)) if pat_line[i] == ln)), 1) for ln in lines},
    }
    (out.parent / "metro_summary.json").write_text(json.dumps(summary, indent=2))
    return summary


if __name__ == "__main__":
    print(json.dumps(build(), indent=2))
