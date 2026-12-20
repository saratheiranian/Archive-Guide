FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HF_HOME=/opt/hf-cache \
    SEMANTIC_MODEL=sentence-transformers/all-MiniLM-L6-v2

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

RUN python -c "import os; from sentence_transformers import SentenceTransformer; SentenceTransformer(os.environ['SEMANTIC_MODEL'])"

COPY worker.py .


FROM base AS test
RUN pip install --no-cache-dir pytest==8.4.2 pytest-cov==7.0.0
COPY .coveragerc test.bash testWorker.py ./
RUN HF_HUB_OFFLINE=1 bash test.bash \
    && touch /tmp/tests-passed


FROM base AS runtime
COPY --from=test /tmp/tests-passed /tmp/tests-passed

ENV HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1
RUN useradd --create-home --uid 10001 appuser \
    && chown -R appuser /opt/hf-cache
USER appuser

EXPOSE 8001
CMD ["python", "worker.py"]
