// uploader.js - Resumable chunked upload engine with retry/backoff.

const VT_CHUNK_SIZE_FALLBACK = 8 * 1024 * 1024;
const VT_MAX_RETRIES = 5;
const VT_RETRY_BASE_MS = 1000;

// A failed chunk is retried up to VT_MAX_RETRIES times, so the chunk size is
// also the amount of mobile data a single bad chunk can burn. Match it to the
// connection instead of always sending 8 MB blocks.
function vtConnection() {
  return navigator.connection || navigator.mozConnection || navigator.webkitConnection || null;
}

function vtPreferredChunkSize() {
  const c = vtConnection();
  if (!c) return VT_CHUNK_SIZE_FALLBACK;
  if (c.saveData) return 512 * 1024;
  switch (c.effectiveType) {
    case "slow-2g":
    case "2g": return 512 * 1024;
    case "3g": return 2 * 1024 * 1024;
    default: return VT_CHUNK_SIZE_FALLBACK;
  }
}

function vtIsMetered() {
  const c = vtConnection();
  if (!c) return false;
  if (c.saveData) return true;
  return c.type === "cellular";
}

// FastAPI wraps every error as {"detail": ...}, and the 409 responses from
// /complete put a JSON *string* inside detail. Unwrap both layers so the UI gets
// a readable message and the list of chunks the server says it never received.
async function vtErrorInfo(res) {
  let text = "";
  try { text = await res.text(); } catch (e) {}
  let body = null;
  try { body = JSON.parse(text); } catch (e) {}
  let detail = body && body.detail != null ? body.detail : text;
  if (typeof detail === "string") {
    try {
      const inner = JSON.parse(detail);
      if (inner && typeof inner === "object") detail = inner;
    } catch (e) {}
  }
  if (detail && typeof detail === "object") {
    return {
      message: detail.message || JSON.stringify(detail),
      missing: Array.isArray(detail.missing_chunks) ? detail.missing_chunks : [],
    };
  }
  return { message: String(detail || res.statusText || ("HTTP " + res.status)), missing: [] };
}

class ResumableUpload extends EventTarget {
  constructor(file, settings) {
    super();
    this.file = file;
    this.settings = settings;
    // lastModified keeps two different files with the same name and size apart.
    this.localId = file.name + "::" + file.size + "::" + file.lastModified;
    this.uploadId = null;
    this.chunkSize = VT_CHUNK_SIZE_FALLBACK;
    this.totalChunks = 0;
    this.completedChunks = new Set();
    this.cancelled = false;
    this.paused = false;
    this.status = "idle";
    this.sessionLost = false;
    this.restarts = 0;
    this.resends = 0;
  }

  emit(type, detail) {
    this.dispatchEvent(new CustomEvent(type, { detail: detail }));
  }

  async persist() {
    await vtSaveUploadState({
      localId: this.localId,
      uploadId: this.uploadId,
      fileName: this.file.name,
      fileSize: this.file.size,
      chunkSize: this.chunkSize,
      totalChunks: this.totalChunks,
      completedChunks: Array.from(this.completedChunks),
      settings: this.settings,
      status: this.status,
      updatedAt: Date.now(),
    });
  }

  static async findOrphanedSession(file) {
    const localId = file.name + "::" + file.size + "::" + file.lastModified;
    const saved = await vtGetUploadState(localId);
    if (!saved || !saved.uploadId) return null;
    return saved;
  }

  async startOrResume() {
    const existing = await vtGetUploadState(this.localId);

    if (existing && existing.uploadId) {
      this.uploadId = existing.uploadId;
      this.chunkSize = existing.chunkSize;
      this.totalChunks = existing.totalChunks;

      try {
        const statusRes = await fetch("/api/uploads/" + this.uploadId + "/status");
        if (statusRes.ok) {
          const data = await statusRes.json();
          // Finished earlier, but the reply never arrived: just ask for the result.
          if (data.status === "complete") return this.finish();
          this.completedChunks = new Set(data.received_chunks);
          this.emit("resumed", { completed: this.completedChunks.size, total: this.totalChunks });
        } else {
          await vtDeleteUploadState(this.localId);
          return this.startFresh();
        }
      } catch (e) {
        this.emit("error", { message: "Could not check upload status. Will try to continue anyway.", recoverable: true });
      }
    } else {
      return this.startFresh();
    }

    return this.runChunkLoop();
  }

