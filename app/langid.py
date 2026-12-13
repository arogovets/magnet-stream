"""Which language is spoken on each audio track: Whisper (tiny) listens to a few short samples.

Files often don't say which track is which (AVI can't store it; many MKVs carry no or wrong tags), so
when a film has several audio tracks the computer listens: three 25-second samples per track, and the
language with the highest total probability wins. About half a second per sample on this computer.
"""
from __future__ import annotations

import logging
import subprocess
import threading
from pathlib import Path

import numpy as np

log = logging.getLogger("movienight.langid")
_model = None
_lock = threading.Lock()


def available() -> bool:
    try:
        import faster_whisper  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def _get_model(models_dir: Path):
    global _model
    with _lock:
        if _model is None:
            from faster_whisper import WhisperModel
            _model = WhisperModel("tiny", device="cpu", compute_type="int8", download_root=str(models_dir),
                                  cpu_threads=2)
        return _model


def _clip(ffmpeg: str, src, extra_in, stream: int, start: float, seconds: float, seekable: bool) -> np.ndarray:
    # A file that is still arriving is read front to back (no jumping), so seek after opening it there.
    pre, post = (["-ss", f"{start:.1f}"], []) if seekable else ([], ["-ss", f"{start:.1f}"])
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", *extra_in, *pre, "-i", str(src), *post,
           "-t", f"{seconds:.1f}", "-map", f"0:{stream}", "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "-"]
    r = subprocess.run(cmd, capture_output=True, timeout=900)
    return np.frombuffer(r.stdout, dtype=np.float32)


def detect(ffmpeg: str, src, extra_in, streams: list[int], seconds_available: float, models_dir: Path,
           seekable: bool = True) -> dict:
    """{stream index: {"lang": Whisper language code, "p": how sure (0..1), "samples": samples with clear speech}}

    Seven 25-second samples spread over the film. A sample without clear speech (silence, music, effects:
    the model's best guess under 50 %) doesn't count. Each clear sample votes for its language with its
    probability; "p" is the winner's share of the votes, halved when only one sample agrees (one song in
    English on a Russian dub track must not decide it)."""
    if seconds_available < 120:
        return {}
    lo, hi = min(90.0, seconds_available * 0.2), seconds_available - 30
    starts = [lo + (hi - lo) * f for f in (0.05, 0.2, 0.35, 0.5, 0.65, 0.8, 0.95)]
    model = _get_model(models_dir)
    out = {}
    for stream in streams:
        votes: dict[str, list[float]] = {}
        for st in starts:
            audio = _clip(ffmpeg, src, extra_in, stream, st, 25.0, seekable)
            if len(audio) < 16000 * 5:
                continue
            try:
                lang, p, _ = model.detect_language(audio, vad_filter=True)
            except Exception as e:  # noqa: BLE001  (e.g. a sample with no speech at all)
                log.info("language sample failed (stream %s at %.0fs): %s", stream, st, e)
                continue
            if p >= 0.5:
                votes.setdefault(lang, []).append(float(p))
        if votes:
            best = max(votes, key=lambda k: sum(votes[k]))
            share = sum(votes[best]) / sum(sum(v) for v in votes.values())
            out[stream] = {"lang": best, "p": round(share if len(votes[best]) >= 2 else share / 2, 3),
                           "samples": sum(len(v) for v in votes.values())}
    return out
