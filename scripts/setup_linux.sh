#!/usr/bin/env bash
set -euo pipefail
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
pip install -e . --no-deps
playwright install chromium
[ -f .env ] || cp .env.example .env
echo "Stage 1 installed. Edit .env, then run: docker compose up -d"
echo "Next: gie init-db"
