FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py models.py database.py state.py messaging.py commands.py telemetry.py \
     firebase_authentication.py game.py ./


FROM base AS test
COPY requirements-test.txt .
RUN pip install --no-cache-dir -r requirements-test.txt
COPY .coveragerc test.bash test*.py ./
RUN DATABASE_PATH=/tmp/test.db bash test.bash \
    && touch /tmp/tests-passed


FROM base AS runtime
COPY --from=test /tmp/tests-passed /tmp/tests-passed

RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /data && chown appuser /data
COPY entrypoint.sh .
ENTRYPOINT ["sh", "/app/entrypoint.sh"]

EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=5s --start-period=15s --retries=5 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health', timeout=4)"

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
