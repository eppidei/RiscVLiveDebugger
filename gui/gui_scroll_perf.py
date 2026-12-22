# gui_scroll_perf.py
import sys
import time
import tkinter as tk
import customtkinter as ctk

from core.ocd_logger import debug_logger

debug_logger.register_module("gui_scroll_perf", __file__)


class SmoothScrollableFrame(ctk.CTkScrollableFrame):
    """
    Frame-paced (~60 FPS) drop-in replacement for CTkScrollableFrame tailored for
    multi-widget dashboards on Windows/macOS/Linux laptops:

    1. Coalesces high-frequency <MouseWheel> / Precision Touchpad bursts and scrollbar
       thumb <B1-Motion> drags to at most one canvas scroll per 16 ms frame (~60 FPS)
       with 0 ms leading-edge latency and a sub-pixel float accumulator.
    2. Eliminates per-scroll-step <Configure> bbox('all') recalculations when only
       the inner frame's (x, y) scroll offset changes without a (width, height) change.
    3. Removes synchronous application-wide update_idletasks() stalls and duplicate
       recoloring passes inside the workspace CTkScrollbar during scrolling.
    4. Prevents dual-scrolling the outer workspace when wheel-scrolling inside an
       active scrollable tk.Listbox (e.g. Breakpoint target/watchlist panes).
    """

    FRAME_INTERVAL_MS = 16
    FRAME_BUDGET_SEC = 0.016
    SCROLL_SETTLE_MS = 140
    SCROLL_SETTLE_SEC = 0.140

    def __init__(self, master, **kwargs):
        self._wheel_accum_x = 0.0
        self._wheel_accum_y = 0.0
        self._wheel_flush_timer = None
        self._last_wheel_flush_ts = 0.0
        self._wheel_flush_count = 0

        self._pending_sb_moveto = None
        self._sb_flush_timer = None
        self._last_sb_flush_ts = 0.0
        self._last_popup_hide_ts = 0.0

        self._scroll_active_until = 0.0
        self._post_scroll_flush_timer = None
        self._viewport_dirty_flush_timer = None

        self._last_inner_size = (0, 0)
        self._last_applied_sr = None

        super().__init__(master, **kwargs)

        # Replace CTkScrollableFrame's unconditional <Configure> -> bbox('all') binding
        # (which fires on every vertical scroll step because event.y changes).
        self.unbind("<Configure>")
        self.bind("<Configure>", self._on_inner_frame_configure)

        self._install_fast_scrollbar_hooks()

    # ------------------------------------------------------------------
    # 1. Size-Guarded <Configure> Scrollregion Management
    # ------------------------------------------------------------------
    def _on_inner_frame_configure(self, event):
        if not self.winfo_exists() or not self._parent_canvas.winfo_exists():
            return
        size = (int(event.width), int(event.height))
        if size == self._last_inner_size:
            return
        self._last_inner_size = size

        spacer_h = int(getattr(self, "_tile_spacer_h", 0) or 0)
        if spacer_h > 0:
            cw = max(1, self._parent_canvas.winfo_width(), size[0])
            sr = (0, 0, cw, max(1, spacer_h))
        else:
            sr = self._parent_canvas.bbox("all")

        if sr is not None and sr != self._last_applied_sr:
            self._last_applied_sr = sr
            self._parent_canvas.configure(scrollregion=sr)

    # ------------------------------------------------------------------
    # 2. Fast Workspace Scrollbar Draw & 60 FPS Coalesced Thumb Drag
    # ------------------------------------------------------------------
    def _install_fast_scrollbar_hooks(self):
        sb = getattr(self, "_scrollbar", None)
        if sb is None:
            return

        raw_canvas_view = (
            self._parent_canvas.xview
            if self._orientation == "horizontal"
            else self._parent_canvas.yview
        )
        self._raw_canvas_view = raw_canvas_view
        color_cache = {"btn": None, "bg": None}

        def _fast_sb_draw(no_color_updates=False):
            if not sb.winfo_exists():
                return
            ctk.CTkBaseClass._draw(sb, no_color_updates)
            c_start, c_end = sb._get_scrollbar_values_for_minimum_pixel_size()
            requires_recoloring = sb._draw_engine.draw_rounded_scrollbar(
                sb._apply_widget_scaling(sb._current_width),
                sb._apply_widget_scaling(sb._current_height),
                sb._apply_widget_scaling(sb._corner_radius),
                sb._apply_widget_scaling(sb._border_spacing),
                c_start,
                c_end,
                sb._orientation,
            )
            btn_col = (
                sb._apply_appearance_mode(sb._button_hover_color)
                if sb._hover_state
                else sb._apply_appearance_mode(sb._button_color)
            )
            bg_raw = sb._bg_color if sb._fg_color == "transparent" else sb._fg_color
            bg_col = sb._apply_appearance_mode(bg_raw)
            colors_changed = (btn_col != color_cache["btn"]) or (bg_col != color_cache["bg"])

            if requires_recoloring or (not no_color_updates and colors_changed):
                color_cache["btn"] = btn_col
                color_cache["bg"] = bg_col
                sb._canvas.itemconfig("scrollbar_parts", fill=btn_col, outline=btn_col)
                sb._canvas.configure(bg=bg_col)
                sb._canvas.itemconfig("border_parts", fill=bg_col, outline=bg_col)
            # Deliberately omit sb._canvas.update_idletasks() so Tk batches redraws at display refresh rate.

        def _fast_sb_set(start_value, end_value):
            if not sb.winfo_exists():
                return
            s = float(start_value)
            e = float(end_value)
            if abs(s - sb._start_value) < 1e-5 and abs(e - sb._end_value) < 1e-5:
                return
            sb._start_value = s
            sb._end_value = e
            _fast_sb_draw(no_color_updates=True)
            if not self.is_actively_scrolling() and self._viewport_dirty_flush_timer is None:
                self._viewport_dirty_flush_timer = self.after_idle(self._on_viewport_dirty_flush_tick)

        def _coalesced_sb_command(action, *args):
            if action == "moveto" and args:
                self._pending_sb_moveto = float(args[0])
                now = time.perf_counter()
                if self._sb_flush_timer is None:
                    if (now - self._last_sb_flush_ts) >= self.FRAME_BUDGET_SEC:
                        self._flush_sb_command()
                    else:
                        rem_ms = max(
                            1,
                            int(round((self.FRAME_BUDGET_SEC - (now - self._last_sb_flush_ts)) * 1000.0)),
                        )
                        self._sb_flush_timer = self.after(rem_ms, self._flush_sb_command)
            else:
                self._mark_scroll_activity()
                raw_canvas_view(action, *args)

        sb._draw = _fast_sb_draw
        sb.set = _fast_sb_set
        sb._command = _coalesced_sb_command
        if self._orientation == "horizontal":
            self._parent_canvas.configure(xscrollcommand=_fast_sb_set)
        else:
            self._parent_canvas.configure(yscrollcommand=_fast_sb_set)

        sb_canvas = getattr(sb, "_canvas", None)
        if sb_canvas is not None:
            sb_canvas.bind("<ButtonRelease-1>", lambda _e: self._flush_sb_command(), add="+")

    def _flush_sb_command(self):
        if self._sb_flush_timer is not None:
            try:
                self.after_cancel(self._sb_flush_timer)
            except Exception:
                pass
            self._sb_flush_timer = None

        target = self._pending_sb_moveto
        self._pending_sb_moveto = None
        if target is None or not self.winfo_exists() or not self._parent_canvas.winfo_exists():
            return

        self._last_sb_flush_ts = time.perf_counter()
        self._mark_scroll_activity()
        self._hide_open_tile_popups()
        self._raw_canvas_view("moveto", target)

    # ------------------------------------------------------------------
    # 3. 60 FPS Frame-Coalesced <MouseWheel> & Sub-Pixel Touchpad Engine
    # ------------------------------------------------------------------
    def _check_if_valid_scroll(self, widget):
        if not widget or isinstance(widget, str):
            return False
        cur = widget
        while cur is not None:
            if cur == self._parent_canvas:
                return True
            if isinstance(cur, (ctk.CTkScrollbar, ctk.CTkSlider, ctk.CTkTextbox)):
                return False
            if isinstance(cur, tk.Listbox):
                try:
                    if cur.yview() != (0.0, 1.0):
                        return False
                except Exception:
                    pass
            if isinstance(cur, ctk.CTkScrollableFrame):
                return cur._parent_canvas == self._parent_canvas
            cur = getattr(cur, "master", None)
        return False

    def _hide_open_tile_popups(self):
        now = time.perf_counter()
        if (now - self._last_popup_hide_ts) < 0.25 or not self.winfo_exists():
            return
        self._last_popup_hide_ts = now
        for child in self.winfo_children():
            hide_fn = getattr(child, "_hide_symbol_popups", None)
            if callable(hide_fn):
                try:
                    hide_fn()
                except Exception:
                    pass

    def _mouse_wheel_all(self, event):
        if not self.winfo_exists() or not self._parent_canvas.winfo_exists():
            return
        if not self._check_if_valid_scroll(getattr(event, "widget", None)):
            return

        if sys.platform.startswith("win"):
            units = -float(getattr(event, "delta", 0)) / 6.0
        elif sys.platform == "darwin":
            units = -float(getattr(event, "delta", 0))
        else:
            units = -1.0 if getattr(event, "num", 0) == 4 else 1.0

        if units == 0.0:
            return

        if self._shift_pressed:
            if self._parent_canvas.xview() == (0.0, 1.0):
                return
            if self._wheel_accum_x * units < 0.0:
                self._wheel_accum_x = 0.0
            self._wheel_accum_x += units
        else:
            if self._parent_canvas.yview() == (0.0, 1.0):
                return
            if self._wheel_accum_y * units < 0.0:
                self._wheel_accum_y = 0.0
            self._wheel_accum_y += units

        now = time.perf_counter()
        if self._wheel_flush_timer is None:
            if (now - self._last_wheel_flush_ts) >= self.FRAME_BUDGET_SEC:
                self._flush_wheel_scroll()
            else:
                rem_ms = max(
                    1,
                    int(round((self.FRAME_BUDGET_SEC - (now - self._last_wheel_flush_ts)) * 1000.0)),
                )
                self._wheel_flush_timer = self.after(rem_ms, self._flush_wheel_scroll)

    def _flush_wheel_scroll(self):
        self._wheel_flush_timer = None
        if not self.winfo_exists() or not self._parent_canvas.winfo_exists():
            self._wheel_accum_x = 0.0
            self._wheel_accum_y = 0.0
            return

        step_x = int(self._wheel_accum_x)
        step_y = int(self._wheel_accum_y)
        if step_x == 0 and step_y == 0:
            return

        self._wheel_accum_x -= step_x
        self._wheel_accum_y -= step_y
        self._last_wheel_flush_ts = time.perf_counter()
        self._wheel_flush_count += 1
        self._mark_scroll_activity()
        self._hide_open_tile_popups()

        if step_x != 0 and self._parent_canvas.xview() != (0.0, 1.0):
            self._parent_canvas.xview("scroll", step_x, "units")
        if step_y != 0 and self._parent_canvas.yview() != (0.0, 1.0):
            self._parent_canvas.yview("scroll", step_y, "units")

    # ------------------------------------------------------------------
    # 4. Active-Scroll Window & Deferred Off-Screen Plot Draw Flushing
    # ------------------------------------------------------------------
    def is_actively_scrolling(self) -> bool:
        return time.perf_counter() < self._scroll_active_until

    def _mark_scroll_activity(self):
        self._scroll_active_until = time.perf_counter() + self.SCROLL_SETTLE_SEC
        self.schedule_post_scroll_plot_flush()

    def schedule_post_scroll_plot_flush(self):
        if not self.winfo_exists():
            return
        if self._post_scroll_flush_timer is not None:
            try:
                self.after_cancel(self._post_scroll_flush_timer)
            except Exception:
                pass
        self._post_scroll_flush_timer = self.after(
            self.SCROLL_SETTLE_MS + 10, self._on_scroll_settled
        )

    def _on_scroll_settled(self):
        self._post_scroll_flush_timer = None
        self._scroll_active_until = 0.0
        self.flush_visible_dirty_plots()

    def _on_viewport_dirty_flush_tick(self):
        self._viewport_dirty_flush_timer = None
        if not self.is_actively_scrolling():
            self.flush_visible_dirty_plots()

    def flush_visible_dirty_plots(self) -> int:
        """Flushes deferred Matplotlib canvas draws for any dirty tiles now inside the viewport."""
        if not self.winfo_exists():
            return 0
        flushed = 0
        for child in self.winfo_children():
            if getattr(child, "_plot_draw_dirty", False):
                flush_fn = getattr(child, "flush_deferred_plot_draw", None)
                if callable(flush_fn):
                    try:
                        if flush_fn():
                            flushed += 1
                    except Exception:
                        pass
        return flushed

    # ------------------------------------------------------------------
    # 5. Pending Timer Cleanup
    # ------------------------------------------------------------------
    def cancel_pending_scroll(self):
        self._wheel_accum_x = 0.0
        self._wheel_accum_y = 0.0
        self._pending_sb_moveto = None
        self._scroll_active_until = 0.0
        for attr in (
            "_wheel_flush_timer",
            "_sb_flush_timer",
            "_post_scroll_flush_timer",
            "_viewport_dirty_flush_timer",
        ):
            tid = getattr(self, attr, None)
            if tid is not None:
                try:
                    self.after_cancel(tid)
                except Exception:
                    pass
                setattr(self, attr, None)

    def destroy(self):
        self.cancel_pending_scroll()
        super().destroy()
