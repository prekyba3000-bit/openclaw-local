#!/usr/bin/env bash
# setup-carlos-node.sh — Run on the Thinkpad (10.42.0.235) as root
#
# Sets up:
#   1. Persistent SSH reverse tunnel from Thinkpad → julio (10.42.0.1)
#      forwarding local port 18790 → julio's 127.0.0.1:18789 (gateway)
#   2. OpenClaw node host service connecting through the tunnel
#
# Prerequisites:
#   - SSH key-based auth from root@thinkpad → julio@10.42.0.1
#   - OpenClaw CLI installed on the Thinkpad (npm install -g openclaw@latest)
#
# Usage:
#   ssh root@10.42.0.235
#   bash setup-carlos-node.sh

set -euo pipefail

GATEWAY_HOST="10.42.0.1"
GATEWAY_USER="julio"
GATEWAY_PORT="18789"
LOCAL_TUNNEL_PORT="18790"
NODE_DISPLAY_NAME="thinkpad"
GATEWAY_TOKEN="604c532266672df660a33da728b688edb635a0e330333bf2"

echo "=== Carlos Node Host Setup ==="
echo ""

# --- Step 1: Verify SSH connectivity ---
echo "[1/5] Verifying SSH connectivity to ${GATEWAY_USER}@${GATEWAY_HOST}..."
if ! ssh -o BatchMode=yes -o ConnectTimeout=5 "${GATEWAY_USER}@${GATEWAY_HOST}" "echo ok" >/dev/null 2>&1; then
    echo "ERROR: Cannot SSH to ${GATEWAY_USER}@${GATEWAY_HOST} without a password."
    echo ""
    echo "Fix: Copy the Thinkpad's SSH key to julio's machine:"
    echo "  ssh-keygen -t ed25519 -N '' -f ~/.ssh/id_ed25519  # if no key exists"
    echo "  ssh-copy-id ${GATEWAY_USER}@${GATEWAY_HOST}"
    exit 1
fi
echo "  SSH connectivity OK."

# --- Step 2: Create SSH tunnel systemd service ---
echo "[2/5] Creating SSH tunnel service..."

cat > /etc/systemd/system/openclaw-tunnel.service <<EOF
[Unit]
Description=SSH tunnel to OpenClaw gateway on ${GATEWAY_HOST}
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/ssh -N -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes -L ${LOCAL_TUNNEL_PORT}:127.0.0.1:${GATEWAY_PORT} ${GATEWAY_USER}@${GATEWAY_HOST}
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable openclaw-tunnel.service
systemctl restart openclaw-tunnel.service
sleep 2

if systemctl is-active --quiet openclaw-tunnel.service; then
    echo "  SSH tunnel service running (localhost:${LOCAL_TUNNEL_PORT} → ${GATEWAY_HOST}:${GATEWAY_PORT})."
else
    echo "  WARNING: SSH tunnel service failed to start. Check: journalctl -u openclaw-tunnel.service"
fi

# --- Step 3: Create node host systemd service ---
echo "[3/5] Creating OpenClaw node host service..."

cat > /etc/systemd/system/openclaw-node.service <<EOF
[Unit]
Description=OpenClaw node host (Carlos / Thinkpad)
After=openclaw-tunnel.service
Requires=openclaw-tunnel.service

[Service]
Type=simple
Environment=OPENCLAW_GATEWAY_TOKEN=${GATEWAY_TOKEN}
ExecStartPre=/bin/sleep 3
ExecStart=/usr/bin/openclaw node run --host 127.0.0.1 --port ${LOCAL_TUNNEL_PORT} --display-name "${NODE_DISPLAY_NAME}"
Restart=always
RestartSec=15

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable openclaw-node.service
systemctl restart openclaw-node.service
sleep 5

if systemctl is-active --quiet openclaw-node.service; then
    echo "  Node host service running."
else
    echo "  WARNING: Node host service may still be starting. Check: journalctl -u openclaw-node.service -f"
fi

# --- Step 4: Instructions for gateway side ---
echo ""
echo "[4/5] === ACTION REQUIRED ON JULIO'S MACHINE (10.42.0.1) ==="
echo ""
echo "  The Thinkpad node host is connecting. On julio's machine, approve the pairing:"
echo ""
echo "    openclaw devices list"
echo "    openclaw devices approve <requestId>"
echo "    openclaw nodes status"
echo ""

# --- Step 5: Verify ---
echo "[5/5] Setup complete. Service status:"
echo ""
systemctl status openclaw-tunnel.service --no-pager -l 2>/dev/null | head -5 || true
echo ""
systemctl status openclaw-node.service --no-pager -l 2>/dev/null | head -5 || true
echo ""
echo "=== Done ==="
echo "After approving the pairing on julio's machine, test with:"
echo "  openclaw tui"
echo "  /agent carlos"
echo "  Run: uname -a"
