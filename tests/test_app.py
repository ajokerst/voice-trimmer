"""Needs ffmpeg on PATH. Whisper and Ollama are never loaded or contacted."""
import io
import json
import shutil
import subprocess
import urllib.request

import pytest
from fastapi.testclient import TestClient

import main
import summarize
import transcribe

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
main.init_db()
client = TestClient(main.app)     # no "with": the worker thread stays off


def make_audio(path):
    """2 s tone, 3 s silence, 2 s tone."""
    subprocess.run(["ffmpeg", "-y", "-v", "error",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                    "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono:d=3",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                    "-filter_complex", "[0][1][2]concat=n=3:v=0:a=1", str(path)], check=True)


def upload(tmp_path, name="talk.wav"):
    src = tmp_path / "src.wav"
    make_audio(src)
    data = src.read_bytes()
    start = client.post("/api/uploads/start", json={"name": name, "size": len(data)}).json()
    size = start["chunk_size"]
    for i in range(start["total_chunks"]):
        r = client.put(f"/api/uploads/{start['upload_id']}/chunk/{i}", content=data[i * size:(i + 1) * size])
        assert r.status_code == 200
    return client.post(f"/api/uploads/{start['upload_id']}/complete").json()["job_id"]


def export(job_id, **settings):
    job = main.get_job(job_id)
    s = dict(job["settings"], **settings)
    out, name, _ = main.run_export(job, job["cuts"], s)
    main.update_job(job_id, status="complete", output_path=str(out), output_name=name, settings=s,
                    transcript={"segments": [{"start": 0, "end": 1, "text": "hello"}]},
                    summary={"summary": "hi"})
    return out


@needs_ffmpeg
def test_scan_export_delete(tmp_path):
    job_id = upload(tmp_path)
    main.analyze_job(main.get_job(job_id))
    job = main.get_job(job_id)
    assert job["status"] == "review" and len(job["cuts"]) == 1
    assert job["cuts"][0]["start"] == pytest.approx(2.0, abs=0.2)

    stale = main.OUTPUTS / job_id
    stale.mkdir(parents=True)
    (stale / "old_part_009.wav").write_bytes(b"old")
    out = export(job_id, auto_split=True, split_seconds=1.0)
    assert out.suffix == ".zip"
    assert "old_part_009.wav" not in [p.name for p in stale.iterdir()]

    assert client.delete(f"/api/jobs/{job_id}").status_code == 200
    assert not stale.exists() and not (main.WORK / job_id).exists()
    job = main.get_job(job_id)
    assert job["transcript"] is None and job["summary"] is None
    assert client.get(f"/api/jobs/{job_id}/transcript").status_code == 404


@needs_ffmpeg
def test_retention_removes_everything(tmp_path):
    job_id = upload(tmp_path)
    main.analyze_job(main.get_job(job_id))
    export(job_id)
    main.update_job(job_id, expiry_at="2000-01-01T00:00:00+00:00")
    main.cleanup_expired()
    job = main.get_job(job_id)
    assert job["status"] == "expired" and job["transcript"] is None
    assert not (main.OUTPUTS / job_id).exists() and not (main.WORK / job_id).exists()


@needs_ffmpeg
def test_stopping_a_text_step_keeps_the_download(tmp_path):
    job_id = upload(tmp_path)
    main.analyze_job(main.get_job(job_id))
    export(job_id)
    main.update_job(job_id, status="queued_summary")
    assert client.post(f"/api/jobs/{job_id}/cancel").status_code == 200
    assert main.get_job(job_id)["status"] == "complete"
    assert client.get(f"/api/jobs/{job_id}/download").status_code == 200

    main.update_job(job_id, status="cancelled")
    assert client.post(f"/api/jobs/{job_id}/rescan", json={}).status_code == 200
    job = main.get_job(job_id)
    assert job["output_path"] is None and not (main.OUTPUTS / job_id).exists()


@needs_ffmpeg
def test_long_filter_graph_goes_through_a_file(tmp_path):
    src = tmp_path / "s.wav"
    make_audio(src)
    keeps = [{"start": i * 0.004, "end": i * 0.004 + 0.002} for i in range(1600)]
    graph = main.ffmpeg_keep_filter(keeps, "")
    assert len(graph) >= main.MAX_GRAPH_ARG
    args = main.filter_args(graph, tmp_path)
    assert args[0] == "-/filter_complex"
    major = subprocess.check_output(["ffmpeg", "-version"], text=True).split()[2].lstrip("n")
    if major[0].isdigit() and int(major.split(".")[0]) >= 7:
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(src)] + args +
                       ["-map", "[outa]", "-f", "null", "-"], check=True)