  async startFresh() {
    const res = await fetch("/api/uploads/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: this.file.name, size: this.file.size, settings: this.settings,
                             chunk_size: vtPreferredChunkSize() }),
    });
    if (!res.ok) {
      const text = await res.text().catch(() => "");
      this.status = "error";
      this.emit("error", { message: "Could not start upload (server said: " + res.status + "). " + text, recoverable: false });
      return;
    }
    const data = await res.json();
    this.uploadId = data.upload_id;
    this.chunkSize = data.chunk_size;
    this.totalChunks = data.total_chunks;
    this.completedChunks = new Set();
    await this.persist();
    return this.runChunkLoop();
  }

  async runChunkLoop() {
    this.status = "uploading";
    this.cancelled = false;
    this.paused = false;

    for (let i = 0; i < this.totalChunks; i++) {
      if (this.cancelled) { this.status = "cancelled"; this.emit("cancelled", {}); return; }
      if (this.paused) { this.status = "paused"; this.emit("paused", { chunkIndex: i }); return; }
      if (this.completedChunks.has(i)) continue;

      const ok = await this.uploadChunkWithRetry(i);
      if (!ok && this.sessionLost) {
        this.sessionLost = false;
        return this.restart("The server no longer has this upload, so it is starting over.");
      }
      if (!ok) {
        this.status = "error";
        this.emit("stuck", {
          chunkIndex: i,
          totalChunks: this.totalChunks,
          message: "Chunk " + (i + 1) + " of " + this.totalChunks + " could not be sent after " + VT_MAX_RETRIES + " attempts.",
        });
        return;
      }

      this.completedChunks.add(i);
      await this.persist();
      this.emit("progress", {
        completed: this.completedChunks.size,
        total: this.totalChunks,
        bytesUploaded: Math.min(this.completedChunks.size * this.chunkSize, this.file.size),
        totalBytes: this.file.size,
      });
    }

    return this.finish();
  }

  async uploadChunkWithRetry(index) {
    const start = index * this.chunkSize;
    const end = Math.min(this.file.size, start + this.chunkSize);
    const blob = this.file.slice(start, end);

    for (let attempt = 1; attempt <= VT_MAX_RETRIES; attempt++) {
      if (this.cancelled) return false;
      try {
        const res = await fetch("/api/uploads/" + this.uploadId + "/chunk/" + index, {
          method: "PUT",
          body: blob,
        });

        if (res.status === 401 || res.status === 403) {
          this.emit("auth-required", { message: "Your sign-in has expired. Sign in again, then retry." });
          return false;
        }

        if (res.ok) return true;

        // The session is gone (server restarted, retention sweep, or already
        // completed). Retrying the same URL five times cannot help.
        if (res.status === 404) {
          this.sessionLost = true;
          return false;
        }

        const text = await res.text().catch(() => "");
        this.emit("chunk-retry", {
          chunkIndex: index,
          attempt: attempt,
          maxAttempts: VT_MAX_RETRIES,
          message: "Chunk " + (index + 1) + " failed (server said " + res.status + "). Retrying (" + attempt + "/" + VT_MAX_RETRIES + ")...",
          detail: text,
        });
      } catch (networkError) {
        this.emit("chunk-retry", {
          chunkIndex: index,
          attempt: attempt,
          maxAttempts: VT_MAX_RETRIES,
          message: "Chunk " + (index + 1) + " failed (connection issue). Retrying (" + attempt + "/" + VT_MAX_RETRIES + ")...",
          detail: String(networkError),
        });
      }

      if (attempt < VT_MAX_RETRIES) {
        const delay = VT_RETRY_BASE_MS * Math.pow(2, attempt - 1);
        await new Promise((r) => setTimeout(r, delay));
      }
    }
    return false;
  }

  async finish() {
    this.status = "assembling";
    this.emit("assembling", {});

    const res = await fetch("/api/uploads/" + this.uploadId + "/complete", { method: "POST" });
    if (!res.ok) {
      const info = await vtErrorInfo(res);
      if (res.status === 409 && info.missing.length && this.resends < 2) {
        // We believed these were uploaded; the server disagrees. Send them again.
        this.resends++;
        info.missing.forEach((i) => this.completedChunks.delete(i));
        await this.persist();
        this.emit("chunk-retry", {
          message: "The server is missing " + info.missing.length + " chunk(s). Sending them again...",
        });
        return this.runChunkLoop();
      }
      if (res.status === 404 || (res.status === 409 && !info.missing.length)) {
        // Unknown session, or every chunk is present but the file is the wrong
        // size. Re-sending cannot repair either one; start a clean session.
        if (this.restarts < 2) return this.restart(info.message);
      }
      this.status = "error";
      this.emit("error", { message: "Could not finish upload: " + info.message, recoverable: true });
      return;
    }

    const data = await res.json();
    this.status = "done";
    await vtDeleteUploadState(this.localId);
    this.emit("done", { jobId: data.job_id });
  }

  // Throw away the server session and begin again from chunk 0. Bounded, so a
  // server that keeps rejecting the file cannot loop the client forever.
  async restart(reason) {
    this.restarts++;
    this.emit("chunk-retry", { message: (reason ? reason + " " : "") + "Restarting the upload." });
    await vtDeleteUploadState(this.localId);
    this.uploadId = null;
    this.completedChunks = new Set();
    this.resends = 0;
    return this.startFresh();
  }

  // What the "Retry now" button calls. runChunkLoop() alone is wrong when the
  // session was discarded, because there is nothing to resume.
  retry() {
    if (!this.uploadId) return this.startFresh();
    return this.runChunkLoop();
  }

  pause() { this.paused = true; }
  resumeAfterPause() { return this.runChunkLoop(); }

  async cancelAndDelete() {
    this.cancelled = true;
    if (this.uploadId) {
      try { await fetch("/api/uploads/" + this.uploadId, { method: "DELETE" }); } catch (e) {}
    }
    await vtDeleteUploadState(this.localId);
  }
}
