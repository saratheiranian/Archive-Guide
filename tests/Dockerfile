FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /tests

RUN pip install --no-cache-dir pytest==8.4.2 requests==2.32.5

COPY test_system.py .

RUN useradd --create-home --uid 10001 tester
USER tester

CMD ["python", "-m", "pytest", "-v", "-rs", "-p", "no:cacheprovider", "test_system.py"]
