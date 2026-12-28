#!/usr/bin/env python3
"""
Printer Dashboard - a plain-English status page for the Canon PIXMA iP8720
(works with most network printers that speak IPP).

Run it on your Mac:
    python3 printer_dashboard.py

It opens http://localhost:8720 in your browser. The page shows:
  * what the printer is doing right now, in plain English
  * any problem (out of paper, jam, ink out, cover open...) and how to fix it
  * the level of each ink tank
and pops up a Mac notification when a new problem appears.

It talks to the printer with IPP, the standard network printing protocol,
so it needs no login or password. Only the Python standard library is used.
Works on Python 3.9 and later.
"""

import argparse
import http.client
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "2026.12.28"
# Where new versions are published. Both Macs check it once a day.
UPDATE_URL = "https://raw.githubusercontent.com/ga-long-dev/printer-dashboard/main/printer_dashboard.py"
UPDATE_EVERY = 24 * 3600
APP_PORT = 8720
POLL_SECONDS = 10
CONFIG_PATH = os.path.expanduser("~/.printer_dashboard.json")
IPP_PATHS = ("/ipp/print", "/ipp", "/")


# --------------------------------------------------------------------------
# IPP (Internet Printing Protocol) client
# --------------------------------------------------------------------------

class IPPError(Exception):
    def __init__(self, msg, kind="error", hint=""):
        Exception.__init__(self, msg)
        self.kind = kind   # "busy" (printer is there but turned us away), "unreachable", "error"
        self.hint = hint   # what to check, in plain English


LOCAL_NETWORK_HINT = ("If the printer works from another computer, check System Settings > Privacy "
                      "& Security > Local Network and make sure python3 is switched on.")
HINT_TIMEOUT = ("This Mac sends requests but the printer never answers. Make sure this Mac is on "
                "the same Wi-Fi as the printer (not a guest network) and that no VPN is turned "
                "on. " + LOCAL_NETWORK_HINT)
HINT_NO_ROUTE = ("macOS says it can't get to that address. Usually this Mac isn't on your home "
                 "Wi-Fi, a VPN is on, or macOS is blocking local network access. "
                 + LOCAL_NETWORK_HINT)


def _hint_for(reason):
    if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in str(reason):
        return HINT_TIMEOUT
    if isinstance(reason, OSError) and reason.errno in (51, 64, 65, 101, 113):
        return HINT_NO_ROUTE   # ENETUNREACH / EHOSTDOWN / EHOSTUNREACH (macOS and Linux)
    return ""


# Only what the dashboard uses, so each check is light on the printer's small
# network chip. (Asking for "all" returns ~10x more data.)
WANTED_ATTRIBUTES = (
    "printer-state", "printer-state-reasons", "printer-state-message",
    "printer-make-and-model", "printer-name", "printer-info",
    "printer-is-accepting-jobs", "queued-job-count", "printer-firmware-string-version",
    "marker-names", "marker-levels", "marker-colors", "marker-types",
    "marker-low-levels", "marker-high-levels",
    "printer-supply", "printer-supply-description",
    "printer-alert", "printer-alert-description", "printer-up-time",
    "printer-uuid", "printer-dns-sd-name",
)


TAG_OPERATION = 0x01
TAG_END = 0x03
TAG_PRINTER = 0x04


def _ipp_attr(tag, name, value):
    n = name.encode("utf-8")
    return struct.pack(">BH", tag, len(n)) + n + struct.pack(">H", len(value)) + value


def build_get_printer_attributes(printer_uri, version=(2, 0), request_id=1,
                                 requested=("all",)):
    out = struct.pack(">BBHI", version[0], version[1], 0x000B, request_id)
    out += bytes([TAG_OPERATION])
    out += _ipp_attr(0x47, "attributes-charset", b"utf-8")
    out += _ipp_attr(0x48, "attributes-natural-language", b"en")
    out += _ipp_attr(0x45, "printer-uri", printer_uri.encode("utf-8"))
    for i, kw in enumerate(requested):
        out += _ipp_attr(0x44, "requested-attributes" if i == 0 else "", kw.encode())
    out += bytes([TAG_END])
    return out


def _ipp_decode(tag, raw):
    try:
        if tag in (0x21, 0x23) and len(raw) == 4:          # integer, enum
            return struct.unpack(">i", raw)[0]
        if tag == 0x22 and len(raw) == 1:                   # boolean
            return raw[0] != 0
        if tag == 0x33 and len(raw) == 8:                   # rangeOfInteger
            return list(struct.unpack(">ii", raw))
        if tag == 0x32 and len(raw) == 9:                   # resolution
            x, y, u = struct.unpack(">iiB", raw)
            return "%dx%d%s" % (x, y, "dpi" if u == 3 else "dpcm")
        if tag == 0x31 and len(raw) == 11:                  # dateTime
            y, mo, d, h, mi, s = struct.unpack(">HBBBBB", raw[:7])
            return "%04d-%02d-%02d %02d:%02d:%02d" % (y, mo, d, h, mi, s)
        if tag in (0x35, 0x36):                             # text/nameWithLanguage
            (ll,) = struct.unpack(">H", raw[:2])
            (tl,) = struct.unpack(">H", raw[2 + ll:4 + ll])
            return raw[4 + ll:4 + ll + tl].decode("utf-8", "replace")
        if 0x10 <= tag <= 0x1F:                             # out-of-band (no-value...)
            return None
        if 0x40 <= tag <= 0x5F or tag == 0x30:              # strings, octetString
            text = raw.decode("utf-8")
            if tag != 0x30 or text.isprintable():
                return text
    except Exception:
        pass
    return raw.hex()


def parse_ipp_response(data):
    """Return (status_code, [(group_tag, {name: [values]})])."""
    if len(data) < 8:
        raise IPPError("The printer sent back an empty answer.")
    _maj, _min, status, _rid = struct.unpack(">BBHI", data[:8])
    pos = 8
    groups = []
    current = None
    last_name = None
    depth = 0
    n = len(data)
    while pos < n:
        tag = data[pos]
        pos += 1
        if tag == TAG_END:
            break
        if tag < 0x10:                       # start of a new attribute group
            current = {}
            groups.append((tag, current))
            last_name = None
            continue
        if pos + 2 > n:
            break
        (nlen,) = struct.unpack(">H", data[pos:pos + 2])
        pos += 2
        name = data[pos:pos + nlen].decode("utf-8", "replace")
        pos += nlen
        if pos + 2 > n:
            break
        (vlen,) = struct.unpack(">H", data[pos:pos + 2])
        pos += 2
        raw = data[pos:pos + vlen]
        pos += vlen
        if current is None:
            current = {}
            groups.append((0, current))
        if tag == 0x34:                      # begCollection: skip contents
            if depth == 0:
                if name:
                    last_name = name
                    current[name] = ["(collection)"]
                elif last_name:
                    current[last_name].append("(collection)")
            depth += 1
            continue
        if tag == 0x37:                      # endCollection
            depth = max(0, depth - 1)
            continue
        if depth > 0:
            continue
        value = _ipp_decode(tag, raw)
        if name:
            last_name = name
            current[name] = [value]
        elif last_name is not None:
            current[last_name].append(value)
    return status, groups


_no_proxy_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _url_host(host):
    return "[%s]" % host if ":" in host and not host.startswith("[") else host


def ipp_get_printer_attributes(host, port=631, path=None, timeout=6.0):
    """Ask the printer for its attributes. Returns (attrs_dict, path_used)."""
    paths = [path] if path else list(IPP_PATHS)
    last_err = None
    for p in paths:
        url = "http://%s:%d%s" % (_url_host(host), port, p)
        uri = "ipp://%s:%d%s" % (_url_host(host), port, p)
        for version in ((2, 0), (1, 1)):
            body = build_get_printer_attributes(uri, version, requested=WANTED_ATTRIBUTES)
            req = urllib.request.Request(
                url, data=body, method="POST",
                headers={"Content-Type": "application/ipp"})
            try:
                with _no_proxy_opener.open(req, timeout=timeout) as resp:
                    data = resp.read()
            except urllib.error.HTTPError as e:
                last_err = IPPError("The printer answered HTTP %d at %s" % (e.code, p))
                break                        # try the next path
            except (urllib.error.URLError, socket.timeout, OSError,
                    http.client.HTTPException) as e:
                reason = getattr(e, "reason", e)
                busy = isinstance(reason, (ConnectionResetError, ConnectionRefusedError,
                                           BrokenPipeError, http.client.HTTPException))
                raise IPPError("Can't reach the printer at %s (%s)" % (host, reason),
                               "busy" if busy else "unreachable",
                               "" if busy else _hint_for(reason))
            status, groups = parse_ipp_response(data)
            if status == 0x0503:             # version not supported -> try 1.1
                continue
            if status >= 0x0400:
                last_err = IPPError("The printer refused the request (IPP status 0x%04x)" % status)
                break
            attrs = {}
            for gtag, g in groups:
                if gtag == TAG_PRINTER:
                    attrs.update(g)
            return attrs, p
    raise last_err or IPPError("The printer did not answer IPP requests.")


# --------------------------------------------------------------------------
# Turning printer attributes into plain English
# --------------------------------------------------------------------------

