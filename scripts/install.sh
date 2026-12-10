#!/usr/bin/env bash
set -euo pipefail
PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"

python3 - <<'PY'
import gi, cairo  # noqa: F401
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk  # noqa: F401
PY

if [[ ! -x "$PROJECT_DIR/.venv/bin/python" ]]; then
    python3 -m venv --system-site-packages .venv
fi
SDK_DIR="${SCHWAB_CLIENT_DIR:-$PROJECT_DIR/../schwab-client}"
.venv/bin/python -m pip install -q -e "$SDK_DIR" -e ".[dev]"

# Install CLI wrappers in ~/.local/bin
mkdir -p "$HOME/.local/bin"
cat > "$HOME/.local/bin/uso-strategy" <<EOF
#!/usr/bin/env bash
exec "$PROJECT_DIR/run.sh" "\$@"
EOF
chmod +x "$HOME/.local/bin/uso-strategy"

cat > "$HOME/.local/bin/uso-strategy-daemon" <<EOF
#!/usr/bin/env bash
exec "$PROJECT_DIR/run.sh" daemon "\$@"
EOF
chmod +x "$HOME/.local/bin/uso-strategy-daemon"

# Install desktop launcher (app menu + Desktop)
mkdir -p "$HOME/.local/share/applications"
cat > "$HOME/.local/share/applications/io.github.usostrategy.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=USO Strategy
Comment=USO 周度规则期权自动交易系统
Exec=bash -c 'systemctl --user is-active --quiet uso-strategy-daemon.service || systemctl --user start uso-strategy-daemon.service; exec "$HOME/.local/bin/uso-strategy"'
Icon=utilities-system-monitor
Terminal=false
Categories=Finance;Utility;
StartupNotify=true
StartupWMClass=io.github.usostrategy
EOF
if [[ -d "$HOME/Desktop" ]]; then
    cp "$HOME/.local/share/applications/io.github.usostrategy.desktop" "$HOME/Desktop/USO-Strategy.desktop"
    chmod +x "$HOME/Desktop/USO-Strategy.desktop"
    command -v gio >/dev/null 2>&1 && gio set "$HOME/Desktop/USO-Strategy.desktop" metadata::trusted true 2>/dev/null || true
fi

# Install systemd --user daemon unit
mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/uso-strategy-daemon.service" <<EOF
[Unit]
Description=USO Strategy Options Auto-Trading Daemon
After=network-online.target

[Service]
Type=simple
WorkingDirectory=$PROJECT_DIR
ExecStart=$PROJECT_DIR/.venv/bin/python -m uso_strategy.daemon
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now uso-strategy-daemon.service

# Register dedicated schwab-gateway client token if not yet present
USO_GW_CFG="$HOME/.config/uso-strategy/gateway.json"
if [[ ! -f "$USO_GW_CFG" && -x "$PROJECT_DIR/../schwab-gateway/run.sh" ]]; then
    mkdir -p "$HOME/.config/uso-strategy"
    chmod 700 "$HOME/.config/uso-strategy"
    # Use existing schwab-gateway clients add if available; otherwise fallback handled automatically
    TOKEN_LINE="$(cd "$PROJECT_DIR/../schwab-gateway" && ./run.sh clients add uso-strategy 2>/dev/null || true)"
    TOKEN="$(printf '%s\n' "$TOKEN_LINE" | grep -Eo '[A-Za-z0-9_-]{32,}' | tail -n 1 || true)"
    if [[ -n "$TOKEN" ]]; then
        printf '{"backend":"gateway","url":"http://127.0.0.1:8791","token":"%s"}\n' "$TOKEN" > "$USO_GW_CFG"
        chmod 600 "$USO_GW_CFG"
        systemctl --user restart uso-strategy-daemon.service
    fi
fi

./run.sh --check
printf '\n安装完成：\n  后台服务：systemctl --user status uso-strategy-daemon.service\n  启动桌面 UI：uso-strategy（或在应用菜单搜索 USO Strategy）\n'
