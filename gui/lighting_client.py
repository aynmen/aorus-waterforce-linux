"""Lighting client for the waterforce GUI: the GUI's ONLY way to send anything.

It talks to the service's lighting socket (control.sock next to status.json, mode 0660,
group "waterforce") and can build exactly two requests, both lighting only:

    {"v": 1, "op": "get"}
    {"v": 1, "op": "set", "lighting": {"effect": ..., "color": "RRGGBB", "brightness": 0..100}}

There is no way to build a fan, pump or temperature request here, and the service rejects
anything else anyway. This module never opens /dev/hidraw* or any file. Standard library only.
"""
import json
import os
import re
import socket

EFFECTS = ("static", "flash", "dflash", "pulse", "cycle", "rainbow", "off")
SOCKET_NAME = "control.sock"
TIMEOUT_S = 0.5          # the service answers at once; never freeze the GUI longer than this
MAX_REPLY = 4096
_HEX6 = re.compile(r"[0-9A-Fa-f]{6}")


class LightingError(Exception):
    """kind: 'missing' (no socket), 'permission', 'timeout', 'failed', 'rejected'."""

    def __init__(self, kind, detail=""):
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind, self.detail = kind, detail


def socket_path_for(status_path):
    """The control socket of the service that writes `status_path`."""
    return os.path.join(os.path.dirname(status_path), SOCKET_NAME)


def build_get():
    return {"v": 1, "op": "get"}


def build_set(effect, color, brightness):
    """The only 'set' request: a full lighting setting, checked here as strictly as the
    service checks it."""
    if effect not in EFFECTS:
        raise ValueError(f"unknown effect {effect!r}")
    if not isinstance(color, str) or not _HEX6.fullmatch(color):
        raise ValueError("color must be RRGGBB")
    if isinstance(brightness, bool) or not isinstance(brightness, int) or not 0 <= brightness <= 100:
        raise ValueError("brightness must be an integer 0..100")
    return {"v": 1, "op": "set", "lighting": {"effect": effect, "color": color.upper(),
                                              "brightness": brightness}}


def _checked(req):
    """Refuse anything that build_get()/build_set() would not have produced."""
    if req == build_get():
        return req
    if isinstance(req, dict) and set(req) == {"v", "op", "lighting"} and req.get("op") == "set" \
            and isinstance(req["lighting"], dict) and set(req["lighting"]) == {"effect", "color", "brightness"}:
        lt = req["lighting"]
        if build_set(lt["effect"], lt["color"], lt["brightness"]) == req:
            return req
    raise ValueError("not a lighting request")


def exchange(path, req, timeout=TIMEOUT_S):
    """Send one request, return the service's 'lighting' value (None: never set)."""
    line = (json.dumps(_checked(req), separators=(",", ":")) + "\n").encode()
    if not os.path.exists(path):
        raise LightingError("missing", path)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC) as s:
            s.settimeout(timeout)
            s.connect(path)
            s.sendall(line)
            buf = b""
            while b"\n" not in buf and len(buf) < MAX_REPLY:
                chunk = s.recv(MAX_REPLY)
                if not chunk:
                    break
                buf += chunk
    except PermissionError as e:
        raise LightingError("permission", str(e)) from None
    except socket.timeout:
        raise LightingError("timeout") from None
    except OSError as e:
        raise LightingError("failed", str(e)) from None
    try:
        reply = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise LightingError("failed", "no valid reply") from None
    if not isinstance(reply, dict) or not reply.get("ok"):
        raise LightingError("rejected", str(reply.get("error", "")) if isinstance(reply, dict) else "")
    return reply.get("lighting")
