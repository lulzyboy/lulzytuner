#!/usr/bin/env bash
# Install or upgrade lulzytuner. Safe to re-run.
#
#   sudo ./install.sh
#
# Coming from Lulzycast 1.1 (where tuners were built in): your tuners are picked up from
# /etc/lulzycast/tuners.json the first time, and Lulzycast's own tuner service is
# switched off (the two would fight over the same tuners).
set -euo pipefail

SRC="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
PREFIX=/opt/lulzytuner
ETC=/etc/lulzytuner
CONFIG="$ETC/tuners.json"
TSDUCK_VERSION="3.43-4549"

case "${1:-}" in -h|--help) sed -n '2,9p' "$0"; exit 0 ;; esac

say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
die() { printf '\033[31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "run as root"
[[ "$(dpkg --print-architecture)" == amd64 ]] || die "only amd64 is supported"
. /etc/os-release
echo "lulzytuner $(cat "$SRC/VERSION") on ${PRETTY_NAME}"

export DEBIAN_FRONTEND=noninteractive
APT_UPDATED=0
apt_install() {
  if [[ $APT_UPDATED == 0 ]]; then apt-get update -qq; APT_UPDATED=1; fi
  apt-get install -y -qq --no-install-recommends "$@"
}

# ---------------------------------------------------------------- dependencies
say "Dependencies"
need=()
command -v python3 >/dev/null || need+=(python3)
command -v ffmpeg  >/dev/null || need+=(ffmpeg)
command -v curl    >/dev/null || need+=(curl)
[[ ${#need[@]} -eq 0 ]] || apt_install "${need[@]}"
# older HDHomeRuns (HDHR3 and so on) are driven with hdhomerun_config; optional
command -v hdhomerun_config >/dev/null || apt_install hdhomerun-config >/dev/null 2>&1 \
  || echo "hdhomerun-config isn't available here (only needed for older HDHomeRuns)"

# Any TSDuck >= $TSDUCK_VERSION is accepted (packaged or built from source).
tsp_version() { tsp --version 2>&1 | grep -oE 'version [0-9]+\.[0-9]+(-[0-9]+)?' | cut -d' ' -f2 || true; }
have_tsp="$(command -v tsp >/dev/null && tsp_version || true)"
if [[ -z "$have_tsp" ]] || ! dpkg --compare-versions "$have_tsp" ge "$TSDUCK_VERSION"; then
  [[ -n "$have_tsp" ]] && echo "found TSDuck $have_tsp, need >= $TSDUCK_VERSION"
  case "${ID}${VERSION_ID%%.*}" in
    debian13) deb="tsduck_${TSDUCK_VERSION}.debian13_amd64.deb" ;;
    ubuntu24) deb="tsduck_${TSDUCK_VERSION}.ubuntu24_amd64.deb" ;;
    ubuntu25) deb="tsduck_${TSDUCK_VERSION}.ubuntu25_amd64.deb" ;;
    *) die "no TSDuck ${TSDUCK_VERSION} package for ${PRETTY_NAME}; install TSDuck >= ${TSDUCK_VERSION} yourself (https://tsduck.io) and re-run" ;;
  esac
  if [[ ! -f "$SRC/debs/$deb" ]]; then
    echo "downloading $deb"
    mkdir -p "$SRC/debs"
    curl -fsSL -o "$SRC/debs/$deb" "https://github.com/tsduck/tsduck/releases/download/v${TSDUCK_VERSION}/$deb" \
      || die "could not download $deb"
  fi
  if [[ $APT_UPDATED == 0 ]]; then apt-get update -qq; APT_UPDATED=1; fi
  apt-get install -y -qq "$SRC/debs/$deb"
fi
echo "tsduck $(tsp_version), $(ffmpeg -version | head -1 | cut -d' ' -f1-3), python $(python3 -V | cut -d' ' -f2)"

# ---------------------------------------------------------------- files
say "Installing to $PREFIX"
B="$PREFIX/bin"; U=/etc/systemd/system
fp() { (cat "$@" 2>/dev/null || true) | sha256sum; }
fingerprints() {
  echo "engine=$(fp "$B/tuners.py" "$B/dvb_epg.py" "$B/hdhr_legacy.py" "$B/dab.py" "$B/boxes.py" "$U/lulzytuner.service")"
  echo "http=$(fp "$B/serve.py" "$B/tuners.py" "$B/boxes.py" "$B/dvb_epg.py" "$U/lulzytuner-http.service")"
  echo "web=$(fp "$B/web.py" "$B/tuners.py" "$B/boxes.py" "$B/dvb_epg.py" "$B/web/index.html" "$B/web/app.js" "$B/web/app.css" "$PREFIX/VERSION" "$U/lulzytuner-web.service")"
}
declare -A before after
while IFS='=' read -r k v; do before[$k]="$v"; done < <(fingerprints)
install -d -m 755 "$B" "$B/web" /var/lib/lulzytuner
install -d -m 700 "$ETC"
install -m 755 "$SRC"/bin/tuners.py "$SRC"/bin/dvb_epg.py "$SRC"/bin/hdhr_legacy.py "$SRC"/bin/serve.py "$SRC"/bin/web.py \
               "$SRC"/bin/dab.py "$SRC"/bin/boxes.py "$SRC"/bin/lulzytuner "$B/"
install -m 644 "$SRC"/bin/web/index.html "$SRC"/bin/web/app.js "$SRC"/bin/web/app.css "$B/web/"
install -m 644 "$SRC/README.md" "$SRC/VERSION" "$SRC/LICENSE" "$PREFIX/"
ln -sf "$B/lulzytuner" /usr/local/bin/lulzytuner

