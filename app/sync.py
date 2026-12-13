"""Time subtitle lines to the movie's own audio, line by line.

1. Speech map: the audio is decoded (16 kHz mono) and every 10 ms is marked speech / no speech with
   the WebRTC voice detector.
2. Whole-film fit: the subtitle timeline is slid, and stretched for 23.976/24/25 fps differences,
   against the speech map until the two overlap best (FFT cross-correlation).
3. Section fit: the same within overlapping 5-minute windows, so a cut scene or an inserted logo
   (a "split") only moves the lines after it.
4. Line fit: each line's start is moved onto the nearest start of speech (within +-0.6 s), unless that
   disagrees with its neighbours (music, effects, overlapping talk); then the neighbours' shift is used.

It also works on the first part of a movie that is still arriving: lines past the audio received so
far keep the shift of the last section that could be measured.
"""
from __future__ import annotations

import subprocess

import numpy as np

FRAME = 0.01                 # seconds per speech-map frame
LEAD = 0.08                  # show a line this much before the voice starts
SCALES = [1.0, 25 / 23.976, 23.976 / 25, 24 / 23.976, 23.976 / 24, 25 / 24, 24 / 25]


# ------------------------------------------------------------------ speech map

def speech_map(ffmpeg: str, src, extra_in=(), audio_stream: int | None = None, seconds: float | None = None,
               aggressiveness: int = 2, timeout: float = 3600) -> np.ndarray:
    """uint8 array, one value per 10 ms: 1 where someone speaks. `src` may be a file or an http:// URL."""
    import webrtcvad
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", *extra_in, "-i", str(src)]
    if seconds:
        cmd += ["-t", f"{seconds:.2f}"]
    cmd += ["-map", f"0:{audio_stream}" if audio_stream is not None else "0:a:0", "-vn", "-sn", "-dn",
            "-ac", "1", "-ar", "16000", "-f", "s16le", "-"]
    vad = webrtcvad.Vad(aggressiveness)
    step = 320  # bytes in 10 ms of 16 kHz 16-bit mono
    out = bytearray()
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    try:
        rest = b""
        assert p.stdout is not None
        while True:
            block = p.stdout.read(1 << 20)
            if not block:
                break
            block = rest + block
            n = len(block) // step * step
            for i in range(0, n, step):
                out.append(1 if vad.is_speech(block[i:i + step], 16000) else 0)
            rest = block[n:]
        p.wait(timeout=timeout)
    finally:
        if p.poll() is None:
            p.kill()
    return smooth(np.frombuffer(bytes(out), dtype=np.uint8))


def _runs(x: np.ndarray):
    """(value, start, length) for each run of equal values."""
    if not len(x):
        return []
    edges = np.flatnonzero(np.diff(x)) + 1
    starts = np.concatenate(([0], edges))
    lengths = np.diff(np.concatenate((starts, [len(x)])))
    return list(zip(x[starts].tolist(), starts.tolist(), lengths.tolist()))


def smooth(x: np.ndarray, min_speech: float = 0.12, min_gap: float = 0.15) -> np.ndarray:
    """Close tiny gaps inside a spoken line, then drop blips too short to be speech."""
    y = x.copy()
    for v, s, n in _runs(y):
        if v == 0 and n * FRAME < min_gap and s > 0 and s + n < len(y):
            y[s:s + n] = 1
    for v, s, n in _runs(y):
        if v == 1 and n * FRAME < min_speech:
            y[s:s + n] = 0
    return y


def onsets(speech: np.ndarray, min_silence: float = 0.15) -> np.ndarray:
    """Times (s) where speech starts after at least `min_silence` of no speech."""
    out = []
    prev_end = -10 ** 9
    for v, s, n in _runs(speech):
        if v == 1:
            if (s - prev_end) * FRAME >= min_silence or not out:
                out.append(s * FRAME)
            prev_end = s + n
    return np.array(out)


# ------------------------------------------------------------------ fitting

