#!/usr/bin/env python3
"""DAB / DAB+ radio from satellite DAB feeds.

Broadcasters send whole DAB ensembles to their transmitters over satellite as ETI-NA
inside an ordinary DVB stream (on 28.2E 11426H: BBC National DAB, Digital One, Sound
Digital...). They look like a ~2.2 Mb/s "audio" stream with no audio in it. This takes
one apart into its stations:

  ensemble: tuner's multicast -> tsp (keep the feed's PID) -> ts2na -> na2ni
            -> ETI-NI frames to a loopback multicast group, one per ensemble
  station:  that group -> dablin -u -s <station>  (audio untouched: MP2 for DAB,
            HE-AAC/LATM for DAB+) -> ffmpeg -c copy -> MPEG-TS radio channel on stdout

One ensemble process feeds all its stations, so the big tuner stream is read once,
and if na2ni loses sync (it quits) it's restarted at once, the stations just hear a gap.

  dab.py list <group> <pid>                                the ensemble's stations, as JSON
  dab.py ensemble <tuner group> <pid> <offset> <eti group>
  dab.py play <eti group> <station id> <codec mp2|aac> <title> [ensemble]

ts2na/na2ni are from eti-tools (MPL-2.0) and dablin from Debian; install.sh sets them up.
"""
import json
import os
import re
import shlex
import signal
import socket
import struct
import subprocess
import sys
import time

TOOLS = os.environ.get("LULZYTUNER_DAB_TOOLS", "/opt/lulzytuner/libexec")
DABLIN = os.environ.get("LULZYTUNER_DABLIN", "dablin")
OFFSETS = (12, 0)          # where the ETI starts in each packet: 12 on the UK feeds, 0 elsewhere
ANSI = re.compile(r"\x1b\[[0-9;]*m|\x1b\][^\x07]*\x07")
LIVE = ["--realtime", "--initial-input-packets", "100"]
ETI_NI = 6144               # bytes in an ETI-NI frame (one every 24 ms)
RUNNING = True
CHILDREN = []               # what to stop at once on SIGTERM, so blocked reads end


def tool(name):
    return os.path.join(TOOLS, name)


def available():
    """None if everything's there, else what's missing (for the panel)."""
    missing = [n for n in ("ts2na", "na2ni") if not os.access(tool(n), os.X_OK)]
    if not any(os.access(os.path.join(d, DABLIN), os.X_OK) for d in os.environ.get("PATH", "/usr/bin").split(":")) \
            and not os.access(DABLIN, os.X_OK):
        missing.append("dablin")
    return None if not missing else "not installed: " + ", ".join(missing) + " (re-run install.sh)"


def source(src, pid, offset):
    """argv list of the stages up to ETI-NI. src: tsp input plugin args."""
    return [["tsp", *LIVE, "--buffer-size-mb", "2", *src, "-P", "filter", "--pid", str(pid), "-O", "file", "-"],
            [tool("ts2na"), "-p", str(pid), "-s", str(offset)],
            [tool("na2ni")]]


def pipeline(stages, stdout, stderr_last):
    """Start the stages piped together; returns the Popen list."""
    procs, prev = [], None
    for i, argv in enumerate(stages):
        last = i == len(stages) - 1
        p = subprocess.Popen(argv, stdin=prev.stdout if prev else subprocess.DEVNULL,
                             stdout=stdout if last else subprocess.PIPE,
                             stderr=stderr_last if last else subprocess.DEVNULL)
        if prev:
            prev.stdout.close()          # so a stage sees EOF/EPIPE when its neighbour dies
        procs.append(p)
        prev = p
    return procs


def stop(procs):
    for p in procs:
        if p.poll() is None:
            p.terminate()
    for p in procs:
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            p.kill()


def parse(text):
    """dablin's log -> {"ensemble", "stations": [...]}."""
    ens, st, sub = "", {}, {}
    for line in ANSI.sub("", text).splitlines():
        m = re.search(r"EId 0x([0-9A-F]+): ensemble label '([^']*)'", line)
        if m:
            ens = m.group(2).strip()
        m = re.search(r"SId 0x([0-9A-F]+): audio service \(SubChId\s+(\d+), (DAB\+?)\s*, primary\)", line)
        if m:
            st.setdefault(m.group(1).lower(), {}).update(subch=int(m.group(2)), codec="aac" if m.group(3) == "DAB+" else "mp2")
        m = re.search(r"SId 0x([0-9A-F]+): programme service label '([^']*)'(?: \('([^']*)'\))?", line)
        if m:
            st.setdefault(m.group(1).lower(), {}).update(label=m.group(2).strip(), short=(m.group(3) or "").strip())
        m = re.search(r"SId 0x([0-9A-F]+): programme type \(static\): '([^']*)'", line)
        if m:
            st.setdefault(m.group(1).lower(), {})["genre"] = m.group(2)
        m = re.search(r"SubChId\s+(\d+): start .*=\s*(\d+) kBit/s", line)
        if m:
            sub[int(m.group(1))] = int(m.group(2))
    out = []
    for sid, s in st.items():
        if "codec" not in s:
            continue                     # data service, or a secondary component only
        out.append({"sid": sid, "label": s.get("label") or f"station {sid}", "short": s.get("short", ""),
                    "codec": s["codec"], "kbps": sub.get(s["subch"]), "genre": s.get("genre", "")})
    out.sort(key=lambda s: s["label"].lower())
    return {"ensemble": ens, "stations": out}


