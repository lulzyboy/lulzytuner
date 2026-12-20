#!/usr/bin/env python3
"""lulzytuner-web: the settings page (systemd: lulzytuner-web).

Add tuners, scan them, tick channels, set up operator lineups; it writes
/etc/lulzytuner/tuners.json, which the tuner service picks up within a few seconds.

Security
  * password login (PBKDF2 hash in /etc/lulzytuner/web.conf, mode 600):
      lulzytuner password        (or: web.py --set-password)
    Without a password the page refuses every login.
  * only clients from tuners.json "web.allow" (default: loopback + private LAN ranges)
    get an answer at all; failed logins are rate limited
  * session cookie HttpOnly + SameSite=Strict, plus a CSRF token on every change
  * plain HTTP: keep it on the LAN or behind a VPN / TLS reverse proxy

tuners.json "web": {"bind": "0.0.0.0", "port": 8090, "allow": [...]}
"""
import base64
import getpass
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BIN = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, BIN)
import tuners as tunerlib  # noqa: E402

WEB_CONF = os.path.join(tunerlib.ETC, "web.conf")
STATIC = os.path.join(BIN, "web")
SESSION_HOURS = 12
MAX_JSON = 5 << 20
VERSION_FILE = os.path.join(os.path.dirname(BIN), "VERSION")

SESSIONS = {}            # token -> {"csrf", "expires"}
FAILS = {}               # ip -> [count, until]
LOCK = threading.Lock()  # config writes one at a time


def log(msg):
    print(msg, flush=True)


# ------------------------------------------------------------------ password

def hash_password(pw, iterations=310_000):
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def check_password(pw, stored):
    try:
        algo, it, salt, dk = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        got = hashlib.pbkdf2_hmac("sha256", pw.encode(), base64.b64decode(salt), int(it))
        return hmac.compare_digest(got, base64.b64decode(dk))
    except Exception:
        return False


def read_kv(path):
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip().strip('"')
    except OSError:
        pass
    return out


