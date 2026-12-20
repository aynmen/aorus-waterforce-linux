#!/usr/bin/env python3
"""Load test for the waterforce service (reads the cooler only, never writes to it).

usage: loadtest.py [--idle 120] [--load 60] [--post 180] [--max-cpu 85]

Phases: idle -> CPU load on every core -> recovery. Samples the CPU package temperature every second and
the cooler status by LISTENING to the replies the service asks for (sends nothing), prints a table (every 3 s), the values the service sent (from
its journal, if it logs them) and checks the acceptance criteria:
  1) idle (CPU < 45 C): fan <= 50 %
  2) fan >= 80 % within 6 s of CPU reaching 60 C
  3) fan <= 50 % within 180 s of CPU dropping below 45 C after the load
  4) sent temperature changes at most once per 10 s on average
Safety: every load worker runs under `timeout`; all workers are killed at once if the CPU
goes above --max-cpu, and the whole test stops if the liquid reads 46..100 C twice in a
row (readings > 100 C are impossible glitches: logged, ignored) or the fan or pump reads 0 rpm.
"""
import argparse
import os
import re
import select
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import waterforce as wf  # noqa: E402

LIQUID_STOP_C = 45


class Passive:
    """Listen only: hidraw gives every input report to every open reader, so the status
    replies the service asks for (every 2 s) arrive here too. This sends NOTHING to the
    cooler, so it cannot disturb the service's own requests."""

    def __init__(self):
        nodes = wf.find_nodes()
        if not nodes:
            sys.exit("cooler not found")
        self.fd = os.open(nodes[0], os.O_RDONLY | os.O_NONBLOCK)
        self.last = None
        self.count = 0

    def poll(self):
        """Latest status (dict) and whether it is a new reply since the previous poll."""
        new = False
        while select.select([self.fd], [], [], 0)[0]:
            try:
                d = os.read(self.fd, 4096)
            except BlockingIOError:
                break
            if len(d) >= 14 and d[0] == wf.REPORT_ID and d[1] == wf.CMD_STATUS:
                self.last = wf.parse_status(d)
                self.last["raw16"] = bytes(d[:16]).hex()
                self.count += 1
                new = True
        return self.last, new


