#!/usr/bin/env python3
"""Print the cooler's USB HID traffic from a USBPcap .pcapng file (stdlib only).

usage: usbpcap_dump.py capture.pcapng [--vid 1044] [--pid 7a4d]

Prints a timeline: time, direction, command bytes, non-zero length. Status replies (0xDA)
are decoded. Without tshark. Use `python3 -I` when running on untrusted files.
"""
import argparse
import struct
import sys


def read_packets(path):
    d = open(path, "rb").read()
    off = 0
    while off < len(d):
        bt, bl = struct.unpack_from("<II", d, off)
        body = d[off + 8: off + bl - 4]
        if bt == 6:  # enhanced packet block
            _iid, th, tl, cl, _ol = struct.unpack_from("<IIIII", body, 0)
            pkt = body[20:20 + cl]
            hl, _irp, _status, _func, _info, bus, dev, ep, tr, _dl = struct.unpack_from("<HQIHBHHBBI", pkt, 0)
            yield ((th << 32) | tl) / 1e6, bus, dev, ep, tr, pkt[hl:]
        off += bl


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pcap")
    ap.add_argument("--vid", default="1044")
    ap.add_argument("--pid", default="7a4d")
    a = ap.parse_args()
    vid, pid = int(a.vid, 16), int(a.pid, 16)
    pk = list(read_packets(a.pcap))
    if not pk:
        sys.exit("no packets")
    dev = None
    for _ts, bus, d, _ep, tr, data in pk:  # find the device address via device descriptors
        if tr == 2 and len(data) >= 18 and data[0] == 0x12 and data[1] == 1:
            if struct.unpack_from("<HH", data, 8) == (vid, pid):
                dev = (bus, d)
    if dev is None:
        sys.exit("device descriptor not found in capture")
    t0 = pk[0][0]
    for ts, bus, d, ep, tr, data in pk:
        if (bus, d) != dev or tr != 1 or not data:
            continue
        nz = len(data.rstrip(b"\0"))
        way = "OUT" if ep < 0x80 else "IN "
        line = f"{ts - t0:8.2f}s {way} ep=0x{ep:02x} len={len(data):4d} {data[:max(nz, 2)].hex()}"
        if way == "IN " and len(data) >= 14 and data[1] == 0xDA:
            fan = data[2] | data[3] << 8 | data[4] << 16
            pump = data[5] | data[6] << 8 | data[7] << 16
            line += f"   fan={fan}rpm/{data[8]}% pump={pump}rpm/{data[9]}% liquid={data[13]}C"
        print(line)


if __name__ == "__main__":
    main()
