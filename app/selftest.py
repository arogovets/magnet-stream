"""End-to-end self-test that runs on the computer itself after install.

Makes a short HEVC + 5.1 test movie with embedded English and Russian subtitles, pushes it
through the real pipeline (convert -> HLS -> MP4, subtitle -> WebVTT), checks HTTP
Range serving over the LAN address, and checks the online subtitle sources and the
auto-sync tool. Results land in status.json ("selftest") and /api/selftest.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import traceback
import urllib.request
from pathlib import Path

SRT_EN = """1
00:00:02,000 --> 00:00:05,000
Good evening. This is a subtitle test.

2
00:00:06,000 --> 00:00:09,500
If you can read this, the subtitles work.

3
00:00:11,000 --> 00:00:14,000
How are you? I don't know what is going on.

4
00:00:15,000 --> 00:00:19,000
We have to go now, before they come.

5
00:00:20,000 --> 00:00:24,000
Don't worry, everything will be fine.

6
00:00:25,000 --> 00:00:29,000
Thank you for watching this film with us.

7
00:00:30,000 --> 00:00:34,000
This is the last line of the subtitle test.
"""

SRT_RU = """1
00:00:02,000 --> 00:00:05,000
Добрый вечер. Это проверка субтитров.

2
00:00:06,000 --> 00:00:09,500
Если ты можешь это прочитать, субтитры работают.

3
00:00:11,000 --> 00:00:14,000
Как дела? Я не знаю, что происходит.

4
00:00:15,000 --> 00:00:19,000
Нам надо уходить сейчас, пока они не пришли.

5
00:00:20,000 --> 00:00:24,000
Не волнуйся, всё будет хорошо.

6
00:00:25,000 --> 00:00:29,000
Спасибо, что смотрите этот фильм вместе с нами.

7
00:00:30,000 --> 00:00:34,000
Это последняя строка проверки субтитров.
"""


def _http(url, headers=None, timeout=10, data=None, method=None, limit=2048):
    req = urllib.request.Request(url, headers=headers or {}, data=data, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, dict(r.headers), r.read(limit)


_SAY_VOICES = {"en": ["Samantha", "Alex", "Daniel", "Karen", "Moira"], "fr": ["Thomas", "Amélie", "Amelie"],
               "ru": ["Milena", "Yuri"]}
_NOVELTY = {"Albert", "Bad News", "Bahh", "Bells", "Boing", "Bubbles", "Cellos", "Good News", "Jester", "Organ",
            "Superstar", "Trinoids", "Whisper", "Wobble", "Zarvox", "Junior", "Ralph", "Fred", "Kathy"}
_voice_cache: dict = {}


def _say_voice(lang: str):
    """A macOS `say` voice for this language (None when none is installed)."""
    if lang not in _voice_cache:
        import re
        out = subprocess.run(["say", "-v", "?"], capture_output=True, text=True, timeout=30).stdout
        found = [(m.group(1).strip(), m.group(2)) for m in
                 (re.match(r"^(.*?)\s+([a-z]{2,3}_[A-Z0-9]{2,3})\s+#", line) for line in out.splitlines()) if m]
        names = [n for n, loc in found if loc.split("_")[0] == lang and n not in _NOVELTY]
        _voice_cache[lang] = next((v for v in _SAY_VOICES.get(lang, []) if v in names), names[0] if names else None)
    return _voice_cache[lang]


def speak(text: str, lang: str, wav: Path, ffmpeg: str) -> bool:
    """Test speech as a WAV file: espeak-ng (Linux) or the Mac's built-in `say`."""
    if shutil.which("espeak-ng"):
        # a short relative file name: espeak-ng can't write to long paths
        r = subprocess.run(["espeak-ng", "-v", lang, "-s", "160", "-w", wav.name, text], cwd=str(wav.parent),
                           capture_output=True, timeout=120)
        return r.returncode == 0 and wav.exists()
    if shutil.which("say") and _say_voice(lang):
        aiff = wav.with_suffix(".aiff")
        r = subprocess.run(["say", "-v", _say_voice(lang), "-r", "170", "-o", str(aiff), text],
                           capture_output=True, timeout=180)
        if r.returncode or not aiff.exists():
            return False
        r = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(aiff), "-ac", "1",
                            "-ar", "22050", "-c:a", "pcm_s16le", str(wav)], capture_output=True, timeout=120)
        return r.returncode == 0 and wav.exists()
    return False


