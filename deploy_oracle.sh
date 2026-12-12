#!/usr/bin/env bash
set -e

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
DOMAIN="${1:-print.fruitsgenerator.co.in}"

echo "=== QuickPrint Cloud - Oracle Cloud Ubuntu Setup ==="
echo "App Directory: $APP_DIR"
echo "Domain: $DOMAIN"

# 1. Create 2GB Swap on 1GB Micro VMs so PyMuPDF & Gunicorn never hit OOM
TOTAL_RAM_MB=$(free -m | awk '/^Mem:/{print $2}')
if [ "$TOTAL_RAM_MB" -lt 2048 ] && [ ! -f /swapfile ]; then
  echo "[+] Creating 2GB swap file for ${TOTAL_RAM_MB}MB RAM VM..."
  sudo fallocate -l 2G /swapfile || sudo dd if=/dev/zero of=/swapfile bs=1M count=2048
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile
  sudo swapon /swapfile
  if ! grep -q '/swapfile' /etc/fstab; then
    echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
  fi
fi

# 2. System packages (non-interactive)
export DEBIAN_FRONTEND=noninteractive
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip nginx certbot python3-certbot-nginx git curl iptables-persistent

# 3. Python virtualenv & dependencies
cd "$APP_DIR"
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

mkdir -p "$APP_DIR/uploads" "$APP_DIR/previews" "$APP_DIR/thumbnails"

# 4. Open HTTP (80) & HTTPS (443) persistently on Oracle Ubuntu iptables
sudo iptables -C INPUT -p tcp --dport 80 -j ACCEPT 2>/dev/null || sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 80 -j ACCEPT || sudo iptables -I INPUT 1 -p tcp --dport 80 -j ACCEPT
sudo iptables -C INPUT -p tcp --dport 443 -j ACCEPT 2>/dev/null || sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 443 -j ACCEPT || sudo iptables -I INPUT 1 -p tcp --dport 443 -j ACCEPT
sudo netfilter-persistent save || true

# 5. Choose optimal Gunicorn workers by VM RAM
WORKERS=1
if [ "$TOTAL_RAM_MB" -ge 1800 ]; then
  WORKERS=2
fi

sudo tee /etc/systemd/system/quickprint.service >/dev/null <<EOF
[Unit]
Description=QuickPrint 24/7 Cloud Queue
After=network.target

[Service]
User=$USER
WorkingDirectory=$APP_DIR
Environment="PATH=$APP_DIR/venv/bin"
ExecStart=$APP_DIR/venv/bin/gunicorn app:app --workers $WORKERS --threads 8 --worker-class gthread --max-requests 500 --max-requests-jitter 50 --timeout 120 --bind 127.0.0.1:8000
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable quickprint
sudo systemctl restart quickprint

# 6. Nginx reverse proxy for custom domain
sudo tee /etc/nginx/sites-available/quickprint >/dev/null <<EOF
server {
    listen 80 default_server;
    server_name $DOMAIN _;
    client_max_body_size 100M;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 120s;
    }
}
EOF

sudo ln -sf /etc/nginx/sites-available/quickprint /etc/nginx/sites-enabled/quickprint
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t
sudo systemctl restart nginx

sleep 2
echo "=== Local Health Check ==="
curl -sS http://127.0.0.1:8000/api/health || true
echo ""
echo "=== Oracle Cloud Setup Complete! ==="
