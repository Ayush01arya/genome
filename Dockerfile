FROM python:3.13-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app app
COPY data data
COPY static static
COPY eval/eval_results.json eval/eval_results.json
COPY docs/demo docs/demo

RUN useradd --uid 10001 --no-create-home genome && mkdir -p .cache traces && chown genome:genome .cache traces
USER genome
# This user has no home folder, and the model download needs a writable one.
ENV HF_HOME=/app/.cache/huggingface

# Download the search model now, so a start needs no download. Without it the app would fall back to a non-semantic
# search with only a warning, so the build fails instead.
RUN python -c "from app.config import CACHE_DIR, CORPUS_DIR; from app.corpus import Corpus; \
from app.retrieval import HybridRetriever, build_embedder; \
r = HybridRetriever(Corpus(CORPUS_DIR).chunks, build_embedder('fastembed', 'BAAI/bge-small-en-v1.5', CACHE_DIR), cache_dir=CACHE_DIR); \
assert r.dense_backend.startswith('fastembed'), 'the search model did not download'"

EXPOSE 8000
# one worker: traces and request de-duplication are kept in memory
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
