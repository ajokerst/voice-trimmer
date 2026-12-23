"""Transcription, and putting the timestamps back where they belong.

The subtle part is not the speech recognition. It is that we transcribe the
TRIMMED audio, so every timestamp Whisper returns is on a timeline where the
pauses no longer exist. A segment Whisper calls 01:00 might really be at 01:23
in the original recording. Without correcting for that, every timestamp in the
transcript points at the wrong moment, and the further into the file you go the
worse it gets.

`remap_segments` fixes that using the same cuts the trimmer removed.

This module deliberately knows nothing about main.py, so the mapping logic can
be tested on its own. Callers pass in the keep ranges they already computed.
"""
import gc
import json
import math
import os
import re
from bisect import bisect_right

# Defaults, overridable by environment so the container can be retuned without
# a code change.
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "large-v3-turbo")
WHISPER_DEVICE = os.getenv("WHISPER_DEVICE", "auto")
WHISPER_COMPUTE = os.getenv("WHISPER_COMPUTE", "auto")
WHISPER_BEAM = int(os.getenv("WHISPER_BEAM", "1"))
WHISPER_LANGUAGE = os.getenv("WHISPER_LANGUAGE", "") or None


# --------------------------------------------------------- timeline remapping

def build_keep_index(keeps):
    """Turn kept ranges (original time) into a lookup for trimmed -> original.

    Returns (index, trimmed_total) where index is a list of
    (trimmed_start, trimmed_end, original_start) in trimmed order.
    """
    index, acc = [], 0.0
    for k in keeps or []:
        start = float(k["start"])
        end = float(k["end"])
        length = end - start
        if length <= 0:
            continue
        index.append((acc, acc + length, start))
        acc += length
    return index, acc


def trimmed_to_original(t, index, trimmed_total, is_end=False):
    """Map one instant on the trimmed timeline back to the original recording.

    is_end matters at a boundary. A segment that ends exactly where a cut began
    should report the end of the audio the listener actually heard, not the
    start of the next kept chunk on the far side of the removed pause.
    """
    if not index:
        return max(0.0, float(t))
    t = float(t)
    if t <= 0:
        return index[0][2]
    if t >= trimmed_total:
        last = index[-1]
        return last[2] + (last[1] - last[0])
    if is_end:
        # Nudge back so an exact boundary lands in the chunk that just played.
        t = max(0.0, t - 1e-6)
    starts = [row[0] for row in index]
    i = max(0, bisect_right(starts, t) - 1)
    tr_start, tr_end, orig_start = index[i]
    offset = min(max(0.0, t - tr_start), tr_end - tr_start)
    return orig_start + offset


def remap_segments(segments, keeps):
    """Add original-timeline times to each segment.

    A segment can legitimately come out LONGER in original time than in trimmed
    time: if a pause was removed inside it, the original span includes that
    pause. That is correct, not a bug.
    """
    index, total = build_keep_index(keeps)
    out = []
    for seg in segments:
        start = float(seg.get("start", 0.0))
        end = float(seg.get("end", start))
        if end < start:
            end = start
        o_start = trimmed_to_original(start, index, total)
        o_end = trimmed_to_original(end, index, total, is_end=True)
        if o_end < o_start:
            o_end = o_start
        row = dict(seg)
        row["start"] = round(start, 3)
        row["end"] = round(end, 3)
        row["original_start"] = round(o_start, 3)
        row["original_end"] = round(o_end, 3)
        out.append(row)
    return out


# ------------------------------------------------------------------- rendering

def _clock(seconds, millis_sep):
    if seconds is None or (isinstance(seconds, float) and math.isnan(seconds)):
        seconds = 0.0
    seconds = max(0.0, float(seconds))
    whole = int(seconds)
    ms = int(round((seconds - whole) * 1000))
    if ms == 1000:      # rounding can tip a value onto the next second
        whole += 1
        ms = 0
    h, rem = divmod(whole, 3600)
    m, s = divmod(rem, 60)
    return "%02d:%02d:%02d%s%03d" % (h, m, s, millis_sep, ms)


