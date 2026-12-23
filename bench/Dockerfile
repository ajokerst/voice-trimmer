# Benchmark-only image. Separate from the app so nothing here can affect the
# running Voice Trimmer container.
#
# CUDA libraries come from pip rather than from an nvidia/cuda base image. That
# avoids pinning a CUDA image tag that has to match your driver, and it is the
# path faster-whisper itself documents. All you need on Windows is a current
# NVIDIA driver plus Docker Desktop's GPU support; no CUDA toolkit install.
#
# If this route ever fails, the alternative is a CUDA base image with cuDNN 9:
#   FROM nvidia/cuda:12.4.1-cudnn-runtime-ubuntu22.04
FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# CTranslate2 (what faster-whisper runs on) needs cuBLAS and cuDNN 9 for CUDA 12.
RUN pip install --no-cache-dir \
        faster-whisper==1.2.1 \
        "nvidia-cublas-cu12>=12.3" \
        "nvidia-cudnn-cu12>=9.0,<10"

# CTranslate2 loads these by name at runtime, so they have to be on the path.
ENV LD_LIBRARY_PATH=/usr/local/lib/python3.12/site-packages/nvidia/cublas/lib:/usr/local/lib/python3.12/site-packages/nvidia/cudnn/lib
# Keep downloaded weights in a mounted volume so you pay for them once.
ENV HF_HOME=/models
ENV HF_HUB_DISABLE_PROGRESS_BARS=1

WORKDIR /bench
COPY benchmark.py /bench/benchmark.py
COPY vocab.txt /bench/vocab.txt

ENTRYPOINT ["python", "/bench/benchmark.py"]
