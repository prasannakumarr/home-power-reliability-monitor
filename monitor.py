"""Background monitoring service.

Run:  .venv/bin/python monitor.py            (systemd: power-monitor.service)

Every ``poll_interval_s`` it probes the plug, stores a raw observation,
feeds the outage state machine and extends the "monitoring coverage"
segment.  It never switches the plug's relay.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import logging.handlers
import os
import signal
import socket
import time

import config as config_mod
import database as db
from outage_detector import UNKNOWN, DetectorSettings, OutageDetector, estimate_event
from probe import default_gateway, make_probe, ping

log = logging.getLogger("monitor")


class Monitor:
    def __init__(self, cfg: config_mod.Config, conn, probe=None, clock=time.time):
        self.cfg = cfg
        self.conn = conn
        self.clock = clock
        m = cfg.monitor
        self.settings = DetectorSettings(
            failure_threshold=m.failure_threshold,
            recovery_threshold=m.recovery_threshold,
            device_boot_delay_s=m.device_boot_delay_s,
            min_confident_outage_s=m.min_confident_outage_s,
        )
        self.detector = OutageDetector(self.settings)
        self.probe = probe or make_probe(
            cfg, lambda k, d=None: db.get_meta(conn, k, d), lambda k, v: db.set_meta(conn, k, v)
        )
        self.gateway = m.gateway or default_gateway()
        self.session_id: int | None = None
        self.last_valid_ts: float | None = None
        self.last_prune = 0.0

    # ------------------------------------------------------------ lifecycle
    def startup(self) -> None:
        now = self.clock()
        hb = db.last_heartbeat(self.conn)
        gap = (now - hb) if hb else None
        snap = db.get_meta(self.conn, "detector.snapshot")
        open_ev = db.get_open_event(self.conn)
        grace = self.cfg.monitor.max_observation_gap_s
        with db.transaction(self.conn):
            self.session_id = db.start_session(
                self.conn, now=now, pid=os.getpid(), hostname=socket.gethostname(),
                version=config_mod.APP_VERSION, backend=self.cfg.monitor.backend,
            )
            # Close sessions that died without a clean shutdown.
            self.conn.execute(
                "UPDATE monitor_sessions SET ended_utc=last_heartbeat_utc, end_reason='crash_or_power_loss'"
                " WHERE ended_utc IS NULL AND id<>?", (self.session_id,))
            if gap is not None and gap <= grace and snap:
                self.detector.restore(snap, open_ev)
                self.last_valid_ts = hb
                log.info("Resumed detector state %s after %.0fs restart", self.detector.state, gap)
            else:
                if open_ev:
                    self._mark_incomplete(open_ev)
                    log.warning("Event #%s closed as INCOMPLETE: monitor was down %.0fs",
                                open_ev["id"], gap or -1)
                self.detector.reset()
                if gap is not None:
                    log.info("Monitoring gap of %.0fs before this start (counted as UNKNOWN)", gap)
        log.info("Monitor session %s started (backend=%s, interval=%ss, gateway=%s)",
                 self.session_id, self.cfg.monitor.backend, self.cfg.monitor.poll_interval_s,
                 self.gateway or "n/a")

    def _mark_incomplete(self, ev: dict) -> None:
        ev["status"] = "incomplete"
        ev["monitor_gap"] = 1
        estimate_event(ev, self.settings)
        db.save_event(self.conn, ev)

    def shutdown(self, reason: str) -> None:
        if self.session_id is None:
            return
        with db.transaction(self.conn):
            db.end_session(self.conn, self.session_id, now=self.clock(), reason=reason)
            db.set_meta(self.conn, "detector.snapshot", self.detector.snapshot())
        log.info("Monitor session %s stopped (%s)", self.session_id, reason)

    # ------------------------------------------------------------ one poll
    async def step(self) -> dict:
        t_sent = self.clock()
        res = await self.probe.probe()
        ts = self.clock()
        if res.valid and not res.reachable:
            # A failed check proves the plug was silent when the request was SENT;
            # stamping it after the probe timeout would bias outage starts late.
            ts = t_sent
        gw_ok = None
        if res.valid and not res.reachable and self.cfg.monitor.check_gateway:
            if not self.gateway:
                # At boot (e.g. after a power cut) the monitor can start before the
                # default route exists; retry auto-detection instead of giving up.
                self.gateway = default_gateway()
                if self.gateway:
                    log.info("Gateway detected: %s", self.gateway)
            if self.gateway:
                gw_ok = await ping(self.gateway)

        prev_state = self.detector.state
        if res.device_id and self.detector.device_id is None:
            self.detector.device_id = res.device_id
        with db.transaction(self.conn):
            if res.valid:
                if self.last_valid_ts is not None and ts - self.last_valid_ts > self.cfg.monitor.max_observation_gap_s:
                    log.warning("Observation gap of %.0fs: treating as monitoring downtime",
                                ts - self.last_valid_ts)
                    if self.detector.event:
                        self._mark_incomplete(self.detector.event)
                    self.detector.reset()
                result = self.detector.observe(ts, res.reachable, gw_ok)
                if result.event is not None:
                    result.event["id"] = db.save_event(self.conn, result.event)
                    if result.closed:
                        ev = result.event
                        log.warning("Outage event #%s closed: %s, %.0fs (%s confidence)",
                                    ev["id"], ev["classification"], ev["duration_s"] or 0, ev["confidence"])
                    elif prev_state != self.detector.state and self.detector.state == "SUSPECTED_OUTAGE" \
                            and prev_state != "RECOVERING":
                        log.warning("Suspected outage detected (event #%s)", result.event["id"])
                db.extend_coverage(self.conn, ts=ts, session_id=self.session_id,
                                   max_gap_s=self.cfg.monitor.max_observation_gap_s)
                self.last_valid_ts = ts
            obs = {
                "ts": ts, "device_id": res.device_id, "host": res.host,
                "reachable": int(res.reachable), "ok": int(res.ok), "latency_ms": res.latency_ms,
                "error": res.error, "error_detail": res.error_detail,
                "gateway_ok": None if gw_ok is None else int(gw_ok),
                "state": self.detector.state if res.valid else UNKNOWN,
                "session_id": self.session_id,
            }
            db.insert_observation(self.conn, obs)
            db.set_meta(self.conn, "detector.snapshot", self.detector.snapshot())
            db.set_meta(self.conn, "monitor.status", {
                "ts": ts, "session_id": self.session_id, "backend": self.cfg.monitor.backend,
                "poll_interval_s": self.cfg.monitor.poll_interval_s,
                "state": self.detector.state if res.valid else UNKNOWN,
                "valid": res.valid, "reachable": res.reachable, "ok": res.ok,
                "latency_ms": res.latency_ms, "error": res.error, "error_detail": res.error_detail,
                "host": res.host, "device_id": res.device_id, "gateway": self.gateway,
                "gateway_ok": gw_ok, "info": res.info, "version": config_mod.APP_VERSION,
                "open_event_id": (self.detector.event or {}).get("id"),
            })
        if prev_state != self.detector.state:
            log.info("State %s -> %s", prev_state, self.detector.state)
        if not res.valid:
            log.debug("Probe gave no evidence: %s", res.error)
        self._maybe_prune(ts)
        return obs

    def _maybe_prune(self, now: float) -> None:
        days = self.cfg.storage.observation_retention_days
        if days <= 0 or now - self.last_prune < 86400:
            return
        self.last_prune = now
        n = db.prune_observations(self.conn, older_than_utc=now - days * 86400)
        if n:
            log.info("Pruned %d observations older than %d days", n, days)

    # ------------------------------------------------------------ loop
    async def run(self, max_steps: int | None = None) -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError):
                pass
        self.startup()
        interval = self.cfg.monitor.poll_interval_s
        steps = 0
        reason = "stopped"
        try:
            next_tick = time.monotonic()
            while not stop.is_set():
                try:
                    await self.step()
                except Exception:  # noqa: BLE001 - keep monitoring no matter what
                    log.exception("Monitoring step failed")
                steps += 1
                if max_steps is not None and steps >= max_steps:
                    break
                next_tick += interval
                delay = next_tick - time.monotonic()
                if delay < 0:  # overran (slow discovery etc.): re-anchor schedule
                    next_tick = time.monotonic()
                    delay = 0
                try:
                    await asyncio.wait_for(stop.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
        except BaseException as exc:
            reason = f"error: {type(exc).__name__}"
            raise
        finally:
            await self.probe.close()
            self.shutdown(reason)


def setup_logging(level: str = "INFO") -> None:
    logs_dir = config_mod.BASE_DIR / "logs"
    logs_dir.mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(level)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    fh = logging.handlers.RotatingFileHandler(logs_dir / "monitor.log", maxBytes=2_000_000, backupCount=5)
    fh.setFormatter(fmt)
    root.addHandler(sh)
    root.addHandler(fh)
    logging.getLogger("kasa").setLevel(logging.WARNING)


def main() -> None:
    ap = argparse.ArgumentParser(description="Power outage monitor")
    ap.add_argument("--backend", choices=["kasa", "simulated"], help="override config backend")
    ap.add_argument("--interval", type=float, help="override poll interval (s)")
    ap.add_argument("--steps", type=int, help="stop after N polls (testing)")
    ap.add_argument("--log-level", default=os.environ.get("LOG_LEVEL", "INFO"))
    args = ap.parse_args()
    setup_logging(args.log_level)
    cfg = config_mod.load_config()
    if args.backend:
        cfg.monitor.backend = args.backend
    if args.interval:
        cfg.monitor.poll_interval_s = args.interval
    conn = db.connect(cfg.db_path)
    asyncio.run(Monitor(cfg, conn).run(max_steps=args.steps))


if __name__ == "__main__":
    main()
