"""Turn a long transcript into a summary, using Ollama.

Map-reduce, not one giant prompt. A 2h39m conversation is roughly 37,000 tokens,
and on an 8 GB card the KV cache for that alone would eat the VRAM budget. So we
summarise ~12 minute chunks, then summarise the summaries.

That is also just better output: you get per-stretch detail AND an overall
picture, instead of one flattened paragraph.

Uses urllib rather than adding an HTTP dependency, and asks Ollama to unload
promptly via keep_alive, because Whisper needs that VRAM back.
"""
import json
import os
import re
import urllib.error
import urllib.request

OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://host.docker.internal:11434").rstrip("/")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen3.5:4b")
# Hand VRAM back quickly. Whisper cannot load beside an LLM on 8 GB.
OLLAMA_KEEP_ALIVE = os.getenv("OLLAMA_KEEP_ALIVE", "30s")
OLLAMA_TIMEOUT = int(os.getenv("OLLAMA_TIMEOUT", "600"))
OLLAMA_NUM_CTX = int(os.getenv("OLLAMA_NUM_CTX", "4096"))

CHUNK_SECONDS = float(os.getenv("SUMMARY_CHUNK_SECONDS", "720"))  # 12 minutes
MAX_REDUCE_INPUTS = 10  # beyond this, reduce in stages

# qwen3 and other reasoning-capable models can emit a thinking block. It is not
# part of the answer, so strip it rather than showing it to the user.
_THINK = re.compile(r"<think>.*?</think>\s*", re.DOTALL | re.IGNORECASE)
_ORPHAN_THINK = re.compile(r"^.*?</think>\s*", re.DOTALL | re.IGNORECASE)
_UNCLOSED_THINK = re.compile(r"<think>.*$", re.DOTALL | re.IGNORECASE)


class SummaryError(RuntimeError):
    pass


class SummaryCancelled(Exception):
    pass


def clean_reply(text):
    text = text or ""
    text = _THINK.sub("", text)
    if "</think>" in text.lower():
        # An unclosed opener means the whole preamble is thinking.
        text = _ORPHAN_THINK.sub("", text)
    elif "<think>" in text.lower():
        # Generation stopped mid-thought: an opener with no closer anywhere.
        # There's no signal for where a real answer would have started, so
        # the whole thing is thinking and there is nothing usable left.
        text = _UNCLOSED_THINK.sub("", text)
    return text.strip()


# --------------------------------------------------------------------- chunking

def _clock(seconds):
    seconds = max(0, int(seconds or 0))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return "%02d:%02d:%02d" % (h, m, s)


def chunk_segments(segments, chunk_seconds=None, timeline="original"):
    """Group segments into stretches of roughly chunk_seconds of real time.

    Chunk boundaries land between segments, never inside one, so no sentence is
    split across two prompts.
    """
    chunk_seconds = chunk_seconds or CHUNK_SECONDS
    start_key = "original_start" if timeline == "original" else "start"
    end_key = "original_end" if timeline == "original" else "end"

    chunks, current = [], None
    last_speaker = None
    for seg in segments:
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        who = (seg.get("speaker") or "").strip()
        s = float(seg.get(start_key, seg.get("start", 0.0)) or 0.0)
        e = float(seg.get(end_key, seg.get("end", s)) or s)
        starting = current is None or (e - current["start"]) > chunk_seconds
        # Tag a line when the speaker changes, and at the top of every chunk so
        # each prompt stands alone. Lets the summary say who owns an action item.
        if who and (starting or who != last_speaker):
            text = "[" + who + "] " + text
        last_speaker = who or last_speaker
        if current is None:
            current = {"start": s, "end": e, "texts": [text]}
        elif starting:
            chunks.append(current)
            current = {"start": s, "end": e, "texts": [text]}
        else:
            current["end"] = max(current["end"], e)
            current["texts"].append(text)
    if current is not None:
        chunks.append(current)

    for c in chunks:
        c["text"] = " ".join(c["texts"])
        c["label"] = _clock(c["start"]) + " to " + _clock(c["end"])
        del c["texts"]
    return chunks


# ----------------------------------------------------------------------- ollama

