#!/bin/bash
# Movie Night on a Mac (made for a Mac mini): one command installs it as a background service.
#
#   curl -fsSL https://raw.githubusercontent.com/arogovets/magnet-stream/mac-mini/install-mac.sh | bash
#
# Run the same command again to update: films and settings stay. No admin password needed (only
# if the macOS firewall is on, it asks once so the TV can connect). Everything lives in
# ~/Movies/MovieNight: the app, a private Python, ffmpeg, the films.
#
# Remove the service:   bash ~/Movies/MovieNight/install-mac.sh --uninstall
# Settings (environment variables): MOVIENIGHT_ROOT (folder), MOVIENIGHT_REPO, MOVIENIGHT_BRANCH,
# MOVIENIGHT_SRC (install from a local copy of the repository instead of downloading it).

# Everything is inside main(), so a "curl | bash" that breaks off half-way runs nothing.
main() {
  set -u
  REPO="${MOVIENIGHT_REPO:-arogovets/magnet-stream}"
  BRANCH="${MOVIENIGHT_BRANCH:-mac-mini}"
  ROOT="${MOVIENIGHT_ROOT:-$HOME/Movies/MovieNight}"
  LABEL="com.magnetstream.movienight"
  PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
  APP="$ROOT/app"; TOOLS="$ROOT/tools"; LOGS="$ROOT/logs"
  Y=$'\033[1;33m'; G=$'\033[1;32m'; R=$'\033[1;31m'; N=$'\033[0m'
  step() { printf '%s▶ %s%s\n' "$Y" "$*" "$N"; }
  ok()   { printf '%s✔ %s%s\n' "$G" "$*" "$N"; }
  warn() { printf '%s! %s%s\n' "$R" "$*" "$N"; }
  fetch() { curl -fsSL --retry 3 --connect-timeout 20 -o "$2" "$1"; }

  if [ "$(uname -s)" != Darwin ]; then
    warn "This installer is for macOS. On Linux use install.sh from the main branch."
    exit 1
  fi
  UIDN="$(id -u)"

  if [ "${1:-}" = "--uninstall" ]; then
    launchctl bootout "gui/$UIDN/$LABEL" >/dev/null 2>&1 || launchctl unload "$PLIST" >/dev/null 2>&1
    rm -f "$PLIST"
    ok "Movie Night service removed. Films and the app are still in $ROOT (delete that folder to remove them)."
    exit 0
  fi

  mkdir -p "$TOOLS" "$LOGS" "$ROOT/data" || { warn "Can't create $ROOT"; exit 1; }
  exec > >(tee -a "$LOGS/install.log") 2>&1
  echo "== Movie Night install $(date) =="
  MACOS="$(sw_vers -productVersion 2>/dev/null || echo unknown)"
  ARCH="$(uname -m)"
  MAJOR="${MACOS%%.*}"
  ok "macOS $MACOS on $ARCH"
  case "$MAJOR" in
    ''|*[!0-9]*) ;;
    *) if { [ "$ARCH" = arm64 ] && [ "$MAJOR" -lt 14 ]; } || [ "$MAJOR" -lt 13 ]; then
         warn "Magnet links need macOS 14 or newer on Apple Silicon (13 on Intel); the rest works. Update macOS for torrents."
       fi ;;
  esac
  tmp="$(mktemp -d)"
  trap 'rm -rf "$tmp"' EXIT

  # 1) the app
  if [ -n "${MOVIENIGHT_SRC:-}" ]; then
    step "Taking the app from $MOVIENIGHT_SRC"
    SRC="$MOVIENIGHT_SRC"
  else
    step "Downloading the app ($REPO, branch $BRANCH)"
    if ! fetch "https://codeload.github.com/$REPO/tar.gz/refs/heads/$BRANCH" "$tmp/src.tgz"; then
      warn "Couldn't download the app from GitHub; check the internet connection and try again"
      exit 1
    fi
    tar -xzf "$tmp/src.tgz" -C "$tmp" || { warn "The download is damaged; try again"; exit 1; }
    SRC="$(find "$tmp" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
  fi
  if [ ! -f "$SRC/app/server.py" ]; then
    warn "No app found in $SRC"
    exit 1
  fi
  rm -rf "$APP.new" "$APP.old"
  cp -R "$SRC/app" "$APP.new" && find "$APP.new" -name __pycache__ -prune -exec rm -rf {} +
  if [ -d "$APP" ]; then mv "$APP" "$APP.old"; fi
  mv "$APP.new" "$APP" && rm -rf "$APP.old"
  if [ -f "$SRC/install-mac.sh" ] && [ "$SRC/install-mac.sh" != "$ROOT/install-mac.sh" ]; then
    cp "$SRC/install-mac.sh" "$ROOT/install-mac.sh" && chmod +x "$ROOT/install-mac.sh"
  fi
  ok "App files in $APP"

  # 2) ffmpeg + ffprobe: Homebrew's if there is one, else a static macOS build in tools/ffmpeg
  step "Checking ffmpeg"
  has_h264() { "$1" -hide_banner -encoders 2>/dev/null | grep -q libx264; }
  FFMPEG=""; FFPROBE=""
  SYS_FF="$(command -v ffmpeg 2>/dev/null || true)"
  for d in /opt/homebrew/bin /usr/local/bin "${SYS_FF%/*}" "$TOOLS/ffmpeg"; do
    if [ -n "$d" ] && [ -x "$d/ffmpeg" ] && [ -x "$d/ffprobe" ] && has_h264 "$d/ffmpeg"; then
      FFMPEG="$d/ffmpeg"; FFPROBE="$d/ffprobe"; ok "Using ffmpeg in $d"; break
    fi
  done
  if [ -z "$FFMPEG" ]; then
    step "Downloading ffmpeg for macOS (about 50 MB, static build from ffmpeg.martin-riedl.de)"
    case "$ARCH" in arm64) FA=arm64 ;; *) FA=amd64 ;; esac
    SITE="https://ffmpeg.martin-riedl.de"
    mkdir -p "$TOOLS/ffmpeg"
    for prog in ffmpeg ffprobe; do
      # the "latest release" link, else the newest release build listed on the site
      url="$(curl -fsSIL --connect-timeout 20 -o /dev/null -w '%{url_effective}' "$SITE/redirect/latest/macos/$FA/release/$prog.zip" 2>/dev/null || true)"
      case "$url" in */download/*) ;; *)
        rel="$(curl -fsSL --connect-timeout 20 "$SITE/" 2>/dev/null | grep -oE "/download/macos/$FA/[0-9]+_[0-9][0-9.]*/$prog\.zip" | sort -t/ -k5,5nr | head -n 1)"
        url="${rel:+$SITE$rel}" ;;
      esac
      if [ -z "$url" ] || ! fetch "$url" "$tmp/$prog.zip"; then
        warn "Couldn't download $prog"; continue
      fi
      want="$(curl -fsSL --connect-timeout 20 "$url.sha256" 2>/dev/null | awk '{print $1}')"
      got="$(shasum -a 256 "$tmp/$prog.zip" | awk '{print $1}')"
      if [ -n "$want" ] && [ "$want" != "$got" ]; then
        warn "$prog download doesn't match its checksum; skipped"; continue
      fi
      unzip -o -q "$tmp/$prog.zip" -d "$TOOLS/ffmpeg" && chmod +x "$TOOLS/ffmpeg/$prog"
      xattr -d com.apple.quarantine "$TOOLS/ffmpeg/$prog" >/dev/null 2>&1 || true
      # Apple Silicon only runs signed programs; sign it for this Mac if it isn't
      "$TOOLS/ffmpeg/$prog" -hide_banner -version >/dev/null 2>&1 || codesign --force --sign - "$TOOLS/ffmpeg/$prog" >/dev/null 2>&1 || true
    done
    if [ -x "$TOOLS/ffmpeg/ffmpeg" ] && [ -x "$TOOLS/ffmpeg/ffprobe" ] && has_h264 "$TOOLS/ffmpeg/ffmpeg"; then
      FFMPEG="$TOOLS/ffmpeg/ffmpeg"; FFPROBE="$TOOLS/ffmpeg/ffprobe"; ok "ffmpeg installed in $TOOLS/ffmpeg"
    else
      warn "Couldn't get ffmpeg. Install it with Homebrew (brew install ffmpeg), then run this again."
    fi
  fi

  # 3) a private Python 3.12 with the packages (uv), so nothing on the Mac itself changes
  step "Setting up Python packages (the first time takes a few minutes)"
  PKGS="subliminal guessit ffsubsync qrcode charset-normalizer libtorrent faster-whisper"
  UV="$(command -v uv 2>/dev/null || true)"
  [ -z "$UV" ] && [ -x "$TOOLS/uv/uv" ] && UV="$TOOLS/uv/uv"
  if [ -z "$UV" ]; then
    case "$ARCH" in arm64) UA=aarch64 ;; *) UA=x86_64 ;; esac
    if fetch "https://github.com/astral-sh/uv/releases/latest/download/uv-$UA-apple-darwin.tar.gz" "$tmp/uv.tgz"; then
      mkdir -p "$tmp/uv" "$TOOLS/uv" && tar -xzf "$tmp/uv.tgz" -C "$tmp/uv"
      f="$(find "$tmp/uv" -type f -name uv | head -n 1)"
      [ -n "$f" ] && cp "$f" "$TOOLS/uv/uv" && chmod +x "$TOOLS/uv/uv" && UV="$TOOLS/uv/uv"
    fi
  fi
  if [ -z "$UV" ]; then
    warn "Couldn't install uv (it sets up Python); check the internet connection and try again"
    exit 1
  fi
  export UV_PYTHON_INSTALL_DIR="$TOOLS/python"
  PY="$TOOLS/venv/bin/python"
  if [ ! -x "$PY" ]; then
    "$UV" venv --quiet --python 3.12 "$TOOLS/venv" || { warn "Couldn't set up Python 3.12"; exit 1; }
  fi
  # shellcheck disable=SC2086  # PKGS is a list of package names
  if ! "$UV" pip install --quiet --python "$PY" $PKGS; then
    for p in $PKGS; do "$UV" pip install --quiet --python "$PY" "$p" || warn "package $p didn't install"; done
  fi
  if "$PY" -c "import libtorrent" 2>/dev/null; then ok "Torrent engine ready"
  else warn "libtorrent didn't install: magnet links need macOS 14+ (Apple Silicon) or 13+ (Intel)"; fi
  if "$PY" -c "import subliminal, guessit" 2>/dev/null; then ok "Subtitle search ready"
  else warn "subliminal missing: YIFY search still works"; fi
  if "$PY" -c "import faster_whisper" 2>/dev/null; then ok "Audio language recognition ready"
  else warn "faster-whisper missing: audio tracks are named from their tags only"; fi

  # 4) settings (kept on updates). Subtitles: English and Russian; the TV starts with the last one picked.
  PORT=8765
  [ -f "$ROOT/config.json" ] && PORT="$("$PY" -c "import json,sys;print(json.load(open(sys.argv[1])).get('port',8765))" "$ROOT/config.json" 2>/dev/null || echo 8765)"
  "$PY" - "$ROOT/config.json" "$PORT" "$FFMPEG" "$FFPROBE" <<'PYEOF'
