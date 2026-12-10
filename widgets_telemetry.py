# widgets_telemetry.py
import math
import re
import struct
import threading
import time
import tkinter as tk
from collections import deque
import customtkinter as ctk
from tkinter import filedialog

from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure
from matplotlib.ticker import FuncFormatter

from ocd_backend import OpenOCDSession, resolve_array_or_symbol, resolve_c_address_plan
from elf_dwarf import execute_address_plan

def decode_ocd_word(raw_u32: int, v_type: str):
    """Converts a raw unsigned hex integer from OpenOCD into a typed Python int or float."""
    if v_type == "float":
        packed = struct.pack("<I", raw_u32 & 0xFFFFFFFF)
        return struct.unpack("<f", packed)[0]

    bits = 8 if "8" in v_type else (16 if "16" in v_type else 32)
    mask = (1 << bits) - 1
    val = raw_u32 & mask
    if v_type.startswith("int") and (val & (1 << (bits - 1))):
        val -= 1 << bits
    return val


class BaseWidget(ctk.CTkFrame):
    GRID_SNAP = 20               # Snap position and size to 20px logical grid
    AUTO_SCROLL_MARGIN = 65      # Logical px from top/bottom viewport edge to auto-scroll
    AUTO_SCROLL_INTERVAL = 25    # Auto-scroll tick interval in ms (~40 FPS)
    AUTO_SCROLL_MAX_STEP = 28    # Base logical px scrolled per tick at viewport edge

    DEFAULT_SIZES = {
        "AliveLightWidget": (580, 140),
        "VarSlider": (620, 155),
        "EnumSelectorWidget": (600, 185),
        "MemFileLoader": (580, 165),
        "ReadMonitor": (750, 145),
        "MemBlockPlotter": (750, 400),
        "RoiCropWidget": (860, 390),
        "BreakOnFuncWidget": (920, 410),
        "BreakOnLineWidget": (920, 410),
        "BreakOnVarWidget": (920, 410),
    }

    MIN_CONTENT_SIZES = {
        "AliveLightWidget": (550, 110),
        "VarSlider": (590, 125),
        "EnumSelectorWidget": (560, 155),
        "MemFileLoader": (550, 130),
        "ReadMonitor": (675, 115),
        "MemBlockPlotter": (720, 340),
        "RoiCropWidget": (810, 340),
        "BreakOnFuncWidget": (830, 365),
        "BreakOnLineWidget": (830, 365),
        "BreakOnVarWidget": (830, 365),
    }

    SUPPORTS_PORTRAIT = False

    PORTRAIT_MIN_SIZES = {
        "AliveLightWidget": (230, 190),
        "VarSlider": (230, 280),
        "EnumSelectorWidget": (240, 260),
        "MemFileLoader": (240, 230),
        "ReadMonitor": (250, 210),
        "MemBlockPlotter": (260, 380),
        "RoiCropWidget": (460, 560),
        "BreakOnFuncWidget": (440, 480),
        "BreakOnLineWidget": (440, 480),
        "BreakOnVarWidget": (440, 480),
    }

    def __init__(self, parent, **kwargs):
        cls_name = self.__class__.__name__
        def_w, def_h = self.DEFAULT_SIZES.get(cls_name, (580, 150))
        kwargs.setdefault("width", def_w)
        kwargs.setdefault("height", def_h)
        super().__init__(parent, **kwargs)

        self._tile_w = int(kwargs["width"])
        self._tile_h = int(kwargs["height"])
        self._tile_x = 20
        self._tile_y = 20
        self._is_vertical = False
        self._tile_placed = False
        self._auto_scroll_on_spawn = True
        self._updating_scrollbars = False
        self._adopted_children = set()
        self._last_win_size = (0, 0)
        self._last_scroll_region = (0, 0, 0, 0)

        self._is_dragging = False
        self._auto_scroll_job = None
        self._drag_offset_x = 0.0
        self._drag_offset_y = 0.0

        self._resize_start_x = 0
        self._resize_start_y = 0
        self._resize_start_w = self._tile_w
        self._resize_start_h = self._tile_h

        self._build_scroll_viewport()

    # --- DPI SCALING & WORKSPACE CANVAS HELPERS ---
    def _scale_px(self, val: float) -> int:
        if hasattr(self, "_apply_widget_scaling"):
            return int(round(self._apply_widget_scaling(val)))
        return int(round(val))

    def _unscale_px(self, val: float) -> float:
        if hasattr(self, "_reverse_widget_scaling"):
            return float(self._reverse_widget_scaling(val))
        return float(val)

    def _get_workspace_canvas(self):
        canvas = getattr(self.master, "_parent_canvas", None)
        if canvas is not None:
            return canvas
        parent = getattr(self.master, "master", None)
        if isinstance(parent, tk.Canvas):
            return parent
        return None

    def _get_min_content_size(self):
        """Returns the natural logical content (min_w, min_h) below which tile scrollbars appear."""
        cls_name = self.__class__.__name__
        if self._is_vertical and self.SUPPORTS_PORTRAIT:
            min_w, min_h = self.PORTRAIT_MIN_SIZES.get(cls_name, (250, 220))
            if cls_name == "ReadMonitor":
                if hasattr(self, "show_bitfields") and self.show_bitfields.get():
                    min_h += 210
                if hasattr(self, "show_plot") and self.show_plot.get():
                    min_h += 260
            return min_w, min_h

        min_w, min_h = self.MIN_CONTENT_SIZES.get(cls_name, (550, 130))
        if cls_name == "ReadMonitor":
            if hasattr(self, "show_bitfields") and self.show_bitfields.get():
                min_h += 140
            if hasattr(self, "show_plot") and self.show_plot.get():
                min_h += 230
        return min_w, min_h

    def _check_orientation(self):
        """Triggers _apply_orientation() only when crossing height > width."""
        if not self.SUPPORTS_PORTRAIT or not self.winfo_exists():
            return
        want_vertical = self._tile_h > self._tile_w
        if want_vertical != self._is_vertical:
            self._is_vertical = want_vertical
            self._apply_orientation(self._is_vertical)

    def _apply_orientation(self, is_vertical: bool):
        """Overridden by subclasses to rearrange internal widgets vertically or horizontally."""
        pass

    def _build_scroll_viewport(self):
        """Creates a viewport with auto-appearing horizontal & vertical sliding bars."""
        bg_col = self._apply_appearance_mode(self.cget("fg_color"))
        if not bg_col or bg_col == "transparent":
            bg_col = "#2b2b2b"

        pad_x = self._scale_px(4)
        top_y = self._scale_px(22)
        bot_pad = self._scale_px(4)

        self._vp_container = tk.Frame(self, bg=bg_col, highlightthickness=0, bd=0)
        self._vp_container.place(
            x=pad_x,
            y=top_y,
            relwidth=1.0,
            relheight=1.0,
            width=-(2 * pad_x),
            height=-(top_y + bot_pad),
        )

        self._vp_canvas = tk.Canvas(
            self._vp_container,
            bg=bg_col,
            highlightthickness=0,
            bd=0,
        )
        self._h_scroll = ctk.CTkScrollbar(
            self._vp_container,
            orientation="horizontal",
            height=12,
            command=self._vp_canvas.xview,
        )
        self._v_scroll = ctk.CTkScrollbar(
            self._vp_container,
            orientation="vertical",
            width=12,
            command=self._vp_canvas.xview if False else self._vp_canvas.yview,
        )
        self._vp_canvas.configure(
            xscrollcommand=self._h_scroll.set,
            yscrollcommand=self._v_scroll.set,
        )

        self._vp_canvas.pack(side="left", fill="both", expand=True)

        self._inner_frame = tk.Frame(self._vp_canvas, bg=bg_col, highlightthickness=0, bd=0)
        self._vp_win_id = self._vp_canvas.create_window((0, 0), window=self._inner_frame, anchor="nw")

        self._vp_container.bind("<Configure>", self._on_viewport_configure)

        for target in (self._vp_canvas, self._inner_frame):
            target.bind("<MouseWheel>", self._on_tile_mousewheel)

        # Right-click context menu for per-widget sync and deletion
        self._ctx_menu = tk.Menu(self, tearoff=0)
        if hasattr(self, "get_sync_requests"):
            self._ctx_menu.add_command(
                label="Sync from Target",
                command=lambda: self.app.sync_write_widgets([self]),
            )
            self._ctx_menu.add_separator()
        self._ctx_menu.add_command(label="Delete Widget", command=self.destroy)
        for target in (self, self._vp_canvas, self._inner_frame):
            target.bind("<Button-3>", self._show_context_menu)

    def _show_context_menu(self, event):
        try:
            self._ctx_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self._ctx_menu.grab_release()

    def _on_tile_mousewheel(self, event):
        if self._v_scroll.winfo_manager() and self.winfo_exists():
            self._vp_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
            return "break"

    def _adopt_children_into_viewport(self):
        """Moves subclass UI elements into _inner_frame so overflow gets sliding bars."""
        if not self.winfo_exists():
            return

        reserved = {self._vp_container}
        if hasattr(self, "drag_handle"):
            reserved.add(self.drag_handle)
        if hasattr(self, "resize_grip"):
            reserved.add(self.resize_grip)

        moved_any = False
        for child in list(self.winfo_children()):
            if child in reserved or child in self._adopted_children:
                continue
            self._adopted_children.add(child)
            mgr = child.winfo_manager()
            if mgr == "pack":
                child.pack_configure(in_=self._inner_frame)
                moved_any = True
            elif mgr == "grid":
                child.grid_configure(in_=self._inner_frame)
                moved_any = True

        if moved_any:
            self._on_viewport_configure()
            self._lift_handles()

    def _on_viewport_configure(self, event=None):
        """Updates inner frame size and scrollbar visibility without feedback loops."""
        if self._updating_scrollbars or not self.winfo_exists():
            return
        self._updating_scrollbars = True
        try:
            cont_w = self._vp_container.winfo_width()
            cont_h = self._vp_container.winfo_height()
            if cont_w <= 10 or cont_h <= 10:
                return

            raw_min_w, raw_min_h = self._get_min_content_size()
            min_w = self._scale_px(raw_min_w)
            min_h = self._scale_px(raw_min_h)
            sb_px = self._scale_px(12)

            need_h = min_w > cont_w
            need_v = min_h > cont_h
            avail_w = cont_w - (sb_px if need_v else 0)
            avail_h = cont_h - (sb_px if need_h else 0)
            need_h = min_w > avail_w
            need_v = min_h > avail_h
            avail_w = max(1, cont_w - (sb_px if need_v else 0))
            avail_h = max(1, cont_h - (sb_px if need_h else 0))

            if need_h and not self._h_scroll.winfo_manager():
                self._h_scroll.pack(side="bottom", fill="x", before=self._vp_canvas)
            elif not need_h and self._h_scroll.winfo_manager():
                self._h_scroll.pack_forget()
                self._vp_canvas.xview_moveto(0.0)

            if need_v and not self._v_scroll.winfo_manager():
                self._v_scroll.pack(side="right", fill="y", before=self._vp_canvas)
            elif not need_v and self._v_scroll.winfo_manager():
                self._v_scroll.pack_forget()
                self._vp_canvas.yview_moveto(0.0)

            target_w = max(min_w, avail_w)
            target_h = max(min_h, avail_h)

            if (target_w, target_h) != self._last_win_size:
                self._last_win_size = (target_w, target_h)
                self._vp_canvas.itemconfigure(self._vp_win_id, width=target_w, height=target_h)

            sr = (0, 0, target_w, target_h)
            if sr != self._last_scroll_region:
                self._last_scroll_region = sr
                self._vp_canvas.configure(scrollregion=sr)
        finally:
            self._updating_scrollbars = False

    # --- 2D FIRST-FIT EMPTY SPACE PLACEMENT & AUTO-REVEAL ---
    def _find_first_free_spot(self, siblings):
        """Scans top-to-bottom, left-to-right on the 20px grid to fill empty workspace gaps first."""
        step = self.GRID_SNAP
        margin = 20
        gap = 15  # Minimum logical px clearance between tiles

        if not siblings:
            return margin, margin

        p_canvas = self._get_workspace_canvas()
        if p_canvas is not None and p_canvas.winfo_width() > 100:
            workspace_w = self._unscale_px(p_canvas.winfo_width())
        elif self.master is not None and self.master.winfo_width() > 100:
            workspace_w = self._unscale_px(self.master.winfo_width())
        else:
            workspace_w = 1120.0

        max_x = max(margin, int(workspace_w - self._tile_w - 6))
        blockers = [
            (w._tile_x, w._tile_y, w._tile_x + w._tile_w, w._tile_y + w._tile_h)
            for w in siblings
        ]
        max_bottom = max(b[3] for b in blockers)
        fallback_y = ((int(max_bottom) + gap + step - 1) // step) * step

        w = self._tile_w
        h = self._tile_h

        for y in range(margin, fallback_y + step, step):
            row_blockers = [
                b for b in blockers
                if (y + h + gap > b[1]) and (y < b[3] + gap)
            ]
            if not row_blockers:
                return margin, y

            x = margin
            while x <= max_x:
                hit = None
                for b in row_blockers:
                    if (x + w + gap > b[0]) and (x < b[2] + gap):
                        hit = b
                        break
                if hit is None:
                    return x, y
                next_x = ((int(hit[2]) + gap + step - 1) // step) * step
                x = max(x + step, next_x)

        return margin, fallback_y

    def _reveal_spawned_tile(self):
        if not self._auto_scroll_on_spawn or not self.winfo_exists():
            return
        self.lift()
        self._lift_handles()
        self.scroll_into_view()

    def scroll_into_view(self):
        """Scrolls the parent workspace just enough to bring this tile fully into view."""
        if not self.winfo_exists():
            return
        self._update_canvas_height(allow_shrink=True)
        p_canvas = self._get_workspace_canvas()
        if p_canvas is None or not p_canvas.winfo_exists():
            return

        p_canvas.update_idletasks()
        vp_h = float(p_canvas.winfo_height())
        total_h = float(getattr(self.master, "_tile_spacer_h", 0))
        if vp_h <= 20.0 or total_h <= vp_h:
            return

        top_frac, _ = p_canvas.yview()
        vis_top = top_frac * total_h
        vis_bot = vis_top + vp_h

        pad_px = float(self._scale_px(24))
        tile_top = float(self._scale_px(self._tile_y))
        tile_bot = float(self._scale_px(self._tile_y + self._tile_h))

        new_vis_top = None
        if (tile_top - pad_px) < vis_top:
            new_vis_top = max(0.0, tile_top - pad_px)
        elif (tile_bot + pad_px) > vis_bot:
            if (tile_bot - tile_top + 2.0 * pad_px) > vp_h:
                new_vis_top = max(0.0, tile_top - pad_px)
            else:
                new_vis_top = min(total_h - vp_h, max(0.0, (tile_bot + pad_px) - vp_h))

        if new_vis_top is not None:
            p_canvas.yview_moveto(new_vis_top / total_h)

    def pack(self, *args, **kwargs):
        """Places this BaseWidget tile in the first free 2D gap and reveals it on interactive add."""
        if not self._tile_placed:
            self._tile_placed = True
            self.pack_propagate(False)
            self.grid_propagate(False)

            siblings = [
                w for w in self.master.winfo_children()
                if isinstance(w, BaseWidget) and w is not self and w.winfo_exists()
            ]
            self._tile_x, self._tile_y = self._find_first_free_spot(siblings)

            self.place(x=self._tile_x, y=self._tile_y)
            self._install_drag_and_resize_handles()
            self._update_canvas_height(allow_shrink=True)
            self.after(15, self._adopt_children_into_viewport)
            self.after(35, self._reveal_spawned_tile)
            return

        super().pack(*args, **kwargs)
        self.after(15, self._adopt_children_into_viewport)

    def _install_drag_and_resize_handles(self):
        self.drag_handle = ctk.CTkLabel(
            self,
            text="⠿",
            font=("Consolas", 16, "bold"),
            text_color="#888888",
            width=18,
            height=18,
            cursor="fleur",
        )
        self.drag_handle.place(x=3, y=2)

        for target in (self.drag_handle, self):
            target.bind("<ButtonPress-1>", self._on_drag_start)
            target.bind("<B1-Motion>", self._on_drag_motion)
            target.bind("<ButtonRelease-1>", self._on_drag_end)

        self.resize_grip = ctk.CTkLabel(
            self,
            text="◢",
            font=("Consolas", 13),
            text_color="#888888",
            width=16,
            height=16,
            cursor="size_nw_se",
        )
        self.resize_grip.place(relx=1.0, rely=1.0, x=-2, y=-2, anchor="se")
        self.resize_grip.bind("<ButtonPress-1>", self._on_resize_start)
        self.resize_grip.bind("<B1-Motion>", self._on_resize_motion)

        self.after(25, self._lift_handles)

    def _lift_handles(self):
        if self.winfo_exists():
            self.drag_handle.lift()
            self.resize_grip.lift()

    # --- DRAG & AUTO-SCROLL IMPLEMENTATION ---
    def _stop_auto_scroll(self):
        if self._auto_scroll_job is not None:
            try:
                self.after_cancel(self._auto_scroll_job)
            except Exception:
                pass
            self._auto_scroll_job = None

    def _on_drag_start(self, event):
        self.lift()
        self._lift_handles()
        self._is_dragging = True

        p_canvas = self._get_workspace_canvas()
        if p_canvas is not None and p_canvas.winfo_exists():
            vp_x = self.winfo_pointerx() - p_canvas.winfo_rootx()
            vp_y = self.winfo_pointery() - p_canvas.winfo_rooty()
            ptr_log_x = self._unscale_px(p_canvas.canvasx(vp_x))
            ptr_log_y = self._unscale_px(p_canvas.canvasy(vp_y))
            self._drag_offset_x = ptr_log_x - self._tile_x
            self._drag_offset_y = ptr_log_y - self._tile_y
        else:
            self._drag_offset_x = self._unscale_px(event.x_root) - self._tile_x
            self._drag_offset_y = self._unscale_px(event.y_root) - self._tile_y

    def _move_tile_to_pointer(self):
        if not self._is_dragging or not self.winfo_exists():
            return

        p_canvas = self._get_workspace_canvas()
        if p_canvas is not None and p_canvas.winfo_exists():
            vp_x = self.winfo_pointerx() - p_canvas.winfo_rootx()
            vp_y = self.winfo_pointery() - p_canvas.winfo_rooty()
            ptr_log_x = self._unscale_px(p_canvas.canvasx(vp_x))
            ptr_log_y = self._unscale_px(p_canvas.canvasy(vp_y))
        else:
            ptr_log_x = self._unscale_px(self.winfo_pointerx())
            ptr_log_y = self._unscale_px(self.winfo_pointery())

        raw_x = ptr_log_x - self._drag_offset_x
        raw_y = ptr_log_y - self._drag_offset_y
        new_x = max(10, round(raw_x / self.GRID_SNAP) * self.GRID_SNAP)
        new_y = max(10, round(raw_y / self.GRID_SNAP) * self.GRID_SNAP)

        if new_x != self._tile_x or new_y != self._tile_y:
            self._tile_x = int(new_x)
            self._tile_y = int(new_y)
            self.place(x=self._tile_x, y=self._tile_y)
            self._update_canvas_height(allow_shrink=False)

    def _compute_auto_scroll_delta_px(self) -> float:
        """Returns signed physical pixel step (<0 up, >0 down, 0 none) when dragging near viewport edges."""
        if not self._is_dragging or not self.winfo_exists():
            return 0.0
        p_canvas = self._get_workspace_canvas()
        if p_canvas is None or not p_canvas.winfo_exists():
            return 0.0

        vp_h = p_canvas.winfo_height()
        if vp_h <= 40:
            return 0.0

        vp_y = self.winfo_pointery() - p_canvas.winfo_rooty()
        margin_px = max(24.0, float(self._scale_px(self.AUTO_SCROLL_MARGIN)))
        max_step_px = max(8.0, float(self._scale_px(self.AUTO_SCROLL_MAX_STEP)))

        top_frac, bot_frac = p_canvas.yview()

        if vp_y < margin_px and top_frac > 0.0:
            ratio = min(1.8, max(0.15, (margin_px - vp_y) / margin_px))
            return -max_step_px * ratio

        if vp_y > (vp_h - margin_px):
            if bot_frac < 1.0 or self._scale_px(self._tile_y + self._tile_h + 40) > vp_h:
                ratio = min(1.8, max(0.15, (vp_y - (vp_h - margin_px)) / margin_px))
                return max_step_px * ratio

        return 0.0

    def _auto_scroll_tick(self):
        self._auto_scroll_job = None
        if not self._is_dragging or not self.winfo_exists():
            return

        delta_px = self._compute_auto_scroll_delta_px()
        if delta_px == 0.0:
            return

        p_canvas = self._get_workspace_canvas()
        if p_canvas is not None and p_canvas.winfo_exists():
            if delta_px > 0:
                self._move_tile_to_pointer()

            top_frac, bot_frac = p_canvas.yview()
            vis_frac = bot_frac - top_frac
            total_h = float(getattr(self.master, "_tile_spacer_h", 0))
            if total_h <= 0 and vis_frac > 0:
                total_h = p_canvas.winfo_height() / vis_frac

            if total_h > 0 and vis_frac < 1.0:
                new_top = max(0.0, min(1.0 - vis_frac, top_frac + (delta_px / total_h)))
                if abs(new_top - top_frac) > 1e-6:
                    p_canvas.yview_moveto(new_top)
                    self._move_tile_to_pointer()

        self._auto_scroll_job = self.after(self.AUTO_SCROLL_INTERVAL, self._auto_scroll_tick)

    def _on_drag_motion(self, event):
        if not self._is_dragging or not self.winfo_exists():
            return
        self._move_tile_to_pointer()
        if self._compute_auto_scroll_delta_px() != 0.0 and self._auto_scroll_job is None:
            self._auto_scroll_job = self.after(self.AUTO_SCROLL_INTERVAL, self._auto_scroll_tick)

    def _on_drag_end(self, event=None):
        if not self._is_dragging:
            return
        self._is_dragging = False
        self._stop_auto_scroll()
        if self.winfo_exists():
            self._update_canvas_height(allow_shrink=True)

    # --- RESIZE & WORKSPACE BOUNDS ---
    def _on_resize_start(self, event):
        self.lift()
        self._lift_handles()
        self._resize_start_x = event.x_root
        self._resize_start_y = event.y_root
        self._resize_start_w = self._tile_w
        self._resize_start_h = self._tile_h

    def _on_resize_motion(self, event):
        dx = self._unscale_px(event.x_root - self._resize_start_x)
        dy = self._unscale_px(event.y_root - self._resize_start_y)
        new_w = max(200, round((self._resize_start_w + dx) / self.GRID_SNAP) * self.GRID_SNAP)
        new_h = max(80, round((self._resize_start_h + dy) / self.GRID_SNAP) * self.GRID_SNAP)
        if new_w != self._tile_w or new_h != self._tile_h:
            self._tile_w = int(new_w)
            self._tile_h = int(new_h)
            self.configure(width=self._tile_w, height=self._tile_h)
            self._lift_handles()
            self._check_orientation()
            self._on_viewport_configure()
            self._update_canvas_height(allow_shrink=True)

    def set_tile_size(self, w=None, h=None):
        if w is not None:
            self._tile_w = int(w)
        if h is not None:
            self._tile_h = int(h)
        self.configure(width=self._tile_w, height=self._tile_h)
        self._lift_handles()
        self._on_viewport_configure()
        self._update_canvas_height(allow_shrink=True)

    def _update_canvas_height(self, allow_shrink=True):
        """Synchronizes CTkScrollableFrame physical height and scrollregion with placed tiles."""
        if not self.master or not self.master.winfo_exists():
            return

        siblings = [
            w for w in self.master.winfo_children()
            if isinstance(w, BaseWidget) and w.winfo_exists()
        ]
        max_logical_bottom = max((w._tile_y + w._tile_h for w in siblings), default=400)
        desired_phys_h = self._scale_px(max_logical_bottom + 80)

        p_canvas = self._get_workspace_canvas()
        vp_h = p_canvas.winfo_height() if (p_canvas is not None and p_canvas.winfo_height() > 50) else self._scale_px(600)
        target_phys_h = max(vp_h, desired_phys_h)

        try:
            master_bg = self.master.cget("bg")
        except Exception:
            master_bg = "#2b2b2b"

        try:
            spacer = getattr(self.master, "_tile_spacer", None)
            if spacer is None or not spacer.winfo_exists():
                self.master.pack_propagate(True)
                spacer = tk.Frame(
                    self.master,
                    width=1,
                    height=target_phys_h,
                    bg=master_bg,
                    highlightthickness=0,
                    bd=0,
                )
                spacer.pack(side="top", anchor="nw")
                spacer.lower()
                self.master._tile_spacer = spacer
                self.master._tile_spacer_h = 0

            prev_h = getattr(self.master, "_tile_spacer_h", 0)
            if not allow_shrink and target_phys_h < prev_h:
                target_phys_h = prev_h

            if target_phys_h != prev_h:
                self.master._tile_spacer_h = target_phys_h
                spacer.configure(height=target_phys_h, bg=master_bg)

                if p_canvas is not None and p_canvas.winfo_exists():
                    win_id = getattr(self.master, "_create_window_id", None)
                    if win_id is not None:
                        p_canvas.itemconfigure(win_id, height=target_phys_h)
                    cw = max(1, p_canvas.winfo_width())
                    p_canvas.configure(scrollregion=(0, 0, cw, target_phys_h))
                    if target_phys_h <= vp_h:
                        p_canvas.yview_moveto(0.0)
        except Exception:
            pass

    def destroy(self):
        self._is_dragging = False
        self._stop_auto_scroll()
        master = self.master
        super().destroy()
        if master is not None and master.winfo_exists():
            remaining = [w for w in master.winfo_children() if isinstance(w, BaseWidget) and w.winfo_exists()]
            if remaining:
                remaining[0]._update_canvas_height(allow_shrink=True)
            else:
                spacer = getattr(master, "_tile_spacer", None)
                if spacer is not None and spacer.winfo_exists():
                    spacer.configure(height=100)
                    master._tile_spacer_h = 100

    def get_geometry_state(self):
        return {
            "x": int(self._tile_x),
            "y": int(self._tile_y),
            "w": int(self._tile_w),
            "h": int(self._tile_h),
        }

    def set_geometry_state(self, state):
        # Suppress spawn auto-scroll when restoring layouts from JSON
        self._auto_scroll_on_spawn = False
        if "x" in state and "y" in state:
            self._tile_x = int(state["x"])
            self._tile_y = int(state["y"])
            self.place(x=self._tile_x, y=self._tile_y)
        if "w" in state and "h" in state:
            self._tile_w = int(state["w"])
            self._tile_h = int(state["h"])
            self.configure(width=self._tile_w, height=self._tile_h)
        self._lift_handles()
        self._update_canvas_height(allow_shrink=True)
        self.after(20, self._on_viewport_configure)

    def _get_elem_bytes(self) -> int:
        if hasattr(self, "var_type"):
            vt = self.var_type.get()
            return 1 if "8" in vt else (2 if "16" in vt else 4)
        if hasattr(self, "word_size"):
            ws = self.word_size.get()
            return 1 if ws == "8" else (2 if ws == "16" else 4)
        if hasattr(self, "wp_len"):
            try:
                return max(1, int(self.wp_len.get()))
            except ValueError:
                return 4
        return 4

    def resolve_address_plan(self, addr_str: str, elem_bytes: int = None):
        if elem_bytes is None:
            elem_bytes = self._get_elem_bytes()
        return resolve_c_address_plan(
            addr_str,
            symbol_table=self.app.symbol_table,
            var_symbols=self.app.var_symbols,
            func_symbols=self.app.func_symbols,
            elem_bytes=elem_bytes,
            lst_table=self.app.lst_table,
        )

    def resolve_target_addr(self, addr_str: str, elem_bytes: int = None):
        if elem_bytes is None:
            elem_bytes = self._get_elem_bytes()
        return resolve_array_or_symbol(
            addr_str,
            symbol_table=self.app.symbol_table,
            var_symbols=self.app.var_symbols,
            func_symbols=self.app.func_symbols,
            elem_bytes=elem_bytes,
            lst_table=self.app.lst_table,
        )

    def get_resolved_addr(self, addr_str):
        addr, _ = self.resolve_target_addr(addr_str)
        return addr

class VarSlider(BaseWidget):
    # --- WRITE SLIDER WIDGET ---
    def __init__(self, parent, app):
        super().__init__(parent, corner_radius=10, border_width=2, border_color="#2E7D32")
        self.app = app
        self.pack(fill="x", pady=10, padx=10)

        self.var_name = ctk.StringVar(value="motor_speed")
        self.var_type = ctk.StringVar(value="uint32")
        self.min_val = ctk.StringVar(value="0")
        self.max_val = ctk.StringVar(value="255")
        self.slider_timer = None

        config_frame = ctk.CTkFrame(self, fg_color="transparent")
        config_frame.pack(fill="x", padx=10, pady=(4, 4))

        ctk.CTkLabel(config_frame, text="Write | Addr/Name:").grid(row=0, column=0, padx=5)
        ctk.CTkEntry(config_frame, textvariable=self.var_name, width=140).grid(row=0, column=1, padx=5)

        ctk.CTkLabel(config_frame, text="Type:").grid(row=0, column=2, padx=5)
        ctk.CTkComboBox(
            config_frame,
            variable=self.var_type,
            values=["uint8", "uint16", "uint32", "int8", "int16", "int32"],
            width=85,
        ).grid(row=0, column=3, padx=5)

        ctk.CTkLabel(config_frame, text="Min:").grid(row=0, column=4, padx=5)
        ctk.CTkEntry(config_frame, textvariable=self.min_val, width=60).grid(row=0, column=5, padx=5)

        ctk.CTkLabel(config_frame, text="Max:").grid(row=0, column=6, padx=5)
        ctk.CTkEntry(config_frame, textvariable=self.max_val, width=60).grid(row=0, column=7, padx=5)

        ctk.CTkButton(config_frame, text="Apply", width=60, command=self.update_config).grid(row=0, column=8, padx=10)
        ctk.CTkButton(config_frame, text="X", width=30, fg_color="#C62828", hover_color="#b71c1c", command=self.destroy).grid(row=0, column=9, padx=5)

        self.current_val_label = ctk.CTkLabel(self, text="Target Value: 0", font=("Consolas", 14, "bold"), text_color="#4CAF50")
        self.current_val_label.pack(pady=(2, 0))

        self.slider = ctk.CTkSlider(self, from_=0, to=255)
        self.slider.pack(fill="x", padx=15, pady=(4, 10))
        self.slider.configure(command=self.on_slider_change)
        self.slider.set(0)

    def update_config(self):
        try:
            min_v = int(self.min_val.get())
            max_v = int(self.max_val.get())
            if min_v >= max_v:
                max_v = min_v + 1
                self.max_val.set(str(max_v))
            self.slider.configure(from_=min_v, to=max_v)
            self.current_val_label.configure(text=f"Target Value: {int(self.slider.get())}")
        except ValueError:
            self.app.log_msg("ERROR: Min and Max must be valid integers.")

    def on_slider_change(self, val):
        if getattr(self, "_syncing", False) or not self.winfo_exists():
            return
        int_val = int(val)
        self.current_val_label.configure(text=f"Target Value: {int_val}")

        if self.slider_timer:
            self.after_cancel(self.slider_timer)
        self.slider_timer = self.after(200, lambda: self.execute_write(int_val))

    def execute_write(self, value):
        if not self.winfo_exists():
            return
        name = self.var_name.get()
        addr = self.get_resolved_addr(name)
        if not addr:
            self.app.log_msg(f"Wait: '{name}' is not a valid map symbol or hex address!")
            return

        v_type = self.var_type.get()
        if value < 0:
            bits = 8 if "8" in v_type else (16 if "16" in v_type else 32)
            value = (1 << bits) + value

        cmd_map = {"8": "mwb", "16": "mwh", "32": "mww"}
        mem_cmd = cmd_map.get(v_type.replace("uint", "").replace("int", ""), "mww")
        hex_val = hex(value)

        def _write_task():
            with self.app.jtag_lock:
                if getattr(self.app, "abort_transfers", False):
                    return
                try:
                    with OpenOCDSession(timeout=2.0) as ocd:
                        state = ocd.send("[target current] curstate")
                        was_running = "running" in state
                        if was_running:
                            ocd.send("halt; wait_halt")
                        ocd.send(f"{mem_cmd} {addr} {hex_val}")
                        if was_running and not self.app.target_halted_at_bp:
                            ocd.send("resume")
                        self.after(0, lambda: self.app.log_msg(f"Wrote {value} ({hex_val}) to {name}"))
                except Exception as e:
                    self.after(0, lambda: self.app.log_msg(f"Write ERROR: {str(e)}"))

        threading.Thread(target=_write_task, daemon=True).start()

    def get_sync_requests(self):
        name = self.var_name.get().strip()
        addr = self.get_resolved_addr(name)
        if not addr:
            self.app.log_msg(f"Sync Skip: '{name}' is not a valid map symbol or hex address.")
            return []
        v_type = self.var_type.get()
        mem_cmd = "mdb" if "8" in v_type else ("mdh" if "16" in v_type else "mdw")
        return [(addr, mem_cmd)]

    def apply_sync_results(self, raw_map: dict):
        name = self.var_name.get().strip()
        addr = self.get_resolved_addr(name)
        v_type = self.var_type.get()
        mem_cmd = "mdb" if "8" in v_type else ("mdh" if "16" in v_type else "mdw")
        raw_u32 = raw_map.get((addr, mem_cmd))
        if raw_u32 is None or not self.winfo_exists():
            return

        val = int(decode_ocd_word(raw_u32, v_type))
        if self.slider_timer:
            self.after_cancel(self.slider_timer)
            self.slider_timer = None

        try:
            min_v = int(self.min_val.get())
        except ValueError:
            min_v = 0
        try:
            max_v = int(self.max_val.get())
        except ValueError:
            max_v = 255

        bounds_changed = False
        if val < min_v:
            min_v = val
            self.min_val.set(str(min_v))
            bounds_changed = True
        if val > max_v:
            max_v = val
            self.max_val.set(str(max_v))
            bounds_changed = True
        if min_v >= max_v:
            max_v = min_v + 1
            self.max_val.set(str(max_v))
            bounds_changed = True

        self._syncing = True
        try:
            self.slider.configure(from_=min_v, to=max_v)
            self.slider.set(val)
            self.current_val_label.configure(text=f"Target Value: {val}")
        finally:
            self._syncing = False

        if bounds_changed:
            self.app.log_msg(
                f"Sync Note: Expanded '{name}' slider range to [{min_v}, {max_v}] to fit target value {val}."
            )

    def get_state(self):
        return {
            "widget_type": "write",
            "var_name": self.var_name.get(),
            "var_type": self.var_type.get(),
            "min_val": self.min_val.get(),
            "max_val": self.max_val.get(),
            "slider_val": int(self.slider.get()),
        }

    def set_state(self, state):
        self.var_name.set(state.get("var_name", "motor_speed"))
        self.var_type.set(state.get("var_type", "uint32"))
        self.min_val.set(state.get("min_val", "0"))
        self.max_val.set(state.get("max_val", "255"))
        self.update_config()
        if "slider_val" in state:
            try:
                s_val = int(state["slider_val"])
                self.slider.set(s_val)
                self.current_val_label.configure(text=f"Target Value: {s_val}")
            except (ValueError, TypeError):
                pass


class EnumSelectorWidget(BaseWidget):
    # --- DISCRETE VALUE / CHOICE SWITCHER WIDGET ---
    def __init__(self, parent, app):
        super().__init__(parent, corner_radius=10, border_width=2, border_color="#3F51B5")
        self.app = app
        self.pack(fill="x", pady=10, padx=10)

        self.var_name = ctk.StringVar(value="operating_mode")
        self.var_type = ctk.StringVar(value="uint32")

        self.choices_str = ctk.StringVar(value="OFF:0, ON:1")
        self.current_selection = ctk.StringVar(value="OFF")

        config_frame = ctk.CTkFrame(self, fg_color="transparent")
        config_frame.pack(fill="x", padx=10, pady=(4, 4))

        ctk.CTkLabel(config_frame, text="Choice | Addr/Name:").grid(row=0, column=0, padx=5)
        ctk.CTkEntry(config_frame, textvariable=self.var_name, width=140).grid(row=0, column=1, padx=5)

        ctk.CTkLabel(config_frame, text="Type:").grid(row=0, column=2, padx=5)
        ctk.CTkComboBox(
            config_frame,
            variable=self.var_type,
            values=["uint8", "uint16", "uint32", "int8", "int16", "int32", "float"],
            width=85,
        ).grid(row=0, column=3, padx=5)

        ctk.CTkButton(config_frame, text="X", width=30, fg_color="#C62828", hover_color="#b71c1c", command=self.destroy).grid(row=0, column=4, padx=10)

        choices_frame = ctk.CTkFrame(self, fg_color="transparent")
        choices_frame.pack(fill="x", padx=10, pady=(0, 4))

        ctk.CTkLabel(choices_frame, text="Values [Label:Val, ...]:").pack(side="left", padx=5)
        self.choices_entry = ctk.CTkEntry(choices_frame, textvariable=self.choices_str, width=260)
        self.choices_entry.pack(side="left", padx=5, fill="x", expand=True)
        ctk.CTkButton(choices_frame, text="Set Choices", width=95, command=self.rebuild_buttons).pack(side="left", padx=5)

        self.btn_container = ctk.CTkFrame(self, fg_color="#1E1E1E", corner_radius=6)
        self.btn_container.pack(fill="x", padx=15, pady=(4, 10))

        self.parsed_choices = {}
        self.segmented_btn = None
        self.rebuild_buttons()

    def rebuild_buttons(self):
        raw = self.choices_str.get()
        self.parsed_choices.clear()

        for pair in raw.split(","):
            if ":" in pair:
                label, val_str = pair.split(":", 1)
                label = label.strip()
                val_str = val_str.strip()
                try:
                    if "." in val_str or (val_str.lower().endswith("f") and not val_str.lower().startswith("0x")):
                        val = float(val_str.lower().rstrip("f"))
                    elif val_str.lower().startswith("0x"):
                        val = int(val_str, 16)
                    else:
                        val = int(val_str)
                    self.parsed_choices[label] = val
                except ValueError:
                    pass

        if not self.parsed_choices:
            self.parsed_choices = {"OFF": 0, "ON": 1}

        if self.segmented_btn:
            self.segmented_btn.destroy()

        labels = list(self.parsed_choices.keys())
        if self.current_selection.get() not in labels:
            self.current_selection.set(labels[0])

        self.segmented_btn = ctk.CTkSegmentedButton(
            self.btn_container,
            values=labels,
            variable=self.current_selection,
            command=self.on_choice_selected,
        )
        self.segmented_btn.pack(fill="x", padx=10, pady=8)
        self.after(20, self._on_viewport_configure)

    def on_choice_selected(self, label):
        if getattr(self, "_syncing", False) or not self.winfo_exists():
            return
        val = self.parsed_choices.get(label)
        if val is not None:
            self.execute_write(val)

    def execute_write(self, value):
        if not self.winfo_exists():
            return
        name = self.var_name.get()
        addr = self.get_resolved_addr(name)
        if not addr:
            self.app.log_msg(f"Wait: '{name}' is not a valid map symbol or hex address!")
            return

        v_type = self.var_type.get()
        if v_type == "float":
            try:
                packed = struct.pack("<f", float(value))
                int_val = struct.unpack("<I", packed)[0]
                hex_val = f"0x{int_val:08X}"
                mem_cmd = "mww"
            except Exception as e:
                self.app.log_msg(f"Float Write ERROR: {e}")
                return
        else:
            int_val = int(value)
            if int_val < 0:
                bits = 8 if "8" in v_type else (16 if "16" in v_type else 32)
                int_val = (1 << bits) + int_val

            cmd_map = {"8": "mwb", "16": "mwh", "32": "mww"}
            mem_cmd = cmd_map.get(v_type.replace("uint", "").replace("int", ""), "mww")
            hex_val = hex(int_val)

        def _write_task():
            with self.app.jtag_lock:
                if getattr(self.app, "abort_transfers", False):
                    return
                try:
                    with OpenOCDSession(timeout=2.0) as ocd:
                        state = ocd.send("[target current] curstate")
                        was_running = "running" in state
                        if was_running:
                            ocd.send("halt; wait_halt")
                        ocd.send(f"{mem_cmd} {addr} {hex_val}")
                        if was_running and not self.app.target_halted_at_bp:
                            ocd.send("resume")
                        self.after(
                            0,
                            lambda: self.app.log_msg(
                                f"Choice Write: set '{name}' to {self.current_selection.get()} ({hex_val})"
                            ),
                        )
                except Exception as e:
                    self.after(0, lambda: self.app.log_msg(f"Choice Write ERROR: {str(e)}"))

        threading.Thread(target=_write_task, daemon=True).start()

    def get_sync_requests(self):
        name = self.var_name.get().strip()
        addr = self.get_resolved_addr(name)
        if not addr:
            self.app.log_msg(f"Sync Skip: '{name}' is not a valid map symbol or hex address.")
            return []
        v_type = self.var_type.get()
        mem_cmd = "mdw" if v_type == "float" else ("mdb" if "8" in v_type else ("mdh" if "16" in v_type else "mdw"))
        return [(addr, mem_cmd)]

    def apply_sync_results(self, raw_map: dict):
        name = self.var_name.get().strip()
        addr = self.get_resolved_addr(name)
        v_type = self.var_type.get()
        mem_cmd = "mdw" if v_type == "float" else ("mdb" if "8" in v_type else ("mdh" if "16" in v_type else "mdw"))
        raw_u32 = raw_map.get((addr, mem_cmd))
        if raw_u32 is None or not self.winfo_exists():
            return

        val = decode_ocd_word(raw_u32, v_type)
        matched_label = None
        for lbl, c_val in self.parsed_choices.items():
            if v_type == "float":
                if abs(float(val) - float(c_val)) <= max(1e-6, 1e-5 * abs(float(c_val))):
                    matched_label = lbl
                    break
            else:
                if int(val) == int(c_val):
                    matched_label = lbl
                    break

        self._syncing = True
        try:
            if matched_label is not None:
                self.current_selection.set(matched_label)
            else:
                self.current_selection.set("")
                disp = f"{val:.4g}" if v_type == "float" else str(val)
                self.app.log_msg(
                    f"Sync Warning: '{name}' = {disp} on target does not match any choice in [{self.choices_str.get()}]."
                )
        finally:
            self._syncing = False

    def get_state(self):
        return {
            "widget_type": "enum_selector",
            "var_name": self.var_name.get(),
            "var_type": self.var_type.get(),
            "choices_str": self.choices_str.get(),
            "current_selection": self.current_selection.get(),
        }

    def set_state(self, state):
        self.var_name.set(state.get("var_name", "operating_mode"))
        self.var_type.set(state.get("var_type", "uint32"))
        self.choices_str.set(state.get("choices_str", "OFF:0, ON:1"))
        self.rebuild_buttons()
        sel = state.get("current_selection")
        if sel in self.parsed_choices:
            self.current_selection.set(sel)


MONITOR_FORMATS = ["Dec", "Hex", "Bin", "Oct", "Float"]
BITFIELD_FORMATS = ["Dec+Hex", "Dec", "Hex", "Bin"]


def format_monitor_word(
    raw_val: int,
    bits: int = 32,
    is_signed: bool = False,
    fmt: str = "Dec",
    frac_bits: int = 0,
    group_bin: bool = True,
) -> str:
    """Formats a raw 8/16/32-bit word independently of its C data type."""
    if raw_val is None:
        return "---"
    word = int(raw_val) & ((1 << bits) - 1)

    if fmt == "Hex":
        digits = max(1, (bits + 3) // 4)
        return f"0x{word:0{digits}X}"

    if fmt == "Bin":
        b_str = f"{word:0{bits}b}"
        if group_bin and bits > 4:
            rem = bits % 4
            parts = ([b_str[:rem]] if rem else []) + [
                b_str[i : i + 4] for i in range(rem, bits, 4)
            ]
            return "0b" + "_".join(parts)
        return "0b" + b_str

    if fmt == "Oct":
        digits = max(1, (bits + 2) // 3)
        return f"0o{word:0{digits}o}"

    if fmt == "Float":
        if bits == 32:
            try:
                f_val = struct.unpack("<f", struct.pack("<I", word))[0]
                return f"{f_val:.6g}"
            except Exception:
                return "NaN"
        if bits == 16:
            try:
                f_val = struct.unpack("<e", struct.pack("<H", word))[0]
                return f"{f_val:.5g}"
            except Exception:
                return "NaN"
        return "N/A (8b)"

    # Default: "Dec" (signed/unsigned integer or fixed-point Q-format)
    val = word - (1 << bits) if (is_signed and (word & (1 << (bits - 1)))) else word
    if frac_bits > 0:
        num = val / (1 << frac_bits)
        return f"{num:.6f}".rstrip("0").rstrip(".") or "0"
    return str(val)


class ReadMonitor(BaseWidget):
    # --- SINGLE VARIABLE READ, PLOT, INDEPENDENT FORMAT & DYNAMIC BITFIELD WIDGET ---
    SUPPORTS_PORTRAIT = True
    MAX_AUTO_TILE_H_LANDSCAPE = 580
    MAX_AUTO_TILE_H_PORTRAIT = 740

    def __init__(self, parent, app):
        super().__init__(parent, corner_radius=10, border_width=2, border_color="#0277BD")
        self.app = app
        self.pack(fill="x", pady=10, padx=10)

        self.var_name = ctk.StringVar(value="status_flags")
        self.var_type = ctk.StringVar(value="uint32")
        self.display_fmt = ctk.StringVar(value="Dec")
        self.bf_display_fmt = ctk.StringVar(value="Dec+Hex")
        self.frac_bits = ctk.StringVar(value="0")
        self.auto_poll = ctk.BooleanVar(value=False)
        self.poll_interval = ctk.StringVar(value="500")
        self.show_bitfields = ctk.BooleanVar(value=False)
        self.num_bitfields = ctk.StringVar(value="4")

        self.show_plot = ctk.BooleanVar(value=False)
        self.plot_buffer_size = ctk.StringVar(value="100")
        self.auto_scale = ctk.BooleanVar(value=True)
        self.y_min = ctk.StringVar(value="-10")
        self.y_max = ctk.StringVar(value="100")

        self.x_data = deque(maxlen=100)
        self.y_data = deque(maxlen=100)
        self._sample_idx = 0

        self._busy = False
        self._poll_timer = None
        self._poll_start_time = 0.0
        self._plot_synced = False
        self._sync_gen = 0
        self._last_logged_array_res = None
        self._last_raw_val = None
        self._bf_count_timer = None
        self._bf_backup = {}

        # --- TOP CONFIG CONTROLS ---
        self.config_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.config_frame.pack(fill="x", padx=10, pady=(4, 4))

        self.lbl_title = ctk.CTkLabel(self.config_frame, text="Read | Addr/Name:")
        self.name_entry = ctk.CTkEntry(self.config_frame, textvariable=self.var_name, width=122)
        self.name_entry.bind("<Return>", lambda e: self._on_name_submitted())

        self.lbl_type = ctk.CTkLabel(self.config_frame, text="Type:")
        self.type_combo = ctk.CTkComboBox(
            self.config_frame,
            variable=self.var_type,
            values=["uint8", "uint16", "uint32", "int8", "int16", "int32"],
            width=82,
            command=self._on_type_changed,
        )

        self.lbl_fmt = ctk.CTkLabel(self.config_frame, text="Fmt:")
        self.fmt_combo = ctk.CTkComboBox(
            self.config_frame,
            variable=self.display_fmt,
            values=MONITOR_FORMATS,
            width=72,
            command=self._on_format_changed,
        )

        self.lbl_frac = ctk.CTkLabel(self.config_frame, text="Frac:")
        self.frac_entry = ctk.CTkEntry(self.config_frame, textvariable=self.frac_bits, width=35)
        self.frac_entry.bind("<Return>", lambda e: self._on_format_changed())
        self.frac_entry.bind("<FocusOut>", lambda e: self._on_format_changed())

        self.chk_bf = ctk.CTkCheckBox(
            self.config_frame, text="Bitfields", variable=self.show_bitfields, command=self.toggle_bitfields
        )
        self.chk_plot = ctk.CTkCheckBox(
            self.config_frame, text="Plot", variable=self.show_plot, command=self.toggle_plot
        )
        self.btn_close = ctk.CTkButton(
            self.config_frame, text="X", width=30, fg_color="#C62828", hover_color="#b71c1c", command=self.destroy
        )

        # --- READOUT & POLL CONTROLS ---
        self.display_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.display_frame.pack(fill="x", padx=15, pady=(4, 8))

        self.value_label = ctk.CTkLabel(
            self.display_frame, text="0", font=("Consolas", 20, "bold"), width=120, anchor="w"
        )
        self.progress = ctk.CTkProgressBar(self.display_frame)
        self.progress.set(0)

        self.ms_entry = ctk.CTkEntry(self.display_frame, textvariable=self.poll_interval, width=50)
        self.lbl_ms = ctk.CTkLabel(self.display_frame, text="ms")
        self.sw_auto = ctk.CTkSwitch(
            self.display_frame, text="Auto", variable=self.auto_poll, command=self.toggle_poll
        )
        self.btn_read = ctk.CTkButton(self.display_frame, text="Read Now", width=80, command=self.execute_read)

        # --- DYNAMIC BITFIELD UI ---
        self.bf_frame = ctk.CTkFrame(self, fg_color="#1E1E1E", corner_radius=5)

        self.bf_ctrl_frame = ctk.CTkFrame(self.bf_frame, fg_color="transparent")
        self.bf_ctrl_frame.pack(fill="x", padx=8, pady=(6, 4))

        self.lbl_num_bf = ctk.CTkLabel(
            self.bf_ctrl_frame, text="Num Bitfields:", font=("Consolas", 11, "bold"), text_color="#80DEEA"
        )
        self.btn_bf_dec = ctk.CTkButton(
            self.bf_ctrl_frame,
            text="-",
            width=26,
            height=24,
            fg_color="#37474F",
            hover_color="#263238",
            command=lambda: self._step_num_bitfields(-1),
        )
        self.ent_num_bf = ctk.CTkEntry(
            self.bf_ctrl_frame, textvariable=self.num_bitfields, width=44, height=24, justify="center"
        )
        self.ent_num_bf.bind("<Return>", lambda e: self._commit_num_bitfields(clamp_entry=True))
        self.ent_num_bf.bind("<FocusOut>", lambda e: self._commit_num_bitfields(clamp_entry=True))
        self.ent_num_bf.bind("<KeyRelease>", self._on_num_bf_key_release)

        self.btn_bf_inc = ctk.CTkButton(
            self.bf_ctrl_frame,
            text="+",
            width=26,
            height=24,
            fg_color="#37474F",
            hover_color="#263238",
            command=lambda: self._step_num_bitfields(1),
        )
        self.lbl_bf_max = ctk.CTkLabel(
            self.bf_ctrl_frame, text="(1..32)", font=("Consolas", 11), text_color="#888888"
        )
        self.lbl_bf_fmt = ctk.CTkLabel(
            self.bf_ctrl_frame, text="BF Fmt:", font=("Consolas", 11), text_color="#B0BEC5"
        )
        self.bf_fmt_combo = ctk.CTkComboBox(
            self.bf_ctrl_frame,
            variable=self.bf_display_fmt,
            values=BITFIELD_FORMATS,
            width=88,
            height=24,
            command=lambda _c: self._refresh_cached_bitfields(),
        )
        self.btn_bf_autofill = ctk.CTkButton(
            self.bf_ctrl_frame,
            text="Fill 0..N-1",
            width=82,
            height=24,
            fg_color="#455A64",
            hover_color="#37474F",
            command=self._autofill_sequential_bits,
        )

        self.bf_rows_frame = ctk.CTkFrame(self.bf_frame, fg_color="transparent")
        self.bf_rows_frame.pack(fill="x", padx=4, pady=(0, 6))

        for w in (self.bf_frame, self.bf_ctrl_frame, self.bf_rows_frame, self.lbl_num_bf, self.lbl_bf_max, self.lbl_bf_fmt):
            w.bind("<MouseWheel>", self._on_tile_mousewheel, add="+")

        self.bitfield_rows = []
        self._set_bitfield_row_count(4, resize_tile=False)

        # --- PLOT UI ---
        self.plot_frame = ctk.CTkFrame(self, fg_color="#242424", corner_radius=5)

        self.plot_ctrl_frame = ctk.CTkFrame(self.plot_frame, fg_color="transparent")
        self.plot_ctrl_frame.pack(fill="x", padx=8, pady=(5, 2))

        self.lbl_buf = ctk.CTkLabel(self.plot_ctrl_frame, text="Buffer:")
        self.ent_buf = ctk.CTkEntry(self.plot_ctrl_frame, textvariable=self.plot_buffer_size, width=50)
        self.chk_autoscale = ctk.CTkCheckBox(
            self.plot_ctrl_frame, text="Auto-Y", variable=self.auto_scale, width=65, command=self.update_plot_visuals
        )
        self.lbl_ymin = ctk.CTkLabel(self.plot_ctrl_frame, text="Y-Min:")
        self.ent_ymin = ctk.CTkEntry(self.plot_ctrl_frame, textvariable=self.y_min, width=50)
        self.lbl_ymax = ctk.CTkLabel(self.plot_ctrl_frame, text="Y-Max:")
        self.ent_ymax = ctk.CTkEntry(self.plot_ctrl_frame, textvariable=self.y_max, width=50)
        self.btn_clear = ctk.CTkButton(
            self.plot_ctrl_frame, text="Clear", width=56, fg_color="#555555", command=self.clear_plot
        )

        self.fig = Figure(figsize=(5.5, 2.0), dpi=100)
        self.fig.patch.set_facecolor("#242424")

        self.ax = self.fig.add_subplot(111)
        self.ax.set_facecolor("#1E1E1E")
        self.ax.tick_params(colors="white", labelsize=8)
        for spine in self.ax.spines.values():
            spine.set_color("#555555")

        (self.line,) = self.ax.plot([], [], color="#00a8ff", linewidth=1.5)

        self.canvas = FigureCanvasTkAgg(self.fig, master=self.plot_frame)
        self.canvas.get_tk_widget().pack(fill="both", expand=True, padx=8, pady=(0, 8))

        self._apply_orientation(False)

    # --- DATA WIDTH, DISPLAY FORMATTING & DYNAMIC BITFIELDS ---
    def _get_data_bits(self) -> int:
        vt = self.var_type.get()
        return 8 if "8" in vt else (16 if "16" in vt else 32)

    def _get_frac_bits(self) -> int:
        try:
            return max(0, int(self.frac_bits.get()))
        except ValueError:
            return 0

    def _get_min_content_size(self):
        is_vert = getattr(self, "_is_vertical", False) and self.SUPPORTS_PORTRAIT
        n_bf = len(self.bitfield_rows) if self.show_bitfields.get() else 0

        if is_vert:
            min_w, min_h = 260, 238
            if n_bf > 0:
                min_h += 58 + n_bf * 54
            if self.show_plot.get():
                min_h += 260
            return min_w, min_h

        min_w, min_h = 675, 115
        if n_bf > 0:
            min_h += 46 + n_bf * 32
        if self.show_plot.get():
            min_h += 230
        return min_w, min_h

    def _render_main_value(self, raw_val: int):
        """Updates value_label using the independent display_fmt without querying JTAG."""
        bits = self._get_data_bits()
        is_signed = self.var_type.get().startswith("int")
        fmt = self.display_fmt.get()
        f_bits = self._get_frac_bits()

        txt = format_monitor_word(
            raw_val,
            bits=bits,
            is_signed=is_signed,
            fmt=fmt,
            frac_bits=f_bits,
            group_bin=True,
        )

        # Auto-fit font size so 16/32-bit binary & 32-bit octal readouts stay legible without clipping
        if fmt == "Bin" and bits == 32:
            font_cfg = ("Consolas", 11, "bold")
        elif fmt == "Bin" and bits == 16:
            font_cfg = ("Consolas", 13, "bold")
        elif fmt == "Oct" and bits == 32:
            font_cfg = ("Consolas", 15, "bold")
        else:
            font_cfg = ("Consolas", 20, "bold")

        self.value_label.configure(text=txt, font=font_cfg, text_color="#DCE4EE")

    def _on_format_changed(self, _choice=None):
        """Instantly re-renders cached raw value and plot axis ticks when Fmt or Frac Bits changes."""
        if self._last_raw_val is not None:
            self._render_main_value(self._last_raw_val)
        if self.show_plot.get():
            self.update_plot_visuals()

    def _on_name_submitted(self):
        self._last_raw_val = None
        plan, _ = self.resolve_address_plan(self.var_name.get())
        if plan and plan.get("suggested_type") in ("uint8", "uint16", "uint32", "int8", "int16", "int32"):
            if self.var_type.get() != plan["suggested_type"]:
                self.var_type.set(plan["suggested_type"])
                self._on_type_changed()
                return
        self.execute_read()

    def _on_type_changed(self, _choice=None):
        max_bits = self._get_data_bits()
        self.lbl_bf_max.configure(text=f"(1..{max_bits})")

        cur_count = len(self.bitfield_rows)
        try:
            typed_count = int(self.num_bitfields.get().strip())
        except ValueError:
            typed_count = cur_count

        if cur_count > max_bits or typed_count > max_bits:
            self.num_bitfields.set(str(max_bits))
            self._set_bitfield_row_count(max_bits, resize_tile=self.show_bitfields.get())
            self.app.log_msg(
                f"ReadVar Bitfields: Clamped num_bitfields to {max_bits} (max bits for {self.var_type.get()})."
            )
        elif self._last_raw_val is not None:
            self._render_main_value(self._last_raw_val)
            if self.show_bitfields.get():
                self._update_bitfield_labels(self._last_raw_val)

        self.execute_read()

    def _step_num_bitfields(self, delta: int):
        max_bits = self._get_data_bits()
        try:
            cur = int(self.num_bitfields.get().strip())
        except ValueError:
            cur = len(self.bitfield_rows)
        new_count = max(1, min(max_bits, cur + delta))
        self.num_bitfields.set(str(new_count))
        self._set_bitfield_row_count(new_count, resize_tile=True)

    def _on_num_bf_key_release(self, _event=None):
        if self._bf_count_timer is not None:
            try:
                self.after_cancel(self._bf_count_timer)
            except Exception:
                pass
        self._bf_count_timer = self.after(250, lambda: self._commit_num_bitfields(clamp_entry=False))

    def _commit_num_bitfields(self, clamp_entry: bool = True):
        self._bf_count_timer = None
        if not self.winfo_exists():
            return

        max_bits = self._get_data_bits()
        raw_txt = self.num_bitfields.get().strip()
        try:
            requested = int(raw_txt)
        except ValueError:
            if clamp_entry:
                self.num_bitfields.set(str(len(self.bitfield_rows)))
            return

        if not clamp_entry and (requested < 1 or requested > max_bits):
            return

        clamped = max(1, min(max_bits, requested))
        if clamp_entry:
            self.num_bitfields.set(str(clamped))
            if requested > max_bits:
                self.app.log_msg(
                    f"ReadVar Bitfields: Clamped num_bitfields from {requested} to {max_bits} "
                    f"(data size of {self.var_type.get()} is {max_bits} bits)."
                )

        if clamped != len(self.bitfield_rows):
            self._set_bitfield_row_count(clamped, resize_tile=True)

    def _layout_single_bitfield_row(self, idx: int, bf: dict, is_vertical: bool):
        rf = bf["frame"]
        for w in rf.winfo_children():
            w.grid_forget()
        for c in range(5):
            rf.grid_columnconfigure(c, weight=0)

        if is_vertical:
            rf.grid_columnconfigure(1, weight=1)
            bf["lbl_f"].configure(text=f"#{idx + 1}:")
            bf["ent_name"].configure(width=86)
            bf["ent_rng"].configure(width=50)
            bf["lbl_f"].grid(row=0, column=0, padx=(2, 2), pady=1, sticky="w")
            bf["ent_name"].grid(row=0, column=1, padx=(2, 6), pady=1, sticky="ew")
            bf["lbl_b"].grid(row=0, column=2, padx=(2, 2), pady=1, sticky="e")
            bf["ent_rng"].grid(row=0, column=3, padx=(2, 2), pady=1, sticky="e")
            bf["label"].grid(row=1, column=0, columnspan=4, padx=(6, 2), pady=(0, 3), sticky="w")
        else:
            bf["lbl_f"].configure(text=f"#{idx + 1:<2} Field:")
            bf["ent_name"].configure(width=120)
            bf["ent_rng"].configure(width=76)
            bf["lbl_f"].grid(row=0, column=0, padx=(2, 4), pady=1, sticky="w")
            bf["ent_name"].grid(row=0, column=1, padx=(0, 12), pady=1)
            bf["lbl_b"].grid(row=0, column=2, padx=(2, 4), pady=1)
            bf["ent_rng"].grid(row=0, column=3, padx=(0, 12), pady=1)
            bf["label"].grid(row=0, column=4, padx=4, pady=1, sticky="w")

    def _create_bitfield_row(self, idx: int) -> dict:
        row_frame = ctk.CTkFrame(self.bf_rows_frame, fg_color="transparent")
        row_frame.pack(fill="x", pady=2, padx=4)

        saved_name, saved_rng = self._bf_backup.get(idx, ("", ""))
        name_var = ctk.StringVar(value=saved_name)
        range_var = ctk.StringVar(value=saved_rng)

        lbl_f = ctk.CTkLabel(row_frame, text=f"#{idx + 1:<2} Field:", font=("Consolas", 11))
        ent_name = ctk.CTkEntry(row_frame, textvariable=name_var, width=120)
        lbl_b = ctk.CTkLabel(row_frame, text="Bits:", font=("Consolas", 11))
        ent_rng = ctk.CTkEntry(row_frame, textvariable=range_var, width=76)
        val_lbl = ctk.CTkLabel(
            row_frame, text="-", font=("Consolas", 13, "bold"), text_color="#00FF00", width=135, anchor="w"
        )

        ent_rng.bind("<Return>", lambda e: self._refresh_cached_bitfields())
        ent_rng.bind("<FocusOut>", lambda e: self._refresh_cached_bitfields())

        for w in (row_frame, lbl_f, ent_name, lbl_b, ent_rng, val_lbl):
            w.bind("<MouseWheel>", self._on_tile_mousewheel, add="+")

        bf = {
            "frame": row_frame,
            "lbl_f": lbl_f,
            "ent_name": ent_name,
            "lbl_b": lbl_b,
            "ent_rng": ent_rng,
            "name": name_var,
            "range": range_var,
            "label": val_lbl,
        }
        self._layout_single_bitfield_row(idx, bf, getattr(self, "_is_vertical", False))
        return bf

    def _set_bitfield_row_count(self, target_count: int, resize_tile: bool = True):
        max_bits = self._get_data_bits()
        target_count = max(1, min(max_bits, int(target_count)))
        self.lbl_bf_max.configure(text=f"(1..{max_bits})")

        cur_count = len(self.bitfield_rows)
        if target_count > cur_count:
            for idx in range(cur_count, target_count):
                self.bitfield_rows.append(self._create_bitfield_row(idx))
        elif target_count < cur_count:
            for idx in range(cur_count - 1, target_count - 1, -1):
                removed = self.bitfield_rows.pop()
                self._bf_backup[idx] = (removed["name"].get(), removed["range"].get())
                removed["frame"].destroy()

        if self._last_raw_val is not None and self.show_bitfields.get():
            self._update_bitfield_labels(self._last_raw_val)

        if resize_tile and self.show_bitfields.get():
            self._recalc_read_tile_height()
        else:
            self._on_viewport_configure()

    def _autofill_sequential_bits(self):
        max_bits = self._get_data_bits()
        for idx, bf in enumerate(self.bitfield_rows):
            if idx >= max_bits:
                break
            if not bf["range"].get().strip():
                bf["range"].set(str(idx))
            if not bf["name"].get().strip():
                bf["name"].set(f"bit_{idx}")
        self._refresh_cached_bitfields()

    def _refresh_cached_bitfields(self):
        if self._last_raw_val is not None and self.show_bitfields.get():
            self._update_bitfield_labels(self._last_raw_val)

    def _format_bitfield_slice(self, bf_val: int, width: int) -> str:
        bf_fmt = self.bf_display_fmt.get()
        if bf_fmt == "Dec":
            return str(bf_val)
        if bf_fmt == "Hex":
            nibbles = max(1, (width + 3) // 4)
            return f"0x{bf_val:0{nibbles}X}"
        if bf_fmt == "Bin":
            return format_monitor_word(bf_val, bits=width, is_signed=False, fmt="Bin", group_bin=True)
        # Default "Dec+Hex"
        return f"{bf_val}" if width == 1 else f"{bf_val} (0x{bf_val:X})"

    def _update_bitfield_labels(self, raw_val: int):
        bits = self._get_data_bits()
        word_val = raw_val & ((1 << bits) - 1)

        for bf in self.bitfield_rows:
            rng_str = bf["range"].get().strip()
            if not rng_str:
                bf["label"].configure(text="-", text_color="#888888")
                continue
            try:
                m = re.match(r"^(\d+)(?:[:-](\d+))?$", rng_str)
                if not m:
                    bf["label"].configure(text="SYNTAX ERR", text_color="#FF5252")
                    continue

                high = int(m.group(1))
                low = int(m.group(2)) if m.group(2) else high
                if low > high:
                    high, low = low, high

                if high >= bits:
                    bf["label"].configure(text=f"ERR (0..{bits - 1})", text_color="#FF5252")
                    continue

                width = high - low + 1
                mask = ((1 << width) - 1) << low
                bf_val = (word_val & mask) >> low
                bf["label"].configure(text=self._format_bitfield_slice(bf_val, width), text_color="#00FF00")
            except Exception:
                bf["label"].configure(text="ERR", text_color="#FF5252")

    # --- ORIENTATION REFLOW (LANDSCAPE / PORTRAIT) ---
    def _apply_orientation(self, is_vertical: bool):
        # 1. Config Frame
        for w in self.config_frame.winfo_children():
            w.grid_forget()
        for c in range(12):
            self.config_frame.grid_columnconfigure(c, weight=0)

        if is_vertical:
            self.config_frame.grid_columnconfigure(1, weight=1)
            self.config_frame.grid_columnconfigure(3, weight=1)

            self.lbl_title.grid(row=0, column=0, columnspan=3, padx=(4, 2), pady=(2, 2), sticky="w")
            self.btn_close.grid(row=0, column=3, padx=(2, 4), pady=(2, 2), sticky="e")
            self.name_entry.grid(row=1, column=0, columnspan=4, padx=4, pady=2, sticky="ew")

            self.lbl_type.grid(row=2, column=0, padx=(4, 2), pady=2, sticky="w")
            self.type_combo.grid(row=2, column=1, padx=2, pady=2, sticky="ew")
            self.lbl_fmt.grid(row=2, column=2, padx=(6, 2), pady=2, sticky="e")
            self.fmt_combo.grid(row=2, column=3, padx=(2, 4), pady=2, sticky="ew")

            self.lbl_frac.grid(row=3, column=0, padx=(4, 2), pady=2, sticky="w")
            self.frac_entry.grid(row=3, column=1, padx=2, pady=2, sticky="ew")
            self.chk_bf.grid(row=3, column=2, padx=(4, 2), pady=2, sticky="w")
            self.chk_plot.grid(row=3, column=3, padx=(2, 4), pady=2, sticky="w")
        else:
            self.lbl_title.grid(row=0, column=0, padx=(4, 2), pady=2)
            self.name_entry.grid(row=0, column=1, padx=2, pady=2)
            self.lbl_type.grid(row=0, column=2, padx=(8, 2), pady=2)
            self.type_combo.grid(row=0, column=3, padx=2, pady=2)
            self.lbl_fmt.grid(row=0, column=4, padx=(8, 2), pady=2)
            self.fmt_combo.grid(row=0, column=5, padx=2, pady=2)
            self.lbl_frac.grid(row=0, column=6, padx=(8, 2), pady=2)
            self.frac_entry.grid(row=0, column=7, padx=2, pady=2)
            self.chk_bf.grid(row=0, column=8, padx=(10, 4), pady=2)
            self.chk_plot.grid(row=0, column=9, padx=4, pady=2)
            self.btn_close.grid(row=0, column=10, padx=(8, 4), pady=2)

        # 2. Readout & Poll Frame
        for w in self.display_frame.winfo_children():
            w.grid_forget()
        for c in range(6):
            self.display_frame.grid_columnconfigure(c, weight=0)

        if is_vertical:
            self.display_frame.grid_columnconfigure(0, weight=1)
            self.value_label.grid(row=0, column=0, columnspan=4, padx=2, pady=(0, 2), sticky="w")
            self.progress.grid(row=1, column=0, columnspan=4, padx=2, pady=(0, 6), sticky="ew")
            self.btn_read.grid(row=2, column=0, padx=(2, 4), pady=2, sticky="w")
            self.sw_auto.grid(row=2, column=1, padx=4, pady=2, sticky="w")
            self.ms_entry.grid(row=2, column=2, padx=(4, 2), pady=2, sticky="e")
            self.lbl_ms.grid(row=2, column=3, padx=(0, 2), pady=2, sticky="w")
        else:
            self.display_frame.grid_columnconfigure(1, weight=1)
            self.value_label.grid(row=0, column=0, padx=(0, 12), pady=2, sticky="w")
            self.progress.grid(row=0, column=1, padx=8, pady=2, sticky="ew")
            self.ms_entry.grid(row=0, column=2, padx=(8, 2), pady=2)
            self.lbl_ms.grid(row=0, column=3, padx=(0, 6), pady=2)
            self.sw_auto.grid(row=0, column=4, padx=6, pady=2)
            self.btn_read.grid(row=0, column=5, padx=(6, 0), pady=2)

        # 3. Bitfields Header & Dynamic Rows
        for w in self.bf_ctrl_frame.winfo_children():
            w.grid_forget()
        for c in range(9):
            self.bf_ctrl_frame.grid_columnconfigure(c, weight=0)

        if is_vertical:
            self.bf_ctrl_frame.grid_columnconfigure(4, weight=1)
            self.lbl_num_bf.configure(text="Fields:")
            self.lbl_num_bf.grid(row=0, column=0, padx=(2, 4), pady=2, sticky="w")
            self.btn_bf_dec.grid(row=0, column=1, padx=1, pady=2)
            self.ent_num_bf.grid(row=0, column=2, padx=2, pady=2)
            self.btn_bf_inc.grid(row=0, column=3, padx=1, pady=2)
            self.lbl_bf_max.grid(row=0, column=4, padx=(4, 2), pady=2, sticky="w")

            self.lbl_bf_fmt.grid(row=1, column=0, padx=(2, 2), pady=(2, 0), sticky="w")
            self.bf_fmt_combo.grid(row=1, column=1, columnspan=3, padx=2, pady=(2, 0), sticky="ew")
            self.btn_bf_autofill.grid(row=1, column=4, padx=2, pady=(2, 0), sticky="e")
        else:
            self.bf_ctrl_frame.grid_columnconfigure(4, weight=1)
            self.lbl_num_bf.configure(text="Num Bitfields:")
            self.lbl_num_bf.grid(row=0, column=0, padx=(4, 6), pady=2, sticky="w")
            self.btn_bf_dec.grid(row=0, column=1, padx=2, pady=2)
            self.ent_num_bf.grid(row=0, column=2, padx=2, pady=2)
            self.btn_bf_inc.grid(row=0, column=3, padx=2, pady=2)
            self.lbl_bf_max.grid(row=0, column=4, padx=(6, 4), pady=2, sticky="w")
            self.lbl_bf_fmt.grid(row=0, column=5, padx=(8, 3), pady=2, sticky="e")
            self.bf_fmt_combo.grid(row=0, column=6, padx=(0, 6), pady=2, sticky="e")
            self.btn_bf_autofill.grid(row=0, column=7, padx=4, pady=2, sticky="e")

        for idx, bf in enumerate(self.bitfield_rows):
            self._layout_single_bitfield_row(idx, bf, is_vertical)

        # 4. Plot Controls & Axis Orientation
        for w in self.plot_ctrl_frame.winfo_children():
            w.grid_forget()
        for c in range(9):
            self.plot_ctrl_frame.grid_columnconfigure(c, weight=0)

        if is_vertical:
            self.plot_ctrl_frame.grid_columnconfigure(3, weight=1)
            self.lbl_buf.configure(text="Buf:")
            self.chk_autoscale.configure(text="Auto-X")
            self.lbl_ymin.configure(text="X-Min:")
            self.lbl_ymax.configure(text="X-Max:")

            self.lbl_buf.grid(row=0, column=0, padx=(2, 2), pady=2, sticky="w")
            self.ent_buf.grid(row=0, column=1, padx=2, pady=2, sticky="w")
            self.chk_autoscale.grid(row=0, column=2, padx=(8, 4), pady=2, sticky="w")
            self.btn_clear.grid(row=0, column=3, padx=2, pady=2, sticky="e")

            self.lbl_ymin.grid(row=1, column=0, padx=(2, 2), pady=2, sticky="w")
            self.ent_ymin.grid(row=1, column=1, padx=2, pady=2, sticky="w")
            self.lbl_ymax.grid(row=1, column=2, padx=(8, 2), pady=2, sticky="e")
            self.ent_ymax.grid(row=1, column=3, padx=2, pady=2, sticky="w")

            self.fig.subplots_adjust(left=0.18, right=0.95, top=0.97, bottom=0.08)
        else:
            self.plot_ctrl_frame.grid_columnconfigure(7, weight=1)
            self.lbl_buf.configure(text="Buffer:")
            self.chk_autoscale.configure(text="Auto-Y")
            self.lbl_ymin.configure(text="Y-Min:")
            self.lbl_ymax.configure(text="Y-Max:")

            self.lbl_buf.grid(row=0, column=0, padx=(2, 4), pady=2)
            self.ent_buf.grid(row=0, column=1, padx=2, pady=2)
            self.chk_autoscale.grid(row=0, column=2, padx=(12, 4), pady=2)
            self.lbl_ymin.grid(row=0, column=3, padx=(4, 2), pady=2)
            self.ent_ymin.grid(row=0, column=4, padx=2, pady=2)
            self.lbl_ymax.grid(row=0, column=5, padx=(8, 2), pady=2)
            self.ent_ymax.grid(row=0, column=6, padx=2, pady=2)
            self.btn_clear.grid(row=0, column=7, padx=2, pady=2, sticky="e")

            self.fig.subplots_adjust(left=0.12, right=0.98, top=0.90, bottom=0.20)

        if self.show_plot.get():
            self.update_plot_visuals()

    # --- POLLING, SIZING & JTAG READ ---
    def get_poll_interval_ms(self) -> int:
        try:
            interval = int(self.poll_interval.get())
            if interval < 50:
                interval = 50
                self.poll_interval.set("50")
            return interval
        except ValueError:
            self.poll_interval.set("500")
            return 500

    def get_buffer_capacity(self) -> int:
        try:
            return max(10, int(self.plot_buffer_size.get()))
        except ValueError:
            self.plot_buffer_size.set("100")
            return 100

    def cancel_poll_timer(self):
        timer = getattr(self, "_poll_timer", None)
        if timer is not None:
            try:
                self.after_cancel(timer)
            except Exception:
                pass
            self._poll_timer = None

    def _apply_optional_panes(self):
        self._adopt_children_into_viewport()
        if self.show_bitfields.get():
            self.bf_frame.pack(fill="x", padx=12, pady=(0, 8), in_=self._inner_frame)
            self._adopted_children.add(self.bf_frame)
        else:
            self.bf_frame.pack_forget()

        if self.show_plot.get():
            self.plot_frame.pack(fill="both", expand=True, padx=12, pady=(0, 10), in_=self._inner_frame)
            self._adopted_children.add(self.plot_frame)
            self.update_plot_visuals()
        else:
            self.plot_frame.pack_forget()

        self._on_viewport_configure()

    def _recalc_read_tile_height(self):
        is_vert = getattr(self, "_is_vertical", False)
        _, min_content_h = self._get_min_content_size()
        desired_h = ((min_content_h + 30 + self.GRID_SNAP - 1) // self.GRID_SNAP) * self.GRID_SNAP

        if not self.show_bitfields.get() and not self.show_plot.get():
            target_h = max(self._tile_w + 20, 260) if is_vert else 145
            self.set_tile_size(h=target_h)
            return

        max_auto = self.MAX_AUTO_TILE_H_PORTRAIT if is_vert else self.MAX_AUTO_TILE_H_LANDSCAPE
        if self.show_bitfields.get() and self.show_plot.get():
            max_auto += 180

        cap_h = max(max_auto, self._tile_h) if desired_h > self._tile_h else max_auto
        target_h = min(desired_h, cap_h)
        if is_vert:
            target_h = max(self._tile_w + 20, target_h)
        self.set_tile_size(h=target_h)

    def toggle_bitfields(self):
        self._apply_optional_panes()
        self._recalc_read_tile_height()
        if self.show_bitfields.get():
            if self._last_raw_val is not None:
                self._update_bitfield_labels(self._last_raw_val)
            self.execute_read()

    def toggle_plot(self):
        self._apply_optional_panes()
        self._recalc_read_tile_height()
        if not self.show_plot.get() and self._plot_synced:
            self._plot_synced = False
            if self.auto_poll.get():
                self.execute_read()

    def clear_plot(self):
        self.x_data.clear()
        self.y_data.clear()
        self._sample_idx = 0
        if self._plot_synced:
            self._plot_synced = False
            self._sync_gen += 1
            if self.auto_poll.get():
                self._poll_start_time = time.monotonic()
                self.execute_read()
        self.update_plot_visuals()

    def toggle_poll(self):
        if self.auto_poll.get():
            self._poll_start_time = time.monotonic()
            self._plot_synced = False
            self._sync_gen += 1
            if hasattr(self.app, "notify_auto_poll_started"):
                self.app.notify_auto_poll_started(self)
            self.execute_read()
        else:
            self._plot_synced = False
            self._sync_gen += 1
            self.cancel_poll_timer()

    def show_special_status(self, label_txt: str, color: str = "#FFB74D", from_sync_tick: bool = False):
        if not self.winfo_exists():
            return
        self.value_label.configure(text=label_txt, font=("Consolas", 18, "bold"), text_color=color)
        self.progress.set(0)
        if from_sync_tick:
            self.x_data.append(self._sample_idx)
            self.y_data.append(float("nan"))
            self._sample_idx += 1
            if self.show_plot.get():
                self.update_plot_visuals()

    def execute_read(self, halted_only=False):
        if not self.winfo_exists():
            return
        if not self.auto_poll.get() and not halted_only:
            self.app.abort_transfers = False

        if self._busy and not halted_only:
            return

        name = self.var_name.get()
        v_type = self.var_type.get()
        elem_bytes = self._get_elem_bytes()
        plan, err_msg = self.resolve_address_plan(name, elem_bytes=elem_bytes)

        if not plan:
            self._last_raw_val = None
            self.show_special_status("ERR", "#FF5252")
            self.auto_poll.set(False)
            self._plot_synced = False
            self.cancel_poll_timer()
            self.app.log_msg(err_msg or f"Wait: '{name}' is not a valid symbol or expression!")
            return

        if plan["is_static"] and elem_bytes > 1 and (int(plan["static_addr"], 16) % elem_bytes) != 0:
            sug = plan.get("suggested_type")
            hint = f" Switch Type to '{sug}'." if sug else " Reduce Type width to 8/16-bit."
            self.show_special_status("ALIGN", "#FFB74D")
            self.auto_poll.set(False)
            self._plot_synced = False
            self.cancel_poll_timer()
            self.app.log_msg(
                f"Alignment Guard: '{name.strip()}' resolved to {plan['static_addr']}, "
                f"which is not {elem_bytes}-byte aligned for {v_type}.{hint}"
            )
            return

        req_interval = self.get_poll_interval_ms()
        cmd_map = {1: "mdb", 2: "mdh", 4: "mdw"}
        mem_cmd = cmd_map.get(elem_bytes, "mdw")

        self._busy = True
        my_gen = self._sync_gen
        is_manual_while_synced = self._plot_synced and not halted_only

        def _read_task():
            t_start = time.perf_counter()
            jtag_ms = 0.0
            read_output = None
            resolved_hex = plan["static_addr"]
            special_tag = None
            ok = False
            try:
                with self.app.jtag_lock:
                    if getattr(self.app, "abort_transfers", False):
                        return
                    t_lock = time.perf_counter()
                    try:
                        with OpenOCDSession(timeout=2.0) as ocd:
                            def _do_planned_read():
                                nonlocal resolved_hex, special_tag
                                addr_hex, p_err = execute_address_plan(plan, ocd, final_align=elem_bytes)
                                if not addr_hex:
                                    special_tag = p_err or "ERR"
                                    return None
                                resolved_hex = addr_hex
                                return ocd.send(f"{mem_cmd} {addr_hex}")

                            if halted_only or self.app.target_halted_at_bp:
                                read_output = _do_planned_read()
                            else:
                                state = ocd.send("[target current] curstate")
                                if "halted" in state:
                                    self.after(0, self.app.disable_all_auto_poll)
                                    read_output = _do_planned_read()
                                else:
                                    ocd.send("halt; wait_halt")
                                    try:
                                        read_output = _do_planned_read()
                                    finally:
                                        ocd.send("resume")
                            ok = (special_tag in ("NULL", "UNALIGNED")) or bool(read_output and ":" in read_output)
                    except Exception:
                        ok = False
                    jtag_ms = (time.perf_counter() - t_lock) * 1000.0
            finally:
                cycle_ms = (time.perf_counter() - t_start) * 1000.0

                def _finish_ui():
                    self._busy = False
                    if not self.winfo_exists() or getattr(self.app, "abort_transfers", False):
                        return

                    if special_tag == "NULL":
                        self.show_special_status("NULL", "#FFB74D")
                    elif special_tag == "UNALIGNED":
                        self.show_special_status("ALIGN", "#FFB74D")
                    elif ok and read_output is not None:
                        if any(tok in name for tok in ("[", ".", "->", "*")) and resolved_hex:
                            res_key = (name.strip(), v_type, resolved_hex)
                            if res_key != self._last_logged_array_res:
                                self._last_logged_array_res = res_key
                                kind_lbl = "Ptr" if not plan["is_static"] else "Expr"
                                bit_note = f" [bitfield {plan['bit_size']}b]" if plan.get("bit_size") else ""
                                self.app.log_msg(
                                    f"ReadVar {kind_lbl}: '{name.strip()}' ({v_type}) -> {resolved_hex}{bit_note}"
                                )
                        self.process_read_result(
                            read_output,
                            sync_gen=my_gen,
                            skip_plot_append=is_manual_while_synced,
                        )

                    if not halted_only and hasattr(self.app, "record_refresh_metrics"):
                        self.app.record_refresh_metrics(
                            self, name.strip() or "expr", req_interval, cycle_ms, jtag_ms, ok
                        )
                    if (
                        self.auto_poll.get()
                        and not self._plot_synced
                        and not halted_only
                        and my_gen == self._sync_gen
                        and not getattr(self.app, "abort_transfers", False)
                    ):
                        self._poll_timer = self.after(self.get_poll_interval_ms(), self.execute_read)

                self.after(0, _finish_ui)

        threading.Thread(target=_read_task, daemon=True).start()

    def process_read_result(self, response, sync_gen=None, from_sync_tick=False, skip_plot_append=False):
        if not self.winfo_exists():
            return
        if sync_gen is not None and sync_gen != self._sync_gen:
            return

        buf_sz = self.get_buffer_capacity()
        if self.y_data.maxlen != buf_sz:
            self.x_data = deque(self.x_data, maxlen=buf_sz)
            self.y_data = deque(self.y_data, maxlen=buf_sz)

        match = re.search(r":\s*([0-9a-fA-F]+)", response or "")
        if match:
            try:
                v_type = self.var_type.get()
                is_signed = v_type.startswith("int")
                bits = self._get_data_bits()
                raw_val = int(match.group(1), 16) & ((1 << bits) - 1)
                self._last_raw_val = raw_val

                val = raw_val
                if is_signed and (raw_val & (1 << (bits - 1))):
                    val = raw_val - (1 << bits)

                f_bits = self._get_frac_bits()
                numeric_val = val / (1 << f_bits) if f_bits > 0 else val

                self._render_main_value(raw_val)

                min_v = -(1 << (bits - 1)) if is_signed else 0
                max_v = (1 << (bits - 1)) - 1 if is_signed else (1 << bits) - 1
                ratio = (val - min_v) / (max_v - min_v) if max_v > min_v else 0
                self.progress.set(max(0.0, min(ratio, 1.0)))

                if self.show_bitfields.get():
                    self._update_bitfield_labels(raw_val)

                if not skip_plot_append:
                    self.x_data.append(self._sample_idx)
                    self.y_data.append(numeric_val)
                    self._sample_idx += 1
                    if self.show_plot.get():
                        self.update_plot_visuals()
                return
            except ValueError:
                pass

        if from_sync_tick and not skip_plot_append:
            self.x_data.append(self._sample_idx)
            self.y_data.append(float("nan"))
            self._sample_idx += 1
            if self.show_plot.get():
                self.update_plot_visuals()

    def update_plot_visuals(self):
        xs = list(self.x_data)
        ys = list(self.y_data)
        if len(xs) != len(ys):
            xs = list(range(len(ys)))

        buf_sz = self.y_data.maxlen if self.y_data.maxlen else 100
        if xs and xs[-1] >= buf_sz:
            idx_min, idx_max = xs[-1] - buf_sz + 1, xs[-1]
        else:
            idx_min, idx_max = 0, max(1, buf_sz - 1)

        val_bounds = (-1.0, 1.0)
        if self.auto_scale.get():
            finite_ys = [v for v in ys if not math.isnan(v)]
            if finite_ys:
                vmin, vmax = min(finite_ys), max(finite_ys)
                pad = max(1.0, abs(vmin) * 0.1) if vmin == vmax else (vmax - vmin) * 0.08
                val_bounds = (vmin - pad, vmax + pad)
        else:
            try:
                vmin = float(self.y_min.get())
                vmax = float(self.y_max.get())
                val_bounds = (vmin, vmax) if vmin < vmax else (vmax - 1, vmax + 1)
            except ValueError:
                pass

        fmt = self.display_fmt.get()
        bits = self._get_data_bits()
        f_bits = self._get_frac_bits()

        def _val_tick_fmt(v, _pos):
            if fmt in ("Hex", "Bin", "Oct") and f_bits == 0:
                return format_monitor_word(
                    int(round(v)),
                    bits=bits,
                    is_signed=False,
                    fmt=fmt,
                    group_bin=(bits <= 16),
                )
            return f"{v:g}"

        is_vert = getattr(self, "_is_vertical", False)
        if is_vert:
            self.line.set_xdata(ys)
            self.line.set_ydata(xs)
            self.ax.set_ylim(idx_min, idx_max)
            self.ax.set_xlim(*val_bounds)
            self.ax.xaxis.set_major_formatter(FuncFormatter(_val_tick_fmt))
            self.ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _p: f"{int(round(v))}"))
        else:
            self.line.set_xdata(xs)
            self.line.set_ydata(ys)
            self.ax.set_xlim(idx_min, idx_max)
            self.ax.set_ylim(*val_bounds)
            self.ax.yaxis.set_major_formatter(FuncFormatter(_val_tick_fmt))
            self.ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _p: f"{int(round(v))}"))

        self.canvas.draw_idle()

    # --- LAYOUT PERSISTENCE ---
    def get_state(self):
        bfs = [{"name": bf["name"].get(), "range": bf["range"].get()} for bf in self.bitfield_rows]
        return {
            "widget_type": "read",
            "var_name": self.var_name.get(),
            "var_type": self.var_type.get(),
            "display_fmt": self.display_fmt.get(),
            "bf_display_fmt": self.bf_display_fmt.get(),
            "frac_bits": self.frac_bits.get(),
            "poll_interval": self.poll_interval.get(),
            "show_bitfields": self.show_bitfields.get(),
            "num_bitfields": len(self.bitfield_rows),
            "show_plot": self.show_plot.get(),
            "plot_buffer_size": self.plot_buffer_size.get(),
            "auto_scale": self.auto_scale.get(),
            "y_min": self.y_min.get(),
            "y_max": self.y_max.get(),
            "bitfields": bfs,
        }

    def set_state(self, state):
        self._bf_backup.clear()
        self._last_raw_val = None
        self.var_name.set(state.get("var_name", "status_flags"))
        self.var_type.set(state.get("var_type", "uint32"))

        fmt = state.get("display_fmt", "Dec")
        self.display_fmt.set(fmt if fmt in MONITOR_FORMATS else "Dec")

        bf_fmt = state.get("bf_display_fmt", "Dec+Hex")
        self.bf_display_fmt.set(bf_fmt if bf_fmt in BITFIELD_FORMATS else "Dec+Hex")

        self.frac_bits.set(state.get("frac_bits", "0"))
        self.poll_interval.set(state.get("poll_interval", "500"))

        self.show_bitfields.set(bool(state.get("show_bitfields", False)))
        self.show_plot.set(bool(state.get("show_plot", False)))
        self.plot_buffer_size.set(state.get("plot_buffer_size", "100"))

        self.auto_scale.set(bool(state.get("auto_scale", True)))
        self.y_min.set(state.get("y_min", "-10"))
        self.y_max.set(state.get("y_max", "100"))

        saved_bfs = state.get("bitfields", [])
        raw_num_bf = state.get("num_bitfields", len(saved_bfs) if saved_bfs else 4)
        try:
            num_bf = int(raw_num_bf)
        except (ValueError, TypeError):
            num_bf = 4

        max_bits = self._get_data_bits()
        num_bf = max(1, min(max_bits, num_bf))
        self.num_bitfields.set(str(num_bf))
        self._set_bitfield_row_count(num_bf, resize_tile=False)

        for i, bf_state in enumerate(saved_bfs):
            name_s = bf_state.get("name", "")
            rng_s = bf_state.get("range", "")
            self._bf_backup[i] = (name_s, rng_s)
            if i < len(self.bitfield_rows):
                self.bitfield_rows[i]["name"].set(name_s)
                self.bitfield_rows[i]["range"].set(rng_s)

        self._apply_optional_panes()
        if "h" not in state and (self.show_bitfields.get() or self.show_plot.get()):
            self._recalc_read_tile_height()

        if state.get("auto_poll", False):
            self.auto_poll.set(True)
            self.toggle_poll()


class MemBlockPlotter(BaseWidget):
    # --- MEMORY BLOCK DUMP, TYPE/FORMAT INSPECTOR & HISTOGRAM WIDGET ---
    def __init__(self, parent, app):
        super().__init__(parent, corner_radius=10, border_width=2, border_color="#8E24AA")
        self.app = app
        self.pack(fill="x", pady=10, padx=10)

        self.base_addr = ctk.StringVar(value="0x60000000")
        self.word_count = ctk.StringVar(value="64")
        self.word_size = ctk.StringVar(value="32")  # Synced with var_type for RiscVDebugger Read All
        self.var_type = ctk.StringVar(value="uint32")
        self.display_fmt = ctk.StringVar(value="Dec")
        self.plot_type = ctk.StringVar(value="Bar")

        self.auto_poll = ctk.BooleanVar(value=False)
        self.poll_interval = ctk.StringVar(value="1000")
        self._busy = False
        self._poll_timer = None

        config_frame = ctk.CTkFrame(self, fg_color="transparent")
        config_frame.pack(fill="x", padx=10, pady=(10, 5))

        ctk.CTkLabel(config_frame, text="Block Dump | Addr:").grid(row=0, column=0, padx=(4, 2))
        ctk.CTkEntry(config_frame, textvariable=self.base_addr, width=115).grid(row=0, column=1, padx=2)

        ctk.CTkLabel(config_frame, text="Type:").grid(row=0, column=2, padx=(8, 2))
        ctk.CTkComboBox(
            config_frame,
            variable=self.var_type,
            values=["uint8", "uint16", "uint32", "int8", "int16", "int32"],
            width=82,
            command=self._on_type_changed,
        ).grid(row=0, column=3, padx=2)

        ctk.CTkLabel(config_frame, text="Fmt:").grid(row=0, column=4, padx=(8, 2))
        ctk.CTkComboBox(
            config_frame,
            variable=self.display_fmt,
            values=MONITOR_FORMATS,
            width=72,
            command=lambda _c: self.force_redraw(),
        ).grid(row=0, column=5, padx=2)

        ctk.CTkLabel(config_frame, text="Count:").grid(row=0, column=6, padx=(8, 2))
        ctk.CTkEntry(config_frame, textvariable=self.word_count, width=48).grid(row=0, column=7, padx=2)

        ctk.CTkLabel(config_frame, text="Style:").grid(row=0, column=8, padx=(8, 2))
        ctk.CTkComboBox(
            config_frame,
            variable=self.plot_type,
            values=["Bar", "Line"],
            width=72,
            command=lambda _c: self.force_redraw(),
        ).grid(row=0, column=9, padx=2)

        ctk.CTkButton(
            config_frame, text="X", width=30, fg_color="#C62828", hover_color="#b71c1c", command=self.destroy
        ).grid(row=0, column=10, padx=(10, 4))

        action_frame = ctk.CTkFrame(self, fg_color="transparent")
        action_frame.pack(fill="x", padx=15, pady=(0, 5))

        ctk.CTkButton(action_frame, text="Dump & Plot", width=100, command=self.execute_dump).pack(side="left")

        self.inspect_lbl = ctk.CTkLabel(
            action_frame,
            text="Hover plot to inspect word",
            font=("Consolas", 11),
            text_color="#CE93D8",
            anchor="w",
        )
        self.inspect_lbl.pack(side="left", padx=(12, 6))

        ctk.CTkEntry(action_frame, textvariable=self.poll_interval, width=50).pack(side="right")
        ctk.CTkLabel(action_frame, text="ms").pack(side="right", padx=(0, 5))
        ctk.CTkSwitch(action_frame, text="Auto", variable=self.auto_poll, command=self.toggle_poll).pack(
            side="right", padx=(10, 5)
        )

        self.fig = Figure(figsize=(8, 3.5), dpi=100)
        self.fig.patch.set_facecolor("#242424")
        self.fig.subplots_adjust(left=0.13, right=0.98, top=0.90, bottom=0.15)
        self.ax = self.fig.add_subplot(111)
        self.setup_axes()

        self.last_raw_words = []
        self.last_values = []
        self.canvas = FigureCanvasTkAgg(self.fig, master=self)
        self.canvas.get_tk_widget().pack(fill="both", expand=True, padx=10, pady=(5, 10))
        self.canvas.mpl_connect("motion_notify_event", self._on_plot_hover)

    def _get_bits(self) -> int:
        vt = self.var_type.get()
        return 8 if "8" in vt else (16 if "16" in vt else 32)

    def _sync_word_size_from_type(self) -> str:
        ws = str(self._get_bits())
        if self.word_size.get() != ws:
            self.word_size.set(ws)
        return ws

    def _on_type_changed(self, _choice=None):
        prev_ws = self.word_size.get()
        new_ws = self._sync_word_size_from_type()
        if prev_ws == new_ws and self.last_raw_words:
            # Same byte width (e.g. uint16 <-> int16): re-interpret cached dump immediately
            self.force_redraw()
        elif self.last_raw_words:
            self.last_raw_words.clear()
            self.last_values.clear()
            self.execute_dump()

    def _decode_raw_words(self, raw_words: list) -> list:
        bits = self._get_bits()
        mask = (1 << bits) - 1
        is_signed = self.var_type.get().startswith("int")
        fmt = self.display_fmt.get()

        decoded = []
        for rw in raw_words:
            w = rw & mask
            if fmt == "Float" and bits in (16, 32):
                try:
                    if bits == 32:
                        fv = struct.unpack("<f", struct.pack("<I", w))[0]
                    else:
                        fv = struct.unpack("<e", struct.pack("<H", w))[0]
                    decoded.append(fv if math.isfinite(fv) else 0.0)
                except Exception:
                    decoded.append(0.0)
            else:
                val = w - (1 << bits) if (is_signed and (w & (1 << (bits - 1)))) else w
                decoded.append(val)
        return decoded

    def _on_plot_hover(self, event):
        if event.inaxes != self.ax or not self.last_raw_words or event.xdata is None:
            return
        idx = int(round(event.xdata))
        if 0 <= idx < len(self.last_raw_words):
            bits = self._get_bits()
            byte_off = idx * (bits // 8)
            is_signed = self.var_type.get().startswith("int")
            fmt = self.display_fmt.get()
            formatted = format_monitor_word(
                self.last_raw_words[idx],
                bits=bits,
                is_signed=is_signed,
                fmt=fmt,
                group_bin=True,
            )
            self.inspect_lbl.configure(text=f"[{idx} | +0x{byte_off:X}] = {formatted}")

    def setup_axes(self):
        self.ax.set_facecolor("#1E1E1E")
        self.ax.tick_params(colors="white", labelsize=8)
        for spine in self.ax.spines.values():
            spine.set_color("#555555")

    def cancel_poll_timer(self):
        timer = getattr(self, "_poll_timer", None)
        if timer is not None:
            try:
                self.after_cancel(timer)
            except Exception:
                pass
            self._poll_timer = None

    def toggle_poll(self):
        if self.auto_poll.get():
            if hasattr(self.app, "notify_auto_poll_started"):
                self.app.notify_auto_poll_started(self)
            self.execute_dump()
        else:
            self.cancel_poll_timer()

    def force_redraw(self):
        if self.last_raw_words:
            self.last_values = self._decode_raw_words(self.last_raw_words)
            self.draw_graph(self.last_values)
        elif self.last_values:
            self.draw_graph(self.last_values)

    def execute_dump(self, halted_only=False):
        if not self.winfo_exists():
            return
        if not self.auto_poll.get() and not halted_only:
            self.app.abort_transfers = False

        if self._busy and not halted_only:
            return

        name = self.base_addr.get()
        addr = self.get_resolved_addr(name)
        if not addr:
            self.auto_poll.set(False)
            self.cancel_poll_timer()
            self.app.log_msg("Plotter Error: Invalid address or map symbol.")
            return

        try:
            count = max(1, int(self.word_count.get()))
        except ValueError:
            count = 64

        try:
            req_interval = max(100, int(self.poll_interval.get()))
        except ValueError:
            req_interval = 1000
            self.poll_interval.set("1000")

        ws = self._sync_word_size_from_type()
        cmd = "mdb" if ws == "8" else ("mdh" if ws == "16" else "mdw")
        byte_step = 1 if ws == "8" else (2 if ws == "16" else 4)
        self._busy = True

        def _dump_task():
            t_start = time.perf_counter()
            jtag_ms = 0.0
            raw_data = None
            ok = False
            try:
                with self.app.jtag_lock:
                    if getattr(self.app, "abort_transfers", False):
                        return
                    t_lock = time.perf_counter()
                    dyn_timeout = min(10.0, max(3.0, 1.5 + count * 0.015))
                    try:
                        with OpenOCDSession(timeout=dyn_timeout) as ocd:
                            if halted_only or self.app.target_halted_at_bp:
                                raw_data = ocd.send(f"{cmd} {addr} {count}")
                            else:
                                state = ocd.send("[target current] curstate")
                                if "halted" in state:
                                    self.after(0, self.app.disable_all_auto_poll)
                                    raw_data = ocd.send(f"{cmd} {addr} {count}")
                                else:
                                    base_int = int(addr, 16)
                                    chunks = []
                                    offset = 0
                                    slice_max = 128
                                    while offset < count and not getattr(self.app, "abort_transfers", False):
                                        if offset > 0:
                                            time.sleep(0.003)
                                        sub_cnt = min(slice_max, count - offset)
                                        sub_addr = f"0x{(base_int + offset * byte_step):08X}"
                                        ocd.send("halt; wait_halt")
                                        try:
                                            chunks.append(ocd.send(f"{cmd} {sub_addr} {sub_cnt}"))
                                        finally:
                                            ocd.send("resume")
                                        offset += sub_cnt
                                    raw_data = "\n".join(chunks)
                            ok = bool(raw_data and ":" in raw_data)
                    except Exception:
                        ok = False
                    jtag_ms = (time.perf_counter() - t_lock) * 1000.0
            finally:
                cycle_ms = (time.perf_counter() - t_start) * 1000.0

                def _finish_dump():
                    self._busy = False
                    if not self.winfo_exists() or getattr(self.app, "abort_transfers", False):
                        return
                    if ok and raw_data is not None:
                        self.process_dump(raw_data)
                    if not halted_only and hasattr(self.app, "record_refresh_metrics"):
                        self.app.record_refresh_metrics(
                            self, name.strip() or addr, req_interval, cycle_ms, jtag_ms, ok
                        )
                    if self.auto_poll.get() and not halted_only and not getattr(self.app, "abort_transfers", False):
                        try:
                            next_ms = max(100, int(self.poll_interval.get()))
                        except ValueError:
                            next_ms = 1000
                        self._poll_timer = self.after(next_ms, self.execute_dump)

                self.after(0, _finish_dump)

        threading.Thread(target=_dump_task, daemon=True).start()

    def process_dump(self, raw_text):
        if not self.winfo_exists():
            return
        raw_words = []
        for line in (raw_text or "").split("\n"):
            if ":" in line:
                parts = line.split(":", 1)[1].strip().split()
                for p in parts:
                    try:
                        raw_words.append(int(p, 16))
                    except ValueError:
                        pass

        if not raw_words:
            if not self.auto_poll.get():
                self.app.log_msg("Plotter Error: No valid hex data found in OpenOCD response.")
            return

        self.last_raw_words = raw_words
        self.last_values = self._decode_raw_words(raw_words)
        self.draw_graph(self.last_values)

        if not self.auto_poll.get():
            self.app.log_msg(f"Plotted {len(raw_words)} words from {self.base_addr.get()}.")

    def draw_graph(self, values):
        self.ax.clear()
        self.setup_axes()

        if self.plot_type.get() == "Bar":
            self.ax.bar(range(len(values)), values, color="#E040FB", width=0.8)
        else:
            self.ax.plot(range(len(values)), values, color="#E040FB", linewidth=1.5, marker="o", markersize=3)

        self.ax.set_xlim(-0.5, max(1, len(values) - 0.5))

        if values:
            min_v, max_v = min(values), max(values)
            margin = (max_v - min_v) * 0.1 if max_v != min_v else max(1, abs(max_v) * 0.1)
            self.ax.set_ylim(min_v - margin, max_v + margin)

        fmt = self.display_fmt.get()
        bits = self._get_bits()
        is_signed = self.var_type.get().startswith("int")

        if fmt in ("Hex", "Bin", "Oct"):
            self.ax.yaxis.set_major_formatter(
                FuncFormatter(
                    lambda v, _p: format_monitor_word(
                        int(round(v)),
                        bits=bits,
                        is_signed=False,
                        fmt=fmt,
                        group_bin=(bits <= 16),
                    )
                )
            )
        else:
            self.ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _p: f"{v:g}"))

        if self.last_raw_words:
            f0 = format_monitor_word(
                self.last_raw_words[0], bits=bits, is_signed=is_signed, fmt=fmt, group_bin=True
            )
            self.inspect_lbl.configure(text=f"[0] = {f0}  ({len(self.last_raw_words)} words)")

        self.canvas.draw_idle()

    def get_state(self):
        self._sync_word_size_from_type()
        return {
            "widget_type": "plotter",
            "base_addr": self.base_addr.get(),
            "word_count": self.word_count.get(),
            "word_size": self.word_size.get(),
            "var_type": self.var_type.get(),
            "display_fmt": self.display_fmt.get(),
            "plot_type": self.plot_type.get(),
            "poll_interval": self.poll_interval.get(),
        }

    def set_state(self, state):
        self.base_addr.set(state.get("base_addr", "0x60000000"))
        self.word_count.set(state.get("word_count", "64"))

        ws = str(state.get("word_size", "32"))
        saved_type = state.get("var_type", f"uint{ws}" if ws in ("8", "16", "32") else "uint32")
        self.var_type.set(saved_type)
        self._sync_word_size_from_type()

        fmt = state.get("display_fmt", "Dec")
        self.display_fmt.set(fmt if fmt in MONITOR_FORMATS else "Dec")

        self.plot_type.set(state.get("plot_type", "Bar"))
        self.poll_interval.set(state.get("poll_interval", "1000"))
        if state.get("auto_poll", False):
            self.auto_poll.set(True)
            self.toggle_poll()


class AliveLightWidget(BaseWidget):
    # --- ALIVE LIGHT INDICATOR WIDGET WITH INDEPENDENT DISPLAY FORMAT ---
    def __init__(self, parent, app):
        super().__init__(parent, corner_radius=10, border_width=2, border_color="#FBC02D")
        self.app = app
        self.pack(fill="x", pady=10, padx=10)

        self.var_name = ctk.StringVar(value="system_alive")
        self.var_type = ctk.StringVar(value="uint8")
        self.display_fmt = ctk.StringVar(value="Dec")
        self.auto_poll = ctk.BooleanVar(value=False)
        self.poll_interval = ctk.StringVar(value="500")
        self._busy = False
        self._poll_timer = None
        self._last_raw_val = None

        config_frame = ctk.CTkFrame(self, fg_color="transparent")
        config_frame.pack(fill="x", padx=10, pady=(10, 5))

        ctk.CTkLabel(config_frame, text="Alive Light | Addr:").grid(row=0, column=0, padx=(5, 2))
        ctk.CTkEntry(config_frame, textvariable=self.var_name, width=125).grid(row=0, column=1, padx=2)

        ctk.CTkLabel(config_frame, text="Type:").grid(row=0, column=2, padx=(8, 2))
        ctk.CTkComboBox(
            config_frame,
            variable=self.var_type,
            values=["uint8", "uint16", "uint32", "int8", "int16", "int32"],
            width=82,
            command=lambda _c: self._refresh_cached_display(),
        ).grid(row=0, column=3, padx=2)

        ctk.CTkLabel(config_frame, text="Fmt:").grid(row=0, column=4, padx=(8, 2))
        ctk.CTkComboBox(
            config_frame,
            variable=self.display_fmt,
            values=MONITOR_FORMATS,
            width=72,
            command=lambda _c: self._refresh_cached_display(),
        ).grid(row=0, column=5, padx=2)

        ctk.CTkButton(
            config_frame, text="X", width=30, fg_color="#C62828", hover_color="#b71c1c", command=self.destroy
        ).grid(row=0, column=6, padx=(12, 5))

        display_frame = ctk.CTkFrame(self, fg_color="transparent")
        display_frame.pack(fill="x", padx=15, pady=(5, 10))

        self.light = ctk.CTkLabel(display_frame, text="", width=30, height=30, corner_radius=15, fg_color="#424242")
        self.light.pack(side="left", padx=(10, 15))

        self.status_lbl = ctk.CTkLabel(display_frame, text="Stopped", text_color="gray", font=("Consolas", 14, "bold"))
        self.status_lbl.pack(side="left")

        ctk.CTkButton(display_frame, text="Read Now", width=80, command=self.execute_read).pack(side="right")
        ctk.CTkSwitch(display_frame, text="Auto Poll", variable=self.auto_poll, command=self.toggle_poll).pack(
            side="right", padx=(10, 5)
        )
        ctk.CTkLabel(display_frame, text="ms").pack(side="right", padx=(0, 5))
        ctk.CTkEntry(display_frame, textvariable=self.poll_interval, width=50).pack(side="right")

    def _get_bits(self) -> int:
        vt = self.var_type.get()
        return 8 if "8" in vt else (16 if "16" in vt else 32)

    def _render_alive_value(self, raw_val: int):
        bits = self._get_bits()
        word = raw_val & ((1 << bits) - 1)
        is_signed = self.var_type.get().startswith("int")
        fmt = self.display_fmt.get()
        formatted = format_monitor_word(word, bits=bits, is_signed=is_signed, fmt=fmt, group_bin=True)
        font_sz = 11 if (fmt == "Bin" and bits == 32) else 14

        if word != 0:
            self.light.configure(fg_color="#00E676")
            self.status_lbl.configure(text=f"TRUE ({formatted})", text_color="#00E676", font=("Consolas", font_sz, "bold"))
        else:
            self.light.configure(fg_color="#424242")
            self.status_lbl.configure(text=f"FALSE ({formatted})", text_color="gray", font=("Consolas", font_sz, "bold"))

    def _refresh_cached_display(self):
        if self._last_raw_val is not None:
            self._render_alive_value(self._last_raw_val)

    def cancel_poll_timer(self):
        timer = getattr(self, "_poll_timer", None)
        if timer is not None:
            try:
                self.after_cancel(timer)
            except Exception:
                pass
            self._poll_timer = None

    def toggle_poll(self):
        if self.auto_poll.get():
            if hasattr(self.app, "notify_auto_poll_started"):
                self.app.notify_auto_poll_started(self)
            self.execute_read()
        else:
            self.cancel_poll_timer()
            self._last_raw_val = None
            self.light.configure(fg_color="#424242")
            self.status_lbl.configure(text="Stopped", text_color="gray", font=("Consolas", 14, "bold"))

    def execute_read(self, halted_only=False):
        if not self.winfo_exists():
            return
        if not self.auto_poll.get() and not halted_only:
            self.app.abort_transfers = False

        if self._busy and not halted_only:
            return

        name = self.var_name.get()
        addr = self.get_resolved_addr(name)
        if not addr:
            self.set_error("Invalid Address")
            self.auto_poll.set(False)
            self.cancel_poll_timer()
            return

        try:
            req_interval = max(50, int(self.poll_interval.get()))
        except ValueError:
            req_interval = 500
            self.poll_interval.set("500")

        v_type = self.var_type.get()
        cmd = "mdb" if "8" in v_type else ("mdh" if "16" in v_type else "mdw")
        self._busy = True

        def _read_task():
            t_start = time.perf_counter()
            jtag_ms = 0.0
            output = None
            ok = False
            try:
                with self.app.jtag_lock:
                    if getattr(self.app, "abort_transfers", False):
                        return
                    t_lock = time.perf_counter()
                    try:
                        with OpenOCDSession(timeout=2.0) as ocd:
                            if halted_only or self.app.target_halted_at_bp:
                                output = ocd.send(f"{cmd} {addr}")
                            else:
                                state = ocd.send("[target current] curstate")
                                if "halted" in state:
                                    self.after(0, self.app.disable_all_auto_poll)
                                    output = ocd.send(f"{cmd} {addr}")
                                else:
                                    ocd.send("halt; wait_halt")
                                    try:
                                        output = ocd.send(f"{cmd} {addr}")
                                    finally:
                                        ocd.send("resume")
                            ok = bool(output and ":" in output)
                    except Exception:
                        ok = False
                    jtag_ms = (time.perf_counter() - t_lock) * 1000.0
            finally:
                cycle_ms = (time.perf_counter() - t_start) * 1000.0

                def _finish_alive():
                    self._busy = False
                    if not self.winfo_exists() or getattr(self.app, "abort_transfers", False):
                        return
                    if ok and output is not None:
                        self.process_read(output)
                    else:
                        self.set_error("Comm Error")
                    if not halted_only and hasattr(self.app, "record_refresh_metrics"):
                        self.app.record_refresh_metrics(
                            self, name.strip() or addr, req_interval, cycle_ms, jtag_ms, ok
                        )
                    if self.auto_poll.get() and not halted_only and not getattr(self.app, "abort_transfers", False):
                        try:
                            next_ms = max(50, int(self.poll_interval.get()))
                        except ValueError:
                            next_ms = 500
                        self._poll_timer = self.after(next_ms, self.execute_read)

                self.after(0, _finish_alive)

        threading.Thread(target=_read_task, daemon=True).start()

    def process_read(self, output):
        if not self.winfo_exists():
            return
        match = re.search(r":\s*([0-9a-fA-F]+)", output or "")
        if match:
            raw_val = int(match.group(1), 16)
            self._last_raw_val = raw_val
            self._render_alive_value(raw_val)
        else:
            self.set_error("Parse Error")

    def set_error(self, msg):
        if self.winfo_exists():
            self._last_raw_val = None
            self.light.configure(fg_color="#D50000")
            self.status_lbl.configure(text=msg, text_color="#D50000", font=("Consolas", 14, "bold"))

    def get_state(self):
        return {
            "widget_type": "alive_light",
            "var_name": self.var_name.get(),
            "var_type": self.var_type.get(),
            "display_fmt": self.display_fmt.get(),
            "poll_interval": self.poll_interval.get(),
        }

    def set_state(self, state):
        self.var_name.set(state.get("var_name", "system_alive"))
        self.var_type.set(state.get("var_type", "uint8"))
        fmt = state.get("display_fmt", "Dec")
        self.display_fmt.set(fmt if fmt in MONITOR_FORMATS else "Dec")
        self.poll_interval.set(state.get("poll_interval", "500"))
        if state.get("auto_poll", False):
            self.auto_poll.set(True)
            self.toggle_poll()

class MemFileLoader(BaseWidget):
    # --- MEMORY FILE LOADER WIDGET ---
    def __init__(self, parent, app):
        super().__init__(parent, corner_radius=10, border_width=2, border_color="#F57C00")
        self.app = app
        self.pack(fill="x", pady=10, padx=10)

        self.base_addr = ctk.StringVar(value="0x60000000")
        self.word_size = ctk.StringVar(value="32")
        self.filepath = None
        self.file_data = []

        config_frame = ctk.CTkFrame(self, fg_color="transparent")
        config_frame.pack(fill="x", padx=10, pady=(4, 4))

        ctk.CTkLabel(config_frame, text="File Loader | Addr/Name:").grid(row=0, column=0, padx=5)
        ctk.CTkEntry(config_frame, textvariable=self.base_addr, width=130).grid(row=0, column=1, padx=5)

        ctk.CTkLabel(config_frame, text="Size:").grid(row=0, column=2, padx=5)
        ctk.CTkComboBox(config_frame, variable=self.word_size, values=["8", "16", "32"], width=70).grid(row=0, column=3, padx=5)

        ctk.CTkButton(config_frame, text="Select HEX File", width=120, command=self.load_file).grid(row=0, column=4, padx=15)
        ctk.CTkButton(config_frame, text="X", width=30, fg_color="#C62828", hover_color="#b71c1c", command=self.destroy).grid(row=0, column=5, padx=5)

        self.status_label = ctk.CTkLabel(self, text="No file selected.", text_color="gray", font=("Consolas", 12))
        self.status_label.pack(pady=4)

        self.upload_btn = ctk.CTkButton(self, text="Upload to Target", fg_color="#F57C00", hover_color="#E65100", command=self.execute_upload, state="disabled")
        self.upload_btn.pack(pady=(0, 10))

    def load_file(self):
        fp = filedialog.askopenfilename(filetypes=[("Text/Hex Files", "*.txt *.hex *.dat"), ("All Files", "*.*")])
        if not fp:
            return
        self.filepath = fp
        self.file_data.clear()

        try:
            with open(fp, "r") as f:
                content = f.read()
            tokens = re.findall(r"[0-9a-fA-F]+", content)
            self.file_data = [int(t, 16) for t in tokens]

            if self.file_data:
                self.status_label.configure(text=f"Loaded {len(self.file_data)} words ready for upload.", text_color="#4CAF50")
                self.upload_btn.configure(state="normal")
            else:
                self.status_label.configure(text="No hex values found in file.", text_color="#C62828")
                self.upload_btn.configure(state="disabled")
        except Exception as e:
            self.status_label.configure(text=f"Error reading file: {e}", text_color="#C62828")

    def execute_upload(self):
        name = self.base_addr.get()
        base_addr_hex = self.get_resolved_addr(name)
        if not base_addr_hex:
            self.app.log_msg("Loader Error: Invalid address or map symbol.")
            return

        base_addr_int = int(base_addr_hex, 16)
        ws = self.word_size.get()
        cmd = "mwb" if ws == "8" else ("mwh" if ws == "16" else "mww")
        byte_step = 1 if ws == "8" else (2 if ws == "16" else 4)

        self.status_label.configure(text="Uploading...", text_color="#FFA000")
        self.upload_btn.configure(state="disabled")

        def _upload_task():
            with self.app.jtag_lock:
                if getattr(self.app, "abort_transfers", False):
                    self.after(0, lambda: self.upload_btn.configure(state="normal"))
                    return
                try:
                    with OpenOCDSession(timeout=5.0) as ocd:
                        state = ocd.send("[target current] curstate")
                        was_running = "running" in state
                        if was_running:
                            ocd.send("halt; wait_halt")

                        batch_size = 30
                        for i in range(0, len(self.file_data), batch_size):
                            if getattr(self.app, "abort_transfers", False):
                                break
                            batch = self.file_data[i : i + batch_size]
                            cmd_string = ""
                            for j, val in enumerate(batch):
                                addr = hex(base_addr_int + (i + j) * byte_step)
                                cmd_string += f"{cmd} {addr} {hex(val)}; "
                            ocd.send(cmd_string)

                        if was_running and not self.app.target_halted_at_bp:
                            ocd.send("resume")

                        self.after(0, lambda: self.status_label.configure(text=f"Success: Uploaded {len(self.file_data)} words.", text_color="#4CAF50"))
                        self.after(0, lambda: self.upload_btn.configure(state="normal"))
                        self.after(0, lambda: self.app.log_msg(f"Finished writing {len(self.file_data)} words to {name}"))
                except Exception as e:
                    self.after(0, lambda: self.status_label.configure(text="Upload Failed!", text_color="#C62828"))
                    self.after(0, lambda: self.upload_btn.configure(state="normal"))
                    self.after(0, lambda: self.app.log_msg(f"Loader ERROR: {str(e)}"))

        threading.Thread(target=_upload_task, daemon=True).start()

    def get_state(self):
        return {"widget_type": "loader", "base_addr": self.base_addr.get(), "word_size": self.word_size.get()}

    def set_state(self, state):
        self.base_addr.set(state.get("base_addr", "0x60000000"))
        self.word_size.set(state.get("word_size", "32"))