class Load:
    def __init__(self):
        self.procs = []

    def start(self, seconds):
        n = os.cpu_count() or 1
        for _ in range(n):
            self.procs.append(subprocess.Popen(
                ["timeout", "--kill-after=2", str(seconds), sys.executable, "-c", "while True: pass"],
                start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        return n

    def running(self):
        return any(p.poll() is None for p in self.procs)

    def kill(self):
        for p in self.procs:
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        for p in self.procs:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass


def service_scope():
    """[] for the system service, ["--user"] for the user service, None if neither runs."""
    for scope in ([], ["--user"]):
        if subprocess.run(["systemctl", *scope, "is-active", "--quiet", "waterforce"]).returncode == 0:
            return scope
    return None


def journal_sent(since_epoch, scope):
    """(epoch, sent, real) for every 'send X C (real Y C)' change line the service logged."""
    try:
        out = subprocess.run(["journalctl", *scope, "-u", "waterforce", "--since", f"@{int(since_epoch)}",
                              "-o", "short-unix", "--no-pager"], capture_output=True, text=True).stdout
    except OSError:
        return []
    rows = []
    for line in out.splitlines():
        m = re.match(r"(\d+\.\d+) .*send (\d+) C \(real (\d+|unreadable)", line)
        if m:
            rows.append((float(m.group(1)), int(m.group(2)), m.group(3)))
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--idle", type=int, default=120)
    ap.add_argument("--load", type=int, default=60)
    ap.add_argument("--post", type=int, default=180)
    ap.add_argument("--max-cpu", type=float, default=85)
    a = ap.parse_args()

    sensor = wf.find_cpu_sensor()
    c = Passive()
    scope = service_scope()
    if scope is None:
        sys.exit("the waterforce service is not active: nothing would ask the cooler for status")
    print("# service:", "user" if scope else "system", flush=True)
    load = Load()
    samples = []            # (t, phase, cpu, status dict)
    t0 = time.time()
    load_start = load_end = None
    stop_reason = None
    prev_hot = False
    ignored = []
    last_fresh = 0.0

    def on_term(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, on_term)
    try:
        end = a.idle + a.load + a.post
        while True:
            t = time.time() - t0
            if t >= end:
                break
            if load_start is None and t >= a.idle:
                n = load.start(a.load)
                load_start = t
                print(f"# load started: {n} workers, {a.load} s", flush=True)
            if load_start is not None and load_end is None and not load.running():
                load_end = t
                print(f"# load ended at t={t:.0f}s", flush=True)
            cpu = wf.read_cpu_temp(sensor)
            st, fresh = c.poll()
            if st is None:
                time.sleep(0.2)
                continue
            phase = "idle" if load_start is None else ("load" if load_end is None else "post")
            samples.append((t, phase, cpu, st))
            if cpu is not None and cpu > a.max_cpu and load.running():
                load.kill()
                load_end = t
                print(f"# CPU {cpu} C > {a.max_cpu} C: load killed at t={t:.0f}s", flush=True)
            # The cooler sometimes reports impossible liquid values (223, 207 C). Readings > 100 C
            # are ignored (logged with the raw bytes); stop after 2 plausible readings in a row
            # in 46..100 C (an ignored reading does not break the streak). 0 rpm stops at once.
            if fresh:
                last_fresh = t
            elif t - last_fresh > 10:
                stop_reason = "no status reply from the service for 10 s"
                break
            if not fresh:   # judge each reply once (replies come every ~2 s, samples every 1 s)
                time.sleep(max(0.0, 1.0 - (time.time() - t0 - t)))
                continue
            liq = st["liquid_temp_c"]
            if liq > 100:
                ignored.append((round(t), liq, st["raw16"]))
                print(f"# t={t:.0f}s ignored impossible liquid {liq} C, raw {st['raw16']}", flush=True)
            else:
                hot = liq > LIQUID_STOP_C
                if hot:
                    print(f"# t={t:.0f}s liquid reading {liq} C", flush=True)
                if hot and prev_hot:
                    stop_reason = "UNEXPECTED: liquid above 45 C twice: " + wf.fmt_status(st)
                    break
                prev_hot = hot
            if st["fan_rpm"] == 0 or st["pump_rpm"] == 0:
                stop_reason = "UNEXPECTED: 0 rpm: " + wf.fmt_status(st)
                break
            time.sleep(max(0.0, 1.0 - (time.time() - t0 - t)))
    except KeyboardInterrupt:
        stop_reason = "interrupted"
    finally:
        load.kill()
    if load_start is not None and load_end is None:
        load_end = samples[-1][0] if samples else 0

    # ---- table (every 3 s)
    print("\n| t (s) | phase | CPU C | fan rpm | fan % | pump rpm | pump % | liquid C |")
    print("|------:|-------|------:|--------:|------:|---------:|-------:|---------:|")
    last = -99
    for t, ph, cpu, st in samples:
        if t - last >= 2.95:
            last = t
            print(f"| {t:5.0f} | {ph} | {cpu} | {st['fan_rpm']} | {st['fan_duty']} | {st['pump_rpm']} "
                  f"| {st['pump_duty']} | {st['liquid_temp_c']} |")
    if stop_reason:
        print("\nSTOPPED:", stop_reason)
        sys.exit(3)

    # ---- criteria
    res = {}
    idle = [s for s in samples if s[1] == "idle"]
    idle_ok = all(s[2] is not None and s[2] < 45 for s in idle)
    idle_fan = max(s[3]["fan_duty"] for s in idle) if idle else None
    res[1] = (idle_ok and idle_fan is not None and idle_fan <= 50,
              f"max fan {idle_fan}% over {len(idle)} idle samples (CPU<45 all the time: {idle_ok})")
    t60 = next((s[0] for s in samples if s[1] == "load" and s[2] is not None and s[2] >= 60), None)
    if t60 is None:
        res[2] = (False, "CPU never reached 60 C")
    else:
        t80 = next((s[0] for s in samples if s[0] >= t60 - 6 and s[1] != "idle" and s[3]["fan_duty"] >= 80), None)
        d = None if t80 is None else max(0.0, t80 - t60)
        res[2] = (d is not None and d <= 6, f"CPU 60 C at t={t60:.0f}s, fan >=80% "
                  + ("never" if d is None else f"{d:.1f} s later"))
    post = [s for s in samples if s[1] == "post"]
    t45 = next((s[0] for s in post if s[2] is not None and s[2] < 45), None)
    if t45 is None:
        res[3] = (False, "CPU never dropped below 45 C after the load")
    else:
        t50 = next((s[0] for s in post if s[0] >= t45 and s[3]["fan_duty"] <= 50), None)
        d = None if t50 is None else t50 - t45
        res[3] = (d is not None and d <= 180, f"CPU <45 C at t={t45:.0f}s, fan <=50% "
                  + ("not within the test" if d is None else f"{d:.1f} s later"))
    dur = samples[-1][0] - samples[0][0] if samples else 0
    sent = journal_sent(t0, scope)
    if sent:
        changes = sum(1 for i in range(1, len(sent)) if sent[i][1] != sent[i - 1][1])
        src = f"{len(sent)} journal lines from the service"
    else:   # service does not log every value: estimate from the raw CPU temperature every 2 s
        vals, nxt = [], 0.0
        for t, _ph, cpu, _st in samples:
            if t >= nxt and cpu is not None:
                vals.append(round(cpu))
                nxt = t + 2.0
        changes = sum(1 for i in range(1, len(vals)) if vals[i] != vals[i - 1])
        src = "ESTIMATE: raw CPU temperature every 2 s (service logs no changes)"
    per10 = changes / (dur / 10) if dur else 0
    res[4] = (per10 <= 1, f"{changes} changes in {dur:.0f} s = {per10:.2f} per 10 s ({src})")
    if sent:
        print("\nsent values (journal): " + ", ".join(f"t={e - t0:.0f}s {s} C (real {r})" for e, s, r in sent))
    if ignored:
        print("\nignored liquid readings (t, value, first 16 bytes): " + "; ".join(f"{a} {b} {c}" for a, b, c in ignored))
    print("\n| criterion | result | detail |\n|---|---|---|")
    for k in sorted(res):
        print(f"| {k} | {'PASS' if res[k][0] else 'FAIL'} | {res[k][1]} |")


if __name__ == "__main__":
    main()
