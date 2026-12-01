from outage_detector import (NETWORK, ONLINE, POWER, RECOVERING, SUSPECTED_OUTAGE, UNKNOWN,
                             DetectorSettings, OutageDetector)


def run(det, seq, t0=1000.0, step=10.0, gw=True):
    results = []
    for i, ok in enumerate(seq):
        results.append(det.observe(t0 + i * step, ok, None if ok else gw))
    return results


def test_short_blip_is_not_an_event():
    d = OutageDetector()
    res = run(d, [1, 0, 0, 1, 1])
    assert all(r.event is None for r in res)
    assert d.state == ONLINE


def test_outage_open_and_close_with_estimates():
    d = OutageDetector(DetectorSettings(failure_threshold=3, recovery_threshold=2))
    res = run(d, [1, 0, 0, 0, 0, 1, 1])  # t=1000 ok, 1010..1040 fail, 1050/1060 ok
    assert res[2].event is None and res[3].state == SUSPECTED_OUTAGE and res[3].event is not None
    assert res[5].state == RECOVERING
    last = res[6]
    assert last.closed and last.state == ONLINE
    ev = last.event
    assert ev["start_utc"] == 1005 and ev["start_uncertainty_s"] == 5
    assert ev["end_utc"] == 1045 and ev["end_uncertainty_s"] == 5
    assert ev["duration_s"] == 40
    assert ev["classification"] == POWER
    assert ev["confidence"] == "low"  # < 60 s
    assert ev["gateway_checks"] == 4 and ev["gateway_failures"] == 0


def test_long_outage_high_confidence_when_router_ok():
    d = OutageDetector()
    res = run(d, [1] + [0] * 30 + [1, 1])
    ev = res[-1].event
    assert ev["confidence"] == "high" and ev["classification"] == POWER


def test_router_down_means_network_issue():
    d = OutageDetector()
    res = run(d, [1] + [0] * 30 + [1, 1], gw=False)
    assert res[-1].event["classification"] == NETWORK


def test_no_router_check_is_medium():
    d = OutageDetector()
    res = run(d, [1] + [0] * 30 + [1, 1], gw=None)
    assert res[-1].event["confidence"] == "medium"


def test_flap_during_recovery_keeps_same_event():
    d = OutageDetector()
    res = run(d, [1, 0, 0, 0, 1, 0, 0, 1, 1])
    closed = [r for r in res if r.closed]
    assert len(closed) == 1
    assert closed[0].event["flaps"] == 1


def test_start_unknown_when_failing_from_startup():
    d = OutageDetector()
    res = run(d, [0, 0, 0, 1, 1])
    ev = res[-1].event
    assert ev["last_ok_utc"] is None and ev["start_uncertainty_s"] is None
    assert ev["confidence"] == "low"


def test_boot_delay_shifts_restoration():
    d = OutageDetector(DetectorSettings(device_boot_delay_s=20))
    res = run(d, [1] + [0] * 10 + [1, 1])
    ev = res[-1].event
    assert ev["end_utc"] == (1100 + 1110) / 2 - 20


def test_snapshot_roundtrip():
    d = OutageDetector()
    run(d, [1, 0, 0, 0])
    ev = dict(d.event, id=7)
    d.event = ev
    snap = d.snapshot()
    d2 = OutageDetector()
    d2.restore(snap, ev)
    assert d2.state == SUSPECTED_OUTAGE and d2.event["id"] == 7
    d3 = OutageDetector()
    d3.restore(snap, None)  # inconsistent -> conservative reset
    assert d3.state == UNKNOWN
