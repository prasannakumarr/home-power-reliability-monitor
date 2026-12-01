"""Outage detection state machine (pure logic, no I/O).

States
    UNKNOWN           no usable evidence yet (startup, after a monitoring gap)
    ONLINE            plug is answering
    SUSPECTED_OUTAGE  >= failure_threshold consecutive failed checks
    RECOVERING        plug answered again, waiting for recovery_threshold successes

"Failure" here means the plug did not answer at all.  An authentication or
protocol error still proves the plug is powered, so it counts as *reachable*.

Each event keeps the raw evidence boundaries (last success before / first
failure, last failure / first success after) so timing uncertainty can be
inspected later.  Start/end are midpoint estimates between those bounds.
"""
from __future__ import annotations

from dataclasses import dataclass, field

UNKNOWN = "UNKNOWN"
ONLINE = "ONLINE"
SUSPECTED_OUTAGE = "SUSPECTED_OUTAGE"
RECOVERING = "RECOVERING"

POWER = "suspected_power_outage"
NETWORK = "network_issue"


@dataclass
class DetectorSettings:
    failure_threshold: int = 3
    recovery_threshold: int = 2
    device_boot_delay_s: float = 0.0
    min_confident_outage_s: float = 60.0


@dataclass
class StepResult:
    state: str
    event: dict | None = None      # event to persist (new or updated), if any
    closed: bool = False           # True when ``event`` was just closed


@dataclass
class OutageDetector:
    settings: DetectorSettings = field(default_factory=DetectorSettings)
    device_id: str | None = None
    state: str = UNKNOWN
    consec_fail: int = 0
    consec_ok: int = 0
    last_ok_ts: float | None = None
    streak_first_fail: float | None = None
    streak_gw_checks: int = 0
    streak_gw_failures: int = 0
    event: dict | None = None

    # ------------------------------------------------------------ persistence
    def snapshot(self) -> dict:
        return {
            "state": self.state,
            "consec_fail": self.consec_fail,
            "consec_ok": self.consec_ok,
            "last_ok_ts": self.last_ok_ts,
            "streak_first_fail": self.streak_first_fail,
            "streak_gw_checks": self.streak_gw_checks,
            "streak_gw_failures": self.streak_gw_failures,
            "event_id": self.event.get("id") if self.event else None,
        }

    def restore(self, snap: dict, open_event: dict | None) -> None:
        self.state = snap.get("state", UNKNOWN)
        self.consec_fail = snap.get("consec_fail", 0)
        self.consec_ok = snap.get("consec_ok", 0)
        self.last_ok_ts = snap.get("last_ok_ts")
        self.streak_first_fail = snap.get("streak_first_fail")
        self.streak_gw_checks = snap.get("streak_gw_checks", 0)
        self.streak_gw_failures = snap.get("streak_gw_failures", 0)
        self.event = open_event
        if self.state in (SUSPECTED_OUTAGE, RECOVERING) and open_event is None:
            self.reset()  # inconsistent snapshot: be conservative

    def reset(self) -> None:
        """Forget all evidence (used after a monitoring gap)."""
        self.state = UNKNOWN
        self.consec_fail = self.consec_ok = 0
        self.last_ok_ts = None
        self.streak_first_fail = None
        self.streak_gw_checks = self.streak_gw_failures = 0
        self.event = None

    # ------------------------------------------------------------ main step
    def observe(self, ts: float, reachable: bool, gateway_ok: bool | None = None) -> StepResult:
        if reachable:
            return self._on_success(ts)
        return self._on_failure(ts, gateway_ok)

    def _on_failure(self, ts: float, gateway_ok: bool | None) -> StepResult:
        s = self.settings
        self.consec_ok = 0
        self.consec_fail += 1

        if self.state in (ONLINE, UNKNOWN):
            if self.consec_fail == 1:
                self.streak_first_fail = ts
                self.streak_gw_checks = self.streak_gw_failures = 0
            self._count_gw(gateway_ok, None)
            if self.consec_fail >= s.failure_threshold:
                self.event = {
                    "device_id": self.device_id,
                    "status": "open",
                    "last_ok_utc": self.last_ok_ts,
                    "first_fail_utc": self.streak_first_fail,
                    "detected_utc": ts,
                    "last_fail_utc": ts,
                    "first_ok_utc": None,
                    "recovered_utc": None,
                    "fail_count": self.consec_fail,
                    "gateway_checks": self.streak_gw_checks,
                    "gateway_failures": self.streak_gw_failures,
                    "flaps": 0,
                    "monitor_gap": 0,
                }
                self.state = SUSPECTED_OUTAGE
                self._estimate(self.event)
                return StepResult(self.state, self.event)
            return StepResult(self.state)

        ev = self.event
        assert ev is not None
        if self.state == RECOVERING:
            ev["flaps"] = ev.get("flaps", 0) + 1
            ev["first_ok_utc"] = None
            self.state = SUSPECTED_OUTAGE
        ev["last_fail_utc"] = ts
        ev["fail_count"] = ev.get("fail_count", 0) + 1
        self._count_gw(gateway_ok, ev)
        self._estimate(ev)
        return StepResult(self.state, ev)

    def _on_success(self, ts: float) -> StepResult:
        s = self.settings
        self.consec_fail = 0
        self.consec_ok += 1

        if self.state in (ONLINE, UNKNOWN):
            # Any sub-threshold failure streak was a blip; raw observations keep it.
            self.state = ONLINE
            self.last_ok_ts = ts
            self.streak_first_fail = None
            return StepResult(self.state)

        ev = self.event
        assert ev is not None
        if self.state == SUSPECTED_OUTAGE:
            ev["first_ok_utc"] = ts
            self.state = RECOVERING
            self.consec_ok = 1

        if self.consec_ok >= s.recovery_threshold:
            ev["recovered_utc"] = ts
            ev["status"] = "closed"
            self._estimate(ev)
            self.state = ONLINE
            self.last_ok_ts = ts
            self.event = None
            self.streak_first_fail = None
            return StepResult(self.state, ev, closed=True)
        return StepResult(self.state, ev)

    # ------------------------------------------------------------ helpers
    def _count_gw(self, gateway_ok: bool | None, ev: dict | None) -> None:
        if gateway_ok is None:
            return
        if ev is None:
            self.streak_gw_checks += 1
            self.streak_gw_failures += 0 if gateway_ok else 1
        else:
            ev["gateway_checks"] = ev.get("gateway_checks", 0) + 1
            ev["gateway_failures"] = ev.get("gateway_failures", 0) + (0 if gateway_ok else 1)

    def _estimate(self, ev: dict) -> None:
        estimate_event(ev, self.settings)