def _times(seg, timeline):
    if timeline == "original":
        return seg.get("original_start", seg.get("start", 0.0)), \
               seg.get("original_end", seg.get("end", 0.0))
    return seg.get("start", 0.0), seg.get("end", 0.0)


def _speaker(seg):
    return (seg.get("speaker") or "").strip()


def _word_count(segments):
    """Words in the spoken text only, so 'Speaker 1:' labels do not inflate it."""
    return sum(len((s.get("text") or "").split()) for s in segments)


def to_srt(segments, timeline="original"):
    lines = []
    n = 0
    for seg in segments:
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        n += 1
        start, end = _times(seg, timeline)
        who = _speaker(seg)
        lines.append(str(n))
        lines.append(_clock(start, ",") + " --> " + _clock(end, ","))
        lines.append((who + ": " if who else "") + text)
        lines.append("")
    return "\n".join(lines)


def to_vtt(segments, timeline="original"):
    lines = ["WEBVTT", ""]
    for seg in segments:
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        start, end = _times(seg, timeline)
        who = _speaker(seg)
        lines.append(_clock(start, ".") + " --> " + _clock(end, "."))
        # WebVTT has a native voice tag for exactly this.
        lines.append(("<v " + who + ">" if who else "") + text)
        lines.append("")
    return "\n".join(lines)


def speaker_turns(segments, timeline="original"):
    """Merge consecutive segments from the same speaker into one turn."""
    turns = []
    for seg in segments:
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        who = _speaker(seg)
        if turns and turns[-1]["speaker"] == who:
            turns[-1]["text"] += " " + text
        else:
            start, _ = _times(seg, timeline)
            turns.append({"speaker": who, "start": start, "text": text})
    return turns


def to_text(segments, with_timestamps=False, timeline="original"):
    if any(_speaker(s) for s in segments):
        out = []
        for t in speaker_turns(segments, timeline):
            stamp = "[" + _clock(t["start"], ".")[:8] + "] " if with_timestamps else ""
            out.append(stamp + (t["speaker"] + ": " if t["speaker"] else "") + t["text"])
        return "\n".join(out).strip()
    out = []
    for seg in segments:
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        if with_timestamps:
            start, _ = _times(seg, timeline)
            out.append("[" + _clock(start, ".")[:8] + "] " + text)
        else:
            out.append(text)
    return ("\n" if with_timestamps else " ").join(out).strip()


# --------------------------------------------------------------- model handles

# One model is kept resident between jobs, then released. On an 8 GB card
# Whisper and an Ollama model cannot both be loaded, so handing the VRAM back
# promptly is what lets the summariser run at all.
_LOADED = {"key": None, "model": None}


def resolve_device(device=None, compute=None):
    """Pick cuda/float16 when a GPU is visible, else cpu/int8."""
    device = device or WHISPER_DEVICE
    compute = compute or WHISPER_COMPUTE
    if device == "auto":
        try:
            import ctranslate2
            device = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
        except Exception:
            device = "cpu"
    if compute == "auto":
        compute = "float16" if device == "cuda" else "int8"
    return device, compute


def get_model(name=None, device=None, compute=None, threads=None):
    from faster_whisper import WhisperModel

    name = name or WHISPER_MODEL
    device, compute = resolve_device(device, compute)
    key = (name, device, compute)
    cached = _LOADED["model"]          # read once: another thread may release it
    if _LOADED["key"] == key and cached is not None:
        return cached, device, compute
    release_model()
    model = WhisperModel(name, device=device, compute_type=compute,
                         cpu_threads=threads or max(1, (os.cpu_count() or 4)))
    _LOADED["key"] = key
    _LOADED["model"] = model
    return model, device, compute


def release_model():
    """Drop the model so CTranslate2 frees its VRAM."""
    had = _LOADED["model"] is not None
    _LOADED["key"] = None
    _LOADED["model"] = None
    if had:
        gc.collect()
    return had


def model_loaded():
    return _LOADED["model"] is not None


# ------------------------------------------------------------------ transcribe

class TranscriptionCancelled(Exception):
    """Raised when the user stops a transcription mid-run."""


