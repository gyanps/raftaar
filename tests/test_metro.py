"""Metro rides in the planner, on a made-up two-line metro laid over the real bus network.

The real DMRC timetable is not in the repository; these tests write a small GTFS feed of their own.
"""
import numpy as np
import pytest

from raftaar.config import ART

# Line "VIOLET": Kashmere Gate area south to Nehru Place area. Line "PINK": west to east, crossing it at station V3.
VIOLET = [("V1", "North Gate", 28.6675, 77.2282), ("V2", "Old Fort Road", 28.6400, 77.2330), ("V3", "Central Cross", 28.6100, 77.2380),
          ("V4", "South Park", 28.5800, 77.2440), ("V5", "Nehru Enclave Test", 28.5490, 77.2530)]
PINK = [("P1", "West End", 28.6100, 77.1600), ("P2", "Mid West", 28.6100, 77.2000), ("V3", "Central Cross", 28.6100, 77.2380),
        ("P4", "East End", 28.6100, 77.2900)]


def hms(s: int) -> str:
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def write_feed(folder, headway_s=240, run_s=150, dwell_s=30):
    folder.mkdir(parents=True, exist_ok=True)
    stops = {sid: (name, lat, lng) for sid, name, lat, lng in VIOLET + PINK}
    (folder / "stops.txt").write_text("stop_id,stop_code,stop_name,stop_desc,stop_lat,stop_lon\n"
                                      + "".join(f"{s},,{n},,{la},{lo}\n" for s, (n, la, lo) in stops.items()))
    (folder / "routes.txt").write_text("route_id,agency_id,route_short_name,route_long_name,route_type\n"
                                       "1,,V_NS,VIOLET_North Gate to Nehru Enclave Test,1\n2,,V_SN,VIOLET_Nehru Enclave Test to North Gate,1\n"
                                       "3,,P_WE,PINK_West End to East End,1\n4,,P_EW,PINK_East End to West End,1\n")
    (folder / "calendar.txt").write_text("service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
                                         "weekday,1,1,1,1,1,0,0,20190101,20301231\nsaturday,0,0,0,0,0,1,0,20190101,20301231\n"
                                         "sunday,0,0,0,0,0,0,1,20190101,20301231\n")
    trips, times = ["route_id,service_id,trip_id,shape_id\n"], ["trip_id,arrival_time,departure_time,stop_id,stop_sequence,shape_dist_traveled\n"]
    n = 0
    for route, seq in (("1", VIOLET), ("2", VIOLET[::-1]), ("3", PINK), ("4", PINK[::-1])):
        for service, gap in (("weekday", headway_s), ("saturday", headway_s * 2), ("sunday", headway_s * 3)):
            for start in range(6 * 3600, 23 * 3600, gap):
                trips.append(f"{route},{service},{n},\n")
                t = start
                for k, (sid, *_rest) in enumerate(seq):
                    times.append(f"{n},{hms(t)},{hms(t + dwell_s)},{sid},{k},\n")
                    t += dwell_s + run_s
                n += 1
    (folder / "trips.txt").write_text("".join(trips))
    (folder / "stop_times.txt").write_text("".join(times))


@pytest.fixture(scope="module")
def metro(tmp_path_factory):
    from raftaar.pipeline import metro as build
    from raftaar.planner.metro import Metro

    root = tmp_path_factory.mktemp("metro")
    write_feed(root / "gtfs")
    summary = build.build(root / "gtfs", root / "metro.npz")
    return Metro(root / "metro.npz"), summary


def test_the_timetable_becomes_lines_platforms_and_trains_per_hour(metro):
    m, summary = metro
    assert summary["lines"] == ["Pink Line", "Violet Line"]
    assert summary["stations"] == 8 and summary["platforms"] == 9            # the crossing station has a platform on each line
    assert m.n_patterns == 4
    assert np.allclose(m.freq[:, 0, 8], 15.0) and np.allclose(m.freq[:, 2, 8], 5.0)        # every 4 and every 12 minutes
    assert np.all((m.freq[:, 1, 8] >= 7) & (m.freq[:, 1, 8] <= 8))                         # every 8 minutes
    assert np.all(m.freq[:, :, 2] == 0)                                       # no trains at two in the morning
    lo = int(m.ps_off[0])
    assert m.ps_run_s[lo] == 150.0 and m.node_dwell[m.ps_node[lo]] == 30.0


needs_network = pytest.mark.skipif(not (ART / "planner.npz").exists() or not (ART / "model" / "runs.npz").exists(),
                                   reason="run 'make all' or 'make demo' first")


