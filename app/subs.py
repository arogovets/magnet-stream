"""Find subtitles for a movie in the wanted languages and turn them into WebVTT.

The languages come from config.json: "subtitle_languages" (default English and Russian). The TV
starts with "subtitle_default": the language picked last on the TV (English, Russian) or "off".

Order of preference, for each language:
  1. A text subtitle track inside the file in that language.
  2. Online, matched to the exact release name: YIFY Subtitles (movies, keyless),
     Podnapisi / Addic7ed / Gestdown / TVsubtitles via subliminal, and
     OpenSubtitles.com when an account is set in config.json.
Timing every line to this file's audio is done afterwards by sync.py (see server.sync_tracks).
"""
from __future__ import annotations

import html
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

log = logging.getLogger("movienight.subs")

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
YIFY_BASES = ["https://yifysubtitles.ch", "https://yts-subs.com"]

# ------------------------------------------------------------------ http

def http_get(url: str, timeout: float = 25, retries: int = 2, accept: str = "*/*", referer: str | None = None,
             ua: str | None = None) -> bytes:
    last = None
    headers = {"User-Agent": ua or UA, "Accept": accept, "Accept-Language": "en-US,en;q=0.8,id;q=0.6"}
    if referer:
        headers["Referer"] = referer
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                raise
            last = e
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(1.5 * (attempt + 1))
    raise last  # type: ignore[misc]


# ------------------------------------------------------------- text decoding

def decode_text(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", "replace")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", "replace")
    head = data[:4000]
    if head.count(b"\x00") > len(head) // 4:
        for enc in ("utf-16-le", "utf-16-be"):
            try:
                t = data.decode(enc)
                if "-->" in t or "Dialogue:" in t:
                    return t
            except UnicodeDecodeError:
                pass
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace")


# ----------------------------------------------------------------- parsing

_TS = r"(?:(\d+):)?(\d{1,2}):(\d{1,2})(?:[,.:](\d{1,3}))?"
ARROW = re.compile(r"^\s*" + _TS + r"\s*-+>\s*" + _TS)
ALLOWED_TAG = re.compile(r"</?(i|b|u)>", re.I)


def _secs(h, m, s, ms) -> float:
    return int(h or 0) * 3600 + int(m) * 60 + int(s) + (int(ms.ljust(3, "0")[:3]) / 1000 if ms else 0)


def clean_cue_text(lines: list[str]) -> str:
    out = []
    for ln in lines:
        ln = re.sub(r"\{\\[^}]*\}", "", ln)          # {\an8} and other ASS overrides in SRT
        ln = re.sub(r"\{[^}]*\}", "", ln) if ln.startswith("{") else ln
        ln = re.sub(r"<(/?)([ibu])\s*>", lambda m: f"<{m.group(1)}{m.group(2).lower()}>", ln, flags=re.I)
        ln = re.sub(r"<(?!/?[ibu]>)[^>]*>", "", ln)   # <font ...>, <span>, etc.
        ln = ln.replace("\\N", "\n").replace("\t", " ")
        ln = re.sub(r"[  ]{2,}", " ", ln).strip()
        if ln:
            out.append(ln)
    return "\n".join(out).strip()