# keyword -> (title, what to do, default severity)
REASONS = {
    "media-empty": ("Out of paper",
                    "Load paper in the rear tray, then press the Resume/Cancel button "
                    "(the triangle-in-a-circle) on the printer.", "error"),
    "media-needed": ("Out of paper",
                     "Load paper in the rear tray, then press the Resume/Cancel button "
                     "on the printer.", "error"),
    "media-low": ("Paper is running low", "Add more paper to the rear tray soon.", "warning"),
    "media-jam": ("Paper jam",
                  "Turn the printer off. Gently pull the stuck sheet out of the rear tray "
                  "or the front output slot (whichever side it is easiest to grab), then "
                  "turn the printer back on.", "error"),
    "input-tray-missing": ("Paper tray problem",
                           "Check the rear paper tray and paper guides are in place.", "error"),
    "door-open": ("A cover is open", "Close the top cover of the printer.", "error"),
    "cover-open": ("A cover is open", "Close the top cover of the printer.", "error"),
    "interlock-open": ("A cover is open", "Close the top cover of the printer.", "error"),
    "output-tray-missing": ("Paper output tray is closed",
                            "Open the paper output tray on the front of the printer and pull "
                            "out its extension, then press Resume/Cancel.", "error"),
    "output-area-full": ("Output tray is full",
                         "Take the printed pages off the output tray.", "warning"),
    "output-area-almost-full": ("Output tray is nearly full",
                                "Take the printed pages off the output tray.", "warning"),
    "marker-supply-low": ("Ink is running low",
                          "Printing still works. Get a replacement for the tank(s) marked "
                          "Low below.", "warning"),
    "marker-supply-empty": ("Ink has run out",
                            "Replace the tank(s) marked Empty below. Open the top cover, "
                            "press the tank's tab to release it, and click the new one in. "
                            "Its little lamp should light up.", "error"),
    "marker-supply-missing": ("An ink tank is missing or not recognized",
                              "Open the top cover and check every tank is pushed firmly into "
                              "its labelled slot. Each tank's lamp should be lit; a dark "
                              "lamp is the tank to reseat.", "error"),
    "marker-waste-almost-full": ("Ink absorber is nearly full",
                                 "The pad that catches waste ink is close to full. You can "
                                 "keep printing (press Resume/Cancel if it stops), but the "
                                 "printer will soon need servicing. Canon calls this "
                                 "support code 1700.", "warning"),
    "marker-waste-full": ("Ink absorber is full",
                          "The printer can't print until the waste-ink pad is replaced by a "
                          "Canon service centre (support code 5B00).", "error"),
    "paused": ("Printer is paused", "Press the Resume/Cancel button on the printer.", "warning"),
    "moving-to-paused": ("Printer is pausing", "", "info"),
    "stopped": ("Printer has stopped", "Check the lights on the printer.", "error"),
    "shutdown": ("Printer is shutting down", "", "warning"),
    "offline": ("Printer is offline", "Make sure it is turned on and connected to Wi-Fi.", "error"),
    "timed-out": ("Printer stopped responding", "Turn it off and on again.", "warning"),
    "connecting-to-device": ("Connecting to the printer...", "", "info"),
    "spool-area-full": ("Printer memory is full",
                        "Wait for current jobs to finish, or cancel them.", "warning"),
    "printer-restarted": ("Printer just restarted", "", "info"),
    "cleaner-life-almost-over": ("Maintenance needed soon", "", "warning"),
    "cleaner-life-over": ("Maintenance needed",
                          "The printer needs servicing.", "error"),
    "other": ("The printer reports a problem but doesn't say which one over the network",
              "Look at the printer: an orange flashing light usually means it's waiting "
              "for you (paper, cover, or a stuck sheet). Turning it off and on often "
              "clears it.", "error"),
}

INFO_ONLY = {"none", "printer-restarted", "connecting-to-device", "moving-to-paused"}

STATE_NAMES = {3: "idle", 4: "printing", 5: "stopped"}


def _first(attrs, key, default=None):
    v = attrs.get(key)
    if not v:
        return default
    return v[0]


def _parse_supply(s):
    """printer-supply values look like 'type=ink;level=50;colorantname=cyan;...'"""
    out = {}
    for part in str(s).split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip().lower()] = v.strip()
    return out


def describe_inks(attrs):
    names = attrs.get("marker-names") or []
    levels = attrs.get("marker-levels") or []
    colors = attrs.get("marker-colors") or []
    lows = attrs.get("marker-low-levels") or []
    types = attrs.get("marker-types") or []
    inks = []
    if names:
        for i, name in enumerate(names):
            inks.append({
                "name": str(name),
                "level": levels[i] if i < len(levels) else -1,
                "color": colors[i] if i < len(colors) else "",
                "low": lows[i] if i < len(lows) else 15,
                "type": types[i] if i < len(types) else "",
            })
    else:  # fall back to printer-supply / printer-supply-description
        supplies = attrs.get("printer-supply") or []
        descs = attrs.get("printer-supply-description") or []
        for i, s in enumerate(supplies):
            p = _parse_supply(s)
            if p.get("type", "ink") not in ("ink", "inkCartridge", "inkRibbon") and \
                    "ink" not in p.get("type", "").lower():
                continue
            try:
                lvl = int(p.get("level", -1))
                mx = int(p.get("maxcapacity", 100) or 100)
                if lvl >= 0 and mx > 0:
                    lvl = round(lvl * 100 / mx)
            except ValueError:
                lvl = -1
            inks.append({
                "name": str(descs[i]) if i < len(descs) else p.get("colorantname", "Ink"),
                "level": lvl, "color": "", "low": 15, "type": "ink",
            })
    for ink in inks:
        try:
            lvl = int(ink["level"])
        except (TypeError, ValueError):
            lvl = -1
        ink["level"] = lvl
        try:
            low = int(ink["low"])
        except (TypeError, ValueError):
            low = 15
        if lvl == -3:
            ink["status"], ink["label"] = "ok", "Some left"
        elif lvl < 0:
            ink["status"], ink["label"] = "unknown", "Not tracked"
        elif lvl == 0:
            ink["status"], ink["label"] = "empty", "Empty"
        elif lvl <= max(low, 1):
            ink["status"], ink["label"] = "low", "Low"
        else:
            ink["status"], ink["label"] = "ok", "%d%%" % lvl
        friendly = FRIENDLY_INKS.get(re.sub(r"[^a-z]", "", ink["name"].lower()))
        if friendly:
            ink["name"], ink["part"] = friendly
        else:
            ink["part"] = ""
        c = str(ink.get("color") or "")
        if friendly or "#" not in c:
            ink["color"] = guess_color(ink["name"])
        else:
            ink["color"] = c.split("#")[1][:6]
        ink["color"] = "#" + ink["color"]
    return inks


# Short marker names -> (friendly name, iP8720 cartridge to buy)
FRIENDLY_INKS = {
    "pgbk": ("Text Black", "PGI-250 PGBK"), "blackpgbk": ("Text Black", "PGI-250 PGBK"),
    "pgblack": ("Text Black", "PGI-250 PGBK"),
    "bk": ("Photo Black", "CLI-251 BK"), "black": ("Photo Black", "CLI-251 BK"),
    "blackbk": ("Photo Black", "CLI-251 BK"),
    "gy": ("Gray", "CLI-251 GY"), "gray": ("Gray", "CLI-251 GY"), "grey": ("Gray", "CLI-251 GY"),
    "c": ("Cyan", "CLI-251 C"), "cyan": ("Cyan", "CLI-251 C"),
    "m": ("Magenta", "CLI-251 M"), "magenta": ("Magenta", "CLI-251 M"),
    "y": ("Yellow", "CLI-251 Y"), "yellow": ("Yellow", "CLI-251 Y"),
}


def guess_color(name):
    n = name.lower()
    for key, hexv in (("text black", "111111"), ("photo black", "2b2b2b"), ("pgbk", "111111"),
                      ("pigment", "111111"),
                      ("gray", "8a8a8a"), ("grey", "8a8a8a"), ("gy", "8a8a8a"),
                      ("cyan", "12a4d9"), ("magenta", "d6337f"), ("yellow", "f2c811"),
                      ("black", "1a1a1a"), ("bk", "1a1a1a")):
        if key in n:
            return hexv
    return "777777"


def describe(attrs):
    """Build the status summary the web page shows."""
    state_code = _first(attrs, "printer-state", 3)
    state = STATE_NAMES.get(state_code, "unknown")
    reasons_raw = [str(r) for r in (attrs.get("printer-state-reasons") or []) if r]
    message = _first(attrs, "printer-state-message", "") or ""
    inks = describe_inks(attrs)

    problems = []
    seen = set()
    for r in reasons_raw:
        base, sev = r, None
        for suffix in ("-error", "-warning", "-report"):
            if r.endswith(suffix):
                base, sev = r[: -len(suffix)], suffix[1:]
                break
        if base in INFO_ONLY:
            continue
        title, fix, default_sev = REASONS.get(
            base, (base.replace("-", " ").capitalize(), "", "warning"))
        severity = {"error": "error", "warning": "warning", "report": "info"}.get(sev, default_sev)
        if base == "marker-supply-low":
            names = [i["name"] for i in inks if i["status"] == "low"]
            if names:
                title = "Ink is running low: " + ", ".join(names)
        if base == "marker-supply-empty":
            names = [i["name"] for i in inks if i["status"] == "empty"]
            if names:
                title = "Ink has run out: " + ", ".join(names)
        if title in seen:
            continue
        seen.add(title)
        problems.append({"title": title, "fix": fix, "severity": severity, "code": r})

    # Inks that are low/empty even if the printer didn't flag a reason.
    flagged = " ".join(p["code"] for p in problems)
    low = [i["name"] for i in inks if i["status"] == "low"]
    empty = [i["name"] for i in inks if i["status"] == "empty"]
    if empty and "marker-supply-empty" not in flagged:
        problems.append({"title": "Ink has run out: " + ", ".join(empty),
                         "fix": REASONS["marker-supply-empty"][1],
                         "severity": "error", "code": "marker-levels"})
    if low and "marker-supply-low" not in flagged:
        problems.append({"title": "Ink is running low: " + ", ".join(low),
                         "fix": REASONS["marker-supply-low"][1],
                         "severity": "warning", "code": "marker-levels"})
    untracked = [i["name"] for i in inks if i["status"] == "unknown"]
    if untracked:
        both = len(untracked) > 1
        problems.append({
            "title": "No level reading for %s" % " and ".join(
                [", ".join(untracked[:-1]), untracked[-1]] if both else untracked),
            "fix": ("The printer has stopped tracking %s. This happens after a refilled or "
                    "non-Canon tank is used, or after holding Resume/Cancel to get past an "
                    "\"ink has run out\" error. Printing still works, but you won't get a "
                    "warning before %s run%s dry, so watch for faded or missing color in "
                    "prints. Tracking comes back when you put in a new genuine Canon tank."
                    % ("these tanks" if both else "this tank", "they" if both else "it",
                       "" if both else "s")),
            "severity": "info", "code": "marker-levels"})

    rank = {"error": 0, "warning": 1, "info": 2}
    problems.sort(key=lambda p: rank.get(p["severity"], 3))

    if any(p["severity"] == "error" for p in problems) or state == "stopped":
        overall = "error"
        headline = problems[0]["title"] if problems else "The printer has stopped"
    elif state == "printing":
        overall = "printing"
        headline = "Printing..."
    elif any(p["severity"] == "warning" for p in problems):
        overall = "warning"
        headline = "Ready, with a heads-up"
    else:
        overall = "ok"
        headline = "Ready to print"

    return {
        "overall": overall,
        "headline": headline,
        "state": state,
        "message": message,
        "problems": problems,
        "inks": inks,
        "reasons_raw": reasons_raw,
        "model": _first(attrs, "printer-make-and-model", "") or "",
        "name": _first(attrs, "printer-info", "") or _first(attrs, "printer-name", "") or "",
        "accepting": _first(attrs, "printer-is-accepting-jobs", True),
        "queued": _first(attrs, "queued-job-count", 0),
        "firmware": _first(attrs, "printer-firmware-string-version", "") or "",
    }