def lan_check(info: dict, platform: str | None = None, bind: str | None = None, http=None):
    """Does the server answer on its network address (what the TV uses)? Returns (passed, detail, base URL
    for the next checks). macOS 15+ doesn't let a background service open connections to the local
    network, not even to its own address, while connections coming in from the TV and the phone are
    allowed (Apple TN3179). There, a refused self-connection only means "listen on all networks"
    can't be tested from inside; the installer tests the address from Terminal instead."""
    platform = platform or sys.platform
    bind = bind if bind is not None else os.environ.get("MOVIENIGHT_BIND", "0.0.0.0")
    http = http or _http
    base = f"http://{info['ips'][0]}:{info['port']}"
    try:
        st, _, _ = http(base + "/api/health")
        return st == 200, base, base
    except Exception as e:  # noqa: BLE001
        if platform == "darwin":
            if bind != "0.0.0.0":
                return False, f"{base}: only listening on {bind}", f"http://127.0.0.1:{info['port']}"
            return True, (f"{base}: listening on all networks; macOS doesn't let a background service connect to "
                          f"its own address ({e}), the installer checks it from Terminal"), f"http://127.0.0.1:{info['port']}"
        return False, f"{base}: {e}", base


def line_sync_check(srv, work: Path):
    """Speak the test lines (espeak-ng or say) at known times, give the subtitles a wrong and sloppy
    timing, and check that sync.py puts the lines back where they are spoken."""
    import random
    import wave

    import numpy as np
    import sync
    if not speak("Hello.", "en", work / "say.wav", srv.TOOLS.ffmpeg):
        return True, "skipped: no espeak-ng or say on this computer to make test speech"
    random.seed(3)
    rate, lines = 16000, [c[2].replace("\n", " ") for c in srv.subs.parse_srt_like(SRT_EN)] * 4
    track, truth, t = np.zeros(rate * 150, dtype=np.float32), [], 3.0
    for text in lines:
        if not speak(text, "en", work / "say.wav", srv.TOOLS.ffmpeg):
            return False, f"couldn't make test speech for {text!r}"
        with wave.open(str(work / "say.wav")) as w:
            a = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
            sr = w.getframerate()
        a = np.interp(np.linspace(0, len(a) - 1, int(len(a) * rate / sr)), np.arange(len(a)), a)
        nz = np.flatnonzero(np.abs(a) > 0.01)
        a = a[nz[0]:nz[-1] + 1]
        if t + len(a) / rate > 145:
            break
        track[int(t * rate):int(t * rate) + len(a)] += 0.6 * a
        truth.append((t, t + len(a) / rate + 0.2, text))
        t += len(a) / rate + random.uniform(0.4, 2.5)
    track += np.random.default_rng(3).normal(0, 0.004, len(track)).astype(np.float32)
    path = work / "speech.wav"
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes((np.clip(track, -1, 1) * 32767).astype(np.int16).tobytes())
    late = [(s + 2.6 + random.gauss(0, 0.25), e + 2.6, x) for s, e, x in truth]
    fixed, rep = sync.align(late, sync.speech_map(srv.TOOLS.ffmpeg, path))
    err = [abs(f[0] + sync.LEAD - s[0]) for f, s in zip(fixed, truth)]
    good = sum(e <= 0.3 for e in err) / len(err)
    return good >= 0.85, f"{good:.0%} of {len(err)} lines start within 0.3 s of the spoken line " \
                         f"(were 2.6 s late); median error {sorted(err)[len(err) // 2]:.2f} s"