def parse_srt_like(text: str) -> list[tuple[float, float, str]]:
    """Parses SRT and WebVTT (and most broken variants of them)."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    cues = []
    i = 0
    n = len(lines)
    while i < n:
        m = ARROW.match(lines[i])
        if not m:
            i += 1
            continue
        g = m.groups()
        start, end = _secs(*g[0:4]), _secs(*g[4:8])
        i += 1
        buf = []
        while i < n and lines[i].strip() != "":
            if ARROW.match(lines[i]):
                break
            buf.append(lines[i])
            i += 1
        if buf and re.fullmatch(r"\s*\d+\s*", buf[-1]) and i < n and ARROW.match(lines[i]):
            buf.pop()
        txt = clean_cue_text(buf)
        if txt:
            cues.append((start, end, txt))
    return cues


def _ass_time(t: str) -> float:
    m = re.match(r"\s*(\d+):(\d{1,2}):(\d{1,2})(?:[.,](\d{1,3}))?", t)
    if not m:
        return 0.0
    h, mi, s, cs = m.groups()
    frac = int(cs.ljust(2, "0")[:2]) / 100 if cs else 0
    return int(h) * 3600 + int(mi) * 60 + int(s) + frac


def parse_ass(text: str) -> list[tuple[float, float, str]]:
    cues = []
    in_events = False
    fmt = None
    for raw in text.replace("\r\n", "\n").split("\n"):
        s = raw.strip()
        if s.startswith("["):
            in_events = s.lower() == "[events]"
            continue
        if not in_events:
            continue
        low = s.lower()
        if low.startswith("format:"):
            fmt = [x.strip().lower() for x in s[7:].split(",")]
        elif low.startswith("dialogue:") and fmt:
            parts = s[9:].split(",", len(fmt) - 1)
            if len(parts) < len(fmt):
                continue
            d = dict(zip(fmt, parts))
            t = d.get("text", "")
            if re.search(r"\\p[1-9]", t):        # vector drawings, not text
                continue
            italic = bool(re.search(r"\{[^}]*\\i1", t))
            t = re.sub(r"\{[^}]*\}", "", t).replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
            t = clean_cue_text(t.split("\n"))
            if not t:
                continue
            if italic:
                t = "\n".join(f"<i>{x}</i>" for x in t.split("\n"))
            cues.append((_ass_time(d.get("start", "0")), _ass_time(d.get("end", "0")), t))
    cues.sort(key=lambda c: c[0])
    # Karaoke/sign styles repeat the same line many times; drop exact consecutive duplicates.
    dedup = []
    for c in cues:
        if dedup and dedup[-1][2] == c[2] and abs(dedup[-1][0] - c[0]) < 0.05:
            continue
        dedup.append(c)
    return dedup


def parse_microdvd(text: str, fps: float) -> list[tuple[float, float, str]]:
    cues = []
    fps = fps or 23.976
    for raw in text.splitlines():
        m = re.match(r"^\{(\d+)\}\{(\d*)\}(.*)$", raw.strip())
        if not m:
            continue
        a, b, t = int(m.group(1)), m.group(2), m.group(3)
        if a == 1 and (b == "1" or not b):
            try:
                fps = float(t.strip())
                continue
            except ValueError:
                pass
        end = int(b) if b else a + int(fps * 3)
        t = re.sub(r"\{[^}]*\}", "", t).replace("|", "\n")
        t = clean_cue_text(t.split("\n"))
        if t:
            cues.append((a / fps, end / fps, t))
    return cues


def parse_any(data: bytes, filename: str = "", fps: float = 23.976) -> list[tuple[float, float, str]]:
    text = decode_text(data)
    low = filename.lower()
    if low.endswith((".ass", ".ssa")) or "[Events]" in text[:20000]:
        cues = parse_ass(text)
        if cues:
            return cues
    if low.endswith(".sub") or re.match(r"^\s*\{\d+\}\{\d*\}", text):
        cues = parse_microdvd(text, fps)
        if cues:
            return cues
    return parse_srt_like(text)


def _vtt_escape(t: str) -> str:
    out = []
    pos = 0
    for m in ALLOWED_TAG.finditer(t):
        out.append(html.escape(html.unescape(t[pos:m.start()]), quote=False))
        out.append(m.group(0).lower())
        pos = m.end()
    out.append(html.escape(html.unescape(t[pos:]), quote=False))
    return "".join(out).replace("--&gt;", "→")


def _vtt_time(t: float) -> str:
    t = max(0.0, t)
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def normalize(cues):
    out = []
    for s, e, t in sorted(cues, key=lambda c: (c[0], c[1])):
        if e <= s:
            e = s + min(4.0, max(1.0, len(t) / 15))
        if e - s > 20:                      # runaway cue (bad timestamp) - cap it
            e = s + 8
        out.append((max(0.0, s), max(0.0, e), t))
    return out


def to_vtt(cues) -> str:
    parts = ["WEBVTT", ""]
    for s, e, t in normalize(cues):
        parts.append(f"{_vtt_time(s)} --> {_vtt_time(e)}")
        parts.append(_vtt_escape(t))
        parts.append("")
    return "\n".join(parts) + "\n"


def to_srt(cues) -> str:
    parts = []
    for i, (s, e, t) in enumerate(normalize(cues), 1):
        parts.append(str(i))
        parts.append(f"{_vtt_time(s).replace('.', ',')} --> {_vtt_time(e).replace('.', ',')}")
        parts.append(re.sub(r"</?[ibu]>", "", t))
        parts.append("")
    return "\n".join(parts) + "\n"


# ------------------------------------------------------- language detection

ID_WORDS = set("""yang dan tidak aku kau kamu ini itu di ke apa kita dia ada akan untuk dengan saya sudah bisa
tak ya mereka dari harus jangan bagaimana kenapa mengapa tahu sini sana baik juga lagi hanya karena kami anda
benar tapi atau seperti sekarang pergi mau ingin orang semua begitu bukan masih punya lebih telah pada oleh sangat
saja kalian sama banyak waktu tolong terima kasih maaf tunggu ayo hei oke dimana siapa kapan belum pernah sedang
jadi kalau jika bahwa sebuah seorang kali tentang setelah sebelum mungkin perlu bilang kenapa gak nggak enggak
lihat tahu dengar sekali kembali datang membuat melakukan mengatakan apakah bagus kemari ayah ibu""".split())
MS_WORDS = set("""boleh sahaja kerana awak encik cik beritahu faham hendak tidur bilik kereta wang pejabat
sekejap macam mana tuan puan baiklah tengok kawan semalam""".split())
EN_WORDS = set("""the you and to is what it of that in this me we my your have do don't i'm it's not be are on
for with was he she they get know just can all there so no yes here right go come will like want about how why
gonna got one okay well look let's""".split())


RU_WORDS = set("""и в не на я что он с это как а то все всё она так его но да ты к у же вы за бы по только
её мне было вот от меня ещё еще нет о из ему теперь когда ну если уже или ни быть был него до вас там потом
себя ничего ей может они тут где есть надо для мы тебя их чем была сам без чего раз тоже себе будет тогда
кто этот того потому этого какой здесь этом мой чтобы сейчас были куда зачем всех никогда можно хорошо
спасибо пожалуйста привет давай знаю тебе почему просто очень""".split())


def detect_language(cues) -> tuple[str, float]:
    text = " ".join(re.sub(r"<[^>]+>", "", t) for _, _, t in cues[:600]).lower()
    cyr = re.findall(r"[а-яёіїєґў]+", text)
    if len(cyr) >= 30 and len(cyr) > len(re.findall(r"[a-z']+", text)):
        # Cyrillic: Russian has ы and э; Ukrainian / Belarusian have і ї є ґ ў; Bulgarian and Serbian have none
        ru_hits = sum(w in RU_WORDS for w in cyr) / len(cyr)
        ru_letters = sum(w.count("ы") + w.count("э") for w in cyr)
        other_letters = sum(sum(w.count(c) for c in "іїєґў") for w in cyr)
        if ru_hits > 0.12 and ru_letters > other_letters:
            return "ru", ru_hits
        return "other", 0.0
    words = []
    for _, _, t in cues[:600]:
        words += re.findall(r"[a-zA-Z']+", re.sub(r"<[^>]+>", "", t).lower())
    if len(words) < 30:
        return "und", 0.0
    n = len(words)
    id_hits = sum(w in ID_WORDS for w in words) / n
    ms_hits = sum(w in MS_WORDS for w in words) / n
    en_hits = sum(w in EN_WORDS for w in words) / n
    if id_hits > 0.12 and id_hits > en_hits * 1.5:
        if ms_hits > 0.02 and ms_hits * 4 > id_hits:
            return "ms", id_hits
        return "id", id_hits
    if en_hits > 0.12:
        return "en", en_hits
    return "other", 0.0


LANG_NAMES = {"id": "Indonesian", "ms": "Malay", "en": "English", "ru": "Russian"}
ID_TAGS = {"ind", "id", "in", "indonesian", "indonesia", "bahasa"}
MS_TAGS = {"may", "msa", "ms", "malay", "zsm"}
EN_TAGS = {"eng", "en", "english"}
RU_TAGS = {"rus", "ru", "russian", "рус", "русский"}
SUPPORTED = ("en", "ru", "id")      # languages the search, the TV and the self-test know
DEFAULT_LANGS = ["en", "ru"]