# --------------------------------------------------------------------------
# Finding the printer on the network
# --------------------------------------------------------------------------

def parse_address(address):
    """Accept '192.168.1.5', 'Canon1234.local', 'host:631' or an ipp:// URI."""
    address = address.strip()
    if not address:
        raise ValueError("empty address")
    if "://" in address:
        u = urllib.parse.urlsplit(address)
        host = u.hostname or ""
        port = u.port or 631
        path = u.path if u.path and u.path != "/" else None
        if not host:
            raise ValueError("no host in %r" % address)
        return {"host": host, "port": port, "path": path}
    m = re.match(r"^\[?([^\]]+?)\]?(?::(\d+))?$", address)
    if not m or (address.count(":") > 1 and not address.startswith("[")):
        return {"host": address.strip("[]"), "port": 631, "path": None}
    return {"host": m.group(1), "port": int(m.group(2) or 631), "path": None}


def _discover_ippfind(timeout):
    exe = shutil.which("ippfind")
    if not exe:
        return []
    try:
        out = subprocess.run([exe, "_ipp._tcp", "-T", str(int(timeout))],
                             capture_output=True, text=True, timeout=timeout + 5).stdout
    except Exception:
        return []
    return [line.strip() for line in out.splitlines() if line.strip().startswith("ipp")]


def _dns_name(data, pos):
    labels = []
    jumped = False
    end = pos
    for _ in range(64):
        if pos >= len(data):
            break
        ln = data[pos]
        if ln == 0:
            pos += 1
            break
        if ln & 0xC0 == 0xC0:
            ptr = ((ln & 0x3F) << 8) | data[pos + 1]
            if not jumped:
                end = pos + 2
            jumped = True
            pos = ptr
            continue
        labels.append(data[pos + 1:pos + 1 + ln].decode("utf-8", "replace"))
        pos += 1 + ln
    if not jumped:
        end = pos
    return ".".join(labels), end


def _discover_mdns(timeout):
    """Minimal Bonjour (mDNS) browse for IPP printers, standard library only."""
    q = struct.pack(">HHHHHH", 0, 0, 1, 0, 0, 0)
    for label in ("_ipp", "_tcp", "local"):
        q += bytes([len(label)]) + label.encode()
    q += b"\x00" + struct.pack(">HH", 12, 1)
    ptrs, srv, txt, addr = set(), {}, {}, {}
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
        s.bind(("", 0))
        s.settimeout(0.3)
    except OSError:
        return []
    deadline = time.time() + timeout
    next_send = 0.0
    try:
        while time.time() < deadline:
            if time.time() >= next_send:
                try:
                    s.sendto(q, ("224.0.0.251", 5353))
                except OSError:
                    pass
                next_send = time.time() + 1.0
            try:
                data, _ = s.recvfrom(9000)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                _id, _fl, qd, an, ns, ar = struct.unpack(">HHHHHH", data[:12])
                pos = 12
                for _ in range(qd):
                    _, pos = _dns_name(data, pos)
                    pos += 4
                for _ in range(an + ns + ar):
                    name, pos = _dns_name(data, pos)
                    rtype, _cls, _ttl, rdlen = struct.unpack(">HHIH", data[pos:pos + 10])
                    pos += 10
                    rd = pos
                    pos += rdlen
                    if rtype == 12:
                        target, _ = _dns_name(data, rd)
                        if "_ipp._tcp" in target:
                            ptrs.add(target)
                    elif rtype == 33:
                        _pr, _w, port = struct.unpack(">HHH", data[rd:rd + 6])
                        host, _ = _dns_name(data, rd + 6)
                        srv[name] = (host, port)
                    elif rtype == 16:
                        d, p = {}, rd
                        while p < rd + rdlen:
                            ln = data[p]
                            item = data[p + 1:p + 1 + ln].decode("utf-8", "replace")
                            if "=" in item:
                                k, v = item.split("=", 1)
                                d[k.lower()] = v
                            p += 1 + ln
                        txt[name] = d
                    elif rtype == 1 and rdlen == 4:
                        addr[name] = socket.inet_ntoa(data[rd:rd + 4])
            except Exception:
                continue
    finally:
        s.close()
    uris = []
    for inst in ptrs:
        if inst not in srv:
            continue
        host, port = srv[inst]
        rp = txt.get(inst, {}).get("rp", "ipp/print")
        host = host.rstrip(".")
        uris.append("ipp://%s:%d/%s" % (host, port, rp.lstrip("/")))
    return uris


def discover_printers(timeout=4):
    uris = _discover_ippfind(timeout)
    if not uris:
        uris = _discover_mdns(timeout)
    found, seen = [], set()
    for uri in uris:
        if uri in seen:
            continue
        seen.add(uri)
        a = parse_address(uri)
        entry = {"uri": uri, "host": a["host"], "port": a["port"], "path": a["path"],
                 "model": ""}
        try:
            attrs, path = ipp_get_printer_attributes(a["host"], a["port"], a["path"], timeout=4)
            entry["model"] = _first(attrs, "printer-make-and-model", "") or ""
            entry["uuid"] = _first(attrs, "printer-uuid", "") or ""
            entry["path"] = path
        except IPPError:
            pass
        found.append(entry)
    found.sort(key=lambda e: (0 if "canon" in (e["model"] + e["uri"]).lower() else 1))
    return found


# --------------------------------------------------------------------------
# App state, polling and notifications
# --------------------------------------------------------------------------

BUSY_GRACE_SECONDS = 300          # "connection reset" counts as busy printing this long
STUCK_JOB_SECONDS = 180           # a job waiting this long on an idle printer is stuck
IDLE_REMINDER_DAYS = 10           # nudge to print after this many days unused
REDISCOVER_AFTER = 60             # unreachable this long -> look for it at a new address
REDISCOVER_EVERY = 300


# ---- this Mac's print queue (CUPS command-line tools) ----

def _run_cups(args, timeout=5):
    exe = shutil.which(args[0]) or (os.path.join("/usr/sbin", args[0])
                                    if os.path.exists(os.path.join("/usr/sbin", args[0])) else None)
    if not exe:
        return None
    env = dict(os.environ, LC_ALL="C", LANG="C")
    try:
        r = subprocess.run([exe] + list(args[1:]), capture_output=True, text=True,
                           timeout=timeout, env=env)
        return r
    except Exception:
        return None


def _lpstat_time(tokens):
    """lpstat prints dates like 'Sun Dec 21 10:00:00 2026' in the C locale."""
    try:
        return time.mktime(time.strptime(" ".join(tokens[-5:]), "%a %b %d %H:%M:%S %Y"))
    except (ValueError, OverflowError):
        return None


def parse_lpstat_jobs(text):
    jobs = []
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) < 3 or "-" not in parts[0]:
            continue
        jobs.append({"id": parts[0], "user": parts[1], "time": _lpstat_time(parts)})
    return jobs


def find_mac_queue(host, uuid="", dnssd_name=""):
    """Which print queue on this Mac sends to our printer?"""
    r = _run_cups(["lpstat", "-v"])
    if r is None or r.returncode != 0:
        return None
    queues = []
    for line in r.stdout.splitlines():
        m = re.match(r"device for (\S+?):\s*(\S+)", line.strip())
        if m:
            queues.append((m.group(1), urllib.parse.unquote(m.group(2)).lower()))
    keys = [k.lower() for k in (uuid.replace("urn:uuid:", ""), host, dnssd_name) if k]
    for name, uri in queues:
        if any(k in uri for k in keys):
            return name
    return queues[0][0] if len(queues) == 1 else None


def mac_queue_info(queue):
    info = {"queue": queue, "disabled": False, "jobs": [], "last_completed": None}
    if not queue:
        return info
    r = _run_cups(["lpstat", "-p", queue])
    if r is not None and r.returncode == 0:
        info["disabled"] = " disabled " in (" " + r.stdout + " ")
    r = _run_cups(["lpstat", "-o", queue])
    if r is not None:
        info["jobs"] = parse_lpstat_jobs(r.stdout)
    r = _run_cups(["lpstat", "-W", "completed", "-o", queue])
    if r is not None:
        times = [j["time"] for j in parse_lpstat_jobs(r.stdout) if j["time"]]
        info["last_completed"] = max(times) if times else None
    return info