def ollama_generate(prompt, host=None, model=None, timeout=None, keep_alive=None,
                    num_ctx=None, temperature=0.2, json_mode=False, think=None):
    host = (host or OLLAMA_HOST).rstrip("/")
    model = model or OLLAMA_MODEL
    payload = {
        "model": model,
        "prompt": prompt,
        "stream": False,
        "keep_alive": keep_alive if keep_alive is not None else OLLAMA_KEEP_ALIVE,
        "options": {"temperature": temperature, "num_ctx": num_ctx or OLLAMA_NUM_CTX},
    }
    if json_mode:
        # Ollama constrains the output to valid JSON. Without it, small models
        # often wrap the answer in chatter and a strict parser sees nothing.
        payload["format"] = "json"
    # Reasoning models (Qwen3 among them) emit a <think>...</think> block by
    # default before the real answer. That reasoning can consume the ENTIRE
    # output budget on its own -- summarizing a transcript section is exactly
    # the kind of multi-paragraph task that invites a lot of it -- and gets
    # worse combined with the JSON-grammar constraint above. Ollama's
    # "response" field is what's left AFTER stripping <think>, so if the model
    # never got past thinking, "response" comes back "" with no error raised
    # anywhere: a completely silent failure, not a crash. Every call in this
    # app wants a direct answer, never a visible reasoning trace, so "think"
    # (a real top-level field, Ollama 0.9+) defaults to off everywhere unless
    # a caller explicitly asks for it. Older Ollama versions and non-reasoning
    # models simply ignore the unknown field.
    if think is None:
        think = False
    payload["think"] = think
    req = urllib.request.Request(
        host + "/api/generate",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout or OLLAMA_TIMEOUT) as r:
            body = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8")[:300]
        except Exception:
            pass
        if e.code == 404:
            raise SummaryError(
                "Ollama does not have the model '" + model + "'. Pull it with: ollama pull " + model)
        raise SummaryError("Ollama returned HTTP " + str(e.code) + ". " + detail)
    except urllib.error.URLError as e:
        raise SummaryError(
            "Could not reach Ollama at " + host + " (" + str(e.reason) + "). "
            "From a container, host.docker.internal usually points at the Windows host.")
    except Exception as e:
        raise SummaryError("Ollama request failed: " + str(e)[:200])

    raw = body.get("response") or ""
    text = clean_reply(raw)
    if not text:
        if raw.strip():
            # Something was generated, but it was entirely inside <think> tags
            # and clean_reply() stripped all of it -- the model spent its whole
            # output budget reasoning and never produced a visible answer. This
            # is the case "think": false above is meant to prevent; if it still
            # happens, the model likely needs a larger num_ctx/num_predict, or
            # this Ollama version may not support "think" for this model yet.
            raise SummaryError(
                "Ollama's reply for model '" + model + "' was entirely inside a <think> block "
                "with nothing after it -- it ran out of room reasoning before answering. "
                "Try a smaller batch, more context (OLLAMA_NUM_CTX), or a non-reasoning model.")
        raise SummaryError("Ollama returned an empty response for model '" + model + "'.")
    return text


def check_ollama(host=None, model=None, timeout=15):
    """Is Ollama reachable, and does it have the model? Cheap pre-flight."""
    host = (host or OLLAMA_HOST).rstrip("/")
    model = model or OLLAMA_MODEL
    try:
        with urllib.request.urlopen(host + "/api/tags", timeout=timeout) as r:
            tags = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        return {"ok": False, "host": host, "model": model,
                "error": "Could not reach Ollama at " + host + " (" + str(e)[:120] + ")"}
    names = [m.get("name", "") for m in tags.get("models") or []]
    # A name without a tag means ":latest" to Ollama. Matching on the base name
    # alone let "model:4b" pass when only "model:9b" was installed.
    wanted = model if ":" in model.rsplit("/", 1)[-1] else model + ":latest"
    have = model in names or wanted in names
    return {"ok": bool(have), "host": host, "model": model, "available": names,
            "error": None if have else "Ollama is up but does not have '" + model + "'."}


# ---------------------------------------------------------------------- prompts