def wanted_languages(config: dict) -> list[str]:
    """The subtitle languages to look for, in order (config.json "subtitle_languages")."""
    langs = [str(x).strip().lower()[:2] for x in (config.get("subtitle_languages") or DEFAULT_LANGS)]
    return [x for x in dict.fromkeys(langs) if x in SUPPORTED] or list(DEFAULT_LANGS)


def preferred_language(config: dict) -> str:
    """The language a new film starts with: the one picked last on the TV, else the first wanted one.
    "off" = films start without subtitles."""
    langs = wanted_languages(config)
    pick = str(config.get("subtitle_default") or "").strip().lower()
    return pick if pick in langs or pick == "off" else langs[0]


def language_list(codes) -> str:
    """["en", "ru"] -> "English and Russian"."""
    names = [LANG_NAMES.get(c, c) for c in dict.fromkeys(codes)]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1] if names else ""


def tag_language(lang: str, title: str) -> str:
    lang = (lang or "").lower()
    t = (title or "").lower()
    if lang in ID_TAGS or re.search(r"\b(indo|indonesia|indonesian|bahasa)\b", t):
        return "id"
    if lang in MS_TAGS or "malay" in t or "melayu" in t:
        return "ms"
    if lang in EN_TAGS or re.search(r"\benglish\b", t):
        return "en"
    if lang in RU_TAGS or re.search(r"\brussian\b|русск", t):
        return "ru"
    if lang in ("und", "", "unknown"):
        return "und"
    return lang[:3]


# ------------------------------------------------------------ release names

SITE_JUNK = re.compile(
    r"(?i)(?:^|[\s._\-\[\(])(?:www\.)?(?:[a-z0-9-]+\.)?(?:pahe|ganool|lk21|layarkaca21|indoxxi|dunia21|rebahin|"
    r"nontonfilm|bioskopkeren|yts|yify|rarbg|psa|tamilrockers|1337x|torrentgalaxy|kat)\.?"
    r"(?:in|me|ph|mx|am|lt|ag|li|tv|to|com|net|org|xyz|cc|id|co)?(?=$|[\s._\-\]\)])")


SITE_PREFIX = re.compile(
    r"^\s*(?:\[[^\]]*\]\s*)?(?:(?:www\.)?[A-Za-z0-9-]{2,30}\.(?:[a-z]{2,6}|[A-Z]{2,3})(?:\.[a-z]{2,3})?\s*(?:[-_|]+\s*|\s+)"
    r"|(?:pahe|ganool|lk21|layarkaca21|indoxxi|dunia21|rebahin|nontonfilm|bioskopkeren|idlix)\b[\s._-]*)",
    re.I)


def strip_site_prefix(name: str) -> str:
    prev = None
    while prev != name:
        prev = name
        name = SITE_PREFIX.sub("", name, count=1)
    return name or prev


def parse_release(filename: str) -> dict:
    filename = strip_site_prefix(filename)
    stem = re.sub(r"\.(mkv|mp4|m4v|avi|mov|wmv|ts|m2ts|webm|flv|mpg|mpeg|3gp)$", "", filename, flags=re.I)
    info = {"raw": stem, "type": "movie", "title": None, "year": None, "season": None, "episode": None,
            "group": None, "source": None, "resolution": None, "codec": None}
    try:
        from guessit import guessit  # type: ignore
        g = guessit(filename)
        info.update({
            "type": "episode" if g.get("type") == "episode" else "movie",
            "title": g.get("title"),
            "year": g.get("year"),
            "season": g.get("season") if isinstance(g.get("season"), int) else None,
            "episode": g.get("episode") if isinstance(g.get("episode"), int) else None,
            "group": g.get("release_group"),
            "source": g.get("source"),
            "resolution": g.get("screen_size"),
            "codec": g.get("video_codec"),
        })
    except Exception:  # noqa: BLE001 - guessit is optional
        pass
    if not info["title"]:
        s = SITE_JUNK.sub(" ", stem)
        s = re.sub(r"[\[\(\{][^\]\)\}]*[\]\)\}]", lambda m: " " + m.group(0)[1:-1] + " " if re.fullmatch(
            r"[\[\(]\d{4}[\]\)]", m.group(0)) else " ", s)
        s = re.sub(r"[._]+", " ", s)
        ep = re.search(r"(?i)\bS(\d{1,2})\s?E(\d{1,3})\b", s)
        yr = re.search(r"\b(19[2-9]\d|20[0-4]\d)\b", s)
        cut = len(s)
        if ep:
            info.update(type="episode", season=int(ep.group(1)), episode=int(ep.group(2)))
            cut = min(cut, ep.start())
        if yr and (not ep or yr.start() < ep.start()):
            info["year"] = int(yr.group(1))
            cut = min(cut, yr.start()) if yr.start() > 0 else cut
        q = re.search(r"(?i)\b(2160p|1080p|720p|480p|4k|bluray|blu-ray|brrip|bdrip|web-?dl|webrip|hdrip|dvdrip|"
                      r"hdtv|x264|x265|h\.?26[45]|hevc|xvid|remux|proper|repack|extended|unrated)\b", s)
        if q:
            cut = min(cut, q.start())
        info["title"] = re.sub(r"\s+", " ", s[:cut]).strip(" -") or s.strip()
        g = re.search(r"-([A-Za-z0-9]+)(?:\.[a-z]{2,3})?$", stem)
        info["group"] = g.group(1) if g else None
    for k in ("source", "resolution", "codec"):
        if isinstance(info[k], list):
            info[k] = info[k][0]
    return info


_EP_MARK = re.compile(r"(?i)(?:\bS(\d{1,2})[ ._-]?E(\d{1,3})\b|\b(\d{1,2})x(\d{2,3})\b)")


def _guessit(name: str) -> dict:
    try:
        from guessit import guessit  # type: ignore
        return dict(guessit(name))
    except Exception:  # noqa: BLE001 - guessit is optional
        return {}


