import os, json, uuid, sqlite3, subprocess, threading, time, shutil, re, traceback, hashlib, mimetypes
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime, timedelta, timezone
from fastapi import FastAPI, Request, HTTPException, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.concurrency import run_in_threadpool

import transcribe
import summarize
import audiocheck

DATA_ROOT = Path(os.getenv("DATA_ROOT", "/media"))
UPLOADS = DATA_ROOT / "uploads"
WORK = DATA_ROOT / "work"
OUTPUTS = DATA_ROOT / "outputs"
DB_PATH = DATA_ROOT / "voice_trimmer.db"
# Where this file lives (/app in the container), so tests can run it elsewhere.
APP_DIR = Path(__file__).resolve().parent
RETENTION_DAYS = int(os.getenv("RETENTION_DAYS", "7"))
CHUNK_SIZE = 8 * 1024 * 1024
# The client may ask for smaller chunks on a slow or metered connection: a
# failed chunk is retried up to 5 times, so an 8 MB chunk can waste 40 MB of
# cellular data, where a 1 MB chunk wastes 5 MB.
CHUNK_SIZE_MIN = 512 * 1024
CHUNK_SIZE_MAX = 16 * 1024 * 1024

for d in (DATA_ROOT, UPLOADS, WORK, OUTPUTS):
    d.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Voice Trimmer")
# JSON and the app shell compress roughly 5x. On a phone this is the cheapest
# win available.
app.add_middleware(GZipMiddleware, minimum_size=500)
app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(APP_DIR / "templates"))

# Global exception handler for cleaner error responses
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """Return consistent JSON errors for unexpected failures."""
    import logging
    logger = logging.getLogger("voice-trimmer")
    logger.error("Unhandled error on %s %s", request.method, request.url.path, exc_info=exc)
    # Must be a Response object. The previous `return {...}, 500` is a tuple,
    # which Starlette cannot send: the handler itself crashed and the client got
    # a bare "Internal Server Error" instead of the JSON the UI reads.
    return JSONResponse({"detail": "An unexpected error occurred. Check the container logs."}, status_code=500)

PRESETS = {
    "meeting": {"label": "Meeting", "threshold": -50.0, "min_silence": 2.0, "auto_threshold": True, "noise": True, "rumble": True, "hiss": False, "clarity": True},
    "lecture": {"label": "Lecture", "threshold": -48.0, "min_silence": 2.5, "auto_threshold": True, "noise": False, "rumble": True, "hiss": False, "clarity": True},
    "noisy": {"label": "Noisy room", "threshold": -45.0, "min_silence": 1.5, "auto_threshold": True, "noise": True, "rumble": True, "hiss": True, "clarity": True},
    "minimal": {"label": "Minimal", "threshold": -55.0, "min_silence": 3.0, "auto_threshold": True, "noise": False, "rumble": False, "hiss": False, "clarity": False},
}

SQL_CREATE_UPLOADS = "CREATE TABLE IF NOT EXISTS uploads (id TEXT PRIMARY KEY, name TEXT NOT NULL, size INTEGER NOT NULL, total_chunks INTEGER NOT NULL, settings_json TEXT NOT NULL, created_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT \'uploading\')"

SQL_CREATE_JOBS = "CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, original_name TEXT NOT NULL, input_path TEXT, status TEXT NOT NULL, stage TEXT NOT NULL, progress REAL NOT NULL DEFAULT 0, error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, duration REAL, meta_json TEXT, silences_json TEXT, cuts_json TEXT, settings_json TEXT, quality_json TEXT, wave_path TEXT, output_path TEXT, output_name TEXT, expiry_at TEXT, pinned INTEGER NOT NULL DEFAULT 0, avg_seconds_per_source_second REAL, analysis_version INTEGER NOT NULL DEFAULT 0, interrupt_count INTEGER NOT NULL DEFAULT 0, transcript_json TEXT, summary_json TEXT, summary_error TEXT)"

# Columns added after the first release. Applied on every startup so an existing
# voice_trimmer.db upgrades in place instead of failing on "no such column".
MIGRATIONS = [
    ("jobs", "analysis_version", "ALTER TABLE jobs ADD COLUMN analysis_version INTEGER NOT NULL DEFAULT 0"),
    ("jobs", "interrupt_count", "ALTER TABLE jobs ADD COLUMN interrupt_count INTEGER NOT NULL DEFAULT 0"),
    ("jobs", "transcript_json", "ALTER TABLE jobs ADD COLUMN transcript_json TEXT"),
    ("jobs", "summary_json", "ALTER TABLE jobs ADD COLUMN summary_json TEXT"),
    ("jobs", "summary_error", "ALTER TABLE jobs ADD COLUMN summary_error TEXT"),
]

THRESHOLD_RANGE = (-90.0, -5.0)
MIN_SILENCE_RANGE = (0.2, 60.0)

# Candidate thresholds for the auto-threshold probe, quietest first.
#
# Why this exists: silencedetect only fires while the signal stays BELOW the
# threshold. A phone or Opus recording typically has a noise floor around
# -35 to -45 dBFS (room noise, mic self-noise, AGC lifting the gain during
# pauses, codec comfort noise). Every fixed preset here sits at -45 dB or
# quieter, so on that material NOTHING is ever below the threshold and the scan
# honestly reports 0% removable. Measuring the file beats guessing.
PROBE_LADDER = [-60, -55, -50, -45, -42, -39, -36, -33, -30, -27, -24, -21]
PROBE_SLICES = 3
PROBE_SLICE_SECONDS = 45.0
# A ladder step has to remove at least this much of the sample to count as
# "this threshold actually finds pauses".
PROBE_MIN_PCT = 2.0

# A job interrupted by a container restart is requeued, but only so many times.
# Without this, a file that reliably crashes ffmpeg would be retried forever by
# `restart: unless-stopped`.
MAX_INTERRUPTS = 2

# Tracks the one job the worker is currently running, and the ffmpeg process it
# is currently blocked on, so the cancel endpoint can kill it. Only ever written
# by the worker thread and the cancel endpoint, both under ACTIVE_LOCK.
ACTIVE = {"job_id": None, "proc": None, "cancel": False}
ACTIVE_LOCK = threading.Lock()

class JobCancelled(Exception):
    """Raised inside the worker when the user cancels the running job."""

def active_begin(job_id):
    with ACTIVE_LOCK:
        ACTIVE["job_id"] = job_id
        ACTIVE["proc"] = None
        ACTIVE["cancel"] = False

def active_end():
    with ACTIVE_LOCK:
        ACTIVE["job_id"] = None
        ACTIVE["proc"] = None
        ACTIVE["cancel"] = False

def active_set_proc(proc):
    with ACTIVE_LOCK:
        ACTIVE["proc"] = proc
        return ACTIVE["cancel"]

def active_cancelled():
    with ACTIVE_LOCK:
        return ACTIVE["cancel"]

def raise_if_cancelled():
    if active_cancelled():
        raise JobCancelled()

def request_cancel(job_id):
    """Flag the running job and kill whatever ffmpeg process it is blocked on.
    Returns True if the job was the one actually running."""
    with ACTIVE_LOCK:
        if ACTIVE["job_id"] != job_id:
            return False
        ACTIVE["cancel"] = True
        proc = ACTIVE["proc"]
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            traceback.print_exc()
    return True

def spawn_ffmpeg(cmd, **kwargs):
    """Popen wrapper that registers the process for cancellation."""
    raise_if_cancelled()
    proc = subprocess.Popen(cmd, **kwargs)
    if active_set_proc(proc):
        # Cancelled between the check and the spawn.
        try:
            proc.terminate()
        except Exception:
            pass
        raise JobCancelled()
    return proc

def now_iso():
    return datetime.now(timezone.utc).isoformat()

@contextmanager
def db():
    # Commits on clean exit, rolls back on exception, and always closes. The
    # previous version returned a bare connection, so every `with db()` block
    # leaked its connection until garbage collection.
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        with con:
            yield con
    finally:
        con.close()

def init_db():
    with db() as con:
        # WAL lets the 1.5s status polling read while the worker writes progress.
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute(SQL_CREATE_UPLOADS)
        con.execute(SQL_CREATE_JOBS)
        for table, column, ddl in MIGRATIONS:
            have = {r["name"] for r in con.execute("PRAGMA table_info(" + table + ")").fetchall()}
            if column not in have:
                con.execute(ddl)

def row_to_job(row):
    if not row:
        return None
    x = dict(row)
    for k in ("meta_json", "silences_json", "cuts_json", "settings_json", "quality_json",
              "transcript_json", "summary_json"):
        v = x.pop(k, None)
        x[k[:-5]] = json.loads(v) if v else None
    return x

def get_job(job_id):
    with db() as con:
        return row_to_job(con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())

def update_job(job_id, **fields):
    if not fields:
        return
    fields["updated_at"] = now_iso()
    cols, vals = [], []
    for k, v in fields.items():
        if k in ("meta", "silences", "cuts", "settings", "quality", "transcript", "summary"):
            k = k + "_json"
            v = json.dumps(v)
        cols.append(k + "=?")
        vals.append(v)
    vals.append(job_id)
    with db() as con:
        con.execute("UPDATE jobs SET " + ",".join(cols) + " WHERE id=?", vals)

def clamp(value, low, high, fallback):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return fallback
    if v != v:  # NaN
        return fallback
    return max(low, min(high, v))

