# Changelog

## 1.0.1 - 2026-12-24

- The Docker image builds again. The audio check got a torchvision that did not
  match its CPU-only torch.
- A finished recording keeps its download when a transcription or summary is
  interrupted by restarts more than twice. Interruptions are now counted per
  step instead of adding up over the life of the recording.
- If the reply to the end of an upload gets lost, trying again returns the same
  recording instead of uploading everything again and creating a duplicate.

## 1.0.0 - 2026-12-23

First public version.

Fixes:
- Deleting a recording, or letting it expire, now removes every export (including
  split parts), the preview files, the transcript and the summary.
- A split export no longer packs files left over from an earlier or cancelled run.
- Stopping or failing a transcription or summary on a finished recording keeps it
  finished, so the download stays available and retention still applies.
- Re-scanning discards the earlier export, so a later transcript cannot get
  timestamps from the wrong set of cuts.
- A pause at the very start of a recording is no longer missed.
- Recordings with well over a thousand pauses no longer fail to export.
- "Save as" now names the file saved by the Download button.
- Notifications and offline fallback work: the service worker controls the page.
- The Android share target is now declared in the web app manifest.
- The server stays responsive during API transcriptions and threshold measuring.
- The Ollama check now requires the exact model tag.
- One default summary model everywhere.
- Two different files with the same name and size no longer share a resumable
  upload.
- Abandoned partial uploads are removed after the retention period.
- The benchmark no longer crashes when the reference transcript is empty.
- The app is published on 127.0.0.1 by default, data goes in ./data by default,
  and it starts on machines without an NVIDIA GPU.
