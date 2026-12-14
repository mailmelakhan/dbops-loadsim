#!/bin/bash
# Installs the load simulator UI as a service on an Amazon Linux 2023 EC2 instance.
# Run from anywhere:   bash dbops-loadsim/deploy/ec2/setup.sh
set -euo pipefail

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

echo "==> Installing the loadsim-ui service"
sed "s#__APP_DIR__#$APP_DIR#g; s#__USER__#$RUN_USER#g" deploy/ec2/loadsim-ui.service \
  | sudo tee /etc/systemd/system/loadsim-ui.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable loadsim-ui >/dev/null 2>&1

cat <<EOF

Done. Next:
  1. nano $APP_DIR/loadsim.env          (LOADSIM_HOSTED=1 and AWS_REGION; no passwords here)
     Create the dbops/loadsim/ui secret and at least one dbops/loadsim/env/<name> secret (README)
  2. sudo systemctl restart loadsim-ui
  3. sudo systemctl status loadsim-ui   (should say: active (running))
Then open  http://<this server's public IP>:8501
EOF
