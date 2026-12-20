FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY worker.py .


FROM base AS test
RUN pip install --no-cache-dir pytest==8.4.2 pytest-cov==7.0.0
COPY .coveragerc test.bash testWorker.py ./
RUN bash test.bash \
    && touch /tmp/tests-passed


FROM base AS runtime
COPY --from=test /tmp/tests-passed /tmp/tests-passed

RUN useradd --create-home --uid 10001 appuser
USER appuser

EXPOSE 8001
CMD ["python", "worker.py"]
