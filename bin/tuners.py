#!/usr/bin/env python3
"""lulzytuner: take whole multiplexes from SAT>IP boxes and HDHomeRuns (or any raw MPEG-TS
URL), split out the channels you tick, and send each one on as its own stream: to
MediaMTX (or any SRT/UDP address), and over HTTP (serve.py: /tv/<name>.ts, /playlist.m3u,
/guide.xml). One tuner session per multiplex, however many channels.

  tuners.py run                      the service (systemd: lulzytuner)
  tuners.py scan <tuner id>          list the channels on a tuner's multiplex
  tuners.py scan --spec '<json>'     same for a tuner that isn't saved yet
  tuners.py check [--config FILE]    validate tuners.json
  tuners.py capture-guide <tuner>    save a sample of a tuner's guide data

Config: /etc/lulzytuner/tuners.json (the web panel writes it)

  {"output": "srt://127.0.0.1:8890?streamid=publish:{name}",
   "tuners": {
     "astra": {"type": "satip", "host": "192.168.1.50",
               "tuning": {"src": 1, "freq": 11494, "pol": "h", "msys": "dvbs2", "sr": 22000},
               "services": {"28006": {"name": "one_hd", "enabled": true}}},
     "mux1":  {"type": "hdhomerun", "host": "192.168.1.60", "channel": "474000000",
               "on_demand": true, "services": {...}},
     "other": {"type": "url", "url": "http://...", "services": {...}}},
   "lineups": {...}}

Each tuner reads its multiplex once and sends it to a loopback multicast group
(239.27.8.x). Each ticked channel is cut out of it (tsp -P zap) and pushed to "output"
({name} = the channel's name), and/or to its own loopback group (239.28.x.y) that
serve.py hands to HTTP viewers. Changes to the file are picked up within a few seconds:
only the tuners and channels that changed restart.
"""
import argparse, datetime, hashlib, json, os, re, shlex, signal, socket, struct, subprocess, sys, tempfile, time, urllib.parse
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import dvb_epg  # noqa: E402
import boxes as boxlib  # noqa: E402

ETC = os.environ.get("LULZYTUNER_ETC", "/etc/lulzytuner")
CONFIG = os.environ.get("LULZYTUNER_CONFIG", os.path.join(ETC, "tuners.json"))
STATE_DIR = os.environ.get("LULZYTUNER_STATE", "/var/lib/lulzytuner")
RUN_DIR = os.environ.get("LULZYTUNER_RUN", "/run/lulzytuner")
GROUP_BASE = "239.27.8."
SVC_BASE = "239.28."       # each channel on 239.28.<tuner>.<n>:5000, for HTTP viewers
IDLE_STOP = 5              # an on-demand channel stops this long after its last viewer: the box's
                           # tuners are few, and someone flicking through channels needs them back
DEFAULT_OUTPUT = "srt://127.0.0.1:8890?streamid=publish:{name}"
DEFAULT_ALLOW = ["127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                 "100.64.0.0/10", "fc00::/7", "fe80::/10"]
HTTP_DEFAULTS = {"bind": "0.0.0.0", "port": 8091, "allow": DEFAULT_ALLOW, "public_base_url": ""}
WEB_DEFAULTS = {"bind": "0.0.0.0", "port": 8090, "allow": DEFAULT_ALLOW}
TYPES = ("satip", "hdhomerun", "hdhomerun_legacy", "url")
BIN = os.path.dirname(os.path.realpath(__file__))
BISS_RE = re.compile(r"^([0-9a-f]{12}|[0-9a-f]{16})$")
EPG_EVERY = 15 * 60        # read the guide off each running tuner this often (seconds)
EPG_BORROW_EVERY = 60 * 60 # a guide-only tuner borrows a free tuner on the box this often
# Guide modes: what to capture, and for how long (enough for the whole guide to go round
# once; measured on 28.2E: Sky's titles all arrive in ~10 s, Freesat's in ~30 s).
# "dvb" is standard EIT, "freesat" Freesat's own EIT PIDs; the others are OpenTV
# providers in dvb_epg.OPENTV. All are read together with the standard EIT, whose
# now/next wins over the other copy.
EPG_SECONDS = {"dvb": 150, "freesat": 120, **{k: 240 for k in dvb_epg.OPENTV}}
EPG_BORROW_SECONDS = {"dvb": 60, "freesat": 60, **{k: 45 for k in dvb_epg.OPENTV}}
SI_PIDS = [dvb_epg.NIT_PID, dvb_epg.BAT_PID]      # NIT, SDT/BAT: the operator's channel list
EPG_PIDS = {"dvb": [*SI_PIDS, 0x12], "freesat": [*SI_PIDS, 0x12, *dvb_epg.FREESAT_PIDS],
            **{k: [*SI_PIDS, 0x12, *p["titles"], *p["summaries"]] for k, p in dvb_epg.OPENTV.items()}}
ALT_BASE = "239.29."       # lineup channels from another source: 239.29.<lineup>.<n>:5000
ETI_BASE = "239.30."       # DAB ensembles (ETI-NI frames): 239.30.<tuner>.<n>:5000
BOXES = boxlib.Boxes()
LINEUP_PROVIDERS = {"sky_uk": "Sky UK (28.2°E)", "freeview": "Freeview"}
EPG_MODES = ("dvb", "freesat", *dvb_epg.OPENTV, "off")
LIVE = ["--realtime", "--initial-input-packets", "100"]   # live input: start at once, no big initial load
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


class ConfigError(Exception):
    pass


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# ------------------------------------------------------------------ config

def load(path=CONFIG):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"output": DEFAULT_OUTPUT, "tuners": {}}


def settings(cfg, part):
    """cfg["http"] (the HTTP streams) or cfg["web"] (the panel), with the defaults."""
    return {**(HTTP_DEFAULTS if part == "http" else WEB_DEFAULTS), **(cfg.get(part) or {})}


def runtime_dir():
    return RUN_DIR


def epg_path(tid):
    """Where tuner (or lineup) `tid`'s guide goes, as XMLTV; serve.py's /guide.xml is all
    of them together (guide.xml)."""
    return os.path.join(STATE_DIR, "guides", f"{tid}.xml")


def joined_groups(device="lo"):
    """IPv4 multicast groups with at least one member on `device` (from the kernel): the
    channels somebody is watching right now."""
    groups, current = set(), None
    try:
        with open("/proc/net/igmp", "r") as f:
            next(f)
            for line in f:
                if not line.startswith(("\t", " ")):
                    parts = line.split()
                    current = parts[1] if len(parts) > 1 else None
                    continue
                if current != device:
                    continue
                parts = line.split()
                if len(parts) >= 2 and int(parts[1]) > 0:
                    groups.add(socket.inet_ntoa(struct.pack("<I", int(parts[0], 16))))
    except OSError as e:
        log(f"tuners: cannot read /proc/net/igmp: {e}")
    return groups


def groups(cfg):
    """tuner id -> its loopback multicast group. Set ones are kept; the rest get the
    lowest free number, in id order (so adding a tuner never moves another one)."""
    tuners = cfg.get("tuners", {})
    out = {k: t["mcast"] for k, t in tuners.items() if t.get("mcast")}
    used = set(out.values())
    n = 1
    for k in sorted(tuners):
        if k in out:
            continue
        while f"{GROUP_BASE}{n}:5000" in used:
            n += 1
        out[k] = f"{GROUP_BASE}{n}:5000"
        used.add(out[k])
    return out


