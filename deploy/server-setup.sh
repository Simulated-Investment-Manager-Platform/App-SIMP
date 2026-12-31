#!/usr/bin/env bash
# Run once on a new Ubuntu server, from the cloned repository:  bash deploy/server-setup.sh
# Installs Docker and rclone, opens the web ports, adds swap and creates deploy/.env.
set -euo pipefail
cd "$(dirname "$0")"

sudo apt-get update
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y docker.io docker-compose-v2 docker-buildx rclone iptables-persistent
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"

# Oracle's Ubuntu images block everything except SSH in the machine's own firewall.
for port in 80 443; do
  if ! sudo iptables -C INPUT -p tcp --dport "$port" -j ACCEPT 2>/dev/null; then
    sudo iptables -I INPUT 1 -p tcp --dport "$port" -j ACCEPT
  fi
done
sudo netfilter-persistent save

# Swap, so a large run slows down instead of being killed.
if [ ! -f /swapfile ]; then
  sudo fallocate -l 4G /swapfile
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile
  sudo swapon /swapfile
  echo "/swapfile none swap sw 0 0" | sudo tee -a /etc/fstab >/dev/null
fi

sudo mkdir -p /srv/simp/lake /srv/simp/backup
sudo chown -R "$USER" /srv/simp

if [ ! -f .env ]; then
  cp .env.example .env
  chmod 600 .env
  sed -i "s/^POSTGRES_PASSWORD=.*/POSTGRES_PASSWORD=$(openssl rand -hex 24)/" .env
  sed -i "s/^SIMP_SESSION_SECRET=.*/SIMP_SESSION_SECRET=$(openssl rand -hex 32)/" .env
fi

echo
echo "Done. Log out and back in (so Docker works without sudo), then fill in deploy/.env."