def _first(v):
    return v[0] if isinstance(v, list) and v else v


def _guess_episode(name: str) -> dict | None:
    g = _guessit(name)
    ep, season = g.get("episode"), g.get("season")
    if g.get("type") != "episode" or ep is None:
        m = _EP_MARK.search(name)
        if not m:
            return None
        season, ep = int(m.group(1) or m.group(3)), int(m.group(2) or m.group(4))
        g["title"] = re.sub(r"[._]+", " ", name[:m.start()].split("/")[-1]).strip(" -") or None
    eps = ep if isinstance(ep, list) else [ep]
    return {"title": g.get("title") if isinstance(g.get("title"), str) else None,
            "season": _first(season) if isinstance(_first(season), int) else None,
            "episode": int(eps[0]), "episodes": [int(e) for e in eps],
            "episode_title": g.get("episode_title") if isinstance(g.get("episode_title"), str) else None,
            "year": g.get("year") if isinstance(g.get("year"), int) else None}


def episode_of(rel: str, context: str = "") -> dict | None:
    """Series, season and episode of a video file, from its path (inside a torrent, with the torrent's name
    as context for files called just "02 - Pilot.mkv"). None when it isn't an episode."""
    path = strip_site_prefix(rel.replace("\\", "/"))
    own = _guess_episode(path)
    if not own:
        return None
    # A file name with its own "S01E02" and a title before it says everything; otherwise the torrent's
    # name knows the series ("Breaking Bad Season 1 720p" around "02 - Cat's in the Bag.mkv").
    marked = bool(_EP_MARK.search(path.split("/")[-1]))
    if context and (not marked or not own["title"]):
        c = _guessit(strip_site_prefix(context) + ".mkv")
        ctitle = c.get("title") if isinstance(c.get("title"), str) else None
        if ctitle:
            if own["title"] and series_key(own["title"]) != series_key(ctitle) and not own["episode_title"]:
                own["episode_title"] = own["title"]  # what the file called itself is the episode's name
            own["title"] = ctitle
            if own["season"] is None and isinstance(_first(c.get("season")), int):
                own["season"] = _first(c.get("season"))
            own["year"] = own["year"] or (c.get("year") if isinstance(c.get("year"), int) else None)
    own["season"] = own["season"] or 1
    return own if own["title"] else None


def series_key(title: str) -> str:
    """The same series under slightly different spellings: "Breaking.Bad" = "Breaking Bad" = "breaking bad"."""
    return re.sub(r"[^0-9a-zа-яё]+", " ", (title or "").lower()).strip()


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def _close_title(found: str, wanted: str) -> bool:
    """The same title, or one inside the other with little else around it ("The Office" / "The Office (US)"),
    not a short name lost inside a long unrelated one."""
    a, b = _norm(found), _norm(wanted)
    if not a or not b:
        return False
    return a == b or ((a in b or b in a) and min(len(a), len(b)) / max(len(a), len(b)) >= 0.6)


SOURCE_CLASSES = {
    "bluray": {"bluray", "blu", "bdrip", "brrip", "bdremux", "bd", "bdrip", "remux", "uhd"},
    "web": {"web", "webdl", "webrip", "amzn", "nf", "dsnp", "hmax", "atvp", "hulu", "netflix", "itunes"},
    "hdtv": {"hdtv", "pdtv"},
    "dvd": {"dvd", "dvdrip", "dvdscr", "r5"},
    "cam": {"cam", "hdcam", "ts", "hdts", "telesync", "tc"},
}


def _classes(tokens: set[str]) -> set[str]:
    return {k for k, v in SOURCE_CLASSES.items() if tokens & v}


def release_score(candidate: str, filename: str, info: dict) -> float:
    a, b = _norm(candidate), _norm(re.sub(r"\.\w{2,4}$", "", filename))
    if not a:
        return 0.0
    if a == b:
        return 100.0
    ta, tb = set(a.replace("web dl", "webdl").split()), set(b.replace("web dl", "webdl").split())
    score = 25.0 * len(ta & tb) / max(1, len(ta | tb))
    grp = _norm(info.get("group") or "")
    if grp and grp in ta:
        score += 35
    ca, cb = _classes(ta), _classes(tb)
    if ca and cb:
        score += 18 if ca & cb else -12
    for res in ("2160p", "1080p", "720p", "480p"):
        if res in ta and res in tb:
            score += 6
    if (ta & {"x265", "h265", "hevc"}) and (tb & {"x265", "h265", "hevc"}):
        score += 3
    if (ta & {"x264", "h264", "avc"}) and (tb & {"x264", "h264", "avc"}):
        score += 3
    if (ta & {"yts", "yify"}) and (tb & {"yts", "yify", "mx", "ag", "lt"}):
        score += 15
    return score


# --------------------------------------------------------- title -> IMDb id

def short_release(release: str, info: dict) -> str:
    """'Inception.2010.720p.BluRay.x264-PAHE.in' -> '720p BluRay x264-PAHE.in'"""
    r = re.sub(r"\.(srt|ass|ssa|sub|vtt)$", "", release, flags=re.I)
    t = info.get("title") or ""
    if t:
        r = re.sub(r"^" + r"[\s._-]*".join(re.escape(w) for w in t.split()) + r"[\s._-]*", "", r, flags=re.I)
    r = re.sub(r"^[\s._\[(-]*(19|20)\d\d[\s._\])-]*", "", r)
    r = r.replace(".", " ").strip(" -_")
    return r[:38]


WIKIDATA = "https://www.wikidata.org/w/api.php"
WIKIDATA_UA = "MovieNight/1.1 (home media server)"
FILM_CLASSES = {"Q11424", "Q506240", "Q24869", "Q202866", "Q93204", "Q17123180", "Q20650540", "Q1361932"}
SERIES_CLASSES = {"Q5398426", "Q1259759", "Q526877", "Q21191270", "Q3464665"}


def _script_langs(title: str) -> list[str]:
    """Wikidata label languages worth searching for a title written in this script."""
    if re.search(r"[Ѐ-ӿ]", title):
        return ["ru", "uk", "bg"]
    for pat, langs in ((r"[֐-׿]", ["he"]), (r"[؀-ۿ]", ["ar", "fa"]), (r"[฀-๿]", ["th"]),
                       (r"[가-힯]", ["ko"]), (r"[぀-ヿ]", ["ja"]), (r"[一-鿿]", ["zh", "ja"]),
                       (r"[Ͱ-Ͽ]", ["el"])):
        if re.search(pat, title):
            return langs
    return ["en", "id"]