def check(cfg):
    """Raise ConfigError for anything that can't work; return cfg with groups filled in."""
    if not isinstance(cfg, dict):
        raise ConfigError("tuners.json must be an object")
    out = cfg.get("output", DEFAULT_OUTPUT)
    if out:                                        # "": nowhere, HTTP only
        if "{name}" not in out:
            raise ConfigError("output must contain {name}, e.g. " + DEFAULT_OUTPUT)
        if not out.startswith(("srt://", "udp://")):
            raise ConfigError("output must be an srt:// or udp:// address (or empty: HTTP only)")
    for part in ("http", "web"):
        st = cfg.get(part, {})
        if not isinstance(st, dict):
            raise ConfigError(f"{part} must be an object")
        st = settings(cfg, part)
        if not isinstance(st["port"], int) or not 1 <= st["port"] <= 65535:
            raise ConfigError(f"{part}.port must be a port number")
        if not isinstance(st["allow"], list) or not st["allow"]:
            raise ConfigError(f"{part}.allow must be a list of addresses/networks")
        for n in st["allow"]:
            try:
                import ipaddress
                ipaddress.ip_network(str(n), strict=False)
            except ValueError:
                raise ConfigError(f"{part}.allow: '{n}' isn't an address or network (e.g. 192.168.0.0/16)")
    base = settings(cfg, "http")["public_base_url"]
    if base and not re.fullmatch(r"https?://[^\s\"'<>]+", base):
        raise ConfigError("http.public_base_url must be an http(s):// address, or empty")
    if settings(cfg, "web")["port"] == settings(cfg, "http")["port"]:
        raise ConfigError("the panel and the HTTP streams need different ports")
    bx = cfg.get("boxes", {})
    if not isinstance(bx, dict):
        raise ConfigError("boxes must be an object of host -> settings")
    for host, b in bx.items():
        if not re.fullmatch(r"[a-z0-9.:\[\]-]{1,253}", host) or not isinstance(b, dict):
            raise ConfigError(f"boxes: '{host}' must be the box's address (lowercase), with settings")
        for k in ("max", "tuners"):
            if b.get(k) is not None and (not isinstance(b[k], int) or isinstance(b[k], bool) or not 1 <= b[k] <= 32):
                raise ConfigError(f"boxes/{host}: {k} must be a number 1-32")
        if b.get("http_port") is not None and (not isinstance(b["http_port"], int) or not 1 <= b["http_port"] <= 65535):
            raise ConfigError(f"boxes/{host}: http_port must be a port number")
        ins = b.get("inputs") or {}
        if not isinstance(ins, dict) or any(not k.isdigit() or not 1 <= int(k) <= 64 or not isinstance(v, str) or len(v) > 40
                                            for k, v in ins.items()):
            raise ConfigError(f"boxes/{host}: inputs must be input number -> satellite name (40 letters at most)")
        w = b.get("wiring") or []
        if not isinstance(w, list) or len(w) > 32 or any(x != "any" and (not isinstance(x, int) or isinstance(x, bool) or not 1 <= x <= 64) for x in w):
            raise ConfigError(f"boxes/{host}: wiring must list, for each tuner, \"any\" or the input it's wired to")
    tuners = cfg.get("tuners", {})
    if not isinstance(tuners, dict):
        raise ConfigError("tuners must be an object of id -> tuner")
    names = {}
    for tid, t in tuners.items():
        if not ID_RE.match(tid):
            raise ConfigError(f"tuner id '{tid}': lowercase letters, digits, - and _ only")
        ty = t.get("type")
        if ty not in TYPES:
            raise ConfigError(f"{tid}: type must be one of {', '.join(TYPES)}")
        if ty in ("satip", "hdhomerun", "hdhomerun_legacy") and not t.get("host"):
            raise ConfigError(f"{tid}: host (the box's IP address) is missing")
        if ty == "hdhomerun_legacy":
            if not re.fullmatch(r"[A-Za-z0-9.:-]{1,64}", str(t["host"])):
                raise ConfigError(f"{tid}: host must be the box's IP address or device id")
            if not re.fullmatch(r"\d{6,10}|[a-z0-9]+:\d{6,10}", str(t.get("channel", "")).strip()):
                raise ConfigError(f"{tid}: channel must be the frequency in Hz, e.g. 474000000 (or e.g. auto:474000000)")
            if str(t.get("tuner", "auto")) != "auto" and not re.fullmatch(r"[0-7]", str(t.get("tuner"))):
                raise ConfigError(f"{tid}: tuner must be auto or a number 0-7")
        if ty == "satip" and not (t.get("tuning") or {}).get("freq"):
            raise ConfigError(f"{tid}: tuning.freq is missing")
        if ty == "hdhomerun" and not str(t.get("channel", "")).strip():
            raise ConfigError(f"{tid}: channel is missing (e.g. 474000000, the frequency in Hz)")
        if ty == "url" and not str(t.get("url", "")).startswith(("http://", "https://", "satip://", "rtsp://")):
            raise ConfigError(f"{tid}: url must start with http://, https://, satip:// or rtsp://")
        if t.get("epg", "dvb") not in EPG_MODES:
            raise ConfigError(f"{tid}: epg must be one of {', '.join(EPG_MODES)}")
        src = t.get("epg_from")
        if src is not None:
            st = tuners.get(src) if isinstance(src, str) else None
            if not isinstance(st, dict) or src == tid:
                raise ConfigError(f"{tid}: epg_from must name another tuner")
            if st.get("epg_from"):
                raise ConfigError(f"{tid}: epg_from '{src}' gets its own guide from another tuner; point at that one")
            if st.get("epg", "dvb") == "off":
                raise ConfigError(f"{tid}: epg_from '{src}' has its TV guide turned off")
        if t.get("mcast") and not re.fullmatch(r"239\.27\.8\.\d{1,3}:5000", t["mcast"]):
            raise ConfigError(f"{tid}: mcast must be 239.27.8.N:5000")
        for sid, s in (t.get("services") or {}).items():
            if not sid.isdigit() or not 1 <= int(sid) <= 65535:
                raise ConfigError(f"{tid}: service id '{sid}' must be a number 1-65535")
            name = s.get("name", "")
            if not NAME_RE.match(name):
                raise ConfigError(f"{tid}/{sid}: name '{name}' must be lowercase letters, digits, - and _")
            if not isinstance(s.get("mediamtx", False), bool):
                raise ConfigError(f"{tid}/{sid}: mediamtx must be true or false")
            if s.get("biss") is not None and not BISS_RE.match(biss_key(s)):
                raise ConfigError(f"{tid}/{sid}: BISS key must be 12 or 16 hex digits (BISS-1)")
            if s.get("enabled", True):
                if name in names:
                    raise ConfigError(f"{tid}/{sid}: name '{name}' is already used by {names[name]}")
                names[name] = f"{tid}/{sid}"
        dab = t.get("dab") or {}
        if not isinstance(dab, dict):
            raise ConfigError(f"{tid}: dab must be an object of PID -> ensemble")
        for pid, ens in dab.items():
            if not pid.isdigit() or not 32 <= int(pid) <= 8190:
                raise ConfigError(f"{tid}: DAB feed PID '{pid}' must be a number 32-8190")
            if ens.get("offset", 12) not in (0, 12):
                raise ConfigError(f"{tid}/dab {pid}: offset must be 12 or 0")
            for dsid, st in (ens.get("stations") or {}).items():
                if not re.fullmatch(r"[0-9a-f]{4,8}", dsid):
                    raise ConfigError(f"{tid}/dab {pid}: station id '{dsid}' must be hex, e.g. c222")
                name = st.get("name", "")
                if not NAME_RE.match(name):
                    raise ConfigError(f"{tid}/dab {pid}/{dsid}: name '{name}' must be lowercase letters, digits, - and _")
                if st.get("codec") not in ("mp2", "aac"):
                    raise ConfigError(f"{tid}/dab {pid}/{dsid}: codec must be mp2 (DAB) or aac (DAB+)")
                if not isinstance(st.get("mediamtx", False), bool):
                    raise ConfigError(f"{tid}/dab {pid}/{dsid}: mediamtx must be true or false")
                if st.get("enabled", True):
                    if name in names:
                        raise ConfigError(f"{tid}/dab {pid}/{dsid}: name '{name}' is already used by {names[name]}")
                    names[name] = f"{tid}/dab {pid}/{dsid}"
    g = groups(cfg)
    if len(set(g.values())) != len(g):
        raise ConfigError("two tuners have the same mcast group")
    if any(int(v.split(".")[3].split(":")[0]) > 254 for v in g.values()):
        raise ConfigError("too many tuners (254 at most)")
    for tid in tuners:
        tuners[tid]["mcast"] = g[tid]
    for tid, t in tuners.items():
        for k in ("on_demand",):
            if not isinstance(t.get(k, False), bool):
                raise ConfigError(f"{tid}: {k} must be true or false")
        for key, sg in svc_groups(t).items():
            chan_of(t, key)["mcast"] = sg
    check_lineups(cfg)
    return cfg


def check_lineups(cfg):
    lineups = cfg.get("lineups", {})
    if not isinstance(lineups, dict):
        raise ConfigError("lineups must be an object of id -> lineup")
    tuners = cfg.get("tuners", {})
    prefixes = {}
    for lid, ln in lineups.items():
        if not ID_RE.match(lid) or len(lid) > 20:
            raise ConfigError(f"lineup id '{lid}': lowercase letters, digits, - and _ only (20 at most)")
        if lid in tuners and not tuners[lid].get("lineup"):
            raise ConfigError(f"lineup id '{lid}': a tuner is already called that")
        if ln.get("provider") not in LINEUP_PROVIDERS:
            raise ConfigError(f"lineup {lid}: provider must be one of {', '.join(LINEUP_PROVIDERS)}")
        src = tuners.get(ln.get("from"))
        if not src:
            raise ConfigError(f"lineup {lid}: from must name a tuner (the one that reads the guide)")
        if src.get("epg", "dvb") == "off" or src.get("epg_from"):
            raise ConfigError(f"lineup {lid}: tuner '{ln['from']}' must read its own guide")
        if ln["provider"] in dvb_epg.OPENTV and src.get("epg", "dvb") != ln["provider"]:
            raise ConfigError(f"lineup {lid}: set tuner '{ln['from']}' to the {LINEUP_PROVIDERS[ln['provider']]} guide")
        for k in ("bouquet", "region"):                   # unset: the lineup waits for them
            if ln.get(k) is not None and not isinstance(ln.get(k), int):
                raise ConfigError(f"lineup {lid}: {k} must be a number")
        if ln.get("include", "playable") not in ("playable", "all"):
            raise ConfigError(f"lineup {lid}: include must be playable or all")
        pre = ln.get("prefix", lid)
        if not re.fullmatch(r"[a-z][a-z0-9]{0,11}", str(pre)):
            raise ConfigError(f"lineup {lid}: prefix must be a short lowercase word, e.g. sky")
        if pre in prefixes:
            raise ConfigError(f"lineup {lid}: prefix '{pre}' is already used by lineup {prefixes[pre]}")
        prefixes[pre] = lid
        for sid, c in (ln.get("channels") or {}).items():
            if not str(sid).isdigit():
                raise ConfigError(f"lineup {lid}: channel '{sid}' must be a service id")
            if c.get("biss") is not None and not BISS_RE.match(biss_key(c)):
                raise ConfigError(f"lineup {lid}/{sid}: BISS key must be 12 or 16 hex digits (BISS-1)")
            src_url = c.get("source")
            if src_url is not None and not re.fullmatch(r"(https?|srt|rtmps?|rtsps?|udp|rtp)://\S+", str(src_url)):
                raise ConfigError(f"lineup {lid}/{sid}: source must be an http(s)://, srt://, rtmp(s)://, rtsp(s)://, udp:// or rtp:// address")


