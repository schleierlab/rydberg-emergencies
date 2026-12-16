#!/usr/bin/env python3
"""Cooling-loop flow monitor - Raspberry Pi side.

Reads pulse counts from the Arduino over USB serial, converts them to L/min, and
alerts (email / webhook) when:
  * flow on the inlet or outlet drops below a minimum,
  * inlet and outlet flows disagree by more than a tolerance (possible leak),
  * the Arduino stops sending data (unplugged, crashed, serial error).

A problem must persist for `alert_delay_s` before an alert goes out; reminders are
sent every `repeat_alert_min` while it persists, and an all-clear when it is gone.
A small status webpage with a live chart is served on [web] port.

Usage:
  python3 flowmon.py -c config.ini              # normal operation
  python3 flowmon.py -c config.ini --test-alert # send a test message and exit
  python3 flowmon.py -c config.ini --simulate   # fake sensor data, no hardware needed
"""

import argparse
import configparser
import csv
import glob
import hmac
import json
import logging
import random
import socket
import threading
import time
import urllib.request
from collections import deque, namedtuple
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from notify import Notifier

log = logging.getLogger("flowmon")
HERE = Path(__file__).resolve().parent
BIN_S = 10  # history / CSV resolution in seconds

# One report from the Arduino: pulse counts accumulated over interval_s
Sample = namedtuple("Sample", "t interval_s inlet outlet")


def fmt_time(t):
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S")


def fmt_dur(s):
    s = max(0, s)
    if s < 120:
        return f"{s:.0f} s"
    if s < 7200:
        return f"{s / 60:.0f} min"
    return f"{s / 3600:.1f} h"


def fmt_lpm(q):
    return "—" if q is None else f"{q:.2f} L/min"


# ---------------------------------------------------------------------------
# Data sources
# ---------------------------------------------------------------------------

def parse_line(line, t):
    """Parse 'D,seq,interval_ms,inlet,outlet' into a Sample, or None."""
    parts = line.strip().split(",")
    if len(parts) != 5 or parts[0] != "D":
        return None
    try:
        interval = int(parts[2]) / 1000.0
        n_in, n_out = int(parts[3]), int(parts[4])
    except ValueError:
        return None
    if not (0 < interval < 10) or n_in < 0 or n_out < 0:
        return None
    return Sample(t, interval, n_in, n_out)


class SerialSource(threading.Thread):
    """Reads the Arduino over serial; reconnects forever if the port goes away."""

    def __init__(self, port, baud, monitor):
        super().__init__(daemon=True, name="serial")
        self.port, self.baud, self.monitor = port, baud, monitor

    def find_port(self):
        if self.port.lower() != "auto":
            return self.port
        for pattern in ("/dev/serial/by-id/*Arduino*", "/dev/serial/by-id/*",
                        "/dev/ttyACM*", "/dev/ttyUSB*"):
            hits = sorted(glob.glob(pattern))
            if hits:
                return hits[0]
        return None

    def run(self):
        import serial  # pyserial; imported here so --simulate works without it

        while True:
            port = self.find_port()
            if not port:
                self.monitor.set_link(False, "no serial port found")
                time.sleep(5)
                continue
            try:
                with serial.Serial(port, self.baud, timeout=2) as ser:
                    log.info("Opened serial port %s", port)
                    self.monitor.set_link(True, port)
                    while True:
                        raw = ser.readline()
                        if not raw:
                            continue  # timeout; staleness is detected by the monitor
                        line = raw.decode("ascii", "replace").strip()
                        if line.startswith("#"):
                            log.info("Arduino: %s", line)
                            continue
                        s = parse_line(line, time.time())
                        if s:
                            self.monitor.add_sample(s)
                        elif line:
                            log.debug("Ignored serial line: %r", line)
            except Exception as e:  # SerialException, OSError on unplug, ...
                log.warning("Serial error on %s: %s", port, e)
                self.monitor.set_link(False, f"{port}: {e}")
                time.sleep(5)