import json, os, sys
path, port, ff, fp = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]
cfg = {}
if os.path.exists(path):
    try:
        cfg = json.load(open(path))
    except Exception:
        cfg = {}
cfg.setdefault("port", port)
cfg.setdefault("autosync", True)
cfg.setdefault("opensubtitles", {"username": "", "password": "", "apikey": ""})
cfg.setdefault("subtitle_languages", ["en", "ru"])
if ff:
    cfg["ffmpeg"], cfg["ffprobe"] = ff, fp
json.dump(cfg, open(path, "w"), indent=1)
PYEOF

  # 5) the service: a launchd agent that starts at login and restarts the app if it stops
  step "Installing the background service"
  mkdir -p "$HOME/Library/LaunchAgents"
  "$PY" - "$PLIST" "$LABEL" "$PY" "$APP" "$ROOT" "$LOGS" "${FFMPEG%/*}" <<'PYEOF'
import plistlib, sys
plist, label, py, app, root, logs, ffdir = sys.argv[1:8]
path = [ffdir, "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
with open(plist, "wb") as f:
    plistlib.dump({
        "Label": label,
        "ProgramArguments": [py, app + "/supervisor.py"],
        "EnvironmentVariables": {"MOVIENIGHT_ROOT": root, "PYTHONUNBUFFERED": "1",
                                 "PATH": ":".join(dict.fromkeys(p for p in path if p))},
        "WorkingDirectory": root,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "ProcessType": "Interactive",
        "StandardOutPath": logs + "/supervisor.out",
        "StandardErrorPath": logs + "/supervisor.out",
    }, f)
PYEOF
  launchctl bootout "gui/$UIDN/$LABEL" >/dev/null 2>&1 || launchctl bootout "user/$UIDN/$LABEL" >/dev/null 2>&1 || true
  for _ in 1 2 3 4 5; do launchctl print "gui/$UIDN/$LABEL" >/dev/null 2>&1 || break; sleep 1; done
  if launchctl bootstrap "gui/$UIDN" "$PLIST" 2>/dev/null || launchctl bootstrap "user/$UIDN" "$PLIST" 2>/dev/null \
     || launchctl load -w "$PLIST" 2>/dev/null; then
    ok "Service $LABEL: starts when you log in and restarts the app if it ever stops"
  else
    warn "launchd didn't take the service; starting the app directly for now (it won't start by itself after a restart)"
    pkill -f "$APP/supervisor.py" 2>/dev/null
    MOVIENIGHT_ROOT="$ROOT" nohup "$PY" "$APP/supervisor.py" >>"$LOGS/supervisor.out" 2>&1 &
  fi

  # 6) the macOS firewall, when it's on, must let the TV connect
  FW=/usr/libexec/ApplicationFirewall/socketfilterfw
  if [ -x "$FW" ] && "$FW" --getglobalstate 2>/dev/null | grep -qi enabled; then
    REALPY="$("$PY" -c 'import os, sys; print(os.path.realpath(sys.executable))')"
    if "$FW" --listapps 2>/dev/null | grep -A1 -F "$REALPY" | grep -qi "allow incoming"; then
      ok "The macOS firewall already lets Movie Night accept connections"
    else
      warn "The macOS firewall is on: allowing Movie Night's Python to accept connections from the TV (asks for your Mac password once)"
      if sudo "$FW" --add "$REALPY" >/dev/null && sudo "$FW" --unblockapp "$REALPY" >/dev/null; then
        ok "Firewall: Movie Night allowed"
      else
        warn "Couldn't change the firewall. If the TV can't connect: System Settings > Network > Firewall > Options, allow $REALPY"
      fi
    fi
  fi

  # 7) wait for it to answer, then for the self-test it runs after each install or update
  step "Starting"
  up=0
  for _ in $(seq 1 60); do
    if curl -fs --max-time 2 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then up=1; break; fi
    for p in $(seq $((PORT + 1)) $((PORT + 9))); do
      if curl -fs --max-time 1 "http://127.0.0.1:$p/api/health" >/dev/null 2>&1; then up=1; break; fi
    done
    [ "$up" = 1 ] && break
    sleep 1
  done
  if [ "$up" = 1 ]; then ok "Movie Night is running"; else warn "Movie Night didn't answer yet; see $LOGS"; fi
  # The TV and the phone connect to this Mac's network address. Check that address from here: Terminal may
  # reach the local network, while macOS (15+) limits connections a background service opens itself.
  LAN_URL="$("$PY" -c "import json, sys; print(json.load(open(sys.argv[1]))['server']['upload_url'])" "$ROOT/status.json" 2>/dev/null || true)"
  if [ -n "$LAN_URL" ] && curl -fs --max-time 5 "${LAN_URL%/}/api/health" >/dev/null 2>&1; then
    ok "Answers on the local network at $LAN_URL"
  elif [ -n "$LAN_URL" ]; then
    warn "No answer at $LAN_URL: check System Settings > Network > Firewall"
  fi
  step "Running the self-test (converts a sample, subtitles, network; a few minutes the first time)…"
  for _ in $(seq 1 300); do
    RESULT="$("$PY" -c "
import json, sys
s = json.load(open(sys.argv[1])).get('selftest') or {}
print('wait' if s.get('running') or 'ok' not in s else ('pass' if s['ok'] else 'fail'))" "$ROOT/status.json" 2>/dev/null || echo wait)"
    [ "$RESULT" != wait ] && break
    sleep 2
  done
  "$PY" - "$ROOT/status.json" "$(scutil --get LocalHostName 2>/dev/null || true)" <<'PYEOF'
import json, sys
try:
    s = json.load(open(sys.argv[1]))
except Exception:
    s = {}
local_name = sys.argv[2] if len(sys.argv) > 2 else ""
st = s.get("selftest") or {}
for k, v in (st.get("checks") or {}).items():
    print(("  \033[32m✔\033[0m " if v["ok"] else "  \033[31m✘\033[0m ") + k.replace("_", " ")
          + ("" if v["ok"] else "  - " + v["detail"][:160]))
srv = s.get("server", {})
print()
print("\033[1m  Phone (magnet links, files):  \033[1;33m" + srv.get("upload_url", "?") + "\033[0m")
print("\033[1m  TV web browser (player):      \033[1;33m" + srv.get("tv_url", "?") + "\033[0m")
for u in srv.get("alt_urls", []):
    print("  (another address of this Mac: " + u + ")")
if local_name and srv.get("port"):
    print(f"  (on an iPhone this works too: http://{local_name}.local:{srv['port']}/)")
print()
print("  Self-test: " + ("\033[1;32mPASSED\033[0m" if st.get("ok") else "\033[1;31msee above\033[0m"))
PYEOF

  # 8) a sleeping Mac can't be reached from the TV
  SLEEP_MIN="$(pmset -g 2>/dev/null | awk '$1 == "sleep" {print $2; exit}')"
  if [ -n "$SLEEP_MIN" ] && [ "$SLEEP_MIN" != 0 ]; then
    warn "This Mac goes to sleep after $SLEEP_MIN min unused, and then the TV can't reach it. Movie Night keeps it"
    warn "awake while a film plays or downloads; to start one any time, turn on System Settings > Energy >"
    warn "\"Prevent automatic sleeping when the display is off\" (or run: sudo pmset -a sleep 0)."
  fi
  # 9) after a restart or a power cut: the service starts as soon as this user is logged in
  ME="$(id -un)"
  FV="$(fdesetup status 2>/dev/null || true)"
  AUTO="$(defaults read /Library/Preferences/com.apple.loginwindow autoLoginUser 2>/dev/null || true)"
  case "$FV" in
    *"FileVault is On"*)
      echo "After a restart this Mac waits at the start screen for $ME's password (FileVault encrypts the disk);"
      echo "type it once and Movie Night starts by itself." ;;
    *)
      if [ "$AUTO" = "$ME" ]; then
        ok "After a restart this Mac logs in as $ME by itself, and Movie Night starts with it"
      else
        warn "To start by itself after a restart, turn on: System Settings > Users & Groups > Automatically log in as: $ME"
      fi ;;
  esac
  if [ "$(pmset -g 2>/dev/null | awk '$1 == "autorestart" {print $2; exit}')" = 0 ]; then
    warn "After a power cut this Mac stays off: turn on System Settings > Energy > \"Start up automatically after a power failure\""
  fi
  echo "macOS may say \"Background item added\": that is this service, leave it on (System Settings > General > Login Items)."
  echo "Update: run the same command again.  Logs: $LOGS"
}

main "$@"
