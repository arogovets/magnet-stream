#!/usr/bin/env bash
# Movie Night installer (Linux). Run once:   bash install.sh   (from the folder it should live in)
# Safe to run again: it updates the app and keeps your movies and settings.
# No root needed. It installs into this folder and adds a user service that
# starts at login and restarts itself if it ever crashes.
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP="$ROOT/app"; TOOLS="$ROOT/tools"; LOGS="$ROOT/logs"
mkdir -p "$TOOLS" "$LOGS" "$ROOT/data"
exec > >(tee -a "$LOGS/install.log") 2>&1
B=$'\033[1m'; Y=$'\033[1;33m'; G=$'\033[1;32m'; R=$'\033[1;31m'; N=$'\033[0m'
step() { printf '%s▶ %s%s\n' "$Y" "$*" "$N"; }
ok()   { printf '%s✔ %s%s\n' "$G" "$*" "$N"; }
warn() { printf '%s! %s%s\n' "$R" "$*" "$N"; }
echo "== Movie Night install $(date) =="

ARCH="$(uname -m)"
fetch() { # url dest
  if command -v curl >/dev/null; then curl -fsSL --retry 3 --connect-timeout 20 -o "$2" "$1"
  else wget -q -O "$2" "$1"; fi
}

# 1) unpack the app: the single-file installer carries it at the end of this file
#    (scripts/build-installer.sh); a git checkout has the app/ folder next to this script.
step "Unpacking the app"
PAYLOAD_LINE=$(awk '/^__PAYLOAD_BELOW__$/{print NR + 1; exit}' "${BASH_SOURCE[0]}")
if [ -n "$PAYLOAD_LINE" ] && [ -n "$(tail -n +"$PAYLOAD_LINE" "${BASH_SOURCE[0]}" | head -c 16)" ]; then
  rm -rf "$APP.new" && mkdir -p "$APP.new"
  if tail -n +"$PAYLOAD_LINE" "${BASH_SOURCE[0]}" | base64 -d | tar -xz -C "$APP.new"; then
    rm -rf "$APP.old"; [ -d "$APP" ] && mv "$APP" "$APP.old"; mv "$APP.new/app" "$APP"; rm -rf "$APP.new" "$APP.old"
    ok "App files in $APP"
  else
    warn "Could not unpack the app payload"; exit 1
  fi
elif [ -f "$APP/server.py" ]; then
  ok "Using the app files in $APP"
else
  warn "No app files found next to this script"; exit 1
fi

# 2) ffmpeg + ffprobe (system copy if it has H.264, otherwise a static build in tools/)
step "Checking ffmpeg"
FFMPEG=""; FFPROBE=""
if command -v ffmpeg >/dev/null && command -v ffprobe >/dev/null && ffmpeg -hide_banner -encoders 2>/dev/null | grep -q libx264; then
  FFMPEG="$(command -v ffmpeg)"; FFPROBE="$(command -v ffprobe)"; ok "Using system ffmpeg: $FFMPEG"
elif [ -x "$TOOLS/ffmpeg/ffmpeg" ] && [ -x "$TOOLS/ffmpeg/ffprobe" ]; then
  FFMPEG="$TOOLS/ffmpeg/ffmpeg"; FFPROBE="$TOOLS/ffmpeg/ffprobe"; ok "Using ffmpeg in tools/"
fi
# Homebrew (standard on Bluefin) is the preferred way to add ffmpeg when the system lacks it.
if [ -z "$FFMPEG" ]; then
  BREW="$(command -v brew || true)"
  for b in /home/linuxbrew/.linuxbrew/bin/brew "$HOME/.homebrew/bin/brew" "$HOME/.linuxbrew/bin/brew"; do
    [ -z "$BREW" ] && [ -x "$b" ] && BREW="$b"
  done
  if [ -n "$BREW" ]; then
    step "Installing ffmpeg with Homebrew (a few minutes)"
    BPFX="$("$BREW" --prefix)"
    if [ -x "$BPFX/bin/ffmpeg" ] || HOMEBREW_NO_AUTO_UPDATE=1 "$BREW" install ffmpeg; then
      if [ -x "$BPFX/bin/ffmpeg" ] && [ -x "$BPFX/bin/ffprobe" ]; then
        FFMPEG="$BPFX/bin/ffmpeg"; FFPROBE="$BPFX/bin/ffprobe"; ok "Using Homebrew ffmpeg: $FFMPEG"
      fi
    fi
  fi
