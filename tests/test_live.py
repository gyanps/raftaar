"""Live multipliers: slower-than-usual runs must slow the estimate, and no data must change nothing."""
import numpy as np

from raftaar.live.feed import Breaker
from raftaar.live.state import factors_from_runs

WEIGHTS = np.array([[0.94, 0.63], [0.92, 0.54], [0.87, 0.46], [0.84, 0.40], [0.80, 0.34]])


def test_no_live_data_leaves_every_stretch_alone():
    f, city = factors_from_runs(np.empty(0, dtype=np.int64), np.empty(0), 10, WEIGHTS)
    assert city == 0.0
    assert np.all(f == 1.0)


def test_a_slow_city_slows_every_stretch_and_fades_with_look_ahead():
    seg = np.array([0, 0, 1, 1, 2, 2])
    rho = np.full(6, np.log(1.2))                         # everything seen is 20% slower than usual
    f, city = factors_from_runs(seg, rho, 5, WEIGHTS)
    assert city > 0
    assert np.all(f > 1.0)                                # including stretches 3 and 4, which nobody drove
    assert f[0, 3] > f[4, 3] > 1.0                        # further ahead, less of it remains
    assert f[0, 0] == np.float32(np.exp(0.94 * np.log(1.2)))


def test_one_jammed_stretch_is_slowed_more_than_the_rest():
    seg = np.array([0] * 8 + [1] * 8)
    rho = np.array([np.log(2.0)] * 8 + [0.0] * 8)
    f, _ = factors_from_runs(seg, rho, 3, WEIGHTS)
    assert f[0, 0] > f[0, 2] > f[0, 1]                    # jammed > never seen (city average) > seen running normally


def test_breaker_opens_after_three_quick_failures_and_closes_later():
    b = Breaker()
    for t in (0, 10, 20):
        assert b.allow(t)
        b.fail(t)
    assert not b.allow(30)
    assert b.allow(20 + 601)


def test_a_bus_on_its_way_to_a_stop_is_listed_with_a_time_and_one_past_it_is_not():
    import pytest

    from raftaar.config import ART

    if not (ART / "model" / "runs.npz").exists() or not (ART / "model" / "live_weights.npy").exists():
        pytest.skip("run 'make all' or 'make demo' first")
    from raftaar.calendar import epoch_ist
    from raftaar.live.state import LiveState
    from raftaar.model.traveltime import TravelTimeModel
    from raftaar.store import Network

    net = Network()
    state = LiveState(net, TravelTimeModel.load(net), np.load(ART / "model" / "live_weights.npy"), np.load(ART / "model" / "live_centre.npy"))
    now = epoch_ist(2026, 12, 2, 10, 0)
    p = next(int(q) for q in np.flatnonzero(net.pat_monotone) if net.ps_off[q + 1] - net.ps_off[q] >= 12
             and len(set(net.ps_stop[net.ps_off[q]:net.ps_off[q + 1]].tolist())) == net.ps_off[q + 1] - net.ps_off[q])
    lo = int(net.ps_off[p])
    just_past_stop_2 = float(net.ps_chain[lo + 2] + net.ps_za[lo + 2] + 5.0)
    state.on_trip["BUS1"] = (p, just_past_stop_2)
    state.last["BUS1"] = (int(now), 28.6, 77.2, int(net.pat_route[p]))
    near, far = int(net.ps_stop[lo + 6]), int(net.ps_stop[lo + 9])
    a = [b for b in state.next_buses([near], now) if b["bus"] == "BUS1"]
    b = [b for b in state.next_buses([far], now) if b["bus"] == "BUS1"]
    assert len(a) == 1 and a[0]["stops_away"] == 4 and a[0]["route"] == net.pat_name[p]
    assert 0 < a[0]["minutes"] < b[0]["minutes"]                       # further along the route takes longer
    assert not [x for x in state.next_buses([int(net.ps_stop[lo + 1])], now) if x["bus"] == "BUS1"]   # already behind the bus
    state.last["BUS1"] = (int(now) - 120, 28.6, 77.2, int(net.pat_route[p]))
    older = [x for x in state.next_buses([near], now) if x["bus"] == "BUS1"][0]
    assert older["minutes"] == pytest.approx(max(0.0, a[0]["minutes"] - 2.0), abs=0.11)   # a two-minute-old position: two minutes closer
