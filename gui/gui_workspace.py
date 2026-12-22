# gui_workspace.py
import json
import os
import threading
import traceback
from tkinter import filedialog, messagebox

from core.ocd_backend import OpenOCDSession, clear_all_ocd_triggers
from core.ocd_logger import debug_logger
from widgets.widgets_base import BaseWidget
from widgets.widgets_breakpoints import (
    BreakOnFuncWidget,
    BreakOnLineWidget,
    BreakOnVarWidget,
)
from widgets.widgets_read_monitor import ReadMonitor
from widgets.widgets_roi import RoiCropWidget
from widgets.widgets_telemetry import AliveLightWidget, MemBlockPlotter
from widgets.widgets_writers import EnumSelectorWidget, MemFileLoader, VarSlider

debug_logger.register_module("gui_workspace", __file__)


class WorkspaceMixin:
    """2D tile workspace arrangement, bulk widget teardown, and JSON layout save/load."""

    def arrange_layout(self):
        """Packs all active widgets neatly into the 2D grid while preserving sizes and visual order."""
        tiles = [
            w for w in self.scrollable_frame.winfo_children()
            if isinstance(w, BaseWidget) and w.winfo_exists()
        ]
        if not tiles:
            self.log_msg("Arrange Layout: No widgets on the workspace.")
            return

        # Group roughly aligned horizontal rows (within 50px Y) so left-to-right order is preserved
        by_y = sorted(tiles, key=lambda w: (w._tile_y, w._tile_x))
        ordered_tiles = []
        current_band = [by_y[0]]
        band_anchor_y = by_y[0]._tile_y

        for w in by_y[1:]:
            if abs(w._tile_y - band_anchor_y) <= 50:
                current_band.append(w)
            else:
                ordered_tiles.extend(sorted(current_band, key=lambda t: t._tile_x))
                current_band = [w]
                band_anchor_y = w._tile_y
        ordered_tiles.extend(sorted(current_band, key=lambda t: t._tile_x))

        self.scrollable_frame.update_idletasks()
        placed = []
        for w in ordered_tiles:
            nx, ny = w._find_first_free_spot(placed)
            w._tile_x = int(nx)
            w._tile_y = int(ny)
            w.place(x=w._tile_x, y=w._tile_y)
            w._lift_handles()
            placed.append(w)

        if hasattr(self.scrollable_frame, "cancel_pending_scroll"):
            self.scrollable_frame.cancel_pending_scroll()
        placed[-1]._update_canvas_height(allow_shrink=True)
        p_canvas = placed[-1]._get_workspace_canvas()
        if p_canvas is not None and p_canvas.winfo_exists():
            p_canvas.yview_moveto(0.0)

        self.log_msg(f"Arranged {len(placed)} widget(s) neatly onto the 2D grid.")

    def delete_all_widgets(self):
        """Removes all widgets from the workspace after confirmation and cleans up timers/triggers."""
        tiles = [
            w for w in self.scrollable_frame.winfo_children()
            if isinstance(w, BaseWidget) and w.winfo_exists()
        ]
        if not tiles:
            self.log_msg("Delete All: Workspace is already empty.")
            return

        armed_bps = [w for w in tiles if getattr(w, "is_armed", False)]
        any_halted = self.target_halted_at_bp or any(getattr(w, "is_halted_here", False) for w in tiles)
        is_detached = getattr(self, "session_detached", False)

        resume_cpu_after = False
        clear_hw_triggers = False

        if any_halted and not is_detached:
            ans = messagebox.askyesnocancel(
                "Delete All Widgets — Target Currently Halted",
                f"Remove all {len(tiles)} widget(s) from the workspace?\n\n"
                "The target CPU is currently HALTED at a breakpoint:\n"
                "• YES: Delete all widgets, disarm hardware triggers, and RESUME CPU.\n"
                "• NO: Delete all widgets and disarm triggers, leaving CPU HALTED.\n"
                "• CANCEL: Keep current workspace.",
            )
            if ans is None:
                return
            resume_cpu_after = bool(ans)
            clear_hw_triggers = True
        else:
            bp_note = (
                f"\n\n({len(armed_bps)} armed hardware trigger(s) will also be disarmed on the target.)"
                if (armed_bps and not is_detached)
                else ""
            )
            ok = messagebox.askyesno(
                "Delete All Widgets",
                f"Remove all {len(tiles)} widget(s) from the workspace?\n\n"
                f"Unsaved widget configurations and positions will be lost.{bp_note}",
            )
            if not ok:
                return
            clear_hw_triggers = bool(armed_bps) and not is_detached

        # 1. Stop polling loops and widget-local timers before destroying tiles
        self.stop_all_activity()
        if is_detached and getattr(self, "detached_context", None):
            self.detached_context["armed_bps"] = []

        for w in tiles:
            for t_attr in ("slider_timer", "_debounce_timer", "_bf_count_timer", "_poll_timer", "_flash_timer"):
                tid = getattr(w, t_attr, None)
                if tid is not None:
                    try:
                        w.after_cancel(tid)
                    except Exception:
                        pass
                    setattr(w, t_attr, None)
            if getattr(w, "fig", None) is not None:
                try:
                    w.fig.clear()
                except Exception:
                    pass

        # 2. Destroy all workspace widgets in one bulk pass and reset canvas scroll region to top
        self.scrollable_frame._bulk_destroying = True
        try:
            for widget in list(self.scrollable_frame.winfo_children()):
                widget.destroy()
        finally:
            self.scrollable_frame._bulk_destroying = False

        if hasattr(self.scrollable_frame, "_tile_spacer"):
            self.scrollable_frame._tile_spacer = None
            self.scrollable_frame._tile_spacer_h = 0

        if hasattr(self.scrollable_frame, "cancel_pending_scroll"):
            self.scrollable_frame.cancel_pending_scroll()
        p_canvas = getattr(self.scrollable_frame, "_parent_canvas", None)
        if p_canvas is not None and p_canvas.winfo_exists():
            vp_h = max(100, p_canvas.winfo_height())
            vp_w = max(100, p_canvas.winfo_width())
            win_id = getattr(self.scrollable_frame, "_create_window_id", None)
            if win_id is not None:
                p_canvas.itemconfigure(win_id, height=vp_h)
            p_canvas.configure(scrollregion=(0, 0, vp_w, vp_h))
            p_canvas.yview_moveto(0.0)

        self.abort_transfers = False
        self.log_msg(f"Cleared workspace: deleted {len(tiles)} widget(s).")

        # 3. Cleanly disarm any active hardware triggers in OpenOCD so target never halts on orphaned triggers
        if clear_hw_triggers or resume_cpu_after:
            def _cleanup_hw_triggers():
                with self.jtag_lock:
                    try:
                        with OpenOCDSession(timeout=8.0) as ocd:
                            state = (ocd.send("[target current] curstate") or "").strip().lower()
                            was_running = "running" in state
                            if was_running:
                                ocd.send("halt; wait_halt")
                            clear_all_ocd_triggers(ocd)
                            if was_running or resume_cpu_after:
                                ocd.send("resume")
                        tail = "and resumed CPU." if resume_cpu_after else "on target."
                        if not self._closing:
                            self.after(0, lambda: self.log_msg(f"Disarmed active hardware triggers {tail}"))
                    except Exception as e:
                        if not self._closing:
                            self.after(0, lambda err=str(e): self.log_msg(f"Trigger cleanup note: {err}"))

            threading.Thread(target=_cleanup_hw_triggers, daemon=True).start()

    def save_layout(self):
        filepath = filedialog.asksaveasfilename(
            title="Save Dashboard Layout",
            defaultextension=".json",
            filetypes=[("JSON Layouts", "*.json"), ("All Files", "*.*")],
        )
        if not filepath:
            return
        layout_data = []
        for w in self.scrollable_frame.winfo_children():
            if isinstance(w, BaseWidget) and hasattr(w, "get_state"):
                st = dict(w.get_state())
                st.update(w.get_geometry_state())
                layout_data.append(st)
        try:
            with open(filepath, "w", encoding="utf-8") as f:
                json.dump(layout_data, f, indent=4)
            self.log_msg(f"Layout saved successfully ({len(layout_data)} widgets) -> {os.path.basename(filepath)}")
        except Exception as e:
            self.log_msg(f"ERROR saving layout: {e}")

    def load_layout(self):
        filepath = filedialog.askopenfilename(
            title="Load Dashboard Layout",
            filetypes=[("JSON Layouts", "*.json"), ("All Files", "*.*")],
        )
        if not filepath:
            return
        widget_factory = {
            "write": VarSlider,
            "enum_selector": EnumSelectorWidget,
            "roi_crop": RoiCropWidget,
            "read": ReadMonitor,
            "plotter": MemBlockPlotter,
            "loader": MemFileLoader,
            "alive_light": AliveLightWidget,
            "bp_func": BreakOnFuncWidget,
            "bp_line": BreakOnLineWidget,
            "bp_var": BreakOnVarWidget,
        }
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                layout_data = json.load(f)

            if not isinstance(layout_data, list):
                self.log_msg(
                    f"ERROR loading layout: Expected a JSON list of widget objects in '{os.path.basename(filepath)}'."
                )
                return

            had_armed_triggers = any(
                getattr(w, "is_armed", False) for w in self.scrollable_frame.winfo_children()
            )
            self.stop_all_activity()
            if not getattr(self, "session_detached", False):
                self.abort_transfers = False
            if getattr(self, "detached_context", None) and isinstance(self.detached_context, dict):
                self.detached_context["armed_bps"] = []

            self.scrollable_frame._bulk_destroying = True
            try:
                for widget in list(self.scrollable_frame.winfo_children()):
                    if getattr(widget, "fig", None) is not None:
                        try:
                            widget.fig.clear()
                        except Exception:
                            pass
                    widget.destroy()
            finally:
                self.scrollable_frame._bulk_destroying = False
            if hasattr(self.scrollable_frame, "_tile_spacer"):
                self.scrollable_frame._tile_spacer = None
                self.scrollable_frame._tile_spacer_h = 0

            if had_armed_triggers and not getattr(self, "session_detached", False):
                def _disarm_replaced_hw():
                    with self.jtag_lock:
                        try:
                            with OpenOCDSession(timeout=1.5) as ocd:
                                clear_all_ocd_triggers(ocd)
                        except Exception:
                            pass
                threading.Thread(target=_disarm_replaced_hw, daemon=True).start()

            loaded_tiles = []
            self.scrollable_frame._bulk_loading = True
            try:
                for state in layout_data:
                    w_type = state.get("widget_type")
                    cls = widget_factory.get(w_type)
                    if cls:
                        new_w = cls(self.scrollable_frame, self)
                        new_w._adopt_children_into_viewport()
                        new_w.set_state(state)
                        new_w.set_geometry_state(state)
                        loaded_tiles.append(new_w)
                    else:
                        self.log_msg(f"Warning: Unknown widget_type '{w_type}' skipped.")
            finally:
                self.scrollable_frame._bulk_loading = False

            if loaded_tiles:
                loaded_tiles[-1]._update_canvas_height(allow_shrink=True)
            loaded_count = len(loaded_tiles)

            self.log_msg(f"Layout loaded successfully ({loaded_count} widgets) <- {os.path.basename(filepath)}")
        except Exception as e:
            self.log_msg(f"ERROR loading layout: {e}\n{traceback.format_exc()}")