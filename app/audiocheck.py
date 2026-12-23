"""Optional audio-problem check, built on AADD (https://github.com/gertelrina/aadd).

AADD listens for specific degradations in speech. This module runs it on the
same short slices the quality check already cuts, and turns the result into
plain advice: "this recording has steady background noise, so turn on Clean
background noise".

Everything here is optional and fails soft:
  * AUDIO_CHECK=off (or the aadd package not installed) -> check() returns None
    and the app behaves exactly as it did before.
  * Any error while loading or running the model is logged and swallowed. A
    broken audio check must never fail a recording.

Only the classes that matter for a voice recording are reported. AADD also
detects low-pass, high-pass, codec artefacts, music, clicks, pitch shift and
time stretch, but a phone call or meeting recording is narrowband and
compressed by nature, so flagging those would be a false alarm on nearly every
file.
"""
import os
import subprocess
import threading
import traceback
from pathlib import Path

ENABLED = os.getenv("AUDIO_CHECK", "on").strip().lower() not in ("0", "off", "false", "no", "")
MODEL = os.getenv("AADD_MODEL", "v3-lite").strip() or "v3-lite"
THRESHOLD = float(os.getenv("AADD_THRESHOLD", "0.5"))
# A class is only reported when it is present in at least this share of the
# analysed audio. One noisy second is not a noisy recording.
MIN_SHARE = float(os.getenv("AADD_MIN_SHARE", "0.25"))

# class -> (label, advice, cleanup toggle it maps to or None)
REPORTED = {
    "noise": ("Background noise", "Turn on Clean background noise.", "noise"),
    "hum": ("Electrical hum", "Turn on Reduce rumble.", "rumble"),
    "clipping": ("Clipping (audio too loud and distorted)",
                 "Cleanup cannot repair this. Lower the input level when recording.", None),
    "reverb": ("Echo / room reverb",
               "Cleanup cannot remove this. A closer microphone helps next time.", None),
    "packet_loss": ("Dropouts (missing audio)",
                    "Likely from a bad connection. Speech around the gaps may be missing from the transcript.", None),
}

_lock = threading.Lock()
_detector = None
_load_failed = False


def available():
    return ENABLED and not _load_failed


def _get_detector():
    global _detector, _load_failed
    with _lock:
        if _detector is not None:
            return _detector
        if _load_failed:
            return None
        try:
            import torch
            from aadd import Detector

            torch.set_num_threads(max(1, int(os.getenv("AADD_THREADS", "2"))))
            # CPU on purpose: Whisper and Ollama already contend for the GPU's VRAM.
            _detector = Detector(model=MODEL, device="cpu", threshold=THRESHOLD)
            return _detector
        except Exception:
            _load_failed = True
            print("[audiocheck] disabled: could not load AADD model", MODEL, flush=True)
            traceback.print_exc()
            return None


def _shares(result, classes):
    """Share (0..1) of frames where each reported class is above threshold."""
    fp = getattr(result, "frame_probs", None)
    if fp is None or len(fp) == 0:
        fp = getattr(result, "probs", None)
    if fp is None or len(fp) == 0:
        return None
    out = {}
    for name in REPORTED:
        if name in classes:
            col = fp[:, classes.index(name)]
            out[name] = float((col >= THRESHOLD).mean())
    return out


def check(paths, detector=None):
    """Analyse slice files. Returns a JSON-able dict, or None when the check is
    off, unavailable, or produced nothing. `detector` is for tests."""
    if not paths or (detector is None and not ENABLED):
        return None
    det = detector or _get_detector()
    if det is None:
        return None
    totals, used = {}, 0
    try:
        for p in paths:
            res = det.predict_file(p)
            if getattr(res, "error", None):
                continue
            s = _shares(res, list(res.classes))
            if s is None:
                continue
            used += 1
            for k, v in s.items():
                totals[k] = totals.get(k, 0.0) + v
    except Exception:
        traceback.print_exc()
        return None
    if not used:
        return None

    findings, suggest = [], []
    for name, (label, advice, toggle) in REPORTED.items():
        share = totals.get(name, 0.0) / used
        if share >= MIN_SHARE:
            findings.append({"id": name, "label": label, "advice": advice,
                             "share": round(share, 2), "toggle": toggle})
            if toggle and toggle not in suggest:
                suggest.append(toggle)
    return {"model": MODEL, "slices": used, "findings": findings, "suggest": suggest}


# --- where the problems are -------------------------------------------------
MAX_SCAN_SECONDS = float(os.getenv("AADD_MAX_SCAN_SECONDS", str(3 * 3600)))
MIN_STRETCH = 1.0   # ignore flickers shorter than this (seconds)
MERGE_GAP = 1.5     # join stretches separated by less than this
MAX_STRETCHES = 40


def _runs(mask, hop, min_len, gap):
    """Boolean frame mask -> merged [(start, end)] seconds."""
    runs, start = [], None
    for i, on in enumerate(list(mask) + [False]):
        if on and start is None:
            start = i
        elif not on and start is not None:
            runs.append([start * hop, i * hop])
            start = None
    merged = []
    for r in runs:
        if merged and r[0] - merged[-1][1] <= gap:
            merged[-1][1] = r[1]
        else:
            merged.append(r)
    return [(a, b) for a, b in merged if b - a >= min_len]


def stretches(path, work_dir, duration, classes_wanted, detector=None):
    """Scan the whole recording and return the time ranges where the given
    problem classes are present, e.g. [{"id": "noise", "start": 12.0, "end": 31.5}].
    Only called for classes the sample check already found, so a clean file never
    pays for a full scan. Returns [] on any problem."""
    if not classes_wanted or not duration or duration > MAX_SCAN_SECONDS:
        return []
    det = detector or _get_detector()
    if det is None:
        return []
    wav = Path(work_dir) / "audiocheck_16k.wav"
    try:
        proc = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(path), "-ac", "1", "-ar", "16000",
             "-c:a", "pcm_s16le", str(wav)],
            capture_output=True, text=True, timeout=900)
        if proc.returncode != 0 or not wav.exists():
            return []
        res = det.predict_file(wav)
        if getattr(res, "error", None):
            return []
        classes = list(res.classes)
        fp = getattr(res, "frame_probs", None)
        if fp is None or len(fp) == 0:
            return []
        hop = 0.02  # AADD frames are 20 ms
        out = []
        for name in classes_wanted:
            if name not in classes:
                continue
            mask = fp[:, classes.index(name)] >= THRESHOLD
            for a, b in _runs(mask, hop, MIN_STRETCH, MERGE_GAP):
                out.append({"id": name, "start": round(a, 1), "end": round(b, 1)})
        out.sort(key=lambda x: x["start"])
        return out[:MAX_STRETCHES]
    except Exception:
        traceback.print_exc()
        return []
    finally:
        try:
            wav.unlink()
        except OSError:
            pass
