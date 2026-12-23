#!/usr/bin/env bash
# First boot of the server: Docker, swap, and the repo in /opt/hail. Starts no
# Hail service; that needs .env (docs/public/self-host/vm-deploy.md, step 3).
set -euo pipefail

# Swap, so a short memory peak slows the server down instead of making the
# kernel kill a live call.
if [ ! -f /swapfile ]; then
  fallocate -l 4G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  echo '/swapfile none swap sw 0 0' >>/etc/fstab
  echo 'vm.swappiness=10' >/etc/sysctl.d/90-hail.conf
  sysctl --system >/dev/null
fi

curl -fsSL https://get.docker.com | sh
usermod -aG docker ubuntu

install -d -o ubuntu -g ubuntu /opt/hail
sudo -u ubuntu git clone https://github.com/hail-hq/hail /opt/hail