def _whisper_segments(path, model_name, device, compute, beam_size, language,
                      initial_prompt, progress_cb, cancel_cb, audio_seconds,
                      progress_max=99.0):
    """Run Whisper once and return plain dict segments.

    Shared by plain and speaker transcription. The speaker path used to carry
    its own copy of this loop, and the copy indexed a faster-whisper Segment
    object like a dict (seg["end"]), which raised TypeError on the first
    segment and failed every speaker job.
    """
    model, device_used, compute_used = get_model(model_name, device, compute)
    segments_iter, info = model.transcribe(
        str(path),
        beam_size=beam_size or WHISPER_BEAM,
        language=language or WHISPER_LANGUAGE,
        vad_filter=True,
        initial_prompt=initial_prompt or None,
        word_timestamps=False,
    )

    total = audio_seconds or getattr(info, "duration", None) or 0.0
    segments = []
    for seg in segments_iter:
        if cancel_cb is not None and cancel_cb():
            raise TranscriptionCancelled()
        segments.append({
            "start": float(getattr(seg, "start", 0.0) or 0.0),
            "end": float(getattr(seg, "end", 0.0) or 0.0),
            "text": (getattr(seg, "text", "") or "").strip(),
        })
        if progress_cb and total > 0:
            progress_cb(min(progress_max, segments[-1]["end"] / total * progress_max))
    return segments, info, device_used, compute_used, total


def _build_result(segments, info, model_name, device_used, compute_used, total, keeps):
    text = to_text(segments)
    return {
        "segments": segments,
        "text": text,
        "language": getattr(info, "language", None),
        "language_probability": round(float(getattr(info, "language_probability", 0.0) or 0.0), 3),
        "model": model_name or WHISPER_MODEL,
        "device": device_used,
        "compute_type": compute_used,
        "word_count": _word_count(segments),
        "segment_count": len(segments),
        "timeline": "original" if keeps else "as-recorded",
        "audio_seconds": round(float(total), 2) if total else None,
    }


def transcribe_file(path, keeps=None, model_name=None, device=None, compute=None,
                    beam_size=None, language=None, initial_prompt=None,
                    progress_cb=None, cancel_cb=None, audio_seconds=None):
    """Transcribe one file and return a dict of segments plus metadata.

    keeps: the kept ranges in ORIGINAL time. When given, every segment also
    carries original_start / original_end. Omit it when the audio IS the
    original (nothing was trimmed).
    """
    segments, info, dev, comp, total = _whisper_segments(
        path, model_name, device, compute, beam_size, language, initial_prompt,
        progress_cb, cancel_cb, audio_seconds)
    if keeps:
        segments = remap_segments(segments, keeps)
    return _build_result(segments, info, model_name, dev, comp, total, keeps)


# ------------------------------------------------------------------ diarization
#
# HONEST LIMITS. This labels speakers by asking an LLM to read the transcript.
# The model never hears the audio, so it can only infer hand-overs from the
# words: questions and answers, greetings, being addressed by name. That works
# tolerably for a two-person call with clear turn-taking and poorly for a
# lecture, a meeting with several similar voices, or people who talk over one
# another. Real diarization compares voice embeddings in the audio (pyannote,
# or sherpa-onnx which needs no Hugging Face token). The result is therefore
# stamped with method "ollama-text" so the UI can say what it is.

SPEAKER_METHOD = "ollama-text"
MAX_SPEAKER_LINES = 40        # transcript lines sent per Ollama request
SPEAKER_CONTEXT_LINES = 6     # already-labelled lines repeated for continuity
MAX_SPEAKERS = 8

SPEAKER_PROMPT = """You are marking who is speaking in a machine-transcribed conversation. You only have the words, not the audio, so rely on turn-taking cues: a question followed by its answer, greetings, replies, someone being addressed by name, and changes of viewpoint.

Rules:
- Give every line exactly one label: S1, S2, S3 and so on.
- Reuse a label whenever the same person is plausibly still talking. Consecutive lines are usually the same speaker unless the words show a hand-over.
- Do not invent extra speakers. Most conversations have two to four.
- Stay consistent with the labels already used in the earlier lines below.
{context}
Lines to label (the number in brackets is the line index):
{lines}

Reply with JSON only, in exactly this shape:
{{"labels": {{"<index>": "S1", "<index>": "S2"}}}}
Include every index listed above.

/no_think"""