def write_private(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def set_password_cli():
    if len(sys.argv) > 2 and sys.argv[2] == "--random":
        pw = secrets.token_urlsafe(12)
        print(f"new web password: {pw}")
    else:
        pw = getpass.getpass("new password for the settings page: ")
        if len(pw) < 8:
            sys.exit("too short (8 characters at least)")
        if getpass.getpass("again: ") != pw:
            sys.exit("passwords differ")
    write_private(WEB_CONF, "# lulzytuner-web login (PBKDF2). Set with: lulzytuner password\n"
                            f"WEB_PASSWORD_HASH={hash_password(pw)}\n")
    print(f"saved to {WEB_CONF}")


# ------------------------------------------------------------------ helpers

def run(cmd, timeout=60):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return r.returncode, (r.stdout + r.stderr).strip()


def status():
    try:
        with open(os.path.join(tunerlib.runtime_dir(), "tuners_status.json")) as f:
            st = json.load(f)
        st["stale"] = time.time() - st.get("updated", 0) > 15
        return st
    except (OSError, ValueError):
        return {"stale": True}


class Handler(BaseHTTPRequestHandler):
    server_version = "lulzytuner-web"
    sys_version = ""

    def log_message(self, fmt, *args):
        if self.command != "GET":
            log(f"{self.client_address[0]} {fmt % args}")

    # -- plumbing
    def allowed(self):
        try:
            ip = ipaddress.ip_address(self.client_address[0])
            if ip.version == 6 and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            return any(ip in ipaddress.ip_network(str(n), strict=False) for n in self.server.allow)
        except ValueError:
            return False

    def send(self, code, body, ctype="application/json", extra=None):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body, ensure_ascii=False).encode() if ctype == "application/json" else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith(("text", "application/j")) else ""))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; "
                         "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def session(self):
        m = re.search(r"(?:^|;\s*)ltsess=([A-Za-z0-9_-]+)", self.headers.get("Cookie", ""))
        if not m:
            return None
        s = SESSIONS.get(m.group(1))
        if not s or s["expires"] < time.time():
            SESSIONS.pop(m.group(1), None)
            return None
        return m.group(1), s

    def body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_JSON:
            raise ValueError("request too large")
        return json.loads(self.rfile.read(n) or b"{}")

    def http_base(self, cfg):
        """Where the HTTP streams are, as the person at this page reaches this server."""
        h = tunerlib.settings(cfg, "http")
        if h["public_base_url"]:
            return h["public_base_url"].rstrip("/")
        host = self.headers.get("Host", "")
        m = re.fullmatch(r"(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(:\d+)?", host)
        return f"http://{m.group(1) if m else '127.0.0.1'}:{h['port']}"

    # -- routes
    def do_GET(self):
        if not self.allowed():
            return self.send(403, "forbidden", "text/plain")
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self.static("index.html", "text/html")
        if path in ("/app.js", "/app.css"):
            return self.static(path[1:], "text/javascript" if path.endswith(".js") else "text/css")
        if path == "/api/session":
            s = self.session()
            try:
                with open(VERSION_FILE) as f:
                    version = f.read().strip()
            except OSError:
                version = ""
            return self.send(200, {"authed": bool(s), "csrf": s[1]["csrf"] if s else None,
                                   "password_set": bool(read_kv(WEB_CONF).get("WEB_PASSWORD_HASH")),
                                   "host": os.uname().nodename, "version": version})
        s = self.session()
        if not s:
            return self.send(401, {"error": "login required"})
        try:
            if path == "/api/tuners":
                cfg = tunerlib.load()
                return self.send(200, {"config": cfg, "status": status(), "groups": tunerlib.groups(cfg),
                                       "output_default": tunerlib.DEFAULT_OUTPUT, "providers": tunerlib.LINEUP_PROVIDERS,
                                       "http_base": self.http_base(cfg), "http_defaults": tunerlib.HTTP_DEFAULTS})
            if path == "/api/status":
                return self.send(200, status())
            return self.send(404, {"error": "not found"})
        except Exception as e:
            return self.send(500, {"error": str(e)})

    def do_POST(self):
        if not self.allowed():
            return self.send(403, "forbidden", "text/plain")
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/login":
            return self.login()
        s = self.session()
        if not s:
            return self.send(401, {"error": "login required"})
        if not hmac.compare_digest(self.headers.get("X-CSRF", ""), s[1]["csrf"]):
            return self.send(403, {"error": "bad CSRF token, reload the page"})
        if path == "/api/logout":
            SESSIONS.pop(s[0], None)
            return self.send(200, {"ok": True}, extra={"Set-Cookie": "ltsess=; Max-Age=0; Path=/; HttpOnly; SameSite=Strict"})
        try:
            body = self.body_json()
            if path == "/api/tuners":
                return self.save(body.get("config"))
            if path in ("/api/tuners/scan", "/api/tuners/dab-list"):
                if body.get("spec"):
                    args = ["--spec", json.dumps(body["spec"])]
                elif tunerlib.ID_RE.fullmatch(str(body.get("tuner", ""))):
                    args = [body["tuner"]]
                else:
                    return self.send(400, {"error": "tuner or spec needed"})
                if path.endswith("dab-list"):
                    if not str(body.get("pid", "")).isdigit():
                        return self.send(400, {"error": "pid needed"})
                    args = ["dab-list", *args, "--pid", str(body["pid"])]
                else:
                    args = ["scan", *args, "--json"]
                try:
                    code, out = run([sys.executable, os.path.join(BIN, "tuners.py"), *args], timeout=90)
                    line = next(l for l in out.splitlines() if l.startswith('{"ok"'))
                    return self.send(200, json.loads(line))
                except (subprocess.TimeoutExpired, ValueError, StopIteration):
                    return self.send(200, {"ok": False, "error": "it didn't finish (no signal?)"})
            return self.send(404, {"error": "not found"})
        except Exception as e:
            return self.send(400, {"error": str(e)})

    def save(self, cfg):
        with LOCK:
            old = tunerlib.load()
            try:
                cfg = tunerlib.check(cfg)
            except (tunerlib.ConfigError, TypeError, ValueError, AttributeError, KeyError) as e:
                return self.send(200, {"ok": False, "error": str(e)})
            write_private(tunerlib.CONFIG, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
            log(f"{self.client_address[0]} saved the tuners")
            note = ""
            if tunerlib.settings(old, "http") != tunerlib.settings(cfg, "http"):
                code, out = run(["systemctl", "try-restart", "lulzytuner-http.service"], timeout=30)
                note = "" if code == 0 else f" (couldn't restart lulzytuner-http: {out})"
            if tunerlib.settings(old, "web") != tunerlib.settings(cfg, "web"):
                note += " The settings page's own address or allowed networks changed: that takes effect when lulzytuner-web restarts."
            return self.send(200, {"ok": True, "config": cfg, "note": note.strip()})

    def static(self, name, ctype):
        try:
            with open(os.path.join(STATIC, name), "rb") as f:
                return self.send(200, f.read(), ctype)
        except OSError:
            return self.send(404, "not found", "text/plain")

    def login(self):
        ip = self.client_address[0]
        f = FAILS.get(ip, [0, 0])
        if f[1] > time.time():
            return self.send(429, {"error": f"too many attempts, wait {int(f[1] - time.time())} s"})
        stored = read_kv(WEB_CONF).get("WEB_PASSWORD_HASH")
        if not stored:
            return self.send(403, {"error": "no password set yet: run `sudo lulzytuner password` on the server"})
        try:
            pw = self.body_json().get("password", "")
        except Exception:
            pw = ""
        if not check_password(pw, stored):
            f[0] += 1
            if f[0] >= 5:
                f = [0, time.time() + 60]
            FAILS[ip] = f
            log(f"{ip} failed login")
            time.sleep(1)
            return self.send(403, {"error": "wrong password"})
        FAILS.pop(ip, None)
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        now = time.time()
        for t in [t for t, v in SESSIONS.items() if v["expires"] < now]:
            del SESSIONS[t]
        SESSIONS[token] = {"csrf": csrf, "expires": now + SESSION_HOURS * 3600}
        log(f"{ip} logged in")
        return self.send(200, {"ok": True, "csrf": csrf}, extra={
            "Set-Cookie": f"ltsess={token}; Max-Age={SESSION_HOURS * 3600}; Path=/; HttpOnly; SameSite=Strict"})


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--set-password":
        return set_password_cli()
    try:
        w = tunerlib.settings(tunerlib.load(), "web")
    except (OSError, ValueError) as e:
        log(f"{tunerlib.CONFIG}: {e}; using the defaults")
        w = dict(tunerlib.WEB_DEFAULTS)
    srv = ThreadingHTTPServer((w["bind"], int(w["port"])), Handler)
    srv.allow = w["allow"]
    srv.daemon_threads = True
    log(f"lulzytuner-web on http://{w['bind']}:{w['port']}/ (clients allowed from: {', '.join(map(str, w['allow']))})"
        + ("" if read_kv(WEB_CONF).get("WEB_PASSWORD_HASH") else " - NO PASSWORD SET: run `sudo lulzytuner password`"))
    srv.serve_forever()


if __name__ == "__main__":
    main()