def imdb_title(imdb: str) -> dict | None:
    """Canonical English title and year for an IMDb id."""
    try:
        for d in json.loads(http_get(f"https://v2.sg.media-imdb.com/suggestion/t/{imdb}.json", timeout=15)).get("d", []):
            if d.get("id") == imdb:
                kind = (d.get("qid") or d.get("q") or "").lower()
                return {"imdb": imdb, "title": d.get("l"), "year": d.get("y"),
                        "type": "series" if "series" in kind else "movie"}
    except Exception as e:  # noqa: BLE001
        log.info("IMDb title for %s failed: %s", imdb, e)
    return None


def wikidata_lookup(title: str, year=None, want_series: bool = False) -> dict | None:
    """Find a film by its title in any language ("Пожары" -> Incendies, tt1255953) through Wikidata."""
    cands: list[str] = []
    for lang in _script_langs(title):
        try:
            res = json.loads(http_get(WIKIDATA + "?" + urllib.parse.urlencode({
                "action": "wbsearchentities", "search": title, "language": lang, "uselang": lang, "type": "item",
                "limit": 12, "format": "json"}), timeout=15, accept="application/json", ua=WIKIDATA_UA))
            cands += [x["id"] for x in res.get("search", []) if x["id"] not in cands]
        except Exception as e:  # noqa: BLE001
            log.info("Wikidata search (%s) failed: %s", lang, e)
    if not cands:
        return None
    try:
        ents = json.loads(http_get(WIKIDATA + "?" + urllib.parse.urlencode({
            "action": "wbgetentities", "ids": "|".join(cands[:40]), "props": "claims", "format": "json"}),
            timeout=20, accept="application/json", ua=WIKIDATA_UA)).get("entities", {})
    except Exception as e:  # noqa: BLE001
        log.info("Wikidata details failed: %s", e)
        return None

    def values(claims, prop):
        out = []
        for c in claims.get(prop, []):
            v = (c.get("mainsnak") or {}).get("datavalue", {}).get("value")
            out.append(v.get("id") if isinstance(v, dict) and "id" in v else v)
        return out

    best, best_score = None, -99.0
    for rank, qid in enumerate(cands):
        claims = (ents.get(qid) or {}).get("claims", {})
        imdb = next((v for v in values(claims, "P345") if isinstance(v, str) and v.startswith("tt")), None)
        if not imdb:
            continue
        kinds = set(values(claims, "P31"))
        is_series = bool(kinds & SERIES_CLASSES)
        if not (kinds & FILM_CLASSES) and not is_series:
            continue
        score = 3.0 if want_series == is_series else 0.0
        years = [int(v["time"][1:5]) for v in values(claims, "P577") if isinstance(v, dict) and v.get("time")]
        if year and years:
            dy = min(abs(y - int(year)) for y in years)
            score += 6 if dy == 0 else (3 if dy == 1 else -4)
        score -= rank * 0.3
        if score > best_score:
            best_score, best = score, (imdb, min(years) if years else None, is_series)
    if not best:
        return None
    imdb, y, is_series = best
    found = imdb_title(imdb) or {"imdb": imdb, "title": None, "year": y, "type": "series" if is_series else "movie"}
    found["year"] = found.get("year") or y
    log.info("Wikidata: %r -> %s (%s %s)", title, imdb, found.get("title"), found.get("year"))
    return found


def original_languages(imdb: str) -> list[str]:
    """ISO 639 codes of the language(s) a film was made in (Wikidata P364): ['fre', 'ara'] for Incendies."""
    def get(params):
        return json.loads(http_get(WIKIDATA + "?" + urllib.parse.urlencode(params | {"format": "json"}), timeout=15,
                                   accept="application/json", ua=WIKIDATA_UA))
    hits = get({"action": "query", "list": "search", "srsearch": f"haswbstatement:P345={imdb}", "srlimit": 3})
    qids = [h["title"] for h in hits.get("query", {}).get("search", []) if h.get("title", "").startswith("Q")]
    if not qids:
        return []
    claims = get({"action": "wbgetentities", "ids": qids[0], "props": "claims"})["entities"][qids[0]].get("claims", {})
    langs = [c["mainsnak"]["datavalue"]["value"]["id"] for c in claims.get("P364", [])
             if c.get("mainsnak", {}).get("datavalue")]
    if not langs:
        return []
    ents = get({"action": "wbgetentities", "ids": "|".join(langs[:5]), "props": "claims"})["entities"]
    codes = []
    for q in langs[:5]:
        cl = ents.get(q, {}).get("claims", {})
        for prop in ("P219", "P220", "P218"):  # ISO 639-2, 639-3, 639-1
            vals = [c["mainsnak"]["datavalue"]["value"] for c in cl.get(prop, []) if c.get("mainsnak", {}).get("datavalue")]
            if vals:
                codes.append(str(vals[0]).lower())
                break
    return codes