def chans(t):
    """key -> channel dict of every channel on a tuner: its services ("<sid>") and its
    DAB stations ("dab:<pid>:<station id>")."""
    out = dict(t.get("services") or {})
    for pid, ens in sorted((t.get("dab") or {}).items(), key=lambda x: int(x[0])):
        for dsid, st in sorted((ens.get("stations") or {}).items()):
            out[f"dab:{pid}:{dsid}"] = st
    return out


def chan_of(t, key):
    if key.startswith("dab:"):
        _, pid, dsid = key.split(":")
        return t["dab"][pid]["stations"][dsid]
    return t["services"][key]


def stations_of(t):
    """[(pid, ensemble, station id, station)] of the ticked DAB stations on a tuner."""
    return [(pid, ens, dsid, st) for pid, ens in sorted((t.get("dab") or {}).items(), key=lambda x: int(x[0]))
            for dsid, st in sorted((ens.get("stations") or {}).items()) if st.get("enabled", True)]


def svc_groups(t):
    """channel key (see chans) -> loopback multicast group of each channel of a tuner:
    239.28.<the tuner's number>.<n>:5000. Set ones are kept (if they still belong to this
    tuner); the rest get the lowest free n, services in id order, then DAB stations."""
    svcs = chans(t)
    base = SVC_BASE + t["mcast"].split(":")[0].rsplit(".", 1)[1] + "."
    out = {sid: s["mcast"] for sid, s in svcs.items()
           if isinstance(s.get("mcast"), str) and re.fullmatch(re.escape(base) + r"\d{1,3}:5000", s["mcast"])}
    used, n = set(out.values()), 1
    for sid in sorted(svcs, key=lambda k: (k.startswith("dab:"), int(k) if k.isdigit() else 0, k)):
        if sid in out:
            continue
        while f"{base}{n}:5000" in used:
            n += 1
        if n > 254:
            raise ConfigError("more than 254 channels on one tuner")
        out[sid] = f"{base}{n}:5000"
        used.add(out[sid])
    if len(set(out.values())) != len(out):
        raise ConfigError("two channels have the same mcast group")
    return out


# ------------------------------------------------------------------ commands

def tuner_url(t):
    ty = t["type"]
    if ty == "hdhomerun_legacy":
        return f"hdhomerun://{t['host']}/tuner{t.get('tuner', 'auto')}/{str(t['channel']).strip()}"
    if ty == "satip":
        q = dict(t.get("tuning") or {})
        q.setdefault("pids", "all")
        port = t.get("port", 554)
        return f"satip://{t['host']}:{port}/?" + "&".join(f"{k}={v}" for k, v in q.items())
    if ty == "hdhomerun":
        ch = str(t["channel"]).strip()
        if ch.isdigit():
            ch = "ch" + ch                      # a frequency in Hz
        return f"http://{t['host']}:{t.get('port', 5004)}/{t.get('tuner', 'auto')}/{ch}"
    return t["url"]


def input_args(t):
    """tsp input plugin for a tuner: the raw multiplex, as it arrives."""
    if t["type"] == "hdhomerun_legacy":
        # older HDHomeRuns (no HTTP streaming): tuned and read with hdhomerun_config
        return ["-I", "fork", shlex.join([sys.executable, os.path.join(BIN, "hdhr_legacy.py"), "stream", str(t["host"]),
                                          str(t["channel"]).strip(), str(t.get("tuner", "auto"))])]
    url = tuner_url(t)
    if url.startswith(("satip://", "rtsp://")):
        if url.startswith("rtsp://"):
            url = "satip://" + url[len("rtsp://"):]
        # satip_raw: ffmpeg hands over the RTP payload (the whole TS) untouched
        ff = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
              "-rtsp_transport", t.get("transport", "udp"), "-rtsp_flags", "satip_raw",
              "-timeout", "10000000", "-i", url, "-map", "0", "-c", "copy", "-f", "data", "-"]
        return ["-I", "fork", shlex.join(ff)]
    return ["-I", "http", url, "--connection-timeout", "5000", "--receive-timeout", "10000"]


def output_args(template, name):
    u = urllib.parse.urlsplit(template.replace("{name}", name))
    if u.scheme == "udp":
        return ["-O", "ip", "--packet-burst", "7", f"{u.hostname}:{u.port}"]
    q = dict(urllib.parse.parse_qsl(u.query))
    a = ["-O", "srt", "--caller", f"{u.hostname}:{u.port or 8890}", "--transtype", "live"]
    if q.get("streamid"):
        a += ["--streamid", q["streamid"]]
    if q.get("latency"):
        a += ["--latency", q["latency"]]
    if q.get("passphrase"):
        a += ["--passphrase", q["passphrase"]]
    return a


def tuner_cmd(t):
    return ["tsp", *LIVE, "--buffer-size-mb", "8", *input_args(t),
            "-O", "ip", "--packet-burst", "7", "--local-address", "127.0.0.1", "--ttl", "1", t["mcast"]]


def mcast_in(group):
    return ["-I", "ip", "--local-address", "127.0.0.1", "--reuse-port", "--buffer-size", "4194304", group]


def biss_key(s):
    return re.sub(r"[\s:-]", "", str(s.get("biss") or "")).lower()


def biss_file(tid, sid, key):
    """The BISS key in a private file for tsp (--cw-file), not on the command line where
    any local user could read it. The name changes with the key, so a new key restarts
    the channel."""
    if len(key) == 12:      # BISS-1 as usually given: the checksum bytes are added
        b = bytes.fromhex(key)
        key = (b[:3] + bytes([sum(b[:3]) & 255]) + b[3:] + bytes([sum(b[3:]) & 255])).hex()
    d = os.path.join(runtime_dir(), "biss")
    os.makedirs(d, mode=0o700, exist_ok=True)
    path = os.path.join(d, f"{tid}_{sid}_{hashlib.sha256((tid + sid + key).encode()).hexdigest()[:10]}.cw")
    if not os.path.exists(path):
        fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(key + "\n")
        os.replace(path + ".tmp", path)
    return path


def service_cmd(t, sid, name, template, tid=""):
    # zap: keep this service only (video, all audio, subtitles, teletext, its EIT),
    # with PAT/SDT rewritten to match; descrambler: BISS-1 (DVB-CSA, one fixed key).
    # template None: to the channel's own loopback group (for HTTP viewers, and the
    # MediaMTX push of an on-demand tuner); else straight to "output".
    s = (t.get("services") or {}).get(str(sid), {})
    key = biss_key(s)
    biss = ["-P", "descrambler", str(sid), "--cw-file", biss_file(tid, str(sid), key)] if key else []
    out = (["-O", "ip", "--packet-burst", "7", "--local-address", "127.0.0.1", "--ttl", "1", s["mcast"]]
           if template is None else output_args(template, name))
    return ["tsp", *LIVE, "--buffer-size-mb", "4", *mcast_in(t["mcast"]),
            "-P", "zap", str(sid), "--eit", *biss, *out]


def eti_group(t, pid):
    """Loopback group a tuner's DAB feed's ETI-NI frames go to: 239.30.<tuner>.<n>."""
    n = sorted(int(p) for p in (t.get("dab") or {})).index(int(pid)) + 1
    return f"{ETI_BASE}{t['mcast'].split(':')[0].rsplit('.', 1)[1]}.{n}:5000"


def eti_cmd(t, pid, ens):
    """A satellite DAB feed decoded once to ETI-NI, for all its stations (bin/dab.py)."""
    return [sys.executable, os.path.join(BIN, "dab.py"), "ensemble", t["mcast"], str(pid),
            str(ens.get("offset", 12)), eti_group(t, pid)]


def dab_cmd(t, pid, ens, dsid, st):
    """A DAB station off its ensemble's ETI-NI group (bin/dab.py), into its loopback group."""
    play = [sys.executable, os.path.join(BIN, "dab.py"), "play", eti_group(t, pid), dsid, st["codec"],
            st.get("title") or st["name"], ens.get("title", "")]
    return ["tsp", *LIVE, "--buffer-size-mb", "1", "-I", "fork", shlex.join(play),
            "-O", "ip", "--packet-burst", "1", "--local-address", "127.0.0.1", "--ttl", "1", st["mcast"]]