def audio_tracks_check(srv, work: Path):
    """A film with a Russian dub (default), English and French 'Original' tracks: all three must be in the TV
    stream, French must start when French is the original language, English when nothing is known."""
    media, f = srv.media, work / "voices.mkv"
    r = subprocess.run([srv.TOOLS.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24",
                        *[x for hz in (300, 600, 900) for x in ("-f", "lavfi", "-i", f"sine=frequency={hz}")],
                        "-t", "8", "-map", "0:v", "-map", "1:a", "-map", "2:a", "-map", "3:a",
                        "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "ac3",
                        "-metadata:s:a:0", "language=rus", "-metadata:s:a:0", "title=Дубляж",
                        "-metadata:s:a:1", "language=eng", "-metadata:s:a:2", "language=fre",
                        "-disposition:a:0", "default", "-disposition:a:1", "0", "-disposition:a:2", "0", str(f)],
                       capture_output=True, text=True, timeout=120)
    if r.returncode:
        return False, r.stderr[-300:]
    summary = media.summarize(media.probe(srv.TOOLS, f))
    p = media.plan(summary)
    out = work / "voices"
    shutil.rmtree(out, ignore_errors=True)
    (out / "hls").mkdir(parents=True)
    r = subprocess.run(media.remux_hls_cmd(srv.TOOLS, f, p, summary), cwd=str(out), capture_output=True, timeout=120)
    master = (out / "hls" / "master.m3u8").read_text() if (out / "hls" / "master.m3u8").exists() else ""
    langs = [m for m in ("rus", "eng", "fra") if f'LANGUAGE="{m}"' in master]
    tracks = summary["audio"]
    when_french = media.lang_code(tracks[media.default_audio(tracks, ["fre"])]["lang"])
    when_unknown = media.lang_code(tracks[media.default_audio(tracks, [])]["lang"])
    good = p.get("multi_audio") and len(langs) == 3 and when_french == "fra" and when_unknown == "eng"
    return bool(good), f"{len(langs)} switchable audio tracks in the TV stream ({', '.join(langs)}); starts with " \
                       f"{when_french} for a French film, {when_unknown} when the original language is unknown"


def audio_language_check(srv, work: Path):
    """Two unlabelled audio tracks, French and English speech: listening must tell which is which.
    (espeak's French and English voices are recognisable; its Russian voice is too robotic for a test.)"""
    import langid
    if not langid.available():
        return False, "faster-whisper isn't installed"
    texts = {"fr": "Bonsoir. Ce soir nous regardons un nouveau film. C'est l'histoire d'une famille qui cherche la "
                   "vérité sur son passé. La mère a laissé des lettres à ses enfants, et ils partent pour un long voyage. ",
             "en": "Good evening. Tonight we are watching a new film. It is a story about a family looking for the "
                   "truth about their past. Their mother left them letters, and they set out on a long journey. "}
    parts = []
    for lang, text in texts.items():
        wav = work / f"say_{lang}.wav"
        if not speak(text * 6, lang, wav, srv.TOOLS.ffmpeg):
            return True, f"skipped: no {lang} voice (espeak-ng or say) on this computer to make test speech"
        parts.append(wav)
    mka = work / "two_languages.mka"
    r = subprocess.run([srv.TOOLS.ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(parts[0]), "-i",
                        str(parts[1]), "-map", "0:a", "-map", "1:a", "-c:a", "aac", "-t", "150", str(mka)],
                       capture_output=True, text=True, timeout=120)
    if r.returncode:
        return False, r.stderr[-300:]
    found = langid.detect(srv.TOOLS.ffmpeg, mka, [], [0, 1], 150.0, srv.TOOLS_DIR / "whisper")
    got = [srv.media.lang_code(found.get(i, {}).get("lang")) for i in (0, 1)]
    sure = all(found.get(i, {}).get("p", 0) >= 0.6 for i in (0, 1))
    return got == ["fra", "eng"] and sure, "heard " + ", ".join(
        f"track {i + 1}: {got[i]} ({found.get(i, {}).get('p', 0):.0%})" for i in (0, 1))


def release_names_check(srv):
    """An AVI from a Russian tracker has no language tags. With one track heard as English (or none heard
    clearly), the release name 'Dub (...) + Original' must still name the other one the Russian dub."""
    m = srv.media
    rel = "Клэйфейс / Clayface [2026, WEB-DLRip] Dub (Movie Dubbing) + Original"
    got = []
    for second in ("eng", "und"):
        tracks = m.guess_untagged([{"index": 1, "lang": "und", "channels": 6},
                                   {"index": 2, "lang": second, "channels": 6}], rel, ["eng"])
        got.append([m.audio_label(a, original=(m.lang_code(a["lang"]) == "eng" and "orig" not in
                                               (a.get("title") or "").lower()), position=i)
                    for i, a in enumerate(tracks)])
    want = [["Russian · dub · 5.1", "English · original · 5.1"], ["Russian · dub · 5.1", "English · Original · 5.1"]]
    return got == want, " | ".join(" / ".join(x) for x in got)