# Decoding tables for compressed TV guide text (Freeview HD, Freesat, Sky's 7-day guide).
# Not part of lulzytuner: downloaded from tvheadend (GPL), pinned to one version.
EPG_TABLES="$PREFIX/share/epg"
if ! grep -qs "$(python3 -B -c 'import sys; sys.path.insert(0, sys.argv[1]); import dvb_epg; print(dvb_epg.TVH)' "$SRC/bin")" "$EPG_TABLES/SOURCE.txt"; then
  if python3 -B "$SRC/bin/dvb_epg.py" fetch-tables "$EPG_TABLES" >/dev/null 2>&1; then
    echo "TV guide decoding tables: downloaded"
  else
    echo "TV guide decoding tables: download failed (Freeview HD / Freesat / Sky guides need them; re-run install.sh later)"
  fi
fi

# DAB radio off satellite DAB feeds: dablin (Debian) + ts2na/na2ni from eti-tools
# (MPL-2.0), built from one pinned version. Optional: if it fails, only DAB is missing.
ETI_COMMIT=a5aafd292478f7eb8a54185b55057b442fb54556
LIBEXEC="$PREFIX/libexec"
command -v dablin >/dev/null || apt_install dablin >/dev/null 2>&1 || echo "dablin isn't available here (only needed for DAB radio)"
if ! grep -qs "$ETI_COMMIT" "$LIBEXEC/ETI-TOOLS.txt" || [[ ! -x "$LIBEXEC/ts2na" || ! -x "$LIBEXEC/na2ni" ]]; then
  if (command -v gcc >/dev/null && command -v make >/dev/null) || apt_install gcc make libc6-dev >/dev/null 2>&1; then
    tmp="$(mktemp -d)"
    if curl -fsSL "https://github.com/piratfm/eti-tools/archive/$ETI_COMMIT.tar.gz" | tar -xz -C "$tmp" --strip-components=1 \
       && make -s -C "$tmp" ts2na na2ni >/dev/null 2>&1; then
      install -d -m 755 "$LIBEXEC"
      install -m 755 "$tmp/ts2na" "$tmp/na2ni" "$LIBEXEC/"
      printf 'ts2na and na2ni from eti-tools (MPL-2.0), https://github.com/piratfm/eti-tools\ncommit %s\n' "$ETI_COMMIT" > "$LIBEXEC/ETI-TOOLS.txt"
      echo "DAB tools (eti-tools ts2na/na2ni): built"
    else
      echo "DAB tools: couldn't download or build eti-tools (only needed for DAB radio; re-run install.sh later)"
    fi
    rm -rf "$tmp"
  else
    echo "DAB tools: no compiler available (only needed for DAB radio)"
  fi
fi

install -m 644 "$SRC/sysctl/90-lulzytuner-udp.conf" /etc/sysctl.d/
sysctl -q -p /etc/sysctl.d/90-lulzytuner-udp.conf
install -m 644 "$SRC"/systemd/*.service "$U/"
systemctl daemon-reload
while IFS='=' read -r k v; do after[$k]="$v"; done < <(fingerprints)
changed() { [[ "${before[$1]:-}" != "${after[$1]:-}" ]]; }

# ---------------------------------------------------------------- from Lulzycast 1.1
fresh=0
if [[ ! -f "$CONFIG" ]]; then
  fresh=1
  OLD=/etc/lulzycast/tuners.json
  if [[ -f "$OLD" ]]; then
    say "Taking your tuners from Lulzycast"
    install -m 600 "$OLD" "$CONFIG"
    echo "copied $OLD -> $CONFIG (the old file is left as it was)"
    # guide data read by a Lulzycast 1.2 test version, if any
    [[ -d /var/lib/lulzycast/tuner_epg ]] && cp -a /var/lib/lulzycast/tuner_epg /var/lib/lulzytuner/ 2>/dev/null || true
  fi
fi
if systemctl list-unit-files lulzycast-tuners.service >/dev/null 2>&1 \
   && systemctl is-enabled --quiet lulzycast-tuners.service 2>/dev/null; then
  echo "switching off Lulzycast's own tuner service (lulzycast-tuners): lulzytuner does it now"
  systemctl disable --now --quiet lulzycast-tuners.service || true
fi

# ---------------------------------------------------------------- start
say "Starting"
systemctl enable --quiet lulzytuner.service lulzytuner-http.service lulzytuner-web.service
for k_ in engine http web; do
  unit=lulzytuner; [[ $k_ == http ]] && unit=lulzytuner-http; [[ $k_ == web ]] && unit=lulzytuner-web
  if changed "$k_" && systemctl is-active --quiet "$unit"; then
    echo "restarting $unit (updated)"; systemctl restart "$unit"
  else
    systemctl start "$unit"
  fi
done

port() { python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import tuners; print(tuners.settings(tuners.load(), sys.argv[2])["port"])' "$B" "$1" 2>/dev/null || echo "$2"; }
if [[ $fresh == 1 ]]; then
  say "Done"
  cat <<TXT
  Next:
    1. sudo lulzytuner password          (pick a password for the settings page)
    2. open http://<this server>:$(port web 8090)/ from your home network
    3. Add a tuner, Scan, tick the channels you want, Save.
  Your channels are then at http://<this server>:$(port http 8091)/playlist.m3u
  The settings page only answers on your local network. Don't open it to the internet.
TXT
else
  echo; lulzytuner status || true
fi
