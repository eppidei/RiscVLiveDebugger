# widgets_base.py
import math
import struct
import threading
import time
import tkinter as tk
import customtkinter as ctk

from core.ocd_backend import resolve_array_or_symbol, resolve_c_address_plan
from core.ocd_logger import debug_logger

debug_logger.register_module("widgets_base", __file__)

MONITOR_TYPES = ["uint8", "uint16", "uint32", "uint64", "int8", "int16", "int32", "int64"]
MONITOR_FORMATS = ["Dec", "Hex", "Bin", "Oct", "Float"]
BITFIELD_FORMATS = ["Dec+Hex", "Dec", "Hex", "Bin"]


def type_bit_width(v_type: str) -> int:
    """Returns 8, 16, 32, or 64 for a widget data type string."""
    vt = (v_type or "").strip().lower()
    if vt == "double" or "64" in vt:
        return 64
    if "8" in vt:
        return 8
    if "16" in vt:
        return 16
    return 32


def decode_ocd_word(raw_uval: int, v_type: str):
    """Converts a raw unsigned hex integer from OpenOCD into a typed Python int or float."""
    if v_type == "float":
        packed = struct.pack("<I", raw_uval & 0xFFFFFFFF)
        return struct.unpack("<f", packed)[0]
    if v_type == "double":
        packed = struct.pack("<Q", raw_uval & 0xFFFFFFFFFFFFFFFF)
        return struct.unpack("<d", packed)[0]

    bits = type_bit_width(v_type)
    mask = (1 << bits) - 1
    val = raw_uval & mask
    if v_type.startswith("int") and (val & (1 << (bits - 1))):
        val -= 1 << bits
    return val