def list_stations(src, pid, seconds=12):
    """Listen to the feed for a while and list its stations. Tries the usual ETI offsets."""
    err = available()
    if err:
        raise RuntimeError(err)
    last = None
    for offset in OFFSETS:
        stages = source(src, pid, offset) + [[DABLIN, "-1", "-u"]]
        procs = pipeline(stages, subprocess.DEVNULL, subprocess.PIPE)
        os.set_blocking(procs[-1].stderr.fileno(), False)
        buf, t0 = b"", time.time()
        try:
            while time.time() - t0 < seconds:
                try:
                    chunk = procs[-1].stderr.read()
                except (BlockingIOError, OSError):
                    chunk = None
                if chunk:
                    buf += chunk
                elif procs[-1].poll() is not None:
                    break
                res = parse(buf.decode("utf-8", "replace"))
                # every station has its label by now: done early
                if res["ensemble"] and res["stations"] and all(not s["label"].startswith("station ") for s in res["stations"]) \
                        and time.time() - t0 > 5:
                    break
                time.sleep(0.3)
        finally:
            stop(procs)
        res = parse(buf.decode("utf-8", "replace"))
        if res["stations"]:
            res["offset"] = offset
            return res
        last = res
    raise RuntimeError("no DAB ensemble found in that stream" + (" (no signal?)" if not last or not last["ensemble"] else ""))


def _quit(*_):
    global RUNNING
    RUNNING = False
    for p in CHILDREN:
        if p.poll() is None:
            p.terminate()


def log(msg):
    print(f"dab: {msg}", file=sys.stderr, flush=True)


def mcast_rx(group):
    host, port = group.rsplit(":", 1)
    sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sk.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sk.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    sk.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
    sk.bind((host, int(port)))
    sk.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(host) + socket.inet_aton("127.0.0.1"))
    sk.settimeout(1)
    return sk


def mcast_tx():
    sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sk.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton("127.0.0.1"))
    sk.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, struct.pack("b", 1))
    sk.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
    return sk


def ensemble(tuner_group, pid, offset, eti_group):
    """Decode one feed to ETI-NI and send each frame to eti_group, until killed.
    na2ni quits when it loses sync (bad packets): start it again straight away."""
    signal.signal(signal.SIGTERM, _quit)
    signal.signal(signal.SIGINT, _quit)
    src = ["-I", "ip", "--local-address", "127.0.0.1", "--reuse-port", "--buffer-size", "8388608", tuner_group]
    host, port = eti_group.rsplit(":", 1)
    tx, dest, starts = mcast_tx(), (host, int(port)), 0
    while RUNNING:
        procs = pipeline(source(src, pid, offset), subprocess.PIPE, subprocess.DEVNULL)
        CHILDREN[:] = procs
        out, frames, t0 = procs[-1].stdout, 0, time.time()
        starts += 1
        try:
            while RUNNING:
                buf = out.read(ETI_NI)               # na2ni writes whole frames
                if len(buf) < ETI_NI:
                    break
                tx.sendto(buf, dest)
                frames += 1
        except (OSError, ValueError):
            pass
        stop(procs)
        if not RUNNING:
            break
        if starts == 1 or frames:
            log(f"feed {pid}: lost sync after {frames} frames ({time.time() - t0:.0f} s), starting again")
        time.sleep(0.5 if frames else 2)             # no frames at all: no signal yet, don't spin
    return 0


def play(eti_group, sid, codec, title, ensemble_name=""):
    """One station, as an MPEG-TS radio channel on stdout, until killed. Reads its
    ensemble's ETI-NI frames from eti_group; if dablin or ffmpeg stop, they're restarted."""
    signal.signal(signal.SIGTERM, _quit)
    signal.signal(signal.SIGINT, _quit)
    ff = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-analyzeduration", "2000000",
          "-f", "loas" if codec == "aac" else "mp3", "-i", "-", "-map", "0:a", "-c", "copy",
          "-f", "mpegts", "-mpegts_service_type", "digital_radio",
          # every audio frame out straight away: low-bitrate DAB+ would otherwise go in ~1 s clumps
          "-pes_payload_size", "0", "-flush_packets", "1",
          "-metadata", f"service_name={title}", "-metadata", f"service_provider={ensemble_name or 'DAB'}", "-"]
    rx = mcast_rx(eti_group)
    out = sys.stdout.buffer
    while RUNNING:
        # stdbuf: dablin's output would otherwise sit in a 4 KB buffer (a second of DAB+)
        dab = subprocess.Popen(["stdbuf", "-o0", DABLIN, "-u", "-s", "0x" + sid],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        ffp = subprocess.Popen(ff, stdin=dab.stdout, stdout=out, stderr=None)
        dab.stdout.close()
        CHILDREN[:] = [dab, ffp]
        try:
            while RUNNING and dab.poll() is None and ffp.poll() is None:
                try:
                    frame = rx.recv(65536)
                except socket.timeout:
                    continue
                if len(frame) == ETI_NI:
                    dab.stdin.write(frame)
                    dab.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        stop([dab, ffp])
        if RUNNING:
            log(f"{title}: dablin/ffmpeg stopped, starting again")
            time.sleep(1)
    return 0


def main():
    a = sys.argv[1:]
    if a[:1] == ["list"] and len(a) >= 3:
        src = ["-I", "ip", "--local-address", "127.0.0.1", "--reuse-port", "--buffer-size", "4194304", a[1]]
        try:
            print(json.dumps({"ok": True, **list_stations(src, int(a[2]))}))
        except RuntimeError as e:
            print(json.dumps({"ok": False, "error": str(e)}))
        return 0
    if a[:1] == ["ensemble"] and len(a) == 5:
        return ensemble(a[1], int(a[2]), int(a[3]), a[4])
    if a[:1] == ["play"] and len(a) >= 5:
        return play(a[1], a[2].lower().removeprefix("0x"), a[3], a[4], a[5] if len(a) > 5 else "")
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
