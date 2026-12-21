#!/usr/bin/env python3
"""SAT>IP boxes: how many tuners they have, which satellite each can reach, what's in use.

A tuner setup in lulzytuner is one transponder ("src", frequency, polarisation) on a box;
the box has a few physical tuners. This keeps lulzytuner inside them:

- the number of tuners comes from the box's description (desc.xml, X_SATIPCAP "DVBS2-4"),
  or the settings;
- boxes running minisatip also say what every tuner is doing right now (state.json), so
  tuners used by other devices on the network count too;
- the settings can cap how many lulzytuner may use ("max") and say which satellite input
  each physical tuner is wired to ("wiring": one dish per tuner), so a stream on 19.2E
  only counts the tuners that can see 19.2E.

Settings (tuners.json): "boxes": {"<host>": {"max": 3, "tuners": 4, "http_port": 8080,
  "inputs": {"1": "28.2E", "2": "19.2E"}, "wiring": [1, 2, "any", "any"]}}
"""
import json
import re
import threading
import time
import urllib.parse
import urllib.request

POLL = 2.0                  # state.json, while the box is in use
DESC_EVERY = 600            # desc.xml
RELEASED_FOR = 6.0          # a transponder we just let go may still show as busy this long
POLS = {1: "v", 2: "h", 3: "r", 4: "l"}


def transponder(t, boxes_cfg=None):
    """(box host, src, freq MHz, pol) of a satellite tuner setup, or None (not SAT>IP satellite)."""
    if t.get("type") == "satip":
        q = {k: str(v) for k, v in (t.get("tuning") or {}).items()}
        host = str(t.get("host", "")).lower()
    elif t.get("type") == "url":
        u = urllib.parse.urlsplit(str(t.get("url", "")))
        q = dict(urllib.parse.parse_qsl(u.query))
        host = (u.hostname or "").lower()
    else:
        return None
    if not host or "freq" not in q or not q.get("pol") or q.get("msys", "dvbs").lower() not in ("dvbs", "dvbs2"):
        return None
    try:
        return (host, int(q.get("src", 1)), int(round(float(q["freq"]))), q["pol"].lower()[:1])
    except ValueError:
        return None


def http_base(t, boxes_cfg):
    """Where the box's web pages (desc.xml, state.json) are."""
    if t.get("type") == "url":
        u = urllib.parse.urlsplit(t["url"])
        if u.scheme in ("http", "https"):
            return f"{u.scheme}://{u.netloc}"
    host = str(t.get("host", ""))
    port = (boxes_cfg.get(host.lower()) or {}).get("http_port", 8080)
    return f"http://{host}:{port}"


def _get(url, timeout=2.0):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read(1 << 20)


def parse_caps(xml):
    """desc.xml -> number of satellite tuners, or None."""
    m = re.search(rb"X_SATIPCAP[^>]*>([^<]+)<", xml)
    if not m:
        return None
    n = 0
    for part in m.group(1).decode("ascii", "replace").split(","):
        sys_, _, cnt = part.strip().partition("-")
        if sys_.upper().startswith("DVBS") and cnt.isdigit():
            n += int(cnt)
    return n or None


def parse_state(d):
    """minisatip state.json -> [{"in_use", "tp": (src, freq, pol)}] of its satellite tuners."""
    out = []
    allsys, types = d.get("ad_allsys") or [], d.get("ad_type") or []
    for i, en in enumerate(d.get("ad_enabled") or []):
        if i < len(types) and not types[i]:
            continue                                   # an empty slot, no tuner there
        if i < len(allsys) and allsys[i] and "dvbs" not in str(allsys[i]):
            continue                                   # a terrestrial/cable tuner (unused ones say "")
        tp = None
        if en:
            try:
                tp = (int(d["ad_pos"][i]) or 1, int(round(float(d["ad_freq"][i]))), POLS.get(int(d["ad_pol"][i]), "?"))
            except (KeyError, IndexError, ValueError, TypeError):
                tp = None
        out.append({"in_use": bool(en), "tp": tp})
    return out