def estimate_event(ev: dict, s: DetectorSettings) -> dict:
    """Fill start/end/duration/uncertainty/classification from evidence fields."""
    reasons: list[str] = []
    last_ok, first_fail = ev.get("last_ok_utc"), ev.get("first_fail_utc")
    if last_ok is not None and first_fail is not None:
        ev["start_utc"] = (last_ok + first_fail) / 2
        ev["start_uncertainty_s"] = (first_fail - last_ok) / 2
    else:
        ev["start_utc"] = first_fail
        ev["start_uncertainty_s"] = None
        reasons.append("start unknown: no successful check before the failures")

    last_fail, first_ok = ev.get("last_fail_utc"), ev.get("first_ok_utc")
    if ev.get("status") == "closed" and first_ok is not None:
        end = (last_fail + first_ok) / 2 - s.device_boot_delay_s
        ev["end_utc"] = max(end, ev["start_utc"])
        ev["end_uncertainty_s"] = (first_ok - last_fail) / 2
    elif ev.get("status") == "incomplete":
        # Monitoring stopped mid-event: only a lower bound is known.
        ev["end_utc"] = last_fail
        ev["end_uncertainty_s"] = None
        reasons.append("end unknown: monitoring was interrupted during the event")
    else:
        ev["end_utc"] = None
        ev["end_uncertainty_s"] = None
    ev["duration_s"] = (ev["end_utc"] - ev["start_utc"]) if ev["end_utc"] is not None else None

    checks, gw_fail = ev.get("gateway_checks", 0) or 0, ev.get("gateway_failures", 0) or 0
    if checks and gw_fail / checks >= 0.5:
        ev["classification"] = NETWORK
        ev["confidence"] = "low"
        reasons.append(f"router unreachable in {gw_fail}/{checks} checks: likely a network problem")
    else:
        ev["classification"] = POWER
        confidence = "high"
        if not checks:
            confidence = "medium"
            reasons.append("router reachability not checked")
        elif gw_fail:
            confidence = "medium"
            reasons.append(f"router unreachable in {gw_fail}/{checks} checks")
        else:
            reasons.append(f"router reachable in all {checks} checks while plug was silent")
        if ev.get("flaps"):
            confidence = "medium" if confidence == "high" else confidence
            reasons.append(f"plug flapped {ev['flaps']} time(s) during recovery")
        dur = ev.get("duration_s")
        if dur is not None and dur < s.min_confident_outage_s:
            confidence = "low"
            reasons.append(f"short event (<{s.min_confident_outage_s:.0f}s): could be a Wi-Fi/firmware blip")
        if ev.get("start_uncertainty_s") is None or ev.get("status") == "incomplete" or ev.get("monitor_gap"):
            confidence = "low"
        ev["confidence"] = confidence
    ev["evidence"] = {"reasons": reasons, "device_boot_delay_s": s.device_boot_delay_s}
    return ev