fi
if [ -z "$FFMPEG" ]; then
  step "Downloading a static ffmpeg release build (about 40 MB)"
  case "$ARCH" in aarch64|arm64) JVS=arm64 ;; *) JVS=amd64 ;; esac
  tmp="$(mktemp -d)"
  if fetch "https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-$JVS-static.tar.xz" "$tmp/ff.tar.xz"; then
    mkdir -p "$tmp/x" && tar -xJf "$tmp/ff.tar.xz" -C "$tmp/x"
    mkdir -p "$TOOLS/ffmpeg"
    find "$tmp/x" -type f \( -name ffmpeg -o -name ffprobe \) -exec cp {} "$TOOLS/ffmpeg/" \;
    chmod +x "$TOOLS/ffmpeg/"* 2>/dev/null
  fi
  rm -rf "$tmp"
  if [ -x "$TOOLS/ffmpeg/ffmpeg" ] && "$TOOLS/ffmpeg/ffmpeg" -hide_banner -version >/dev/null 2>&1; then
    FFMPEG="$TOOLS/ffmpeg/ffmpeg"; FFPROBE="$TOOLS/ffmpeg/ffprobe"; ok "ffmpeg installed in tools/"
  else
    warn "Could not get ffmpeg. Videos that need converting won't play until it's installed."
  fi
fi

# 3) Python environment (uv gives a private Python 3.12 so nothing system-wide changes)
step "Setting up Python packages"
PKGS="subliminal guessit ffsubsync qrcode charset-normalizer libtorrent faster-whisper"
PY=""
UV="$(command -v uv || true)"
if [ -z "$UV" ] && [ -x "$TOOLS/uv/uv" ]; then UV="$TOOLS/uv/uv"; fi
if [ -z "$UV" ]; then
  if fetch "https://astral.sh/uv/install.sh" "$TOOLS/uv-install.sh"; then
    env UV_INSTALL_DIR="$TOOLS/uv" UV_NO_MODIFY_PATH=1 INSTALLER_NO_MODIFY_PATH=1 sh "$TOOLS/uv-install.sh" >/dev/null 2>&1
    [ -x "$TOOLS/uv/uv" ] && UV="$TOOLS/uv/uv"
  fi
fi
if [ -n "$UV" ]; then
  export UV_PYTHON_INSTALL_DIR="$TOOLS/python"
  if [ ! -x "$TOOLS/venv/bin/python" ]; then "$UV" venv --quiet --python 3.12 "$TOOLS/venv" || true; fi
  if [ -x "$TOOLS/venv/bin/python" ]; then
    "$UV" pip install --quiet --python "$TOOLS/venv/bin/python" $PKGS || \
      for p in $PKGS; do "$UV" pip install --quiet --python "$TOOLS/venv/bin/python" "$p" || warn "optional package $p failed"; done
    PY="$TOOLS/venv/bin/python"
  fi
fi
if [ -z "$PY" ] && command -v python3 >/dev/null; then
  [ -x "$TOOLS/venv/bin/python" ] || python3 -m venv "$TOOLS/venv" || true
  if [ -x "$TOOLS/venv/bin/python" ]; then
    "$TOOLS/venv/bin/python" -m pip install --quiet --upgrade pip >/dev/null 2>&1
    for p in $PKGS; do "$TOOLS/venv/bin/python" -m pip install --quiet "$p" || warn "optional package $p failed"; done
    PY="$TOOLS/venv/bin/python"
  else
    PY="$(command -v python3)"
  fi
fi
[ -z "$PY" ] && { warn "Python 3 is required but was not found"; exit 1; }
"$PY" -c "import subliminal, guessit" 2>/dev/null && ok "Subtitle search packages ready" || warn "subliminal missing: YIFY search still works"
"$PY" -c "import ffsubsync" 2>/dev/null && ok "Auto-sync (ffsubsync) ready" || warn "ffsubsync missing: use the Sync buttons on the TV if timing is off"

# 4) settings
PORT=8765
if [ -f "$ROOT/config.json" ]; then
  PORT=$("$PY" -c "import json;print(json.load(open('$ROOT/config.json')).get('port',8765))" 2>/dev/null || echo 8765)
fi
"$PY" - "$ROOT/config.json" "$PORT" "$FFMPEG" "$FFPROBE" <<'PYEOF'
import json, sys, os
path, port, ff, fp = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]
cfg = {}
if os.path.exists(path):
    try: cfg = json.load(open(path))
    except Exception: cfg = {}
cfg.setdefault("port", port)
cfg.setdefault("autosync", True)
cfg.setdefault("opensubtitles", {"username": "", "password": "", "apikey": ""})
if ff: cfg["ffmpeg"], cfg["ffprobe"] = ff, fp
json.dump(cfg, open(path, "w"), indent=1)
PYEOF

# 5) user service: starts at login, restarts on crash
step "Installing the background service"
UNIT_DIR="$HOME/.config/systemd/user"
SERVICE_OK=0
if command -v systemctl >/dev/null && systemctl --user show-environment >/dev/null 2>&1; then
  mkdir -p "$UNIT_DIR"
  cat > "$UNIT_DIR/movienight.service" <<EOF