_SPEAKER_KEY = re.compile(r"^(?:speaker|spk|s)[\s_\-]*0*(\d+)$", re.IGNORECASE)


def _extract_json(reply):
    """Best-effort JSON from an LLM reply that may carry fences or chatter."""
    if not reply:
        return None
    text = reply.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL | re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    a, b = text.find("{"), text.rfind("}")
    if a != -1 and b > a:
        try:
            return json.loads(text[a:b + 1])
        except ValueError:
            pass
    return None


def parse_speaker_labels(reply):
    """Reply text -> {global_index: raw_label}. Empty dict if unusable.

    Accepts the requested {"labels": {"12": "S1"}} shape and the older
    {"segments": [{"index": 12, "speaker": "S1"}]} shape.
    """
    data = _extract_json(reply)
    out = {}
    if isinstance(data, dict):
        labels = data.get("labels")
        if isinstance(labels, dict):
            for k, v in labels.items():
                try:
                    out[int(k)] = str(v)
                except (TypeError, ValueError):
                    continue
        segs = data.get("segments")
        if isinstance(segs, list):
            for row in segs:
                if isinstance(row, dict) and row.get("index") is not None and row.get("speaker") is not None:
                    try:
                        out[int(row["index"])] = str(row["speaker"])
                    except (TypeError, ValueError):
                        continue
    return out


class SpeakerBook:
    """Stable speaker numbers across every request.

    A label such as "S2" always means speaker 2, so continuity survives chunk
    boundaries. Anything that is not S<n> (a name, a letter) is given the
    lowest free number the first time it appears and keeps it after that.
    """

    def __init__(self, limit=MAX_SPEAKERS):
        self.limit = limit
        self.named = {}      # normalised non-numeric label -> number
        self.used = set()

    def resolve(self, raw):
        """Raw label -> speaker number, or None if it cannot be used."""
        key = re.sub(r"\s+", " ", (raw or "").strip().lower())
        if not key:
            return None
        m = _SPEAKER_KEY.match(key)
        if m:
            n = int(m.group(1))
            if 1 <= n <= self.limit:
                self.used.add(n)
                return n
            return None
        if key in self.named:
            return self.named[key]
        for n in range(1, self.limit + 1):
            if n not in self.used:
                self.used.add(n)
                self.named[key] = n
                return n
        return None


def label_speakers(segments, host=None, model=None, timeout=None, keep_alive=None,
                   progress_cb=None, cancel_cb=None, progress_base=50.0, progress_span=49.0):
    """Assign a speaker number to each segment. Returns (numbers, info).

    numbers: list parallel to segments, an int or None for each.
    info: what happened, for the UI. status is "ok", "partial" or "failed".
    Cancellation propagates. Ollama and parse failures do not abort the job (the
    transcript is expensive to redo) but they are counted and reported, never
    hidden behind a placeholder label.
    """
    from summarize import ollama_generate, SummaryError, OLLAMA_MODEL

    model_used = model or OLLAMA_MODEL
    numbers = [None] * len(segments)          # what the model actually said
    book = SpeakerBook()
    order = [i for i, s in enumerate(segments) if (s.get("text") or "").strip()]
    batches = [order[i:i + MAX_SPEAKER_LINES] for i in range(0, len(order), MAX_SPEAKER_LINES)]
    failed, first_error = 0, None

    for n, batch in enumerate(batches):
        if cancel_cb is not None and cancel_cb():
            raise TranscriptionCancelled()

        earlier = [i for i in order[:order.index(batch[0])] if numbers[i] is not None]
        ctx_rows = earlier[-SPEAKER_CONTEXT_LINES:]
        context = ""
        if ctx_rows:
            context = "\nEarlier lines, already labelled (for continuity, do not relabel):\n" + "\n".join(
                "[%d] S%d: %s" % (i, numbers[i], segments[i]["text"].strip()) for i in ctx_rows) + "\n"
        lines = "\n".join("[%d] %s" % (i, segments[i]["text"].strip()) for i in batch)
        prompt = SPEAKER_PROMPT.format(context=context, lines=lines)

        try:
            reply = ollama_generate(prompt, host=host, model=model, timeout=timeout,
                                    keep_alive=keep_alive, temperature=0.1, json_mode=True)
            labels = parse_speaker_labels(reply)
            got = 0
            for i in batch:
                num = book.resolve(labels.get(i))
                if num is not None:
                    numbers[i] = num
                    got += 1
            if got == 0:
                raise ValueError("the reply contained no usable speaker labels")
        except (SummaryError, ValueError) as e:
            failed += 1
            first_error = first_error or str(e)

        if progress_cb:
            progress_cb(min(99.0, progress_base + (n + 1) / len(batches) * progress_span),
                        "Labelling speakers (%d of %d)" % (n + 1, len(batches)))

    said = sum(1 for i in order if numbers[i] is not None)
    info = {"method": SPEAKER_METHOD, "model": model_used, "requests": len(batches),
            "failed_requests": failed, "error": first_error}
    if not order:
        info.update(status="failed", speaker_count=0, error="No speech was found to label.")
    elif said == 0:
        info.update(status="failed", speaker_count=0)
    else:
        info.update(status="partial" if failed else "ok",
                    speaker_count=len({numbers[i] for i in order if numbers[i] is not None}))
    return numbers, info


