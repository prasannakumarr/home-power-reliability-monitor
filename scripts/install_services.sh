#!/usr/bin/env bash
# Install + enable the systemd units (run once as your normal user; it uses sudo).
#
# The unit files in systemd/ are templates: @APP_USER@ and @APP_DIR@ are replaced
# with the current user and this checkout's absolute path, so nothing about your
# machine has to be committed. Override with APP_USER=... APP_DIR=... if needed.
set -euo pipefail
cd "$(dirname "$0")/.."

APP_USER="${APP_USER:-$(id -un)}"
APP_DIR="${APP_DIR:-$(pwd -P)}"

case "$APP_USER$APP_DIR" in
  *[\#\&\|\\]*) echo "APP_USER/APP_DIR contain unsupported characters" >&2; exit 1 ;;
esac

units=(power-monitor.service power-dashboard.service
       power-monitor-backup.service power-monitor-backup.timer)
enable=(power-monitor.service power-dashboard.service power-monitor-backup.timer)

# The nightly Bayesian analysis is optional: only if its venv exists.
if [[ -x .venv-bayes/bin/python ]]; then
  units+=(power-bayes.service power-bayes.timer)
  enable+=(power-bayes.timer)
fi

for u in "${units[@]}"; do
  sed -e "s#@APP_USER@#${APP_USER}#g" -e "s#@APP_DIR@#${APP_DIR}#g" "systemd/$u" \
    | sudo tee "/etc/systemd/system/$u" >/dev/null
  echo "installed /etc/systemd/system/$u"
done

sudo systemctl daemon-reload
sudo systemctl enable --now "${enable[@]}"
systemctl --no-pager status power-monitor.service power-dashboard.service | head -20
