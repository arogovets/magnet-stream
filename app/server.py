#!/usr/bin/env python3
"""Movie Night: upload a movie from your phone, watch it on the TV browser.

Run:  python3 server.py            (normally started by supervisor.py / systemd)
Data: ../data next to the app folder (override with MOVIENIGHT_DATA).
"""
from __future__ import annotations

import functools
import hashlib
import json
import logging
import logging.handlers
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))

import media  # noqa: E402
import subs  # noqa: E402
import sync  # noqa: E402
import langid  # noqa: E402

VERSION = "1.6.1-mac"
ROOT = Path(os.environ.get("MOVIENIGHT_ROOT") or APP_DIR.parent)
DATA = Path(os.environ.get("MOVIENIGHT_DATA") or ROOT / "data")
TOOLS_DIR = Path(os.environ.get("MOVIENIGHT_TOOLS") or ROOT / "tools")
STATIC = APP_DIR / "static"
MOVIES = DATA / "movies"
UPLOADS = DATA / "uploads"
LOGS = ROOT / "logs"
STATUS_FILE = ROOT / "status.json"
CONFIG_FILE = ROOT / "config.json"
CHUNK_MAX = 64 * 1024 * 1024
STARTED = time.time()

for d in (DATA, MOVIES, UPLOADS, LOGS):
    d.mkdir(parents=True, exist_ok=True)

log = logging.getLogger("movienight")


def setup_logging():
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fh = logging.handlers.RotatingFileHandler(LOGS / "server.log", maxBytes=5_000_000, backupCount=3)
    fh.setFormatter(fmt)
    root.addHandler(fh)
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    root.addHandler(sh)
    for noisy in ("urllib3", "subliminal", "stevedore", "dogpile", "rebulk", "guessit", "chardet",
                  "charset_normalizer", "enzyme", "knowit"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # subliminal logs a full traceback whenever a subtitle site can't be reached; our own log line says enough.
    logging.getLogger("subliminal").setLevel(logging.CRITICAL)


def load_config() -> dict:
    cfg = {"port": 8765, "autosync": True, "always_search_online": False, "opensubtitles": None}
    try:
        cfg.update(json.loads(CONFIG_FILE.read_text()))
    except FileNotFoundError:
        pass
    except Exception as e:  # noqa: BLE001
        print("config.json unreadable:", e, file=sys.stderr)
    return cfg


CONFIG = load_config()


def save_config() -> None:
    """Write back what the TV changed (the subtitle language to start with); the rest of config.json stays."""
    try:
        cur = json.loads(CONFIG_FILE.read_text()) if CONFIG_FILE.exists() else {}
    except Exception:  # noqa: BLE001
        cur = {}
    cur["subtitle_default"] = CONFIG.get("subtitle_default")
    tmp = CONFIG_FILE.with_name(CONFIG_FILE.name + ".tmp")
    tmp.write_text(json.dumps(cur, indent=1, ensure_ascii=False))
    os.replace(tmp, CONFIG_FILE)


def write_json_atomic(path: Path, data) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, default=str))
    os.replace(tmp, path)


# ------------------------------------------------------------ byte ranges
# Uploads can arrive out of order (the phone sends an MP4's index first, or jumps to where the
# TV seeks), so received bytes are tracked as sorted, merged [start, end) pairs.

def ranges_add(ranges: list, a: int, b: int) -> list:
    if b <= a:
        return [list(r) for r in ranges]
    merged: list[list[int]] = []
    for s, e in sorted([list(r) for r in ranges] + [[a, b]]):
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return merged


def ranges_covers(ranges: list, a: int, b: int) -> bool:
    return b <= a or any(s <= a and b <= e for s, e in ranges)


def ranges_prefix(ranges: list) -> int:
    """How many bytes from the start of the file have arrived without a gap."""
    return ranges[0][1] if ranges and ranges[0][0] == 0 else 0


def ranges_total(ranges: list) -> int:
    return sum(e - s for s, e in ranges)


def first_missing(ranges: list, size: int, start: int = 0) -> int | None:
    """First byte at or after `start` that hasn't arrived (None if everything from there on has)."""
    pos = start
    for s, e in ranges:
        if e <= pos:
            continue
        if s > pos:
            break
        pos = e
    return pos if pos < size else None


class LiveFile:
    """A movie that is still arriving from the phone. Readers (the TV, ffmpeg) wait for the bytes
    they need instead of failing, so playback and conversion can start long before the upload ends."""

    def __init__(self, uid: str, path: Path, size: int, ranges: list, name: str = ""):
        self.uid, self.path, self.size, self.name = uid, path, size, name
        self.ranges = [list(r) for r in ranges]
        self.cond = threading.Condition()
        self.closed = False        # upload deleted: wake every reader and let them fail
        self.complete = False
        self.waiting: dict[int, tuple[int, float]] = {}
        self.last_data = time.time()
        self.on_wait = None        # torrents: called with the offset a reader waits for (fetch it first)

    def add(self, a: int, b: int):
        with self.cond:
            self.ranges = ranges_add(self.ranges, a, b)
            self.last_data = time.time()
            self.cond.notify_all()

    def snapshot(self) -> list:
        with self.cond:
            return [list(r) for r in self.ranges]

    def wait_for(self, a: int, b: int, gone=None, max_wait: float = 12 * 3600) -> bool:
        b = min(b, self.size)
        t0 = time.time()
        key = threading.get_ident() ^ id(gone) ^ int(t0 * 1e6)
        with self.cond:
            if ranges_covers(self.ranges, a, b):
                return True
            self.waiting[key] = (a, t0)
        if self.on_wait:  # (outside the lock: the torrent engine takes its own lock and may call add())
            try:
                self.on_wait(a)
            except Exception:  # noqa: BLE001
                log.exception("on_wait")
        with self.cond:
            try:
                while not ranges_covers(self.ranges, a, b):
                    if self.closed or (gone and gone()) or time.time() - t0 > max_wait:
                        return False
                    self.cond.wait(1.0)
                return True
            finally:
                self.waiting.pop(key, None)

    def wanted(self) -> int | None:
        """The offset the newest stuck reader needs (the phone is asked to send it next)."""
        with self.cond:
            if not self.waiting:
                return None
            return max(self.waiting.values(), key=lambda v: v[1])[0]

    def finish(self, final_path: Path):
        with self.cond:
            self.complete = True
            self.path = final_path
            self.ranges = [[0, self.size]]
            self.cond.notify_all()

    def close(self):
        with self.cond:
            self.closed = True
            self.cond.notify_all()


LIVE: dict[str, LiveFile] = {}
LIVE_LOCK = threading.Lock()


# ----------------------------------------------------------------- network

VIRTUAL_IF = re.compile(r"^(lo|docker|br-|veth|virbr|podman|cni|flannel|tailscale|wg|tun|tap|zt|vmnet|vboxnet|ham|utun|lxc|lxd|incus|kube)")


