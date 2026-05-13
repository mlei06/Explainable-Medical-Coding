FROM python:3.11.5-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Build-essential is needed for some wheels (torch CPU build, etc.).
# curl is kept for in-container debugging; wget removed (was only used for model downloads).
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Weights are NOT baked into the image. Mount a volume at /app/models (or whatever
# MODELS_DIR points to) containing the base encoder and any fine-tuned heads.
# Configure the registry via MODEL_REGISTRY + DEFAULT_MODEL env vars at run time.
RUN mkdir -p /app/models

COPY . .

# The PORT env var is honored for platforms like Render/Railway. Default 8084.
EXPOSE 8084

CMD ["sh", "-c", "exec uvicorn api:app --host 0.0.0.0 --port ${PORT:-8084}"]