def mac_has_print_job():
    r = _run_cups(["lpstat", "-o"])
    return bool(r is not None and r.stdout.strip())


def refresher_page_pdf():
    """A one-page PDF with bars of every ink, to keep the nozzles from drying out."""
    bars = [("0 0 0 1 k", "Black"), ("0 0 0 0.45 k", "Gray"), ("1 0 0 0 k", "Cyan"),
            ("0 1 0 0 k", "Magenta"), ("0 0 1 0 k", "Yellow"), ("0 1 1 0 k", "Red"),
            ("1 0 1 0 k", "Green"), ("1 1 0 0 k", "Blue")]
    ops = ["BT /F1 15 Tf 54 735 Td (Printer refresher page) Tj ET",
           "BT /F1 10 Tf 54 718 Td (Printing a little of every color now and then keeps the "
           "ink from drying in the print head.) Tj ET"]
    x = 54
    for color, label in bars:
        ops.append("%s %d 590 54 110 re f" % (color, x))
        ops.append("0 0 0 1 k BT /F1 8 Tf %d 578 Td (%s) Tj ET" % (x, label))
        x += 63
    stream = "\n".join(ops).encode("latin-1")
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out = b"%PDF-1.4\n"
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return out


def _ago_words(seconds):
    m = int(seconds // 60)
    if m < 1:
        return "under a minute"
    if m < 60:
        return "%d minute%s" % (m, "" if m == 1 else "s")
    h = m // 60
    return "%d hour%s" % (h, "" if h == 1 else "s")


def load_config():
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w") as f:
            json.dump(cfg, f, indent=2)
    except OSError as e:
        print("Could not save settings:", e)


def notify(title, text):
    if sys.platform != "darwin" or not shutil.which("osascript"):
        return

    def q(s):
        return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'
    script = "display notification %s with title %s sound name \"Ping\"" % (q(text), q(title))
    try:
        subprocess.run(["osascript", "-e", script], timeout=5,
                       capture_output=True)
    except Exception:
        pass


class App:
    def __init__(self, printer=None, notifications=True):
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.cfg = load_config()
        if printer:
            self.cfg["printer"] = parse_address(printer)
            save_config(self.cfg)
        self.notifications = notifications
        self.status = None          # last summary from describe()
        self.raw = {}               # last raw attributes
        self.error = None           # last connection error
        self.updated = None         # time of last successful read
        self.discovering = False
        self.candidates = []
        self.notified = set()
        self.fail_since = None      # when the current run of failed checks began
        self.fail_kind = None
        self.error_hint = ""
        self.mac_printing = False
        self.queue = {"queue": None, "disabled": False, "jobs": [], "last_completed": None}
        self.job_first_seen = {}
        self.last_rediscover = 0
        self.moved_note = None      # "found the printer at a new address" message
        self.moved_at = 0
        if "last_print" not in self.cfg:
            self.cfg["last_print"] = time.time()   # no history yet: start counting now
            save_config(self.cfg)

    # -- printer selection --
    def printer(self):
        return self.cfg.get("printer")

    def set_printer(self, entry):
        with self.lock:
            self.cfg["printer"] = {"host": entry["host"], "port": int(entry.get("port") or 631),
                                   "path": entry.get("path")}
            save_config(self.cfg)
            self.status, self.raw, self.error, self.updated = None, {}, None, None
            self.fail_since = self.fail_kind = None
            self.notified = set()
        self.wake.set()

    def discover(self, auto_pick=False):
        if self.discovering:
            return
        self.discovering = True
        try:
            found = discover_printers()
            self.candidates = found
            if auto_pick and not self.printer() and found:
                canon = [f for f in found if "canon" in (f["model"] + f["uri"]).lower()]
                if len(canon) == 1 or len(found) == 1:
                    self.set_printer((canon or found)[0])
        finally:
            self.discovering = False

    def rediscover_moved(self):
        """The printer stopped answering at its saved address. If the router gave it a
        new one, find it again by its permanent ID and switch over quietly."""
        uuid = self.cfg.get("printer_uuid")
        if not uuid or self.discovering:
            return
        self.discovering = True
        try:
            for e in discover_printers():
                if e.get("uuid") == uuid:
                    p = self.printer()
                    if (e["host"], e["port"]) != (p["host"], p.get("port", 631)):
                        with self.lock:
                            old = p["host"]
                            p.update({"host": e["host"], "port": e["port"],
                                      "path": e.get("path") or p.get("path")})
                            save_config(self.cfg)
                            self.moved_at = time.time()
                            self.moved_note = "Found the printer at its new address %s (was %s)." % (
                                e["host"], old)
                        print(self.moved_note)
                        self.wake.set()
                    return
        finally:
            self.discovering = False

    # -- polling --
    def poll_once(self):
        p = self.printer()
        if not p:
            return
        try:
            attrs, path = ipp_get_printer_attributes(p["host"], p.get("port", 631), p.get("path"))
            summary = describe(attrs)
            with self.lock:
                changed = False
                if p.get("path") != path:
                    p["path"] = path
                    changed = True
                uuid = _first(attrs, "printer-uuid", "")
                if uuid and self.cfg.get("printer_uuid") != uuid:
                    self.cfg["printer_uuid"] = uuid
                    changed = True
                dnssd = _first(attrs, "printer-dns-sd-name", "")
                if dnssd and self.cfg.get("printer_dnssd") != dnssd:
                    self.cfg["printer_dnssd"] = dnssd
                    changed = True
                if changed:
                    save_config(self.cfg)
                self.raw, self.status, self.error = attrs, summary, None
                self.updated = time.time()
                self.fail_since = self.fail_kind = None
                self.mac_printing = False
            if summary["state"] == "printing":
                self.saw_printing()
        except Exception as e:  # keep the last good status, show the error
            mac_printing = mac_has_print_job()
            with self.lock:
                self.error = str(e)
                self.error_hint = getattr(e, "hint", "")
                self.fail_kind = getattr(e, "kind", "error")
                if self.fail_since is None:
                    self.fail_since = time.time()
                self.mac_printing = mac_printing
            if self.busy():
                self.saw_printing()
            elif (time.time() - self.fail_since > REDISCOVER_AFTER
                  and time.time() - self.last_rediscover > REDISCOVER_EVERY):
                self.last_rediscover = time.time()
                threading.Thread(target=self.rediscover_moved, daemon=True).start()
        self.poll_queue()
        with self.lock:
            merged = self.compose(self.status) if self.status else None
        if merged:
            self.maybe_notify(merged)

    def poll_queue(self):
        p = self.printer() or {}
        q = find_mac_queue(p.get("host", ""), self.cfg.get("printer_uuid", ""),
                           self.cfg.get("printer_dnssd", ""))
        info = mac_queue_info(q)
        now = time.time()
        seen = {}
        for j in info["jobs"]:
            seen[j["id"]] = self.job_first_seen.get(j["id"], now)
            start = min(t for t in (j["time"], seen[j["id"]]) if t)
            j["age"] = max(0, now - start)
        with self.lock:
            self.job_first_seen = seen
            self.queue = info
            if info["last_completed"] and info["last_completed"] > self.cfg.get("last_print", 0):
                self.cfg["last_print"] = info["last_completed"]
                save_config(self.cfg)

    def saw_printing(self):
        with self.lock:
            if time.time() - self.cfg.get("last_print", 0) > 60:
                self.cfg["last_print"] = time.time()
                save_config(self.cfg)

    def busy(self):
        """True when a failed check almost certainly means "printer is busy printing".
        The iP8720 turns away status requests while it is receiving a print job."""
        if self.fail_since is None:
            return False
        if self.mac_printing:
            return True
        return self.fail_kind == "busy" and time.time() - self.fail_since < BUSY_GRACE_SECONDS

    def local_problems(self, st):
        """Problems found on this Mac rather than reported by the printer."""
        out = []
        q = self.queue
        jobs = q["jobs"]
        printer_error = st and any(x["severity"] == "error" for x in st["problems"])
        if q["queue"] and q["disabled"]:
            out.append({
                "title": "Printing is paused on this Mac",
                "fix": "macOS paused the print queue, usually after a problem. Nothing will "
                       "print until it's resumed." + (" %d job%s waiting." % (
                           len(jobs), "" if len(jobs) == 1 else "s") if jobs else ""),
                "severity": "error", "code": "mac-queue-paused",
                "action": {"label": "Resume printing", "url": "/api/queue/resume"}})
        elif jobs and not printer_error and not self.error and st and st["state"] == "idle":
            oldest = max(j["age"] for j in jobs)
            if oldest > STUCK_JOB_SECONDS:
                out.append({
                    "title": "A print job is stuck",
                    "fix": "%s waiting on this Mac for %s while the printer sits idle. "
                           "Clearing %s lets new prints go through (you can then print %s "
                           "again)." % ("1 job has been" if len(jobs) == 1
                                         else "%d jobs have been" % len(jobs),
                                         _ago_words(oldest),
                                         "it" if len(jobs) == 1 else "them",
                                         "it" if len(jobs) == 1 else "them"),
                    "severity": "error", "code": "mac-queue-stuck",
                    "action": {"label": "Clear stuck jobs", "url": "/api/queue/clear"}})
        idle_days = (time.time() - self.cfg.get("last_print", time.time())) / 86400
        if idle_days >= IDLE_REMINDER_DAYS:
            out.append({
                "title": "The printer hasn't been used in a while",
                "fix": "Nothing has printed in %d days. Inkjet nozzles can dry out and clog "
                       "when unused, so print something in color now and then." % idle_days,
                "severity": "warning", "code": "idle-reminder",
                "action": {"label": "Print a color refresher page", "url": "/api/testpage"}
                if q["queue"] else None})
        if self.cfg.get("updated_to") == VERSION and \
                time.time() - self.cfg.get("updated_at", 0) < 86400:
            out.append({"title": "The dashboard updated itself",
                        "fix": "Now running version %s." % VERSION,
                        "severity": "info", "code": "updated"})
        if self.moved_note and time.time() - self.moved_at < 86400:
            out.append({"title": "The printer's address changed",
                        "fix": self.moved_note + " The dashboard switched over by itself.",
                        "severity": "info", "code": "moved"})
        return out

    def compose(self, st):
        """The printer's own status plus problems found on this Mac."""
        if not st:
            return st
        extra = self.local_problems(st)
        if not extra:
            return st
        st = dict(st)
        rank = {"error": 0, "warning": 1, "info": 2}
        st["problems"] = sorted(extra + st["problems"], key=lambda x: rank.get(x["severity"], 3))
        if st["overall"] != "printing":
            if any(x["severity"] == "error" for x in st["problems"]):
                st["overall"] = "error"
                st["headline"] = st["problems"][0]["title"]
            elif st["overall"] == "ok" and any(x["severity"] == "warning" for x in st["problems"]):
                st["overall"] = "warning"
                st["headline"] = "Ready, with a heads-up"
        return st

    def maybe_notify(self, summary):
        current = {p["title"] for p in summary["problems"] if p["severity"] in ("error", "warning")}
        new = current - self.notified
        self.notified = current
        if self.notifications:
            for p in summary["problems"]:
                if p["title"] in new:
                    notify("Printer: " + p["title"], p["fix"] or "Open the dashboard for details.")

    # -- actions from the dashboard buttons --
    def clear_jobs(self):
        jobs = list(self.queue["jobs"])
        if not jobs:
            return "There's nothing waiting to print."
        r = _run_cups(["cancel"] + [j["id"] for j in jobs])
        self.wake.set()
        if r is None or r.returncode != 0:
            return "Couldn't clear the jobs: %s" % ((r and (r.stderr or r.stdout).strip()) or
                                                     "the cancel command isn't available")
        return "Cleared %d job%s." % (len(jobs), "" if len(jobs) == 1 else "s")

    def resume_queue(self):
        q = self.queue["queue"]
        if not q:
            return "Couldn't find this printer's queue on this Mac."
        r = _run_cups(["cupsenable", q])
        self.wake.set()
        if r is None or r.returncode != 0:
            return ("Couldn't resume it from here (%s). Open System Settings > Printers & "
                    "Scanners, click the printer, then Printer Queue > Resume."
                    % ((r and (r.stderr or r.stdout).strip()) or "command not available"))
        return "Printing resumed."

    def print_refresher(self):
        q = self.queue["queue"]
        if not q:
            return "Couldn't find this printer's queue on this Mac."
        path = os.path.join(os.path.expanduser("~"), ".printer_dashboard_refresher.pdf")
        with open(path, "wb") as f:
            f.write(refresher_page_pdf())
        r = _run_cups(["lp", "-d", q, "-t", "Printer refresher page", path])
        self.wake.set()
        if r is None or r.returncode != 0:
            return "Couldn't send the page: %s" % ((r and (r.stderr or r.stdout).strip()) or
                                                   "the lp command isn't available")
        return "Sent a one-page color refresher to the printer."

    def run_poller(self):
        while True:
            self.poll_once()
            self.wake.wait(POLL_SECONDS)
            self.wake.clear()

    def snapshot(self):
        with self.lock:
            return {
                "printer": self.printer(),
                "status": self.compose(self.status),
                "error": self.error,
                "updated": self.updated,
                "discovering": self.discovering,
                "candidates": self.candidates,
                "raw": {k: v for k, v in sorted(self.raw.items())},
                "poll_seconds": POLL_SECONDS,
                "version": VERSION,
                "updates": bool(self.cfg.get("update_url") or UPDATE_URL),
                "busy": self.busy(),
                "fail_since": self.fail_since,
                "error_hint": self.error_hint if self.error else "",
                "queue": self.queue,
                "last_print": self.cfg.get("last_print"),
            }


# --------------------------------------------------------------------------
# Web server
# --------------------------------------------------------------------------

PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Printer</title>
<style>
  :root {
    --bg: #f5f5f7; --card: #ffffff; --text: #1d1d1f; --muted: #6e6e73; --line: #e5e5ea;
    --ok: #1f9d55; --ok-bg: #e8f6ee; --warn: #b26a00; --warn-bg: #fff4e0;
    --err: #c62828; --err-bg: #fdecea; --info: #0a66c2; --info-bg: #e8f1fb;
    --off: #6e6e73; --off-bg: #eeeef0;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #161618; --card: #232326; --text: #f2f2f7; --muted: #a1a1a6; --line: #38383c;
      --ok: #4cd182; --ok-bg: #18301f; --warn: #ffb340; --warn-bg: #3a2a10;
      --err: #ff6b6b; --err-bg: #3d1a1a; --info: #64a8ff; --info-bg: #15263d;
      --off: #a1a1a6; --off-bg: #2c2c30;
    }
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--text);
         font: 16px/1.45 -apple-system, BlinkMacSystemFont, "SF Pro Text", "Helvetica Neue", sans-serif; }
  main { max-width: 760px; margin: 0 auto; padding: 32px 20px 48px; }
  header { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; margin-bottom: 18px; }
  h1 { font-size: 22px; margin: 0; font-weight: 650; }
  .sub { color: var(--muted); font-size: 14px; }
  .card { background: var(--card); border-radius: 16px; padding: 22px 24px; margin-bottom: 16px;
          box-shadow: 0 1px 2px rgba(0,0,0,.06); }
  .status { display: flex; gap: 18px; align-items: center; }
  .dot { width: 54px; height: 54px; border-radius: 50%; flex: none; display: grid; place-items: center;
         font-size: 26px; font-weight: 700; color: #fff; }
  .status h2 { margin: 0 0 2px; font-size: 26px; font-weight: 700; line-height: 1.2; }
  .status p { margin: 0; color: var(--muted); }
  .s-ok .dot { background: var(--ok); }      .s-ok { background: var(--ok-bg); }
  .s-printing .dot { background: var(--info); } .s-printing { background: var(--info-bg); }
  .s-warning .dot { background: var(--warn); }  .s-warning { background: var(--warn-bg); }
  .s-error .dot { background: var(--err); }   .s-error { background: var(--err-bg); }
  .s-off .dot { background: var(--off); }     .s-off { background: var(--off-bg); }
  .s-printing .dot { animation: pulse 1.4s ease-in-out infinite; }
  @keyframes pulse { 50% { opacity: .55; } }
  h3 { margin: 0 0 14px; font-size: 15px; text-transform: uppercase; letter-spacing: .04em; color: var(--muted); font-weight: 600; }
  .problem { padding: 14px 0; border-top: 1px solid var(--line); display: flex; gap: 12px; }
  .problem:first-of-type { border-top: 0; padding-top: 0; }
  .tag { flex: none; font-size: 12px; font-weight: 700; padding: 2px 8px; border-radius: 99px; height: fit-content; margin-top: 2px; }
  .tag.error { background: var(--err-bg); color: var(--err); }
  .tag.warning { background: var(--warn-bg); color: var(--warn); }
  .tag.info { background: var(--info-bg); color: var(--info); }
  .problem b { display: block; font-size: 17px; }
  .problem span { color: var(--muted); }
  .problem button { margin-top: 10px; display: block; }
  #toast { position: fixed; left: 50%; bottom: 24px; transform: translateX(-50%); background: var(--text);
           color: var(--bg); padding: 10px 18px; border-radius: 12px; font-size: 15px; opacity: 0;
           transition: opacity .3s; pointer-events: none; max-width: 90vw; }
  #toast.show { opacity: .95; }
  .job { display: flex; justify-content: space-between; padding: 8px 0; border-top: 1px solid var(--line); }
  .job:first-child { border-top: 0; }
  .inks { display: grid; grid-template-columns: repeat(auto-fit, minmax(84px, 1fr)); gap: 14px; }
  .ink { text-align: center; }
  .tank { position: relative; height: 150px; border-radius: 12px; background: var(--off-bg);
          overflow: hidden; border: 1px solid var(--line); }
  .fill { position: absolute; left: 0; right: 0; bottom: 0; transition: height .6s ease; }
  @media (prefers-color-scheme: dark) {
    .tank { background: #1b1b1e; border-color: #4a4a50; }
    .fill { box-shadow: inset 0 1px 0 rgba(255,255,255,.18); }
  }
  .ink .nm { font-weight: 600; margin-top: 8px; font-size: 14px; }
  .ink .lv { font-size: 13px; color: var(--muted); }
  .ink .pt { font-size: 11px; color: var(--muted); opacity: .8; }
  .ink.low .lv { color: var(--warn); font-weight: 700; }
  .ink.empty .lv { color: var(--err); font-weight: 700; }
  .ink.unknown .fill { background: repeating-linear-gradient(45deg, transparent 0 6px, var(--line) 6px 12px) !important; height: 100% !important; }
  .muted { color: var(--muted); font-size: 14px; }
  .row { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
  input[type=text] { flex: 1; min-width: 200px; font: inherit; padding: 10px 12px; border-radius: 10px;
         border: 1px solid var(--line); background: var(--bg); color: var(--text); }
  button { font: inherit; font-weight: 600; padding: 10px 16px; border-radius: 10px; border: 0;
           background: var(--info); color: #fff; cursor: pointer; }
  button.secondary { background: var(--off-bg); color: var(--text); }
  button:disabled { opacity: .5; cursor: default; }
  .cand { display: flex; justify-content: space-between; align-items: center; gap: 12px;
          padding: 12px 0; border-top: 1px solid var(--line); }
  .cand:first-child { border-top: 0; }
  .tip { display: flex; gap: 12px; align-items: flex-start; margin-top: 18px; padding: 14px 16px;
         background: var(--info-bg); border-radius: 12px; }
  .tip svg { flex: none; width: 22px; height: 22px; color: var(--info); margin-top: 1px; }
  .tip b { display: block; font-size: 14px; margin-bottom: 2px; }
  .tip p { margin: 0; font-size: 14px; color: var(--muted); }
  .meta { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 14px 18px; }
  .meta dt { font-size: 12px; text-transform: uppercase; letter-spacing: .04em; color: var(--muted); font-weight: 600; }
  .meta dd { margin: 3px 0 0; font-size: 15px; font-weight: 600; font-variant-numeric: tabular-nums; }
  .meta dd small { display: block; font-weight: 400; color: var(--muted); font-size: 13px; }
  .errline { margin: 14px 0 0; padding: 12px 14px; border-radius: 10px; background: var(--warn-bg);
             color: var(--text); font-size: 14px; line-height: 1.5; }
  .errline b { color: var(--warn); }
  .actions { display: flex; gap: 10px; flex-wrap: wrap; margin-top: 18px; padding-top: 18px;
             border-top: 1px solid var(--line); }
  .pill { display: inline-flex; align-items: center; gap: 8px; background: var(--off-bg); color: var(--text);
          font-size: 14px; padding: 9px 14px; }
  .pill svg { width: 16px; height: 16px; }
  .pill:hover:not(:disabled) { filter: brightness(.96); }
  details.tech { margin-top: 16px; border-top: 1px solid var(--line); padding-top: 14px; }
  details.tech summary { list-style: none; cursor: pointer; display: flex; align-items: center; gap: 8px;
                         font-weight: 600; font-size: 15px; }
  details.tech summary::-webkit-details-marker { display: none; }
  details.tech summary .chev { transition: transform .2s; color: var(--muted); }
  details.tech[open] summary .chev { transform: rotate(90deg); }
  details.tech summary small { font-weight: 400; color: var(--muted); font-size: 13px; margin-left: auto; }
  .techintro { margin: 12px 0 14px; font-size: 14px; color: var(--muted); }
  .kv { display: grid; grid-template-columns: max-content 1fr; gap: 6px 16px; align-items: baseline; font-size: 14px; margin: 0 0 14px; }
  .kv dt { color: var(--muted); }
  .kv dd { margin: 0; font-family: ui-monospace, "SF Mono", Menlo, monospace; font-size: 13px; overflow-wrap: anywhere; }
  .rawhead { display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; }
  .rawhead span { font-size: 12px; text-transform: uppercase; letter-spacing: .04em; color: var(--muted); font-weight: 600; }
  pre { font: 12px/1.5 ui-monospace, "SF Mono", Menlo, monospace; overflow: auto; max-height: 360px;
        background: var(--bg); padding: 12px 14px; border-radius: 10px; margin: 0; }
  a { color: var(--info); cursor: pointer; text-decoration: none; }
  footer { display: flex; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
  .hidden { display: none; }
</style>
</head>
<body>
<main>
  <header>
    <h1 id="title">Printer</h1>
    <span class="sub" id="model"></span>
  </header>

  <section class="card status s-off" id="statusCard">
    <div class="dot" id="dot">…</div>
    <div>
      <h2 id="headline">Connecting…</h2>
      <p id="detail"></p>
      <button id="heroBtn" class="hidden" style="margin-top:12px"></button>
    </div>
  </section>

  <section class="card hidden" id="problemsCard">
    <h3 id="problemsHead">Also worth knowing</h3>
    <div id="problems"></div>
  </section>

  <section class="card hidden" id="queueCard">
    <h3 id="queueHead">Waiting to print</h3>
    <div id="jobs"></div>
    <div class="row" style="margin-top:12px"><button class="secondary" id="clearBtn">Cancel all waiting jobs</button></div>
  </section>

  <section class="card hidden" id="inksCard">
    <h3>Ink</h3>
    <div class="inks" id="inks"></div>
    <div class="tip">
      <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M12 2.5c-.3 0-.6.2-.8.4C9.4 5.3 5.5 10.6 5.5 14.5a6.5 6.5 0 0 0 13 0c0-3.9-3.9-9.2-5.7-11.6-.2-.2-.5-.4-.8-.4Zm-3 12.2c.4 0 .8.3.8.8a2.2 2.2 0 0 0 2.2 2.2.8.8 0 0 1 0 1.6 3.8 3.8 0 0 1-3.8-3.8c0-.5.4-.8.8-.8Z"/></svg>
      <div><b>About these levels</b>
        <p>Canon measures ink in rough steps, so read these as estimates rather than exact amounts.
        When a tank says <strong>Low</strong>, it's a good time to order a spare.</p></div>
    </div>
  </section>

  <section class="card hidden" id="setupCard">
    <h3>Find your printer</h3>
    <div id="candidates"></div>
    <p class="muted" id="discoverMsg"></p>
    <div class="row" style="margin-top:10px">
      <input type="text" id="addr" placeholder="Printer IP address or name, e.g. 192.168.1.45">
      <button id="useBtn">Use this address</button>
      <button class="secondary" id="scanBtn">Search again</button>
    </div>
  </section>

  <section class="card">
    <h3>Connection</h3>
    <dl class="meta">
      <div><dt>Printer</dt><dd id="mHost">–</dd></div>
      <div><dt id="mCheckedLabel">Last checked</dt><dd id="mChecked">–</dd></div>
      <div><dt>Last print</dt><dd id="mPrint">–</dd></div>
      <div><dt>Dashboard</dt><dd id="mVersion">–</dd></div>
    </dl>
    <p class="errline hidden" id="mError"></p>
    <div class="actions">
      <button class="pill hidden" id="updateBtn"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 12a8 8 0 1 1-2.3-5.7"/><path d="M20 4v5h-5"/></svg>Check for updates</button>
      <button class="pill" id="changeBtn"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 9V3h12v6"/><rect x="3" y="9" width="18" height="8" rx="2"/><path d="M7 14h10v7H7z"/></svg>Change printer</button>
    </div>
    <details class="tech" id="tech">
      <summary><svg class="chev" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m9 6 6 6-6 6"/></svg>Technical details<small>For troubleshooting</small></summary>
      <p class="techintro">This is exactly what the printer reported, before the dashboard turned it into
        plain English. You won't need it day to day. If the dashboard ever shows something confusing or wrong,
        copy this and share it so the cause can be tracked down.</p>
      <dl class="kv" id="kv"></dl>
      <div class="rawhead"><span>Everything the printer sent</span><button class="pill" id="copyBtn">Copy</button></div>
      <pre id="raw"></pre>
    </details>
  </section>
</main>
<div id="toast"></div>
<script>
const $ = id => document.getElementById(id);
function mins(sec) { const m = Math.floor(sec/60); return m < 1 ? "under a minute" : m < 60 ? m + " min" : Math.floor(m/60) + " hr " + (m%60) + " min"; }
function toast(msg) { const t = $("toast"); t.textContent = msg; t.classList.add("show"); clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove("show"), 5000); }
async function act(btn, url) {
  btn.disabled = true;
  try { const r = await post(url); toast(r.message || "Done."); }
  catch (e) { toast("That didn't work. Is the dashboard still running?"); }
  setTimeout(() => { btn.disabled = false; refresh(); }, 1500);
}
let showSetup = false;
let lastData = null;

function esc(s) { return String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c])); }

