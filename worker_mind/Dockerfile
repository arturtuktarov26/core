FROM python:3.12-slim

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
COPY worker_mind/requirements.txt ./

RUN uv pip install --system --no-cache setuptools==69.5.1
RUN uv pip install --system --no-cache -r requirements.txt
COPY shared/ ./shared/
COPY worker_mind/ ./worker_mind/

ENV PYTHONPATH=/app

CMD ["python", "-m", "worker_mind.main"]
