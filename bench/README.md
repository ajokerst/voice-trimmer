# Whisper benchmark

Measures how fast different Whisper models run on your hardware and how much
their transcripts differ on your own audio. It uses a separate image and a
temporary container, and writes only to `work/bench` in your data folder.

## Run it (Windows PowerShell)

1. Upload at least one recording in the app, so there is a file to test.
2. Start Docker Desktop.
3. Open PowerShell in the repository folder.
4. `cd bench`
5. `.\run-bench.ps1` (if blocked:
   `powershell -ExecutionPolicy Bypass -File .\run-bench.ps1`)

It takes a 5 minute sample from the middle of your newest upload and runs five
models. The first run downloads their weights (several GB) into the
`voice-trimmer-whisper-models` volume. For a short list:

```powershell
.\run-bench.ps1 -Models "large-v3-turbo,small.en"
```

## Reading the results

- **realtime**: seconds of audio processed per second.
- **full file**: that rate applied to the whole recording.
- **differs**: word error rate against the first model that ran. It is not
  accuracy against a true transcript.

Transcripts are saved as `work/bench/transcript_<model>.txt`.

## Options

| Parameter | Meaning |
|---|---|
| `-File <name>` | A specific file in the data folder's `uploads` |
| `-SliceSeconds 600` | Sample length (default 300) |
| `-Models "a,b"` | Models, largest first |
| `-ComputeType int8_float16` | For a small GPU |
| `-FullSeconds 3600` | Project times onto this length |
| `-Denoise` | Apply noise reduction first, to compare |
| `-NoPrompt` | Do not pass `vocab.txt` to Whisper |
| `-Cpu` | Run without the GPU |

`vocab.txt` here works like `app/vocab.txt`.
