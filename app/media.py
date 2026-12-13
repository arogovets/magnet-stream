"""Probe a video and turn it into something every TV browser can play.

Strategy (decided per file from ffprobe):
  direct    - already MP4/MOV + H.264 8-bit <=1080p + AAC/MP3 stereo: served as-is.
  remux     - H.264 video is fine but container/audio is not: copy video, AAC audio,
              write a fast-start MP4 (takes a minute or two, no quality loss).
  transcode - anything else (HEVC/10-bit/4K/XviD/VP9/AV1/HDR...): encode H.264+AAC.
              Writes HLS segments first so the TV can start watching within seconds,
              then joins them into a fast-start MP4 for full seeking.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

log = logging.getLogger("movienight.media")

TEXT_SUB_CODECS = {
    "subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text", "subviewer",
    "subviewer1", "sami", "realtext", "stl", "pjs", "mpl2", "vplayer", "jacosub",
}
IMAGE_SUB_CODECS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub", "dvb_teletext"}
MP4_FORMATS = {"mov", "mp4", "m4a", "3gp", "3g2", "mj2"}
HLS_SEGMENT_SECONDS = 4

_POPEN_KW = {}
if os.name == "posix":
    _POPEN_KW["start_new_session"] = True  # so we can kill ffmpeg's whole group


def _tool_candidates(name: str, extra_dirs) -> list[str]:
    out = []
    exe = name + (".exe" if os.name == "nt" else "")
    for d in extra_dirs:
        if not d:
            continue
        p = Path(d) / exe
        if p.is_file() and os.access(p, os.X_OK):
            out.append(str(p))
    w = shutil.which(name)
    if w:
        out.append(w)
    return out


class Tools:
    """Locates ffmpeg/ffprobe and figures out which H.264 encoder works here."""

    def __init__(self, tools_dir: Path, cache_file: Path, config: dict | None = None):
        config = config or {}
        dirs = [config.get("ffmpeg_dir"), tools_dir / "ffmpeg", tools_dir / "bin", tools_dir]
        ff = _tool_candidates("ffmpeg", dirs)
        fp = _tool_candidates("ffprobe", dirs)
        self.ffmpeg = config.get("ffmpeg") or (ff[0] if ff else None)
        self.ffprobe = config.get("ffprobe") or (fp[0] if fp else None)
        self.cache_file = cache_file
        self.encoders: list[dict] = []
        self.filters: set[str] = set()
        self.version = ""
        self.lock = threading.Lock()

    @property
    def ok(self) -> bool:
        return bool(self.ffmpeg and self.ffprobe)

    def describe(self) -> dict:
        return {
            "ffmpeg": self.ffmpeg,
            "ffprobe": self.ffprobe,
            "version": self.version,
            "encoders": [e["name"] for e in self.encoders],
            "zscale": "zscale" in self.filters,
        }

    def detect(self, force: bool = False) -> None:
        """Test-encode one second with each candidate encoder; cache the result."""
        if not self.ok:
            return
        with self.lock:
            try:
                st = os.stat(self.ffmpeg)
                key = f"{self.ffmpeg}|{st.st_size}|{int(st.st_mtime)}"
            except OSError:
                key = self.ffmpeg
            if not force and self.cache_file.exists():
                try:
                    cached = json.loads(self.cache_file.read_text())
                    if cached.get("key") == key:
                        self.encoders = cached["encoders"]
                        self.filters = set(cached.get("filters", []))
                        self.version = cached.get("version", "")
                        return
                except Exception:
                    pass
            self.version = _run_text([self.ffmpeg, "-hide_banner", "-version"]).split("\n")[0]
            enc_list = _run_text([self.ffmpeg, "-hide_banner", "-encoders"])
            flt_list = _run_text([self.ffmpeg, "-hide_banner", "-filters"])
            self.filters = {m.group(1) for m in re.finditer(r"^\s*\S+\s+(\w+)\s", flt_list, re.M)}
            found = []
            for cand in _encoder_candidates():
                if not re.search(r"\b%s\b" % re.escape(cand["name"]), enc_list):
                    continue
                if _test_encoder(self.ffmpeg, cand):
                    found.append(cand)
                    log.info("encoder works: %s", cand["name"])
                else:
                    log.info("encoder not usable here: %s", cand["name"])
            self.encoders = found
            try:
                self.cache_file.write_text(json.dumps(
                    {"key": key, "encoders": found, "filters": sorted(self.filters), "version": self.version}))
            except OSError:
                pass


def _run_text(cmd, timeout=60) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return (r.stdout or b"").decode("utf-8", "replace") + (r.stderr or b"").decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        return str(e)


def _encoder_candidates() -> list[dict]:
    """Hardware encoders first (much faster), libx264 last (always works)."""
    c = []
    if os.path.exists("/dev/dri/renderD128"):
        c.append({
            "name": "h264_vaapi",
            "pre": ["-init_hw_device", "vaapi=va:/dev/dri/renderD128", "-filter_hw_device", "va"],
            "upload": "format=nv12,hwupload",
            "args": ["-c:v", "h264_vaapi", "-rc_mode", "VBR", "-b:v", "6M", "-maxrate", "9M",
                     "-profile:v", "high"],
        })
    c.append({
        "name": "h264_nvenc", "pre": [], "upload": "format=yuv420p",
        "args": ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "21", "-b:v", "0",
                 "-maxrate", "10M", "-bufsize", "20M", "-profile:v", "high", "-forced-idr", "1"],
    })
    c.append({
        "name": "h264_videotoolbox", "pre": [], "upload": "format=yuv420p",
        "args": ["-c:v", "h264_videotoolbox", "-b:v", "6M", "-maxrate", "9M", "-profile:v", "high"],
    })
    c.append({
        "name": "h264_qsv", "pre": [], "upload": "format=nv12",
        "args": ["-c:v", "h264_qsv", "-global_quality", "22", "-look_ahead", "0", "-profile:v", "high"],
    })
    c.append({
        "name": "libx264", "pre": [], "upload": "format=yuv420p",
        "args": ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-profile:v", "high",
                 "-level:v", "4.1", "-maxrate", "10M", "-bufsize", "20M"],
    })
    return c


def _test_encoder(ffmpeg: str, enc: dict) -> bool:
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", *enc["pre"],
           "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24", "-t", "1",
           "-vf", "scale=w='min(1920,iw)':h='min(1080,ih)':force_original_aspect_ratio=decrease"
                  ":force_divisible_by=2," + enc["upload"],
           *enc["args"], "-f", "mp4", "-y", os.devnull if os.name != "nt" else "NUL"]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=60)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


# --------------------------------------------------------------------------- probe

def probe(tools: Tools, path, input_opts: list[str] | None = None, timeout: float = 180) -> dict:
    """`path` may also be an http:// URL (a movie still arriving from the phone)."""
    cmd = [tools.ffprobe, "-v", "error", *(input_opts or []), "-print_format", "json", "-show_format",
           "-show_streams", str(path)]
    r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError("ffprobe could not read this file: " + r.stderr.decode("utf-8", "replace")[-400:])
    return json.loads(r.stdout.decode("utf-8", "replace"))