def test_negative_silence_start_is_counted():
    assert main.SILENCE_START_RE.search("silence_start: -2.26757e-05").group(1) == "-2.26757e-05"


@pytest.mark.parametrize("bad", ["..", "x" * 32, "0" * 31])
def test_upload_id_is_validated(bad):
    with pytest.raises(main.HTTPException):
        main.upload_dir(bad)


def test_hostile_file_name_stays_inside_uploads():
    assert main.safe_ext("../../etc/passwd.s/h") in (".audio", ".h")
    assert "/" not in main.safe_ext("a.../../x")


def test_vocab_missing_empty_and_comments(tmp_path, monkeypatch):
    path = tmp_path / "vocab.txt"
    monkeypatch.setattr(main, "VOCAB_PATH", path)
    assert main.whisper_prompt() is None
    for content in ("", "  \n", "# only a comment\n"):
        path.write_text(content, encoding="utf-8")
        assert main.whisper_prompt() is None
    path.write_text("# c\nContoso, budget\n", encoding="utf-8")
    assert main.whisper_prompt() == "Contoso, budget"


@pytest.mark.parametrize("installed,wanted,ok", [
    (["qwen3.5:9b"], "qwen3.5:4b", False),
    (["qwen3.5:4b"], "qwen3.5:4b", True),
    (["mistral:latest"], "mistral", True),
    (["mistral:7b"], "mistral", False),
])
def test_ollama_precheck_matches_the_tag(monkeypatch, installed, wanted, ok):
    body = json.dumps({"models": [{"name": n} for n in installed]}).encode()
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: io.BytesIO(body))
    assert summarize.check_ollama(model=wanted)["ok"] is ok


def test_timestamps_map_back_over_a_removed_pause():
    out = transcribe.remap_segments([{"start": 2.5, "end": 3.0, "text": "x"}],
                                    [{"start": 0, "end": 2}, {"start": 5, "end": 7}])
    assert (out[0]["original_start"], out[0]["original_end"]) == (5.5, 6.0)


def test_stt_endpoint_with_a_stub_model(monkeypatch):
    monkeypatch.setattr(transcribe, "transcribe_file", lambda *a, **k: {
        "text": "hi", "segments": [{"start": 0.0, "end": 1.0, "text": "hi"}]})
    r = client.post("/v1/audio/transcriptions", files={"file": ("../../a.wav", b"RIFF")})
    assert r.json() == {"text": "hi"}
    assert list((main.WORK / "stt").iterdir()) == []


def test_pages_and_service_worker():
    assert client.get("/").status_code == 200
    r = client.get("/service-worker.js")
    assert r.status_code == 200 and "javascript" in r.headers["content-type"]


@needs_ffmpeg
def test_restarts_do_not_take_away_a_finished_download(tmp_path):
    job_id = upload(tmp_path)
    main.analyze_job(main.get_job(job_id))
    export(job_id)
    for _ in range(main.MAX_INTERRUPTS):
        main.update_job(job_id, status="transcribing")
        main.recover_interrupted_jobs()
        assert main.get_job(job_id)["status"] == "queued_transcription"
    main.update_job(job_id, status="transcribing")
    main.recover_interrupted_jobs()
    job = main.get_job(job_id)
    assert job["status"] == "complete" and "interrupted" in job["error"]
    assert client.get(f"/api/jobs/{job_id}/download").status_code == 200


@needs_ffmpeg
def test_a_finished_step_resets_the_interrupt_count(tmp_path, monkeypatch):
    job_id = upload(tmp_path)
    main.analyze_job(main.get_job(job_id))
    export(job_id)
    main.update_job(job_id, status="summarizing", interrupt_count=2)
    monkeypatch.setattr(main.summarize, "summarize_segments", lambda *a, **k: {"summary": "hi"})
    main.summarize_job(main.get_job(job_id))
    with main.db() as con:
        assert con.execute("SELECT interrupt_count FROM jobs WHERE id=?", (job_id,)).fetchone()[0] == 0


@needs_ffmpeg
def test_completing_an_upload_twice_gives_one_job(tmp_path):
    job_id = upload(tmp_path)
    before = len(client.get("/api/jobs").json()["jobs"])
    again = client.post(f"/api/uploads/{job_id}/complete")
    assert again.status_code == 200 and again.json()["job_id"] == job_id
    assert len(client.get("/api/jobs").json()["jobs"]) == before
    assert client.get(f"/api/uploads/{job_id}/status").json()["status"] == "complete"