def lookup_imdb(info: dict) -> dict | None:
    title = info.get("title")
    if not title:
        return None
    year = info.get("year")
    want_series = info.get("type") == "episode"
    # IMDb's search only understands Latin letters; Wikidata knows films under their names in every language.
    if re.search(r"[^\x00-ɏ]", title):
        hit = wikidata_lookup(title, year, want_series)
        if hit:
            return hit
    q = re.sub(r"\s+", " ", title.lower()).strip()
    best = None
    try:
        url = "https://v2.sg.media-imdb.com/suggestion/%s/%s.json" % (
            urllib.parse.quote(q[0]), urllib.parse.quote(q.replace(" ", "_")))
        data = json.loads(http_get(url, timeout=15))
        best_score = -1.0
        for d in data.get("d", []):
            iid = d.get("id", "")
            if not iid.startswith("tt"):
                continue
            kind = (d.get("qid") or d.get("q") or "").lower()
            is_series = "series" in kind
            if kind and want_series != is_series and kind not in ("movie", "feature", "tvmovie") and not is_series:
                continue
            s = 0.0
            if want_series == is_series:
                s += 3
            if _norm(d.get("l", "")) == _norm(title):
                s += 5
            elif _close_title(d.get("l", ""), title):
                s += 2
            if year and d.get("y"):
                dy = abs(int(d["y"]) - int(year))
                s += 6 if dy == 0 else (3 if dy == 1 else -4)
            s += min(2.0, float(d.get("rank", 10 ** 6)) and 2.0 / (1 + float(d.get("rank", 10 ** 6)) / 5000))
            if s > best_score:
                best_score, best = s, {"imdb": iid, "title": d.get("l"), "year": d.get("y"),
                                       "type": "series" if is_series else "movie"}
        if best and best_score >= 5:
            return best
    except Exception as e:  # noqa: BLE001
        log.info("IMDb lookup failed: %s", e)
    try:  # Fallback: Stremio's public Cinemeta catalogue
        kind = "series" if want_series else "movie"
        url = f"https://v3-cinemeta.strem.io/catalog/{kind}/top/search={urllib.parse.quote(title)}.json"
        metas = json.loads(http_get(url, timeout=15)).get("metas", [])
        for m in metas:
            y = re.match(r"(\d{4})", str(m.get("releaseInfo", "")))
            if year and y and abs(int(y.group(1)) - int(year)) > 1:
                continue
            if not _close_title(m.get("name", ""), title):  # the catalogue answers every search with something
                continue
            if m.get("imdb_id", "").startswith("tt"):
                return {"imdb": m["imdb_id"], "title": m.get("name"), "year": int(y.group(1)) if y else None,
                        "type": kind}
    except Exception as e:  # noqa: BLE001
        log.info("Cinemeta lookup failed: %s", e)
    # (a weak IMDb candidate is no answer: "Test Show" isn't "The Greatest Showman")
    if not re.search(r"[^\x00-ɏ]", title):
        hit = wikidata_lookup(title, year, want_series)
        if hit and _close_title(hit.get("title", ""), title):
            return hit
    return None


# ------------------------------------------------------------------ YIFY

_YIFY_PAGES: dict = {}  # imdb -> (time, base, page): the same page lists every language


def yify_list(imdb: str, lang_name: str = "english") -> list[dict]:
    for base in YIFY_BASES:
        hit = _YIFY_PAGES.get(imdb)
        if hit and time.time() - hit[0] < 600:
            base, page = hit[1], hit[2]
        else:
            try:
                page = http_get(f"{base}/movie-imdb/{imdb}", timeout=20).decode("utf-8", "replace")
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return []
                continue
            except Exception:  # noqa: BLE001
                continue
            _YIFY_PAGES[imdb] = (time.time(), base, page)
        out = []
        for rid, row in re.findall(r'<tr data-id="(\d+)"[^>]*>(.*?)</tr>', page, re.S):
            lang = re.search(r'class="sub-lang">([^<]+)<', row)
            if not lang or lang.group(1).strip().lower() != lang_name:
                continue
            a = re.search(r'<a href="(/subtitles/[^"]+)">\s*<span class="text-muted">subtitle</span>(.*?)</a>', row, re.S)
            if not a:
                continue
            rating = re.search(r'label[^"]*">\s*(-?\d+)\s*<', row)
            releases = [html.unescape(re.sub(r"<[^>]+>", "", x)).strip()
                        for x in re.split(r"<br\s*/?>", a.group(2))]
            out.append({
                "provider": "yify", "id": rid, "page": base + a.group(1),
                "zip": base + a.group(1).replace("/subtitles/", "/subtitle/") + ".zip",
                "releases": [r for r in releases if r], "rating": int(rating.group(1)) if rating else 0,
                "hi": "hi-subtitle" in row or "hearing" in row.lower(),
            })
        return out
    return []


def yify_download(c: dict) -> bytes:
    """A YIFY subtitle's zip. Its name usually follows the subtitle page's; when YIFY renamed the film
    ("Dune" became "Dune: Part One") the zip kept the old name, so the real link is read off the page."""
    try:
        return http_get(c["zip"], referer=c["page"], timeout=30)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        missing = e
    page = http_get(c["page"], timeout=20).decode("utf-8", "replace")
    m = re.search(r'href="((?:https?://[^"/]+)?/subtitle/[^"]+\.zip)"', page)
    if not m:
        raise missing
    url = m.group(1) if m.group(1).startswith("http") else c["page"].split("/subtitles/")[0] + m.group(1)
    c["zip"] = url
    return http_get(url, referer=c["page"], timeout=30)


def unzip_best(blob: bytes) -> tuple[str, bytes] | None:
    try:
        z = zipfile.ZipFile(io.BytesIO(blob))
    except zipfile.BadZipFile:
        return None
    files = [n for n in z.namelist() if n.lower().endswith((".srt", ".ass", ".ssa", ".vtt", ".sub"))
             and not n.startswith("__MACOSX")]
    if not files:
        return None
    files.sort(key=lambda n: (n.lower().endswith(".srt"), z.getinfo(n).file_size), reverse=True)
    return files[0], z.read(files[0])


# ------------------------------------------------------------ subliminal