def push_cmd(group, template, name):
    """A channel's loopback group sent on to "output" (on-demand tuner, "mediamtx": true)."""
    return ["tsp", *LIVE, "--buffer-size-mb", "4", *mcast_in(group), *output_args(template, name)]


def wanted(cfg, watched=frozenset()):
    """key -> argv of every process that should be running. watched: the loopback groups
    (address only) somebody watches now (or did within IDLE_STOP).

    Always-on tuner: every channel goes to "output"; one somebody watches over HTTP also
    goes to its group (or always, with no output). On-demand tuner: a channel runs while
    it's watched, or all the time with "mediamtx": true (then also pushed to "output");
    the tuner only while one of its channels runs."""
    out = {}
    template = cfg.get("output", DEFAULT_OUTPUT) or None
    for tid, t in cfg.get("tuners", {}).items():
        if not t.get("enabled", True):
            continue
        svcs = {sid: s for sid, s in (t.get("services") or {}).items() if s.get("enabled", True)}
        stations = stations_of(t)
        if not svcs and not stations:
            continue                              # no channel ticked: leave the tuner free
        run = {}
        for sid, s in svcs.items():
            seen = s["mcast"].split(":")[0] in watched
            if not t.get("on_demand"):
                run[f"svc:{tid}:{sid}"] = service_cmd(t, sid, s["name"], template, tid)
                if template and seen:
                    run[f"http:{tid}:{sid}"] = service_cmd(t, sid, s["name"], None, tid)
            elif seen or s.get("mediamtx") and template:
                run[f"svc:{tid}:{sid}"] = service_cmd(t, sid, s["name"], None, tid)
                if s.get("mediamtx") and template:
                    run[f"push:{tid}:{sid}"] = push_cmd(s["mcast"], template, s["name"])
        for pid, ens, dsid, st in stations:
            # a DAB station always goes to its own group; from there to "output" too
            seen = st["mcast"].split(":")[0] in watched
            push = template and (not t.get("on_demand") or st.get("mediamtx"))
            if seen or push or not t.get("on_demand"):
                run[f"eti:{tid}:{pid}"] = eti_cmd(t, pid, ens)
                run[f"dab:{tid}:{pid}:{dsid}"] = dab_cmd(t, pid, ens, dsid, st)
                if push:
                    run[f"push:{tid}:dab{pid}:{dsid}"] = push_cmd(st["mcast"], template, st["name"])
        if run:                                   # on demand and nobody watching: tuner free
            out[f"tuner:{tid}"] = tuner_cmd(t)
            out.update(run)
    # old BISS key files (key changed or channel gone)
    used = {a for argv in out.values() for a in argv if a.endswith(".cw")}
    d = os.path.join(runtime_dir(), "biss")
    for f in os.listdir(d) if os.path.isdir(d) else []:
        if os.path.join(d, f) not in used:
            try:
                os.unlink(os.path.join(d, f))
            except OSError:
                pass
    return out


def fit(want, eff, procs, guides, now, waiting):
    """Leave out the tuners (and their channels) the boxes can't carry right now: running
    ones keep their tuner, then always-on tuners, then the ones somebody's waiting to
    watch. A guide read that borrowed a tuner makes way. Returns {box: {(src, freq, pol)}}
    of the tuners kept."""
    tuners = eff.get("tuners", {})

    def prio(k):
        tid, p = k[6:], procs.get(k)
        running = bool(p and p.p and p.p.poll() is None)
        return (0 if running else 1 if not tuners[tid].get("on_demand") else 2, tid)
    ours, asked = {}, {k[6:] for k in want if k.startswith("tuner:")}
    for k in sorted([k for k in want if k.startswith("tuner:")], key=prio):
        tid = k[6:]
        b, tp = BOXES.get(tuners[tid], eff)
        if not b:
            continue
        mine = ours.setdefault(b.host, set())
        ok = tp[1:] in mine or BOXES.fits(b, mine | {tp[1:]}, eff)
        if not ok:
            for gid, g in guides.items():
                if g.p and g.borrowed and g.tp and g.tp[0] == b.host:
                    log(f"tuners: {gid}: guide read stopped, {tid} needs the tuner")
                    g.stop()
                    g.next = now + 60
            ok = BOXES.fits(b, mine | {tp[1:]}, eff)
        if ok:
            mine.add(tp[1:])
            if waiting.pop(tid, None):
                log(f"tuners: {tid}: got a tuner on {b.host}")
            continue
        if tid not in waiting:
            log(f"tuners: {tid}: no free tuner on {b.host} for it, waiting for one")
        waiting[tid] = now
        for key in [x for x in want if x.split(":")[1:2] == [tid]]:
            del want[key]
    for tid in [x for x in waiting if x not in asked]:
        waiting.pop(tid)                           # nobody wants it any more
    return ours


# ------------------------------------------------------------------ service