class SimulatedSource(threading.Thread):
    """Fake Arduino for trying things without hardware. Cycles through scenarios."""

    DEFAULT_SCHEDULE = [("normal", 300), ("mismatch", 120), ("normal", 120),
                        ("no flow", 120), ("normal", 120), ("offline", 60)]

    def __init__(self, monitor, schedule=None, base_lpm=3.0):
        super().__init__(daemon=True, name="simulator")
        self.monitor = monitor
        self.schedule = schedule or self.DEFAULT_SCHEDULE
        self.base = base_lpm

    def phase(self, elapsed):
        elapsed %= sum(d for _, d in self.schedule)
        for name, d in self.schedule:
            if elapsed < d:
                return name
            elapsed -= d
        return "normal"

    def run(self):
        self.monitor.set_link(True, "simulated")
        t0 = time.time()
        last = None
        while True:
            time.sleep(1.0)
            ph = self.phase(time.time() - t0)
            if ph != last:
                log.info("Simulator phase: %s", ph)
                last = ph
            if ph == "offline":
                continue
            q_in = self.base * (1 + random.gauss(0, 0.03))
            q_out = q_in * (1 + random.gauss(0, 0.03))
            if ph == "mismatch":
                q_out *= 0.6
            elif ph == "no flow":
                q_in = q_out = 0.0
            m = self.monitor
            self.monitor.add_sample(Sample(time.time(), 1.0,
                                           max(0, round(q_in * m.ppl_in / 60)),
                                           max(0, round(q_out * m.ppl_out / 60))))


# ---------------------------------------------------------------------------
# CSV log
# ---------------------------------------------------------------------------

class CsvLog:
    def __init__(self, directory):
        self.dir = Path(directory) if directory else None
        if self.dir:
            self.dir.mkdir(parents=True, exist_ok=True)

    def write(self, t, q_in, q_out, status):
        if not self.dir:
            return
        path = self.dir / f"flow-{datetime.fromtimestamp(t):%Y-%m-%d}.csv"
        new = not path.exists()
        try:
            with open(path, "a", newline="") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(["time", "inlet_lpm", "outlet_lpm", "status"])
                w.writerow([fmt_time(t),
                            "" if q_in is None else f"{q_in:.3f}",
                            "" if q_out is None else f"{q_out:.3f}", status])
        except OSError as e:
            log.warning("Could not write CSV log: %s", e)


# ---------------------------------------------------------------------------
# Monitor: flow calculation + alarm state machine
# ---------------------------------------------------------------------------