class Box:
    """One box, watched from a thread."""

    def __init__(self, host, base):
        self.host, self.base = host, base
        self.caps = None              # tuners it says it has
        self.live = None              # [{"in_use", "tp"}] from state.json, or None
        self.live_at = 0.0
        self.kind = ""
        self.ready = False            # asked the box at least once
        self.lock = threading.Lock()
        self.wanted_until = time.time() + 30
        self.released = {}            # (src, freq, pol) -> time we let it go
        self.t = threading.Thread(target=self.run, daemon=True)
        self.t.start()

    def run(self):
        desc_at, no_state_until = 0.0, 0.0
        while True:
            now = time.time()
            if now > self.wanted_until:
                time.sleep(POLL)
                continue
            if now - desc_at > DESC_EVERY:
                desc_at = now
                try:
                    xml = _get(self.base + "/desc.xml")
                    self.caps = parse_caps(xml)
                    m = re.search(rb"<modelName>([^<]*)", xml)
                    self.kind = m.group(1).decode("utf-8", "replace").strip() if m else ""
                except (OSError, ValueError):
                    pass
            if now >= no_state_until:
                try:
                    st = parse_state(json.loads(_get(self.base + "/state.json")))
                    with self.lock:
                        self.live, self.live_at = st, time.time()
                except (OSError, ValueError, AttributeError):
                    with self.lock:
                        self.live = None
                    no_state_until = now + 300            # not minisatip (or not now): ask rarely
            self.ready = True
            time.sleep(POLL)

    def release(self, tp):
        self.released[tp[1:]] = time.time()

    def snapshot(self):
        with self.lock:
            live = self.live if self.live is not None and time.time() - self.live_at < 10 else None
        now = time.time()
        self.released = {k: v for k, v in self.released.items() if now - v < RELEASED_FOR}
        return live, set(self.released)


class Boxes:
    def __init__(self):
        self.boxes = {}

    def get(self, t, cfg):
        tp = transponder(t)
        if not tp:
            return None, None
        bc = cfg.get("boxes") or {}
        b = self.boxes.get(tp[0])
        base = http_base(t, bc)
        if not b or b.base != base:
            b = self.boxes[tp[0]] = Box(tp[0], base)
        b.wanted_until = time.time() + 30
        return b, tp

    def count(self, b, cfg):
        bc = (cfg.get("boxes") or {}).get(b.host) or {}
        live, _ = b.snapshot()
        return bc.get("tuners") or b.caps or (len(live) if live else None)

    def fits(self, b, ours, cfg, sure=False):
        """Can the box carry all of `ours` ({(src, freq, pol)}) at once, next to whatever
        else is using it? Unknown size: yes, unless `sure` (a guide read waits until the
        box has been asked)."""
        if sure and not getattr(b, "ready", True):
            return False
        bc = (cfg.get("boxes") or {}).get(b.host) or {}
        mx = bc.get("max")
        if mx and len(ours) > mx:
            return False
        n = self.count(b, cfg)
        if not n:
            return True
        wiring = list(bc.get("wiring") or [])[:n]
        wiring += ["any"] * (n - len(wiring))
        live, released = b.snapshot()
        free = list(range(n))
        need = set(ours)
        if live:
            for i, a in enumerate(live[:n]):
                if not a["in_use"]:
                    continue
                if a["tp"] in need:
                    need.discard(a["tp"])               # already tuned there: shared, no new tuner
                    free.remove(i)
                elif a["tp"] in released:
                    continue                            # ours a moment ago: being let go
                else:
                    free.remove(i)                      # someone else's
        # match the rest to free tuners that can reach their satellite
        can = {tp: [i for i in free if wiring[i] in ("any", tp[0])] for tp in need}
        match = {}

        def place(tp, seen):
            for i in can[tp]:
                if i in seen:
                    continue
                seen.add(i)
                if i not in match or place(match[i], seen):
                    match[i] = tp
                    return True
            return False
        return all(place(tp, set()) for tp in sorted(need, key=lambda x: len(can[x])))

    def status(self, cfg, ours_by_box, labels):
        """For the settings page: per box, each tuner and what's on it."""
        out = {}
        for host, b in self.boxes.items():
            if time.time() > b.wanted_until:
                continue
            bc = (cfg.get("boxes") or {}).get(host) or {}
            n = self.count(b, cfg)
            live, _ = b.snapshot()
            ours = ours_by_box.get(host, set())
            tuners = []
            for i in range(n or 0):
                a = (live or [])[i] if live and i < len(live) else None
                tp = a["tp"] if a and a["in_use"] else None
                tuners.append({"n": i + 1, "known": a is not None, "in_use": bool(a and a["in_use"]),
                               "tp": f"{tp[1]}{tp[2].upper()} (input {tp[0]})" if tp else "",
                               "ours": ", ".join(sorted(labels.get((host, *tp), []))) if tp and tp in ours else ""})
            out[host] = {"kind": b.kind, "detected": b.caps, "tuners": tuners, "count": n,
                         "max": bc.get("max"), "live": live is not None, "using": len(ours)}
        return out