def _f(x, default=0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def _ratio(s: str | None) -> float:
    if not s or s in ("0:1", "N/A"):
        return 1.0
    m = re.match(r"(\d+)[:/](\d+)", s)
    if not m or int(m.group(2)) == 0 or int(m.group(1)) == 0:
        return 1.0
    return int(m.group(1)) / int(m.group(2))


def summarize(info: dict) -> dict:
    fmt = info.get("format", {})
    streams = info.get("streams", [])
    duration = _f(fmt.get("duration"))
    if duration <= 0:
        duration = max([_f(s.get("duration")) for s in streams] + [0])
    videos, audios, subs = [], [], []
    for s in streams:
        t = s.get("codec_type")
        tags = {k.lower(): v for k, v in (s.get("tags") or {}).items()}
        disp = s.get("disposition") or {}
        base = {
            "index": s.get("index"),
            "codec": (s.get("codec_name") or "").lower(),
            "lang": (tags.get("language") or "und").lower(),
            "title": tags.get("title") or "",
            "default": bool(disp.get("default")),
            "forced": bool(disp.get("forced")),
        }
        if t == "video" and not disp.get("attached_pic") and base["codec"] not in ("mjpeg", "png", "bmp"):
            fr = s.get("avg_frame_rate") or s.get("r_frame_rate") or "0/1"
            num, _, den = fr.partition("/")
            fps = _f(num) / _f(den, 1.0) if _f(den, 1.0) else 0.0
            if fps <= 0 or fps > 240:
                num, _, den = (s.get("r_frame_rate") or "24/1").partition("/")
                fps = _f(num) / (_f(den, 1.0) or 1.0)
            base.update({
                "width": int(s.get("width") or 0),
                "height": int(s.get("height") or 0),
                "pix_fmt": s.get("pix_fmt") or "",
                "profile": s.get("profile") or "",
                "level": s.get("level"),
                "fps": round(fps, 3),
                "sar": _ratio(s.get("sample_aspect_ratio")),
                "field_order": s.get("field_order") or "progressive",
                "color_transfer": s.get("color_transfer") or "",
                "color_primaries": s.get("color_primaries") or "",
                "bit_depth": 10 if re.search(r"(10|12)(le|be)$", s.get("pix_fmt") or "") else 8,
            })
            videos.append(base)
        elif t == "audio":
            title = (tags.get("title") or "").lower()
            base.update({
                "channels": int(s.get("channels") or 2),
                "sample_rate": int(_f(s.get("sample_rate"), 48000)),
                "profile": s.get("profile") or "",
                "commentary": bool(disp.get("comment")) or "comment" in title or "коммент" in title,
                "descriptive": bool(disp.get("visual_impaired")) or "descript" in title,
            })
            audios.append(base)
        elif t == "subtitle":
            base["text"] = base["codec"] in TEXT_SUB_CODECS
            subs.append(base)
    return {
        "format": fmt.get("format_name", ""),
        "duration": duration,
        "size": int(_f(fmt.get("size"))),
        "bitrate": int(_f(fmt.get("bit_rate"))),
        "video": videos,
        "audio": audios,
        "subtitles": subs,
    }


def pick_audio(summary: dict) -> dict | None:
    a = summary["audio"]
    if not a:
        return None
    for s in a:
        if s["default"]:
            return s
    return a[0]


# ------------------------------------------------------------------ audio languages

_LANGS = {  # canonical ISO 639-2/T code: (other codes, English name)
    "eng": ("en english", "English"), "fra": ("fr fre french", "French"), "rus": ("ru russian", "Russian"),
    "ara": ("ar arabic", "Arabic"), "spa": ("es spanish", "Spanish"), "deu": ("de ger german", "German"),
    "ita": ("it italian", "Italian"), "por": ("pt portuguese", "Portuguese"), "jpn": ("ja japanese", "Japanese"),
    "kor": ("ko korean", "Korean"), "zho": ("zh chi chinese cmn mandarin", "Chinese"), "yue": ("cantonese", "Cantonese"),
    "hin": ("hi hindi", "Hindi"), "ind": ("id in indonesian bahasa", "Indonesian"), "msa": ("ms may malay", "Malay"),
    "tur": ("tr turkish", "Turkish"), "ukr": ("uk ukrainian", "Ukrainian"), "pol": ("pl polish", "Polish"),
    "nld": ("nl dut dutch", "Dutch"), "swe": ("sv swedish", "Swedish"), "nor": ("no nob nno norwegian", "Norwegian"),
    "dan": ("da danish", "Danish"), "fin": ("fi finnish", "Finnish"), "ces": ("cs cze czech", "Czech"),
    "ell": ("el gre greek", "Greek"), "heb": ("he hebrew", "Hebrew"), "fas": ("fa per persian farsi", "Persian"),
    "tha": ("th thai", "Thai"), "vie": ("vi vietnamese", "Vietnamese"), "hun": ("hu hungarian", "Hungarian"),
    "ron": ("ro rum romanian", "Romanian"), "tam": ("ta tamil", "Tamil"), "tel": ("te telugu", "Telugu"),
    "kat": ("ka geo georgian", "Georgian"), "srp": ("sr serbian", "Serbian"), "hrv": ("hr croatian", "Croatian"),
}
_ALIAS = {alias: code for code, (aliases, _) in _LANGS.items() for alias in aliases.split() + [code]}


def lang_code(tag: str | None) -> str:
    """'fre', 'fr', 'French' -> 'fra'; unknown tags come back lower-cased; nothing -> 'und'."""
    t = (tag or "").strip().lower()
    return _ALIAS.get(t, t or "und")


def lang_name(code: str) -> str:
    return _LANGS.get(lang_code(code), ("", ""))[1]


_ORIGINAL_WORDS = ("original", "оригинал", "orig.", "vo ", "v.o.", "original audio")


_DUB_WORDS = re.compile(r"(dub|mvo|dvo|avo|дубляж|дублир|многоголос|двухголос|одноголос|закадров|\bvo\b)", re.I)


def guess_untagged(tracks: list[dict], release_name: str, original_langs: list[str] | None) -> list[dict]:
    """Files like AVI can't say which audio track is which. Releases from Russian trackers name their audio in
    file order, e.g. 'Dub (Movie Dubbing) + Original': dubs first, the original last. Follow that for the
    tracks nothing else identified (no tag, not heard clearly), and name the dubs as such, as long as what
    is known about the tracks fits that order."""
    if len(tracks) < 2:
        return tracks
    name = release_name or ""
    low = name.lower()
    if not _DUB_WORDS.search(name) or not ("+" in name or "original" in low or "оригинал" in low):
        return tracks
    orig = lang_code((original_langs or ["eng"])[0])
    codes = [lang_code(a["lang"]) for a in tracks]
    if codes[-1] not in ("und", orig) or (orig != "und" and orig in codes[:-1]):
        return tracks  # what is known doesn't fit "dubs first, the original last"
    russian = bool(re.search(r"[а-яё]", low))
    out = [dict(a) for a in tracks]
    for a, code in zip(out[:-1], codes[:-1]):
        if code == "und":
            a.update(lang="rus" if russian else "und", guessed=True)
        a["title"] = a.get("title") or "dub"
    if codes[-1] == "und":
        out[-1].update(lang=orig, title=out[-1].get("title") or "Original", guessed=True)
    return out


def audio_label(a: dict, original: bool = False, position: int | None = None) -> str:
    name = lang_name(a["lang"])
    title = (a.get("title") or "").strip()
    parts = [name or title or (f"Track {position + 1}" if position is not None else "Track")]
    if title and title.lower() != name.lower() and (name or not parts[0] == title):
        parts.append(title[:30])
    if original:
        parts.append("original")
    ch = a.get("channels") or 2
    parts.append({1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}.get(ch, f"{ch} ch"))
    return " · ".join(dict.fromkeys(p for p in parts if p))


def default_audio(tracks: list[dict], original_langs: list[str] | None = None) -> int:
    """Which audio track to start with: the film's original language, else one labelled "original",
    else English, else the file's own default. Commentary / audio description only as a last resort."""
    if not tracks:
        return 0
    normal = [i for i, a in enumerate(tracks) if not a.get("commentary") and not a.get("descriptive")] or \
        list(range(len(tracks)))
    want = [lang_code(x) for x in (original_langs or [])]
    for code in want:
        for i in normal:
            if lang_code(tracks[i]["lang"]) == code:
                return i
    for i in normal:
        title = f" {(tracks[i].get('title') or '').lower()} "
        if any(w in title for w in _ORIGINAL_WORDS):
            return i
    for i in normal:
        if lang_code(tracks[i]["lang"]) == "eng":
            return i
    for i in normal:
        if tracks[i].get("default"):
            return i
    return normal[0]


def plan(summary: dict) -> dict:
    """Decide how to make this file playable in a TV browser."""
    v = summary["video"][0] if summary["video"] else None
    a = pick_audio(summary)
    reasons = []
    fmts = set(summary["format"].split(","))
    in_mp4 = bool(fmts & MP4_FORMATS)

    v_ok = False
    if v is None:
        reasons.append("no video stream")
    else:
        if v["codec"] != "h264":
            reasons.append(f"video is {v['codec'].upper()}, TVs need H.264")
        elif v["pix_fmt"] not in ("yuv420p", "yuvj420p"):
            reasons.append(f"video is {v['pix_fmt']} (10-bit or 4:4:4), TVs need 8-bit 4:2:0")
        elif v["width"] > 1920 or v["height"] > 1088:
            reasons.append(f"video is {v['width']}x{v['height']}, scaling to 1080p")
        elif v["field_order"] not in ("progressive", "unknown", ""):
            reasons.append("video is interlaced")
        elif v["color_transfer"] in ("smpte2084", "arib-std-b67"):
            reasons.append("video is HDR")
        else:
            v_ok = True

    a_ok = a is None or (a["codec"] in ("aac", "mp3") and a["channels"] <= 2
                         and "HE" not in (a["profile"] or "").upper().replace("-", ""))
    if a is not None and not a_ok:
        reasons.append(f"audio is {a['codec'].upper()} {a['channels']}ch, converting to AAC stereo")
    first_audio = not summary["audio"] or a is summary["audio"][0]

    # Several audio tracks (dub, original, English...): all of them go into the TV stream so the
    # language can be switched on the TV. A browser can't switch tracks inside a plain MP4.
    streams = [s for s in summary["audio"]][:6]
    multi = len(streams) > 1
    if multi:
        reasons.append(f"{len(streams)} audio tracks: all kept, switchable on the TV")
    if v_ok and a_ok and in_mp4 and first_audio and not multi:
        mode = "direct"
    elif v_ok:
        mode = "remux"
        if not in_mp4:
            reasons.append(f"container is {summary['format'].split(',')[0].upper()}, repackaging as MP4")
    else:
        mode = "transcode"
    return {
        "mode": mode,
        "video_index": v["index"] if v else None,
        "audio_index": a["index"] if a else None,
        "audio_copy": bool(a is not None and a_ok and not multi),
        "multi_audio": multi,
        "audio_streams": [s["index"] for s in streams] if multi else [],
        "reasons": reasons,
    }


# ------------------------------------------------------------------ conversions

class Job:
    """Runs one ffmpeg command, parsing -progress output."""

    def __init__(self, cmd: list[str], duration: float, cwd: Path, on_progress=None, log_path: Path | None = None,
                 stall_ok=None):
        self.cmd = cmd
        self.stall_ok = stall_ok  # returns True while a pause is expected (waiting for the phone)
        self.duration = max(duration, 0.001)
        self.cwd = cwd
        self.on_progress = on_progress
        self.log_path = log_path
        self.proc: subprocess.Popen | None = None
        self.out_time = 0.0
        self.speed = 0.0
        self.cancelled = False
        self.last_update = time.time()

    def run(self, stall_timeout: float = 180) -> int:
        log.info("ffmpeg: %s", " ".join(self.cmd))
        logf = open(self.log_path, "ab") if self.log_path else subprocess.DEVNULL
        try:
            self.proc = subprocess.Popen(self.cmd, cwd=str(self.cwd), stdout=subprocess.PIPE,
                                         stderr=logf, stdin=subprocess.DEVNULL, **_POPEN_KW)
            watchdog = threading.Thread(target=self._watch, args=(stall_timeout,), daemon=True)
            watchdog.start()
            assert self.proc.stdout is not None
            for raw in self.proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                k, _, val = line.partition("=")
                if k in ("out_time_us", "out_time_ms"):
                    us = _f(val, -1)
                    if us >= 0:
                        self.out_time = us / 1e6
                        self.last_update = time.time()
                elif k == "speed":
                    sp = _f(val.rstrip("x"), 0)
                    if sp > 0:
                        self.speed = sp
                elif k == "progress":
                    self.last_update = time.time()
                    if self.on_progress:
                        self.on_progress(self.progress(), self.eta())
            return self.proc.wait()
        finally:
            if self.log_path:
                logf.close()

    def _watch(self, stall_timeout):
        while self.proc and self.proc.poll() is None:
            time.sleep(5)
            if self.stall_ok and self.stall_ok():
                self.last_update = time.time()
                continue
            if time.time() - self.last_update > stall_timeout:
                log.warning("ffmpeg made no progress for %ss, stopping it", stall_timeout)
                self.kill()
                return

    def progress(self) -> float:
        return max(0.0, min(1.0, self.out_time / self.duration))

    def eta(self) -> float | None:
        if self.speed <= 0:
            return None
        return max(0.0, (self.duration - self.out_time) / self.speed)

    def kill(self):
        p = self.proc
        if not p or p.poll() is not None:
            return
        try:
            if os.name == "posix":
                os.killpg(p.pid, signal.SIGTERM)
            else:
                p.terminate()
            p.wait(timeout=10)
        except Exception:  # noqa: BLE001
            try:
                p.kill()
            except Exception:  # noqa: BLE001
                pass

    def cancel(self):
        self.cancelled = True
        self.kill()


def _base_cmd(tools: Tools) -> list[str]:
    return [tools.ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "warning",
            "-progress", "pipe:1", "-nostats"]


def _input_opts(summary: dict) -> list[str]:
    fmt = summary["format"]
    if any(x in fmt for x in ("avi", "mpegts", "mpeg", "vob", "flv", "asf")):
        return ["-fflags", "+genpts"]
    return []


def audio_args(p: dict) -> list[str]:
    if p["audio_index"] is None:
        return ["-an"]
    if p["audio_copy"]:
        return ["-c:a", "copy"]
    return ["-c:a", "aac", "-b:a", "192k", "-ac", "2", "-ar", "48000"]


def remux_cmd(tools: Tools, src: Path, p: dict, summary: dict, out: str) -> list[str]:
    cmd = _base_cmd(tools) + _input_opts(summary) + ["-i", str(src)]
    if p["video_index"] is not None:
        cmd += ["-map", f"0:{p['video_index']}"]
    if p["audio_index"] is not None:
        cmd += ["-map", f"0:{p['audio_index']}"]
    cmd += ["-c:v", "copy", *audio_args(p), "-sn", "-dn", "-map_chapters", "-1",
            "-movflags", "+faststart", "-f", "mp4", out]
    return cmd


def video_filters(summary: dict, tools: Tools, upload: str) -> str:
    v = summary["video"][0]
    f = []
    if v["field_order"] not in ("progressive", "unknown", ""):
        f.append("bwdif=mode=send_frame:parity=auto:deint=interlaced")
    if abs(v["sar"] - 1.0) > 0.01:
        f.append("scale=w='trunc(iw*sar/2)*2':h=ih,setsar=1")
    f.append("scale=w='min(1920,iw)':h='min(1080,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2")
    if v["color_transfer"] in ("smpte2084", "arib-std-b67") and "zscale" in tools.filters and "tonemap" in tools.filters:
        f.append("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
                 "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv")
    f.append(upload)
    return ",".join(f)


def _hls_out(p: dict | None = None, summary: dict | None = None) -> list[str]:
    common = ["-sn", "-dn", "-map_chapters", "-1",
              "-f", "hls", "-hls_time", str(HLS_SEGMENT_SECONDS), "-hls_list_size", "0",
              "-hls_playlist_type", "event", "-hls_flags", "independent_segments+temp_file", "-hls_segment_type", "mpegts"]
    if not (p and p.get("multi_audio")):
        return common + ["-hls_segment_filename", "hls/seg_%05d.ts", "hls/index.m3u8"]
    # one video playlist plus one playlist per audio track, tied together by master.m3u8
    by_index = {a["index"]: a for a in (summary or {}).get("audio", [])}
    parts = ["v:0,agroup:aud,name:v"]
    for n, idx in enumerate(p["audio_streams"]):
        lang = re.sub(r"[^a-z]", "", lang_code(by_index.get(idx, {}).get("lang")))[:3] or "und"
        parts.append(f"a:{n},agroup:aud,name:a{n},language:{lang}" + (",default:yes" if n == 0 else ""))
    return common + ["-master_pl_name", "master.m3u8", "-var_stream_map", " ".join(parts),
                     "-hls_segment_filename", "hls/%v_%05d.ts", "hls/%v.m3u8"]


def hls_playlist(p: dict) -> str:
    """The playlist whose segments show how far the conversion got (the video one)."""
    return "v.m3u8" if p.get("multi_audio") else "index.m3u8"


def hls_entry(p: dict) -> str:
    """What the TV loads: the master playlist when there are several audio tracks."""
    return "master.m3u8" if p.get("multi_audio") else "index.m3u8"


def _map_audio(p: dict) -> list[str]:
    if p.get("multi_audio"):
        return [x for idx in p["audio_streams"] for x in ("-map", f"0:{idx}")]
    return ["-map", f"0:{p['audio_index']}"] if p["audio_index"] is not None else []


def remux_hls_cmd(tools: Tools, src, p: dict, summary: dict, extra_in=()) -> list[str]:
    """H.264 that only needs repackaging, written as HLS so the TV can start while the file is still arriving."""
    cmd = _base_cmd(tools) + _input_opts(summary) + list(extra_in) + ["-i", str(src)]
    cmd += ["-map", f"0:{p['video_index']}"] + _map_audio(p)
    return cmd + ["-c:v", "copy", *audio_args(p)] + _hls_out(p, summary)


def transcode_hls_cmd(tools: Tools, src, p: dict, summary: dict, enc: dict, extra_in=()) -> list[str]:
    v = summary["video"][0]
    fps = v["fps"] if 0 < v["fps"] <= 120 else 24
    gop = max(12, int(round(fps * HLS_SEGMENT_SECONDS)))
    cmd = _base_cmd(tools) + list(enc["pre"]) + _input_opts(summary) + list(extra_in) + ["-i", str(src)]
    cmd += ["-map", f"0:{p['video_index']}"] + _map_audio(p)
    cmd += ["-vf", video_filters(summary, tools, enc["upload"]), *enc["args"],
            "-g", str(gop), "-force_key_frames", f"expr:gte(t,n_forced*{HLS_SEGMENT_SECONDS})"]
    if enc["name"] == "libx264":
        cmd += ["-pix_fmt", "yuv420p"]
    cmd += audio_args({**p, "audio_copy": False})
    return cmd + _hls_out(p, summary)


def hls_to_mp4_cmd(tools: Tools, out: str) -> list[str]:
    return _base_cmd(tools) + ["-i", "hls/index.m3u8", "-map", "0", "-c", "copy",
                               "-movflags", "+faststart", "-f", "mp4", out]


def count_segments(playlist: Path) -> int:
    try:
        return playlist.read_text(errors="replace").count("#EXTINF")
    except OSError:
        return 0


# ---------------------------------------------------------- embedded subtitles

def extract_text_subs(tools: Tools, src: Path, streams: list[dict], outdir: Path, timeout=900) -> dict:
    """One pass over the file, writing every text subtitle stream. Returns {index: path}."""
    todo = [s for s in streams if s.get("text")][:12]
    if not todo:
        return {}
    outdir.mkdir(parents=True, exist_ok=True)
    cmd = [tools.ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-i", str(src)]
    outs = {}
    for s in todo:
        if s["codec"] in ("ass", "ssa"):
            path = outdir / f"embedded_{s['index']}.ass"
            cmd += ["-map", f"0:{s['index']}", "-c:s", "copy", "-f", "ass", str(path)]
        else:
            path = outdir / f"embedded_{s['index']}.srt"
            cmd += ["-map", f"0:{s['index']}", "-c:s", "srt", "-f", "srt", str(path)]
        outs[s["index"]] = path
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
        if r.returncode != 0:
            log.warning("subtitle extraction: %s", r.stderr.decode("utf-8", "replace")[-500:])
    except subprocess.TimeoutExpired:
        log.warning("subtitle extraction timed out")
    return {i: p for i, p in outs.items() if p.exists() and p.stat().st_size > 0}