class Monitor:
    def __init__(self, cfg, notifier):
        g = lambda sec, key, fb: cfg.getfloat(sec, key, fallback=fb)
        self.name = cfg.get("general", "name", fallback="Cooling loop")
        self.status_url = cfg.get("general", "status_url", fallback="").strip()
        self.inlet_name = cfg.get("sensors", "inlet_name", fallback="Inlet")
        self.outlet_name = cfg.get("sensors", "outlet_name", fallback="Outlet")
        self.ppl_in = g("sensors", "inlet_pulses_per_liter", 1260.0)
        self.ppl_out = g("sensors", "outlet_pulses_per_liter", 1260.0)

        self.min_flow = g("thresholds", "min_flow_lpm", 0.5)
        self.mis_abs = g("thresholds", "mismatch_abs_lpm", 0.3)
        self.mis_rel = g("thresholds", "mismatch_rel", 0.15)
        self.avg_s = g("thresholds", "averaging_s", 10)
        self.alert_delay = g("thresholds", "alert_delay_s", 30)
        self.clear_delay = g("thresholds", "clear_delay_s", 60)
        self.offline_after = g("thresholds", "offline_after_s", 15)
        self.repeat_s = g("thresholds", "repeat_alert_min", 60) * 60

        hist_h = g("web", "history_hours", 24)
        self.notifier = notifier
        self.csv = CsvLog(cfg.get("general", "log_dir", fallback=str(HERE / "logs")))

        self.lock = threading.RLock()
        self.started = time.time()
        self.samples = deque()
        self.history = deque(maxlen=int(hist_h * 3600 / BIN_S) + 10)
        self.bin = None  # [t_start, pulses_in, pulses_out, seconds]
        self.last_sample_t = None
        self.link_ok, self.link_info = False, "starting"

        self.pending = {}     # code -> time first seen (current episode)
        self.messages = {}    # code -> latest human-readable message
        self.last_seen = {}   # code -> last time the problem was present
        self.active = set()   # codes that have been alerted on
        self.alarm_since = None
        self.last_alert = 0.0
        self.clear_since = None
        self.snooze_until = 0.0
        self.snooze_by = ""
        self.events = deque(maxlen=100)

    # -- inputs ---------------------------------------------------------------

    def set_link(self, ok, info):
        with self.lock:
            if ok != self.link_ok:
                self.add_event("info", f"Serial {'connected' if ok else 'disconnected'}: {info}")
            self.link_ok, self.link_info = ok, info

    def add_event(self, kind, text):
        with self.lock:
            self.events.appendleft({"t": time.time(), "kind": kind, "text": text})
        (log.warning if kind == "error" else log.info)("[%s] %s", kind, text)

    def add_sample(self, s):
        with self.lock:
            self.samples.append(s)
            self.last_sample_t = s.t
            while self.samples and self.samples[0].t < s.t - self.avg_s - 5:
                self.samples.popleft()

            if self.bin and s.t - self.bin[0] >= BIN_S:
                self._close_bin()
            if not self.bin:
                self.bin = [s.t - s.interval_s, 0, 0, 0.0]
            self.bin[1] += s.inlet
            self.bin[2] += s.outlet
            self.bin[3] += s.interval_s

    def _close_bin(self):
        t0, n_in, n_out, secs = self.bin
        self.bin = None
        if secs <= 0:
            return
        q_in = n_in / self.ppl_in / (secs / 60)
        q_out = n_out / self.ppl_out / (secs / 60)
        t_mid = t0 + secs / 2
        self.history.append((t_mid, q_in, q_out))
        self.csv.write(t_mid, q_in, q_out, self._status_word(time.time()))

    # -- calculations ---------------------------------------------------------

    def flows(self, now):
        """Average (inlet, outlet) L/min over the averaging window, or (None, None)."""
        with self.lock:
            win = [s for s in self.samples if s.t >= now - self.avg_s]
            secs = sum(s.interval_s for s in win)
            if secs < min(2.0, self.avg_s / 2):
                return None, None
            q_in = sum(s.inlet for s in win) / self.ppl_in / (secs / 60)
            q_out = sum(s.outlet for s in win) / self.ppl_out / (secs / 60)
            return q_in, q_out

    def tolerance(self, q_in, q_out):
        return max(self.mis_abs, self.mis_rel * max(q_in, q_out))

    def evaluate(self, now):
        """Return {code: message} for every problem present right now."""
        problems = {}
        age = now - (self.last_sample_t or self.started)
        if age > self.offline_after:
            why = "never received" if self.last_sample_t is None else f"none for {fmt_dur(age)}"
            problems["offline"] = (f"No data from the Arduino ({why}; serial: {self.link_info}). "
                                   "Flow is NOT being monitored - check the USB cable / Arduino.")
            return problems

        q_in, q_out = self.flows(now)
        if q_in is None:
            return problems
        if q_in < self.min_flow:
            problems["low_inlet"] = (f"{self.inlet_name} flow low: {fmt_lpm(q_in)} "
                                     f"(minimum {self.min_flow:.2f})")
        if q_out < self.min_flow:
            problems["low_outlet"] = (f"{self.outlet_name} flow low: {fmt_lpm(q_out)} "
                                      f"(minimum {self.min_flow:.2f})")
        if not problems:
            diff, tol = q_in - q_out, self.tolerance(q_in, q_out)
            if abs(diff) > tol:
                hint = "possible leak between the sensors" if diff > 0 else "check sensor calibration"
                problems["mismatch"] = (f"{self.inlet_name}/{self.outlet_name} mismatch: "
                                        f"{q_in:.2f} vs {q_out:.2f} L/min "
                                        f"(difference {diff:+.2f}, tolerance ±{tol:.2f}) - {hint}")
        return problems

    # -- alarm state machine --------------------------------------------------

    def snoozed(self, now):
        return now < self.snooze_until

    def tick(self, now):
        with self.lock:
            if self.bin and now - self.bin[0] >= BIN_S + 5:
                self._close_bin()  # flush partial bin when data stops

            problems = self.evaluate(now)
            self.messages = problems
            for code in problems:
                self.pending.setdefault(code, now)
                self.last_seen[code] = now
            for code in list(self.pending):
                if code not in problems:
                    del self.pending[code]
            # forget alerted codes that have been gone for clear_delay
            for code in list(self.active):
                if code not in problems and now - self.last_seen.get(code, 0) >= self.clear_delay:
                    self.active.discard(code)

            confirmed = {c for c in problems if now - self.pending[c] >= self.alert_delay}
            snoozed = self.snoozed(now)
            new = confirmed - self.active

            if new and not snoozed:
                kind = "ALERT" if not self.active else "ALERT (new problem)"
                if self.alarm_since is None:
                    self.alarm_since = min(self.pending[c] for c in confirmed)
                self.active |= new
                self._send(kind, confirmed, now)
            elif self.active and confirmed and not snoozed and now - self.last_alert >= self.repeat_s:
                self._send("REMINDER", confirmed, now)

            if self.alarm_since is not None and not problems:
                if self.clear_since is None:
                    self.clear_since = now
                if now - self.clear_since >= self.clear_delay:
                    self._send_resolved(now)
            else:
                self.clear_since = None

    def _readings(self, now):
        q_in, q_out = self.flows(now)
        lines = [f"Current readings ({self.avg_s:.0f} s average):",
                 f"  {self.inlet_name}:  {fmt_lpm(q_in)}",
                 f"  {self.outlet_name}: {fmt_lpm(q_out)}"]
        if q_in is not None:
            lines.append(f"  Difference: {q_in - q_out:+.2f} L/min "
                         f"(tolerance ±{self.tolerance(q_in, q_out):.2f})")
        return "\n".join(lines)

    def page_url(self):
        return self.status_url or f"http://{socket.gethostname()}.local:{self.web_port}/"

    def _footer(self):
        return (f"\nStatus page: {self.page_url()}\n"
                f"Reminders every {fmt_dur(self.repeat_s)} while the problem persists; "
                "an all-clear is sent when it is resolved. Alerts can be snoozed from the status page.\n")

    web_port = 8080

    def _send(self, kind, codes, now):
        self.last_alert = now
        msgs = [self.messages[c] for c in sorted(codes)]
        titles = {"offline": "Arduino not responding", "low_inlet": f"{self.inlet_name} flow low",
                  "low_outlet": f"{self.outlet_name} flow low", "mismatch": "inlet/outlet flow mismatch"}
        first = ", ".join(titles.get(c, c) for c in sorted(codes))
        body = (f"{kind}: problem detected on the {self.name} cooling water.\n\n"
                "Problems:\n" + "\n".join(f"  - {m}" for m in msgs) + "\n\n"
                f"First detected: {fmt_time(self.alarm_since)} "
                f"({fmt_dur(now - self.alarm_since)} ago)\n\n"
                + self._readings(now) + "\n" + self._footer())
        self.add_event("alert", f"{kind}: " + "; ".join(msgs))
        self.notifier.send(f"{kind}: {first}", body)

    def _send_resolved(self, now):
        dur = fmt_dur(now - self.alarm_since)
        body = (f"RESOLVED: the {self.name} cooling water is back to normal "
                f"(problem lasted about {dur}).\n\n" + self._readings(now) + "\n" + self._footer())
        self.add_event("resolved", f"Resolved after {dur}")
        self.notifier.send("RESOLVED: flow back to normal", body)
        self.alarm_since = None
        self.clear_since = None
        self.active.clear()

    def snooze(self, minutes, who):
        with self.lock:
            now = time.time()
            if minutes <= 0:
                self.snooze_until = 0.0
                text = f"Alerts un-snoozed by {who}"
            else:
                self.snooze_until = now + minutes * 60
                self.snooze_by = who
                text = f"Alerts snoozed for {fmt_dur(minutes * 60)} by {who} (until {fmt_time(self.snooze_until)})"
            self.add_event("snooze", text)
        self.notifier.send(text, text + "\n\nStatus page: " + self.page_url() + "\n")

    # -- read-out for the web page ---------------------------------------------

    def _status_word(self, now):
        if self.snoozed(now):
            return "snoozed"
        if self.active:
            return "alarm"
        if self.messages:
            return "warning"
        return "ok"

    def snapshot(self):
        now = time.time()
        with self.lock:
            q_in, q_out = self.flows(now)
            return {
                "name": self.name,
                "inlet_name": self.inlet_name,
                "outlet_name": self.outlet_name,
                "now": now,
                "status": self._status_word(now),
                "inlet_lpm": q_in,
                "outlet_lpm": q_out,
                "tolerance_lpm": None if q_in is None else self.tolerance(q_in, q_out),
                "last_data_age_s": None if self.last_sample_t is None else now - self.last_sample_t,
                "link_ok": self.link_ok,
                "link_info": self.link_info,
                "problems": [{"code": c, "message": m, "since": self.pending.get(c),
                              "alerted": c in self.active}
                             for c, m in sorted(self.messages.items())],
                "alarm_since": self.alarm_since,
                "snooze_until": self.snooze_until if self.snoozed(now) else None,
                "snooze_by": self.snooze_by,
                "events": list(self.events)[:30],
                "thresholds": {"min_flow_lpm": self.min_flow, "mismatch_abs_lpm": self.mis_abs,
                               "mismatch_rel": self.mis_rel, "averaging_s": self.avg_s,
                               "alert_delay_s": self.alert_delay},
                "uptime_s": now - self.started,
            }

    def history_since(self, hours):
        cutoff = time.time() - hours * 3600
        with self.lock:
            rows = [r for r in self.history if r[0] >= cutoff]
        return {"t": [round(r[0], 1) for r in rows],
                "inlet": [round(r[1], 3) for r in rows],
                "outlet": [round(r[2], 3) for r in rows],
                "min_flow_lpm": self.min_flow}


