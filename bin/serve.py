#!/usr/bin/env python3
"""lulzytuner-http: the channels over plain HTTP (systemd: lulzytuner-http).

  /tv/<name>.ts     a channel, as MPEG-TS (VLC, Kodi, TV apps, or a Lulzycast source)
  /playlist.m3u     every channel, lineups first in their numbering
  /guide.xml        the TV guide for all of them (XMLTV; channel ids = stream names)

Watching a channel joins its loopback multicast group (239.28.x.y / 239.29.x.y); the
tuner service sees that and starts the channel (and the tuner) if it isn't running, and
stops it a few seconds after the last viewer. So the first viewer waits a few seconds.

Who may connect: tuners.json "http": {"bind", "port" (8091), "allow" (default: your
local network), "public_base_url" (the address used in the playlist; default: whatever
address the player used)}. Behind a reverse proxy the proxy is the client (loopback).
"""
import ipaddress
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import tuners  # noqa: E402

CHANNELS = os.path.join(tuners.STATE_DIR, "channels.json")
GUIDE = os.path.join(tuners.STATE_DIR, "guide.xml")
FIRST_DATA = 25        # seconds to wait for a channel to start (tuning, finding the channel)
STALL = 15             # seconds without data before a viewer is dropped
HOST_RE = re.compile(r"^[A-Za-z0-9.-]+(:\d{1,5})?$|^\[[0-9A-Fa-f:.]+\](:\d{1,5})?$")

_cache = {"mtime": None, "list": [], "by_name": {}}
_lock = threading.Lock()


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def channels():
    """The channel list from the tuner service (re-read when it changes)."""
    try:
        m = os.path.getmtime(CHANNELS)
    except OSError:
        m = None
    with _lock:
        if m != _cache["mtime"]:
            try:
                with open(CHANNELS, encoding="utf-8") as f:
                    lst = json.load(f)
            except (OSError, ValueError):
                lst = []
            _cache.update(mtime=m, list=lst, by_name={c["name"]: c for c in lst})
        return _cache["list"], _cache["by_name"]


def m3u_text(s):
    return str(s).replace("\n", " ").replace('"', "'").replace(",", " ")


class Handler(BaseHTTPRequestHandler):
    server_version = "lulzytuner"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def allowed(self):
        try:
            ip = ipaddress.ip_address(self.client_address[0])
            if ip.version == 6 and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            return any(ip in ipaddress.ip_network(str(n), strict=False) for n in self.server.cfg["allow"])
        except ValueError:
            return False

    def reply(self, code, body, ctype="text/plain; charset=utf-8", head=False):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def base(self):
        b = self.server.cfg.get("public_base_url", "").rstrip("/")
        if b:
            return b
        host = self.headers.get("Host", "")
        if not HOST_RE.match(host):
            host = f"{self.server.server_address[0]}:{self.server.server_address[1]}"
        return f"http://{host}"

    def do_HEAD(self):
        self.do_GET(head=True)

    def do_GET(self, head=False):
        if not self.allowed():
            return self.reply(403, "forbidden\n", head=head)
        path = urllib.parse.urlsplit(self.path).path
        lst, by_name = channels()
        if path == "/playlist.m3u":
            base = self.base()
            out = [f'#EXTM3U x-tvg-url="{base}/guide.xml" url-tvg="{base}/guide.xml"']
            for c in lst:
                attrs = f'tvg-id="{m3u_text(c["name"])}" tvg-name="{m3u_text(c["title"])}" group-title="{m3u_text(c["section"])}"'
                if c.get("number") is not None:
                    attrs += f' tvg-chno="{int(c["number"])}"'
                if c.get("radio"):
                    attrs += ' radio="true"'
                out += [f'#EXTINF:-1 {attrs},{m3u_text(c["title"])}', f'{base}/tv/{c["name"]}.ts']
            return self.reply(200, "\n".join(out) + "\n", "audio/x-mpegurl; charset=utf-8", head)
        if path == "/guide.xml":
            try:
                with open(GUIDE, "rb") as f:
                    return self.reply(200, f.read(), "application/xml; charset=utf-8", head)
            except OSError:
                return self.reply(200, '<?xml version="1.0" encoding="UTF-8"?>\n<tv/>\n', "application/xml; charset=utf-8", head)
        m = re.fullmatch(r"/tv/([a-z0-9][a-z0-9_-]{0,63})\.ts", path)
        if m:
            c = by_name.get(m.group(1))
            if not c:
                return self.reply(404, "no such channel\n", head=head)
            if head:
                self.send_response(200)
                self.send_header("Content-Type", "video/mp2t")
                self.end_headers()
                return
            return self.stream(c)
        if path in ("/", "/index.html"):
            return self.reply(200, "lulzytuner\n\n/playlist.m3u   every channel\n/guide.xml      the TV guide\n"
                                   "/tv/<name>.ts   one channel\n", head=head)
        return self.reply(404, "not found\n", head=head)

    def stream(self, c):
        group, port = c["group"].rsplit(":", 1)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
            sock.bind((group, int(port)))
            # joining is what tells the tuner service somebody's watching
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                            socket.inet_aton(group) + socket.inet_aton("127.0.0.1"))
            who = self.client_address[0]
            log(f"{who} watching {c['name']}")
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            sock.settimeout(FIRST_DATA)
            sent = 0
            t0 = time.time()
            while True:
                try:
                    data = sock.recv(65536)
                except socket.timeout:
                    log(f"{who} {c['name']}: " + ("nothing from the tuner" if not sent else "the channel stopped sending"))
                    break
                if not sent:
                    sock.settimeout(STALL)
                self.wfile.write(data)
                sent += len(data)
            log(f"{who} stopped watching {c['name']} ({sent / 1e6:.0f} MB in {time.time() - t0:.0f} s)")
        except (BrokenPipeError, ConnectionResetError):
            log(f"{self.client_address[0]} stopped watching {c['name']}")
        except OSError as e:
            log(f"{c['name']}: {e}")
        finally:
            sock.close()


def main():
    try:
        cfg = tuners.settings(tuners.load(), "http")
    except (OSError, ValueError) as e:
        log(f"lulzytuner-http: {tuners.CONFIG}: {e}; using the defaults")
        cfg = dict(tuners.HTTP_DEFAULTS)
    srv = ThreadingHTTPServer((cfg["bind"], int(cfg["port"])), Handler)
    srv.daemon_threads = True
    srv.cfg = cfg
    log(f"lulzytuner-http on http://{cfg['bind']}:{cfg['port']}/ (clients allowed from: {', '.join(map(str, cfg['allow']))})")
    srv.serve_forever()


if __name__ == "__main__":
    main()
