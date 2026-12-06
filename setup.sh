#!/usr/bin/env bash
# KMA setup: Python venv + dependencies + Go web server build.
set -e
cd "$(dirname "${BASH_SOURCE[0]}")"
echo "[1/3] Python venv"
[ -d venv ] || python3 -m venv venv
venv/bin/pip install -q --upgrade pip
venv/bin/pip install -q -r requirements.txt
echo "[2/3] Go web server"
(cd web-server && go build -o kma-server .)
echo "[3/3] Config files"
[ -f .env ] || { echo "WARNING: .env missing - see docs.txt"; }
[ -f keys.txt ] || printf '# Groq API keys, one per line\n' > keys.txt
chmod 600 .env keys.txt 2>/dev/null || true
chmod +x kmactl
echo "Done. Put Groq keys in keys.txt, check .env, then: ./kmactl selftest && ./kmactl start"
