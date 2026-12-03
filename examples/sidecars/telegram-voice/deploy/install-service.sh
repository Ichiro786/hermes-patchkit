#!/usr/bin/env bash
# Installs and starts the systemd user service. Safe to re-run.
set -eu
here="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
root="$(cd "$here/.." && pwd)"
dest="$HOME/.config/systemd/user"
conf="$HOME/.config/tgvoice"
mkdir -p "$dest" "$conf"
chmod 700 "$conf"
if [ ! -f "$conf/tgvoice.env" ]; then
  install -m 600 "$here/tgvoice.env.example" "$conf/tgvoice.env"
  echo "Created $conf/tgvoice.env: fill in TGV_OWNER_ID (required) and re-run this script."
  exit 0
fi
chmod 600 "$conf/tgvoice.env"
grep -Eq '^TGV_OWNER_ID=[0-9]+' "$conf/tgvoice.env" || { echo "TGV_OWNER_ID is not set in $conf/tgvoice.env"; exit 1; }
sed "s#@INSTALL_DIR@#$root#g" "$here/tgvoice.service" > "$dest/tgvoice.service"
chmod 644 "$dest/tgvoice.service"
systemctl --user daemon-reload
systemctl --user enable --now tgvoice.service
systemctl --user --no-pager --lines=5 status tgvoice.service