# ---------------------------------------------------------------------------
# Web server
# ---------------------------------------------------------------------------

def make_handler(monitor, snooze_enabled, snooze_pin, max_snooze_h):
    page = HERE / "web" / "index.html"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            log.debug("web: " + fmt, *args)

        def _send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj).encode(), "application/json")

        def do_GET(self):
            u = urlparse(self.path)
            if u.path in ("/", "/index.html"):
                self._send(200, page.read_bytes(), "text/html; charset=utf-8")
            elif u.path == "/api/status":
                snap = monitor.snapshot()
                snap["snooze_enabled"] = snooze_enabled
                snap["snooze_pin_required"] = bool(snooze_pin)
                self._json(snap)
            elif u.path == "/api/history":
                try:
                    hours = min(float(parse_qs(u.query).get("hours", ["6"])[0]), 24 * 7)
                except ValueError:
                    hours = 6
                self._json(monitor.history_since(hours))
            else:
                self._json({"error": "not found"}, 404)

        def do_POST(self):
            if urlparse(self.path).path != "/api/snooze":
                return self._json({"error": "not found"}, 404)
            if not snooze_enabled:
                return self._json({"error": "snooze is disabled in config"}, 403)
            try:
                n = min(int(self.headers.get("Content-Length", 0)), 2000)
                body = json.loads(self.rfile.read(n) or b"{}")
                minutes = float(body.get("minutes", 0))
            except (ValueError, TypeError):
                return self._json({"error": "bad request"}, 400)
            if snooze_pin and not hmac.compare_digest(str(body.get("pin", "")), snooze_pin):
                return self._json({"error": "wrong PIN"}, 403)
            minutes = max(0.0, min(minutes, max_snooze_h * 60))
            monitor.snooze(minutes, self.client_address[0])
            self._json({"ok": True})

    return Handler


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def ping(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            r.read()
    except Exception as e:
        log.warning("Heartbeat ping failed: %s", e)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--config", default=str(HERE / "config.ini"))
    ap.add_argument("--simulate", action="store_true", help="use fake sensor data")
    ap.add_argument("--test-alert", action="store_true", help="send a test notification and exit")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    cfg = configparser.ConfigParser(inline_comment_prefixes=(";", "#"), interpolation=None)
    if not cfg.read(args.config):
        raise SystemExit(f"Config file not found: {args.config} (copy config.example.ini)")

    notifier = Notifier(cfg)

    if args.test_alert:
        print("Sending test notification...")
        notifier.send_now("Test alert", "This is a test of the cooling-loop flow monitor alerts.\n"
                          "If you received this, alert delivery works.\n")
        print("Done.")
        return

    monitor = Monitor(cfg, notifier)
    notifier.on_event = monitor.add_event

    if args.simulate or cfg.get("serial", "port", fallback="auto").lower() == "simulate":
        SimulatedSource(monitor).start()
    else:
        SerialSource(cfg.get("serial", "port", fallback="auto"),
                     cfg.getint("serial", "baud", fallback=115200), monitor).start()

    if cfg.getboolean("web", "enabled", fallback=True):
        host = cfg.get("web", "host", fallback="0.0.0.0")
        port = cfg.getint("web", "port", fallback=8080)
        Monitor.web_port = port
        handler = make_handler(monitor,
                               cfg.getboolean("web", "snooze_enabled", fallback=True),
                               cfg.get("web", "snooze_pin", fallback="").strip(),
                               cfg.getfloat("web", "max_snooze_hours", fallback=24))
        server = ThreadingHTTPServer((host, port), handler)
        threading.Thread(target=server.serve_forever, daemon=True, name="web").start()
        log.info("Status page on http://%s:%d/", host, port)

    monitor.add_event("info", "Monitor started")
    if cfg.getboolean("general", "notify_on_start", fallback=True):
        notifier.send("Monitor started",
                      f"The {monitor.name} flow monitor (re)started at {fmt_time(time.time())}.\n"
                      "If you didn't expect this, the Raspberry Pi may have rebooted (power cut?).\n")

    hb_url = cfg.get("heartbeat", "url", fallback="").strip()
    hb_every = cfg.getfloat("heartbeat", "interval_s", fallback=60)
    last_hb = 0.0

    while True:
        now = time.time()
        try:
            monitor.tick(now)
        except Exception:
            log.exception("Error in monitor tick")
        if hb_url and now - last_hb >= hb_every:
            last_hb = now
            threading.Thread(target=ping, args=(hb_url,), daemon=True).start()
        time.sleep(1.0)


if __name__ == "__main__":
    main()