@pytest.fixture(scope="module")
def planners(metro):
    from raftaar.model.traveltime import TravelTimeModel
    from raftaar.planner.journeys import Planner
    from raftaar.store import Network

    net = Network()
    model = TravelTimeModel.load(net)
    return Planner(net, model, metro=None), Planner(net, model, metro=metro[0])


@needs_network
def test_buses_alone_give_the_same_answer_with_or_without_the_metro_loaded(planners):
    from raftaar.calendar import epoch_ist

    plain, both = planners
    rng = np.random.default_rng(11)
    net = plain.net
    for _ in range(25):
        a, b = rng.integers(0, len(net.stop_lat), 2)
        when = epoch_ist(2026, 11, 17, int(rng.integers(6, 22)), 15)
        x = plain.plan((net.stop_lat[a], net.stop_lng[a]), (net.stop_lat[b], net.stop_lng[b]), when)
        y = both.plan((net.stop_lat[a], net.stop_lng[a]), (net.stop_lat[b], net.stop_lng[b]), when)
        x.pop("took_ms"), y.pop("took_ms")
        assert x == y and y["modes"] == "bus"


@needs_network
def test_a_fast_metro_line_is_taken_and_its_times_are_the_timetables(planners):
    from raftaar.calendar import epoch_ist
    from raftaar.planner.metro import ENTRY_S, EXIT_S

    _, both = planners
    when = epoch_ist(2026, 11, 17, 18, 30)
    kg, npl = (28.6675, 77.2282), (28.5490, 77.2530)                          # on top of the first and last Violet stations
    bus = both.plan(kg, npl, when)["options"][0]
    res = both.plan(kg, npl, when, metro=True)
    best = res["options"][0]
    assert res["modes"] == "bus+metro"
    assert best["duration_min"] < bus["duration_min"] and best["metro_rides"] == 1
    ride = next(l for l in best["legs"] if l["mode"] == "metro")
    assert ride["lines"][0]["route"] == "Violet Line" and ride["lines"][0]["trains_per_hour"] == 15.0
    assert ride["stops"] == 4
    assert ride["ride_min"] == pytest.approx((4 * 150 + 3 * 30) / 60, abs=0.11)   # four runs, three stops in between
    assert ride["wait_min"] == pytest.approx(2.0, abs=0.11)                    # half of a four-minute gap
    assert best["legs"][0]["minutes"] == pytest.approx(ENTRY_S / 60, abs=0.2)  # getting into the station
    assert best["legs"][-1]["minutes"] == pytest.approx(EXIT_S / 60, abs=0.2)
    assert best["walk_min"] + best["wait_min"] + best["ride_min"] == pytest.approx(best["duration_min"], abs=0.6)
    assert best["traffic_delay_min"] == 0.0


@needs_network
def test_changing_lines_costs_the_interchange_walk(planners):
    from raftaar.calendar import epoch_ist
    from raftaar.planner.metro import INTERCHANGE_S

    _, both = planners
    res = both.plan((28.6100, 77.1600), (28.5490, 77.2530), epoch_ist(2026, 11, 17, 10, 0), metro=True)   # West End -> Nehru Enclave Test
    two = next(o for o in res["options"] if o["metro_rides"] == 2)
    rides = [l for l in two["legs"] if l["mode"] == "metro"]
    assert [r["lines"][0]["route"] for r in rides] == ["Pink Line", "Violet Line"]
    change = next(l for l in two["legs"][1:-1] if l["mode"] == "walk")
    assert change["minutes"] == pytest.approx(INTERCHANGE_S / 60, abs=0.11)
    assert change["from"]["name"] == change["to"]["name"] == "Central Cross Metro Station"


@needs_network
def test_metro_journeys_never_crash_and_add_up(planners):
    from raftaar.calendar import epoch_ist

    _, both = planners
    net = both.net
    rng = np.random.default_rng(5)
    used = 0
    for _ in range(40):
        a, b = rng.integers(0, len(net.stop_lat), 2)
        res = both.plan((net.stop_lat[a], net.stop_lng[a]), (net.stop_lat[b], net.stop_lng[b]),
                        epoch_ist(2026, 11, 17, int(rng.integers(5, 23)), int(rng.integers(0, 60))), metro=True)
        for o in res["options"]:
            used += o.get("metro_rides", 0) > 0
            assert o["walk_min"] + o["wait_min"] + o["ride_min"] == pytest.approx(o["duration_min"], abs=0.6)
            assert o["range_min"][0] <= o["duration_min"] <= o["range_min"][1]
    assert used > 0
