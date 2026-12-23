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

# The network drops for a moment when the fixed IPv4 is attached during first
# boot, and Ubuntu's own updates can hold the apt lock. Try again after both.
retry() {
  local attempt
  for attempt in 1 2 3 4 5 6 7 8 9 10; do
    if "$@"; then return 0; fi
    echo "Attempt $attempt failed: $*" >&2
    sleep 15
  done
  return 1
}

retry curl -fsSL --connect-timeout 10 --max-time 60 https://get.docker.com -o /root/get-docker.sh
retry sh /root/get-docker.sh
rm /root/get-docker.sh
usermod -aG docker ubuntu

install -d -o ubuntu -g ubuntu /opt/hail
retry sudo -u ubuntu git clone https://github.com/hail-hq/hail /opt/hail