function cap(s) { return s ? s[0].toUpperCase() + s.slice(1) : s; }
function lastPrint(t) {
  const days = Math.floor((Date.now()/1000 - t) / 86400);
  return days < 1 ? "today" : days === 1 ? "yesterday" : days + " days ago";
}
function ago(t) {
  if (!t) return "never";
  const s = Math.round(Date.now()/1000 - t);
  if (s < 5) return "just now";
  if (s < 60) return s + " seconds ago";
  if (s < 3600) return Math.round(s/60) + " min ago";
  return new Date(t*1000).toLocaleTimeString();
}

function render(d) {
  lastData = d;
  const st = d.status, p = d.printer;
  const needSetup = !p || showSetup;
  $("setupCard").classList.toggle("hidden", !needSetup);

  // Status card
  let cls = "s-off", icon = "?", headline = "Not connected", detail = "";
  if (!p) {
    headline = d.discovering ? "Looking for your printer…" : "Choose your printer";
    detail = d.discovering ? "Searching your Wi-Fi network. This takes a few seconds." : "Pick it from the list below, or type its address.";
    icon = d.discovering ? "…" : "?";
  } else if (d.error && d.busy) {
    cls = "s-printing"; icon = "⎙";
    headline = "Printing…";
    detail = "The printer doesn't answer status checks while it's printing. This page will catch up when the job finishes.";
  } else if (d.error) {
    cls = "s-off"; icon = "!";
    const long = d.fail_since && (Date.now()/1000 - d.fail_since) > 300;
    headline = long ? "The printer isn't answering" : "Can't reach the printer";
    detail = (long ? (d.error_hint ? "If its power light is on, the problem is probably on this Mac's side. See Connection below. "
                                   : "If its power light is on, turn it off and on again. ")
                   : "Is it switched on and connected to Wi-Fi? ")
           + (st ? "Showing the last known status from " + ago(d.updated) + "." : "");
  } else if (st) {
    cls = "s-" + st.overall;
    icon = {ok: "✓", printing: "⎙", warning: "!", error: "✕"}[st.overall] || "?";
    headline = st.headline;
    detail = st.overall === "error" ? (st.problems[0] && st.problems[0].fix) || st.message
           : st.state === "printing" ? (st.message || "Your document is printing.")
           : st.overall === "warning" ? "It can print, but see below."
           : (st.problems.length ? "Nothing urgent. There's a note below." : "Nothing needs your attention.");
  }
  $("statusCard").className = "card status " + cls;
  $("dot").textContent = icon;
  $("headline").textContent = headline;
  $("detail").textContent = detail;
  const heroAction = (p && !d.error && st && st.overall === "error" && st.problems[0]) ? st.problems[0].action : null;
  $("heroBtn").classList.toggle("hidden", !heroAction);
  if (heroAction && !$("heroBtn").disabled) {
    $("heroBtn").textContent = heroAction.label;
    $("heroBtn").onclick = () => act($("heroBtn"), heroAction.url);
  }
  document.title = (st && !d.error ? (st.overall === "ok" ? "✓ " : st.overall === "error" ? "✕ " : "! ") : "") + "Printer";

  // Header
  $("title").textContent = (st && st.name) || "Printer";
  $("model").textContent = (st && st.model && st.model !== st.name) ? st.model : "";

  // Problems
  let probs = (st && st.problems) || [];
  if (st && st.overall === "error" && !d.error && probs.length && probs[0].title === st.headline) probs = probs.slice(1);
  $("problemsCard").classList.toggle("hidden", probs.length === 0);
  $("problemsHead").textContent = (st && st.overall === "error") ? "Also worth knowing"
    : probs.every(x => x.severity === "info") ? "Good to know" : "What needs attention";
  $("problems").innerHTML = probs.map(pr => `
    <div class="problem">
      <span class="tag ${esc(pr.severity)}">${pr.severity === "error" ? "Fix now" : pr.severity === "warning" ? "Heads-up" : "Info"}</span>
      <div><b>${esc(pr.title)}</b><span>${esc(pr.fix)}</span>
      ${pr.action ? `<button data-url="${esc(pr.action.url)}">${esc(pr.action.label)}</button>` : ""}</div>
    </div>`).join("");
  $("problems").querySelectorAll("button[data-url]").forEach(b => b.onclick = () => act(b, b.dataset.url));

  // This Mac's print queue
  const q = d.queue || {jobs: []};
  $("queueCard").classList.toggle("hidden", !q.jobs.length);
  $("queueHead").textContent = q.jobs.length === 1 ? "Waiting to print on this Mac" : `${q.jobs.length} jobs waiting on this Mac`;
  $("jobs").innerHTML = q.jobs.map(j => `<div class="job"><span>Job ${esc(j.id.split("-").pop())}</span>
      <span class="muted">waiting ${esc(mins(j.age))}</span></div>`).join("");

  // Inks
  const inks = (st && st.inks) || [];
  $("inksCard").classList.toggle("hidden", inks.length === 0);
  $("inks").innerHTML = inks.map(i => {
    const h = i.level >= 0 ? Math.max(i.level, i.level > 0 ? 4 : 0) : (i.level === -3 ? 50 : 0);
    return `<div class="ink ${esc(i.status)}">
      <div class="tank"><div class="fill" style="height:${h}%;background:${esc(i.color)}"></div></div>
      <div class="nm">${esc(i.name)}</div><div class="lv">${esc(i.label)}</div>
      ${i.part ? `<div class="pt">${esc(i.part)}</div>` : ""}</div>`;
  }).join("");

  // Setup
  const c = d.candidates || [];
  $("candidates").innerHTML = c.map((x, k) => `
    <div class="cand"><div><b>${esc(x.model || "Printer")}</b><div class="muted">${esc(x.host)}</div></div>
    <button data-k="${k}">Use this one</button></div>`).join("");
  $("candidates").querySelectorAll("button").forEach(b => b.onclick = () => choose(c[+b.dataset.k]));
  $("discoverMsg").textContent = d.discovering ? "Searching…" :
     (c.length ? "" : "No printers found automatically. Type the printer's IP address (print a network settings page, or check your router's device list).");
  $("scanBtn").disabled = d.discovering;

  // Footer
  $("mHost").innerHTML = p ? `${esc(p.host)}<small>${esc((st && st.model) || "")}</small>` : "Not chosen yet";
  const failing = !!(d.error && !d.busy);
  $("mCheckedLabel").textContent = failing ? "Last reached" : "Last checked";
  $("mChecked").innerHTML = p ? `${esc(d.updated ? cap(ago(d.updated)) : "Not yet")}<small>${failing ? "retrying every " + d.poll_seconds + " sec" : "every " + d.poll_seconds + " seconds"}</small>` : "–";
  $("mPrint").innerHTML = d.last_print ? `${esc(cap(lastPrint(d.last_print)))}<small>seen by this Mac</small>` : "–";
  $("mVersion").innerHTML = `${esc(d.version)}<small>${d.updates ? "updates itself daily" : "manual updates"}</small>`;
  $("mError").classList.toggle("hidden", !(d.error && !d.busy));
  $("mError").innerHTML = failing ? `<b>What to check:</b> ${esc(d.error_hint || "Make sure the printer is switched on and connected to Wi-Fi, then turn it off and on again.")}<br><span style="opacity:.75">Error: ${esc(d.error)}</span>` : "";
  $("updateBtn").classList.toggle("hidden", !d.updates);
  const kv = [["Dashboard version", d.version]];
  if (st) {
    kv.push(["Printer state", st.state], ["Reported reasons", st.reasons_raw.join(", ") || "none"]);
    if (st.message) kv.push(["Printer message", st.message]);
    if (st.firmware) kv.push(["Firmware", st.firmware]);
  }
  if (d.queue && d.queue.queue) kv.push(["Mac print queue", d.queue.queue + (d.queue.disabled ? " (paused)" : "")]);
  $("kv").innerHTML = kv.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("");
  $("raw").textContent = Object.keys(d.raw || {}).length ? JSON.stringify(d.raw, null, 1) : "No data yet.";
}

