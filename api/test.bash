#!/bin/bash
set -e

python -m pytest -v \
    --cov=. --cov-report=term-missing --cov-fail-under=100 \
    testMain.py testMessaging.py testDatabase.py testGame.py \
    testCommands.py testTelemetry.py