class Proc:
    def __init__(self, key, argv):
        self.key, self.argv = key, argv
        self.p = None
        self.restarts = 0
        self.backoff = 2.0
        self.next_start = 0.0
        self.since = None

    def start(self):
        log(f"tuners: starting {self.key}")
        self.p = subprocess.Popen(self.argv, start_new_session=True, stdin=subprocess.DEVNULL)
        self.since = time.time()

    def stop(self):
        if self.p and self.p.poll() is None:
            try:
                os.killpg(self.p.pid, signal.SIGTERM)
                self.p.wait(timeout=5)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                try:
                    os.killpg(self.p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        self.p = None

    def tick(self, now):
        if self.p and self.p.poll() is None:
            if self.since and now - self.since > 60:
                self.backoff = 2.0                 # ran fine for a minute: reset the backoff
            return
        if self.p is not None:
            log(f"tuners: {self.key} stopped (exit {self.p.returncode}), restarting in {self.backoff:.0f} s")
            self.p = None
            self.restarts += 1
            self.next_start = now + self.backoff
            self.backoff = min(self.backoff * 2, 30.0)
        if now >= self.next_start:
            self.start()

    def state(self):
        running = bool(self.p and self.p.poll() is None)
        return {"running": running, "since": int(self.since) if running and self.since else None,
                "restarts": self.restarts}


class Guide:
    """The TV guide of one tuner. Every EPG_EVERY seconds while the tuner runs, a short tsp
    capture of its guide PIDs is read; what has been learnt is kept in
    STATE_DIR/tuner_epg/<id>.json and written as XMLTV for its ticked channels to
    epg_path(<id>).

    A tuner can also be the guide source of others ("epg_from"): e.g. on 28.2E the Sky
    7-day guide is only on 11778V, while the channels are spread over many transponders.
    The guide events of the other tuners' channels are then kept in
    STATE_DIR/tuner_epg/<id>.shared.json, and those tuners lay their own now/next over
    them. A source tuner with no channels of its own doesn't hold a tuner: every
    EPG_BORROW_EVERY seconds it borrows a free one on the box for a short capture."""

    def __init__(self, tid):
        self.tid = tid
        self.p = None
        self.cap = None
        self.borrowed = False
        self.tp = None                        # the transponder of a borrowed tuner
        self.next = time.time() + 15          # let the tuner settle first
        self.shared_seen = None
        self.status = {}

    def state_path(self, kind=""):
        return os.path.join(STATE_DIR, "tuner_epg", f"{self.tid}{kind}.json")

    def stop(self):
        if self.tp:                               # the box can have its tuner back
            b = BOXES.boxes.get(self.tp[0])
            if b:
                b.release(self.tp)
            self.tp = None
        if self.p:
            try:                                  # the whole group: a borrowed capture's ffmpeg too
                os.killpg(self.p.pid, signal.SIGTERM)
            except OSError:
                pass
        if self.p and self.p.poll() is None:
            try:
                self.p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.p.pid, signal.SIGKILL)
                except OSError:
                    self.p.kill()
        self.p = None
        if self.cap:
            try:
                os.unlink(self.cap)
            except OSError:
                pass
            self.cap = None

    def tick(self, now, t, running, users, cfg, via=None, can_borrow=None):
        """users: {tuner id: tuner} of the running tuners that take their guide from this one.
        via: the group of another running tuner on the same transponder (listen to that).
        can_borrow(t): is there a free tuner on the box for it right now."""
        mode = t.get("epg", "dvb")
        svcs = svcs_of(t)
        live = t["mcast"] if running else via
        own = bool(live) and bool(svcs or stations_of(t) or users)   # being received: listen to it
        # not received: borrow a free tuner for a guide-only tuner, or an on-demand one
        # nobody's watching (its guide is wanted anyway); an always-on one that's still
        # starting just waits
        idle = not live and (not svcs and bool(users) or svcs and t.get("on_demand"))
        reads = mode != "off" and t.get("enabled", True) and (own or idle)
        if t.get("epg_from") and svcs and not self.p:
            self.from_shared(t, now)              # the source tuner has read its guide again
        if not reads:
            if self.p:
                self.stop()
            self.next = max(self.next, now + 15)
            return
        if self.p:
            if self.p.poll() is None:
                return
            try:
                self.finish(t, now, users, cfg)
            except Exception as exc:          # a bad capture must never stop the tuners
                log(f"tuners: {self.tid}: reading the guide failed: {exc}")
                self.status = {"at": int(now), "error": str(exc)[:200]}
                self.next = now + 300
            self.stop()
        elif now >= self.next:
            # received: listen to its multicast; not: borrow a free tuner briefly, if there is one
            self.borrowed = not live
            if self.borrowed and can_borrow and not can_borrow(t):
                if not self.status.get("waiting"):
                    self.status = {**self.status, "waiting": True}
                self.next = now + 5                    # cheap: it only asks what's known about the box
                return
            self.status.pop("waiting", None)
            self.tp = boxlib.transponder(t) if self.borrowed else None
            fd, self.cap = tempfile.mkstemp(prefix=f"lulzytuner-epg-{self.tid}-", suffix=".ts")
            os.close(fd)
            pids = [str(p) for p in EPG_PIDS[mode]]
            src = input_args(t) if self.borrowed else mcast_in(live)
            secs = EPG_BORROW_SECONDS[mode] if self.borrowed else EPG_SECONDS[mode]
            cmd = ["tsp", *LIVE, *src, "-P", "filter", *[a for p in pids for a in ("--pid", p)],
                   "-P", "until", "--seconds", str(secs), "-O", "file", self.cap]
            self.p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, start_new_session=True)

    def load(self, kind=""):
        try:
            with open(self.state_path(kind), encoding="utf-8") as f:
                return {k: dvb_epg.from_json(v) for k, v in json.load(f).items()}
        except (OSError, ValueError, KeyError):
            return {}

    def save(self, state, kind=""):
        path = self.state_path(kind)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump({k: dvb_epg.to_json(v) for k, v in state.items()}, f, ensure_ascii=False)
        os.replace(path + ".tmp", path)

    def load_si(self):
        try:
            with open(self.state_path(".si"), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def shared_from(self, t):
        """The source tuner's guide for our channels ({sid: [events]}), or {}."""
        src = t.get("epg_from")
        return Guide(src).load(".shared") if src else {}

    def from_shared(self, t, now):
        """Rewrite the XMLTV whenever the source tuner's guide changes."""
        try:
            m = os.path.getmtime(Guide(t["epg_from"]).state_path(".shared"))
        except OSError:
            return
        if m != self.shared_seen:
            self.shared_seen = m
            self.write(t, now, None, set(), {})

    def finish(self, t, now, users, cfg):
        mode = t.get("epg", "dvb")
        svcs = svcs_of(t)
        want = {int(s) for s in svcs} | {int(s) for u in users.values() for s in svcs_of(u)}
        tables = dvb_epg.load_tables()
        found, sched, actual = dvb_epg.read_eit(self.cap, want, EPG_PIDS[mode] if mode == "freesat" else None)
        otv, otv_err = {}, None
        if mode in dvb_epg.OPENTV:
            try:
                otv, _ = dvb_epg.read_opentv(self.cap, mode, want)
            except OSError:
                otv_err = f"the {dvb_epg.OPENTV[mode]['name']} decoding tables aren't installed: re-run install.sh"
        got = sum(len(v) for k, v in found.items() if k[2] in want) + sum(len(v) for v in otv.values())
        si = dvb_epg.read_si(self.cap)
        if si["services"] or si["bouquets"] or si["transports"]:
            old = self.load_si()
            new = dvb_epg.merge_si(old, si)
            if new != old:
                path = self.state_path(".si")
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path + ".tmp", "w", encoding="utf-8") as f:
                    json.dump(new, f, ensure_ascii=False)
                os.replace(path + ".tmp", path)
        if users:
            # what the other tuners' channels need from here (their own now/next goes on top)
            utc = datetime.datetime.now(datetime.timezone.utc)
            shared, old = {}, self.load(".shared")
            for sid in sorted({s for u in users.values() for s in svcs_of(u)}, key=int):
                new = dvb_epg.for_service(found, actual, int(sid))
                if otv.get(int(sid)):
                    new = dvb_epg.merge(otv[int(sid)], new, utc)
                shared[sid] = dvb_epg.merge(old.get(sid, []), new, utc)
            self.save(shared, ".shared")
        counts = self.write(t, now, found, actual, otv) if svcs else {}
        self.status = {"at": int(now), "events": counts, "heard": got,
                       "schedule": bool(otv) or any(k[2] in want for k in sched)}
        if users:
            self.status["for"] = sorted({u.get("lineup") or uid for uid, u in users.items()})
        if self.borrowed:
            self.status["borrowed"] = True
        if otv_err:
            self.status["error"] = otv_err
        elif not got:
            if self.borrowed and os.path.getsize(self.cap) == 0:
                self.status["error"] = "couldn't get a free tuner on the box (all busy?); trying again in 2 minutes"
            else:
                self.status["error"] = ("nothing for the ticked channels in the guide data here" if sched or actual or otv
                                        else "no guide data on this multiplex (yet)")
        elif not tables:
            self.status["note"] = "decoding tables not installed: compressed text (e.g. Freeview HD) is left out"
        every = EPG_BORROW_EVERY if self.borrowed else EPG_EVERY
        self.next = now + (every if got else 300 if not self.borrowed else 120)
        log(f"tuners: {self.tid}: guide read{' (borrowed a tuner)' if self.borrowed else ''}, {got} events heard" +
            (f", for {', '.join(self.status['for'])}" if users else "") +
            "".join(f", {svcs[k]['name']} {n}" for k, n in counts.items()))

    def write(self, t, now, found, actual, otv):
        """Merge what was just read (+ the source tuner's guide) into our state and write
        the XMLTV for our ticked channels. found=None: nothing new read here, only the
        source tuner's guide changed (our last own read is kept in <id>.own.json, so it
        still goes on top). Returns {sid: number of events}."""
        svcs = svcs_of(t)
        utc = datetime.datetime.now(datetime.timezone.utc)
        state, extra = self.load(), self.shared_from(t)
        mine = self.load(".own") if t.get("epg_from") else {}
        counts, chans = {}, []
        for sid, s in sorted(svcs.items(), key=lambda x: int(x[0])):
            if found is None:
                new = mine.get(sid, [])
            else:
                new = dvb_epg.for_service(found, actual, int(sid))
                if otv.get(int(sid)):
                    new = dvb_epg.merge(otv[int(sid)], new, utc)     # EIT now/next over OpenTV
                mine[sid] = new
            if extra.get(sid):
                new = dvb_epg.merge(extra[sid], new, utc)        # ours over the source tuner's
            state[sid] = dvb_epg.merge(state.get(sid, []), new, utc)
            counts[sid] = len(state[sid])
            chans.append((s["name"], s.get("title") or s["name"], state[sid]))
        self.save({k: v for k, v in state.items() if k in svcs})
        if t.get("epg_from"):
            self.save({k: v for k, v in mine.items() if k in svcs}, ".own")
        out = epg_path(self.tid)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out + ".tmp", "w", encoding="utf-8") as f:
            f.write(dvb_epg.xmltv(chans))
        os.replace(out + ".tmp", out)
        return counts


# ------------------------------------------------------------------ lineups
# "Duplicate operator guide": the operator's channel list (Sky's for a bouquet and region,
# Freeview's numbering), read by the guide tuner, becomes on-demand virtual tuners (one per
# transponder/mux, using the guide tuner's box) whose channels are named <prefix>_<number>.
# They're watched over HTTP (/tv/<prefix>_<number>.ts), listed in channel order first in
# /playlist.m3u, with their guide in /guide.xml. Re-made whenever the operator's list
# changes (every guide read).

def lineup_state_path():
    return os.path.join(STATE_DIR, "lineup_state.json")


def vtuner(src, tun):
    """A virtual tuner on the guide tuner's box for one transponder/mux, or None."""
    ty = src["type"]
    if tun.get("system") == "satellite" and ty in ("satip", "url"):
        q = {"src": (src.get("tuning") or {}).get("src", 1), "freq": f"{tun['freq']:g}", "pol": tun["pol"],
             "msys": tun["msys"], "sr": tun["sr"]}
        for k in ("fec", "mtype", "ro"):
            if tun.get(k):
                q[k] = tun[k]
        if ty == "satip":
            return {"type": "satip", "host": src["host"], **{k: src[k] for k in ("port", "transport") if k in src},
                    "tuning": q}
        u = urllib.parse.urlsplit(src["url"])                    # SAT>IP over HTTP (e.g. minisatip)
        if "freq=" not in u.query:
            return None
        q["src"] = dict(urllib.parse.parse_qsl(u.query)).get("src", q["src"])
        return {"type": "url", "url": urllib.parse.urlunsplit(u._replace(query=urllib.parse.urlencode({**q, "pids": "all"})))}
    if tun.get("system") == "terrestrial" and tun.get("freq_hz"):
        if ty in ("hdhomerun", "hdhomerun_legacy"):
            return {"type": ty, "host": src["host"], "channel": str(tun["freq_hz"]),
                    **({"tuner": "auto"} if ty == "hdhomerun_legacy" else {})}
        if ty == "satip":
            q = {"msys": tun["msys"], "freq": f"{tun['freq_hz'] / 1e6:g}", "bw": tun.get("bw", 8)}
            if tun.get("plp") is not None and tun["msys"] == "dvbt2":
                q["plp"] = tun["plp"]
            return {"type": "satip", "host": src["host"], **{k: src[k] for k in ("port", "transport") if k in src},
                    "tuning": q}
    return None


