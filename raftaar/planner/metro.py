"""Metro lines laid over the bus network, so one search can use both.

The bus planner works on flat arrays: stops, patterns (ordered stops), stretches with a time per metre,
buses per hour, walking links. A metro line fits the same arrays:

* each platform (station, line) is one more stop, numbered after the last bus stop;
* each metro pattern is one more pattern, numbered after the last bus pattern;
* each station-to-station hop is one more stretch, one "metre" long, whose time is the timetable's seconds,
  the same at every hour and never touched by live bus data;
* trains per hour take the place of buses per hour. Trains come evenly, so a rider waits half the gap
  (buses: 0.88 of it, measured). The search has one wait factor for everything, so train frequencies are
  stored scaled up by bus factor / 0.5, which makes that one factor give half the gap for trains;
* walking links join a platform to bus stops near the station (with time to get in or out of the station)
  and to the station's other platforms (the interchange walk).

Bus-only planning never sees any of this: it keeps using the bus arrays alone.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np

from ..calendar import N_BINS, N_DAYTYPES
from ..pipeline.metro import OUT

ENTRY_S = 240.0            # street to platform: stairs, security check, ticket gate
EXIT_S = 120.0             # platform to street
INTERCHANGE_S = 240.0      # platform to platform inside one station
STATION_LINK_M = 500.0     # bus stops this close to a station are linked to its platforms
NEARBY_STATION_M = 300.0   # two stations this close are one interchange on foot
EVEN_WAIT = 0.5            # share of the gap a rider waits when trains come evenly
BUS_ROUNDS = 3
METRO_ROUNDS = 4           # bus, metro, metro, bus


@dataclass
class View:
    """The arrays one search runs on: buses alone, or buses and metro together."""
    n_stops: int
    n_bus_stops: int
    n_bus_patterns: int
    rounds: int
    stop_x: np.ndarray
    stop_y: np.ndarray
    ps_off: np.ndarray
    ps_stop: np.ndarray
    ps_seg: np.ndarray
    ps_run_m: np.ndarray
    sp_off: np.ndarray
    sp_pat: np.ndarray
    sp_seq: np.ndarray
    freq: np.ndarray
    fp_off: np.ndarray
    fp_to: np.ndarray
    fp_s: np.ndarray
    run_est: np.ndarray
    dwell_est: np.ndarray
    access_extra: np.ndarray     # seconds added to a walk from the street to this stop
    egress_extra: np.ndarray     # seconds added to a walk from this stop to the street
    extra_segments: int = 0      # metro stretches: live multipliers are padded with ones for them

    def __post_init__(self):
        self.no_ban = np.zeros(len(self.ps_off) - 1, dtype=np.bool_)
        self._ones: dict[int, np.ndarray] = {}

    def pad(self, lf: np.ndarray) -> np.ndarray:
        """Live multipliers [band, bus stretch] -> [band, every stretch]: the metro is never slowed by road traffic."""
        if not self.extra_segments:
            return lf
        ones = self._ones.setdefault(lf.shape[0], np.ones((lf.shape[0], self.extra_segments), dtype=lf.dtype))
        return np.concatenate([lf, ones], axis=1)

    def link_seconds(self, a: int, b: int) -> float:
        q = np.flatnonzero(self.fp_to[self.fp_off[a]:self.fp_off[a + 1]] == b)
        return float(self.fp_s[self.fp_off[a] + q[0]]) if len(q) else float("nan")


class Metro:
    def __init__(self, path: Path = OUT):
        z = np.load(path)
        self.node_name = [str(x) for x in z["node_name"]]
        self.node_line = [str(x) for x in z["node_line"]]
        self.node_stop_id = [str(x) for x in z["node_stop_id"]]
        self.node_station = z["node_station"]
        self.node_lat, self.node_lng, self.node_x, self.node_y = z["node_lat"], z["node_lng"], z["node_x"], z["node_y"]
        self.node_dwell = z["node_dwell"]
        self.ps_off, self.ps_node, self.ps_run_s, self.ps_dist = z["ps_off"], z["ps_node"], z["ps_run_s"], z["ps_dist"]
        self.pat_line = [str(x) for x in z["pat_line"]]
        self.pat_towards = [str(x) for x in z["pat_towards"]]
        self.pat_colour = [str(x) for x in z["pat_colour"]]
        self.freq = z["freq"]
        self.sh_off, self.sh_lat, self.sh_lng, self.sh_d = z["sh_off"], z["sh_lat"], z["sh_lng"], z["sh_d"]
        self.n_nodes = len(self.node_name)
        self.n_patterns = len(self.pat_line)
        self.freq_scale = 1.0

    @classmethod
    def load(cls, path: Path = OUT) -> "Metro | None":
        return cls(path) if Path(path).exists() else None

    # ---- the combined arrays --------------------------------------------------------------------
    def view(self, bus: View, bus_alpha: float, walk_seconds, transfer_penalty_s: float) -> View:
        nb, npat = bus.n_bus_stops, bus.n_bus_patterns
        n_seg = bus.run_est.shape[0]
        rows = len(self.ps_node)
        seg = n_seg + np.arange(rows, dtype=np.int64)
        last = np.zeros(rows, dtype=bool)
        last[self.ps_off[1:] - 1] = True
        ps_seg = np.where(last, -1, seg)
        run_est = np.concatenate([bus.run_est, np.broadcast_to(self.ps_run_s.astype(np.float32)[:, None, None],
                                                               (rows, N_DAYTYPES, N_BINS))], axis=0)
        dwell_est = np.concatenate([bus.dwell_est, np.broadcast_to(self.node_dwell.astype(np.float32)[:, None, None],
                                                                   (self.n_nodes, N_DAYTYPES, N_BINS))], axis=0)
        self.freq_scale = float(bus_alpha / EVEN_WAIT)
        freq = np.concatenate([bus.freq, self.freq * np.float32(self.freq_scale)], axis=0)

        # platform -> (pattern, position) for every platform a rider can board at
        pairs = sorted((int(self.ps_node[r]), p, r - int(self.ps_off[p]))
                       for p in range(self.n_patterns) for r in range(int(self.ps_off[p]), int(self.ps_off[p + 1]) - 1))
        m_stop = np.array([s for s, _, _ in pairs], dtype=np.int64)
        m_off = np.searchsorted(m_stop, np.arange(self.n_nodes + 1))

        # walking links
        links: list[list[tuple[int, float]]] = [[] for _ in range(nb + self.n_nodes)]
        for i in range(nb):
            a, b = bus.fp_off[i], bus.fp_off[i + 1]
            links[i] = list(zip(bus.fp_to[a:b].tolist(), bus.fp_s[a:b].tolist()))
        for m in range(self.n_nodes):
            d = np.hypot(bus.stop_x[:nb] - self.node_x[m], bus.stop_y[:nb] - self.node_y[m])
            for i in np.flatnonzero(d <= STATION_LINK_M):
                w = float(walk_seconds(d[i]))
                links[int(i)].append((nb + m, w + ENTRY_S))
                links[nb + m].append((int(i), w + EXIT_S))
            dm = np.hypot(self.node_x - self.node_x[m], self.node_y - self.node_y[m])
            for o in np.flatnonzero(dm <= NEARBY_STATION_M):
                if o == m or self.node_line[o] == self.node_line[m]:
                    continue
                same = self.node_station[o] == self.node_station[m]
                links[nb + m].append((nb + int(o), INTERCHANGE_S + (0.0 if same else float(walk_seconds(dm[o])))))
        fp_off = np.r_[0, np.cumsum([len(l) for l in links])].astype(np.int64)
        fp_to = np.array([t for l in links for t, _ in l], dtype=np.int64)
        fp_s = np.array([s for l in links for _, s in l], dtype=np.float64)

        return View(
            n_stops=nb + self.n_nodes, n_bus_stops=nb, n_bus_patterns=npat, rounds=METRO_ROUNDS,
            stop_x=np.r_[bus.stop_x, self.node_x], stop_y=np.r_[bus.stop_y, self.node_y],
            ps_off=np.r_[bus.ps_off, bus.ps_off[-1] + self.ps_off[1:]].astype(np.int64),
            ps_stop=np.r_[bus.ps_stop, nb + self.ps_node].astype(np.int64),
            ps_seg=np.r_[bus.ps_seg, ps_seg].astype(np.int64),
            ps_run_m=np.r_[bus.ps_run_m, np.where(last, 0.0, 1.0)],
            sp_off=np.r_[bus.sp_off, bus.sp_off[-1] + m_off[1:]].astype(np.int64),
            sp_pat=np.r_[bus.sp_pat, npat + np.array([p for _, p, _ in pairs], dtype=np.int64)].astype(np.int64),
            sp_seq=np.r_[bus.sp_seq, np.array([q for _, _, q in pairs], dtype=np.int64)].astype(np.int64),
            freq=freq, fp_off=fp_off, fp_to=fp_to, fp_s=fp_s, run_est=run_est, dwell_est=dwell_est,
            access_extra=np.r_[bus.access_extra, np.full(self.n_nodes, ENTRY_S)],
            egress_extra=np.r_[bus.egress_extra, np.full(self.n_nodes, EXIT_S)],
            extra_segments=rows,
        )

    # ---- what a rider is told -------------------------------------------------------------------
    def stop_json(self, m: int) -> dict:
        return {"id": f"metro:{self.node_stop_id[m]}", "name": f"{self.node_name[m]} Metro Station", "line": self.node_line[m],
                "lat": round(float(self.node_lat[m]), 6), "lng": round(float(self.node_lng[m]), 6)}

    def leg_shape(self, p: int, a: int, b: int) -> list[tuple[float, float]]:
        lo = int(self.ps_off[p])
        nodes = self.ps_node[lo + a: lo + b + 1]
        i0, i1 = int(self.sh_off[p]), int(self.sh_off[p + 1])
        if i1 > i0:
            d0, d1 = self.ps_dist[lo + a], self.ps_dist[lo + b]
            inside = np.flatnonzero((self.sh_d[i0:i1] > d0) & (self.sh_d[i0:i1] < d1)) + i0
            mid = [(float(self.sh_lat[i]), float(self.sh_lng[i])) for i in inside]
            ends = [(float(self.node_lat[nodes[0]]), float(self.node_lng[nodes[0]])),
                    (float(self.node_lat[nodes[-1]]), float(self.node_lng[nodes[-1]]))]
            return [ends[0], *mid, ends[1]]
        return [(float(self.node_lat[n]), float(self.node_lng[n])) for n in nodes]

    def distance_km(self, p: int, a: int, b: int) -> float:
        lo = int(self.ps_off[p])
        nodes = self.ps_node[lo + a: lo + b + 1]
        return float(np.hypot(np.diff(self.node_x[nodes]), np.diff(self.node_y[nodes])).sum()) / 1000.0