def subliminal_search(path: Path, name: str, langs: list[str], creds: dict | None, want: int = 3,
                      ident: dict | None = None, live: bool = False) -> list[dict]:
    """Returns downloaded candidates [{provider, release, data, score, hash}]."""
    try:
        import subliminal  # type: ignore
        from babelfish import Language  # type: ignore
        from subliminal import ProviderPool, compute_score, region  # type: ignore
    except Exception as e:  # noqa: BLE001
        log.info("subliminal not installed (%s); skipping those providers", e)
        return []
    try:
        if not region.is_configured:
            region.configure("dogpile.cache.memory")
    except Exception:  # noqa: BLE001
        pass
    try:
        # A movie still arriving has no final file yet: describe it by its name alone.
        video = subliminal.Video.fromname(name) if live else subliminal.scan_video(str(path), name=name)
    except Exception as e:  # noqa: BLE001
        log.info("subliminal could not parse %s: %s", name, e)
        return []
    def set_id(key: str, value):  # subliminal 2.8 keeps ids in video.external_ids, older ones as attributes
        if not value:
            return
        ids = getattr(video, "external_ids", None)
        if isinstance(ids, dict):
            ids[key] = value
        else:
            setattr(video, key, value)
    if ident and ident.get("title") and isinstance(video, subliminal.Movie):
        video.title = ident["title"]  # search with the real title ("Incendies", not "Пожары")
        video.year = ident.get("year") or video.year
        set_id("imdb_id", ident.get("imdb"))
    if ident and ident.get("title") and ident.get("type") == "series" and isinstance(video, subliminal.Episode):
        video.series = ident["title"]  # the series' real name ("Черная весна" files: "Black Spring")
        set_id("series_imdb_id", ident.get("imdb"))
    is_episode = isinstance(video, subliminal.Episode)
    providers = ["podnapisi"]
    if is_episode:
        providers += ["addic7ed", "gestdown", "tvsubtitles"]
    cfg = {}
    if creds and creds.get("username") and creds.get("password"):
        providers.append("opensubtitlescom")
        cfg["opensubtitlescom"] = {"username": creds["username"], "password": creds["password"]}
        if creds.get("apikey"):
            cfg["opensubtitlescom"]["apikey"] = creds["apikey"]
    if not live:
        try:
            subliminal.refine(video, refiners=["hash"], providers=providers)
        except Exception:  # noqa: BLE001
            pass
    out = []
    try:
        with ProviderPool(providers=providers, provider_configs=cfg) as pool:
            found = pool.list_subtitles(video, {Language(code) for code in langs})
            found = [s for s in found if s.language.alpha3 in langs]
            found.sort(key=lambda s: compute_score(s, video), reverse=True)
            for s in found[: want * 2]:
                try:
                    pool.download_subtitle(s)
                except Exception as e:  # noqa: BLE001
                    log.info("download failed from %s: %s", s.provider_name, e)
                    continue
                if not s.content:
                    continue
                out.append({
                    "provider": s.provider_name, "release": getattr(s, "release_name", None) or str(s.id),
                    "data": s.content, "filename": f"{s.id}.{getattr(s, 'subtitle_format', 'srt') or 'srt'}",
                    "score": float(compute_score(s, video)),
                    "hash": "hash" in s.get_matches(video), "lang": s.language.alpha3,
                })
                if len(out) >= want:
                    break
    except Exception as e:  # noqa: BLE001
        log.info("subliminal search failed: %s", e)
    return out


# ------------------------------------------------------------- auto-sync

def ffsubsync_cmd() -> list[str] | None:
    exe_dir = Path(sys.executable).parent
    for cand in (exe_dir / "ffsubsync", exe_dir / "ffsubsync.exe"):
        if cand.exists():
            return [str(cand)]
    try:
        import ffsubsync  # type: ignore  # noqa: F401
        return [sys.executable, "-c", "import sys; from ffsubsync.ffsubsync import main; sys.exit(main())"]
    except Exception:  # noqa: BLE001
        w = shutil.which("ffsubsync")
        return [w] if w else None


def autosync(reference: Path, srt_in: Path, srt_out: Path, ffmpeg: str | None, timeout: int = 900) -> dict | None:
    """Re-time srt_in to match reference (video file or a subtitle file)."""
    base = ffsubsync_cmd()
    if not base:
        return None
    cmd = base + [str(reference), "-i", str(srt_in), "-o", str(srt_out), "--max-offset-seconds", "90",
                  "--skip-sync-on-low-quality"]
    if ffmpeg:
        cmd += ["--ffmpeg-path", str(Path(ffmpeg).parent)]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        log.warning("ffsubsync timed out")
        return None
    txt = (r.stdout + r.stderr).decode("utf-8", "replace")
    if r.returncode != 0 or not srt_out.exists():
        log.info("ffsubsync failed: %s", txt[-600:])
        return None
    off = re.findall(r"offset seconds:\s*(-?[\d.]+)", txt)
    fr = re.findall(r"framerate scale factor:\s*([\d.]+)", txt)
    sc = re.findall(r"score:\s*(-?[\d.]+)", txt)
    low_q = bool(re.search(r"low.quality|untrustworthy|leaving.*unmodified|skipp", txt, re.I))
    res = {"offset": float(off[-1]) if off else 0.0, "scale": float(fr[-1]) if fr else 1.0,
           "score": float(sc[-1]) if sc else None, "skipped": low_q}
    log.info("auto-sync %s: %s", srt_in.name, res)
    return res


# ------------------------------------------------------------ orchestration

def _coverage_ok(cues, duration: float) -> bool:
    if not cues or duration <= 0:
        return bool(cues)
    last = max(c[1] for c in cues)
    return last >= duration * 0.45 and cues[0][0] <= duration and last <= duration + 600


