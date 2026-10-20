#!/usr/bin/env bash
# KMA Setup Script
# Creates Python venv, installs dependencies, and configures Playwright

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo "=== KMA Setup Script ==="
echo "Working directory: $SCRIPT_DIR"

# Create Python virtual environment
echo ""
echo "[1/4] Creating Python virtual environment at venv/ ..."
python3 -m venv venv
echo "      Done."

# Activate and install requirements
echo ""
echo "[2/4] Installing Python dependencies ..."
source venv/bin/activate
pip install --upgrade pip -q
pip install groq playwright beautifulsoup4 scikit-learn requests python-dotenv markdown
echo "      Done."

# Install Playwright browsers
echo ""
echo "[3/4] Installing Playwright Chromium browser ..."
playwright install chromium
echo "      Done."

# Create reading-queue.txt if not present
echo ""
echo "[4/4] Checking for reading-queue.txt ..."
if [ ! -f "reading-queue.txt" ]; then
    cat > reading-queue.txt << 'EOF'
# KMA Reading Queue - Plain topics (no URL needed)
# The pipeline will find the best resources automatically
# Format: just write the topic, one per line

eBPF: The Linux Kernel Superpower
XDP and DPDK: Kernel Bypass Networking
Wavelet Trees: A Swiss Army Knife Data Structure
EOF
    echo "      Created reading-queue.txt with example topics."
else
    echo "      reading-queue.txt already exists, skipping."
fi

# Copy .env.example if no .env exists
if [ ! -f ".env" ] && [ -f ".env.example" ]; then
    cp .env.example .env
    echo ""
    echo "[INFO] Copied .env.example to .env. Edit it to add your GROQ_API_KEY and SMTP settings."
fi

echo ""
echo "=== Setup Complete! ==="
echo ""
echo "Next steps:"
echo "  1. Edit .env and set your GROQ_API_KEY"
echo "  2. Activate the venv:  source venv/bin/activate"
echo "  3. Build the Go server: cd web-server && go build -o kma-server ."
echo "  4. Run a test article:  python3 cron-job/weekly_runner.py --topic 'eBPF'"
echo "  5. Start the server:    ./web-server/kma-server"
echo ""
