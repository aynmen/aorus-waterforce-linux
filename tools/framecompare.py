#!/usr/bin/env python3
"""Compare the cooler's bad status frames with normal ones (sends NOTHING to the cooler).

usage: framecompare.py [--normal 100]

1. Bad frames: every "implausible liquid reading ... first 16 bytes <hex>" line in the
   journal of the waterforce service (system and user), de-duplicated by time.
2. Normal frames: LISTENS on the cooler's hidraw node (opened read-only) to the status
   replies the running service asks for, until --normal frames are collected. hidraw
   hands every input report to every reader, so this needs the service to be running.
3. Prints, for every byte 0..15, the range in normal frames and the values in bad frames,
   and flags bytes where a bad frame lies outside the normal range.
"""
import argparse
import os
import re
import select
import subprocess
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import waterforce as wf  # noqa: E402

LINE = re.compile(r"^(\S+) .*implausible liquid reading (\d+) C, first 16 bytes ([0-9a-f]{32})")


def bad_frames():
    frames = {}
    for scope in ([], ["--user"]):
        try:
            out = subprocess.run(["journalctl", *scope, "-u", "waterforce", "--since", "today", "-o",
                                  "short-iso-precise", "--no-pager"], capture_output=True, text=True).stdout
        except OSError:
            continue
        for line in out.splitlines():
            m = LINE.match(line)
            if m:
                frames[m.group(1)] = bytes.fromhex(m.group(3))
    return sorted(frames.items())


def normal_frames(n, timeout_s):
    nodes = wf.find_nodes()
    if not nodes:
        sys.exit("cooler not found")
    fd = os.open(nodes[0], os.O_RDONLY | os.O_NONBLOCK)
    got, end = [], time.time() + timeout_s
    while len(got) < n and time.time() < end:
        if select.select([fd], [], [], 0.5)[0]:
            d = os.read(fd, 4096)
            if len(d) >= 16 and d[0] == wf.REPORT_ID and d[1] == wf.CMD_STATUS:
                if d[13] <= 60:                     # keep only plausible frames as "normal"
                    got.append(bytes(d[:16]))
    os.close(fd)
    return got


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--normal", type=int, default=100)
    a = ap.parse_args()
    bad = bad_frames()
    print(f"bad frames from the journal: {len(bad)}")
    for t, f in bad:
        print(f"  {t}  {f.hex()}  byte13=0x{f[13]:02x} ({f[13]})")
    print(f"listening for {a.normal} normal frames (sends nothing)...", flush=True)
    good = normal_frames(a.normal, timeout_s=a.normal * 3 + 30)
    print(f"normal frames collected: {len(good)}")
    if not good:
        sys.exit("no normal frames (is the service running?)")
    names = {0: "report id", 1: "command", 2: "fan rpm lo", 3: "fan rpm mid", 4: "fan rpm hi",
             5: "pump rpm lo", 6: "pump rpm mid", 7: "pump rpm hi", 8: "fan %", 9: "pump %",
             10: "unknown", 11: "unknown (word lo)", 12: "unknown (word hi)", 13: "liquid C",
             14: "zero?", 15: "zero?"}
    print("\n| byte | meaning | normal min..max | bad values | bad outside normal range |")
    print("|---|---|---|---|---|")
    for i in range(16):
        nv = [f[i] for f in good]
        bv = [f[i] for _, f in bad]
        lo, hi = min(nv), max(nv)
        out = sorted({v for v in bv if v < lo or v > hi})
        print(f"| {i} | {names[i]} | 0x{lo:02x}..0x{hi:02x} | "
              f"{' '.join(f'{v:02x}' for v in sorted(set(bv)))} | "
              f"{' '.join(f'{v:02x}' for v in out) or '-'} |")
    lw = [f[11] | f[12] << 8 for f in good]
    print(f"\nbytes 11-12 as little-endian word: normal {min(lw)}..{max(lw)}, bad "
          + " ".join(str(f[11] | f[12] << 8) for _, f in bad))
    print("byte 13 normal values:", sorted(set(f[13] for f in good)))


if __name__ == "__main__":
    main()