[Unit]
Description=Movie Night (phone upload -> TV player)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
Environment=MOVIENIGHT_ROOT=$ROOT
Environment=PYTHONUNBUFFERED=1
ExecStart=$PY $APP/supervisor.py
Restart=always
RestartSec=3
Nice=5

[Install]
WantedBy=default.target
EOF
  systemctl --user daemon-reload
  systemctl --user enable movienight.service >/dev/null 2>&1
  systemctl --user restart movienight.service && SERVICE_OK=1
  loginctl --no-ask-password enable-linger "$USER" >/dev/null 2>&1 || true
fi
if [ "$SERVICE_OK" != 1 ]; then
  warn "systemd user services unavailable; starting it directly and adding a login autostart entry"
  pkill -f "$APP/supervisor.py" 2>/dev/null
  MOVIENIGHT_ROOT="$ROOT" nohup setsid "$PY" "$APP/supervisor.py" >>"$LOGS/supervisor.out" 2>&1 &
  mkdir -p "$HOME/.config/autostart"
  cat > "$HOME/.config/autostart/movienight.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Movie Night server
Exec=env MOVIENIGHT_ROOT=$ROOT $PY $APP/supervisor.py
X-GNOME-Autostart-enabled=true
NoDisplay=true
EOF
fi

# 6) wait for it to answer, then for the self-test it runs on first start
step "Starting"
for i in $(seq 1 40); do
  if curl -fs "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1 || \
     "$PY" -c "import urllib.request,sys;urllib.request.urlopen('http://127.0.0.1:$PORT/api/health',timeout=2)" 2>/dev/null; then
    ok "Server is running"; break; fi
  sleep 1
done
REAL_PORT=$("$PY" -c "import json;print(json.load(open('$ROOT/status.json'))['server']['port'])" 2>/dev/null || echo "$PORT")

# 7) firewall (Fedora/Bluefin): make sure the TV can reach the port
if command -v firewall-cmd >/dev/null && firewall-cmd --state >/dev/null 2>&1; then
  # Only the zone of the network the TV is on (the interface with the default route),
  # not every active zone (that list also has "(default)" markers and docker/VM zones).
  IFACE=$(ip -4 route show default 2>/dev/null | awk '{for(i=1;i<NF;i++) if($i=="dev"){print $(i+1); exit}}')
  ZONES=""
  if [ -n "$IFACE" ]; then ZONES=$(firewall-cmd --get-zone-of-interface="$IFACE" 2>/dev/null) || ZONES=""; fi
  [ -z "$ZONES" ] && ZONES=$(firewall-cmd --get-default-zone 2>/dev/null)
  for Z in $ZONES; do
    if firewall-cmd --zone="$Z" --query-port="$REAL_PORT/tcp" >/dev/null 2>&1 || \
       firewall-cmd --zone="$Z" --list-ports 2>/dev/null | grep -q "1025-65535/tcp"; then
      ok "Firewall zone '$Z' already allows port $REAL_PORT"
    else
      warn "Firewall zone '$Z' blocks port $REAL_PORT; opening it (may ask for your password once)"
      sudo firewall-cmd --zone="$Z" --add-port="$REAL_PORT/tcp" --permanent && sudo firewall-cmd --reload \
        && ok "Opened port $REAL_PORT" || warn "Couldn't open the firewall port; the TV may not connect"
    fi
  done
fi

step "Running the self-test (convert a sample, subtitles, network)…"
for i in $(seq 1 180); do
  R=$("$PY" -c "
import json
s=json.load(open('$ROOT/status.json')).get('selftest') or {}
print('wait' if s.get('running') or 'ok' not in s else ('pass' if s['ok'] else 'fail'))" 2>/dev/null || echo wait)
  [ "$R" != wait ] && break
  sleep 2
done
"$PY" - "$ROOT/status.json" <<'PYEOF'
import json, sys
s = json.load(open(sys.argv[1]))
st = s.get("selftest") or {}
for k, v in (st.get("checks") or {}).items():
    print(("  \033[32m✔\033[0m " if v["ok"] else "  \033[31m✘\033[0m ") + k.replace("_", " ") + ("" if v["ok"] else "  - " + v["detail"][:160]))
srv = s.get("server", {})
print()
print("\033[1m  Phone (upload page):  \033[1;33m" + srv.get("upload_url", "?") + "\033[0m")
print("\033[1m  TV browser (player):  \033[1;33m" + srv.get("tv_url", "?") + "\033[0m")
for u in srv.get("alt_urls", []):
    print("  (other address on this computer: " + u + ")")
print()
print("  Self-test: " + ("\033[1;32mPASSED\033[0m" if st.get("ok") else "\033[1;31msee above\033[0m"))
PYEOF
echo "Done. Logs: $LOGS"
exit 0
__PAYLOAD_BELOW__