def apply_scan_settings(settings, incoming):
    """Merge a client payload into a job's stored settings, validating the two
    values that drive silencedetect. Returns the merged dict."""
    incoming = incoming or {}
    preset_key = incoming.get("preset")
    if preset_key in PRESETS:
        settings.update(PRESETS[preset_key])
        settings["preset"] = preset_key
    for key in ("noise", "rumble", "hiss", "clarity", "auto_split", "auto_threshold"):
        if key in incoming:
            settings[key] = bool(incoming[key])
    if incoming.get("format") in OUTPUT_FORMATS:
        settings["format"] = incoming["format"]
    if incoming.get("threshold") is not None:
        settings["threshold"] = clamp(incoming["threshold"], THRESHOLD_RANGE[0], THRESHOLD_RANGE[1], settings.get("threshold", -50.0))
        # An explicitly chosen threshold wins. Otherwise auto would immediately
        # overwrite the number the user just typed.
        if "auto_threshold" not in incoming:
            settings["auto_threshold"] = False
    if incoming.get("min_silence") is not None:
        settings["min_silence"] = clamp(incoming["min_silence"], MIN_SILENCE_RANGE[0], MIN_SILENCE_RANGE[1], settings.get("min_silence", 2.0))
    settings["threshold"] = clamp(settings.get("threshold"), THRESHOLD_RANGE[0], THRESHOLD_RANGE[1], -50.0)
    settings["min_silence"] = clamp(settings.get("min_silence"), MIN_SILENCE_RANGE[0], MIN_SILENCE_RANGE[1], 2.0)
    settings["auto_threshold"] = bool(settings.get("auto_threshold", True))
    if settings.get("format") not in OUTPUT_FORMATS:
        settings["format"] = "wav"
    return settings

def format_seconds(v):
    if v is None:
        return "Unknown"
    s = max(0, int(round(v)))
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if h:
        return str(h) + "h " + str(m) + "m " + str(s) + "s"
    if m:
        return str(m) + "m " + str(s) + "s"
    return str(s) + "s"

def format_bytes(v):
    if v is None:
        return "Unknown"
    units = ["B", "KB", "MB", "GB", "TB"]
    size = float(v)
    for u in units:
        if size < 1024 or u == units[-1]:
            return (str(int(size)) + " B") if u == "B" else ("%.1f %s" % (size, u))
        size /= 1024

def ffprobe(path):
    out = subprocess.check_output(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)], text=True)
    return json.loads(out)

def media_metadata(path):
    data = ffprobe(path)
    fmt = data.get("format", {})
    audio = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), {})
    duration = float(fmt.get("duration") or audio.get("duration") or 0)
    meta = {
        "duration": duration,
        "duration_display": format_seconds(duration),
        "file_size": path.stat().st_size,
        "file_size_display": format_bytes(path.stat().st_size),
        "codec": audio.get("codec_long_name") or audio.get("codec_name") or "Unknown",
        "sample_rate": audio.get("sample_rate"),
        "channels": audio.get("channels"),
    }
    return duration, meta

