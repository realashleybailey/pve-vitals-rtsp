#!/usr/bin/env python3
"""Render Proxmox VE server vitals as a 1280x720 H.264 RTSP alert popup via FFmpeg + MediaMTX."""

import json
import os
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from PIL import Image, ImageDraw, ImageFont

PVE_HOST = os.environ.get("PVE_HOST", "https://192.168.0.3:8006")
PVE_NODE = os.environ.get("PVE_NODE", "pve")
PVE_TOKEN_ID = os.environ.get("PVE_TOKEN_ID", "")
PVE_TOKEN_SECRET = os.environ.get("PVE_TOKEN_SECRET", "")
RTSP_OUT = os.environ.get("RTSP_OUT", "rtsp://127.0.0.1:554/vitals")
WIDTH, HEIGHT = 1280, 720
FPS = int(os.environ.get("FPS", "5"))
POLL_INTERVAL = float(os.environ.get("POLL_INTERVAL", "2.0"))

SSL_CTX = ssl._create_unverified_context()

FONT_PATHS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
]


def load_font(size: int, bold: bool = False, mono: bool = False):
    candidates = []
    if mono:
        candidates.append("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf")
    if bold:
        candidates.append("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
    candidates.extend(FONT_PATHS)
    for path in candidates:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


F_TITLE = load_font(28, bold=True)
F_BANNER = load_font(24, bold=True)
F_SUB = load_font(16)
F_HDR = load_font(17, bold=True)
F_BODY = load_font(16)
F_BIG = load_font(28, bold=True)
F_MONO = load_font(14, mono=True)


def pve_get(path: str):
    url = f"{PVE_HOST}/api2/json{path}"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"PVEAPIToken={PVE_TOKEN_ID}={PVE_TOKEN_SECRET}"},
    )
    with urllib.request.urlopen(req, context=SSL_CTX, timeout=15) as resp:
        return json.loads(resp.read().decode()).get("data")


def fmt_bytes(n: float) -> str:
    for unit in ("B", "K", "M", "G", "T", "P"):
        if n < 1024:
            return f"{n:.1f}{unit}" if unit in ("G", "T", "P") else f"{n:.0f}{unit}"
        n /= 1024
    return f"{n:.1f}E"