def episodes_check(srv):
    """A season pack: its episodes in order, the sample left out; a film is no episode; a file called just
    "05.mkv" takes its series and season from the torrent's name."""
    files = [(0, "Show.Name.S01.1080p/Show.Name.S01E02.1080p.WEB.mkv", 900 << 20),
             (1, "Show.Name.S01.1080p/Show.Name.S01E01.1080p.WEB.mkv", 910 << 20),
             (2, "Show.Name.S01.1080p/Sample/show.name.s01e01.sample.mkv", 20 << 20),
             (3, "Show.Name.S01.1080p/Show.Name.S01E10.1080p.WEB.mkv", 880 << 20)]

    class Pack:
        uid, name = "f" * 16, "Show.Name.S01.1080p.WEB"
    order = [srv.ep_label(info) for _, info in srv.TorrentHooks().pick_files(Pack(), files)]
    film = srv.subs.episode_of("Incendies.2010.1080p.BluRay.x264.mkv")
    bare = srv.subs.episode_of("05.mkv", "Severance Season 2 1080p")
    bare_t = bare and (bare["title"], bare["season"], bare["episode"])
    return (order == ["S01E01", "S01E02", "S01E10"] and film is None and bare_t == ("Severance", 2, 5),
            f"season pack: {order}; a film: {film}; '05.mkv' in 'Severance Season 2': {bare_t}")


def stream_check(srv, base: str, work: Path):
    """Send an MP4 whose index is at the end the way the phone page does (index first, then the start)
    and check that the TV could start before the upload finished, and that a read of a part that
    hasn't arrived yet waits and then gets exactly the right bytes."""
    import threading
    mp4 = work / "stream.mp4"
    r = subprocess.run([srv.TOOLS.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24", "-f", "lavfi", "-i", "sine=frequency=550",
                        "-t", "30", "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "1500k", "-c:a", "aac", "-b:a", "96k",
                        str(mp4)], capture_output=True, text=True, timeout=180)
    if r.returncode:
        return False, r.stderr[-300:]
    data = mp4.read_bytes()
    pos, moov = 0, None
    while pos + 8 <= len(data):
        size, typ = int.from_bytes(data[pos:pos + 4], "big"), data[pos + 4:pos + 8]
        if size == 1:
            size = int.from_bytes(data[pos + 8:pos + 16], "big")
        if typ == b"moov":
            moov = (pos, min(len(data), pos + size))
            break
        if size < 8:
            break
        pos += size
    if not moov or moov[0] < len(data) // 2:
        return False, "test file doesn't have its index at the end"
    js = {"Content-Type": "application/json"}
    body = json.dumps({"name": "MovieNight.Streamtest.mp4", "size": len(data), "lastModified": int(time.time() * 1000),
                       "selftest": True}).encode()
    uid = json.loads(_http(base + "/api/upload/init", js, 30, body, "POST")[2])["uid"]
    try:
        def put(a, b):
            _http(f"{base}/api/upload/{uid}?offset={a}", {"Content-Type": "application/octet-stream"}, 60,
                  data[a:b], "PUT")
        put(*moov)  # the index first, like the phone page
        sent = {"bytes": moov[1] - moov[0], "done_at": None}

        def phone():  # then the movie from the start, at about the speed of a phone on Wi-Fi
            pos = 0
            while pos < moov[0]:
                end = min(moov[0], pos + (256 << 10))
                put(pos, end)
                sent["bytes"] += end - pos
                pos = end
                time.sleep(0.15)
            if moov[1] < len(data):
                put(moov[1], len(data))
            sent["done_at"] = time.time()

        t0 = time.time()
        threading.Thread(target=phone, daemon=True).start()
        got, at = {}, len(data) // 2  # a part the phone hasn't sent yet: reading it has to wait

        def tv_read():
            try:
                st, h, b = _http(f"{base}/media/{uid}/original", {"Range": f"bytes={at}-{at + 65535}"}, 60, limit=65536)
                got.update(status=st, ok=b == data[at:at + 65536])
            except Exception as e:  # noqa: BLE001
                got.update(status=str(e), ok=False)
            got["after"] = time.time() - t0

        reader = threading.Thread(target=tv_read, daemon=True)
        reader.start()
        ready_after = ready_bytes = None
        while time.time() - t0 < 90 and sent["done_at"] is None:
            if ready_after is None and ((srv.STORE.get(uid) or {}).get("playback") or {}).get("ready"):
                ready_after, ready_bytes = time.time() - t0, sent["bytes"]
            time.sleep(0.1)
        reader.join(30)
        fin = json.loads(_http(f"{base}/api/upload/{uid}/finish", js, 30, b"{}", "POST")[2])
        early = ready_after is not None and ready_bytes < len(data) * 0.6
        waited_ok = bool(got.get("ok")) and got.get("after", 0) > 0.5
        passed = bool(early and waited_ok and fin.get("movie_id") == uid)
        return passed, (f"playable after {ready_after:.1f}s with {ready_bytes / 1e6:.1f} of {len(data) / 1e6:.1f} MB "
                        f"received" if ready_after is not None else "not playable before the upload finished") + \
            f"; a read ahead of the upload waited {got.get('after', 0):.1f}s and got the right bytes: " \
            f"{bool(got.get('ok'))} ({got.get('status')})"
    finally:
        srv.UPLOADS_MGR.discard(uid)
        srv.STORE.delete(uid)


