#!/usr/bin/env python3
"""Benchmark Whisper models against YOUR audio on YOUR hardware.

Answers three questions with measured numbers instead of estimates:
  1. How fast is each model here (realtime factor, and wall clock for a full file)?
  2. How much accuracy do you give up by picking a smaller one?
  3. Does seeding domain vocabulary via initial_prompt actually help?

There is no ground-truth transcript for your audio, so accuracy is reported as
disagreement with the largest model that ran, measured as word error rate. That
is a proxy, not truth, but it is the right shape: it tells you where a smaller
model starts diverging from the best one available.

Usage (inside the container):
  python benchmark.py /media/uploads/<file>.ogg
  python benchmark.py <file> --slice-seconds 300 --models large-v3-turbo,small.en
  python benchmark.py <file> --prompt-file vocab.txt
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DEFAULT_MODELS = ["large-v3", "large-v3-turbo", "distil-large-v3.5", "medium.en", "small.en"]


# ---------------------------------------------------------------- audio helpers

def ffprobe_duration(path):
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)], text=True).strip()
    return float(out)


def extract_slice(src, out_path, start, seconds, denoise=False):
    """16 kHz mono, which is what Whisper wants anyway.

    Effects stay OFF by default: this app's cleanup chain runs afftdn and a
    compressor, and noise-reduction artifacts can cost more ASR accuracy than
    the noise they remove. --denoise lets you test that claim rather than
    trusting it.
    """
    af = "afftdn=nf=-25,highpass=f=80" if denoise else None
    cmd = ["ffmpeg", "-y", "-v", "error", "-ss", format(start, ".3f"),
           "-t", format(seconds, ".3f"), "-i", str(src)]
    if af:
        cmd += ["-af", af]
    cmd += ["-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(out_path)]
    subprocess.run(cmd, check=True)
    return out_path


# ------------------------------------------------------------------- accuracy

_WORD = re.compile(r"[a-z0-9']+")


def normalize(text):
    """Lowercase, strip punctuation. Comparing transcripts, not typography."""
    return _WORD.findall((text or "").lower())


def word_error_rate(reference, hypothesis):
    """Standard Levenshtein WER over word lists, O(n*m) with a rolling row."""
    ref, hyp = normalize(reference), normalize(hypothesis)
    if not ref:
        return None
    prev = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        cur = [i] + [0] * len(hyp)
        for j, h in enumerate(hyp, 1):
            cur[j] = min(prev[j] + 1,          # deletion
                         cur[j - 1] + 1,       # insertion
                         prev[j - 1] + (r != h))  # substitution
        prev = cur
    return prev[len(hyp)] / len(ref)


# --------------------------------------------------------------------- device

def detect_device():
    """Returns (device, compute_type, note)."""
    try:
        import ctranslate2
        n = ctranslate2.get_cuda_device_count()
    except Exception as e:
        return "cpu", "int8", "could not query CUDA (" + str(e)[:60] + "), using CPU"
    if n > 0:
        return "cuda", "float16", str(n) + " CUDA device(s) visible"
    return "cpu", "int8", "no CUDA device visible, using CPU"


def gpu_info():
    if not shutil.which("nvidia-smi"):
        return None
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name,memory.total,driver_version",
             "--format=csv,noheader"], text=True, timeout=20).strip()
        return out
    except Exception:
        return None


# ------------------------------------------------------------------ benchmark

def run_model(name, audio, device, compute_type, threads, initial_prompt, beam_size):
    from faster_whisper import WhisperModel

    row = {"model": name, "ok": False}
    t0 = time.time()
    try:
        model = WhisperModel(name, device=device, compute_type=compute_type,
                             cpu_threads=threads)
    except Exception as e:
        row["error"] = "load failed: " + str(e)[:200]
        return row, ""
    row["load_seconds"] = round(time.time() - t0, 1)

    t0 = time.time()
    try:
        segments, info = model.transcribe(
            str(audio), beam_size=beam_size, vad_filter=True,
            initial_prompt=initial_prompt or None)
        # transcribe() is lazy; the work happens as the generator is drained.
        parts, n_seg = [], 0
        for s in segments:
            parts.append(s.text)
            n_seg += 1
        text = " ".join(p.strip() for p in parts).strip()
    except Exception as e:
        row["error"] = "transcribe failed: " + str(e)[:200]
        return row, ""
    finally:
        del model

    elapsed = time.time() - t0
    # Keep full precision for the arithmetic. Rounding to 0.1s first meant a
    # very fast run on a short sample became 0.0 and divided by zero.
    row.update(ok=True, transcribe_seconds=round(elapsed, 2), _elapsed=elapsed,
               segments=n_seg, words=len(normalize(text)), chars=len(text))
    row["language"] = getattr(info, "language", None)
    return row, text


def main():
    ap = argparse.ArgumentParser(description="Benchmark Whisper models on your own audio.")
    ap.add_argument("audio", help="Path to an audio file (inside the container).")
    ap.add_argument("--models", default=",".join(DEFAULT_MODELS),
                    help="Comma-separated model list, largest first.")
    ap.add_argument("--slice-seconds", type=float, default=300.0,
                    help="Length of the sample to benchmark (default 300).")
    ap.add_argument("--slice-start", type=float, default=None,
                    help="Where to cut the sample from (default: the middle).")
    ap.add_argument("--full-seconds", type=float, default=None,
                    help="Length to extrapolate wall clock to (default: the file's own length).")
    ap.add_argument("--threads", type=int, default=max(1, (os.cpu_count() or 4)),
                    help="CPU threads, ignored on GPU.")
    ap.add_argument("--beam-size", type=int, default=1,
                    help="1 is greedy and fastest; 5 is the usual accuracy setting.")
    ap.add_argument("--prompt-file", default=None,
                    help="File of domain vocabulary to pass as initial_prompt.")
    ap.add_argument("--denoise", action="store_true",
                    help="Apply this app's noise reduction before transcribing, to test whether it helps.")
    ap.add_argument("--compute-type", default=None,
                    help="Override the precision, e.g. int8_float16 if a 4 GB card runs out of VRAM.")
    ap.add_argument("--out-dir", default="/media/work/bench",
                    help="Where to write transcripts and results.json.")
    args = ap.parse_args()

    src = Path(args.audio)
    if not src.exists():
        print("ERROR: no such file: " + str(src))
        return 2

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    duration = ffprobe_duration(src)
    full_seconds = args.full_seconds or duration
    slice_seconds = min(args.slice_seconds, duration)
    start = args.slice_start
    if start is None:
        start = max(0.0, (duration - slice_seconds) / 2.0)

    initial_prompt = None
    if args.prompt_file:
        lines = Path(args.prompt_file).read_text(encoding="utf-8-sig").splitlines()
        initial_prompt = "\n".join(l for l in lines if not l.lstrip().startswith("#")).strip() or None

    device, compute_type, note = detect_device()
    if args.compute_type:
        compute_type = args.compute_type
        note += ", precision overridden"
    info = gpu_info()

    print("=" * 74)
    print("Whisper benchmark")
    print("=" * 74)
    print("  file          : " + src.name)
    print("  duration      : %.1f s (%.2f h)" % (duration, duration / 3600))
    print("  sample        : %.0f s from %.0f s in" % (slice_seconds, start))
    print("  device        : %s / %s  (%s)" % (device, compute_type, note))
    if info:
        print("  gpu           : " + info)
    if device == "cpu":
        print("  threads       : %d" % args.threads)
    print("  beam size     : %d" % args.beam_size)
    print("  denoise       : %s" % ("on" if args.denoise else "off"))
    print("  initial_prompt: %s" % ("%d chars" % len(initial_prompt) if initial_prompt else "none"))
    print("")

    with tempfile.TemporaryDirectory() as td:
        sample = extract_slice(src, Path(td) / "sample.wav", start, slice_seconds,
                               denoise=args.denoise)
        sample_seconds = ffprobe_duration(sample)

        rows, texts = [], {}
        for name in [m.strip() for m in args.models.split(",") if m.strip()]:
            print("running %-20s ..." % name, end="", flush=True)
            row, text = run_model(name, sample, device, compute_type, args.threads,
                                  initial_prompt, args.beam_size)
            if row["ok"]:
                rtf = sample_seconds / max(row.pop("_elapsed"), 1e-6)
                row["realtime_factor"] = round(rtf, 2)
                row["projected_full_minutes"] = round(full_seconds / rtf / 60, 1)
                print("  %6.2fs  = %7.1fx realtime" % (row["transcribe_seconds"], rtf))
                texts[name] = text
                (out_dir / ("transcript_" + name.replace("/", "_") + ".txt")).write_text(
                    text, encoding="utf-8")
            else:
                print("  FAILED: " + row.get("error", "")[:90])
            rows.append(row)

    ok_rows = [r for r in rows if r["ok"]]
    if not ok_rows:
        print("")
        print("No model ran. If this says 'load failed', the container could not download")
        print("the weights, or cuDNN/cuBLAS are missing for the CUDA build.")
        return 1

    # Largest model that ran becomes the yardstick for the smaller ones.
    reference_name = ok_rows[0]["model"]
    for r in ok_rows:
        if r["model"] == reference_name:
            r["wer_vs_reference"] = 0.0
        else:
            wer = word_error_rate(texts[reference_name], texts[r["model"]])
            r["wer_vs_reference"] = round(wer * 100, 1) if wer is not None else None

    print("")
    print("=" * 74)
    print("Results  (accuracy = disagreement with %s, lower is closer)" % reference_name)
    print("=" * 74)
    print("%-20s %9s %10s %14s %10s" % ("model", "seconds", "realtime", "full file", "differs"))
    print("-" * 74)
    for r in rows:
        if not r["ok"]:
            print("%-20s %9s %10s %14s %10s" % (r["model"], "-", "-", "FAILED", "-"))
            continue
        print("%-20s %9.2f %8.1fx %11.1f min %9s" % (
            r["model"], r["transcribe_seconds"], r["realtime_factor"],
            r["projected_full_minutes"],
            "ref" if r["model"] == reference_name else
            ("-" if r["wer_vs_reference"] is None else "%.1f%%" % r["wer_vs_reference"])))
    print("")
    print("'full file' projects the measured rate onto %.2f h of audio." % (full_seconds / 3600))
    print("Transcripts written to %s so you can read them side by side." % out_dir)
    print("A low 'differs' number means that model is saying nearly the same thing")
    print("as %s, so the speed is close to free." % reference_name)

    payload = {
        "file": str(src), "duration_seconds": duration,
        "sample_seconds": slice_seconds, "sample_start": start,
        "device": device, "compute_type": compute_type, "gpu": info,
        "threads": args.threads, "beam_size": args.beam_size,
        "denoise": args.denoise, "had_prompt": bool(initial_prompt),
        "reference_model": reference_name, "results": rows,
    }
    (out_dir / "results.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print("Raw numbers in %s" % (out_dir / "results.json"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
