FROM python:3.12-slim

RUN exit 1

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libportaudio2 \
    portaudio19-dev \
    build-essential \
    python3-dev \
    libgomp1 \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir uv
ENV UV_LINK_MODE=copy

WORKDIR /app

COPY worker_vad/requirements.txt ./

RUN uv pip install --system --no-cache setuptools==69.5.1
RUN uv pip install --system --no-cache --index-url https://download.pytorch.org/whl/cpu torch==2.4.0 torchaudio==2.4.0
RUN uv pip install --system --no-cache -r requirements.txt

COPY shared/ ./shared/
COPY worker_vad/ ./worker_vad/

ENV PYTHONPATH=/app

CMD ["python", "-m", "worker_vad.main"]
