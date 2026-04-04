#!/usr/bin/env bash
# healthcheck.sh — Daily health check for OpenClaw stack
#
# Checks:
#   1. Proxy service (openclaw-proxy.service) is running and responds
#   2. Gateway is running and healthy
#   3. Carlos SSH tunnel is up (openclaw-tunnel.service on Thinkpad)
#   4. Carlos node host is connected (openclaw-node.service on Thinkpad)
#   5. Model endpoint is reachable via the proxy
#   6. Disk and memory usage warnings
#
# Output: structured log to stdout and optional log file
# Exit codes: 0 = all healthy, 1 = one or more checks failed
#
# Usage:
#   bash healthcheck.sh              # run interactively
#   bash healthcheck.sh --quiet      # suppress OK lines, only show failures
#   bash healthcheck.sh --log        # append to /tmp/openclaw/healthcheck.log
#
# Intended to run via cron or systemd timer daily.

set -uo pipefail

PROXY_URL="http://127.0.0.1:5001/health"
GATEWAY_HOST="127.0.0.1"
GATEWAY_PORT="18789"
THINKPAD_HOST="10.42.0.235"
THINKPAD_USER="root"
LOG_FILE="/tmp/openclaw/healthcheck.log"

QUIET=false
LOG=false
FAILURES=0
TIMESTAMP=$(date '+%Y-%m-%d %H:%M:%S %Z')

for arg in "$@"; do
    case "$arg" in
        --quiet) QUIET=true ;;
        --log)   LOG=true ;;
    esac
done

mkdir -p /tmp/openclaw

out() {
    local level="$1" msg="$2"
    local line="[$TIMESTAMP] [$level] $msg"
    if [[ "$level" == "FAIL" ]]; then
        echo -e "\033[31m$line\033[0m"
    elif [[ "$level" == "WARN" ]]; then
        echo -e "\033[33m$line\033[0m"
    elif [[ "$QUIET" == false ]]; then
        echo -e "\033[32m$line\033[0m"
    fi
    if [[ "$LOG" == true ]]; then
        echo "$line" >> "$LOG_FILE"
    fi
}

fail() {
    out "FAIL" "$1"
    FAILURES=$((FAILURES + 1))
}

# --- Header ---
out "INFO" "=== OpenClaw Daily Health Check ==="

# --- 1. Proxy service ---
if systemctl --user is-active --quiet openclaw-proxy.service 2>/dev/null; then
    out " OK " "Proxy service: running"
else
    fail "Proxy service: not running (systemctl --user start openclaw-proxy.service)"
fi

# Proxy HTTP health
proxy_resp=$(curl -sf --connect-timeout 5 "$PROXY_URL" 2>/dev/null)
if [[ $? -eq 0 ]] && echo "$proxy_resp" | grep -q '"ok"'; then
    out " OK " "Proxy HTTP: healthy"
else
    fail "Proxy HTTP: not responding at $PROXY_URL"
fi

# --- 2. Gateway ---
gw_health=$(curl -sf --connect-timeout 5 "http://${GATEWAY_HOST}:${GATEWAY_PORT}/__openclaw__/health" 2>/dev/null)
if [[ $? -eq 0 ]]; then
    out " OK " "Gateway: healthy"
else
    # Try alternate health endpoint
    gw_alt=$(curl -sf --connect-timeout 5 "http://${GATEWAY_HOST}:${GATEWAY_PORT}/health" 2>/dev/null)
    if [[ $? -eq 0 ]]; then
        out " OK " "Gateway: healthy (alt endpoint)"
    else
        fail "Gateway: not responding on port $GATEWAY_PORT"
    fi
fi

# Gateway process check — OpenClaw gateway may run under node with various names
if pgrep -f "openclaw" >/dev/null 2>&1 || ss -tlnp 2>/dev/null | grep -q ":${GATEWAY_PORT}"; then
    out " OK " "Gateway process: running"
else
    fail "Gateway process: not found (openclaw gateway --force)"
fi

# --- 3. Carlos SSH tunnel (on Thinkpad) ---
tunnel_ok=false
if ssh -o BatchMode=yes -o ConnectTimeout=5 "${THINKPAD_USER}@${THINKPAD_HOST}" \
    "systemctl is-active --quiet openclaw-tunnel.service" 2>/dev/null; then
    out " OK " "Carlos SSH tunnel: running on Thinkpad"
    tunnel_ok=true
