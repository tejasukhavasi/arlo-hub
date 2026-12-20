#!/bin/bash
# Update arlomon on the Pi and restart it. Run from the repo root:
#   bash deploy/update.sh
#
# It updates the code one of two ways, auto-detected:
#   * git checkout present -> `git pull`           (clean path once pushed to GitHub)
#   * arlomon-full.tgz present -> extract it       (scp the tarball from your Mac first)
# Then it refreshes Python deps (if the venv exists) and restarts the service.
# Your config.yaml, data/ and .venv are never touched (they're git-ignored / excluded).
set -e
cd "$(cd "$(dirname "$0")/.." && pwd)"
echo "== updating $(pwd) =="

if [ -d .git ]; then
  echo "-- git repo: pulling latest --"
  git pull --ff-only
elif [ -f arlomon-full.tgz ]; then
  echo "-- extracting arlomon-full.tgz --"
  tar xzf arlomon-full.tgz
else
  echo "Nothing to update from: no .git and no arlomon-full.tgz here."
  echo "Either scp the tarball to this folder, or set up a git clone (see README)."
  exit 1
fi

# tar extract drops the executable bit; restore it on helper scripts.
chmod +x pi/*.sh deploy/*.sh 2>/dev/null || true

if [ -x .venv/bin/pip ]; then
  echo "-- refreshing Python deps --"
  .venv/bin/pip install -q -r requirements.txt || true
fi

echo "-- restarting arlomon --"
sudo systemctl restart arlomon
sleep 2
echo -n "arlomon is now: "; systemctl is-active arlomon
echo "Tip: watch it with  journalctl -u arlomon -f"