def find_subtitles(src: Path, display_name: str, summary: dict, tools, outdir: Path, config: dict,
                   status=lambda msg, **kw: None, embedded_paths: dict | None = None, live: bool = False) -> list[dict]:
    """Collect subtitle tracks for one movie. Returns a list of track dicts (VTT files in outdir).

    live=True: the movie is still arriving, so only the online search runs (no tracks from inside the
    file, no timing to the audio); call again without it once the whole file is there."""
    from media import extract_text_subs  # local import: media is a sibling module
    outdir.mkdir(parents=True, exist_ok=True)
    langs = wanted_languages(config)
    fps = summary["video"][0]["fps"] if summary.get("video") else 23.976
    duration = float(summary.get("duration") or 0)
    tracks: list[dict] = []
    reference = None  # a clean text track usable as a timing reference for auto-sync

    def add_track(tid, cues, lang, label, source, **extra):
        vtt = outdir / f"{tid}.vtt"
        vtt.write_text(to_vtt(cues), encoding="utf-8")
        (outdir / f"{tid}.srt").write_text(to_srt(cues), encoding="utf-8")
        t = {"id": tid, "lang": lang, "label": label, "source": source, "file": vtt.name,
             "cues": len(cues), "default": False}
        t.update(extra)
        tracks.append(t)
        return t

    # 1) text tracks inside the file
    text_streams = [s for s in summary.get("subtitles", []) if s.get("text")]
    if text_streams and not live:
        status("Reading subtitles inside the file…")
        extracted = embedded_paths if embedded_paths is not None else extract_text_subs(
            tools, src, text_streams, outdir / "raw")
        for s in text_streams:
            p = extracted.get(s["index"])
            if not p:
                continue
            cues = parse_any(p.read_bytes(), p.name, fps)
            if len(cues) < 3:
                continue
            tag = tag_language(s["lang"], s["title"])
            detected, _ = detect_language(cues)
            lang = detected if detected in ("id", "ms", "en", "ru") else tag
            if lang not in langs:
                continue  # only the wanted languages are offered
            label = f"{LANG_NAMES[lang]} · in the file" + (" · forced" if s["forced"] else "")
            if s.get("title") and LANG_NAMES[lang].lower()[:4] not in s["title"].lower():
                label += f" ({s['title'][:40]})"
            add_track(f"e{s['index']}", cues, lang, label, "embedded", forced=s["forced"])

    # 2) online, matched to the release: each wanted language the file doesn't carry
    search = langs if config.get("always_search_online") else \
        [x for x in langs if not any(t["lang"] == x and not t.get("forced") for t in tracks)]
    if search:
        status("Looking up the movie title…")
        info = parse_release(display_name)
        ident = lookup_imdb(info)
        n = 0
        for lang in search:
            status(f"Searching online for {LANG_NAMES[lang]} subtitles…", title=ident)
            found = online_subtitles(src, display_name, info, ident, config, duration, fps, lang, status, live=live)
            for f in found:
                n += 1
                base_label = f"{LANG_NAMES[lang]} · {f['provider_label']}"
                short = short_release(f.get("release") or "", info)
                if short:
                    base_label += f" ({short})"
                # Timing to the audio happens afterwards for every track (server.sync_tracks, line by line).
                add_track(f"o{n}", f["cues"], lang, base_label + (" · exact file match" if f.get("hash") else ""),
                          f["provider"], release=f["release"], synced=False, hash=bool(f.get("hash")))

    # 3) the track the TV starts with: the best one in the language picked last on the TV (or the next
    #    wanted language when that one wasn't found); none when the choice was "off".
    #    In the file > exact hash match > auto-synced > best match.
    def rank(t):
        if t.get("forced"):
            return 0
        if t["source"] == "embedded":
            return 100
        if t.get("hash"):
            return 90
        if t.get("synced"):
            return 80
        return 70
    tracks = [t for t in tracks if t["lang"] in langs]
    prefer = preferred_language(config)
    if prefer != "off":
        for lang in [prefer] + [x for x in langs if x != prefer]:
            pool = [t for t in tracks if t["lang"] == lang and rank(t) >= 70]
            if pool:
                max(pool, key=rank)["default"] = True
                break
    return tracks


def online_subtitles(src: Path, name: str, info: dict, ident: dict | None, config: dict, duration: float,
                     fps: float, lang: str, status, want: int = 2, live: bool = False) -> list[dict]:
    lang3 = {"id": "ind", "ms": "msa", "en": "eng", "ru": "rus"}[lang]
    yify_lang = {"id": "indonesian", "ms": "malay", "en": "english", "ru": "russian"}[lang]
    cands = []
    if ident and ident.get("type") == "movie":
        try:
            for c in yify_list(ident["imdb"], yify_lang):
                c["match"] = max([release_score(r, name, info) for r in c["releases"]] or [0])
                c["rank"] = c["match"] + min(max(c["rating"], 0), 60) / 6.0 - (4 if c["hi"] else 0)
                cands.append(c)
        except Exception as e:  # noqa: BLE001
            log.info("YIFY search failed: %s", e)
    status(f"Found {len(cands)} on YIFY; checking other sites…")
    sl = subliminal_search(src, name, [lang3], config.get("opensubtitles"), want=want, ident=ident, live=live)
    for s in sl:
        s["match"] = 150.0 if s.get("hash") else release_score(s["release"], name, info) + 5
        s["rank"] = s["match"]
        cands.append(s)
    cands.sort(key=lambda c: c["rank"], reverse=True)
    good = []
    fallback = None  # right language, but its length doesn't fit this file (different cut / partial file)
    tried = 0
    for c in cands:
        if len(good) >= want or tried >= 8:
            break
        tried += 1
        try:
            if c["provider"] == "yify":
                blob = yify_download(c)
                picked = unzip_best(blob)
                if not picked:
                    continue
                fname, data = picked
                release = c["releases"][0] if c["releases"] else fname
                plabel = "YIFY Subtitles"
            else:
                fname, data, release = c["filename"], c["data"], c["release"]
                plabel = {"podnapisi": "Podnapisi", "opensubtitlescom": "OpenSubtitles", "addic7ed": "Addic7ed",
                          "gestdown": "Gestdown", "tvsubtitles": "TVsubtitles"}.get(c["provider"], c["provider"])
            cues = parse_any(data, fname, fps)
            detected, _ = detect_language(cues)
            if detected != lang or len(cues) < 20:
                log.info("rejected %s (%s, %d cues, lang=%s)", release, c["provider"], len(cues), detected)
                continue
            if not _coverage_ok(cues, duration):
                log.info("length mismatch %s (%s): subtitles end at %ds, movie is %ds", release, c["provider"],
                         max(x[1] for x in cues), duration)
                if fallback is None:
                    fallback = {"provider": c["provider"], "provider_label": plabel + " · may not match this cut",
                                "release": release, "cues": cues, "lang": lang, "hash": False, "match": c["match"]}
                continue
            # Skip near-identical duplicates (same text count and first line)
            if any(abs(len(g["cues"]) - len(cues)) < 3 and g["cues"][0][2] == cues[0][2] for g in good):
                continue
            good.append({"provider": c["provider"], "provider_label": plabel, "release": release,
                         "cues": cues, "lang": lang, "hash": bool(c.get("hash")), "match": c["match"]})
            status(f"Got {LANG_NAMES.get(lang, '')} subtitles: {release}".replace("Got  ", "Got "))
        except Exception as e:  # noqa: BLE001
            log.info("candidate failed (%s): %s", c.get("provider"), e)
    if not good and fallback:
        good.append(fallback)
    return good
