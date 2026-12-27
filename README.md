# Proxmox Vitals RTSP (`pve-vitals-rtsp`)

Lightweight Linux container service that polls the **Proxmox VE API**, renders a `1280x720` dark-mode server vitals dashboard (CPU, RAM, root disk, uptime, ZFS pools, physical disk SMART status, and LXC container statuses), and publishes it as a live **H.264 RTSP stream** (`rtsp://<ip>:554/vitals`) for hardware decoders like the **Hikvision DS-6904UDI(B)**.

## Architecture

1. `src/vitals_rtsp.py` polls Proxmox VE's read-only REST API every 2 seconds and renders a `1280x720` frame using Pillow.
2. Raw RGB frames are piped at 2 fps into `ffmpeg` (`libx264` Main profile, `yuv420p`) and pushed via TCP to **MediaMTX** listening on port `554`.

## Proxmox Read-Only API Token Setup

Run on your Proxmox host:

```bash
pveum user add vitals@pve --comment "Read-only vitals dashboard"
pveum aclmod / -user vitals@pve -role PVEAuditor
pveum user token add vitals@pve ro --privsep 0
```

## Container Installation

Inside a Debian 13 LXC container:

```bash
apt-get update && apt-get install -y python3 python3-pil fonts-dejavu-core curl xz-utils
# Install static ffmpeg + mediamtx (port 554)
mkdir -p /opt/pve-vitals-rtsp /etc/pve-vitals
cp src/vitals_rtsp.py /opt/pve-vitals-rtsp/vitals_rtsp.py
cp config.env.example /etc/pve-vitals/config.env
# Edit /etc/pve-vitals/config.env with your PVE_TOKEN_SECRET

cp systemd/mediamtx.service systemd/pve-vitals-rtsp.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now mediamtx.service pve-vitals-rtsp.service
```

## RTSP Output

- **Stream URL**: `rtsp://<container-ip>:554/vitals`
- **Codec**: `H.264` (`Main`, `1280x720`, `2 fps`, `yuv420p`)