def lan_addresses() -> list[str]:
    """Private IPv4 addresses a TV on the same Wi-Fi can reach, best first."""
    found: list[tuple[int, str]] = []
    default_ip = None
    for target in ("192.168.0.1", "10.0.0.1", "8.8.8.8"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect((target, 9))
            default_ip = s.getsockname()[0]
            s.close()
            if default_ip and not default_ip.startswith("127."):
                break
        except OSError:
            pass
    if shutil.which("ip"):
        try:
            out = subprocess.run(["ip", "-4", "-o", "addr", "show", "up"], capture_output=True, text=True, timeout=5).stdout
            for line in out.splitlines():
                m = re.match(r"\d+:\s+(\S+)\s+inet\s+([\d.]+)/", line)
                if not m:
                    continue
                ifname, ip = m.group(1), m.group(2)
                if VIRTUAL_IF.match(ifname) or not is_private(ip):
                    continue
                prio = 0 if ifname.startswith(("wl", "en", "eth")) else 1
                found.append((prio, ip))
        except Exception:  # noqa: BLE001
            pass
    ips = [ip for _, ip in sorted(found)]
    if default_ip and is_private(default_ip) and default_ip not in ips:
        ips.append(default_ip)
    if default_ip in ips and found and default_ip == ips[-1] and found[0][0] == 0:
        pass
    if not ips and default_ip:
        ips = [default_ip]
    # Prefer the address on the default route if it is a physical interface address.
    if default_ip in ips:
        ips.remove(default_ip)
        ips.insert(0, default_ip)
    return ips or ["127.0.0.1"]


def is_private(ip: str) -> bool:
    p = [int(x) for x in ip.split(".")]
    return p[0] == 10 or (p[0] == 172 and 16 <= p[1] <= 31) or (p[0] == 192 and p[1] == 168)


# --------------------------------------------------------------- keep awake

class KeepAwake:
    """Stops the computer from sleeping while something is uploading/converting/streaming."""

    IDLE_RELEASE = 15 * 60

    def __init__(self):
        self.last = 0.0
        self.procs: list[subprocess.Popen] = []
        self.lock = threading.Lock()
        self.win_state = False
        threading.Thread(target=self._loop, daemon=True, name="keepawake").start()

    def touch(self):
        self.last = time.time()

    def busy(self) -> bool:
        return time.time() - self.last < self.IDLE_RELEASE

    def _loop(self):
        while True:
            time.sleep(10)
            try:
                if self.busy():
                    self._acquire()
                else:
                    self._release()
            except Exception:  # noqa: BLE001
                log.exception("keep-awake")

    def _acquire(self):
        with self.lock:
            self.procs = [p for p in self.procs if p.poll() is None]
            if self.procs or self.win_state:
                return
            why = "Streaming a movie to your TV"
            if sys.platform == "darwin" and shutil.which("caffeinate"):
                self.procs.append(subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())]))
            elif os.name == "nt":
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)
                self.win_state = True
            else:
                if shutil.which("gnome-session-inhibit"):
                    self.procs.append(subprocess.Popen(
                        ["gnome-session-inhibit", "--app-id", "movienight", "--reason", why,
                         "--inhibit", "suspend:idle", "--inhibit-only"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
                if shutil.which("systemd-inhibit"):
                    self.procs.append(subprocess.Popen(
                        ["systemd-inhibit", "--what=sleep:idle", "--who=Movie Night", f"--why={why}",
                         "--mode=block", "sleep", "infinity"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
            log.info("keeping the computer awake (%d inhibitors)", len(self.procs) + int(self.win_state))

    def _release(self):
        with self.lock:
            if not self.procs and not self.win_state:
                return
            for p in self.procs:
                try:
                    p.terminate()
                except Exception:  # noqa: BLE001
                    pass
            self.procs = []
            if self.win_state:
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
                self.win_state = False
            log.info("idle: computer may sleep again")


AWAKE = KeepAwake()


# ------------------------------------------------------------------- store

class Store:
    def __init__(self):
        self.lock = threading.RLock()
        self.movies: dict[str, dict] = {}
        self.current: str | None = None
        self.current_at = 0.0     # when the current movie was last chosen (or arrived)
        for d in sorted(MOVIES.iterdir()) if MOVIES.exists() else []:
            mf = d / "meta.json"
            if mf.exists():
                try:
                    self.movies[d.name] = json.loads(mf.read_text())
                except Exception:  # noqa: BLE001
                    log.warning("bad meta in %s", d)
        try:
            self.current = json.loads((DATA / "state.json").read_text()).get("current")
        except Exception:  # noqa: BLE001
            pass

    def dir(self, mid: str) -> Path:
        return MOVIES / mid

    def get(self, mid: str) -> dict | None:
        with self.lock:
            m = self.movies.get(mid)
            return json.loads(json.dumps(m)) if m else None

    def save(self, mid: str):
        with self.lock:
            m = self.movies.get(mid)
            if m is not None and self.dir(mid).exists():
                write_json_atomic(self.dir(mid) / "meta.json", m)

    def update(self, mid: str, path: str | None = None, **kw):
        """update(mid, playback={...}) merges dicts one level deep."""
        with self.lock:
            m = self.movies.get(mid)
            if m is None:
                return
            for k, v in kw.items():
                if isinstance(v, dict) and isinstance(m.get(k), dict):
                    m[k].update(v)
                else:
                    m[k] = v
            m["updated_at"] = time.time()
            self.save(mid)

    def add(self, m: dict, make_current: bool = True):
        with self.lock:
            self.movies[m["id"]] = m
            if not m.get("hidden") and make_current:
                self.set_current(m["id"])
            self.save(m["id"])

    def set_current(self, mid: str):
        with self.lock:
            self.current = mid
            self.current_at = time.time()
            write_json_atomic(DATA / "state.json", {"current": mid})

    def delete(self, mid: str):
        with self.lock:
            self.movies.pop(mid, None)
            if self.current == mid:
                visible = [m for m in self.movies.values() if not m.get("hidden")]
                self.current = max(visible, key=lambda m: m.get("uploaded_at", 0))["id"] if visible else None
                write_json_atomic(DATA / "state.json", {"current": self.current})
        shutil.rmtree(self.dir(mid), ignore_errors=True)

    def current_movie(self) -> dict | None:
        with self.lock:
            if self.current in self.movies:
                return self.get(self.current)
            visible = [m for m in self.movies.values() if not m.get("hidden")]
            if not visible:
                return None
            return self.get(max(visible, key=lambda m: m.get("uploaded_at", 0))["id"])


STORE = Store()
TOOLS = media.Tools(TOOLS_DIR, DATA / "encoders.json", CONFIG)


# --------------------------------------------------------------- processing

class Processor:
    """Makes one movie playable and finds its subtitles. Safe to re-run after a crash."""

    running: dict[str, "Processor"] = {}
    lock = threading.Lock()

    @classmethod
    def start(cls, mid: str, redo_media=False, redo_subs=False):
        with cls.lock:
            if mid in cls.running and cls.running[mid].alive():
                return cls.running[mid]
            p = cls(mid, redo_media, redo_subs)
            cls.running[mid] = p
            p.thread.start()
            return p

    def __init__(self, mid, redo_media, redo_subs):
        self.mid = mid
        self.redo_media = redo_media
        self.redo_subs = redo_subs
        self.job: media.Job | None = None
        self.thread = threading.Thread(target=self.run, daemon=True, name=f"proc-{mid}")

    def alive(self):
        return self.thread.is_alive()

    def run(self):
        mid = self.mid
        try:
            m = STORE.get(mid)
            if not m:
                return
            if not TOOLS.ok:
                STORE.update(mid, state="error", error="ffmpeg is not installed on this computer")
                return
            if not TOOLS.encoders:
                TOOLS.detect()
            if not m.get("summary"):
                src, opts, live = self.source(m)
                STORE.update(mid, state="processing", playback={
                    "message": "Waiting for the start of the movie from your phone…" if live else "Reading the movie file…"})
                # While the file is arriving, ffprobe reads it over HTTP and simply waits for the bytes it needs.
                info = media.probe(TOOLS, src, opts, timeout=12 * 3600 if live else 180)
                summary = media.summarize(info)
                p = media.plan(summary)
                STORE.update(mid, summary=summary, plan=p, duration=summary["duration"],
                             playback={"mode": p["mode"], "reasons": p["reasons"]})
                m = STORE.get(mid)
                if not m:
                    return
            # Always run the subtitle stage: it searches when needed and times every track to the audio.
            search = self.redo_subs or (m.get("subtitles") or {}).get("state") not in ("done", "none")
            subs_thread = threading.Thread(target=self.find_subs, args=(search,), daemon=True, name=f"subs-{mid}")
            subs_thread.start()
            if (m.get("plan") or {}).get("multi_audio") and m.get("audio_detected") is None and langid.available():
                threading.Thread(target=self.identify_audio, daemon=True, name=f"langid-{mid}").start()
            pb = m.get("playback") or {}
            if self.redo_media or not pb.get("done"):
                self.make_playable(m, STORE.dir(mid))
            if subs_thread:
                subs_thread.join()
            self.wait_until_received()
            m = STORE.get(mid)
            if m and m.get("state") != "error":
                STORE.update(mid, state="ready")
        except Exception as e:  # noqa: BLE001
            log.exception("processing %s failed", mid)
            STORE.update(mid, state="error", error=f"{type(e).__name__}: {e}")

    def source(self, m: dict):
        return movie_source(m)

    def upload_pending(self) -> bool:
        m = STORE.movies.get(self.mid)
        return bool(m and m.get("live"))

    def wait_until_received(self):
        while self.upload_pending():
            time.sleep(2)

    # -- video
    def make_playable(self, m: dict, d: Path):
        mid = self.mid
        summary, p = m["summary"], m["plan"]
        src, opts, live = self.source(m)
        AWAKE.touch()
        if p["mode"] == "direct":
            STORE.update(mid, playback={"done": True, "ready": True, "url": f"/media/{mid}/original",
                                        "type": "mp4", "progress": 1.0, "message": "Plays directly"})
            return
        d.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(d).free
        need = int(m["size"] * (1.1 if p["mode"] == "remux" else 1.6))
        if free < need:
            raise RuntimeError(f"Not enough free disk space: need about {need / 1e9:.1f} GB, "
                               f"have {free / 1e9:.1f} GB")
        out = d / "out"
        if out.exists():
            shutil.rmtree(out, ignore_errors=True)
        (out / "hls").mkdir(parents=True, exist_ok=True)
        dur = summary["duration"] or 1

        def prog(pr, eta, phase="convert"):
            AWAKE.touch()
            msg = "Repackaging for the TV" if p["mode"] == "remux" else "Converting for the TV"
            STORE.update(mid, playback={"progress": round(pr, 4), "eta": None if live else eta, "message": msg,
                                        "phase": phase})

        # A stall while the phone hasn't sent the next part yet is expected, not a hung ffmpeg.
        stall_ok = (lambda: self.upload_pending()) if live else None

        if p["mode"] == "remux" and not live and not p.get("multi_audio"):
            STORE.update(mid, playback={"message": "Repackaging for the TV", "progress": 0, "done": False})
            cmd = media.remux_cmd(TOOLS, src, p, summary, "movie.mp4.part")
            self.job = media.Job(cmd, dur, out, prog, LOGS / f"ffmpeg-{mid}.log")
            rc = self.job.run()
            if rc != 0 or not (out / "movie.mp4.part").exists():
                log.warning("remux failed (rc=%s); falling back to a full conversion", rc)
                p = dict(p, mode="transcode")
                STORE.update(mid, plan=p, playback={"mode": "transcode"})
                return self.make_playable(STORE.get(mid), d)
            os.replace(out / "movie.mp4.part", out / "movie.mp4")
            STORE.update(mid, playback={"done": True, "ready": True, "url": f"/media/{mid}/mp4", "type": "mp4",
                                        "mp4_ready": True, "progress": 1.0, "eta": 0, "message": "Ready"})
            return

        # HLS first (watchable within seconds, even while the file is still arriving), then one MP4.
        if p["mode"] == "remux":
            jobs = [("copy", media.remux_hls_cmd(TOOLS, src, p, summary, opts))]
        else:
            encoders = list(TOOLS.encoders) or [e for e in media._encoder_candidates() if e["name"] == "libx264"]
            jobs = [(enc["name"], media.transcode_hls_cmd(TOOLS, src, p, summary, enc, opts)) for enc in encoders]
        last_err = None
        for name, cmd in jobs:
            shutil.rmtree(out / "hls", ignore_errors=True)
            (out / "hls").mkdir(parents=True, exist_ok=True)
            STORE.update(mid, playback={"message": "Repackaging for the TV" if name == "copy" else "Converting for the TV",
                                        "encoder": name, "progress": 0, "hls_ready": False, "done": False})
            playlist = out / "hls" / media.hls_playlist(p)
            entry = f"/media/{mid}/hls/{media.hls_entry(p)}"
            stop_watch = threading.Event()

            def watch_hls():
                while not stop_watch.wait(1.5):
                    if media.count_segments(playlist) >= 2:
                        STORE.update(mid, playback={"hls_ready": True, "hls_url": entry, "ready": True, "type": "hls"})
                        return

            threading.Thread(target=watch_hls, daemon=True).start()
            self.job = media.Job(cmd, dur, out, prog, LOGS / f"ffmpeg-{mid}.log", stall_ok=stall_ok)
            rc = self.job.run()
            stop_watch.set()
            if rc == 0 and media.count_segments(playlist) > 0:
                break
            if not STORE.movies.get(mid):
                return  # deleted while converting
            last_err = f"{name} exited with {rc}"
            log.warning("encode with %s failed (rc=%s), trying the next way", name, rc)
            if media.count_segments(playlist) > 0 and name != "libx264":
                STORE.update(mid, playback={"hls_ready": False, "ready": False})
        else:
            raise RuntimeError("Could not convert the video: " + (last_err or "unknown error"))
        entry = f"/media/{mid}/hls/{media.hls_entry(p)}"
        if p.get("multi_audio"):
            # Stays as HLS: that is where the TV can switch between the audio tracks.
            STORE.update(mid, playback={"hls_ready": True, "hls_done": True, "hls_url": entry, "ready": True,
                                        "progress": 1.0, "eta": 0, "done": True, "message": "Ready", "phase": "done"})
            return
        STORE.update(mid, playback={"hls_ready": True, "hls_done": True, "hls_url": entry,
                                    "ready": True, "progress": 1.0, "eta": 0, "message": "Finishing up",
                                    "phase": "join"})
        rc = media.Job(media.hls_to_mp4_cmd(TOOLS, "movie.mp4.part"), dur, out, None,
                       LOGS / f"ffmpeg-{mid}.log").run()
        if rc == 0 and (out / "movie.mp4.part").exists():
            os.replace(out / "movie.mp4.part", out / "movie.mp4")
            STORE.update(mid, playback={"mp4_ready": True, "url": f"/media/{mid}/mp4", "type": "mp4"})
        else:
            log.warning("joining HLS into MP4 failed (rc=%s); HLS stays available", rc)
        STORE.update(mid, playback={"done": True, "message": "Ready", "phase": "done"})

    def identify_audio(self):
        """Listen to each audio track and note which language is spoken (files often don't say)."""
        mid = self.mid
        while True:  # a film still arriving: wait until ~7 minutes of it are here
            m = STORE.get(mid)
            if not m:
                return
            secs = audio_seconds(mid)
            if secs is None:
                secs = float(m.get("duration") or 0)
                break
            if secs >= 420:
                break
            time.sleep(10)
        try:
            src, opts, live = movie_source(m)
            seekable = not live or not opts  # a growing MKV/AVI is read front to back
            t0 = time.time()
            found = langid.detect(TOOLS.ffmpeg, src, opts, m["plan"]["audio_streams"], secs, TOOLS_DIR / "whisper",
                                  seekable=seekable)
            # (an empty result is kept too: the tracks were listened to, nothing clear was heard)
            STORE.update(mid, audio_detected={str(k): v for k, v in found.items()})
            log.info("%s: languages heard in %.0fs: %s", m.get("name"), time.time() - t0,
                     {k: f"{v['lang']} {v['p']:.0%}" for k, v in found.items()})
        except Exception as e:  # noqa: BLE001
            log.info("audio language detection failed for %s: %s", m.get("name"), e)

    def learn_original_language(self):
        """For films with several audio tracks: which language was the film made in (to start with that track)."""
        m = STORE.get(self.mid) or {}
        if not (m.get("plan") or {}).get("multi_audio") or m.get("original_langs") is not None:
            return
        try:
            ident = m.get("ident") or subs.lookup_imdb(subs.parse_release(search_name(m)))
            if ident and not m.get("ident"):
                STORE.update(self.mid, ident=ident)
            langs = subs.original_languages(ident["imdb"]) if ident and ident.get("imdb") else []
            STORE.update(self.mid, original_langs=langs)
            log.info("%s: made in %s", m.get("name"), ", ".join(langs) or "an unknown language")
        except Exception as e:  # noqa: BLE001
            log.info("original language lookup failed: %s", e)

    # -- subtitles
    def find_subs(self, search: bool = True):
        mid = self.mid
        m = STORE.get(mid)
        sdir = STORE.dir(mid) / "subs"

        def status(msg, **kw):
            AWAKE.touch()
            if kw.get("title"):
                STORE.update(mid, ident=kw["title"])
            STORE.update(mid, subtitles={"state": "searching", "message": msg})

        try:
            live = self.upload_pending()
            self.learn_original_language()
            found = []
            if search:
                status("Looking for subtitles…")
                found = subs.find_subtitles(STORE.dir(mid) / m["file"], search_name(m), m["summary"], TOOLS, sdir,
                                            CONFIG, status, live=live)
                self.save_tracks(found, final=not live)
            if live:
                # Time the subtitles to the audio in passes as the film arrives: the part being watched
                # first, the whole film at the end.
                for minutes in [3, 10] + list(range(25, 6 * 60, 25)):  # then every 25 minutes of film
                    while self.upload_pending() and (audio_seconds(mid) or 0) < minutes * 60:
                        time.sleep(5)
                    if not self.upload_pending():
                        break
                    sync_tracks(mid, final=False)
                # Subtitles inside the file need the whole file.
                self.wait_until_received()
                m = STORE.get(mid)
                if not m:
                    return
                if search:
                    status("Checking the whole film for subtitles now that all of it has arrived…")
                    again = subs.find_subtitles(STORE.dir(mid) / m["file"], search_name(m), m["summary"], TOOLS, sdir,
                                                CONFIG, status)
                    self.save_tracks(again if (again or not found) else found, final=True)
            sync_tracks(mid, final=True)
        except Exception as e:  # noqa: BLE001
            log.exception("subtitle search failed for %s", mid)
            m = STORE.get(mid) or {}
            STORE.update(mid, subtitles={"state": "error", "message": f"Subtitle search failed: {e}",
                                         "tracks": [t for t in (m.get("subtitles") or {}).get("tracks", [])
                                                    if t.get("source") == "user"]})

    def save_tracks(self, found: list, final: bool):
        mid = self.mid
        m = STORE.get(mid)
        if not m:
            return
        old = (m.get("subtitles") or {}).get("tracks", [])
        user_tracks = [t for t in old if t.get("source") == "user"]
        tracks = user_tracks + found
        # keep the audio-timed twins of tracks that are still here (they are refreshed by sync_tracks)
        for twin in [t for t in old if t.get("synced") and t.get("source") != "user"]:
            base = next((t for t in tracks if t["id"] + "s" == twin["id"]), None)
            if base and twin not in tracks:
                tracks.insert(tracks.index(base), twin)
                if base.get("default"):
                    base["default"], twin["default"] = False, True
        if user_tracks:  # a file the user added wins (the newest one is first)
            for t in tracks:
                t["default"] = t is user_tracks[0]
        have = [t["lang"] for t in tracks if not t.get("forced")]
        default = next((t for t in tracks if t.get("default")), None)
        if have:
            msg = f"{subs.language_list(have)} subtitles ready" + (
                f": {default['label']}" if default else " (off for now: turn them on with the Subtitles button)")
        else:
            msg = (f"No {subs.language_list(subs.wanted_languages(CONFIG))} subtitles found online. "
                   f"You can add a subtitle file from your phone.")
        if not final and found:
            msg += " (they get timed to this file once all of it has arrived)"
        state = ("done" if tracks else "none") if final else "partial"
        STORE.update(mid, subtitles={"state": state, "message": msg, "tracks": tracks})
        prefs = (STORE.get(mid) or {}).get("prefs") or {}
        if not prefs.get("sub_track_chosen"):
            if default:
                STORE.update(mid, prefs={"sub_track": default["id"]})
            elif subs.preferred_language(CONFIG) == "off":
                STORE.update(mid, prefs={"sub_track": "off"})


SYNC_LOCK = threading.Lock()


def movie_source(m: dict):
    """(input, extra ffmpeg input options, live?) for a movie. While it is still arriving from the
    phone, ffmpeg reads it from our own HTTP endpoint, which hands out bytes as they arrive."""
    mid = m["id"]
    lf = LIVE.get(mid)
    if m.get("live") and not lf and m.get("source") == "torrent":
        for _ in range(120):  # after a restart the torrent engine re-registers it within moments
            time.sleep(0.5)
            lf = LIVE.get(mid)
            if lf or not (STORE.movies.get(mid) or {}).get("live"):
                break
    if m.get("live") and lf and not lf.complete:
        if not lf.wait_for(0, 12):
            raise RuntimeError("The upload was cancelled")
        with open(lf.path, "rb") as f:
            head = f.read(12)
        # MP4/MOV may keep their index anywhere, so they need seeking; everything else is read front
        # to back, so ffmpeg never waits for the end of a file that hasn't arrived yet.
        opts = [] if head[4:8] == b"ftyp" else ["-seekable", "0"]
        return f"http://127.0.0.1:{SERVER_PORT[0]}/media/{mid}/original", opts, True
    return STORE.dir(mid) / m["file"], [], False


def live_status(mid: str) -> dict | None:
    """How a movie that is still arriving is doing: from the phone, or from a torrent."""
    m = STORE.movies.get(mid) or {}
    if not m.get("live"):
        return None
    if m.get("source") == "torrent":
        st = ENGINE.item_status(mid) if ENGINE else None
        lf = LIVE.get(mid)
        if not st or not lf:
            return None
        have = lf.snapshot()
        return {"size": lf.size, "received": ranges_total(have), "prefix": ranges_prefix(have), "speed": st.get("down", 0),
                "active": bool(st.get("peers")) and st.get("state") == "downloading", "waiting": lf.wanted() is not None,
                "source": "torrent", "peers": st.get("peers", 0), "seeds": st.get("seeds", 0),
                "queued": not st.get("wanted")}
    return UPLOADS_MGR.status(mid)


def audio_seconds(mid: str) -> float | None:
    """How much of the film (from the start) has arrived, in seconds; None once all of it is here."""
    m = STORE.movies.get(mid) or {}
    if not m.get("live"):
        return None
    up = live_status(mid) or {}
    dur = float(m.get("duration") or 0)
    if not up.get("size") or not dur:
        return 0.0
    return max(0.0, dur * up["prefix"] / up["size"] * 0.9 - 5)  # a little short: never wait on the phone


def sync_tracks(mid: str, final: bool) -> None:
    """Time every subtitle track to this file's own audio, line by line (sync.py).
    Each track X gets a twin "Xs" with the corrected timing, which becomes the one the TV shows.
    While the movie is still arriving this runs on the part received so far, and again later."""
    with SYNC_LOCK:  # one at a time: each one reads the movie's audio
        m = STORE.get(mid)
        if not m or not m.get("summary") or not TOOLS.ok:
            return
        sdir = STORE.dir(mid) / "subs"
        all_tracks = (m.get("subtitles") or {}).get("tracks", [])
        twins = {t["id"]: t for t in all_tracks if t.get("synced")}
        try:
            src, opts, live = movie_source(m)
        except RuntimeError:
            return
        seconds = audio_seconds(mid) if live else None
        if live and (seconds or 0) < 120:
            return

        def done_already(b):  # its twin was already timed on at least this much audio (or the whole film said no)
            tw = twins.get(b["id"] + "s")
            if not tw:
                return bool(b.get("sync_final")) and seconds is None
            return bool(tw) and (tw.get("sync_final") or (seconds is not None and
                                                          (tw.get("sync") or {}).get("audio_seconds", 0) >= seconds - 30))

        bases = [t for t in all_tracks if not t.get("synced") and t.get("source") != "embedded"
                 and (sdir / f"{t['id']}.srt").exists() and not done_already(t)]
        if not bases:
            return
        t0 = time.time()
        speech = sync.speech_map(TOOLS.ffmpeg, src, opts, (m.get("plan") or {}).get("audio_index"), seconds)
        if not speech.any():
            log.info("sync %s: no speech found in the audio", m.get("name"))
            return
        sw = time.time() - t0
        with STORE.lock:
            m = STORE.get(mid)
            if not m:
                return
            tracks = (m.get("subtitles") or {}).get("tracks", [])
            prefs = {}
            for b in bases:
                base = next((t for t in tracks if t["id"] == b["id"]), None)
                if not base:
                    continue
                cues = subs.parse_srt_like(subs.decode_text((sdir / f"{base['id']}.srt").read_bytes()))
                fixed, rep = sync.align(cues, speech, known_seconds=seconds)
                tid = base["id"] + "s"
                twin = next((t for t in tracks if t["id"] == tid), None)
                if not rep.get("ok") or rep["speech_overlap_after"] < rep["speech_overlap_before"] - 0.02:
                    log.info("sync %s/%s rejected: %s", m.get("name"), base["id"], rep)
                    if twin is None:
                        base["sync_note"] = rep.get("why") or "kept the original timing: no clear match with the audio"
                        base["sync_final"] = seconds is None
                    elif seconds is None:
                        # An earlier check (on the part that had arrived) timed this track; the rest of the film gave
                        # no clear match, so the later lines keep the shift found up to there. Say so, for good.
                        twin.update(sync_final=True, sync_stopped=True)
                        twin["label"] = synced_label(base["label"], twin)
                    continue
                (sdir / f"{tid}.vtt").write_text(subs.to_vtt(fixed), encoding="utf-8")
                (sdir / f"{tid}.srt").write_text(subs.to_srt(fixed), encoding="utf-8")
                if twin is None:
                    twin = dict(base, id=tid, file=f"{tid}.vtt", synced=True, default=False)
                    tracks.insert(tracks.index(base), twin)
                    if base.get("default"):
                        base["default"], twin["default"] = False, True
                twin.update(sync=rep, cues=len(fixed), rev=int(twin.get("rev", 0)) + 1, sync_final=seconds is None,
                            sync_stopped=False)
                twin.pop("sync_note", None)
                twin["label"] = synced_label(base["label"], twin)
                if (m.get("prefs") or {}).get("sub_track") == base["id"]:
                    prefs["sub_track"] = tid  # same subtitles, better timed: the TV switches over
                log.info("synced %s/%s in %.0fs (%s)", m.get("name"), base["id"], sw + 0.0,
                         {k: rep[k] for k in ("offset", "scale", "sections", "tries", "snapped", "lines_in_audio",
                                              "speech_overlap_before", "speech_overlap_after")})
            default = next((t for t in tracks if t.get("default")), None)
            if default and default.get("sync_stopped"):
                # Start with a track whose timing held up through the whole film, if there is one.
                better = next((t for t in tracks if t.get("synced") and t.get("sync_final") and not t.get("sync_stopped")
                               and t.get("lang") == default.get("lang")), None)
                if better:
                    default["default"], better["default"] = False, True
                    if not (m.get("prefs") or {}).get("sub_track_chosen"):
                        prefs["sub_track"] = better["id"]
                    default = better
            upd = {"tracks": tracks}
            if default and default.get("synced"):
                upd["message"] = sync_message(default)
            STORE.update(mid, subtitles=upd, **({"prefs": prefs} if prefs else {}))


def synced_label(base_label: str, twin: dict) -> str:
    """How the subtitle menu names a track timed to the audio, and how much of the film was checked."""
    upto = int(((twin.get("sync") or {}).get("audio_seconds") or 0) // 60)
    if not twin.get("sync_final"):
        tail = f" · synced to the audio, lines up to minute {upto} checked so far"
    elif twin.get("sync_stopped"):
        tail = f" · synced to the audio up to minute {upto}"
    else:
        tail = " · synced to the audio"
    room = 130 - len(tail)
    return (base_label if len(base_label) <= room else base_label[:room - 1].rstrip() + "…") + tail


def sync_message(t: dict) -> str:
    upto = int(((t.get("sync") or {}).get("audio_seconds") or 0) // 60)
    name = subs.LANG_NAMES.get(t.get("lang"), "The")
    if not t.get("sync_final"):
        return (f"{name} subtitles ready, every line timed to this film's audio. Checked line by line up to minute"
                f" {upto}; later lines use the same shift until the next check (every 25 min of film)")
    if t.get("sync_stopped"):
        return (f"{name} subtitles ready. Lines up to minute {upto} are timed to this film's audio; after that the"
                f" audio gave no clear match, so later lines keep the same shift")
    return f"{name} subtitles ready, every line timed to this film's audio"


def remember_subtitle_choice(mid: str, track_id: str) -> None:
    """The language picked on the TV (or off) is the one the next film starts with."""
    if track_id == "off":
        lang = "off"
    else:
        m = STORE.get(mid) or {}
        t = next((t for t in (m.get("subtitles") or {}).get("tracks", []) if t["id"] == track_id), None)
        lang = (t or {}).get("lang")
    if lang and (lang == "off" or lang in subs.wanted_languages(CONFIG)) and CONFIG.get("subtitle_default") != lang:
        CONFIG["subtitle_default"] = lang
        try:
            save_config()
        except OSError as e:
            log.info("couldn't save the subtitle choice: %s", e)
        log.info("new films start with subtitles: %s", lang)


def release_name(m: dict) -> str:
    """The full release name: a torrent's own name (it lists the audio tracks), else the file name."""
    if m.get("magnet"):
        dn = urllib.parse.parse_qs(urllib.parse.urlsplit(m["magnet"]).query).get("dn", [""])[0]
        if dn:
            return dn
    return m.get("name") or ""


def public_movie(m: dict | None) -> dict | None:
    if not m:
        return None
    mid = m["id"]
    pb = dict(m.get("playback") or {})
    st = m.get("subtitles") or {}
    tracks = []
    for t in st.get("tracks", []):
        tracks.append({k: t.get(k) for k in ("id", "lang", "label", "source", "default", "synced", "cues", "forced")}
                      | {"url": f"/media/{mid}/subs/{t['id']}.vtt" + (f"?v={t['rev']}" if t.get("rev") else "")})
    ident = m.get("ident") or {}
    title, year = display_title(m)
    ser = series_of(m)
    audio, audio_default = [], 0
    plan = m.get("plan") or {}
    if plan.get("multi_audio"):
        by_index = {a["index"]: a for a in (m.get("summary") or {}).get("audio", [])}
        tracks_a = [dict(by_index[i]) for i in plan.get("audio_streams", []) if i in by_index]
        # The language actually heard on each track wins over a missing tag, and over a wrong one when sure.
        heard = m.get("audio_detected") or {}
        for a in tracks_a:
            d = heard.get(str(a["index"]))
            if d and d.get("p", 0) >= 0.6:
                said, got = media.lang_code(a["lang"]), media.lang_code(d["lang"])
                if said == "und" or (said != got and d["p"] >= 0.85):
                    a["lang"], a["heard"] = got, True
        # still unlabelled (no detection yet): read the order from the release name ("Dub ... + Original")
        tracks_a = media.guess_untagged(tracks_a, release_name(m), m.get("original_langs"))
        orig = [media.lang_code(x) for x in (m.get("original_langs") or [])]
        audio_default = media.default_audio(tracks_a, orig)
        for n, a in enumerate(tracks_a):
            is_orig = media.lang_code(a["lang"]) in orig and "orig" not in (a.get("title") or "").lower()
            audio.append({"i": n, "lang": media.lang_code(a["lang"]),
                          "label": media.audio_label(a, original=is_orig, position=n), "default": n == audio_default,
                          "guessed": bool(a.get("guessed"))})
    return {
        "id": mid, "name": m["name"], "size": m.get("size"), "uploaded_at": m.get("uploaded_at"),
        "title": title, "year": year, "series": ser and series_info(ser),
        "next": next_episode(m, ser) if ser else None, "queued": m.get("state") == "queued", "pack": m.get("pack"),
        "imdb": ident.get("imdb"), "duration": m.get("duration") or 0, "state": m.get("state"),
        "error": m.get("error"), "playback": pb,
        "subtitles": {"state": st.get("state", "pending"), "message": st.get("message", ""), "tracks": tracks},
        "prefs": m.get("prefs") or {}, "hidden": bool(m.get("hidden")),
        "live": bool(m.get("live")), "upload": live_status(mid), "source": m.get("source") or "phone",
        "audio": audio, "audio_default": audio_default,
    }


# ------------------------------------------------------------------ uploads

class Uploads:
    def __init__(self):
        self.lock = threading.Lock()
        self.locks: dict[str, threading.Lock] = {}
        self.active: dict[str, dict] = {}

    @staticmethod
    def uid_for(name: str, size: int, last_modified) -> str:
        return hashlib.sha1(f"{name}|{size}|{last_modified}".encode()).hexdigest()[:16]

    def init(self, name: str, size: int, last_modified, hidden: bool = False) -> dict:
        name = safe_name(name)
        uid = self.uid_for(name, size, last_modified)
        m = STORE.movies.get(uid)
        if m and not m.get("live") and m.get("state") != "error":
            STORE.set_current(uid)
            return {"uid": uid, "offset": size, "have": [[0, size]], "done": True, "movie_id": uid}
        if m and not m.get("live"):  # it failed before: start over with a fresh copy
            STORE.delete(uid)
        part, meta_p = UPLOADS / f"{uid}.part", UPLOADS / f"{uid}.json"
        try:
            meta = json.loads(meta_p.read_text())
        except Exception:  # noqa: BLE001 - missing or unreadable: start fresh
            meta = None
        if not meta or meta.get("size") != size or not part.exists() or part.stat().st_size > size:
            with LIVE_LOCK:
                old = LIVE.pop(uid, None)
            if old:
                old.close()
            part.write_bytes(b"")
            meta = {"name": name, "size": size, "last_modified": last_modified, "started": time.time(), "ranges": []}
        elif "ranges" not in meta:  # left by version 1.0, which only ever appended
            n = part.stat().st_size
            meta["ranges"] = [[0, n]] if n else []
        write_json_atomic(meta_p, meta)
        lf = self.open_live(uid, meta)
        have = lf.snapshot()
        free = shutil.disk_usage(UPLOADS).free
        if free < (size - ranges_total(have)) + 512 * 1024 * 1024:
            raise HTTPError(507, f"Not enough free disk space on the computer ({free / 1e9:.1f} GB free).")
        self.active[uid] = {"uid": uid, "name": name, "size": size, "received": ranges_total(have), "speed": 0,
                            "updated": time.time()}
        # The movie exists from the first byte: the TV shows it and starts playing as early as it can.
        m = STORE.movies.get(uid)
        if not m:
            STORE.dir(uid).mkdir(parents=True, exist_ok=True)
            STORE.add({"id": uid, "name": name, "file": name, "size": size, "uploaded_at": time.time(),
                       "state": "processing", "live": True, "playback": {}, "subtitles": {}, "prefs": {},
                       **({"hidden": True, "selftest": True} if hidden else {})})
        else:
            if not m.get("hidden"):
                STORE.set_current(uid)
            if m.get("state") == "error":
                STORE.update(uid, state="processing", error=None)
        Processor.start(uid)
        # Small pieces: when the TV jumps ahead, the phone gets to that part within a second or two.
        return {"uid": uid, "offset": ranges_prefix(have), "have": have, "done": False,
                "chunk": 2 * 1024 * 1024, "movie_id": uid, "stream": True}

    def open_live(self, uid: str, meta: dict) -> LiveFile:
        with LIVE_LOCK:
            lf = LIVE.get(uid)
            if lf is None or lf.closed:
                lf = LiveFile(uid, UPLOADS / f"{uid}.part", int(meta["size"]), meta.get("ranges") or [],
                              meta.get("name", ""))
                LIVE[uid] = lf
            return lf

    def lock_for(self, uid):
        with self.lock:
            return self.locks.setdefault(uid, threading.Lock())

    def write(self, uid: str, offset: int, rfile, length: int) -> dict:
        part, meta_p = UPLOADS / f"{uid}.part", UPLOADS / f"{uid}.json"
        if not meta_p.exists() or not part.exists():
            raise HTTPError(404, "unknown upload")
        meta = json.loads(meta_p.read_text())
        size = int(meta["size"])
        if offset < 0 or offset >= size or offset + length > size:
            raise HTTPError(400, "chunk goes past the end of the file")
        lf = self.open_live(uid, meta)
        lk = self.lock_for(uid)
        if not lk.acquire(timeout=30):
            have = lf.snapshot()
            raise HTTPError(409, json.dumps({"offset": ranges_prefix(have), "have": have}))
        try:
            st = self.active.setdefault(uid, {"uid": uid, "name": meta["name"], "size": size, "received": 0,
                                              "speed": 0, "updated": time.time()})
            base = ranges_total(lf.snapshot())
            t0 = time.time()
            got = 0
            mark = offset
            with open(part, "r+b") as f:
                f.seek(offset)
                while got < length:
                    buf = rfile.read(min(256 * 1024, length - got))
                    if not buf:
                        break
                    f.write(buf)
                    got += len(buf)
                    if offset + got - mark >= 512 * 1024:
                        f.flush()
                        lf.add(mark, offset + got)  # whoever waits for these bytes carries on right away
                        mark = offset + got
                    st["received"] = min(size, base + got)
                    st["updated"] = time.time()
                    AWAKE.touch()
                f.flush()
                lf.add(mark, offset + got)
            have = lf.snapshot()
            meta["ranges"] = have
            write_json_atomic(meta_p, meta)
            now = time.time()
            st["received"] = ranges_total(have)
            # Speed over the last ~10 s of chunks (one chunk alone arrives in a burst and says nothing).
            samples = [s for s in st.get("samples", []) if now - s[0] < 10] + [(now, st["received"], t0, got)]
            st["samples"] = samples
            span = now - min(s[2] for s in samples)
            st["speed"] = sum(s[3] for s in samples) / span if span >= 2 else 0
            if got < length:
                raise ConnectionError("client stopped sending")
            return {"offset": ranges_prefix(have), "have": have, "next": self.next_hint(lf)}
        finally:
            lk.release()

    @staticmethod
    def next_hint(lf: LiveFile) -> int | None:
        """If the TV (or ffmpeg) is stuck waiting for a part of the file, the phone sends that part next."""
        want = lf.wanted()
        if want is None:
            return None
        return first_missing(lf.snapshot(), lf.size, want)

    def finish(self, uid: str) -> str:
        m = STORE.movies.get(uid)
        if m and not m.get("live"):
            return uid
        part, meta_p = UPLOADS / f"{uid}.part", UPLOADS / f"{uid}.json"
        if not meta_p.exists():
            raise HTTPError(404, "unknown upload")
        meta = json.loads(meta_p.read_text())
        size = int(meta["size"])
        lf = self.open_live(uid, meta)
        lk = self.lock_for(uid)
        if not lk.acquire(timeout=30):
            raise HTTPError(409, json.dumps({"offset": ranges_prefix(lf.snapshot()), "have": lf.snapshot()}))
        try:
            have = lf.snapshot()
            if not ranges_covers(have, 0, size) or not part.exists() or part.stat().st_size != size:
                raise HTTPError(409, json.dumps({"offset": ranges_prefix(have), "have": have}))
            d = STORE.dir(uid)
            d.mkdir(parents=True, exist_ok=True)
            final = d / meta["name"]
            os.replace(part, final)  # readers that already have it open keep reading the same file
            lf.finish(final)
            with LIVE_LOCK:
                LIVE.pop(uid, None)
            meta_p.unlink(missing_ok=True)
        finally:
            lk.release()
        self.active.pop(uid, None)
        if uid in STORE.movies:
            STORE.update(uid, live=False, received_at=time.time())
        else:
            STORE.add({"id": uid, "name": meta["name"], "file": meta["name"], "size": size,
                       "uploaded_at": time.time(), "state": "processing", "playback": {}, "subtitles": {},
                       "prefs": {}})
        log.info("received %s (%.1f MB)", meta["name"], size / 1e6)
        Processor.start(uid)
        return uid

    def status(self, uid: str) -> dict | None:
        lf = LIVE.get(uid)
        if not lf:
            return None
        have = lf.snapshot()
        st = self.active.get(uid) or {}
        return {"size": lf.size, "received": ranges_total(have), "prefix": ranges_prefix(have),
                "speed": st.get("speed", 0), "active": time.time() - lf.last_data < 20,
                "waiting": lf.wanted() is not None}

    def discard(self, uid: str):
        with LIVE_LOCK:
            lf = LIVE.pop(uid, None)
        if lf:
            lf.close()
        (UPLOADS / f"{uid}.part").unlink(missing_ok=True)
        (UPLOADS / f"{uid}.json").unlink(missing_ok=True)
        self.active.pop(uid, None)

    def load_partial(self):
        """After a restart: reopen unfinished uploads so they can resume, and drop movies whose upload is gone."""
        for meta_p in UPLOADS.glob("*.json"):
            uid, part = meta_p.stem, UPLOADS / f"{meta_p.stem}.part"
            try:
                meta = json.loads(meta_p.read_text())
            except Exception:  # noqa: BLE001
                continue
            if not part.exists():
                continue
            if "ranges" not in meta:
                n = part.stat().st_size
                meta["ranges"] = [[0, n]] if n else []
            self.open_live(uid, meta).last_data = part.stat().st_mtime
        for mid, m in list(STORE.movies.items()):
            if m.get("live") and mid not in LIVE and m.get("source") != "torrent":  # torrents: the engine resumes them
                final = STORE.dir(mid) / m["file"]
                if final.exists() and final.stat().st_size == m.get("size"):
                    STORE.update(mid, live=False)
                else:
                    log.info("dropping %s: its upload is gone", m.get("name"))
                    STORE.delete(mid)

    def public(self) -> list[dict]:
        now = time.time()
        return [{k: v for k, v in u.items() if k != "samples"} for u in self.active.values()
                if now - u["updated"] < 120 and u["received"] < u["size"]
                and not (STORE.movies.get(u["uid"]) or {}).get("hidden")]

    def paused(self) -> list[dict]:
        """Transfers that stopped part-way (the phone page offers to continue them)."""
        out = []
        for uid, lf in list(LIVE.items()):
            if lf.complete or lf.closed or time.time() - lf.last_data < 20:
                continue
            m = STORE.movies.get(uid) or {}
            if m.get("hidden") or m.get("source") == "torrent":
                continue
            out.append({"uid": uid, "name": lf.name, "size": lf.size, "received": ranges_total(lf.snapshot())})
        return out


UPLOADS_MGR = Uploads()


# ------------------------------------------------------------------ torrents

class TorrentHooks:
    """Connects the torrent engine to Movie Night: a torrent's video file becomes a movie that is
    'still arriving', exactly like a phone upload, so playback, conversion and subtitles work the same.
    A season pack becomes one movie per episode; an episode nobody picked yet waits ("queued"),
    unfetched, until someone does (or it is next after the one being watched)."""

    def pick_files(self, job, files):
        """Which video files to offer: every episode of a season pack, in order; else the film."""
        if job.uid in STORE.movies:  # added before episodes were understood: keep it as it was
            rel = (STORE.movies[job.uid].get("file") or "")[len("torrent/"):]
            for i, r, _ in files:
                if r == rel:
                    return [(i, subs.episode_of(r, job.name) or {})]
        big = max(size for _, _, size in files)
        eps = {}
        for i, rel, size in files:
            if size < big * 0.3 and re.search(r"(?i)(^|[\\/._ -])(sample|trailer|featurettes?|extras?|bonus)([\\/._ -]|$)", rel):
                continue
            info = subs.episode_of(rel, job.name)
            if info:
                key = (subs.series_key(info["title"]), info["season"], info["episode"])
                if key not in eps or size > eps[key][2]:
                    eps[key] = (i, info, size)
        if len(eps) >= 2:
            return [(i, info) for i, info, _ in sorted(eps.values(), key=lambda e: (
                subs.series_key(e[1]["title"]), e[1]["season"], e[1]["episode"]))]
        i, rel, _ = max(files, key=lambda f: f[2])
        return [(i, subs.episode_of(rel, job.name) or {})]

    def on_metadata(self, job, items):
        pack = len(items) > 1
        for it in items:
            mid = it.mid
            name = Path(it.rel).name
            m = STORE.movies.get(mid)
            if m and not m.get("live") and m.get("state") != "error":
                ENGINE.mark_complete(mid)  # all here already (libtorrent's saved state can be a little older)
                continue
            with LIVE_LOCK:
                lf = LIVE.get(mid)
                if lf is None or lf.closed:
                    lf = LiveFile(mid, it.path, it.size, [], name)  # its bytes come with on_ready / on_pieces
                    LIVE[mid] = lf
                lf.on_wait = lambda offset, _mid=mid: ENGINE.prioritize(_mid, offset)
            m = STORE.movies.get(mid)
            if not m:
                watching = mid == job.focus
                STORE.dir(mid).mkdir(parents=True, exist_ok=True)
                STORE.add({"id": mid, "name": name, "size": it.size, "uploaded_at": time.time(),
                           # a film sits in its own folder; an episode's file stays in the pack's folder
                           "file": f"torrent/{it.rel}" if mid == job.uid else f"../{job.uid}/torrent/{it.rel}",
                           "state": "processing" if watching else "queued", "live": True, "source": "torrent",
                           "magnet": job.magnet, "torrent_name": job.name, "pack": job.uid if pack else None,
                           "series": it.info or {}, "playback": {}, "subtitles": {}, "prefs": {}},
                          make_current=watching)
            elif m.get("state") == "error":
                STORE.update(mid, state="processing", error=None)
            if it.done:
                finish_torrent(mid)
            elif (STORE.movies.get(mid) or {}).get("state") != "queued":
                Processor.start(mid)

    def on_ready(self, job, it, have: list):
        lf = LIVE.get(it.mid)
        if lf:
            for a, b in have:
                lf.add(a, b)
            if ranges_covers(lf.snapshot(), 0, lf.size):
                finish_torrent(it.mid)

    def on_pieces(self, job, it, a: int, b: int):
        lf = LIVE.get(it.mid)
        if lf:
            lf.add(a, b)
            AWAKE.touch()
            if ranges_covers(lf.snapshot(), 0, lf.size):
                finish_torrent(it.mid)

    def on_item_done(self, job, it):
        finish_torrent(it.mid)

    def on_error(self, job, message: str):
        log.warning("torrent %s: %s", job.uid, message)
        for mid in dict.fromkeys([job.uid] + [it.mid for it in job.items]):
            if (STORE.movies.get(mid) or {}).get("live"):
                STORE.update(mid, state="error", error=message)


def finish_torrent(mid: str):
    with LIVE_LOCK:
        lf = LIVE.pop(mid, None)
    m = STORE.movies.get(mid)
    if lf:
        lf.finish(lf.path)
    if m and m.get("live"):
        STORE.update(mid, live=False, received_at=time.time())
        log.info("torrent finished: %s", m.get("name"))
        if m.get("state") != "queued":  # an episode nobody picked yet is prepared when someone does
            Processor.start(mid)


def start_watching(mid: str):
    """The TV picked this movie or episode: an episode that was waiting is fetched and prepared now
    (and the one after it starts downloading in the background)."""
    m = STORE.movies.get(mid) or {}
    if m.get("source") == "torrent" and m.get("live") and ENGINE:
        ENGINE.focus(mid)
    if m.get("state") == "queued":
        STORE.update(mid, state="processing")
        Processor.start(mid)


# ----------------------------------------------------------------- series

def ep_label(ser: dict) -> str:
    eps = ser.get("episodes") or [ser["episode"]]
    return f"S{ser['season']:02d}E{eps[0]:02d}" + (f"-E{eps[-1]:02d}" if len(eps) > 1 else "")


def series_info(ser: dict) -> dict:
    """What the TV shows about an episode: "S01E02", and the key that groups a series' episodes."""
    return dict(ser, label=ep_label(ser), key=subs.series_key(ser["title"]))


def series_of(m: dict) -> dict | None:
    """Series, season and episode of a movie record, worked out once from its name (None: a film)."""
    ser = m.get("series")
    if ser is None:
        ser = subs.episode_of(m.get("name") or "", m.get("torrent_name") or "") or {}
        m["series"] = ser
        if m.get("id") in STORE.movies:
            STORE.update(m["id"], series=ser)
    return ser or None


@functools.lru_cache(maxsize=4096)
def _parsed(name: str) -> dict:
    return subs.parse_release(name)


def display_title(m: dict) -> tuple[str, int | None]:
    """("Пожары · Incendies", 2010): the name you know and the real one. Episodes: the series' name."""
    ident = m.get("ident") or {}
    ser = series_of(m)
    rel = _parsed(m.get("name") or "")
    local = ser["title"] if ser else rel.get("title")
    real = ident.get("title")
    # every episode of a series shows the same name: the one in the file names (plus the real one when that
    # name is in another alphabet), so the TV's list doesn't change as episodes get looked up one by one
    title = (local or real if ser else real or local) or m.get("name") or ""
    if local and real and re.search(r"[^\x00-ɏ]", local) and local != real:
        title = f"{local} · {real}"
    return title, ident.get("year") or (ser or {}).get("year") or rel.get("year")


def search_name(m: dict) -> str:
    """The name subtitle sites know this file by: an episode called just "05.mkv" inside a season pack is
    searched as "Severance S02E05 05.mkv"."""
    name = m.get("name") or ""
    ser = series_of(m)
    if not ser:
        return name
    own = subs.episode_of(name)
    if own and subs.series_key(own["title"]) == subs.series_key(ser["title"]) and own["episode"] == ser["episode"]:
        return name
    return f"{ser['title']} S{ser['season']:02d}E{ser['episode']:02d} {name}"


def is_ready(m: dict) -> bool:
    pb = m.get("playback") or {}
    return bool(pb.get("ready") or pb.get("done") or pb.get("mode") == "direct")


def next_episode(m: dict, ser: dict) -> dict | None:
    """The episode after this one (same series, any source: a season pack or files from the phone)."""
    key, here = subs.series_key(ser["title"]), (ser["season"], (ser.get("episodes") or [ser["episode"]])[-1])
    best = None
    for o in list(STORE.movies.values()):
        if o["id"] == m["id"] or o.get("hidden"):
            continue
        s2 = series_of(o)
        if not s2 or subs.series_key(s2["title"]) != key:
            continue
        pos = (s2["season"], s2["episode"])
        if pos > here and (best is None or pos < best[0]):
            best = (pos, o, s2)
    if not best:
        return None
    _, o, s2 = best
    return {"id": o["id"], "label": ep_label(s2), "episode_title": s2.get("episode_title"), "ready": is_ready(o),
            "queued": o.get("state") == "queued"}


def library_entry(m: dict) -> dict:
    """What the TV's lists need about a movie or an episode (the full details: /api/movie/<id>)."""
    prefs = m.get("prefs") or {}
    ser = series_of(m)
    title, year = display_title(m)
    lf = LIVE.get(m["id"]) if m.get("live") else None
    return {"id": m["id"], "title": title, "year": year, "series": ser and series_info(ser),
            "state": m.get("state"), "queued": m.get("state") == "queued", "live": bool(m.get("live")),
            "ready": is_ready(m), "finished": bool(prefs.get("finished")), "position": float(prefs.get("position") or 0),
            "duration": float(m.get("duration") or 0), "uploaded_at": m.get("uploaded_at", 0),
            "received": (ranges_total(lf.snapshot()) / lf.size) if lf and lf.size else None}


def start_torrents():
    global ENGINE
    try:
        import torrent
    except ImportError as e:
        log.warning("torrents unavailable (libtorrent not installed: %s)", e)
        return
    tcfg = CONFIG.get("torrent") or {}
    ENGINE = torrent.Engine(DATA / "torrents", MOVIES, TorrentHooks(), upload_kbps=int(tcfg.get("upload_kbps", 48)),
                            keep_sharing=bool(tcfg.get("keep_sharing", False)))
    ENGINE.restore()


ENGINE = None
HLS_LAST_USE: dict[str, float] = {}


def safe_name(name: str) -> str:
    name = os.path.basename(name.replace("\\", "/")).strip()
    name = re.sub(r"[\x00-\x1f<>:\"|?*]", "_", name)
    name = name.lstrip(".") or "movie.mp4"
    if len(name) > 180:
        stem, ext = os.path.splitext(name)
        name = stem[:170] + ext
    return name


class HTTPError(Exception):
    def __init__(self, code: int, msg: str = ""):
        super().__init__(msg)
        self.code = code
        self.msg = msg


# ------------------------------------------------------------------- http

MIME = {
    ".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon",
    ".json": "application/json", ".vtt": "text/vtt; charset=utf-8", ".m3u8": "application/vnd.apple.mpegurl",
    ".ts": "video/mp2t", ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/mp4", ".webm": "video/webm",
    ".mkv": "video/x-matroska", ".srt": "application/x-subrip; charset=utf-8", ".txt": "text/plain; charset=utf-8",
}
TV_UA = re.compile(r"SMART-TV|SmartTV|Tizen|Web0S|webOS|NetCast|BRAVIA|AFT[A-Z]|CrKey|GoogleTV|Android TV|AndroidTV|"
                   r"HbbTV|VIDAA|Hisense|Philips|NETTV|Viera|Roku|Opera TV|TV Bro|Coocaa|Xiaomi.*TV", re.I)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "MovieNight/" + VERSION
    timeout = 120

    def log_message(self, fmt, *args):  # quiet: only errors are logged
        pass

    # -- helpers
    def send_json(self, obj, code=200):
        body = json.dumps(obj, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_text(self, text: str, code=200, ctype="text/plain; charset=utf-8"):
        body = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def redirect(self, to: str):
        self.send_response(302)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def read_body(self, limit=1_000_000) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            self.close_connection = True  # (the body stays unread: this connection can't be used again)
            raise HTTPError(413, "too large")
        self.body_done = True
        return self.rfile.read(n) if n else b""

    def json_body(self) -> dict:
        raw = self.read_body()
        return json.loads(raw) if raw else {}

    def send_file(self, path: Path, ctype: str | None = None, cache: str = "no-cache"):
        try:
            st = path.stat()
        except FileNotFoundError:
            raise HTTPError(404, "not found")
        size = st.st_size
        ctype = ctype or MIME.get(path.suffix.lower(), "application/octet-stream")
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng and size > 0:
            m = re.match(r"\s*bytes\s*=\s*(\d*)\s*-\s*(\d*)\s*$", rng)
            if m and (m.group(1) or m.group(2)):
                a, b = m.group(1), m.group(2)
                if a == "":
                    start, end = max(0, size - int(b)), size - 1
                else:
                    start = int(a)
                    end = min(int(b), size - 1) if b else size - 1
                if start >= size or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                code = 206
        length = end - start + 1 if size else 0
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("Last-Modified", self.date_time_string(int(st.st_mtime)))
        self.send_header("Cache-Control", cache)
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD" or length == 0:
            return
        with open(path, "rb") as f:
            try:
                self.connection.sendfile(f, start, length)
            except (AttributeError, OSError, ValueError) as e:
                if isinstance(e, (BrokenPipeError, ConnectionResetError)):
                    raise
                f.seek(start)
                left = length
                while left > 0:
                    buf = f.read(min(1024 * 1024, left))
                    if not buf:
                        break
                    self.wfile.write(buf)
                    left -= len(buf)

    # -- routing
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def do_PUT(self):
        self.dispatch("PUT")

    def do_DELETE(self):
        self.dispatch("DELETE")

    def dispatch(self, method):
        url = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(url.path)
        query = dict(urllib.parse.parse_qsl(url.query))
        self.body_done = False
        try:
            self.route(method, path, query)
        except HTTPError as e:
            try:
                if e.code == 409 and e.msg.startswith("{"):
                    self.send_json(json.loads(e.msg), 409)
                else:
                    self.send_json({"error": e.msg or "error"}, e.code)
            except OSError:
                pass
        except (BrokenPipeError, ConnectionResetError, ConnectionError, TimeoutError, socket.timeout):
            self.close_connection = True
        except Exception as e:  # noqa: BLE001
            log.error("%s %s failed: %s\n%s", method, path, e, traceback.format_exc())
            try:
                self.send_json({"error": str(e)}, 500)
            except OSError:
                pass
        finally:
            self.finish_body()

    def finish_body(self):
        """A request body the route didn't read would be taken for the start of the next request on this
        connection: the "{}" of a POST /select made the TV's next poll arrive as "{}GET /api/state" (501).
        Read it, or close the connection when it's big."""
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or self.body_done or self.close_connection:
            return
        if n > 1_000_000:
            self.close_connection = True
            return
        try:
            self.rfile.read(n)
            self.body_done = True
        except OSError:
            self.close_connection = True

    def route(self, method, path, q):
        if method in ("GET", "HEAD"):
            if path in ("/", "/upload", "/index.html"):
                if path == "/" and TV_UA.search(self.headers.get("User-Agent", "")):
                    return self.redirect("/tv")
                return self.send_file(STATIC / "upload.html")
            if path in ("/tv", "/tv/", "/watch", "/play"):
                return self.send_file(STATIC / "tv.html")
            if path.startswith("/static/"):
                name = path[len("/static/"):]
                if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
                    raise HTTPError(404)
                return self.send_file(STATIC / name, cache="max-age=3600")
            if path == "/favicon.ico":
                return self.send_file(STATIC / "favicon.svg", "image/svg+xml", cache="max-age=86400")
            if path == "/api/health":
                return self.send_json({"ok": True, "time": time.time(), "version": VERSION, "pid": os.getpid()})
            if path == "/api/info":
                return self.send_json(server_info())
            if path == "/api/state":
                return self.send_json(state_payload(q.get("all") == "1"))
            if path == "/api/qr.svg":
                return self.send_qr(q.get("text") or server_info()["upload_url"])
            m = re.fullmatch(r"/api/movie/([0-9a-f]{6,40})", path)
            if m:
                mv = public_movie(STORE.get(m.group(1)))
                if not mv:
                    raise HTTPError(404, "no such movie")
                return self.send_json(mv)
            if path == "/api/selftest":
                return self.send_json(read_status().get("selftest") or {})
            m = re.fullmatch(r"/media/([0-9a-f]{6,40})/(original|mp4|hls/[A-Za-z0-9_.-]+|subs/[A-Za-z0-9_.-]+\.vtt)", path)
            if m:
                return self.serve_media(m.group(1), m.group(2))
            m = re.fullmatch(r"/api/torrent/([0-9a-f]{16})", path)
            if m:
                st = ENGINE.status(m.group(1)) if ENGINE else None
                if not st:
                    raise HTTPError(404, "no such torrent")
                series = None
                for it in st.get("items") or []:
                    rec = STORE.movies.get(it["mid"]) or {}
                    ser = (series_of(rec) if rec else None) or it.get("info") or None
                    series = series or (ser and display_title(rec)[0] if rec else ser and ser["title"])
                    it.update(label=ep_label(ser) if ser else Path(it["rel"]).name,
                              episode_title=(ser or {}).get("episode_title"), state=rec.get("state"),
                              ready=is_ready(rec), finished=bool((rec.get("prefs") or {}).get("finished")))
                    it.pop("info", None)
                return self.send_json(st | {"movie_ready": m.group(1) in STORE.movies or bool(st.get("items")),
                                            "series": series})
            raise HTTPError(404, "not found")

        if method == "POST" and path == "/api/selftest/run":
            start_selftest()
            return self.send_json({"ok": True, "running": True})
        if method == "POST" and path == "/api/torrent":
            if not ENGINE:
                raise HTTPError(503, "Torrents aren't available on this computer (libtorrent is missing)")
            b = self.json_body()
            try:
                job = ENGINE.add(str(b.get("magnet") or ""))
            except ValueError as e:
                raise HTTPError(400, str(e))
            return self.send_json({"uid": job.uid, "movie_id": job.uid, "name": job.name, "state": job.state})
        if method == "POST" and path == "/api/upload/init":
            b = self.json_body()
            size = int(b.get("size") or 0)
            if size <= 0:
                raise HTTPError(400, "empty file")
            return self.send_json(UPLOADS_MGR.init(str(b.get("name") or "movie.mp4"), size, b.get("lastModified"),
                                                   hidden=bool(b.get("selftest"))))
        m = re.fullmatch(r"/api/upload/([0-9a-f]{16})", path)
        if m and method in ("PUT", "POST"):
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > CHUNK_MAX:
                raise HTTPError(400, "bad chunk size")
            off = int(q.get("offset", "-1"))
            try:
                res = UPLOADS_MGR.write(m.group(1), off, self.rfile, length)
                self.body_done = True
            except HTTPError:
                # The body wasn't read: close the connection so the retry starts clean.
                self.close_connection = True
                raise
            return self.send_json(res)
        m = re.fullmatch(r"/api/upload/([0-9a-f]{16})/finish", path)
        if m and method == "POST":
            mid = UPLOADS_MGR.finish(m.group(1))
            return self.send_json({"movie_id": mid, "tv_url": server_info()["tv_url"]})
        m = re.fullmatch(r"/api/movie/([0-9a-f]{6,40})/(prefs|select|delete|retry-subs|reconvert|subtitle)", path)
        if m and method == "POST":
            mid, action = m.groups()
            if mid not in STORE.movies:
                raise HTTPError(404, "no such movie")
            if action == "prefs":
                b = self.json_body()
                allowed = {k: b[k] for k in ("position", "sub_track", "sub_delay", "sub_size", "renderer",
                                             "sub_track_chosen", "finished", "audio_track") if k in b}
                STORE.update(mid, prefs=allowed)
                if b.get("sub_track_chosen") and isinstance(b.get("sub_track"), str):
                    remember_subtitle_choice(mid, b["sub_track"])
                return self.send_json({"ok": True})
            if action == "select":
                STORE.set_current(mid)
                start_watching(mid)
                return self.send_json({"ok": True, "current_at": STORE.current_at})
            if action == "delete":
                p = Processor.running.get(mid)
                if p and p.job:
                    p.job.cancel()
                UPLOADS_MGR.discard(mid)
                if ENGINE:
                    if (STORE.movies.get(mid) or {}).get("pack"):
                        ENGINE.drop(mid)  # one episode: the rest of the season pack stays
                    else:
                        ENGINE.remove(mid, delete_files=True)
                with LIVE_LOCK:
                    lf = LIVE.pop(mid, None)
                if lf:
                    lf.close()
                STORE.delete(mid)
                return self.send_json({"ok": True})
            if action == "retry-subs":
                Processor.start(mid, redo_subs=True)
                return self.send_json({"ok": True})
            if action == "reconvert":
                mv = STORE.get(mid)
                plan = dict(mv["plan"], mode="transcode")
                STORE.update(mid, plan=plan, state="processing",
                             playback={"mode": "transcode", "done": False, "ready": False, "hls_ready": False,
                                       "mp4_ready": False, "url": None, "message": "Converting for the TV"})
                Processor.start(mid, redo_media=True)
                return self.send_json({"ok": True})
            if action == "subtitle":
                return self.add_user_subtitle(mid, q.get("name") or "subtitle.srt", q.get("label"))
        raise HTTPError(404, "not found")

    def add_user_subtitle(self, mid, name, label=None):
        data = self.read_body(limit=20_000_000)
        m = STORE.get(mid)
        fps = m["summary"]["video"][0]["fps"] if m.get("summary", {}).get("video") else 23.976
        if name.lower().endswith(".zip"):
            got = subs.unzip_best(data)
            if not got:
                raise HTTPError(400, "No subtitle file inside that zip")
            name, data = got
        cues = subs.parse_any(data, name, fps)
        if len(cues) < 2:
            raise HTTPError(400, "That file doesn't look like a subtitle file (SRT, VTT, ASS or SUB).")
        lang, _ = subs.detect_language(cues)
        sdir = STORE.dir(mid) / "subs"
        sdir.mkdir(parents=True, exist_ok=True)
        tracks = (m.get("subtitles") or {}).get("tracks", [])
        n = 1
        while any(t["id"] in (f"u{n}", f"u{n}s") for t in tracks):
            n += 1
        tid = f"u{n}"
        (sdir / f"{tid}.vtt").write_text(subs.to_vtt(cues), encoding="utf-8")
        (sdir / f"{tid}.srt").write_text(subs.to_srt(cues), encoding="utf-8")  # input for timing it to the audio
        for t in tracks:
            t["default"] = False
        tracks.insert(0, {"id": tid, "lang": lang if lang in subs.LANG_NAMES else "und", "source": "user",
                          "label": (label or "").strip()[:80] or
                          f"{subs.LANG_NAMES.get(lang, 'Subtitle')} · your file ({safe_name(name)[:40]})",
                          "file": f"{tid}.vtt", "cues": len(cues), "default": True})
        st_now = (m.get("subtitles") or {}).get("state")
        # Only a finished search ("none"/"error") becomes "done" here; otherwise the movie's own subtitle
        # stage still has to run (it also times this file to the audio).
        STORE.update(mid, subtitles={"tracks": tracks, "message": f"Using your subtitle file ({len(cues)} lines)",
                                     **({"state": "done"} if st_now in ("none", "error", "done") else {})},
                     prefs={"sub_track": tid, "sub_track_chosen": True})
        # time it to this film's audio now (if the film is still arriving: on what has arrived so far)
        if m.get("summary") and (not m.get("live") or (audio_seconds(mid) or 0) >= 120):
            threading.Thread(target=sync_tracks, args=(mid, not m.get("live")), daemon=True,
                             name=f"sync-{mid}").start()
        return self.send_json({"ok": True, "track": tid, "cues": len(cues)})

    def serve_media(self, mid, what):
        m = STORE.get(mid)
        if not m:
            raise HTTPError(404, "no such movie")
        AWAKE.touch()
        d = STORE.dir(mid)
        if what == "original":
            lf = LIVE.get(mid)
            if lf and not lf.complete:
                return self.send_live(lf, d / m["file"])
            return self.send_file(d / m["file"], "video/mp4", cache="no-cache")
        if what == "mp4":
            return self.send_file(d / "out" / "movie.mp4", "video/mp4", cache="no-cache")
        if what.startswith("hls/"):
            HLS_LAST_USE[mid] = time.time()
            name = what[4:]
            p = d / "out" / "hls" / name
            if name.endswith(".m3u8"):
                for _ in range(10):  # never hand out a half-written playlist
                    try:
                        txt = p.read_text()
                        if txt.startswith("#EXTM3U"):
                            break
                    except FileNotFoundError:
                        pass
                    time.sleep(0.2)
                return self.send_file(p, MIME[".m3u8"], cache="no-cache")
            return self.send_file(p, MIME[".ts"], cache="max-age=86400")
        if what.startswith("subs/"):
            return self.send_file(d / "subs" / what[5:], MIME[".vtt"], cache="no-cache")
        raise HTTPError(404)

    def client_gone(self) -> bool:
        """True once the other side has hung up (checked while waiting for the phone's next bytes)."""
        try:
            r, _, _ = select.select([self.connection], [], [], 0)
            return bool(r) and self.connection.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return True

    def send_live(self, lf: LiveFile, final: Path):
        """Serve a movie that is still arriving: each part goes out as soon as the phone has sent it."""
        size = lf.size
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng:
            mm = re.match(r"\s*bytes\s*=\s*(\d*)\s*-\s*(\d*)\s*$", rng)
            if mm and (mm.group(1) or mm.group(2)):
                a, b = mm.group(1), mm.group(2)
                if a == "":
                    start, end = max(0, size - int(b)), size - 1
                else:
                    start, end = int(a), (min(int(b), size - 1) if b else size - 1)
                if start >= size or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                code = 206
        try:
            f = open(lf.path, "rb")
        except FileNotFoundError:  # it finished arriving a moment ago
            return self.send_file(final, "video/mp4", cache="no-cache")
        with f:
            self.send_response(code)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Cache-Control", "no-store")
            if code == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if self.command == "HEAD":
                return
            pos = start
            while pos <= end:
                stop = min(end + 1, pos + 1024 * 1024)
                if not lf.wait_for(pos, stop, gone=self.client_gone):
                    self.close_connection = True
                    return
                try:
                    self.connection.sendfile(f, pos, stop - pos)
                except (AttributeError, OSError, ValueError) as e:
                    if isinstance(e, (BrokenPipeError, ConnectionResetError)):
                        raise
                    f.seek(pos)
                    self.wfile.write(f.read(stop - pos))
                pos = stop

    def send_qr(self, text: str):
        try:
            import qrcode  # type: ignore
            import qrcode.image.svg  # type: ignore
            img = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathFillImage, box_size=10, border=2)
            svg = img.to_string().decode() if isinstance(img.to_string(), bytes) else img.to_string()
            return self.send_text(svg, ctype="image/svg+xml")
        except Exception:  # noqa: BLE001
            raise HTTPError(404, "qr unavailable")


# ------------------------------------------------------------------ status

def server_info() -> dict:
    port = SERVER_PORT[0]
    ips = lan_addresses()
    base = f"http://{ips[0]}:{port}"
    return {
        "version": VERSION, "hostname": socket.gethostname(), "port": port, "ips": ips,
        "upload_url": base + "/", "tv_url": base + "/tv",
        "alt_urls": [f"http://{ip}:{port}" for ip in ips[1:]],
        "disk_free": shutil.disk_usage(DATA).free, "tools": TOOLS.describe(),
        "autosync": bool(subs.ffsubsync_cmd()), "uptime": time.time() - STARTED,
    }


def state_payload(include_hidden=False) -> dict:
    movies = [library_entry(m) for m in sorted(list(STORE.movies.values()), key=lambda m: -m.get("uploaded_at", 0))
              if include_hidden or not m.get("hidden")]
    cur = STORE.current_movie()
    torrents = [ENGINE.status(u) for u, j in list(ENGINE.jobs.items()) if j.state in ("metadata", "error")] if ENGINE else []
    return {"server": {"version": VERSION, "time": time.time(), "pid": os.getpid()}, "uploads": UPLOADS_MGR.public(),
            "paused": UPLOADS_MGR.paused(), "torrents": [t for t in torrents if t], "current": public_movie(cur),
            "current_at": STORE.current_at,
            "movies": movies}


SERVER_PORT = [CONFIG.get("port", 8765)]
STATUS_LOCK = threading.Lock()


def read_status() -> dict:
    try:
        return json.loads(STATUS_FILE.read_text())
    except Exception:  # noqa: BLE001
        return {}


def write_status(extra: dict | None = None):
    with STATUS_LOCK:
        st = read_status()
        st.update({"updated": time.strftime("%Y-%m-%d %H:%M:%S"), "pid": os.getpid(), "server": server_info(),
                   "movies": [{k: v for k, v in (public_movie(m) or {}).items() if k in
                               ("id", "name", "state", "error", "playback", "subtitles", "title", "year")}
                              for m in STORE.movies.values()]})
        if extra:
            st.update(extra)
        write_json_atomic(STATUS_FILE, st)


def status_loop():
    while True:
        try:
            write_status()
        except Exception:  # noqa: BLE001
            log.exception("status")
        time.sleep(20)


def cleanup_loop():
    """Drop HLS copies once the MP4 exists and nobody has used them for an hour; clear stale partial uploads."""
    while True:
        time.sleep(600)
        try:
            for mid, m in list(STORE.movies.items()):
                pb = m.get("playback") or {}
                hls = STORE.dir(mid) / "out" / "hls"
                if pb.get("mp4_ready") and hls.exists():
                    age = time.time() - max((p.stat().st_atime for p in hls.iterdir()), default=0)
                    if age > 3600 and time.time() - HLS_LAST_USE.get(mid, 0) > 3600:
                        shutil.rmtree(hls, ignore_errors=True)
                        STORE.update(mid, playback={"hls_ready": False, "hls_url": None})
            for p in UPLOADS.glob("*.part"):
                if time.time() - p.stat().st_mtime > 3 * 86400:
                    UPLOADS_MGR.discard(p.stem)
                    if (STORE.movies.get(p.stem) or {}).get("live"):
                        STORE.delete(p.stem)
        except Exception:  # noqa: BLE001
            log.exception("cleanup")


def owed_checks(m: dict) -> str | None:
    """Work a playable film may still be owed (the service restarted half-way, or it arrived under an older
    version): timing its subtitles to the whole film, or hearing which language each audio track speaks."""
    if m.get("live") or not m.get("summary"):
        return None
    sdir = STORE.dir(m["id"]) / "subs"
    tracks = (m.get("subtitles") or {}).get("tracks", [])
    ids = {t["id"] for t in tracks}
    for t in tracks:
        if t.get("synced") and not t.get("sync_final"):
            return "finish timing the subtitles to the whole film"
        if (not t.get("synced") and t.get("source") != "embedded" and t["id"] + "s" not in ids
                and not t.get("sync_final") and (sdir / f"{t['id']}.srt").exists()):
            return "time the subtitles to the audio"
    if (m.get("plan") or {}).get("multi_audio") and m.get("audio_detected") is None and langid.available():
        return "listen to which language each audio track speaks"
    return None


def resume_unfinished():
    for mid, m in list(STORE.movies.items()):
        pb = m.get("playback") or {}
        st = (m.get("subtitles") or {}).get("state")
        if m.get("state") in ("error", "queued"):
            continue
        if not pb.get("done") or st not in ("done", "none"):
            log.info("resuming work on %s", m.get("name"))
            Processor.start(mid)
        elif owed_checks(m):
            log.info("%s: catching up (%s)", m.get("name"), owed_checks(m))
            Processor.start(mid)


SELFTEST_LOCK = threading.Lock()


def start_selftest():
    def go():
        if not SELFTEST_LOCK.acquire(blocking=False):
            return
        try:
            import selftest
            write_status({"selftest": {"version": VERSION, "running": True, "started": time.strftime("%H:%M:%S")}})
            selftest.run_and_record(sys.modules[__name__])
        finally:
            SELFTEST_LOCK.release()
    threading.Thread(target=go, daemon=True, name="selftest").start()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


def main():
    setup_logging()
    log.info("Movie Night %s starting (python %s)", VERSION, sys.version.split()[0])
    if not TOOLS.ok:
        log.error("ffmpeg/ffprobe not found. Looked in %s and PATH.", TOOLS_DIR)
    else:
        threading.Thread(target=TOOLS.detect, daemon=True).start()
    start_torrents()
    UPLOADS_MGR.load_partial()
    port = int(CONFIG.get("port", 8765))
    bind = os.environ.get("MOVIENIGHT_BIND", "0.0.0.0")
    httpd = None
    for p in [port] + list(range(port + 1, port + 10)):
        try:
            httpd = Server((bind, p), Handler)
            SERVER_PORT[0] = p
            break
        except OSError as e:
            log.warning("port %s unavailable: %s", p, e)
    if httpd is None:
        log.error("no free port")
        sys.exit(2)
    info = server_info()
    log.info("Upload page (phone): %s", info["upload_url"])
    log.info("Player (TV):         %s", info["tv_url"])
    write_status({"started": time.strftime("%Y-%m-%d %H:%M:%S")})
    threading.Thread(target=status_loop, daemon=True).start()
    threading.Thread(target=cleanup_loop, daemon=True).start()
    threading.Thread(target=resume_unfinished, daemon=True).start()
    prev = read_status().get("selftest") or {}
    if os.environ.get("MOVIENIGHT_SELFTEST") == "1" or "--selftest" in sys.argv or (
            prev.get("version") != VERSION and os.environ.get("MOVIENIGHT_NO_SELFTEST") != "1"):
        start_selftest()
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
