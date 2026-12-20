#!/bin/bash
set -e

python -m pytest -v \
    --cov=worker --cov-report=term-missing --cov-fail-under=100 \
    testWorker.py