def _cue_signal(cues, n: int, scale: float, offset: float) -> np.ndarray:
    u = np.zeros(n, dtype=np.float32)
    for s, e, _ in cues:
        a, b = int((s * scale + offset) / FRAME), int((e * scale + offset) / FRAME)
        a, b = max(0, a), min(n, b)
        if b > a:
            u[a:b] = 1
    return u


def _xcorr(sp: np.ndarray, u: np.ndarray, max_shift: int):
    """Score for every shift k in [-max_shift, max_shift]: sum over t of sp[t+k] * u[t] (signals in -1..1)."""
    n = len(sp) + len(u) + 2 * max_shift
    size = 1 << (n - 1).bit_length()
    c = np.fft.irfft(np.fft.rfft(sp, size) * np.conj(np.fft.rfft(u, size)), size)
    ks = np.arange(-max_shift, max_shift + 1)
    return ks, c[ks % size]


def _fit(speech: np.ndarray, known: int, cues, scale: float, center: float, max_shift_s: float):
    """Best extra shift (s) around `center` for these cues, plus how clearly it beats the alternatives."""
    n = len(speech)
    sp = np.zeros(n, dtype=np.float32)
    sp[:known] = speech[:known].astype(np.float32) * 2 - 1      # unknown audio (not arrived yet) counts 0
    u = _cue_signal(cues, n, scale, center)
    cover = u.copy()
    if not cover.any():
        return None, 0.0
    first, last = np.flatnonzero(cover)[[0, -1]]
    pad = int(max_shift_s / FRAME) + 1
    lo, hi = max(0, first - pad), min(n, last + pad)
    uu = np.zeros(n, dtype=np.float32)
    uu[lo:hi] = u[lo:hi] * 2 - 1                                  # the cues' own stretch of the film only
    ks, score = _xcorr(sp, uu, int(max_shift_s / FRAME))
    best = int(np.argmax(score))
    spread = float(np.std(score)) or 1.0
    z = (score - np.median(score)) / spread
    # how clearly the best shift beats the best *different* shift (more than 1.5 s away)
    far = np.abs(ks - ks[best]) > int(1.5 / FRAME)
    runner = float(z[far].max()) if far.any() else 0.0
    return ks[best] * FRAME, float(z[best]), runner


