# Voice Trimmer

Voice Trimmer is a self-hosted web app that cuts long silences out of recordings,
transcribes them with faster-whisper, and can label speakers and write summaries
with a local Ollama model. It is for people who record meetings, calls, lectures
or voice memos and want to process them on their own computer.

![A sample recording with the pauses that will be cut marked in red](docs/screenshots/app.png)

*Sample recording.*

## Security: read this first

**The app has no login, password or user accounts.** Anyone who can reach it can
upload, listen to, download and delete every recording and transcript.

- By default it listens only on `127.0.0.1` (this computer).
- Do not expose it to the internet, and do not forward a port to it, unless an
  authenticating proxy is in front of it (for example Cloudflare Access,
  Authelia, or a reverse proxy with authentication).
- On a shared computer, other local users can reach it too.
- There is no `Host` header or cross-site request check. A hostile web page could
  upload files to it, and a DNS rebinding attack could read from it.

## Requirements

- Docker Desktop (Windows or macOS), or Docker Engine with the Compose plugin (Linux).
- Disk space for the image and model weights (several GB).
- Optional, for speed: an NVIDIA GPU with a current driver. On Windows, Docker
  Desktop must use the WSL2 backend. Without a GPU the app runs on the CPU.
- Optional, for summaries and speaker labels: [Ollama](https://ollama.com)
  running on the same computer.

## Install

1. Install Docker Desktop, start it, and wait until it says the engine is running.
2. Download this repository (green **Code** button, **Download ZIP**, then
   extract it) or `git clone` it.
3. Open a terminal in the extracted folder (the one with `docker-compose.yml`).
4. Create your settings file.
   - PowerShell: `Copy-Item .env.example .env`
   - macOS or Linux: `cp .env.example .env`
5. Optional: open `.env` in a text editor and change settings (see Options).
6. Build and start.
   - Without a GPU: `docker compose up -d --build`
   - With an NVIDIA GPU:
     `docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d --build`
   - Windows shortcut: `.\deploy.ps1` (adds the GPU file when `nvidia-smi` is
     found; `.\deploy.ps1 -Cpu` skips it). If PowerShell blocks the script, run
     `powershell -ExecutionPolicy Bypass -File .\deploy.ps1`.
7. Open http://127.0.0.1:8000 in a browser.

For summaries and speaker labels:

1. Install Ollama and start it.
2. Run `ollama pull qwen3.5:4b` (or pull another model and set `OLLAMA_MODEL` in
   `.env` to its exact name).
3. On Linux, Ollama listens only on the loopback address by default, which a
   container cannot reach. Set `OLLAMA_HOST=0.0.0.0` for the Ollama service and
   restart it, and block port 11434 from your network with a firewall.

## Using it

1. Click **Cleanup style** to pick a preset and an output format.
2. Click **Add recordings** and choose audio files (m4a, aac, wav, mp3, flac,
   ogg, opus), or drag them onto the box.
3. Wait for the scan. The card then shows how much can be removed.
4. Optional: open **Details and manual edits**. Click a coloured section to hear
   it, then click **Keep** or **Remove**. Change the name under **Save as**.
5. Click **Process full recording**.
6. Click **Download output**.
7. To transcribe, click **Transcribe** (or **Transcribe with speakers**). The
   first run downloads the Whisper model, so it takes much longer.
8. To summarise, click **Summarise** after the transcript is ready.
9. Download the transcript as Text, With times, SRT, VTT, or the summary as Markdown.
10. Click **Delete** to remove the recording and everything made from it.

If nothing is found to remove: open **Details and manual edits**, click
**Measure and suggest**, then **Re-scan with these settings**.

To stop the app: `docker compose --profile tunnel down` (or `.\stop.ps1`).
Logs: `docker compose logs -f` (or `.\logs.ps1`). Status: `.\status.ps1`.
To update after changing files, repeat step 6.

## Your own vocabulary

Whisper can be told which names and jargon to expect.

1. Open `app/vocab.txt` in a text editor.
2. Replace the example words with yours, separated by commas. Lines starting with
   `#` are ignored. Only the first 900 characters are used.
3. Rebuild: repeat install step 6.

An empty or missing file simply means no hint. Do not commit private names to a
public repository.

## Options (`.env`)

| Setting | Default | Meaning |
|---|---|---|
| `VOICE_DATA_DIR` | `./data` | Folder for recordings, outputs and the database |
| `VOICE_PORT` | `8000` | Local port |
| `RETENTION_DAYS` | `7` | Days a finished export is kept |
| `WHISPER_MODEL` | `large-v3-turbo` | faster-whisper model name |
| `WHISPER_LANGUAGE` | `en` | Language code; empty means auto-detect |
| `WHISPER_DEVICE` | `auto` | `auto`, `cpu` or `cuda` |
| `WHISPER_COMPUTE` | `auto` | For example `int8_float16` on a small GPU |
| `WHISPER_BEAM` | `1` | Beam size |
| `OLLAMA_HOST` | `http://host.docker.internal:11434` | Ollama address |
| `OLLAMA_MODEL` | `qwen3.5:4b` | Model for summaries and speaker labels |
| `OLLAMA_KEEP_ALIVE` | `30s` | How long Ollama keeps the model loaded |
| `OLLAMA_NUM_CTX` | `4096` | Context size sent to Ollama |
| `OLLAMA_TIMEOUT` | `600` | Seconds per Ollama request |
| `SUMMARY_CHUNK_SECONDS` | `720` | Length of each section that is summarised |
| `STT_MAX_BYTES` | 200 MB | Upload limit for the transcription API |
| `AUDIO_CHECK` | `on` | `off` skips the noise/hum/clipping/echo/dropout check |
| `CLOUDFLARED_TUNNEL_TOKEN` | empty | Only for the optional tunnel |

To leave the audio check out of the image too:
`docker compose build --build-arg AUDIO_CHECK=off`.

## Optional: remote access through a Cloudflare tunnel

1. In the Cloudflare Zero Trust dashboard, first create an Access application
   with a policy that allows only you, for the hostname you will use.
2. Create a tunnel, add that hostname as a public hostname with the service
   `http://voice-trimmer:8000`, and copy the tunnel token.
3. Put the token in `.env` as `CLOUDFLARED_TUNNEL_TOKEN=...`.
4. Run `docker compose --profile tunnel up -d` (with a GPU, keep both `-f`
   options from install step 6). `deploy.ps1` does this when a token is set.

Installing as an app on a phone, notifications and the Android share target need
HTTPS, so they need a setup like this. If your proxy blocks the manifest file,
allow `/static/*` through without sign-in.

## Transcription API

`POST /v1/audio/transcriptions` accepts OpenAI-style requests (`json`,
`verbose_json`, `text`, `srt`, `vtt`). For Open WebUI on the same Docker Desktop
computer: Settings, Audio, STT engine OpenAI, base URL
`http://host.docker.internal:8000/v1`, any API key, model `whisper-1`. The API
key is not checked.

## What it writes, and where

- `VOICE_DATA_DIR`: `uploads/` (originals), `work/` (previews and partial
  uploads), `outputs/` (exports), `voice_trimmer.db` (job list, transcripts,
  summaries).
- Docker volume `voice-trimmer-whisper-models`: model weights.
- Your browser: theme, last settings and unfinished-upload state.

Retention applies only to recordings that reached **Complete**. Recordings still
waiting for review, failed or stopped stay until you delete them. Expired and
deleted jobs leave a database row with the file name and settings, without the
transcript or summary. Deletion is not secure erasure.

Network traffic: model weights are downloaded from Hugging Face on first use;
transcript text is sent only to the address in `OLLAMA_HOST`.

Permissions: the containers need access to the data folder, and the GPU if you
enable it. No administrator access is needed beyond what Docker itself needs.

## Known limitations

- No authentication (see Security).
- Speaker labels are guessed from the words alone; the model does not hear the audio.
- Transcripts and summaries contain mistakes. Check anything that matters.
- Long sections can exceed `OLLAMA_NUM_CTX`, and Ollama then drops text without
  an error. Raise it if summaries miss things.
- Upload size is not limited, and each API or share upload is read into memory.
- One recording is processed at a time.
- API requests may name any Whisper model, which is then downloaded.

## Troubleshooting

- **Build or start fails mentioning nvidia or gpu:** start without
  `docker-compose.gpu.yml`.
- **Port already in use:** set `VOICE_PORT` in `.env` to another number.
- **"Could not reach Ollama":** check that Ollama is running (see the Linux note
  above).
- **"Ollama is up but does not have ...":** run `ollama pull` with that exact name.
- **GPU runs out of memory:** set `WHISPER_COMPUTE=int8_float16` or use a smaller
  `WHISPER_MODEL`.
- **Old version still shows in the browser:** close all tabs of the app and reopen.

## Comparing Whisper models

See `bench/README.md`.

## Tests

`pip install -r requirements-dev.txt` then `python -m pytest -q tests` (needs
FFmpeg). The tests do not load Whisper or contact Ollama.

## License

MIT, see `LICENSE`. Third-party notices are in `THIRD-PARTY-NOTICES.md`.
