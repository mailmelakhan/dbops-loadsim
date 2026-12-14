#!/bin/bash
# Installs the load simulator as services on an Amazon Linux 2023 EC2 instance: the web UI, the 24/7
# baseline and the nightly prune timer.
# Run from anywhere:   bash dbops-loadsim/deploy/ec2/setup.sh
#   --non-interactive   used by the CDK host's user data: loadsim.env must already exist; installs and starts
#                       everything and prints no next steps.
set -euo pipefail

NON_INTERACTIVE=0
[ "${1:-}" = "--non-interactive" ] && NON_INTERACTIVE=1

APP_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
RUN_USER="$(whoami)"
echo "==> Installing into $APP_DIR (service user: $RUN_USER)"

echo "==> Installing uv"
if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi

echo "==> Creating the Python environment and installing the simulator"
cd "$APP_DIR"
# uv downloads the Python version in .python-version and installs the locked dependencies.
uv sync --locked --no-dev --extra ui --quiet
mkdir -p logs

if [ "$NON_INTERACTIVE" = 1 ] && [ ! -f loadsim.env ]; then
  echo "!!  --non-interactive needs $APP_DIR/loadsim.env to exist already" >&2
  exit 1
fi
if [ ! -f loadsim.env ]; then
  cp deploy/ec2/loadsim.env.example loadsim.env
  chmod 600 loadsim.env
  echo "==> Created loadsim.env (fill in your values next)"
fi
if ! grep -q '^LOADSIM_HOSTED=' loadsim.env; then
  echo "!!  loadsim.env has no LOADSIM_HOSTED=1 line. Add it: the UI then requires the passwords in the"
  echo "!!  dbops/loadsim/ui secret. Database settings now live in Secrets Manager (see the README);"
  echo "!!  RDS_HOST, ADMIN_PASSWORD, APP_PASSWORD and LOADSIM_UI_PASSWORD can be removed from loadsim.env."
fi

echo "==> Installing the loadsim-ui, loadsim-baseline and loadsim-prune services"
for unit in loadsim-ui.service loadsim-baseline.service loadsim-prune.service loadsim-prune.timer; do
  sed "s#__APP_DIR__#$APP_DIR#g; s#__USER__#$RUN_USER#g" "deploy/ec2/$unit" \
    | sudo tee "/etc/systemd/system/$unit" >/dev/null
done
sudo systemctl daemon-reload

if [ "$NON_INTERACTIVE" = 1 ]; then
  sudo systemctl enable --now loadsim-ui loadsim-prune.timer
  # --no-block: until the databases are seeded the baseline's ExecStartPre (loadsim check) fails and systemd
  # retries every minute; that must not fail this script (and the instance's user data).
  sudo systemctl enable --now --no-block loadsim-baseline
  echo "==> Started loadsim-ui, loadsim-baseline and loadsim-prune.timer"
  exit 0
fi
sudo systemctl enable loadsim-ui loadsim-baseline loadsim-prune.timer >/dev/null 2>&1

cat <<EOF

Done. Next:
  1. nano $APP_DIR/loadsim.env          (LOADSIM_HOSTED=1 and AWS_REGION; no passwords here)
     Create the dbops/loadsim/ui secret and at least one dbops/loadsim/env/<name> secret (README)
  2. sudo systemctl restart loadsim-ui
  3. sudo systemctl status loadsim-ui   (should say: active (running))
  4. After seeding: sudo systemctl start loadsim-baseline loadsim-prune.timer
Then open  http://<this server's public IP>:8501
EOF