def format_monitor_word(
    raw_val: int,
    bits: int = 32,
    is_signed: bool = False,
    fmt: str = "Dec",
    frac_bits: int = 0,
    group_bin: bool = True,
) -> str:
    """Formats a raw 8/16/32/64-bit word independently of its C data type."""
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
        if bits == 64:
            try:
                d_val = struct.unpack("<d", struct.pack("<Q", word))[0]
                return f"{d_val:.12g}"
            except Exception:
                return "NaN"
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
        decimals = min(10, max(6, int(math.ceil(frac_bits * math.log10(2)))))
        s = f"{num:.{decimals}f}".rstrip("0").rstrip(".")
        return "0" if s in ("", "-0") else s
    return str(val)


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
        "BreakOnFuncWidget": (920, 462),
        "BreakOnLineWidget": (920, 462),
        "BreakOnVarWidget": (920, 462),
    }

    MIN_CONTENT_SIZES = {
        "AliveLightWidget": (550, 110),
        "VarSlider": (590, 125),
        "EnumSelectorWidget": (560, 155),
        "MemFileLoader": (550, 130),
        "ReadMonitor": (675, 115),
        "MemBlockPlotter": (720, 340),
        "RoiCropWidget": (810, 340),
        "BreakOnFuncWidget": (830, 405),
        "BreakOnLineWidget": (830, 405),
        "BreakOnVarWidget": (830, 405),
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
        self._pending_resize_size = None
        self._resize_job = None
        self._last_resize_apply_ts = 0.0

        self._symbol_controllers = []
        self._plot_draw_dirty = False
        self._deferred_mpl_canvas = None
        self._deferred_draw_skips = 0

        self._build_scroll_viewport()

    def after(self, ms, func=None, *args, **kw):
        if threading.current_thread() is not threading.main_thread():
            app_ref = getattr(self, "app", None)
            if getattr(app_ref, "_closing", False):
                return None
            try:
                return super().after(ms, func, *args, **kw)
            except (RuntimeError, tk.TclError):
                return None
        return super().after(ms, func, *args, **kw)

    # --- SYMBOL AUTOCOMPLETE & VALIDATION LIFECYCLE HOOKS ---
    def register_symbol_controller(self, controller):
        if controller is not None and controller not in self._symbol_controllers:
            self._symbol_controllers.append(controller)
        return controller

    def _hide_symbol_popups(self):
        for ctrl in self._symbol_controllers:
            if hasattr(ctrl, "hide_popup"):
                try:
                    ctrl.hide_popup()
                except Exception:
                    pass

    def on_symbol_files_updated(self):
        """Re-validates bound symbol entries whenever .elf/.map/.lst files are loaded or cleared."""
        for ctrl in self._symbol_controllers:
            if hasattr(ctrl, "revalidate"):
                try:
                    ctrl.revalidate()
                except Exception:
                    pass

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

    def is_tile_in_workspace_viewport(self, margin_px: int = 80) -> bool:
        """
        True when this tile's 2D bounds intersect the visible workspace viewport
        (or when the workspace canvas is unmapped/withdrawn, such as in headless tests).
        """
        if not self.winfo_exists():
            return False
        p_canvas = self._get_workspace_canvas()
        if p_canvas is None or not p_canvas.winfo_exists() or not p_canvas.winfo_ismapped():
            return True
        vp_h = float(p_canvas.winfo_height())
        if vp_h <= 50.0:
            return True
        total_h = float(getattr(self.master, "_tile_spacer_h", 0) or 0)
        if total_h <= vp_h:
            return True

        top_frac, bot_frac = p_canvas.yview()
        vis_top = top_frac * total_h
        vis_bot = max(vis_top + vp_h, bot_frac * total_h)
        pad = float(self._scale_px(margin_px))
        tile_top = float(self._scale_px(self._tile_y))
        tile_bot = float(self._scale_px(self._tile_y + self._tile_h))
        return (tile_bot >= (vis_top - pad)) and (tile_top <= (vis_bot + pad))

    def is_workspace_actively_scrolling(self) -> bool:
        fn = getattr(self.master, "is_actively_scrolling", None)
        return bool(callable(fn) and fn())

    def _request_canvas_draw(self, mpl_canvas):
        """
        Renders Matplotlib `mpl_canvas` immediately when visible and idle, or defers
        heavy Agg pixel rasterization while scrolled off-screen or mid-scroll.
        """
        if mpl_canvas is None:
            return
        in_view = self.is_tile_in_workspace_viewport()
        scrolling = self.is_workspace_actively_scrolling()
        if (not in_view) or scrolling:
            self._plot_draw_dirty = True
            self._deferred_mpl_canvas = mpl_canvas
            self._deferred_draw_skips += 1
            if in_view and scrolling:
                sched_fn = getattr(self.master, "schedule_post_scroll_plot_flush", None)
                if callable(sched_fn):
                    sched_fn()
            return

        self._plot_draw_dirty = False
        self._deferred_mpl_canvas = mpl_canvas
        mpl_canvas.draw_idle()

    def flush_deferred_plot_draw(self, force: bool = False) -> bool:
        """Flushes a deferred Matplotlib rasterization once this tile is visible and scrolling settled."""
        if not getattr(self, "_plot_draw_dirty", False) or not self.winfo_exists():
            return False
        mpl_canvas = getattr(self, "_deferred_mpl_canvas", None) or getattr(self, "canvas", None)
        if mpl_canvas is None:
            self._plot_draw_dirty = False
            return False
        if not force and (not self.is_tile_in_workspace_viewport() or self.is_workspace_actively_scrolling()):
            return False
        self._plot_draw_dirty = False
        mpl_canvas.draw_idle()
        return True

    def _get_min_content_size(self):
        """Returns the natural logical content (min_w, min_h) below which tile scrollbars appear."""
        cls_name = self.__class__.__name__
        if self._is_vertical and self.SUPPORTS_PORTRAIT:
            min_w, min_h = self.PORTRAIT_MIN_SIZES.get(cls_name, (250, 220))
            if cls_name == "ReadMonitor":
                if hasattr(self, "show_bitfields") and self.show_bitfields.get():
                    min_h += 210
                if hasattr(self, "show_plot") and self.show_plot.get():
                    min_h += 356
            return min_w, min_h

        min_w, min_h = self.MIN_CONTENT_SIZES.get(cls_name, (550, 130))
        if cls_name == "ReadMonitor":
            if hasattr(self, "show_bitfields") and self.show_bitfields.get():
                min_h += 140
            if hasattr(self, "show_plot") and self.show_plot.get():
                min_h += 290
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
        # Inner tile scrollbars are created lazily only when a tile is resized smaller than MIN_CONTENT_SIZES
        self._h_scroll = None
        self._v_scroll = None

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
        self._hide_symbol_popups()
        try:
            self._ctx_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self._ctx_menu.grab_release()

    def _ensure_h_scrollbar(self):
        if self._h_scroll is None:
            self._h_scroll = ctk.CTkScrollbar(
                self._vp_container,
                orientation="horizontal",
                height=12,
                command=self._vp_canvas.xview,
            )
            self._vp_canvas.configure(xscrollcommand=self._h_scroll.set)
        return self._h_scroll

    def _ensure_v_scrollbar(self):
        if self._v_scroll is None:
            self._v_scroll = ctk.CTkScrollbar(
                self._vp_container,
                orientation="vertical",
                width=12,
                command=self._vp_canvas.yview,
            )
            self._vp_canvas.configure(yscrollcommand=self._v_scroll.set)
        return self._v_scroll

    def _on_tile_mousewheel(self, event):
        if self._v_scroll is not None and self._v_scroll.winfo_manager() and self.winfo_exists():
            self._hide_symbol_popups()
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

            if need_h:
                sb_h = self._ensure_h_scrollbar()
                if not sb_h.winfo_manager():
                    sb_h.pack(side="bottom", fill="x", before=self._vp_canvas)
            elif self._h_scroll is not None and self._h_scroll.winfo_manager():
                self._h_scroll.pack_forget()
                self._vp_canvas.xview_moveto(0.0)

            if need_v:
                sb_v = self._ensure_v_scrollbar()
                if not sb_v.winfo_manager():
                    sb_v.pack(side="right", fill="y", before=self._vp_canvas)
            elif self._v_scroll is not None and self._v_scroll.winfo_manager():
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
        self.flush_deferred_plot_draw()

    def pack(self, *args, **kwargs):
        """Places this BaseWidget tile in the first free 2D gap and reveals it on interactive add."""
        if not self._tile_placed:
            self._tile_placed = True
            self.pack_propagate(False)
            self.grid_propagate(False)

            bulk_loading = bool(getattr(self.master, "_bulk_loading", False))
            if not bulk_loading:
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
            else:
                self._auto_scroll_on_spawn = False
                self._install_drag_and_resize_handles()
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
        self.resize_grip.bind("<ButtonRelease-1>", self._on_resize_end)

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
        self._hide_symbol_popups()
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
            self.flush_deferred_plot_draw()

    # --- RESIZE & WORKSPACE BOUNDS ---
    def _on_resize_start(self, event):
        self._hide_symbol_popups()
        self.lift()
        self._lift_handles()
        self._resize_start_x = event.x_root
        self._resize_start_y = event.y_root
        self._resize_start_w = self._tile_w
        self._resize_start_h = self._tile_h

    def _cancel_resize_job(self):
        if self._resize_job is not None:
            try:
                self.after_cancel(self._resize_job)
            except Exception:
                pass
            self._resize_job = None

    def _apply_tile_resize(self, new_w: int, new_h: int):
        if not self.winfo_exists():
            return
        if new_w != self._tile_w or new_h != self._tile_h:
            self._tile_w = int(new_w)
            self._tile_h = int(new_h)
            self.configure(width=self._tile_w, height=self._tile_h)
            self._lift_handles()
            self._check_orientation()
            self._on_viewport_configure()
            self._update_canvas_height(allow_shrink=True)
        self._last_resize_apply_ts = time.perf_counter()

    def _flush_pending_resize(self):
        self._resize_job = None
        target = self._pending_resize_size
        self._pending_resize_size = None
        if target is not None:
            self._apply_tile_resize(target[0], target[1])

    def _on_resize_motion(self, event):
        dx = self._unscale_px(event.x_root - self._resize_start_x)
        dy = self._unscale_px(event.y_root - self._resize_start_y)
        new_w = int(max(200, round((self._resize_start_w + dx) / self.GRID_SNAP) * self.GRID_SNAP))
        new_h = int(max(80, round((self._resize_start_h + dy) / self.GRID_SNAP) * self.GRID_SNAP))
        cur_target = self._pending_resize_size or (self._tile_w, self._tile_h)
        if (new_w, new_h) == cur_target:
            return

        self._pending_resize_size = (new_w, new_h)
        now = time.perf_counter()
        if self._resize_job is None:
            if (now - self._last_resize_apply_ts) >= 0.016:
                self._flush_pending_resize()
            else:
                rem_ms = max(1, int(round((0.016 - (now - self._last_resize_apply_ts)) * 1000.0)))
                self._resize_job = self.after(rem_ms, self._flush_pending_resize)

    def _on_resize_end(self, _event=None):
        self._cancel_resize_job()
        if self._pending_resize_size is not None:
            target = self._pending_resize_size
            self._pending_resize_size = None
            self._apply_tile_resize(target[0], target[1])
        self.flush_deferred_plot_draw()

    def set_tile_size(self, w=None, h=None):
        if w is not None:
            self._tile_w = int(w)
        if h is not None:
            self._tile_h = int(h)
        self.configure(width=self._tile_w, height=self._tile_h)
        self._lift_handles()
        self._check_orientation()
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
        self._cancel_resize_job()
        self._pending_resize_size = None
        for ctrl in list(self._symbol_controllers):
            if hasattr(ctrl, "cleanup"):
                try:
                    ctrl.cleanup()
                except Exception:
                    pass
            elif hasattr(ctrl, "hide_popup"):
                try:
                    ctrl.hide_popup()
                except Exception:
                    pass
        self._symbol_controllers.clear()

        master = self.master
        super().destroy()
        if (
            master is not None
            and master.winfo_exists()
            and not getattr(master, "_bulk_destroying", False)
        ):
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
        bulk_loading = bool(getattr(self.master, "_bulk_loading", False))
        if "x" in state and "y" in state:
            self._tile_x = int(state["x"])
            self._tile_y = int(state["y"])
            self.place(x=self._tile_x, y=self._tile_y)
        elif bulk_loading:
            siblings = [
                w for w in self.master.winfo_children()
                if isinstance(w, BaseWidget) and w is not self and w.winfo_exists()
            ]
            self._tile_x, self._tile_y = self._find_first_free_spot(siblings)
            self.place(x=self._tile_x, y=self._tile_y)
        if "w" in state and "h" in state:
            self._tile_w = int(state["w"])
            self._tile_h = int(state["h"])
            self.configure(width=self._tile_w, height=self._tile_h)
        self._lift_handles()
        self._check_orientation()
        if not bulk_loading:
            self._update_canvas_height(allow_shrink=True)
        self.after(20, self._on_viewport_configure)

    def _get_elem_bytes(self) -> int:
        if hasattr(self, "var_type"):
            return type_bit_width(self.var_type.get()) // 8
        if hasattr(self, "word_size"):
            ws = self.word_size.get()
            return 1 if ws == "8" else (2 if ws == "16" else (8 if ws == "64" else 4))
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