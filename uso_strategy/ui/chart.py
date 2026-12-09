"""Native Cairo equity curve widget for cumulative R visualization."""
from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk


class EquityCurveWidget(Gtk.DrawingArea):
    def __init__(self, *, height: int = 190):
        super().__init__()
        self.set_content_height(height)
        self.set_hexpand(True)
        self._points: list[tuple[str, float]] = []
        self._title: str = "累计收益曲线 (R)"
        self.set_draw_func(self._on_draw)

    def set_data(self, points: list[tuple[str, float]], title: str | None = None) -> None:
        self._points = list(points or [])
        if title is not None:
            self._title = title
        self.queue_draw()

    def _on_draw(self, _area, cr, width: int, height: int) -> None:
        cr.set_source_rgb(0.99, 0.99, 1.0)
        cr.rectangle(0, 0, width, height)
        cr.fill()

        cr.set_source_rgb(0.86, 0.88, 0.91)
        cr.set_line_width(1.0)
        cr.rectangle(0.5, 0.5, width - 1, height - 1)
        cr.stroke()

        pad_l, pad_r, pad_t, pad_b = 50, 18, 26, 26
        plot_w = max(20, width - pad_l - pad_r)
        plot_h = max(20, height - pad_t - pad_b)

        # Title
        cr.set_source_rgb(0.20, 0.24, 0.30)
        cr.select_font_face("Sans", 0, 1)
        cr.set_font_size(11.5)
        cr.move_to(12, 17)
        cr.show_text(self._title)

        if not self._points:
            cr.set_source_rgb(0.48, 0.52, 0.58)
            cr.select_font_face("Sans", 0, 0)
            cr.set_font_size(12)
            cr.move_to(width / 2 - 68, height / 2 + 4)
            cr.show_text("暂无已平仓交易曲线")
            return

        # Prepend 0.0 baseline
        ys = [0.0] + [p[1] for p in self._points]
        xs_labels = ["起点"] + [p[0] for p in self._points]
        y_min = min(ys)
        y_max = max(ys)
        span = max(0.5, y_max - y_min)
        y_lo = y_min - span * 0.12
        y_hi = y_max + span * 0.12

        def x_pos(idx: int) -> float:
            if len(ys) <= 1:
                return pad_l + plot_w / 2
            return pad_l + (idx / (len(ys) - 1)) * plot_w

        def y_pos(val: float) -> float:
            return pad_t + (1.0 - (val - y_lo) / (y_hi - y_lo)) * plot_h

        # Horizontal grid lines (0, min, max, mid)
        cr.select_font_face("Monospace", 0, 0)
        cr.set_font_size(10)
        for frac in (0.0, 0.33, 0.67, 1.0):
            v = y_lo + frac * (y_hi - y_lo)
            yp = y_pos(v)
            cr.set_source_rgb(0.91, 0.92, 0.94)
            cr.set_line_width(1.0)
            cr.move_to(pad_l, yp)
            cr.line_to(pad_l + plot_w, yp)
            cr.stroke()
            cr.set_source_rgb(0.45, 0.49, 0.55)
            cr.move_to(6, yp + 3.5)
            cr.show_text(f"{v:+.1f}R")

        # Zero line
        y0 = y_pos(0.0)
        cr.set_source_rgb(0.65, 0.69, 0.74)
        cr.set_line_width(1.2)
        cr.move_to(pad_l, y0)
        cr.line_to(pad_l + plot_w, y0)
        cr.stroke()

        final_r = ys[-1]
        r_col = (0.09, 0.64, 0.29) if final_r >= 0 else (0.86, 0.15, 0.15)

        # Area fill
        cr.new_path()
        cr.move_to(x_pos(0), y0)
        for idx, val in enumerate(ys):
            cr.line_to(x_pos(idx), y_pos(val))
        cr.line_to(x_pos(len(ys) - 1), y0)
        cr.close_path()
        cr.set_source_rgba(r_col[0], r_col[1], r_col[2], 0.12)
        cr.fill()

        # Curve line
        cr.new_path()
        for idx, val in enumerate(ys):
            if idx == 0:
                cr.move_to(x_pos(idx), y_pos(val))
            else:
                cr.line_to(x_pos(idx), y_pos(val))
        cr.set_source_rgb(*r_col)
        cr.set_line_width(2.2)
        cr.stroke()

        # Final value callout
        cr.set_source_rgb(*r_col)
        cr.select_font_face("Monospace", 0, 1)
        cr.set_font_size(11)
        cr.move_to(width - 96, 17)
        cr.show_text(f"累计 {final_r:+.2f}R")

        # Start / end X labels
        cr.set_source_rgb(0.45, 0.49, 0.55)
        cr.select_font_face("Monospace", 0, 0)
        cr.set_font_size(9.5)
        cr.move_to(pad_l, height - 8)
        cr.show_text(xs_labels[1] if len(xs_labels) > 1 else "")
        cr.move_to(max(pad_l + 60, pad_l + plot_w - 64), height - 8)
        cr.show_text(xs_labels[-1])