# These three prompts have to work on everything from a 90-second voicemail to
# a 3-hour meeting, across whatever kind of call or conversation this app is
# pointed at -- phone calls, team meetings, interviews, one-person voice
# memos. The failure mode we kept hitting was structure that only fits ONE of
# those: forcing "2-4 categories" of action items onto a call that has one
# action item produces padded, invented-looking categories; forcing a fixed
# heading set onto a solo recording produces an empty "Decisions" section that
# reads like something went wrong. So every instruction below is written as
# "here is the ceiling, use what the content actually supports" rather than a
# fixed quota -- the model is told explicitly that a short or one-sided
# transcript should produce a short summary, not a padded one.

MAP_PROMPT = """You are taking notes on one stretch of a transcribed recording. It could be a call, a meeting, an interview, or one person talking -- let the content tell you which, and take notes that fit it. Don't force a heading to have content it doesn't; "None recorded." is a normal, correct answer, not a failure.

The transcript is machine-generated, so expect small errors in names and numbers. Do not invent detail that is not there.

Time range: {label}

Transcript:
{text}

Reply with EXACTLY this structure and nothing else:

## Notes
- What was discussed or said, in as many short bullets as it actually takes -- 1 for a quiet stretch, more for a dense one. If it's small talk with nothing of substance, say that in one line instead.

## Decisions
- What was decided, if anything. Write "None recorded." if nothing was -- most short stretches will have nothing here, and that's fine.

## Actions
- One per line as "- [ ] name: task", using the real name or role if the transcript gives one. Write "None recorded." if there are none; don't invent a task to fill this in.

## References
- Only figures or facts someone would actually want to look back at: a firm date or deadline, an amount of money, a confirmed name, reference number, or address tied to something that matters. Quote them exactly as said. Skip incidental numbers with no follow-up value -- a rough duration, an age, a stray count mentioned in passing. Write "None recorded." if nothing here clears that bar.

Be brief. No preamble.

/no_think"""

# Used instead of MAP+REDUCE when the whole recording fits in one chunk (see
# summarize_segments below) -- one pass straight from the transcript to the
# final structure, rather than summarising the transcript and then
# re-summarising that summary for no benefit. That second pass is exactly
# where a short recording tends to pick up padding: the model asked to
# "combine sections" when there's only one section will often invent
# structure to look thorough, which is the opposite of what a 90-second call
# needs.
SINGLE_PROMPT = """You are summarising a transcribed recording. It could be a call, a meeting, an interview, or one person talking -- let the content tell you which. Don't force a heading to have content it doesn't; "None recorded." is a normal, correct answer for a short or simple recording, not a failure.

The transcript is machine-generated, so expect small errors in names and numbers. Do not invent detail that is not there.

Transcript:
{text}

Produce markdown with exactly these headings, in this order:

## Summary
One to four sentences on what this was and how it ended. A 90-second call gets one sentence, not four padded ones.

## Decisions
What was agreed, one per line. Write "None recorded." if nothing was -- true for most short or casual recordings.

## Action items
One per line as "- [ ] name: task", using the real name or role when the transcript gives one, or "Unassigned" when it doesn't. List them flat -- do not invent categories to group one or two items. Write "None recorded." if there are none.

## Notable figures
Only things worth someone looking back at later: a firm date or deadline, an amount of money, a confirmed name, reference number, or address tied to something that matters. Skip incidental numbers with no follow-up value. Write "None recorded." if nothing here clears that bar.

## Follow-up questions
Whatever is genuinely left unresolved, as short bullets -- zero is a normal answer for a simple call. Write "None recorded." if there is nothing to chase.

Be concise. No preamble.

/no_think"""