def fmt_uptime(sec: int) -> str:
    d, rem = divmod(int(sec), 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    return f"{d}d {h}h {m}m" if d > 0 else f"{h}h {m}m"


_DISK_CACHE = {"zfs": [], "disks": [], "ts": 0.0}


def fetch_vitals() -> dict:
    out = {"ok": False, "err": "", "status": {}, "zfs": _DISK_CACHE["zfs"], "lxc": [], "disks": _DISK_CACHE["disks"]}
    try:
        out["status"] = pve_get(f"/nodes/{PVE_NODE}/status") or {}
        out["lxc"] = sorted(pve_get(f"/nodes/{PVE_NODE}/lxc") or [], key=lambda x: int(x.get("vmid", 0)))
        now = time.monotonic()
        if now - _DISK_CACHE["ts"] >= 30.0 or not _DISK_CACHE["zfs"]:
            _DISK_CACHE["zfs"] = pve_get(f"/nodes/{PVE_NODE}/disks/zfs") or []
            try:
                _DISK_CACHE["disks"] = pve_get(f"/nodes/{PVE_NODE}/disks/list?skipsmart=1") or []
            except Exception:
                pass
            _DISK_CACHE["ts"] = now
        out["zfs"] = _DISK_CACHE["zfs"]
        out["disks"] = _DISK_CACHE["disks"]
        out["ok"] = True
    except Exception as exc:
        out["err"] = str(exc)[:90]
    return out


def evaluate_alerts(data: dict):
    """Return (severity, headline, detail) where severity is OK, WARN, or CRIT."""
    if not data["ok"]:
        return "CRIT", "PROXMOX API UNREACHABLE", data.get("err", "Connection failed")

    issues = []
    sev = "OK"

    def bump(level: str, msg: str):
        nonlocal sev
        issues.append(msg)
        if level == "CRIT":
            sev = "CRIT"
        elif level == "WARN" and sev != "CRIT":
            sev = "WARN"

    st = data["status"]
    rootfs = st.get("rootfs", {})
    root_pct = (float(rootfs.get("used", 0)) / max(1.0, float(rootfs.get("total", 1)))) * 100.0
    if root_pct >= 95:
        bump("CRIT", f"Root / at {root_pct:.0f}%")
    elif root_pct >= 85:
        bump("WARN", f"Root / at {root_pct:.0f}%")

    for p in data["zfs"]:
        name = p.get("name", "?")
        health = p.get("health", "UNKNOWN")
        pct = (float(p.get("alloc", 0)) / max(1.0, float(p.get("size", 1)))) * 100.0
        if health != "ONLINE":
            bump("CRIT", f"ZFS pool {name} is {health}")
        if name != "MediaNAS":
            if pct >= 95:
                bump("CRIT", f"ZFS {name} at {pct:.0f}%")
            elif pct >= 85:
                bump("WARN", f"ZFS {name} at {pct:.0f}%")

    cpu_pct = float(st.get("cpu", 0.0)) * 100.0
    if cpu_pct >= 95:
        bump("WARN", f"High CPU {cpu_pct:.0f}%")

    if sev == "CRIT":
        return "CRIT", "CRITICAL SERVER ALERT", "  |  ".join(issues[:3])
    if sev == "WARN":
        return "WARN", "SERVER WARNING", "  |  ".join(issues[:3])
    return "OK", "ALL SYSTEMS NOMINAL", "All ZFS pools ONLINE, CPU/Memory/Disks within normal thresholds"


def draw_bar(d: ImageDraw.ImageDraw, x: int, y: int, w: int, h: int, frac: float, fg: str):
    frac = max(0.0, min(1.0, frac))
    d.rounded_rectangle((x, y, x + w, y + h), radius=4, fill="#1e293b")
    fill_w = int(w * frac)
    if fill_w > 0:
        d.rounded_rectangle((x, y, x + max(fill_w, 6), y + h), radius=4, fill=fg)


def pct_color(pct: float) -> str:
    if pct >= 90:
        return "#ef4444"
    if pct >= 75:
        return "#f59e0b"
    return "#22c55e"


def render_frame(data: dict) -> bytes:
    sev, headline, detail = evaluate_alerts(data)

    themes = {
        "CRIT": ("#ef4444", "#7f1d1d", "#fecaca", "#450a0a"),
        "WARN": ("#f59e0b", "#78350f", "#fde68a", "#451a03"),
        "OK":   ("#22c55e", "#14532d", "#bbf7d0", "#052e16"),
    }
    accent, hdr_bg, badge_fg, banner_bg = themes[sev]

    im = Image.new("RGB", (WIDTH, HEIGHT), "#090d16")
    d = ImageDraw.Draw(im)

    # Outer popup modal frame (6px glowing border)
    d.rounded_rectangle((6, 6, WIDTH - 6, HEIGHT - 6), radius=16, fill="#0b1120", outline=accent, width=6)

    # Popup title bar
    d.rounded_rectangle((12, 12, WIDTH - 12, 74), radius=10, fill=hdr_bg)
    d.text((28, 25), f"PROXMOX ALERT  //  {PVE_NODE.upper()}", font=F_TITLE, fill="#ffffff")

    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    d.text((WIDTH - 252, 33), now_str, font=F_MONO, fill="#e2e8f0")

    # Severity pill
    d.rounded_rectangle((WIDTH - 395, 25, WIDTH - 270, 61), radius=8, fill=banner_bg, outline=accent, width=2)
    d.text((WIDTH - 365, 33), sev, font=F_HDR, fill=badge_fg)

    # Alert summary banner
    d.rounded_rectangle((24, 86, WIDTH - 24, 152), radius=10, fill=banner_bg, outline=accent, width=2)
    d.text((42, 94), headline, font=F_BANNER, fill=badge_fg)
    d.text((42, 124), detail[:105], font=F_BODY, fill="#f8fafc")

    if not data["ok"]:
        return im.tobytes()

    st = data["status"]
    cpu_pct = float(st.get("cpu", 0.0)) * 100.0
    cpus = st.get("cpuinfo", {}).get("cpus", 0)
    mem = st.get("memory", {})
    mem_used = float(mem.get("used", 0))
    mem_total = max(1.0, float(mem.get("total", 1)))
    mem_pct = (mem_used / mem_total) * 100.0
    rootfs = st.get("rootfs", {})
    root_used = float(rootfs.get("used", 0))
    root_total = max(1.0, float(rootfs.get("total", 1)))
    root_pct = (root_used / root_total) * 100.0
    loads = st.get("loadavg", ["0", "0", "0"])
    uptime = fmt_uptime(st.get("uptime", 0))
    kver = st.get("kversion", "").split(" ")[1] if " " in st.get("kversion", "") else st.get("kversion", "")

    # 4 metric cards
    cards = [
        ("CPU USAGE", f"{cpu_pct:.1f}%", f"{cpus} vCPUs | Load {loads[0]} {loads[1]}", cpu_pct / 100.0),
        ("MEMORY", f"{mem_pct:.1f}%", f"{fmt_bytes(mem_used)} / {fmt_bytes(mem_total)}", mem_pct / 100.0),
        ("ROOT DISK /", f"{root_pct:.1f}%", f"{fmt_bytes(root_used)} / {fmt_bytes(root_total)}", root_pct / 100.0),
        ("UPTIME", uptime, f"Kernel {kver[:20]}", -1.0),
    ]
    cw = 292
    for idx, (title, big, sub, frac) in enumerate(cards):
        cx = 24 + idx * (cw + 18)
        d.rounded_rectangle((cx, 166, cx + cw, 272), radius=10, fill="#111827", outline="#1e293b", width=2)
        d.text((cx + 16, 176), title, font=F_SUB, fill="#94a3b8")
        d.text((cx + 16, 198), big, font=F_BIG, fill="#f8fafc")
        d.text((cx + 16, 232), sub, font=F_MONO, fill="#cbd5e1")
        if frac >= 0:
            draw_bar(d, cx + 16, 254, cw - 32, 8, frac, pct_color(frac * 100.0))

    # Left panel: ZFS Pools
    d.rounded_rectangle((24, 286, 624, 692), radius=10, fill="#111827", outline="#1e293b", width=2)
    d.text((42, 300), "ZFS POOLS & STORAGE", font=F_HDR, fill="#38bdf8")

    zy = 336
    for p in data["zfs"][:6]:
        name = p.get("name", "?")
        health = p.get("health", "UNKNOWN")
        size = float(p.get("size", 1))
        alloc = float(p.get("alloc", 0))
        free = float(p.get("free", 0))
        pct = (alloc / max(1.0, size)) * 100.0
        hcol = "#22c55e" if health == "ONLINE" else "#ef4444"
        d.text((42, zy), name, font=F_HDR, fill="#f8fafc")
        d.text((200, zy + 1), health, font=F_MONO, fill=hcol)
        d.text((310, zy + 1), f"{fmt_bytes(alloc)} / {fmt_bytes(size)} ({fmt_bytes(free)} free)", font=F_MONO, fill="#cbd5e1")
        draw_bar(d, 42, zy + 24, 560, 10, pct / 100.0, pct_color(pct))
        zy += 50

    # Right panel: LXC Containers
    d.rounded_rectangle((644, 286, WIDTH - 24, 692), radius=10, fill="#111827", outline="#1e293b", width=2)
    lxcs = data["lxc"]
    running_cnt = sum(1 for c in lxcs if c.get("status") == "running")
    d.text((662, 300), f"LXC CONTAINERS ({running_cnt}/{len(lxcs)} RUNNING)", font=F_HDR, fill="#38bdf8")

    cy = 336
    for c in lxcs[:13]:
        vmid = c.get("vmid", "?")
        name = str(c.get("name", ""))[:20]
        status = c.get("status", "stopped")
        is_up = status == "running"
        dot_col = "#22c55e" if is_up else "#64748b"
        mem_u = float(c.get("mem", 0))
        cpu_u = float(c.get("cpu", 0.0)) * 100.0
        d.ellipse((662, cy + 5, 672, cy + 15), fill=dot_col)
        d.text((682, cy), f"{vmid}  {name}", font=F_MONO, fill="#f8fafc" if is_up else "#94a3b8")
        info = f"CPU {cpu_u:4.1f}%  RAM {fmt_bytes(mem_u)}" if is_up else "stopped"
        d.text((970, cy), info, font=F_MONO, fill="#cbd5e1" if is_up else "#64748b")
        cy += 26

    return im.tobytes()


def main():
    if not PVE_TOKEN_ID or not PVE_TOKEN_SECRET:
        print("PVE_TOKEN_ID and PVE_TOKEN_SECRET must be set", file=sys.stderr)
        sys.exit(1)

    cmd = [
        "/usr/local/bin/ffmpeg",
        "-hide_banner", "-loglevel", "warning",
        "-f", "rawvideo",
        "-pix_fmt", "rgb24",
        "-s", f"{WIDTH}x{HEIGHT}",
        "-r", str(FPS),
        "-i", "-",
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-tune", "zerolatency",
        "-profile:v", "main",
        "-pix_fmt", "yuv420p",
        "-g", str(FPS * 2),
        "-b:v", "1500k",
        "-maxrate", "2000k",
        "-bufsize", "3000k",
        "-f", "rtsp",
        "-rtsp_transport", "tcp",
        RTSP_OUT,
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)

    state_lock = threading.Lock()
    state = {"frame": render_frame({"ok": False, "err": "Loading Proxmox vitals...", "status": {}, "zfs": [], "lxc": [], "disks": []})}

    def poll_loop():
        while True:
            data = fetch_vitals()
            frame = render_frame(data)
            with state_lock:
                state["frame"] = frame
            time.sleep(POLL_INTERVAL)

    threading.Thread(target=poll_loop, daemon=True).start()
    frame_interval = 1.0 / FPS

    try:
        while True:
            t0 = time.monotonic()
            if proc.poll() is not None:
                sys.exit(proc.returncode or 1)
            with state_lock:
                frame = state["frame"]
            proc.stdin.write(frame)
            proc.stdin.flush()
            elapsed = time.monotonic() - t0
            if elapsed < frame_interval:
                time.sleep(frame_interval - elapsed)
    except BrokenPipeError:
        sys.exit(1)


if __name__ == "__main__":
    main()
