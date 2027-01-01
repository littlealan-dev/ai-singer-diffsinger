FROM node:25.2.1-bookworm-slim AS singer_node
FROM nvidia/cuda:12.3.2-cudnn9-runtime-ubuntu22.04

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080 \
    PYTHONPATH=/app

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 \
        python3-venv \
        python3-distutils \
        python3-pip \
        ffmpeg \
        libsndfile1 \
        libgomp1 \
        gcc \
        g++ \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN python3 -m pip install --no-cache-dir --upgrade pip && \
    python3 -m pip install --no-cache-dir -r /app/requirements.txt && \
    python3 -m pip uninstall -y onnxruntime && \
    arch="$(dpkg --print-architecture)" && \
    if [ "${arch}" = "amd64" ]; then \
      python3 -m pip install --no-cache-dir onnxruntime-gpu; \
    else \
      python3 -m pip install --no-cache-dir onnxruntime; \
    fi

RUN python3 -c "import nltk; nltk.download('averaged_perceptron_tagger_eng')"
ENV NLTK_DATA=/root/nltk_data

COPY env/voicebank_manifest.dev.json /app/env/voicebank_manifest.dev.json
COPY env/voicebank_manifest.prod.json /app/env/voicebank_manifest.prod.json
COPY bundled_assets/vocoders/pc_nsf_hifigan_44.1k /app/assets/vocoders/pc_nsf_hifigan_44.1k
# The enabled voicebanks, baked by Cloud Build (scripts/bake_voicebanks.py):
# prod reads them here and never downloads one.
COPY baked_voicebanks /app/voicebanks
ENV BAKED_VOICEBANKS_DIR=/app/voicebanks
# Keep PyTorch and ONNX in separate Python environments on both tiers.
COPY --from=singer_node /usr/local/bin/node /usr/local/bin/node
COPY src/soulx/requirements-worker.txt /tmp/soulx-requirements.txt
RUN python3 -m venv /opt/soulx && \
    /opt/soulx/bin/pip install --no-cache-dir torch==2.7.1 torchaudio==2.7.1 --index-url https://download.pytorch.org/whl/cu128 && \
    /opt/soulx/bin/pip install --no-cache-dir -r /tmp/soulx-requirements.txt
ENV SOULX_PYTHON=/opt/soulx/bin/python SOULX_DEVICE=cuda SOULX_ROOT=/app/baked_soulx
COPY baked_soulx /app/baked_soulx
COPY src /app/src
RUN "$SOULX_PYTHON" -m src.soulx.inference --check && \
    node src/chimera/worker.mjs "$SOULX_ROOT/chimera_sing.wasm" --catalog
RUN python3 -m src.api.check_baked_voicebanks env/voicebank_manifest.prod.json /app/voicebanks

CMD ["python3", "-m", "src.backend.server", "--host", "0.0.0.0", "--port", "8080", "--log-level", "debug", "--access-log"]