def apply_speakers(segments, numbers):
    """Write 'Speaker N' onto segments.

    A line the model skipped takes the previous speaker, since consecutive
    lines are most often the same person. Lines before the first labelled one
    take that first speaker. Blank lines are left unlabelled.
    """
    known = [n for n in numbers if n is not None]
    if not known:
        return
    current = known[0]
    for seg, n in zip(segments, numbers):
        if not (seg.get("text") or "").strip():
            continue
        if n is not None:
            current = n
        seg["speaker"] = "Speaker %d" % current


def relabel_speakers(transcript, progress_cb=None, cancel_cb=None):
    """Add or redo speaker labels on a transcript that already exists.

    Whisper is the slow part of a long recording; labelling is seconds to
    minutes. So when labelling failed (Ollama was down) or the result looks
    wrong, only this half needs repeating. If it fails again the previous
    segments are kept as they were and the failure is recorded, so a retry
    can never make a transcript worse.
    """
    segments = [dict(s) for s in (transcript.get("segments") or [])]
    had_speakers = any(s.get("speaker") for s in segments)
    for s in segments:
        s.pop("speaker", None)
    numbers, dia = label_speakers(segments, progress_cb=progress_cb, cancel_cb=cancel_cb,
                                  progress_base=0.0, progress_span=97.0)
    out = dict(transcript)
    if dia["status"] == "failed":
        if had_speakers:
            dia["kept_previous"] = True          # UI: "showing the earlier labels"
            out["segments"] = list(transcript["segments"])
        else:
            out["segments"] = segments
    else:
        apply_speakers(segments, numbers)
        out["segments"] = segments
    out["text"] = to_text(out["segments"])
    out["diarization"] = dia
    return out


def transcribe_with_speakers(path, keeps=None, model_name=None, device=None,
                             compute=None, beam_size=None, language=None,
                             initial_prompt=None, progress_cb=None,
                             cancel_cb=None, audio_seconds=None):
    """Transcribe, then label speakers from the text with Ollama.

    Same output as transcribe_file(), plus a 'speaker' on each segment and a
    'diarization' block saying how it went. progress_cb(pct, stage=None) is
    called with 0-49 during Whisper and 50-99 while labelling.
    """
    segments, info, dev, comp, total = _whisper_segments(
        path, model_name, device, compute, beam_size, language, initial_prompt,
        progress_cb, cancel_cb, audio_seconds, progress_max=49.0)

    # Hand the VRAM back before Ollama loads: an 8 GB card cannot hold both.
    release_model()

    numbers, dia = label_speakers(segments, progress_cb=progress_cb, cancel_cb=cancel_cb)
    if dia["status"] != "failed":
        apply_speakers(segments, numbers)
    if keeps:
        segments = remap_segments(segments, keeps)

    result = _build_result(segments, info, model_name, dev, comp, total, keeps)
    result["diarization"] = dia
    return result
