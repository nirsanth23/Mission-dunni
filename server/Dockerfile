FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATA_DIR=/data

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Local embedding model for DeepSeek users (DeepSeek has no embeddings API).
# Baked into the image so bots never download it at runtime.
ENV LOCAL_MODEL_DIR=/opt/models
RUN python -c "from fastembed import TextEmbedding; TextEmbedding('BAAI/bge-small-en-v1.5', cache_dir='/opt/models')"     && chmod -R a+rX /opt/models

COPY *.py ./

# Run as an unprivileged user; /data holds the SQLite DB and every user's index.
RUN useradd --create-home app && mkdir /data && chown app /data
USER app
VOLUME ["/data"]

EXPOSE 8000
# One worker only: the bots live in this process's threads.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--proxy-headers"]
