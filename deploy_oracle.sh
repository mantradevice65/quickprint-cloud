#!/usr/bin/env bash
set -e

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
DOMAIN="${1:-print.fruitsgenerator.co.in}"

echo "=== QuickPrint Cloud - Oracle Cloud Ubuntu Setup ==="
echo "App Directory: $APP_DIR"
echo "Domain: $DOMAIN"

sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip nginx certbot python3-certbot-nginx git

cd "$APP_DIR"
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

mkdir -p "$APP_DIR/uploads" "$APP_DIR/previews" "$APP_DIR/thumbnails"

# Open HTTP/HTTPS ports on Oracle Ubuntu iptables firewall
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 80 -j ACCEPT || true
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 443 -j ACCEPT || true
if command -v netfilter-persistent >/dev/null 2>&1; then
  sudo netfilter-persistent save || true
fi

# Systemd service so QuickPrint runs 24/7 and auto-restarts on reboot
sudo tee /etc/systemd/system/quickprint.service >/dev/null <<EOF
[Unit]
Description=QuickPrint 24/7 Cloud Queue
After=network.target

[Service]
User=$USER
WorkingDirectory=$APP_DIR
Environment="PATH=$APP_DIR/venv/bin"
ExecStart=$APP_DIR/venv/bin/gunicorn app:app --workers 2 --threads 8 --worker-class gthread --max-requests 500 --max-requests-jitter 50 --timeout 120 --bind 127.0.0.1:8000
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable quickprint
sudo systemctl restart quickprint

# Nginx reverse proxy for custom domain
sudo tee /etc/nginx/sites-available/quickprint >/dev/null <<EOF
server {
    listen 80;
    server_name $DOMAIN;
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

echo "=== Setup Complete! ==="
echo "1) Point DNS A-record of $DOMAIN to this Oracle VM's Public IP."
echo "2) After DNS propagates, enable free HTTPS SSL with:"
echo "   sudo certbot --nginx -d $DOMAIN"