async function refresh() {
  try { render(await (await fetch("/api/status")).json()); }
  catch (e) { $("headline").textContent = "The dashboard program has stopped";
              $("detail").textContent = "The dashboard program isn't running. Restarting your Mac starts it again (or run it from Terminal).";
              $("statusCard").className = "card status s-off"; $("dot").textContent = "!"; }
}
async function post(url, body) {
  const r = await fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body || {})});
  return r.json();
}
async function choose(entry) { showSetup = false; await post("/api/printer", entry); refresh(); }
$("useBtn").onclick = async () => {
  const a = $("addr").value.trim(); if (!a) return;
  const r = await post("/api/printer", {address: a});
  if (r.error) alert(r.error); else { showSetup = false; refresh(); }
};
$("addr").addEventListener("keydown", e => { if (e.key === "Enter") $("useBtn").click(); });
$("clearBtn").onclick = () => { if (confirm("Cancel everything waiting to print on this Mac?")) act($("clearBtn"), "/api/queue/clear"); };
$("updateBtn").onclick = () => act($("updateBtn"), "/api/update");
$("copyBtn").onclick = async () => {
  const text = $("kv").innerText + "\n\n" + $("raw").textContent;
  try { await navigator.clipboard.writeText(text); toast("Copied. Paste it wherever you need it."); }
  catch (e) { toast("Couldn't copy automatically. Select the text and press ⌘C."); }
};
$("scanBtn").onclick = async () => { await post("/api/discover"); refresh(); };
$("changeBtn").onclick = () => { showSetup = !showSetup; if (showSetup && !(lastData && lastData.candidates.length)) post("/api/discover"); if (lastData) render(lastData); };