REDUCE_PROMPT = """You are combining per-section notes from one transcribed recording into a single summary. The recording could be a call, a meeting, an interview, or one person talking.

Do not add anything that is not in the notes. Where the notes conflict, say so rather than picking one. The notes may be thin in places -- work with what's there rather than padding it out.

Section notes:
{sections}

Produce markdown with exactly these headings, in this order:

## Summary
Three to six sentences on what this recording was about and how it ended, written for someone who was not there.

## Decisions
What was agreed, one per line. Write "None recorded." if nothing was.

## Action items
List every real item as "- [ ] name: task", using the real name or role when known, or "Unassigned" when not. Merge items that are clearly the same task. If there are more than about six, group them under 2-3 short headers that fit what was actually discussed -- do not use a fixed category list, and do not invent a second group just to have one when everything fits under a single theme. If there are six or fewer, list them flat with no grouping at all. Write "None recorded." if there are none.

## Notable figures
Only things worth someone looking back at later: a firm date or deadline, an amount of money, a confirmed name, reference number, or address tied to something that matters, each with roughly when it came up. Skip incidental numbers with no follow-up value. Write "None recorded." if nothing here clears that bar.

## Follow-up questions
Whatever is genuinely left unresolved and worth chasing -- could be none, could be several. Don't pad this to hit a count, and don't trim a real open question just to stay short.

Be concise. No preamble.

/no_think"""


# ------------------------------------------------------------------- map-reduce

def summarize_segments(segments, host=None, model=None, chunk_seconds=None,
                       progress_cb=None, cancel_cb=None, timeline="original"):
    chunks = chunk_segments(segments, chunk_seconds, timeline)
    if not chunks:
        raise SummaryError("There is no transcript text to summarise.")

    def tick(done, total, stage):
        if progress_cb:
            progress_cb(min(99.0, done / max(1, total) * 100.0), stage)

    def guard():
        if cancel_cb is not None and cancel_cb():
            raise SummaryCancelled()

    # A single chunk means the whole recording fits in one prompt already, so
    # go straight from transcript to final structure in one call. See
    # SINGLE_PROMPT's docstring-comment above for why this isn't just "the map
    # step with extra steps": a MAP-then-REDUCE pass on one section asks the
    # model to "combine" a single set of notes, which invites invented
    # structure rather than actually combining anything.
    if len(chunks) == 1:
        guard()
        tick(0, 1, "Summarising")
        summary = ollama_generate(SINGLE_PROMPT.format(text=chunks[0]["text"]), host, model)
        return {
            "summary": summary,
            "sections": [{"label": chunks[0]["label"], "start": chunks[0]["start"],
                          "end": chunks[0]["end"], "notes": summary}],
            "chunk_count": 1,
            "chunk_seconds": chunk_seconds or CHUNK_SECONDS,
            "model": model or OLLAMA_MODEL,
            "host": (host or OLLAMA_HOST),
        }

    # --- map
    notes = []
    for i, c in enumerate(chunks):
        guard()
        tick(i, len(chunks) + 1, "Summarising section %d of %d" % (i + 1, len(chunks)))
        reply = ollama_generate(
            MAP_PROMPT.format(label=c["label"], text=c["text"]), host, model)
        notes.append({"label": c["label"], "start": c["start"], "end": c["end"],
                      "notes": reply})

    # --- reduce, in stages if there are a lot of sections
    guard()
    tick(len(chunks), len(chunks) + 1, "Combining into one summary")
    summary = _reduce(notes, host, model, guard)

    return {
        "summary": summary,
        "sections": notes,
        "chunk_count": len(chunks),
        "chunk_seconds": chunk_seconds or CHUNK_SECONDS,
        "model": model or OLLAMA_MODEL,
        "host": (host or OLLAMA_HOST),
    }


def _format_sections(notes):
    return "\n\n".join("### " + n["label"] + "\n" + n["notes"] for n in notes)


def _reduce(notes, host, model, guard):
    """One reduce pass, or a tree of them when there are many sections."""
    if len(notes) <= MAX_REDUCE_INPUTS:
        return ollama_generate(REDUCE_PROMPT.format(sections=_format_sections(notes)),
                               host, model)
    # Too many to fit comfortably: merge in groups first, then combine.
    merged = []
    for i in range(0, len(notes), MAX_REDUCE_INPUTS):
        guard()
        group = notes[i:i + MAX_REDUCE_INPUTS]
        text = ollama_generate(REDUCE_PROMPT.format(sections=_format_sections(group)),
                               host, model)
        merged.append({"label": group[0]["label"].split(" to ")[0] + " to " +
                                group[-1]["label"].split(" to ")[-1],
                       "start": group[0]["start"], "end": group[-1]["end"],
                       "notes": text})
    return _reduce(merged, host, model, guard)
