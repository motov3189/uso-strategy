"""GTK4 desktop application entry point for USO Strategy."""
from __future__ import annotations

import argparse
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gtk

from .client import DaemonClient
from .window import CSS, MainWindow

APPLICATION_ID = "io.github.usostrategy"


class UsoStrategyApp(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APPLICATION_ID)
        self.window: MainWindow | None = None

    def do_activate(self) -> None:
        if self.window is not None:
            self.window.present()
            return
        display = Gdk.Display.get_default()
        if display is not None:
            provider = Gtk.CssProvider()
            provider.load_from_data(CSS)
            Gtk.StyleContext.add_provider_for_display(
                display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )
        self.window = MainWindow(self, client=DaemonClient())
        self.window.present()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="USO Strategy GTK4 desktop UI")
    parser.add_argument("--check", action="store_true", help="Verify GTK4/Cairo imports and exit")
    args, remaining = parser.parse_known_args(argv)
    if args.check:
        import cairo  # noqa: F401
        print("USO Strategy GTK4 UI check OK")
        return 0
    app = UsoStrategyApp()
    return app.run([sys.argv[0], *remaining])


if __name__ == "__main__":
    raise SystemExit(main())