def expand_lineups(cfg):
    """cfg (checked) -> (virtual tuners {id: tuner}, alt channels {name: {...}}, lineup
    listing {lid: [entries]}). Group addresses are kept in lineup_state.json."""
    try:
        with open(lineup_state_path(), encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    vt, alts, listing = {}, {}, {}
    taken = {s["name"] for t in cfg.get("tuners", {}).values() for s in (t.get("services") or {}).values()}
    for li, (lid, ln) in enumerate(sorted(cfg.get("lineups", {}).items())):
        if not ln.get("enabled", True):
            continue
        src = cfg["tuners"][ln["from"]]
        si = Guide(ln["from"]).load_si()
        if not si or ln["provider"] in dvb_epg.OPENTV and (ln.get("bouquet") is None or ln.get("region") is None):
            listing[lid] = []
            continue
        pre, extra = ln.get("prefix", lid), ln.get("channels") or {}
        rows = []
        for c in dvb_epg.lineup(si, ln["provider"], ln.get("bouquet"), ln.get("region")):
            if c["kind"] == "other" or c["kind"] == "radio" and not ln.get("radio", True):
                continue
            x = extra.get(str(c["sid"]), {})
            if x.get("hidden"):
                continue
            name = f"{pre}_{c['number']}"
            key = biss_key(x)
            how = "source" if x.get("source") else "tuner" if (not c["scrambled"] or key) else None
            if how is None and ln.get("include", "playable") != "all":
                continue
            row = dict(c, title=c["name"], name=name, how=how or "tuner", playable=how is not None)
            if name in taken:
                row.update(how="clash", playable=False)
            elif row["how"] == "source":
                alts[name] = {"lid": lid, "li": li, "sid": c["sid"], "url": x["source"], "title": c["name"]}
            else:
                v = vtuner(src, c["tuning"] or {})
                if not v:
                    row.update(how="untunable", playable=False)
                else:
                    vid = f"{lid}-t{c['tsid']}"
                    t = vt.setdefault(vid, {**v, "on_demand": True, "epg": "off", "epg_from": ln["from"],
                                            "lineup": lid, "services": {}})
                    if "mcast" in (state.get("tuners") or {}).get(vid, {}):
                        t["mcast"] = state["tuners"][vid]["mcast"]
                    svc = {"name": name, "title": c["name"]}
                    old = ((state.get("tuners") or {}).get(vid, {}).get("services") or {}).get(str(c["sid"]))
                    if old:
                        svc["mcast"] = old
                    if key:
                        svc["biss"] = key
                    t["services"][str(c["sid"])] = svc
            rows.append(row)
        listing[lid] = rows
    # alt-source channels: 239.29.<lineup>.<n>, kept
    old_alt = state.get("alt") or {}
    used = {g for n, g in old_alt.items() if n in alts}
    for name in sorted(alts, key=lambda n: (alts[n]["li"], int(n.rsplit("_", 1)[1]))):
        a = alts[name]
        g = old_alt.get(name)
        if not g or not g.startswith(f"{ALT_BASE}{a['li'] + 1}."):
            n = 1
            while f"{ALT_BASE}{a['li'] + 1}.{n}:5000" in used:
                n += 1
            g = f"{ALT_BASE}{a['li'] + 1}.{n}:5000"
            used.add(g)
        a["mcast"] = g
    return vt, alts, listing


def save_lineup_state(cfg, alts):
    st = {"tuners": {vid: {"mcast": t["mcast"], "services": {sid: s["mcast"] for sid, s in t["services"].items()}}
                     for vid, t in cfg.get("tuners", {}).items() if t.get("lineup")},
          "alt": {n: a["mcast"] for n, a in alts.items()}}
    path = lineup_state_path()
    try:
        with open(path, encoding="utf-8") as f:
            if json.load(f) == st:
                return
    except (OSError, ValueError):
        pass
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1, sort_keys=True)
    os.replace(path + ".tmp", path)


def alt_cmd(url, group):
    """A lineup channel from another source (e.g. an HLS link), copied into its group."""
    # ffmpeg reads it; tsp sends it, on loopback only (--local-address), like everything else
    ff = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-rw_timeout", "10000000",
          "-i", url, "-map", "0", "-c", "copy", "-f", "mpegts", "-"]
    return ["tsp", *LIVE, "--buffer-size-mb", "4", "-I", "fork", shlex.join(ff),
            "-O", "ip", "--packet-burst", "7", "--local-address", "127.0.0.1", "--ttl", "1", group]


def write_if_changed(path, content):
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == content:
                return False
    except OSError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(path + ".tmp", path)
    return True


def write_channels(cfg, listing, alts):
    """STATE_DIR/channels.json: every channel serve.py can hand out, in playlist order
    (lineups in their numbering, then the tuners' own channels). serve.py re-reads it
    when it changes."""
    by_name = {s["name"]: s for t in cfg.get("tuners", {}).values() if t.get("lineup")
               for s in t["services"].values()}
    out = []
    for lid, rows in sorted(listing.items()):
        ln = cfg["lineups"][lid]
        section = ln.get("title") or LINEUP_PROVIDERS[ln["provider"]]
        for r in rows:
            g = (by_name.get(r["name"]) or alts.get(r["name"]) or {}).get("mcast")
            if g and r["playable"]:
                out.append({"name": r["name"], "title": r["title"], "group": g, "number": r["number"],
                            "section": section, "radio": r["kind"] == "radio"})
    for tid, t in sorted(cfg.get("tuners", {}).items()):
        if t.get("lineup") or not t.get("enabled", True):
            continue
        for sid, sv in sorted(svcs_of(t).items(), key=lambda x: int(x[0])):
            out.append({"name": sv["name"], "title": sv.get("title") or sv["name"], "group": sv["mcast"],
                        "section": t.get("title") or tid, "radio": False})
        for pid, ens, dsid, st in stations_of(t):
            out.append({"name": st["name"], "title": st.get("title") or st["name"], "group": st["mcast"],
                        "section": ens.get("title") or f"DAB ({tid})", "radio": True})
    write_if_changed(os.path.join(STATE_DIR, "channels.json"), json.dumps(out, indent=1, ensure_ascii=False) + "\n")


def write_lineup_epg(cfg, lid, rows):
    """A lineup's guide (its channels named <prefix>_<number>), into guide.xml."""
    ln = cfg["lineups"][lid]
    guide = Guide(ln["from"]).load(".shared")
    utc = datetime.datetime.now(datetime.timezone.utc)
    chans = [(r["name"], r["title"], dvb_epg.merge([], guide.get(str(r["sid"]), []), utc)) for r in rows if r["playable"]]
    write_if_changed(epg_path(lid), dvb_epg.xmltv(chans))


def guide_parts(cfg):
    """The XMLTV files that make guide.xml, with their mtimes."""
    ids = [tid for tid, t in cfg.get("tuners", {}).items() if not t.get("lineup")] + list(cfg.get("lineups", {}))
    out = []
    for i in sorted(ids):
        try:
            out.append((epg_path(i), os.path.getmtime(epg_path(i))))
        except OSError:
            pass
    return out