def quality_one(path):
    """astats + ebur128 for one (short) file."""
    unknown = {"clipping": False, "clipping_count": 0, "volume_note": "unknown", "integrated_lufs": None}
    try:
        proc = spawn_ffmpeg(
            ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af", "astats=metadata=1:reset=1,ebur128", "-f", "null", "-"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
        _, out = proc.communicate(timeout=180)
        if proc.returncode != 0:
            return unknown
    except JobCancelled:
        raise
    except Exception:
        return unknown

    clip_hits = len(re.findall(r"Peak level dB:\s*0\.0", out)) + len(re.findall(r"Flat factor:\s*[1-9]", out))
    lufs_matches = re.findall(r"I:\s*(-?[\d.]+)\s*LUFS", out)
    integrated = float(lufs_matches[-1]) if lufs_matches else None
    return {"clipping": clip_hits > 0, "clipping_count": clip_hits,
            "volume_note": None, "integrated_lufs": integrated}

def quality_report(paths):
    """Merge per-slice quality into one report.

    This used to run over the WHOLE recording with a 180s timeout, so a
    multi-hour file always blew the timeout and silently reported "unknown" --
    the clipping and volume panel was meaningless on exactly the long files it
    mattered for. Running it on the same short slices the threshold probe uses
    makes it finish, and stay accurate enough to be worth showing.
    """
    if not paths:
        return {"clipping": False, "clipping_count": 0, "volume_note": "unknown", "integrated_lufs": None}
    clip_count, lufs = 0, []
    for path in paths:
        one = quality_one(path)
        clip_count += one["clipping_count"]
        if one["integrated_lufs"] is not None:
            lufs.append(one["integrated_lufs"])
    integrated = round(sum(lufs) / len(lufs), 1) if lufs else None

    volume_note = "unknown"
    if integrated is not None:
        volume_note = "normal"
        if integrated < -32:
            volume_note = "quiet"
        elif integrated > -14:
            volume_note = "loud"

    return {"clipping": clip_count > 0, "clipping_count": clip_count,
            "volume_note": volume_note, "integrated_lufs": integrated,
            "sampled": True}

def normalize_ranges(ranges, duration):
    cleaned = []
    for item in ranges:
        s = max(0.0, min(float(item["start"]), duration))
        e = max(0.0, min(float(item["end"]), duration))
        if e - s >= 0.03:
            cleaned.append({"start": s, "end": e})
    cleaned.sort(key=lambda x: x["start"])
    merged = []
    for item in cleaned:
        if not merged or item["start"] > merged[-1]["end"] + 0.02:
            merged.append(item)
        else:
            merged[-1]["end"] = max(merged[-1]["end"], item["end"])
    return [{"start": round(x["start"], 3), "end": round(x["end"], 3)} for x in merged]

def complement_ranges(cuts, duration):
    keeps, pointer = [], 0.0
    for c in normalize_ranges(cuts, duration):
        if c["start"] > pointer + 0.02:
            keeps.append({"start": pointer, "end": c["start"]})
        pointer = max(pointer, c["end"])
    if pointer < duration - 0.02:
        keeps.append({"start": pointer, "end": duration})
    return keeps

_FF_NUMBER = r"(-?\d+(?:\.\d+)?(?:e[-+]?\d+)?)"
SILENCE_START_RE = re.compile(r"silence_start:\s*" + _FF_NUMBER)
SILENCE_END_RE = re.compile(r"silence_end:\s*" + _FF_NUMBER)

def parse_silences(path, threshold, min_silence, duration, progress_cb=None):
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
           "-af", "silencedetect=noise=" + str(threshold) + "dB:d=" + str(min_silence),
           "-f", "null", "-progress", "pipe:1", "-"]
    proc = spawn_ffmpeg(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
    err_lines = []

    def reader():
        for line in proc.stderr:
            err_lines.append(line)

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    for line in proc.stdout:
        line = line.strip()
        if line.startswith("out_time_ms=") and duration > 0:
            try:
                micros = int(line.split("=", 1)[1])
                pct = min(95.0, micros / 1000000 / duration * 100)
                if progress_cb:
                    progress_cb(pct)
            except ValueError:
                pass
    code = proc.wait()
    t.join(timeout=5)
    if code != 0:
        # Without this, a failed ffmpeg run returned an empty silence list and
        # the job landed in "review" reporting 0.0% removable with no error --
        # indistinguishable from a recording that genuinely has no pauses.
        raise RuntimeError("FFmpeg could not scan this recording for pauses: " + "".join(err_lines[-12:]).strip())

    silences, current = [], None
    for line in err_lines:
        m = SILENCE_START_RE.search(line)
        if m:
            current = max(0.0, float(m.group(1)))
            continue
        m = SILENCE_END_RE.search(line)
        if m and current is not None:
            end = float(m.group(1))
            if end > current:
                silences.append({"start": round(current, 3), "end": round(end, 3)})
            current = None
    if current is not None and duration > current:
        silences.append({"start": round(current, 3), "end": round(duration, 3)})
    return normalize_ranges(silences, duration)

def probe_slices(path, duration, tmpdir, register):
    """Cut a few short slices spread through the recording, mono, at the file's
    OWN sample rate. Resampling down would lowpass the noise floor and make a
    hissy recording look quieter than it really is, which is the whole thing we
    are trying to measure."""
    span = PROBE_SLICES * PROBE_SLICE_SECONDS
    if duration <= span:
        starts, secs = [0.0], max(1.0, duration)
    else:
        usable = duration - PROBE_SLICE_SECONDS
        starts = [usable * (i + 0.5) / PROBE_SLICES for i in range(PROBE_SLICES)]
        secs = PROBE_SLICE_SECONDS
    made = []
    for i, start in enumerate(starts):
        out = Path(tmpdir) / ("probe_" + str(i) + ".wav")
        # -ss before -i so long files seek instead of decoding from the top.
        cmd = ["ffmpeg", "-y", "-v", "error", "-ss", format(start, ".3f"), "-t", format(secs, ".3f"),
               "-i", str(path), "-ac", "1", "-c:a", "pcm_s16le", str(out)]
        proc = (spawn_ffmpeg if register else subprocess.Popen)(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        _, err = proc.communicate()
        if proc.returncode == 0 and out.exists() and out.stat().st_size > 1000:
            made.append(out)
    return made, secs * len(made)

def count_silence(path, threshold, min_silence, register):
    """Total silent seconds and span count for one file at one threshold."""
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
           "-af", "silencedetect=noise=" + str(threshold) + "dB:d=" + str(min_silence),
           "-f", "null", "-"]
    proc = (spawn_ffmpeg if register else subprocess.Popen)(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    _, err = proc.communicate()
    total, current, spans = 0.0, None, 0
    for line in (err or "").splitlines():
        m = SILENCE_START_RE.search(line)
        if m:
            current = max(0.0, float(m.group(1)))
            continue
        m = SILENCE_END_RE.search(line)
        if m and current is not None:
            total += max(0.0, float(m.group(1)) - current)
            spans += 1
            current = None
    return total, spans

def probe_from_parts(parts, sampled, min_silence, register=True):
    """Ladder of thresholds against pre-extracted slices."""
    rows = []
    if not parts or sampled <= 0:
        return {"rows": [], "recommended": None, "sampled_seconds": 0,
                "reason": "The recording could not be sampled."}
    for thr in PROBE_LADDER:
        if register:
            raise_if_cancelled()
        total, spans = 0.0, 0
        for part in parts:
            t, n = count_silence(part, thr, min_silence, register)
            total += t
            spans += n
        rows.append({"threshold": float(thr), "pct": round(total / sampled * 100, 1), "spans": spans})

    best = max((r["pct"] for r in rows), default=0.0)
    if best < PROBE_MIN_PCT:
        return {"rows": rows, "recommended": None, "sampled_seconds": round(sampled),
                "reason": "No clear pauses at any threshold. This recording may be continuous speech."}
    # The quietest threshold that gets within 10% of the best result. Quietest is
    # safest: a higher threshold starts counting quiet speech as silence.
    target = best * 0.9
    recommended = next(r["threshold"] for r in rows if r["pct"] >= target)
    return {"rows": rows, "recommended": recommended, "sampled_seconds": round(sampled),
            "reason": "Measured on " + str(round(sampled)) + "s sampled across the recording."}

def probe_threshold(path, duration, min_silence, register=True):
    """Standalone probe: extracts its own slices into a temp dir, then discards
    them. Used by the on-demand endpoint."""
    import tempfile
    with tempfile.TemporaryDirectory() as tmpdir:
        parts, sampled = probe_slices(path, duration, tmpdir, register)
        return probe_from_parts(parts, sampled, min_silence, register)

def make_waveform(path, out_png):
    proc = spawn_ffmpeg(["ffmpeg", "-y", "-v", "error", "-i", str(path), "-filter_complex",
                         "aformat=channel_layouts=mono,showwavespic=s=2400x260:colors=8a8a8a",
                         "-frames:v", "1", str(out_png)],
                        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    _, err = proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError("FFmpeg could not build the waveform preview: " + (err or "").strip()[-400:])

def audio_effects(settings):
    filters = []
    if settings.get("noise"):
        filters.append("afftdn=nf=-25")
    if settings.get("rumble"):
        filters.append("highpass=f=80")
    if settings.get("hiss"):
        filters.append("lowpass=f=8000")
    if settings.get("clarity"):
        filters += ["equalizer=f=3000:width_type=q:width=1.4:g=2.5",
                     "acompressor=threshold=0.08:ratio=3:attack=20:release=180:makeup=3",
                     "loudnorm=I=-20:LRA=11:TP=-2"]
    return ",".join(filters)

# Output formats, with the bytes-per-second each one costs to download. These
# are all speech settings: mono, and no more bandwidth than a voice needs.
# The old mp3 setting was -q:a 3 (~190 kbps VBR, stereo), which is music-grade
# and made the download 8x bigger than it needed to be.
OUTPUT_FORMATS = {
    "wav":  {"label": "WAV - largest, best for transcription", "bytes_per_second": 32000,
             "args": ["-c:a", "pcm_s16le", "-ar", "16000", "-ac", "1"]},
    "m4a":  {"label": "M4A - small, good quality", "bytes_per_second": 8000,
             "args": ["-c:a", "aac", "-b:a", "64k", "-ar", "24000", "-ac", "1"]},
    "mp3":  {"label": "MP3 - small, plays anywhere", "bytes_per_second": 8000,
             "args": ["-c:a", "libmp3lame", "-b:a", "64k", "-ar", "24000", "-ac", "1"]},
    "opus": {"label": "Opus - smallest, best on mobile data", "bytes_per_second": 4100,
             "args": ["-c:a", "libopus", "-b:a", "24k", "-ac", "1", "-application", "voip"]},
}
OUTPUT_EXT = {"wav": "wav", "m4a": "m4a", "mp3": "mp3", "opus": "ogg"}

def codec_args(fmt):
    spec = OUTPUT_FORMATS.get(fmt) or OUTPUT_FORMATS["wav"]
    return list(spec["args"])

def ffmpeg_keep_filter(keeps, effects):
    if not keeps:
        raise RuntimeError("No audio remains after your edits. Restore at least one section before processing.")
    parts, labels = [], []
    for i, seg in enumerate(keeps):
        lbl = "a" + str(i)
        parts.append("[0:a]atrim=start=" + format(seg["start"], ".3f") + ":end=" + format(seg["end"], ".3f") + ",asetpts=PTS-STARTPTS[" + lbl + "]")
        labels.append("[" + lbl + "]")
    src = labels[0]
    if len(labels) > 1:
        parts.append("".join(labels) + "concat=n=" + str(len(labels)) + ":v=0:a=1[joined]")
        src = "[joined]"
    parts.append((src + effects + "[outa]") if effects else (src + "anull[outa]"))
    return ";".join(parts)

# Linux refuses a single command-line argument of 128 KiB or more, which a long
# recording with well over a thousand pauses reaches.
MAX_GRAPH_ARG = 100_000

def filter_args(graph, tmpdir):
    """ffmpeg arguments for the filter graph: inline, or from a file when long."""
    if len(graph) < MAX_GRAPH_ARG:
        return ["-filter_complex", graph]
    script = Path(tmpdir) / "filter_graph.txt"
    script.write_text(graph, encoding="utf-8")
    # "-/option file" needs FFmpeg 7.0 or newer, which the image ships.
    return ["-/filter_complex", str(script)]

def run_export(job, cuts, settings):
    input_path = Path(job["input_path"])
    duration = float(job["duration"])
    cuts = normalize_ranges(cuts, duration)
    keeps = complement_ranges(cuts, duration)
    effects = audio_effects(settings)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(job["original_name"]).stem).strip("._") or "recording"
    fmt = settings.get("format", "wav")
    ext = OUTPUT_EXT.get(fmt, fmt)
    out_dir = OUTPUTS / job["id"]
    # Start from an empty folder. Parts left by an earlier or cancelled export
    # would otherwise be packed into this run's split archive.
    update_job(job["id"], output_path=None, output_name=None, expiry_at=None)
    shutil.rmtree(out_dir, ignore_errors=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    graph_dir = WORK / job["id"]
    graph_dir.mkdir(parents=True, exist_ok=True)

    groups = [keeps]
    if settings.get("auto_split"):
        split_len = float(settings.get("split_seconds", 20))
        long_cuts = [c for c in cuts if c["end"] - c["start"] >= split_len]
        groups, current = [], []
        for k in keeps:
            if any(abs(k["start"] - c["end"]) < 0.03 for c in long_cuts) and current:
                groups.append(current)
                current = []
            current.append(k)
        if current:
            groups.append(current)
        if not groups:
            groups = [keeps]

    outputs = []
    start_time = time.time()
    for idx, group in enumerate(groups, start=1):
        name = (stem + "_cleaned." + ext) if len(groups) == 1 else (stem + "_part_" + str(idx).zfill(3) + "." + ext)
        out_path = out_dir / name
        graph = ffmpeg_keep_filter(group, effects)
        cmd = ["ffmpeg", "-y", "-hide_banner", "-nostats", "-i", str(input_path)] + filter_args(
               graph, graph_dir) + ["-map", "[outa]"] + codec_args(fmt) + [
               "-progress", "pipe:1", str(out_path)]
        proc = spawn_ffmpeg(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        err = []
        drain = threading.Thread(target=lambda: [err.append(l) for l in proc.stderr], daemon=True)
        drain.start()
        for line in proc.stdout:
            line = line.strip()
            if line.startswith("out_time_ms="):
                try:
                    elapsed = int(line.split("=", 1)[1]) / 1000000
                    pct = min(98.0, max(1.0, elapsed / duration * 100))
                    update_job(job["id"], status="processing", stage="Creating output " + str(idx) + " of " + str(len(groups)), progress=pct)
                except ValueError:
                    pass
        code = proc.wait()
        drain.join(timeout=5)
        if code != 0:
            raise RuntimeError("FFmpeg export failed: " + "".join(err[-12:]))
        outputs.append(out_path)

    elapsed_total = time.time() - start_time
    per_second = elapsed_total / duration if duration else None

    if len(outputs) == 1:
        return outputs[0], outputs[0].name, per_second
    # Build the archive OUTSIDE out_dir, then move it in. make_archive writing
    # its own .zip into the directory it is walking could otherwise include a
    # partial copy of itself.
    tmp_base = out_dir.parent / (job["id"] + "_split_tmp")
    shutil.make_archive(str(tmp_base), "zip", out_dir)
    final_zip = out_dir / (stem + "_cleaned_split.zip")
    shutil.move(str(tmp_base) + ".zip", final_zip)
    return final_zip, final_zip.name, per_second

def analyze_job(job):
    update_job(job["id"], status="analyzing", stage="Reading recording details", progress=1)
    input_path = Path(job["input_path"])
    duration, meta = media_metadata(input_path)
    update_job(job["id"], duration=duration, meta=meta, stage="Listening to a few samples", progress=4)

    settings = apply_scan_settings(dict(job["settings"] or PRESETS["meeting"]), None)
    work_dir = WORK / job["id"]
    work_dir.mkdir(parents=True, exist_ok=True)
    sample_dir = work_dir / "samples"
    if sample_dir.exists():
        shutil.rmtree(sample_dir, ignore_errors=True)
    sample_dir.mkdir(parents=True, exist_ok=True)

    try:
        # One set of short slices, shared by the quality check and the threshold
        # probe. Both used to walk the entire recording.
        raise_if_cancelled()
        parts, sampled = probe_slices(input_path, duration, sample_dir, True)

        raise_if_cancelled()
        quality = quality_report(parts)
        update_job(job["id"], quality=quality, stage="Checking audio problems", progress=6)

        # Optional AADD check (noise, hum, clipping, reverb, dropouts). Off or
        # missing model -> None, and the recording carries on untouched.
        raise_if_cancelled()
        try:
            found = audiocheck.check(parts)
            if found:
                quality["audio_check"] = found
                update_job(job["id"], quality=quality, stage="Locating audio problems", progress=7)
                found["stretches"] = audiocheck.stretches(
                    input_path, work_dir, duration, [f["id"] for f in found["findings"]])
        except JobCancelled:
            raise
        except Exception:
            traceback.print_exc()
        update_job(job["id"], quality=quality, stage="Working out the right silence level", progress=8)

        # Pick the threshold from the recording instead of from a fixed preset.
        # A phone/Opus recording's noise floor often sits ABOVE every preset
        # value, in which case nothing is ever "below the threshold" and the
        # scan truthfully reports 0% removable. This is the whole reason the app
        # "could not sense silence".
        preset_threshold = settings["threshold"]
        probe = None
        if settings.get("auto_threshold", True):
            try:
                raise_if_cancelled()
                probe = probe_from_parts(parts, sampled, float(settings["min_silence"]), True)
                if probe.get("recommended") is not None:
                    settings["threshold"] = probe["recommended"]
            except JobCancelled:
                raise
            except Exception:
                traceback.print_exc()
                probe = None
        if probe is not None:
            meta["auto_threshold"] = {
                "mode": "auto",
                "used": settings["threshold"],
                "preset_suggested": preset_threshold,
                "changed": settings["threshold"] != preset_threshold,
                "recommended": probe.get("recommended"),
                "reason": probe.get("reason"),
                "sampled_seconds": probe.get("sampled_seconds"),
                "ladder": probe.get("rows") or [],
            }
            update_job(job["id"], settings=settings, meta=meta)
    except JobCancelled:
        shutil.rmtree(sample_dir, ignore_errors=True)
        raise

    raise_if_cancelled()
    update_job(job["id"], quality=quality, stage="Scanning the full recording for pauses", progress=10)

    def cb(pct):
        update_job(job["id"], stage="Scanning the full recording for pauses", progress=round(10 + pct * 0.8, 1))

    silences = parse_silences(input_path, float(settings["threshold"]), float(settings["min_silence"]), duration, cb)
    removed = sum(x["end"] - x["start"] for x in silences)
    meta["threshold"] = settings["threshold"]
    meta["min_silence"] = settings["min_silence"]
    meta["removable_seconds"] = removed
    meta["removable_display"] = format_seconds(removed)
    meta["estimated_output_seconds"] = max(0, duration - removed)
    meta["estimated_output_display"] = format_seconds(meta["estimated_output_seconds"])
    meta["reduction_percent"] = round((removed / duration * 100) if duration else 0, 1)
    meta["silence_count"] = len(silences)
    out_secs = meta["estimated_output_seconds"]
    meta["download_estimates"] = {
        k: {"bytes": int(out_secs * v["bytes_per_second"]),
            "display": format_bytes(int(out_secs * v["bytes_per_second"]))}
        for k, v in OUTPUT_FORMATS.items()
    }

    if removed <= 0 and "auto_threshold" not in meta:
        # The scan came up empty and nothing has measured the file yet (auto was
        # switched off). Measure now, so the 0% result arrives with an
        # explanation and a workable number instead of leaving the user to
        # guess -- which is what made this app look like it "cannot sense
        # silence".
        try:
            explain = probe_from_parts(parts, sampled, float(settings["min_silence"]), True)
            meta["auto_threshold"] = {
                # Measured only to explain an empty result; it did not choose
                # the threshold that was used.
                "mode": "explain",
                "used": settings["threshold"],
                "preset_suggested": settings["threshold"],
                "changed": False,
                "recommended": explain.get("recommended"),
                "reason": explain.get("reason"),
                "sampled_seconds": explain.get("sampled_seconds"),
                "ladder": explain.get("rows") or [],
            }
        except JobCancelled:
            raise
        except Exception:
            traceback.print_exc()

    shutil.rmtree(sample_dir, ignore_errors=True)

    raise_if_cancelled()
    update_job(job["id"], stage="Building waveform preview", progress=92, silences=silences, cuts=silences, meta=meta)
    wave_dir = WORK / job["id"]
    wave_dir.mkdir(parents=True, exist_ok=True)
    wave_path = wave_dir / "waveform.png"
    make_waveform(input_path, wave_path)

    with db() as con:
        avg_row = con.execute(
            "SELECT AVG(avg_seconds_per_source_second) AS a FROM jobs WHERE avg_seconds_per_source_second IS NOT NULL"
        ).fetchone()
    est_rate = avg_row["a"] if avg_row and avg_row["a"] else 0.35
    meta["estimated_processing_seconds"] = round(duration * est_rate)
    meta["estimated_processing_display"] = format_seconds(meta["estimated_processing_seconds"])

    # analysis_version and the new cuts/status land in ONE update so a polling
    # client never sees fresh cuts carrying a stale version, or the reverse.
    update_job(job["id"], status="review", stage="Ready for review", progress=100,
               wave_path=str(wave_path), meta=meta, settings=settings, interrupt_count=0,
               analysis_version=int(job.get("analysis_version") or 0) + 1)

VOCAB_PATH = Path(os.getenv("WHISPER_VOCAB") or APP_DIR / "vocab.txt")

def whisper_prompt():
    """Domain vocabulary fed to Whisper as initial_prompt. Costs no extra
    compute and helps with proper nouns. Lines starting with # are comments.
    A missing, unreadable or empty file means no prompt."""
    try:
        if VOCAB_PATH.is_file():
            lines = VOCAB_PATH.read_text(encoding="utf-8-sig").splitlines()
            text = "\n".join(l for l in lines if not l.lstrip().startswith("#")).strip()
            return text[:900] or None
    except Exception:
        pass
    return None

def transcribe_job(job):
    """Transcribe the trimmed export if there is one, else the original.

    settings["use_speakers"] adds speaker labels after Whisper.
    settings["speakers_only"] labels an EXISTING transcript and skips Whisper
    (and the audio) entirely. Both are set explicitly by the queueing
    endpoints, so neither can be inherited from an earlier run.
    """
    settings = job["settings"] or {}

    def cb(pct, stage="Transcribing"):
        update_job(job["id"], stage=stage or "Transcribing", progress=round(min(98.0, 2 + pct * 0.96), 1))

    done_status = "complete" if job.get("output_path") else "review"
    old = job.get("transcript") or {}
    if settings.get("speakers_only") and old.get("segments"):
        update_job(job["id"], status="transcribing", stage="Labelling speakers", progress=2)
        result = transcribe.relabel_speakers(old, progress_cb=cb, cancel_cb=active_cancelled)
        update_job(job["id"], status=done_status, stage="Speaker labels ready", progress=100,
                   transcript=result, error=None, interrupt_count=0)
        return result

    source, keeps = None, None
    if job.get("output_path") and Path(job["output_path"]).exists() and \
            not str(job["output_path"]).endswith(".zip"):
        # Transcribe what was actually produced, and remap its timestamps back
        # onto the original recording using the cuts that made it.
        source = Path(job["output_path"])
        duration = float(job["duration"] or 0)
        keeps = complement_ranges(job["cuts"] or [], duration) if duration else None
    elif job.get("input_path") and Path(job["input_path"]).exists():
        source = Path(job["input_path"])
    if source is None:
        raise RuntimeError("Neither the output nor the original recording is on disk to transcribe.")

    update_job(job["id"], status="transcribing", stage="Loading the speech model", progress=2)

    try:
        run = transcribe.transcribe_with_speakers if settings.get("use_speakers") else transcribe.transcribe_file
        result = run(source, keeps=keeps, model_name=settings.get("whisper_model"),
                     initial_prompt=whisper_prompt(), progress_cb=cb, cancel_cb=active_cancelled)
    finally:
        # Give the VRAM straight back: on 8 GB, Ollama cannot load beside it.
        transcribe.release_model()

    result["source"] = "trimmed output" if keeps else "original recording"
    update_job(job["id"], status=done_status, stage="Transcript ready", progress=100,
               transcript=result, error=None, interrupt_count=0)
    return result

def summarize_job(job):
    """Summarise the existing transcript.

    Summarising is an ENRICHMENT of a recording that has already succeeded --
    the trimmed export and the transcript are done and saved before this ever
    runs. A failure here (Ollama down, a model that returns nothing, a stray
    bug) must not take the whole job down to "failed" and bury that already-
    finished work: it only used to because this function had no error handling
    of its own, so any exception fell through to the worker loop's blanket
    catch-all, which marks the ENTIRE job failed regardless of which step broke.
    Cancellation is the one exception that still needs to propagate -- the
    worker loop's cancel handling depends on seeing that exception type.
    """
    transcript = job.get("transcript") or {}
    segments = transcript.get("segments") or []
    if not segments:
        raise RuntimeError("Transcribe this recording before summarising it.")
    settings = job["settings"] or {}
    done_status = "complete" if job.get("output_path") else "review"
    update_job(job["id"], status="summarizing", stage="Summarising", progress=2)

    def cb(pct, stage):
        update_job(job["id"], stage=stage, progress=round(min(98.0, 2 + pct * 0.96), 1))

    try:
        result = summarize.summarize_segments(
            segments, model=settings.get("ollama_model"),
            progress_cb=cb, cancel_cb=active_cancelled,
            timeline=transcript.get("timeline", "original"))
    except summarize.SummaryCancelled:
        raise
    except Exception as e:
        update_job(job["id"], status=done_status, stage="Transcript ready",
                   progress=100, summary_error=str(e), interrupt_count=0)
        return None
    update_job(job["id"], status=done_status,
               stage="Summary ready", progress=100, summary=result, summary_error=None, error=None,
               interrupt_count=0)
    return result

TEXT_STATUSES = ("queued_transcription", "transcribing", "queued_summary", "summarizing")

def has_output(job):
    return bool(job.get("output_path")) and Path(job["output_path"]).exists()

def settle_stopped(job, stage, error=None):
    """Record a cancelled or failed step. Transcribing or summarising a finished
    recording must leave it "complete": otherwise its download disappears and
    the retention sweep never removes it."""
    if job["status"] in TEXT_STATUSES and has_output(job):
        update_job(job["id"], status="complete", stage=stage, progress=100, error=error,
                   interrupt_count=0)
    else:
        update_job(job["id"], status="failed" if error else "cancelled", stage=stage,
                   progress=0, error=error)

def worker_loop():
    last_cleanup = 0.0
    while True:
        try:
            with db() as con:
                row = con.execute(
                    "SELECT * FROM jobs WHERE status IN (\'queued_analysis\',\'queued_processing\',"
                    "\'queued_transcription\',\'queued_summary\') ORDER BY created_at LIMIT 1"
                ).fetchone()
            job = row_to_job(row)
            if job:
                active_begin(job["id"])
                try:
                    if job["status"] == "queued_analysis":
                        analyze_job(job)
                    elif job["status"] == "queued_transcription":
                        transcribe_job(job)
                    elif job["status"] == "queued_summary":
                        summarize_job(job)
                    else:
                        update_job(job["id"], status="processing", stage="Preparing export", progress=1)
                        out_path, out_name, per_second = run_export(job, job["cuts"] or [], job["settings"] or PRESETS["meeting"])
                        raise_if_cancelled()
                        expiry = (datetime.now(timezone.utc) + timedelta(days=RETENTION_DAYS)).isoformat()
                        update_job(job["id"], status="complete", stage="Ready to download", progress=100,
                                   output_path=str(out_path), output_name=out_name, expiry_at=expiry,
                                   avg_seconds_per_source_second=per_second, interrupt_count=0)
                except Exception as e:
                    # A cancel kills ffmpeg, which surfaces here as a non-zero
                    # exit rather than JobCancelled, so the flag decides how the
                    # job is recorded -- not the exception type.
                    if isinstance(e, (JobCancelled, transcribe.TranscriptionCancelled,
                                      summarize.SummaryCancelled)) or active_cancelled():
                        settle_stopped(job, "Cancelled at your request")
                    else:
                        traceback.print_exc()
                        settle_stopped(job, "Processing failed", error=str(e))
                finally:
                    transcribe.release_model()
                    active_end()
        except Exception:
            # Was a bare `pass`, which hid every worker-level fault (DB locked,
            # disk full) from the container logs.
            traceback.print_exc()
        if time.time() - last_cleanup > 300:
            last_cleanup = time.time()
            try:
                cleanup_expired()
            except Exception:
                traceback.print_exc()
        time.sleep(1)

def delete_job_files(job_id, input_path, output_path):
    """Remove the upload, every export (including split parts and leftovers from
    earlier runs) and the preview files for one job."""
    for item in (input_path, output_path):
        if not item:
            continue
        p = Path(item)
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
        else:
            p.unlink(missing_ok=True)
    for folder in (OUTPUTS / job_id, WORK / job_id):
        shutil.rmtree(folder, ignore_errors=True)

def mark_deleted(con, job_id, stage):
    # The transcript and summary are copies of what was said, so they go too.
    con.execute(
        "UPDATE jobs SET status='expired', stage=?, output_path=NULL, transcript_json=NULL, "
        "summary_json=NULL, summary_error=NULL, updated_at=? WHERE id=?",
        (stage, now_iso(), job_id))

def cleanup_expired():
    with db() as con:
        rows = con.execute(
            "SELECT id, input_path, output_path FROM jobs WHERE expiry_at IS NOT NULL AND expiry_at < ? AND pinned=0 AND status='complete'",
            (now_iso(),)
        ).fetchall()
        for row in rows:
            try:
                delete_job_files(row["id"], row["input_path"], row["output_path"])
            except OSError:
                traceback.print_exc()
                continue
            mark_deleted(con, row["id"], "Deleted after retention period")
    cleanup_stale_uploads()

def cleanup_stale_uploads():
    """Uploads that were started and never finished."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, RETENTION_DAYS))).isoformat()
    with db() as con:
        rows = con.execute("SELECT id FROM uploads WHERE status='uploading' AND created_at < ?",
                           (cutoff,)).fetchall()
        for row in rows:
            shutil.rmtree(WORK / ("upload_" + row["id"]), ignore_errors=True)
            con.execute("DELETE FROM uploads WHERE id=?", (row["id"],))

def recover_interrupted_jobs():
    """A container restart mid-scan leaves rows stuck in 'analyzing' or
    'processing' forever: the worker only ever picks up 'queued_*', so nothing
    would touch them again and no UI path could either. Requeue them, and give
    up after MAX_INTERRUPTS so a file that reliably kills ffmpeg cannot loop
    forever against `restart: unless-stopped`."""
    requeued, given_up = [], []
    with db() as con:
        rows = con.execute(
            "SELECT id, status, interrupt_count, original_name, output_path FROM jobs "
            "WHERE status IN ('analyzing','processing','transcribing','summarizing')"
        ).fetchall()
        for row in rows:
            count = int(row["interrupt_count"] or 0) + 1
            if count > MAX_INTERRUPTS and row["status"] in TEXT_STATUSES and has_output(dict(row)):
                # The recording itself is finished; only the text step gave up.
                con.execute(
                    "UPDATE jobs SET status='complete', stage='Interrupted by a restart', progress=100, "
                    "error=?, interrupt_count=0, updated_at=? WHERE id=?",
                    ("The last step was interrupted by a restart " + str(count) + " times, so it was not "
                     "retried again. The recording itself is ready.", now_iso(), row["id"]),
                )
                given_up.append(row["id"])
            elif count > MAX_INTERRUPTS:
                con.execute(
                    "UPDATE jobs SET status='failed', stage='Interrupted by a restart', progress=0, "
                    "error=?, interrupt_count=?, updated_at=? WHERE id=?",
                    ("This recording was interrupted by a restart " + str(count) + " times, so it was not "
                     "retried again. Use Re-scan to try once more.", count, now_iso(), row["id"]),
                )
                given_up.append(row["id"])
            else:
                queued = {"analyzing": "queued_analysis", "processing": "queued_processing",
                          "transcribing": "queued_transcription",
                          "summarizing": "queued_summary"}[row["status"]]
                con.execute(
                    "UPDATE jobs SET status=?, stage='Requeued after a restart', progress=0, "
                    "interrupt_count=?, updated_at=? WHERE id=?",
                    (queued, count, now_iso(), row["id"]),
                )
                requeued.append(row["id"])
    if requeued or given_up:
        print("[startup] recovered interrupted jobs: requeued=" + str(requeued) + " gave_up=" + str(given_up), flush=True)
    return {"requeued": requeued, "given_up": given_up}

@app.on_event("startup")
def startup():
    init_db()
    recover_interrupted_jobs()
    threading.Thread(target=worker_loop, daemon=True, name="voice-trimmer-worker").start()

@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    # Request-first argument order. The old ("index.html", {"request": ...})
    # form is deprecated in Starlette and raises TypeError on newer versions,
    # so the app would 500 on the index page after any dependency bump.
    return templates.TemplateResponse(request, "index.html", {})

@app.get("/service-worker.js", include_in_schema=False)
def service_worker():
    # Served from the root: a worker under /static/ could never control "/", so
    # offline fallback and notifications silently did nothing.
    return FileResponse(APP_DIR / "static" / "service-worker.js", media_type="text/javascript",
                        headers={"Cache-Control": "no-cache"})

@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return RedirectResponse(url="/static/icons/icon.svg", status_code=301)

@app.get("/api/health")
def health():
    return {"ok": True, "time": now_iso()}

@app.get("/api/config")
def config():
    return {"presets": PRESETS, "retention_days": RETENTION_DAYS, "chunk_size": CHUNK_SIZE,
            "formats": {k: {"label": v["label"], "bytes_per_second": v["bytes_per_second"]}
                        for k, v in OUTPUT_FORMATS.items()}}

@app.get("/api/library/stats")
def library_stats():
    total_bytes = 0
    total_files = 0
    if OUTPUTS.exists():
        for p in OUTPUTS.rglob("*"):
            if p.is_file():
                total_bytes += p.stat().st_size
                total_files += 1
    return {"total_bytes": total_bytes, "total_display": format_bytes(total_bytes), "file_count": total_files}

UPLOAD_ID_RE = re.compile(r"^[0-9a-f]{32}$")
BUSY_STATUSES = ("analyzing", "processing", "transcribing", "summarizing")

def upload_dir(upload_id):
    """Work directory for an upload session. The id arrives in the URL, so only
    the 32-hex form this server issues is accepted; anything else is a 404
    instead of being spliced into a filesystem path."""
    if not UPLOAD_ID_RE.match(upload_id or ""):
        raise HTTPException(404, "Upload session not found.")
    return WORK / ("upload_" + upload_id)

def safe_ext(filename, default=".audio"):
    """File extension from a client-supplied name, reduced to a short
    alphanumeric token so it is safe to append to a server-side path."""
    suffix = re.sub(r"[^A-Za-z0-9]", "", Path(filename or "").suffix)[:8]
    return ("." + suffix.lower()) if suffix else default

def purge_job(j):
    """Delete a job's files and text and mark it expired. Shared by single and
    batch delete."""
    delete_job_files(j["id"], j.get("input_path"), j.get("output_path"))
    with db() as con:
        mark_deleted(con, j["id"], "Deleted")

@app.post("/api/uploads/start")
async def start_upload(request: Request):
    payload = await request.json()
    name = payload.get("name") or "recording"
    size = int(payload.get("size") or 0)
    settings = payload.get("settings") or {}
    if size <= 0:
        raise HTTPException(400, "File size must be greater than zero.")
    chunk_size = int(clamp(payload.get("chunk_size") or CHUNK_SIZE, CHUNK_SIZE_MIN, CHUNK_SIZE_MAX, CHUNK_SIZE))
    chunk_size = max(CHUNK_SIZE_MIN, (chunk_size // (256 * 1024)) * (256 * 1024))
    upload_id = uuid.uuid4().hex
    total_chunks = (size + chunk_size - 1) // chunk_size
    work_dir = WORK / ("upload_" + upload_id)
    work_dir.mkdir(parents=True, exist_ok=True)
    with db() as con:
        con.execute(
            "INSERT INTO uploads (id, name, size, total_chunks, settings_json, created_at, status) VALUES (?,?,?,?,?,?,?)",
            (upload_id, name, size, total_chunks, json.dumps(settings), now_iso(), "uploading")
        )
    return {"upload_id": upload_id, "chunk_size": chunk_size, "total_chunks": total_chunks}

@app.get("/api/uploads/{upload_id}/status")
def upload_status(upload_id: str):
    work_dir = upload_dir(upload_id)
    with db() as con:
        row = con.execute("SELECT * FROM uploads WHERE id=?", (upload_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Upload session not found. It may have been completed or cancelled already.")
    received = sorted(int(p.stem) for p in work_dir.glob("*.part")) if work_dir.exists() else []
    return {"upload_id": upload_id, "total_chunks": row["total_chunks"], "received_chunks": received, "status": row["status"]}

@app.put("/api/uploads/{upload_id}/chunk/{chunk_index}")
async def upload_chunk(upload_id: str, chunk_index: int, request: Request):
    work_dir = upload_dir(upload_id)
    if not work_dir.exists():
        raise HTTPException(404, "Upload session not found. Start a new upload.")
    with db() as con:
        row = con.execute("SELECT total_chunks FROM uploads WHERE id=?", (upload_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Upload session not found. Start a new upload.")
    # A stray index would otherwise be written as an extra .part file and make
    # the completeness check in complete_upload disagree with itself.
    if chunk_index < 0 or chunk_index >= row["total_chunks"]:
        raise HTTPException(400, "Chunk index is outside this upload.")
    body = await request.body()
    if not body:
        raise HTTPException(400, "Empty chunk received.")
    if len(body) > CHUNK_SIZE_MAX:
        raise HTTPException(413, "Chunk is larger than the maximum allowed size.")
    (work_dir / (str(chunk_index).zfill(8) + ".part")).write_bytes(body)
    return {"ok": True, "chunk_index": chunk_index, "received_bytes": len(body)}

# A client that never got the reply asks again, perhaps while the first request
# is still joining the chunks.
COMPLETE_LOCK = threading.Lock()

@app.post("/api/uploads/{upload_id}/complete")
def complete_upload(upload_id: str):
    with COMPLETE_LOCK:
        return finish_upload(upload_id)

def finish_upload(upload_id):
    work_dir = upload_dir(upload_id)
    with db() as con:
        row = con.execute("SELECT * FROM uploads WHERE id=?", (upload_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Upload session not found.")
    if row["status"] == "complete":
        with db() as con:
            if con.execute("SELECT 1 FROM jobs WHERE id=?", (upload_id,)).fetchone():
                return {"job_id": upload_id}
        raise HTTPException(404, "Upload session not found.")
    parts = sorted(work_dir.glob("*.part"))
    if len(parts) != row["total_chunks"]:
        received = [int(p.stem) for p in parts]
        missing = [i for i in range(row["total_chunks"]) if i not in received]
        raise HTTPException(409, json.dumps({"message": "Chunks are missing.", "missing_chunks": missing}))

    settings = json.loads(row["settings_json"])
    ext = safe_ext(row["name"])
    job_id = upload_id
    final_path = UPLOADS / (job_id + ext)
    with final_path.open("wb") as out:
        for p in parts:
            with p.open("rb") as chunk_file:
                shutil.copyfileobj(chunk_file, out)
    # Every chunk arrived, but did they add up to the file the client announced?
    # A mismatch means a truncated or duplicated chunk; better to say so now than
    # to let ffmpeg fail on a corrupt file later with a confusing error.
    if final_path.stat().st_size != row["size"]:
        got = final_path.stat().st_size
        final_path.unlink(missing_ok=True)
        raise HTTPException(409, json.dumps({
            "message": "The assembled file is " + format_bytes(got) + " but " + format_bytes(row["size"]) +
                       " was expected. Start the upload again.",
            "missing_chunks": []}))
    shutil.rmtree(work_dir, ignore_errors=True)

    preset = PRESETS.get(settings.get("preset", "meeting"), PRESETS["meeting"])
    job_settings = dict(preset)
    job_settings["auto_split"] = False
    job_settings["split_seconds"] = 20.0
    job_settings["format"] = "wav"
    # One code path for merging client settings, so a key added to
    # apply_scan_settings cannot be silently dropped here. auto_threshold used
    # to be lost exactly this way.
    job_settings = apply_scan_settings(job_settings, settings)

    created = now_iso()
    with db() as con:
        con.execute(
            "INSERT INTO jobs (id, original_name, input_path, status, stage, progress, created_at, updated_at, settings_json) VALUES (?,?,?,?,?,?,?,?,?)",
            (job_id, row["name"], str(final_path), "queued_analysis", "Upload complete - queued to scan", 0, created, created, json.dumps(job_settings))
        )
        con.execute("UPDATE uploads SET status=? WHERE id=?", ("complete", upload_id))

    return {"job_id": job_id}

@app.delete("/api/uploads/{upload_id}")
def cancel_upload(upload_id: str):
    work_dir = upload_dir(upload_id)
    shutil.rmtree(work_dir, ignore_errors=True)
    with db() as con:
        con.execute("DELETE FROM uploads WHERE id=?", (upload_id,))
    return {"ok": True}

# Fields the status poll does NOT need. cuts and silences are the same 581-entry
# array twice over: 42 KB of the 40 KB response, re-sent every poll. The region
# editor fetches them once per analysis from /api/jobs/{id} instead.
LIST_OMIT = ("cuts", "silences", "transcript", "summary")

def slim_job(job):
    out = {k: v for k, v in job.items() if k not in LIST_OMIT}
    # Counts, so the client knows whether it needs to fetch the detail at all.
    out["cuts_count"] = len(job.get("cuts") or [])
    out["silences_count"] = len(job.get("silences") or [])
    # Flags only: a transcript is tens of KB and the poll runs every 1.5s.
    tr = job.get("transcript") or None
    out["has_transcript"] = bool(tr)
    out["transcript_words"] = (tr or {}).get("word_count") or 0
    out["transcript_model"] = (tr or {}).get("model")
    dia = (tr or {}).get("diarization") or {}
    out["speaker_status"] = dia.get("status")          # ok | partial | failed | None
    out["speaker_count"] = dia.get("speaker_count") or 0
    out["speaker_error"] = dia.get("error")
    out["has_summary"] = bool(job.get("summary"))
    out["summary_error"] = job.get("summary_error")
    meta = out.get("meta")
    if isinstance(meta, dict) and isinstance(meta.get("auto_threshold"), dict):
        # The ladder is only read when a card is open; keep it out of the poll.
        at = dict(meta["auto_threshold"])
        at.pop("ladder", None)
        at["has_ladder"] = bool(meta["auto_threshold"].get("ladder"))
        meta = dict(meta)
        meta["auto_threshold"] = at
        out["meta"] = meta
    return out

@app.get("/api/jobs")
def list_jobs(request: Request, response: Response, slim: int = 0):
    """The slim payload drops cuts/silences, which is most of the bytes. It is
    OPT-IN via ?slim=1 so a client still running from an old service worker
    cache keeps getting the payload it was written against, instead of silently
    rendering every job as 0% removable until it updates."""
    with db() as con:
        rows = con.execute("SELECT * FROM jobs WHERE status != \'expired\' ORDER BY created_at DESC LIMIT 100").fetchall()
    jobs = [row_to_job(r) for r in rows]
    payload = {"jobs": [slim_job(j) for j in jobs] if slim else jobs}
    # Most polls return byte-identical data. An ETag turns those into a ~150
    # byte 304 instead of a full body.
    body = json.dumps(payload, sort_keys=True, default=str)
    etag = 'W/"' + hashlib.sha1(body.encode()).hexdigest() + '"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "no-cache"
    return payload

@app.get("/api/jobs/{job_id}")
def job_detail(job_id: str):
    j = get_job(job_id)
    if not j:
        raise HTTPException(404, "Job not found.")
    return j

@app.get("/api/jobs/{job_id}/waveform")
def job_waveform(job_id: str):
    j = get_job(job_id)
    if not j or not j.get("wave_path"):
        raise HTTPException(404, "Waveform not ready yet.")
    p = Path(j["wave_path"])
    if not p.exists():
        raise HTTPException(404, "Waveform file missing.")
    return FileResponse(p, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})

@app.get("/api/jobs/{job_id}/audio")
def job_audio(job_id: str, source: str = "input"):
    """Stream the recording so the browser's <audio> element can play it.

    source=input (default): the original upload, in the ORIGINAL timeline --
    what the waveform editor's regions are measured against, so previewing a
    region before deciding Remove/Keep means playing this.
    source=output: the trimmed export, once there is one.
    Range requests (what <audio> uses to seek) are handled by Starlette's
    FileResponse itself; nothing extra is needed here for scrubbing to work.
    """
    j = get_job(job_id)
    if not j:
        raise HTTPException(404, "Job not found.")
    path_str = j.get("output_path") if source == "output" else j.get("input_path")
    if not path_str:
        raise HTTPException(404, "That version of the recording is not available.")
    p = Path(path_str)
    if not p.exists() or p.is_dir():
        raise HTTPException(404, "The audio file is no longer on disk.")
    media_type = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
    return FileResponse(p, media_type=media_type, headers={"Cache-Control": "private, max-age=3600"},
                        filename=None)

@app.post("/api/jobs/{job_id}/process")
async def queue_process(job_id: str, request: Request):
    j = get_job(job_id)
    if not j:
        raise HTTPException(404, "Job not found.")
    if j["status"] != "review":
        raise HTTPException(409, "This job cannot be processed while its status is " + j["status"] + ".")
    payload = await request.json()
    cuts = normalize_ranges(payload.get("cuts") or [], float(j["duration"] or 0))
    settings = apply_scan_settings(dict(j["settings"] or PRESETS["meeting"]), payload)
    output_name = payload.get("output_name")
    if output_name:
        settings["custom_name"] = re.sub(r"[^A-Za-z0-9._ -]+", "_", output_name).strip()
    update_job(job_id, cuts=cuts, settings=settings, status="queued_processing", stage="Queued for processing", progress=0, error=None)
    return {"ok": True}

@app.post("/api/jobs/{job_id}/probe")
async def probe_job(job_id: str, request: Request):
    """Measure what each threshold would remove, on a short sample. Answers
    'what number should I use?' in seconds instead of a full multi-hour scan."""
    j = get_job(job_id)
    if not j:
        raise HTTPException(404, "Job not found.")
    if j["status"] in ("queued_analysis", "analyzing", "queued_processing", "processing",
                       "queued_transcription", "transcribing", "queued_summary", "summarizing"):
        raise HTTPException(409, "Wait for the current job to finish first.")
    if not j.get("input_path") or not Path(j["input_path"]).exists():
        raise HTTPException(409, "The original recording is no longer on disk, so it cannot be measured.")
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    settings = j["settings"] or dict(PRESETS["meeting"])
    min_silence = clamp(payload.get("min_silence", settings.get("min_silence")),
                        MIN_SILENCE_RANGE[0], MIN_SILENCE_RANGE[1], 2.0)
    duration = float(j["duration"] or 0)
    if duration <= 0:
        duration, _ = media_metadata(Path(j["input_path"]))
    # register=False: this runs on a request thread, and must not register its
    # ffmpeg into the worker's cancellation slot.
    result = await run_in_threadpool(
        probe_threshold, Path(j["input_path"]), duration, min_silence, register=False)
    result["min_silence"] = min_silence
    return result

async def _queue_transcription(job_id, request, speakers):
    j = get_job(job_id)
    if not j:
        raise HTTPException(404, "Job not found.")
    if j["status"] not in ("review", "complete", "failed", "cancelled"):
        raise HTTPException(409, "This recording cannot be transcribed while its status is " + j["status"] + ".")
    have_output = bool(j.get("output_path")) and Path(str(j["output_path"])).exists()
    have_input = bool(j.get("input_path")) and Path(str(j["input_path"])).exists()
    if not (have_output or have_input):
        raise HTTPException(409, "The audio for this recording is no longer on disk.")
    # analyze_job's very first step is reading the file's duration; a failed job
    # with no duration means that never succeeded, so the same file will almost
    # certainly defeat Whisper's own ffmpeg decode too. An output existing means
    # ffmpeg DID read it successfully at export time, whatever failed after.
    if not have_output and not j.get("duration"):
        raise HTTPException(409, "This recording's audio could not be read, so it can't be transcribed either.")
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    settings = dict(j["settings"] or {})
    if payload.get("whisper_model"):
        settings["whisper_model"] = str(payload["whisper_model"])[:80]
    # Always set explicitly. This flag lives in the job's stored settings, so
    # leaving it alone meant one speaker run made every later plain
    # "Transcribe" quietly use the Ollama path too.
    settings["use_speakers"] = bool(speakers)
    settings["speakers_only"] = False
    extra = {}
    if speakers:
        # Fail fast with something actionable rather than after a long queue wait.
        pre = await run_in_threadpool(summarize.check_ollama)
        if not pre["ok"]:
            raise HTTPException(409, pre["error"] + " Models it does have: " +
                                (", ".join(pre.get("available") or []) or "none"))
        extra = {"model": pre["model"], "host": pre["host"]}
    update_job(job_id, settings=settings, status="queued_transcription",
               stage="Queued to transcribe with speakers" if speakers else "Queued to transcribe",
               progress=0, error=None)
    return dict({"ok": True, "source": "trimmed output" if have_output else "original recording"}, **extra)

@app.post("/api/jobs/{job_id}/transcribe")
async def queue_transcription(job_id: str, request: Request):
    """Transcribe the trimmed export if there is one, otherwise the original.

    Timestamps come back on the ORIGINAL timeline: only this app knows which
    pauses were removed, so only this app can put them back.
    """
    return await _queue_transcription(job_id, request, speakers=False)

@app.post("/api/jobs/{job_id}/transcribe-speakers")
async def queue_transcription_speakers(job_id: str, request: Request):
    """Transcribe, then label who is speaking.

    Whisper does the words; Ollama reads the transcript and assigns speakers
    from the text alone (it never hears the audio), so treat the labels as a
    best guess. Requires Ollama with the configured model.
    """
    return await _queue_transcription(job_id, request, speakers=True)


@app.post("/api/jobs/{job_id}/label-speakers")
async def queue_label_speakers(job_id: str, request: Request):
    """Add or redo speaker labels on the EXISTING transcript, without running
    Whisper again. Use it after labelling failed, or to try again."""
    j = get_job(job_id)
    if not j:
        raise HTTPException(404, "Job not found.")
    if j["status"] not in ("review", "complete", "failed", "cancelled"):
        raise HTTPException(409, "This recording cannot be labelled while its status is " + j["status"] + ".")
    if not ((j.get("transcript") or {}).get("segments")):
        raise HTTPException(409, "There is no transcript to label yet. Transcribe with speakers instead.")
    pre = await run_in_threadpool(summarize.check_ollama)
    if not pre["ok"]:
        raise HTTPException(409, pre["error"] + " Models it does have: " +
                            (", ".join(pre.get("available") or []) or "none"))
    settings = dict(j["settings"] or {})
    settings["use_speakers"] = True
    settings["speakers_only"] = True
    update_job(job_id, settings=settings, status="queued_transcription",
               stage="Queued to label speakers", progress=0, error=None)
    return {"ok": True, "model": pre["model"], "host": pre["host"]}

@app.post("/api/jobs/{job_id}/summarize")
async def queue_summary(job_id: str, request: Request):
    """Map-reduce the transcript through Ollama."""
    j = get_job(job_id)
    if not j:
        raise HTTPException(404, "Job not found.")
    if not (j.get("transcript") or {}).get("segments"):
        raise HTTPException(409, "Transcribe this recording first, then summarise it.")
    if j["status"] not in ("review", "complete", "failed", "cancelled"):
        raise HTTPException(409, "This recording cannot be summarised while its status is " + j["status"] + ".")
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    settings = dict(j["settings"] or {})
    if payload.get("ollama_model"):
        settings["ollama_model"] = str(payload["ollama_model"])[:80]
    # Fail fast with something actionable rather than after a long queue wait.
    pre = await run_in_threadpool(summarize.check_ollama, model=settings.get("ollama_model"))
    if not pre["ok"]:
        raise HTTPException(409, pre["error"] + " Models it does have: " +
                            (", ".join(pre.get("available") or []) or "none"))
    update_job(job_id, settings=settings, status="queued_summary",
               stage="Queued to summarise", progress=0, error=None)
    return {"ok": True, "model": pre["model"], "host": pre["host"]}

@app.get("/api/jobs/{job_id}/transcript")
def get_transcript(job_id: str, format: str = "json"):
    """Transcript in whichever shape you need. Subtitles use the ORIGINAL
    timeline, so they line up with the recording you actually made."""
    j = get_job(job_id)
    if not j:
        raise HTTPException(404, "Job not found.")
    tr = j.get("transcript") or {}
    segments = tr.get("segments") or []
    if not segments:
        raise HTTPException(404, "This recording has not been transcribed yet.")
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(j["original_name"]).stem).strip("._") or "transcript"
    fmt = (format or "json").lower()

    if fmt == "json":
        return tr
    if fmt == "srt":
        body, media, ext = transcribe.to_srt(segments), "application/x-subrip", "srt"
    elif fmt == "vtt":
        body, media, ext = transcribe.to_vtt(segments), "text/vtt", "vtt"
    elif fmt in ("txt", "text"):
        body, media, ext = transcribe.to_text(segments), "text/plain", "txt"
    elif fmt in ("timed", "timedtext"):
        body, media, ext = transcribe.to_text(segments, with_timestamps=True), "text/plain", "txt"
    else:
        raise HTTPException(400, "Unknown format. Use json, srt, vtt, txt or timed.")
    return Response(content=body, media_type=media + "; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="' + stem + "_transcript." + ext + '"'})

@app.get("/api/jobs/{job_id}/summary")
def get_summary(job_id: str, format: str = "json"):
    j = get_job(job_id)
    if not j:
        raise HTTPException(404, "Job not found.")
    sm = j.get("summary") or {}
    if not sm.get("summary"):
        raise HTTPException(404, "This recording has not been summarised yet.")
    if (format or "json").lower() == "json":
        return sm
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(j["original_name"]).stem).strip("._") or "summary"
    parts = ["# " + j["original_name"], "", sm["summary"]]
    # A single-chunk recording has no separate raw notes -- the "summary" above
    # IS the one and only pass over the transcript, so appending it again under
    # "Section notes" would just print the same text twice.
    if sm.get("chunk_count", 0) > 1 and sm.get("sections"):
        parts += ["", "---", "",
                  "## Section-by-section notes",
                  "_Raw notes from each stretch of the recording, kept as a backup for the summary above -- not polished, and not re-edited to match its tone._", ""]
        for sec in sm.get("sections") or []:
            parts += ["### " + sec.get("label", ""), sec.get("notes", ""), ""]
    body = "\n".join(parts)
    return Response(content=body, media_type="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="' + stem + "_summary.md" + '"'})

@app.get("/api/transcription/status")
def transcription_status():
    """What is configured and reachable, so the UI can be honest up front."""
    device, compute = transcribe.resolve_device()
    ollama = summarize.check_ollama()
    return {
        "whisper": {"model": transcribe.WHISPER_MODEL, "device": device,
                    "compute_type": compute, "loaded": transcribe.model_loaded()},
        "ollama": ollama,
    }

@app.post("/api/jobs/{job_id}/cancel")
def cancel_running_job(job_id: str):
    """Stop a queued or running scan/export. A queued job is simply dequeued; a
    running one has its ffmpeg process killed. Before this, a mis-set threshold
    on a multi-hour recording had to be waited out."""
    j = get_job(job_id)
    if not j:
        raise HTTPException(404, "Job not found.")
    status = j["status"]
    if status in ("queued_analysis", "queued_processing", "queued_transcription", "queued_summary"):
        # Not started yet. Dequeue it directly; there is no process to kill.
        if request_cancel(job_id):
            return {"ok": True, "cancelled": "running"}
        settle_stopped(j, "Cancelled at your request")
        return {"ok": True, "cancelled": "queued"}
    if status in ("analyzing", "processing", "transcribing", "summarizing"):
        if request_cancel(job_id):
            # The worker records the cancelled status once ffmpeg dies.
            update_job(job_id, stage="Cancelling...")
            return {"ok": True, "cancelled": "running"}
        # Status says running but the worker is not on it: it was orphaned by a
        # restart, so there is nothing to kill and we can settle it here.
        settle_stopped(j, "Cancelled at your request")
        return {"ok": True, "cancelled": "orphaned"}
    raise HTTPException(409, "This recording is not running, so there is nothing to cancel.")

@app.post("/api/jobs/{job_id}/rescan")
async def rescan_job(job_id: str, request: Request):
    """Re-run silence detection with new settings. Before this existed the only
    way to change threshold/min_silence after upload was editing SQLite by hand."""
    j = get_job(job_id)
    if not j:
        raise HTTPException(404, "Job not found.")
    if j["status"] not in ("review", "failed", "cancelled"):
        raise HTTPException(409, "This recording cannot be re-scanned while its status is " + j["status"] + ".")
    if not j.get("input_path") or not Path(j["input_path"]).exists():
        raise HTTPException(409, "The original recording is no longer on disk, so it cannot be re-scanned.")
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    settings = apply_scan_settings(dict(j["settings"] or PRESETS["meeting"]), payload.get("settings") or payload)
    # Clear cuts/silences on the way in so no client can render the previous
    # scan's regions against the new settings while the re-scan is running.
    # An export left from the earlier cuts goes too: transcribing it against new
    # cuts would put every timestamp in the wrong place.
    shutil.rmtree(OUTPUTS / job_id, ignore_errors=True)
    update_job(
        job_id, settings=settings, cuts=None, silences=None,
        output_path=None, output_name=None, expiry_at=None,
        status="queued_analysis", stage="Queued to re-scan with updated settings",
        progress=0, error=None,
    )
    return {"ok": True, "settings": settings}

@app.get("/api/jobs/{job_id}/download")
def download_job(job_id: str):
    j = get_job(job_id)
    if not j or j["status"] != "complete" or not j.get("output_path"):
        raise HTTPException(404, "Completed output not available.")
    p = Path(j["output_path"])
    if not p.exists():
        raise HTTPException(404, "Output file was removed.")
    settings = j.get("settings") or {}
    custom = settings.get("custom_name")
    filename = (custom + p.suffix) if custom else j["output_name"]
    return FileResponse(p, media_type="application/octet-stream", filename=filename)

@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: str):
    j = get_job(job_id)
    if not j:
        raise HTTPException(404, "Job not found.")
    if j["status"] in BUSY_STATUSES:
        raise HTTPException(409, "Stop the running scan, export or transcription before deleting this recording.")
    purge_job(j)
    return {"ok": True}

@app.post("/api/jobs/batch-delete")
async def batch_delete(request: Request):
    payload = await request.json()
    ids = payload.get("ids") if isinstance(payload, dict) else None
    if not isinstance(ids, list):
        raise HTTPException(400, "Expected a list of ids.")
    deleted, skipped = [], []
    for job_id in ids:
        j = get_job(job_id) if isinstance(job_id, str) else None
        if not j or j["status"] in BUSY_STATUSES:
            skipped.append(job_id)
            continue
        purge_job(j)
        deleted.append(job_id)
    return {"deleted": deleted, "skipped": skipped}

# --------------------------------------------------------------------------
# OpenAI-compatible speech-to-text.
#
# Point Open WebUI at this: Settings -> Audio -> STT -> OpenAI, hostname
# http://<this host>:8000/v1, any API key, model whisper-1. Then one Whisper
# serves both this app and your chat UI, instead of loading it twice on an
# 8 GB card.
# --------------------------------------------------------------------------

STT_MAX_BYTES = int(os.getenv("STT_MAX_BYTES", str(200 * 1024 * 1024)))
# One API transcription at a time, so two requests cannot load two models at once.
STT_LOCK = threading.Lock()

def stt_transcribe(path, model_name, language, prompt):
    with STT_LOCK:
        try:
            # No keeps: this audio is whatever the caller sent, so its own
            # timeline is the only one that exists.
            return transcribe.transcribe_file(path, keeps=None, model_name=model_name,
                                              language=language, initial_prompt=prompt)
        finally:
            transcribe.release_model()

@app.get("/v1/models")
def openai_models():
    return {"object": "list", "data": [
        {"id": "whisper-1", "object": "model", "owned_by": "voice-trimmer"},
        {"id": transcribe.WHISPER_MODEL, "object": "model", "owned_by": "voice-trimmer"},
    ]}

@app.post("/v1/audio/transcriptions")
async def openai_transcriptions(request: Request):
    form = await request.form()
    upload = form.get("file")
    if upload is None or not hasattr(upload, "read"):
        raise HTTPException(400, "A 'file' part is required.")
    data = await upload.read()
    if not data:
        raise HTTPException(400, "The uploaded file was empty.")
    if len(data) > STT_MAX_BYTES:
        raise HTTPException(413, "Audio is larger than the configured limit of " +
                            format_bytes(STT_MAX_BYTES) + ".")

    # "whisper-1" is the name Open WebUI sends; treat it as "use the default".
    requested = (form.get("model") or "").strip()
    model_name = None if requested in ("", "whisper-1") else requested
    language = (form.get("language") or "").strip() or None
    prompt = (form.get("prompt") or "").strip() or whisper_prompt()
    response_format = (form.get("response_format") or "json").strip().lower()

    scratch = WORK / "stt"
    scratch.mkdir(parents=True, exist_ok=True)
    suffix = safe_ext(getattr(upload, "filename", "") or "audio")
    tmp = scratch / (uuid.uuid4().hex + suffix)
    tmp.write_bytes(data)
    try:
        result = await run_in_threadpool(stt_transcribe, tmp, model_name, language, prompt)
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(500, "Transcription failed: " + str(e)[:300])
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass

    segments = result["segments"]
    if response_format == "text":
        return Response(content=result["text"], media_type="text/plain; charset=utf-8")
    if response_format == "srt":
        return Response(content=transcribe.to_srt(segments, timeline="trimmed"),
                        media_type="text/plain; charset=utf-8")
    if response_format == "vtt":
        return Response(content=transcribe.to_vtt(segments, timeline="trimmed"),
                        media_type="text/vtt; charset=utf-8")
    if response_format == "verbose_json":
        return {
            "task": "transcribe",
            "language": result.get("language"),
            "duration": result.get("audio_seconds"),
            "text": result["text"],
            "segments": [
                {"id": i, "start": sg["start"], "end": sg["end"], "text": sg["text"]}
                for i, sg in enumerate(segments)
            ],
        }
    return {"text": result["text"]}

@app.post("/share")
async def pwa_share_target(request: Request):
    form = await request.form()
    upload = form.get("audio")
    if upload is None or not hasattr(upload, "read"):
        return HTMLResponse("<p>No audio file was received from the share action.</p>", status_code=400)

    data = await upload.read()
    if not data:
        return HTMLResponse("<p>The shared audio file was empty.</p>", status_code=400)
    ext = safe_ext(upload.filename or "shared_audio")
    job_id = uuid.uuid4().hex
    final_path = UPLOADS / (job_id + ext)
    final_path.write_bytes(data)

    preset = PRESETS["meeting"]
    job_settings = dict(preset)
    job_settings.update({"preset": "meeting", "format": "wav", "auto_split": False, "split_seconds": 20.0})

    created = now_iso()
    with db() as con:
        con.execute(
            "INSERT INTO jobs (id, original_name, input_path, status, stage, progress, created_at, updated_at, settings_json) VALUES (?,?,?,?,?,?,?,?,?)",
            (job_id, upload.filename or "Shared recording", str(final_path), "queued_analysis", "Received from share - queued to scan", 0, created, created, json.dumps(job_settings))
        )

    return RedirectResponse(url="/?job=" + job_id, status_code=303)

# Health check endpoint
@app.get("/health")
async def health_check():
    """Simple health check for container orchestration."""
    return {"status": "healthy", "service": "voice-trimmer"}