else
    fail "Carlos SSH tunnel: not running on Thinkpad (ssh ${THINKPAD_USER}@${THINKPAD_HOST} systemctl restart openclaw-tunnel.service)"
fi

# --- 4. Carlos node host (on Thinkpad) ---
if ssh -o BatchMode=yes -o ConnectTimeout=5 "${THINKPAD_USER}@${THINKPAD_HOST}" \
    "systemctl is-active --quiet openclaw-node.service" 2>/dev/null; then
    out " OK " "Carlos node host: running on Thinkpad"
else
    fail "Carlos node host: not running on Thinkpad (ssh ${THINKPAD_USER}@${THINKPAD_HOST} systemctl restart openclaw-node.service)"
fi

# Node connectivity from gateway side
node_status=$(openclaw nodes status --json 2>/dev/null)
if [[ $? -eq 0 ]] && echo "$node_status" | grep -qi "connected"; then
    out " OK " "Carlos node: connected to gateway"
else
    if [[ "$tunnel_ok" == true ]]; then
        out "WARN" "Carlos node: not showing as connected (may need re-pairing)"
    else
        fail "Carlos node: not connected (tunnel is also down)"
    fi
fi

# --- 5. Model endpoint reachability ---
model_resp=$(curl -sf --connect-timeout 10 -X POST "http://127.0.0.1:5001/v1/chat/completions" \
    -H "Content-Type: application/json" \
    -H "Authorization: Bearer $(grep -o '"apiKey"[[:space:]]*:[[:space:]]*"[^"]*"' ~/openclaw/openclaw.json 2>/dev/null | head -1 | sed 's/.*"apiKey"[[:space:]]*:[[:space:]]*"\([^"]*\)"/\1/')" \
    -d '{
        "model": "huihui-ai/Qwen2.5-Coder-32B-Instruct-abliterated",
        "messages": [{"role": "user", "content": "Reply with exactly: HEALTH_OK"}],
        "max_tokens": 10,
        "stream": false
    }' 2>/dev/null)
if [[ $? -eq 0 ]] && echo "$model_resp" | grep -q '"choices"'; then
    out " OK " "Model endpoint: reachable via proxy"
else
    fail "Model endpoint: not reachable (check Featherless API key and connectivity)"
fi

# --- 6. System resources ---
# Memory
mem_total=$(awk '/MemTotal/ {print $2}' /proc/meminfo)
mem_avail=$(awk '/MemAvailable/ {print $2}' /proc/meminfo)
if [[ -n "$mem_total" && -n "$mem_avail" ]]; then
    mem_pct=$(( (mem_total - mem_avail) * 100 / mem_total ))
    if [[ $mem_pct -gt 90 ]]; then
        fail "Memory: ${mem_pct}% used (critical)"
    elif [[ $mem_pct -gt 80 ]]; then
        out "WARN" "Memory: ${mem_pct}% used (high)"
    else
        out " OK " "Memory: ${mem_pct}% used"
    fi
fi

# Disk
disk_pct=$(df -h / 2>/dev/null | awk 'NR==2 {gsub(/%/,""); print $5}')
if [[ -n "$disk_pct" ]]; then
    if [[ $disk_pct -gt 90 ]]; then
        fail "Disk: ${disk_pct}% used (critical)"
    elif [[ $disk_pct -gt 80 ]]; then
        out "WARN" "Disk: ${disk_pct}% used (high)"
    else
        out " OK " "Disk: ${disk_pct}% used"
    fi
fi

# Log file size check
log_today="/tmp/openclaw/openclaw-$(date +%Y-%m-%d).log"
if [[ -f "$log_today" ]]; then
    log_size=$(du -sh "$log_today" 2>/dev/null | cut -f1)
    out " OK " "Today's gateway log: $log_size ($log_today)"
fi

# --- Summary ---
echo ""
if [[ $FAILURES -eq 0 ]]; then
    out "INFO" "=== All checks passed ==="
    exit 0
else
    out "INFO" "=== $FAILURES check(s) FAILED ==="
    exit 1
fi