def write_guide(parts):
    """STATE_DIR/guide.xml: every tuner's and lineup's guide together (served as /guide.xml)."""
    chans, progs, seen = [], [], set()
    for path, _ in parts:
        try:
            root = ET.parse(path).getroot()
        except (OSError, ET.ParseError):
            continue
        for c in root.findall("channel"):
            if c.get("id") not in seen:
                seen.add(c.get("id"))
                chans.append(c)
        progs += [p for p in root.findall("programme")]
    tv = ET.Element("tv", {"generator-info-name": "lulzytuner"})
    tv.extend(chans)
    tv.extend(progs)
    ET.indent(tv, space=" ")
    write_if_changed(os.path.join(STATE_DIR, "guide.xml"),
                     '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(tv, encoding="unicode") + "\n")


def svcs_of(t):
    return {sid: s for sid, s in (t.get("services") or {}).items() if s.get("enabled", True)}


def effective(cfg):
    """The user's tuners plus the lineups' virtual ones, checked (groups assigned)."""
    vt, alts, listing = expand_lineups(cfg)
    eff = json.loads(json.dumps(cfg))
    # the virtual tuners' groups come from the top (254 down), so the user's tuners (lowest
    # free first) rarely meet them; if one does, the virtual tuner moves
    used = {t["mcast"] for t in eff["tuners"].values()}
    for vid, t in sorted(vt.items()):
        if t.get("mcast") in used:
            t.pop("mcast")
            for sv in t["services"].values():
                sv.pop("mcast", None)
        if t.get("mcast"):
            used.add(t["mcast"])
    n = 254
    for vid, t in sorted(vt.items()):
        if vid in eff["tuners"]:
            continue
        if not t.get("mcast"):
            while f"{GROUP_BASE}{n}:5000" in used:
                n -= 1
            if n < 1:
                raise ConfigError("too many tuners (254 at most)")
            t["mcast"] = f"{GROUP_BASE}{n}:5000"
            used.add(t["mcast"])
        eff["tuners"][vid] = t
    eff = check(eff)
    save_lineup_state(eff, alts)
    return eff, alts, listing


def lineup_inputs(cfg):
    """What a lineup is made from: the guide tuners' SI and guide files (their mtimes)."""
    out = []
    for ln in cfg.get("lineups", {}).values():
        for kind in (".si", ".shared"):
            try:
                out.append(os.path.getmtime(Guide(ln["from"]).state_path(kind)))
            except OSError:
                out.append(None)
    return out


def run_service():
    procs = {}
    guides = {}
    mtime = None
    cfg, eff, alts, listing, made_from, guide_from = {}, {}, {}, {}, None, None
    status_path = os.path.join(runtime_dir(), "tuners_status.json")
    stopping = []
    signal.signal(signal.SIGTERM, lambda *_: stopping.append(1))
    signal.signal(signal.SIGINT, lambda *_: stopping.append(1))
    last_status = None
    seen = {}                                     # watched group -> last time it was joined
    waiting = {}                                  # tuner id -> since when it's waited for a free tuner
    while not stopping:
        try:
            m = os.path.getmtime(CONFIG)
        except OSError:
            m = -1
        if m != mtime:
            mtime = m
            try:
                cfg = check(load())
                made_from = None
            except (ConfigError, ValueError) as exc:
                log(f"tuners: {CONFIG}: {exc}; keeping the previous settings")
        if lineup_inputs(cfg) != made_from:       # settings, or the operator's list/guide changed
            made_from = lineup_inputs(cfg)
            try:
                eff, alts, listing = effective(cfg)
                for lid in listing:
                    write_lineup_epg(eff, lid, listing[lid])
                if listing:
                    log("tuners: lineups: " + ", ".join(f"{lid} {sum(r['playable'] for r in rows)} channels"
                                                        for lid, rows in listing.items()))
            except (ConfigError, ValueError, KeyError) as exc:
                log(f"tuners: lineups: {exc}")
                eff, alts, listing = cfg, {}, {}
            write_channels(eff, listing, alts)
        parts = guide_parts(eff)
        if parts != guide_from:                   # a tuner's or lineup's guide changed
            guide_from = parts
            write_guide(parts)
        now = time.time()
        # on demand: who's watching (the kernel lists the joined groups)
        for g in joined_groups():
            if g.startswith((SVC_BASE, ALT_BASE)):
                if g not in seen:
                    log(f"tuners: {g} is being watched")
                seen[g] = now
        for g in [g for g, t0 in seen.items() if now - t0 > IDLE_STOP]:
            log(f"tuners: nobody has watched {g} for {IDLE_STOP} s")
            del seen[g]
        want = wanted(eff, frozenset(seen))
        for name, a in alts.items():
            if a["mcast"].split(":")[0] in seen:
                want[f"alt:{name}"] = alt_cmd(a["url"], a["mcast"])
        for t in eff.get("tuners", {}).values():
            if t.get("enabled", True) and not t.get("lineup"):
                BOXES.get(t, eff)                 # keep an eye on every box in use, for the settings page
        ours = fit(want, eff, procs, guides, now, waiting)
        # tuners first, so the channels find their multiplex
        for key in sorted(set(procs) - set(want)) + [k for k in procs if k in want and procs[k].argv != want[k]]:
            log(f"tuners: stopping {key}")
            procs.pop(key).stop()
            if key.startswith("tuner:") and key[6:] in eff.get("tuners", {}):
                b, tp = BOXES.get(eff["tuners"][key[6:]], eff)
                if b:
                    b.release(tp)
        for key in sorted(want, key=lambda k: (not k.startswith("tuner:"), k)):
            if key not in procs:
                procs[key] = Proc(key, want[key])
        for p in procs.values():
            p.tick(now)
        tuners = eff.get("tuners", {})
        for tid in set(guides) - set(tuners):
            guides.pop(tid).stop()
        borrowing = {}
        for g in guides.values():
            if g.p and g.borrowed and g.tp:
                borrowing.setdefault(g.tp[0], set()).add(g.tp[1:])

        def can_borrow(t):
            b, tp = BOXES.get(t, eff)
            if not b:
                return True
            mine = ours.get(b.host, set()) | borrowing.get(b.host, set())
            if tp[1:] in mine or BOXES.fits(b, mine | {tp[1:]}, eff, sure=True):
                borrowing.setdefault(b.host, set()).add(tp[1:])
                return True
            return False

        def via(t):
            tp = boxlib.transponder(t)
            if tp:
                for vid, vt in tuners.items():
                    if up.get(vid) and boxlib.transponder(vt) == tp:
                        return vt["mcast"]
            return None
        up = {}
        for tid in tuners:
            tp = procs.get(f"tuner:{tid}")
            up[tid] = bool(tp and tp.p and tp.p.poll() is None and tp.since and now - tp.since > 10)
        for tid, t in tuners.items():
            if t.get("lineup"):
                continue                          # their guide is the lineup's
            users = {u: ut for u, ut in tuners.items()
                     if ut.get("epg_from") == tid and ut.get("enabled", True) and svcs_of(ut) and (up[u] or ut.get("on_demand"))}
            for lid, ln in eff.get("lineups", {}).items():
                # a lineup's guide tuner reads even before the lineup has channels: its first
                # read is where the bouquets and regions to pick from come from
                if ln.get("from") == tid and ln.get("enabled", True) and not any(u.get("lineup") == lid for u in users.values()):
                    users[f"lineup:{lid}"] = {"lineup": lid, "services": {}}
            guides.setdefault(tid, Guide(tid)).tick(now, t, up[tid], users, eff, via=via(t), can_borrow=can_borrow)
        st = {"updated": int(now), "tuners": {}, "lineups": {}, "si": {}}
        idle = {"running": False, "since": None, "restarts": 0}
        for tid, t in tuners.items():
            if t.get("lineup"):
                continue
            tp = procs.get(f"tuner:{tid}")
            st["tuners"][tid] = {"mcast": t.get("mcast"), "url": tuner_url(t), "waiting": tid in waiting,
                                 "epg": guides[tid].status if tid in guides else {},
                                 **(tp.state() if tp else idle),
                                 "services": {sid: {**(procs[f"svc:{tid}:{sid}"].state() if f"svc:{tid}:{sid}" in procs else idle),
                                                    "watched": sv.get("mcast", "").split(":")[0] in seen}
                                              for sid, sv in (t.get("services") or {}).items()},
                                 "stations": {f"{pid}:{dsid}": {**(procs[f"dab:{tid}:{pid}:{dsid}"].state() if f"dab:{tid}:{pid}:{dsid}" in procs else idle),
                                                                "watched": st.get("mcast", "").split(":")[0] in seen}
                                              for pid, ens in (t.get("dab") or {}).items() for dsid, st in (ens.get("stations") or {}).items()}}
            si = Guide(tid).load_si() if t.get("epg", "dvb") != "off" else {}
            if si:
                st["si"][tid] = {"bouquets": [{"id": int(b), "name": v["name"],
                                               "regions": dvb_epg.sky_regions(si, b)} for b, v in sorted(si["bouquets"].items(), key=lambda x: int(x[0]))],
                                 "lcn": len(si.get("lcn", {})), "services": len(si.get("services", {}))}
        by_name = {sv["name"]: (vid, sid, sv) for vid, t in tuners.items() if t.get("lineup")
                   for sid, sv in t["services"].items()}
        for lid, rows in listing.items():
            out = []
            for r in rows:
                e = {k: r[k] for k in ("number", "name", "title", "sid", "kind", "scrambled", "how", "playable")}
                if r["name"] in by_name:
                    vid, sid, sv = by_name[r["name"]]
                    e.update(watched=sv["mcast"].split(":")[0] in seen, waiting=vid in waiting,
                             running=bool(procs.get(f"svc:{vid}:{sid}") and procs[f"svc:{vid}:{sid}"].state()["running"]))
                elif r["name"] in alts:
                    g = alts[r["name"]]["mcast"]
                    e.update(watched=g.split(":")[0] in seen,
                             running=bool(procs.get(f"alt:{r['name']}") and procs[f"alt:{r['name']}"].state()["running"]))
                out.append(e)
            st["lineups"][lid] = out
        labels, inuse = {}, {h: set(v) for h, v in ours.items()}
        for tid, t in tuners.items():
            tp = boxlib.transponder(t)
            if tp and (up.get(tid) or procs.get(f"tuner:{tid}")):
                labels.setdefault(tp, set()).add(t.get("lineup") or tid)
        for gid, g in guides.items():
            if g.p and g.borrowed and g.tp:
                labels.setdefault(g.tp, set()).add(f"{gid} guide")
                inuse.setdefault(g.tp[0], set()).add(g.tp[1:])
        st["boxes"] = BOXES.status(eff, inuse, labels)
        s = json.dumps(st, sort_keys=True)
        if s != last_status:
            try:
                os.makedirs(os.path.dirname(status_path), exist_ok=True)
                with open(status_path + ".tmp", "w") as f:
                    f.write(s)
                os.replace(status_path + ".tmp", status_path)
                last_status = s
            except OSError:
                pass
        time.sleep(1)
    for p in procs.values():
        p.stop()
    for g in guides.values():
        g.stop()


# ------------------------------------------------------------------ scan

def codec(desc):
    d = desc.lower()
    for key, name in (("hevc", "hevc"), ("avc", "h264"), ("mpeg-2 video", "mpeg2"), ("mpeg-1 video", "mpeg1"),
                      ("e-ac-3", "eac3"), ("ac-3", "ac3"), ("aac", "aac"), ("layer ii", "mp2"),
                      ("mpeg-1 audio", "mp2"), ("mpeg-2 audio", "mp2"), ("teletext", "teletext"),
                      ("subtitl", "subtitles")):
        if key in d:
            return name
    return ""


def scan(t, seconds=8, running=None):
    """Read `seconds` of the multiplex and list its channels. If the tuner is already
    running (`running` = its group), read that instead of taking another tuner."""
    with tempfile.TemporaryDirectory(prefix="lulzytuner-scan-") as d:
        ts = os.path.join(d, "scan.ts")
        src = mcast_in(running) if running else input_args(t)
        cmd = ["tsp", *LIVE, *src, "-P", "until", "--seconds", str(seconds), "-O", "file", ts]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=seconds + 25)
        except subprocess.TimeoutExpired:
            raise RuntimeError("no answer from the tuner (timed out)")
        if not os.path.exists(ts) or os.path.getsize(ts) < 188 * 100:
            err = (r.stderr or "").strip().splitlines()
            raise RuntimeError("nothing received from the tuner" + (f": {err[-1]}" if err else ""))
        r = subprocess.run(["tsanalyze", "--json", ts], capture_output=True, text=True, timeout=60)
        a = json.loads(r.stdout)
    pids = {p["id"]: p for p in a.get("pids", [])}
    out = []
    for s in a.get("services", []):
        comps = [pids[p] for p in s.get("pids", []) if p in pids]
        video = [codec(p.get("description", "")) for p in comps if p.get("video")]
        if any(p.get("audio") and not p.get("pes") and p.get("bitrate", 0) > 1_500_000 for p in comps):
            comps = [p for p in comps if not p.get("audio")]      # not real audio: see dab_pid below
            comps_all = [pids[p] for p in s.get("pids", []) if p in pids]
        else:
            comps_all = comps
        audio = [codec(p.get("description", "")) + (f" ({p['language']})" if p.get("language") else "")
                 for p in comps if p.get("audio")]
        # a satellite DAB feed: ETI in a ~2 Mb/s stream that claims to be audio but has no PES
        dab = [p["id"] for p in comps_all if p.get("audio") and not p.get("pes") and p.get("bitrate", 0) > 1_500_000]
        out.append({"sid": s["id"], "name": s.get("name", ""), "provider": s.get("provider", ""),
                    **({"dab_pid": dab[0]} if dab else {}),
                    "type": s.get("type-name", ""), "scrambled": bool(s.get("is-scrambled")),
                    "video": video, "audio": audio,
                    "teletext": any(codec(p.get("description", "")) == "teletext" for p in comps),
                    "bitrate": s.get("bitrate", 0)})
    out.sort(key=lambda s: s["sid"])
    return {"bitrate": a.get("ts", {}).get("bitrate", 0), "services": out}