refresh();
setInterval(refresh, 3000);
</script>
</body>
</html>
"""


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code, body, ctype):
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj, default=str), "application/json")

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                self._send(200, PAGE, "text/html; charset=utf-8")
            elif self.path == "/api/status":
                self._json(app.snapshot())
            else:
                self._send(404, "Not found", "text/plain")

        def do_POST(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            except ValueError:
                body = {}
            if self.path == "/api/printer":
                try:
                    if body.get("address"):
                        entry = parse_address(body["address"])
                    else:
                        entry = {"host": body["host"], "port": body.get("port") or 631,
                                 "path": body.get("path")}
                except (KeyError, ValueError) as e:
                    return self._json({"error": "That address doesn't look right (%s)." % e}, 400)
                app.set_printer(entry)
                return self._json({"ok": True})
            actions = {"/api/queue/clear": app.clear_jobs,
                       "/api/queue/resume": app.resume_queue,
                       "/api/testpage": app.print_refresher,
                       "/api/update": lambda: update_now(app)}
            if self.path in actions:
                try:
                    msg = actions[self.path]()
                except Exception as e:
                    msg = "That didn't work: %s" % e
                return self._json({"message": msg})
            if self.path == "/api/discover":
                threading.Thread(target=app.discover, daemon=True).start()
                time.sleep(0.1)
                return self._json({"ok": True})
            self._send(404, "Not found", "text/plain")

    return Handler


# --------------------------------------------------------------------------
# Autostart (macOS LaunchAgent)
# --------------------------------------------------------------------------

AGENT_LABEL = "com.local.printer-dashboard"
AGENT_PLIST = os.path.expanduser("~/Library/LaunchAgents/%s.plist" % AGENT_LABEL)
INSTALL_DIR = os.path.expanduser("~/Library/Application Support/Printer Dashboard")
INSTALLED_SCRIPT = os.path.join(INSTALL_DIR, "printer_dashboard.py")
LOG_PATH = os.path.expanduser("~/Library/Logs/printer-dashboard.log")


def _dashboard_running(port):
    try:
        with _no_proxy_opener.open("http://127.0.0.1:%d/api/status" % port, timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def _launchctl(*args):
    return subprocess.run(["launchctl"] + list(args), capture_output=True, text=True)


def install_autostart(port, extra_args):
    import plistlib
    if sys.platform != "darwin":
        print("Autostart setup only works on a Mac.")
        return 1
    domain = "gui/%d" % os.getuid()
    # Stop an older background copy, if any, so we can replace it.
    _launchctl("bootout", domain + "/" + AGENT_LABEL)
    time.sleep(1)
    if _dashboard_running(port):
        print("The dashboard is already running in another Terminal window.\n"
              "Go to that window, press Ctrl+C to stop it, then run this command again.")
        return 1

    os.makedirs(INSTALL_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(AGENT_PLIST), exist_ok=True)
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    src = os.path.abspath(__file__)
    if src != os.path.abspath(INSTALLED_SCRIPT):
        shutil.copyfile(src, INSTALLED_SCRIPT)

    args = [sys.executable, INSTALLED_SCRIPT, "--no-browser", "--port", str(port)] + extra_args
    plist = {
        "Label": AGENT_LABEL,
        "ProgramArguments": args,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,
        "ProcessType": "Background",
        "StandardOutPath": LOG_PATH,
        "StandardErrorPath": LOG_PATH,
    }
    with open(AGENT_PLIST, "wb") as f:
        plistlib.dump(plist, f)

    r = _launchctl("bootstrap", domain, AGENT_PLIST)
    if r.returncode != 0:
        r2 = _launchctl("load", "-w", AGENT_PLIST)   # older macOS fallback
        if r2.returncode != 0:
            print("macOS refused to start the background service:\n", r.stderr or r2.stderr)
            return 1

    print("Starting the dashboard in the background...")
    for _ in range(20):
        if _dashboard_running(port):
            break
        time.sleep(0.5)
    else:
        print("It didn't start. Details are in %s" % LOG_PATH)
        return 1

    url = "http://localhost:%d" % port
    print("\nDone. The printer dashboard now runs in the background and starts")
    print("automatically when you log in. You can close this Terminal window.")
    print("\nIt's at %s. Opening it now so you can add the Dock icon." % url)
    print("(If macOS asks whether python3 may find devices on your local network,")
    print(" click Allow. Otherwise it can't see the printer.)")
    print("\nThe copy in your Downloads folder isn't needed any more; it was copied to")
    print("  %s" % INSTALLED_SCRIPT)
    print("To turn autostart off later:  python3 \"%s\" --uninstall" % INSTALLED_SCRIPT)
    webbrowser.open(url)
    return 0


def uninstall_autostart():
    if sys.platform != "darwin":
        print("Nothing to remove (autostart only exists on a Mac).")
        return 0
    _launchctl("bootout", "gui/%d/%s" % (os.getuid(), AGENT_LABEL))
    _launchctl("unload", "-w", AGENT_PLIST)
    try:
        os.remove(AGENT_PLIST)
    except OSError:
        pass
    print("Autostart is off and the background dashboard has stopped.")
    print("Your settings are kept. To use it again, run it with python3 as before.")
    return 0


# --------------------------------------------------------------------------
# Self-update: fetch the newest version from UPDATE_URL once a day
# --------------------------------------------------------------------------

def _version_tuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v))


def is_installed_copy():
    return os.path.abspath(__file__) == os.path.abspath(INSTALLED_SCRIPT)


def fetch_update(url, token=None):
    """Download the published file. Returns (version, text) or raises IPPError.
    With a token (needed for a private GitHub repository) it goes through GitHub's API."""
    headers = {"User-Agent": "printer-dashboard-updater", "Cache-Control": "no-cache"}
    m = re.match(r"https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/([^/]+)/(.+)$", url)
    if token and m:
        owner, repo, branch, path = m.groups()
        url = "https://api.github.com/repos/%s/%s/contents/%s?ref=%s" % (owner, repo, path, branch)
        headers.update({"Authorization": "Bearer " + token,
                        "Accept": "application/vnd.github.raw"})
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            text = r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 404):
            if token:
                raise IPPError("GitHub refused the access key (HTTP %d). It may have expired; "
                               "set a new one with --set-update-token" % e.code)
            raise IPPError("the repository is private. Make it public on GitHub, or give "
                           "this Mac a read-only access key with --set-update-token")
        raise IPPError("couldn't download it (HTTP %d)" % e.code)
    except Exception as e:
        raise IPPError("couldn't download it (%s)" % getattr(e, "reason", e))
    m = re.search(r'^VERSION = "([^"]+)"', text, re.M)
    if not m or "def main(" not in text or len(text) < 20000:
        raise IPPError("the published file doesn't look like this dashboard")
    try:
        compile(text, "printer_dashboard.py", "exec")
    except SyntaxError:
        raise IPPError("the published version %s is damaged" % m.group(1))
    return m.group(1), text