def run(srv) -> dict:
    res: dict = {"version": srv.VERSION, "started": time.strftime("%Y-%m-%d %H:%M:%S"), "checks": {}}
    checks = res["checks"]

    def ok(name, passed, detail=""):
        checks[name] = {"ok": bool(passed), "detail": str(detail)[:500]}

    tools = srv.TOOLS
    ok("ffmpeg_found", tools.ok, tools.describe())
    if not tools.ok:
        res["ok"] = False
        return res
    tools.detect()
    ok("h264_encoder", bool(tools.encoders), [e["name"] for e in tools.encoders])

    # 1) make a test movie that needs the full conversion path
    work = srv.DATA / "selftest"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    srt, srt_ru = work / "en.srt", work / "ru.srt"
    srt.write_text(SRT_EN, encoding="utf-8")
    srt_ru.write_text(SRT_RU, encoding="utf-8")
    enc_list = subprocess.run([tools.ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    vcodec = ["-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le"] if "libx265" in enc_list else \
        ["-c:v", "mpeg4", "-q:v", "5"]
    acodec = ["-c:a", "ac3", "-b:a", "384k"] if " ac3 " in enc_list else ["-c:a", "mp2"]
    name = "MovieNight.Selftest.2024.720p.x265-TEST.mkv"
    clip = work / name
    cmd = [tools.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24",
           "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
           "-i", str(srt), "-i", str(srt_ru), "-t", "36",
           "-filter_complex", "[1:a]pan=5.1|FL=c0|FR=c0|FC=c0|LFE=c0|BL=c0|BR=c0[a]",
           "-map", "0:v", "-map", "[a]", "-map", "2:s", "-map", "3:s", *vcodec, *acodec, "-c:s", "srt",
           "-metadata:s:s:0", "language=eng", "-metadata:s:s:1", "language=rus", str(clip)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    ok("make_test_movie", r.returncode == 0 and clip.exists(), r.stderr[-300:] if r.returncode else f"{name}, {vcodec[1]}")
    if r.returncode != 0:
        res["ok"] = False
        return res

    # 2) run it through the real pipeline as a hidden movie
    mid = "5e1f7e57" + format(int(time.time()) % 0xFFFFFF, "06x")
    for old in [k for k, v in srv.STORE.movies.items() if v.get("selftest")]:
        srv.STORE.delete(old)
    d = srv.STORE.dir(mid)
    d.mkdir(parents=True, exist_ok=True)
    shutil.copy2(clip, d / name)
    srv.STORE.add({"id": mid, "name": name, "file": name, "size": clip.stat().st_size, "uploaded_at": time.time(),
                   "state": "processing", "playback": {}, "subtitles": {}, "prefs": {}, "hidden": True,
                   "selftest": True})
    t0 = time.time()
    srv.Processor.start(mid)
    first_watchable = None
    while time.time() - t0 < 900:
        m = srv.STORE.get(mid)
        pb = m.get("playback") or {}
        if pb.get("ready") and first_watchable is None:
            first_watchable = time.time() - t0
        if m.get("state") in ("ready", "error") and (m.get("subtitles") or {}).get("state") not in (None, "searching"):
            break
        time.sleep(1)
    m = srv.STORE.get(mid)
    pb = m.get("playback") or {}
    res["movie_id"] = mid
    ok("plan_transcode", (m.get("plan") or {}).get("mode") == "transcode", (m.get("plan") or {}).get("reasons"))
    ok("watchable_quickly", first_watchable is not None, f"first segments after {first_watchable or 0:.1f}s")
    ok("conversion_done", m.get("state") == "ready" and pb.get("done"),
       f"state={m.get('state')} encoder={pb.get('encoder')} took {time.time() - t0:.1f}s error={m.get('error')}")
    mp4 = d / "out" / "movie.mp4"
    if mp4.exists():
        info = srv.media.summarize(srv.media.probe(tools, mp4))
        v, a = (info["video"] or [{}])[0], (info["audio"] or [{}])[0]
        ok("mp4_is_tv_safe", v.get("codec") == "h264" and v.get("pix_fmt") == "yuv420p" and a.get("codec") == "aac"
           and a.get("channels") == 2 and abs(info["duration"] - 36) < 1.5,
           f"{v.get('codec')} {v.get('width')}x{v.get('height')} {v.get('pix_fmt')} / {a.get('codec')} "
           f"{a.get('channels')}ch / {info['duration']:.1f}s")
    else:
        ok("mp4_is_tv_safe", False, "movie.mp4 missing")
    subs_mod = srv.subs
    tracks = (m.get("subtitles") or {}).get("tracks") or []
    vtt_ok = {}
    for lang, first in (("en", "Good evening"), ("ru", "Добрый вечер")):
        tl = [t for t in tracks if t["lang"] == lang and t.get("source") == "embedded"]
        if tl:
            vtt = (d / "subs" / tl[0]["file"]).read_text(encoding="utf-8")
            vcues = subs_mod.parse_srt_like(vtt)
            vtt_ok[lang] = vtt.startswith("WEBVTT") and len(vcues) == 7 and abs(vcues[0][0] - 2.0) < 0.1 \
                and first in vcues[0][2]
    idt = [t for t in tracks if t["lang"] == "en" and t.get("source") == "embedded"]
    prefer = subs_mod.preferred_language(srv.CONFIG)
    starts = [t["lang"] for t in tracks if t.get("default")]
    ok("embedded_subtitles_to_webvtt", vtt_ok.get("en") and vtt_ok.get("ru")
       and starts == ([] if prefer == "off" else [prefer]),
       f"{[t['label'] for t in tracks]}; starts with {starts or 'off'} (chosen: {prefer})")

    # 3) HTTP over the LAN address (what the TV uses), with Range
    info = srv.server_info()
    passed, detail, base = lan_check(info)
    ok("reachable_on_lan_address", passed, detail)
    try:
        st, h, body = _http(base + f"/media/{mid}/mp4", {"Range": "bytes=1000-1999"})
        ok("range_requests", st == 206 and h.get("Content-Range", "").startswith("bytes 1000-1999/")
           and len(body) == 1000, f"{st} {h.get('Content-Range')}")
    except Exception as e:  # noqa: BLE001
        ok("range_requests", False, e)
    try:
        st, h, body = _http(base + f"/media/{mid}/subs/{idt[0]['id']}.vtt") if idt else (0, {}, b"")
        ok("webvtt_served", st == 200 and "text/vtt" in h.get("Content-Type", "") and body.startswith(b"WEBVTT"),
           h.get("Content-Type"))
    except Exception as e:  # noqa: BLE001
        ok("webvtt_served", False, e)
    try:
        ok("stream_while_uploading", *stream_check(srv, f"http://127.0.0.1:{info['port']}", work))
    except Exception as e:  # noqa: BLE001
        ok("stream_while_uploading", False, e)

    # 4) online subtitle sources, from this computer's own connection
    subs = srv.subs
    try:
        ident = subs.lookup_imdb(subs.parse_release("Inception.2010.720p.BluRay.x264-PAHE.in.mkv"))
        ok("title_lookup", ident and ident["imdb"] == "tt1375666", ident)
    except Exception as e:  # noqa: BLE001
        ok("title_lookup", False, e)
    try:
        got, notes = [], []
        for want in subs.wanted_languages(srv.CONFIG):
            name_ = subs.LANG_NAMES[want]
            lst = subs.yify_list("tt1375666", name_.lower())
            if not lst:
                notes.append(f"no {name_} results from YIFY Subtitles")
                continue
            for c in lst:
                c["m"] = max([subs.release_score(x, "Inception.2010.720p.BluRay.x264-PAHE.in.mkv", {"group": "PAHE.in"})
                              for x in c["releases"]] or [0])
            best = max(lst, key=lambda c: c["m"])
            fname, data = subs.unzip_best(subs.http_get(best["zip"], referer=best["page"]))
            cues = subs.parse_any(data, fname)
            lang, _ = subs.detect_language(cues)
            got.append(lang == want and len(cues) > 500)
            notes.append(f"{len(lst)} {name_} subtitles for Inception; downloaded '{best['releases'][0]}', "
                         f"{len(cues)} lines, read as {lang}")
        ok("subtitles_online", bool(got) and all(got) and len(got) == len(subs.wanted_languages(srv.CONFIG)),
           "; ".join(notes))
    except Exception as e:  # noqa: BLE001
        ok("subtitles_online", False, e)
    try:
        import subliminal  # noqa: F401
        ok("subliminal_installed", True, "Podnapisi / Addic7ed / Gestdown available")
    except Exception as e:  # noqa: BLE001
        ok("subliminal_installed", False, e)

    # 5) auto-sync: shift the subtitle by 2.5 s and let ffsubsync put it back
    try:
        if subs.ffsubsync_cmd():
            cues = subs.parse_srt_like(SRT_EN)
            shifted = [(s + 2.5, e + 2.5, t) for s, e, t in cues] * 1
            ref = work / "ref.srt"
            ref.write_text(subs.to_srt(cues * 1), encoding="utf-8")
            sin = work / "shifted.srt"
            sin.write_text(subs.to_srt(shifted), encoding="utf-8")
            out = work / "synced.srt"
            r2 = subs.autosync(ref, sin, out, tools.ffmpeg, timeout=300)
            fixed = subs.parse_srt_like(subs.decode_text(out.read_bytes())) if out.exists() else []
            good = bool(fixed) and abs(fixed[0][0] - cues[0][0]) < 0.3
            ok("auto_sync", good, f"result {r2}; first line now at {fixed[0][0] if fixed else None}s (should be 2.0s)")
        else:
            ok("auto_sync", False, "ffsubsync not installed (manual Sync buttons still work)")
    except Exception as e:  # noqa: BLE001
        ok("auto_sync", False, e)

    # 6) line-by-line timing to the audio: spoken lines at known times, subtitles 2.6 s late and sloppy
    try:
        ok("subtitle_lines_timed_to_audio", *line_sync_check(srv, work))
    except Exception as e:  # noqa: BLE001
        ok("subtitle_lines_timed_to_audio", False, e)

    # 7) several audio tracks: all end up in the TV stream, and the original / English one starts
    try:
        ok("audio_tracks_switchable", *audio_tracks_check(srv, work))
    except Exception as e:  # noqa: BLE001
        ok("audio_tracks_switchable", False, e)

    # 8) unlabelled audio tracks: the spoken language is recognised by listening
    try:
        ok("audio_language_heard", *audio_language_check(srv, work))
    except Exception as e:  # noqa: BLE001
        ok("audio_language_heard", False, e)
    try:
        ok("audio_named_from_release", *release_names_check(srv))
    except Exception as e:  # noqa: BLE001
        ok("audio_named_from_release", False, e)
    try:
        ok("episodes_recognised", *episodes_check(srv))
    except Exception as e:  # noqa: BLE001
        ok("episodes_recognised", False, e)

    # 9) torrents: the engine is running and this network reaches the DHT and trackers
    try:
        if not srv.ENGINE:
            ok("torrent_ready", False, "libtorrent isn't installed")
        else:
            import torrent
            good, detail = torrent.network_check()
            ok("torrent_ready", good, f"libtorrent running; {detail}")
    except Exception as e:  # noqa: BLE001
        ok("torrent_ready", False, e)

    critical = ["ffmpeg_found", "h264_encoder", "make_test_movie", "conversion_done", "mp4_is_tv_safe",
                "embedded_subtitles_to_webvtt", "reachable_on_lan_address", "range_requests", "webvtt_served",
                "stream_while_uploading", "subtitles_online"]
    res["ok"] = all(checks.get(c, {}).get("ok") for c in critical)
    res["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
    res["tv_check_url"] = f"http://{info['ips'][0]}:{info['port']}/tv?movie={mid}"
    return res


def run_and_record(srv):
    time.sleep(3)
    try:
        res = run(srv)
    except Exception:  # noqa: BLE001
        res = {"version": srv.VERSION, "ok": False, "error": traceback.format_exc()[-1500:]}
    srv.write_status({"selftest": res})
    srv.log.info("self-test finished: %s", "PASSED" if res.get("ok") else "FAILED")
    try:
        (srv.ROOT / "selftest.json").write_text(json.dumps(res, indent=1, default=str))
    except OSError:
        pass
    return res
