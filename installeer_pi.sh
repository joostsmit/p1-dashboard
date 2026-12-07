#!/bin/bash
# Installeert het P1 dashboard op een Raspberry Pi als dienst:
# start automatisch na een herstart en herstart zichzelf bij een fout.
# Gebruik:  bash installeer_pi.sh
set -e
MAP="$(cd "$(dirname "$0")" && pwd)"

# Juiste tijdzone is nodig voor "gisteren" en "deze maand"
if [ "$(timedatectl show -p Timezone --value 2>/dev/null)" != "Europe/Amsterdam" ]; then
  echo "Tijdzone instellen op Europe/Amsterdam..."
  sudo timedatectl set-timezone Europe/Amsterdam
fi

sudo tee /etc/systemd/system/p1-dashboard.service >/dev/null <<EOF
[Unit]
Description=P1 Energie Dashboard
After=network-online.target
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$MAP
ExecStart=/usr/bin/python3 $MAP/p1_dashboard.py
Restart=always
RestartSec=10
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable p1-dashboard
sudo systemctl restart p1-dashboard
sleep 3
sudo systemctl --no-pager status p1-dashboard | head -n 5
echo
echo "Klaar! Open op je computer: http://$(hostname).local:8080"
