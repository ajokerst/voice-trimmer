FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY app/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# CTranslate2 (under faster-whisper) loads cuBLAS and cuDNN by name at runtime.
# They come from pip rather than a CUDA base image, so this image needs no
# matching CUDA tag: just a current NVIDIA driver on the host plus Docker
# Desktop GPU support. With no GPU visible it falls back to CPU int8 on its own.
ENV LD_LIBRARY_PATH=/usr/local/lib/python3.12/site-packages/nvidia/cublas/lib:/usr/local/lib/python3.12/site-packages/nvidia/cudnn/lib
# Model weights live in a volume so they are downloaded once.
ENV HF_HOME=/models
ENV HF_HUB_DISABLE_PROGRESS_BARS=1

# Optional audio-problem check (AADD). CPU-only torch keeps the image small; the
# GPU stays free for Whisper. torch and torchvision must come from the same index:
# a torchvision from PyPI does not match the CPU build and breaks AADD. Build with --build-arg AUDIO_CHECK=off to skip it.
# AADD is pinned to a reviewed commit. Its small "lite" weights are fetched at
# build time into /opt/aadd so the running container never needs the network.
ARG AUDIO_CHECK=on
ARG AADD_COMMIT=bdc1b248a7b7ea5df1ab2ab4b8de200a15fedd1f
ENV AUDIO_CHECK=${AUDIO_CHECK}
ENV AADD_CACHE=/opt/aadd
RUN if [ "$AUDIO_CHECK" != "off" ]; then \
      apt-get update && apt-get install -y --no-install-recommends git libsndfile1 \
      && pip install --no-cache-dir torch torchvision --index-url https://download.pytorch.org/whl/cpu \
      && pip install --no-cache-dir "aadd @ git+https://github.com/gertelrina/aadd.git@${AADD_COMMIT}" \
      && mkdir -p /opt/aadd \
      && python -c "from aadd.model import resolve_model_path as r; print(r('v3-lite'))" \
      && apt-get purge -y git && apt-get autoremove -y && rm -rf /var/lib/apt/lists/* ; \
    fi

COPY app /app
RUN mkdir -p /media/uploads /media/work /media/outputs

EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