def update_now(app=None, restart=True):
    url = (app.cfg.get("update_url") if app else None) or UPDATE_URL
    if not url:
        return "Automatic updates aren't set up yet."
    try:
        new, text = fetch_update(url, (app.cfg.get("update_token") if app else None))
    except IPPError as e:
        return "Couldn't check for updates: %s." % e
    if _version_tuple(new) <= _version_tuple(VERSION):
        return "You're up to date (version %s)." % VERSION
    target = os.path.abspath(__file__)
    tmp = target + ".new"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, target)
    except OSError as e:
        return "Version %s is available, but it couldn't be saved (%s)." % (new, e)
    if app:
        with app.lock:
            app.cfg["updated_to"] = new
            app.cfg["updated_at"] = time.time()
            save_config(app.cfg)
    print("Updated from %s to %s." % (VERSION, new))
    if restart and is_installed_copy():
        # macOS (launchd) starts us again straight away with the new code.
        threading.Timer(2.0, lambda: os._exit(0)).start()
        return "Updated to version %s. Restarting; the page will be back in a few seconds." % new
    return "Updated to version %s. Restart the dashboard to use it." % new


def run_auto_updater(app):
    time.sleep(90)
    while True:
        if is_installed_copy():
            msg = update_now(app)
            if not msg.startswith("You're up to date"):
                print(time.strftime("%Y-%m-%d %H:%M"), msg)
        time.sleep(UPDATE_EVERY)


def main():
    ap = argparse.ArgumentParser(description="Plain-English status dashboard for your printer.")
    ap.add_argument("--printer", help="printer IP, hostname or ipp:// address (saved for next time)")
    ap.add_argument("--port", type=int, default=APP_PORT, help="dashboard port (default %d)" % APP_PORT)
    ap.add_argument("--lan", action="store_true",
                    help="let other devices on your Wi-Fi (e.g. your phone) open the dashboard")
    ap.add_argument("--no-browser", action="store_true", help="don't open the browser")
    ap.add_argument("--no-notify", action="store_true", help="no Mac notifications")
    ap.add_argument("--check", action="store_true",
                    help="print the status once in Terminal and exit")
    ap.add_argument("--install", action="store_true",
                    help="run in the background and start automatically at login (Mac)")
    ap.add_argument("--set-update-token", action="store_true",
                    help="save a read-only GitHub access key (only for a private repository)")
    ap.add_argument("--update", action="store_true",
                    help="download the newest version now")
    ap.add_argument("--uninstall", action="store_true",
                    help="turn off the background/autostart mode")
    args = ap.parse_args()

    if args.set_update_token:
        import getpass
        tok = getpass.getpass("Paste the GitHub access key (it won't show as you paste), "
                              "then press Return: ").strip()
        app = App(notifications=False)
        if tok:
            app.cfg["update_token"] = tok
        else:
            app.cfg.pop("update_token", None)
        save_config(app.cfg)
        try:
            os.chmod(CONFIG_PATH, 0o600)
        except OSError:
            pass
        print("Saved." if tok else "Access key removed.", "Checking for updates...")
        print(update_now(app, restart=False))
        if tok and is_installed_copy() is False and os.path.exists(AGENT_PLIST):
            print("The background dashboard will use the key at its next daily check.")
        return 0
    if args.update:
        print(update_now(App(notifications=False), restart=False))
        return 0
    if args.uninstall:
        return uninstall_autostart()
    if args.install:
        if args.printer:
            App(printer=args.printer, notifications=False)   # saves the setting
        extra = (["--lan"] if args.lan else []) + (["--no-notify"] if args.no_notify else [])
        return install_autostart(args.port, extra)

    app = App(printer=args.printer, notifications=not args.no_notify)

    if args.check:
        if not app.printer():
            print("Searching for printers...")
            app.discover(auto_pick=True)
        if not app.printer():
            print("No printer found. Run again with --printer <IP address>.")
            return 1
        app.poll_once()
        snap = app.snapshot()
        if snap["error"]:
            print("Error:", snap["error"])
            return 1
        st = snap["status"]
        print("%s (%s)" % (st["model"] or "Printer", snap["printer"]["host"]))
        print("Status:", st["headline"])
        for p in st["problems"]:
            print("  [%s] %s\n         %s" % (p["severity"], p["title"], p["fix"]))
        for i in st["inks"]:
            print("  %-14s %s" % (i["name"], i["label"]))
        print("  (raw reasons: %s)" % (", ".join(st["reasons_raw"]) or "none"))
        q = snap["queue"]
        print("Mac print queue: %s, %d job(s) waiting%s" % (
            q["queue"] or "not found", len(q["jobs"]), ", PAUSED" if q["disabled"] else ""))
        return 0

    host = "0.0.0.0" if args.lan else "127.0.0.1"
    try:
        server = ThreadingHTTPServer((host, args.port), make_handler(app))
    except OSError as e:
        print("Could not start on port %d (%s). Is the dashboard already running?" % (args.port, e))
        webbrowser.open("http://localhost:%d" % args.port)
        return 1

    if not app.printer():
        threading.Thread(target=app.discover, kwargs={"auto_pick": True}, daemon=True).start()
    threading.Thread(target=app.run_poller, daemon=True).start()
    threading.Thread(target=run_auto_updater, args=(app,), daemon=True).start()

    url = "http://localhost:%d" % args.port
    print("Printer dashboard running at %s" % url)
    if args.lan:
        try:
            ip = socket.gethostbyname(socket.gethostname())
            print("On your phone, open http://%s:%d" % (ip, args.port))
        except OSError:
            pass
    print("Leave this window open. Press Ctrl+C to stop.")
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