def tuner_live(tid):
    """Is the service running this tuner right now? (Its status file is rewritten every
    2 s; an old one, e.g. left from before a stop, doesn't count.)"""
    try:
        with open(os.path.join(runtime_dir(), "tuners_status.json")) as f:
            st = json.load(f)
        return time.time() - st.get("updated", 0) < 15 and bool(st["tuners"].get(tid, {}).get("running"))
    except (OSError, ValueError, KeyError, AttributeError):
        return False


def suggest_name(name, sid):
    n = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:40]
    return n or f"service_{sid}"


# ------------------------------------------------------------------ main

def main():
    ap = argparse.ArgumentParser(description="lulzytuner (SAT>IP, HDHomeRun)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    s = sub.add_parser("scan")
    s.add_argument("tuner", nargs="?")
    s.add_argument("--spec", help="tuner as JSON, for one that isn't saved yet")
    s.add_argument("--seconds", type=int, default=8)
    s.add_argument("--json", action="store_true")
    g = sub.add_parser("capture-guide", help="save a tuner's guide data to a file, to check or send in")
    g.add_argument("tuner")
    g.add_argument("--seconds", type=int, default=300)
    g.add_argument("-o", "--output", default=None)
    d = sub.add_parser("dab-list", help="list the stations in a satellite DAB feed")
    d.add_argument("tuner", nargs="?")
    d.add_argument("--spec", help="tuner as JSON, for one that isn't saved yet")
    d.add_argument("--pid", type=int, required=True)
    c = sub.add_parser("check")
    c.add_argument("--config", default=CONFIG)
    a = ap.parse_args()

    if a.cmd == "run":
        run_service()
        return 0
    if a.cmd == "dab-list":
        import dab
        try:
            if a.spec:
                t, running = json.loads(a.spec), False
                t.setdefault("mcast", GROUP_BASE + "254:5000")
            else:
                cfg = check(load())
                if a.tuner not in cfg.get("tuners", {}):
                    raise RuntimeError(f"no tuner '{a.tuner}'")
                t, running = cfg["tuners"][a.tuner], tuner_live(a.tuner)
            src = mcast_in(t["mcast"]) if running else input_args(t)
            print(json.dumps({"ok": True, **dab.list_stations(src, a.pid)}))
        except (RuntimeError, ValueError, KeyError, OSError) as exc:
            print(json.dumps({"ok": False, "error": str(exc)}))
        return 0
    if a.cmd == "capture-guide":
        cfg = check(load())
        if a.tuner not in cfg.get("tuners", {}):
            print(f"no tuner '{a.tuner}' in {CONFIG}", file=sys.stderr)
            return 1
        t = cfg["tuners"][a.tuner]
        out = a.output or f"guide-{a.tuner}-{time.strftime('%Y%m%d-%H%M')}.ts"
        running = tuner_live(a.tuner)
        # PSI/SI (PAT, NIT, SDT/BAT, EIT, TDT), plus the PIDs other guide systems use:
        # 0x30-0x37 and 0x40-0x47 (OpenTV titles/summaries), 3002/3003 (Freesat)
        pids = [0, 0x10, 0x11, 0x12, 0x14, *range(0x30, 0x38), *range(0x40, 0x48), 3002, 3003]
        src = mcast_in(t["mcast"]) if running else input_args(t)
        print(f"capturing {a.seconds} s of guide data from {a.tuner} into {out}...", file=sys.stderr)
        r = subprocess.run(["tsp", *LIVE, *src, "-P", "filter", *[x for p in pids for x in ("--pid", str(p))],
                            "-P", "until", "--seconds", str(a.seconds), "-O", "file", out],
                           timeout=a.seconds + 60)
        size = os.path.getsize(out) if os.path.exists(out) else 0
        print(f"{out}: {size / 1e6:.1f} MB", file=sys.stderr)
        return 0 if r.returncode == 0 and size else 1
    if a.cmd == "check":
        try:
            check(load(a.config))
        except (ConfigError, ValueError) as exc:
            print(f"tuners: {exc}", file=sys.stderr)
            return 1
        print("tuners OK")
        return 0
    # scan
    running = None
    if a.spec:
        t = json.loads(a.spec)
        check({"tuners": {"scan": dict(t, services={})}})
    else:
        cfg = check(load())
        if a.tuner not in cfg.get("tuners", {}):
            print(f"no tuner '{a.tuner}' in {CONFIG}", file=sys.stderr)
            return 1
        t = cfg["tuners"][a.tuner]
        if tuner_live(a.tuner):
            running = t["mcast"]
    try:
        res = scan(t, a.seconds, running)
    except (RuntimeError, ValueError) as exc:
        if a.json:
            print(json.dumps({"ok": False, "error": str(exc)}))
        else:
            print(f"scan failed: {exc}", file=sys.stderr)
        return 1
    if a.json:
        for s in res["services"]:
            s["suggested_name"] = suggest_name(s["name"], s["sid"])
        print(json.dumps({"ok": True, **res}))
        return 0
    print(f"multiplex: {res['bitrate'] / 1e6:.1f} Mb/s, {len(res['services'])} channels")
    for s in res["services"]:
        flags = " SCRAMBLED" if s["scrambled"] else ""
        print(f"{s['sid']:>6}  {s['name'][:28]:<28} {'/'.join(s['video']) or '-':<6} "
              f"{', '.join(s['audio']) or '-'}{'  +teletext' if s['teletext'] else ''}{flags}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
