#!/bin/bash
# Set up the arlomon monitoring app on the Pi, entirely in user space (no sudo).
# Safe to re-run. Logs to ~/arlo-monitor/install.log.
set -u
BASE="$HOME/arlo-monitor"
cd "$BASE" || { echo "no $BASE"; exit 1; }
LOG="$BASE/install.log"
exec > >(tee "$LOG") 2>&1
echo "=== arlomon install $(date) ==="

# 1. Python environment (system-site-packages so system libs are visible too)
if [ ! -d .venv ]; then
  python3 -m venv --system-site-packages .venv || exit 1
fi
./.venv/bin/pip install --upgrade -q pip
echo "--- installing deps (this can take a few minutes on a Pi) ---"
./.venv/bin/pip install -q \
  "starlette>=0.40" "uvicorn[standard]>=0.30" "PyYAML>=6" "numpy>=1.26" \
  "opencv-python-headless>=4.9" pytest httpx
echo "pip_exit=$?"

# 2. Config + data dir
[ -f config.yaml ] || cp pi/config.pi.yaml config.yaml
mkdir -p "$(./.venv/bin/python -c 'import yaml;print(yaml.safe_load(open("config.yaml"))["storage"]["data_dir"])')" 2>/dev/null
mkdir -p models

# 3. Sanity imports + tests
echo "--- import check ---"
./.venv/bin/python -c "import starlette, uvicorn, yaml, numpy, cv2; print('imports ok cv2', cv2.__version__)"
echo "--- pytest ---"
./.venv/bin/python -m pytest -q 2>&1 | tail -6

# 4. System tools needed for recording / live view / talk (installed via apt).
echo "--- system media tools ---"
for t in gst-launch-1.0 ffmpeg; do
  if command -v "$t" >/dev/null 2>&1; then echo "found: $t"; else echo "MISSING: $t"; MISSING=1; fi
done
if [ "${MISSING:-0}" = 1 ]; then
  echo "Install the media tools (needs sudo, one time):"
  echo "  sudo apt install -y ffmpeg gstreamer1.0-tools gstreamer1.0-plugins-good gstreamer1.0-plugins-bad"
fi

echo "=== done $(date) ==="