def align(cues: list, speech: np.ndarray, known_seconds: float | None = None, max_offset: float = 90.0,
          window: float = 300.0) -> tuple[list, dict]:
    """Return (re-timed cues, report). cues: [(start, end, text)], sorted."""
    if not cues or not speech.any():
        return cues, {"ok": False, "why": "no speech found in the audio"}
    known = len(speech) if known_seconds is None else min(len(speech), int(known_seconds / FRAME))
    horizon = max(len(speech), int((cues[-1][1] * 1.06 + max_offset + 60) / FRAME))
    sp = np.zeros(horizon, dtype=np.uint8)
    sp[:len(speech)] = speech

    # How much of the stretch of film the subtitles cover is "speech" to the detector. Music, effects and
    # voice-over (one narrator reading over the original voices) make it hear speech nearly everywhere;
    # then no timing can be trusted, so the subtitles are left alone.
    r0 = max(0, int((cues[0][0] - max_offset) / FRAME))
    r1 = min(known, int((cues[-1][1] + max_offset) / FRAME))
    region = speech[r0:r1] if r1 > r0 + int(60 / FRAME) else speech[:known]
    busy = float(region.mean()) if len(region) else 1.0
    # Dialogue comes in short pieces with pauses between lines; music and voice-over make long unbroken runs.
    pieces = [n for v, _, n in _runs(region) if v == 1]
    long_share = sum(n for n in pieces if n * FRAME > 6) / max(1, sum(pieces))
    if busy > 0.85 or (busy > 0.65 and long_share > 0.5):
        return cues, {"ok": False, "why": f"the audio is {busy:.0%} voice or music ({long_share:.0%} of it in long "
                                          f"unbroken stretches), too busy to time lines by",
                      "speech_share": round(busy, 3), "long_share": round(long_share, 3)}

    # 1) whole film: offset and speed (a different speed only with 10+ minutes of audio and a clearly
    #    better match than at normal speed)
    usable = [c for c in cues if c[0] < known * FRAME + max_offset]
    best = None
    for scale in (SCALES if known * FRAME >= 600 else [1.0]):
        shift, conf, runner = _fit(sp, known, usable, scale, 0.0, max_offset)
        if shift is None:
            continue
        if best is None or conf > best[2] + (1.5 if scale != 1.0 else 0.0):
            best = (scale, shift, conf, runner)
    if best is None:
        return cues, {"ok": False, "why": "nothing to compare"}
    scale, offset, conf, runner = best

    # 2) sections: measure the shift in overlapping windows. A cut scene or an inserted logo shows up as
    #    a second shift value; every line then takes whichever shift explains the speech around it best.
    known_s = known * FRAME
    t_end = cues[-1][0] * scale + offset
    measured = []
    t = cues[0][0] * scale + offset
    while t <= t_end:
        part = [c for c in cues if t <= c[0] * scale + offset < t + window]
        if len(part) >= 8 and t < known_s:
            s2, c2, _ = _fit(sp, known, part, scale, offset, 12.0)
            if s2 is not None and c2 > 2.5:
                measured.append((s2, c2))
        t += window / 2
    cands: list[float] = []
    for s2, _ in sorted(measured, key=lambda m: -m[1]):
        if all(abs(s2 - c) > 0.4 for c in cands):
            cands.append(s2)
    cands = cands or [0.0]

    def speechy(a: float, b: float):
        a, b = max(0, int(a / FRAME)), min(known, int(b / FRAME))
        return float(sp[a:b].mean()) if b > a else None

    base = [(s * scale + offset, e * scale + offset) for s, e, _ in cues]
    ons = onsets(sp[:known])
    before = overlap(cues, sp, known)

    def lift(o):
        # Lines placed at random sit on speech about `busy` of the time; correctly timed lines far more.
        return (o - busy) / (1 - busy)

    def attempt(cands: list[float]):
        """Give every line the section shift that explains the speech around it best, then move it onto
        its own spoken line. Returns (accepted?, re-timed lines, details)."""
        choice: list[float | None] = []
        for i in range(len(cues)):
            best_c, best_v = None, -1.0
            for c in cands:
                vals = [speechy(base[j][0] + c, base[j][1] + c) for j in range(max(0, i - 2), min(len(cues), i + 3))]
                vals = [v for v in vals if v is not None]
                if vals and sum(vals) / len(vals) > best_v + 1e-9:
                    best_c, best_v = c, sum(vals) / len(vals)
            choice.append(best_c)
        # lines past the audio received so far keep the shift of the latest measured part
        last = next((c for c in reversed(choice) if c is not None), cands[0])
        for i in range(len(choice)):
            if choice[i] is None:
                choice[i] = next((c for c in reversed(choice[:i]) if c is not None), last)
        # a lone line can't be its own section: follow the neighbours
        choice = [choice[i] if choice[max(0, i - 1)] == choice[i] or choice[min(len(choice) - 1, i + 1)] == choice[i]
                  else choice[max(0, i - 1)] for i in range(len(choice))]
        placed = [[b0 + c, b1 + c, txt] for (b0, b1), c, (_, _, txt) in zip(base, choice, cues)]
        splits = sum(1 for i in range(1, len(choice)) if abs(choice[i] - choice[i - 1]) > 0.4)

        # 3) lines: move each line onto the start of its spoken line. Candidates are the speech starts within
        #    1 s; each is scored by how much of the shifted line is speech, minus how far it strays from what
        #    the neighbouring lines needed (music or effects can start like speech; the neighbours keep it honest).
        first_pass = []
        for s, e, _ in placed:
            if ons.size and s < known_s:
                j = int(np.searchsorted(ons, s))
                near = [ons[k] - s for k in (j - 1, j) if 0 <= k < len(ons) and abs(ons[k] - s) <= 0.6]
                first_pass.append(min(near, key=abs) if near else None)
            else:
                first_pass.append(None)
        final, snapped = [], 0
        for i, (s, e, _) in enumerate(placed):
            near = [x for x in first_pass[max(0, i - 6):i + 7] if x is not None]
            med = float(np.median(near)) if len(near) >= 3 else 0.0
            if s >= known_s or not ons.size:
                final.append(med if s < known_s else 0.0)
                continue
            lo, hi = np.searchsorted(ons, s - 1.0), np.searchsorted(ons, s + 1.0)
            options = [(med, False)] + [(float(o - s), True) for o in ons[lo:hi]]
            best_d, best_score, best_onset = med, -9.0, False
            for d, is_onset in options:
                v = speechy(s + d, e + d)
                if v is None:
                    continue
                score = v + (0.25 if is_onset else 0.0) - 0.6 * abs(d - med)
                if score > best_score:
                    best_d, best_score, best_onset = d, score, is_onset
            final.append(best_d)
            snapped += best_onset
        out = []
        for (s, e, txt), d in zip(placed, final):
            start = max(0.0, s + d - LEAD)
            out.append([start, max(start + 0.5, e + d), txt])
        for i in range(len(out) - 1):  # never run into the next line
            if out[i][1] > out[i + 1][0] - 0.04:
                out[i][1] = max(out[i][0] + 0.3, out[i + 1][0] - 0.04)
        out = [(a, b, t) for a, b, t in out]

        at_shift, after = overlap(placed, sp, known), overlap(out, sp, known)
        # Accept only a placement clearly better than chance, judged before the per-line step (which always
        # finds some speech to land on). A big move must also be a big improvement, and the per-line step
        # must not make things worse.
        l_before, l_shift, l_after = lift(before), lift(at_shift), lift(after)
        moved = abs(offset) > 1.0 or abs(scale - 1.0) > 1e-6 or any(abs(c) > 1.0 for c in cands)
        ok = not (l_shift < 0.40 or (moved and l_shift < l_before + 0.10) or l_after < l_shift - 0.10)
        return ok, out, {"sections": [round(float(x), 2) for x in cands], "splits": splits, "snapped": snapped,
                         "lift_shift": l_shift, "lift_after": l_after, "overlap_after": after,
                         "lines_in_audio": sum(1 for s, _, _ in placed if s < known_s)}

    ok, out, det = attempt(cands)
    tries = 1
    if not ok and any(abs(c) > 0.4 for c in cands):
        # The section shifts did not prove themselves (a stretch of music or effects can look like shifted
        # dialogue): judge the whole-film shift on its own.
        ok, out, det = attempt([0.0])
        tries = 2
    rep = {"offset": round(float(offset), 3), "scale": round(float(scale), 5), "speech_share": round(busy, 3),
           "lift_before": round(lift(before), 3), "lift_shift": round(det["lift_shift"], 3),
           "lift_after": round(det["lift_after"], 3), "sections": det["sections"], "tries": tries}
    if not ok:
        return cues, {"ok": False, "why": "no clear match with the audio, kept the original timing", **rep}
    return out, {"ok": True, **rep, "confidence": round(float(conf), 2), "runner_up": round(float(runner), 2),
                 "splits": det["splits"], "lines": len(cues), "lines_in_audio": det["lines_in_audio"],
                 "snapped": det["snapped"], "speech_overlap_before": round(before, 3),
                 "speech_overlap_after": round(det["overlap_after"], 3), "audio_seconds": round(known * FRAME, 1)}


def overlap(cues, speech: np.ndarray, known: int) -> float:
    """Share of subtitle time (within the audio we have) during which someone is actually speaking."""
    tot = hit = 0
    for s, e, _ in cues:
        a, b = max(0, int(s / FRAME)), min(known, int(e / FRAME))
        if b > a:
            tot += b - a
            hit += int(speech[a:b].sum())
    return hit / tot if tot else 0.0
