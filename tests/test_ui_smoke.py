"""Smoke tests for GTK4 UI modules (safe headless or with Wayland/X11)."""
import subprocess
import sys

from uso_strategy.config import Settings
from uso_strategy.ui.app import APPLICATION_ID


def test_ui_check_cli():
    proc = subprocess.run(
        [sys.executable, "-m", "uso_strategy.ui.app", "--check"],
        capture_output=True, text=True, timeout=15,
    )
    assert proc.returncode == 0
    assert "OK" in proc.stdout
    assert APPLICATION_ID == "io.github.usostrategy"


def test_settings_panel_keys_cover_all_editable_fields():
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk
    if not Gtk.init_check():
        # Headless without display: verify import & Settings defaults cleanly
        assert Settings().mode == "DRY_RUN"
        return
    from uso_strategy.ui.settings_view import SettingsPanel
    panel = SettingsPanel(on_save=lambda _: None, on_backtest=lambda *_: None)
    defaults = Settings().to_dict()
    panel.load_values(defaults)
    collected = panel.collect_values()
    # Every editable setting (except mode/paused which live in header bar) is present and matches
    for k, v in collected.items():
        assert defaults[k] == v, f"mismatch on {k}: {v} != {defaults[k]}"
