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
cat > "$HOME/.local/bin/uso-weekly" <<EOF
#!/usr/bin/env bash
exec "$PROJECT_DIR/run.sh" "\$@"
EOF
chmod +x "$HOME/.local/bin/uso-weekly"

cat > "$HOME/.local/bin/uso-weekly-daemon" <<EOF
#!/usr/bin/env bash
exec "$PROJECT_DIR/run.sh" daemon "\$@"
EOF
chmod +x "$HOME/.local/bin/uso-weekly-daemon"

# Install desktop launcher (app menu + Desktop)
mkdir -p "$HOME/.local/share/applications"
cat > "$HOME/.local/share/applications/io.github.usoweekly.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=USO Weekly
Comment=USO 周度规则期权自动交易系统
Exec=bash -c 'systemctl --user is-active --quiet uso-weekly-daemon.service || systemctl --user start uso-weekly-daemon.service; exec "$HOME/.local/bin/uso-weekly"'
Icon=utilities-system-monitor
Terminal=false
Categories=Finance;Utility;
StartupNotify=true
StartupWMClass=io.github.usoweekly
EOF
if [[ -d "$HOME/Desktop" ]]; then
    cp "$HOME/.local/share/applications/io.github.usoweekly.desktop" "$HOME/Desktop/USO-Weekly.desktop"
    chmod +x "$HOME/Desktop/USO-Weekly.desktop"
    command -v gio >/dev/null 2>&1 && gio set "$HOME/Desktop/USO-Weekly.desktop" metadata::trusted true 2>/dev/null || true
fi

# Install systemd --user daemon unit
mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/uso-weekly-daemon.service" <<EOF
[Unit]
Description=USO Weekly Options Auto-Trading Daemon
After=network-online.target

[Service]
Type=simple
WorkingDirectory=$PROJECT_DIR
ExecStart=$PROJECT_DIR/.venv/bin/python -m uso_weekly.daemon
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now uso-weekly-daemon.service

# Register dedicated schwab-gateway client token if not yet present
USO_GW_CFG="$HOME/.config/uso-weekly/gateway.json"
if [[ ! -f "$USO_GW_CFG" && -x "$PROJECT_DIR/../schwab-gateway/run.sh" ]]; then
    mkdir -p "$HOME/.config/uso-weekly"
    chmod 700 "$HOME/.config/uso-weekly"
    # Use existing schwab-gateway clients add if available; otherwise fallback handled automatically
    TOKEN_LINE="$(cd "$PROJECT_DIR/../schwab-gateway" && ./run.sh clients add uso-weekly 2>/dev/null || true)"
    TOKEN="$(printf '%s\n' "$TOKEN_LINE" | grep -Eo '[0-9a-f]{32,}' | head -n 1 || true)"
    if [[ -n "$TOKEN" ]]; then
        printf '{"backend":"gateway","url":"http://127.0.0.1:8791","token":"%s"}\n' "$TOKEN" > "$USO_GW_CFG"
        chmod 600 "$USO_GW_CFG"
        systemctl --user restart uso-weekly-daemon.service
    fi
fi

./run.sh --check
printf '\n安装完成：\n  后台服务：systemctl --user status uso-weekly-daemon.service\n  启动桌面 UI：uso-weekly（或在应用菜单搜索 USO Weekly）\n'
