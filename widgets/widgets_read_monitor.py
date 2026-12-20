# widgets_read_monitor.py
import math
import re
import struct
import threading
import time
from collections import deque
import customtkinter as ctk

from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure
from matplotlib.ticker import FuncFormatter

from core.elf_dwarf import execute_address_plan
from gui.gui_autocomplete import SymbolAutocomplete
from core.ocd_backend import OpenOCDSession, format_ocd_read_cmd, parse_ocd_scalar_word
from core.ocd_logger import debug_logger
from core.read_trigger import (
    LEVEL_LINE_CONDITIONS,
    TRIG_CONDITIONS,
    TRIG_MODES,
    TRIG_PRE_CHOICES,
    evaluate_sample_trigger,
    parse_pre_trigger_count,
    parse_trigger_level,
)
from widgets.widgets_base import (
    BITFIELD_FORMATS,
    MONITOR_FORMATS,
    MONITOR_TYPES,
    BaseWidget,
    format_monitor_word,
    type_bit_width,
)

debug_logger.register_module("widgets_read_monitor", __file__)


class ReadMonitor(BaseWidget):
    # --- SINGLE VARIABLE READ, PLOT, INDEPENDENT FORMAT & DYNAMIC BITFIELD WIDGET ---
    SUPPORTS_PORTRAIT = True
    MAX_AUTO_TILE_H_LANDSCAPE = 615
    MAX_AUTO_TILE_H_PORTRAIT = 800

    def __init__(self, parent, app):
        self._base_border_color = "#0277BD"
        super().__init__(parent, corner_radius=10, border_width=2, border_color=self._base_border_color)
        self.app = app
        self.pack(fill="x", pady=10, padx=10)

        self.var_name = ctk.StringVar(value="")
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

        # Phase-1 Software Oscilloscope Trigger State
        self.trig_mode = ctk.StringVar(value="Free")
        self.trig_cond = ctk.StringVar(value="Rising ↗")
        self.trig_level = ctk.StringVar(value="1")
        self.trig_pre_pct = ctk.StringVar(value="25%")
        self._trig_state = "IDLE"         # "IDLE" | "ARMED" | "POST" | "CAPTURED"
        self._trig_x = None               # Sample X coordinate of T=0 on displayed trace
        self._trig_prev_val = None
        self._trig_prev_raw = None
        self._trig_post_rem = 0
        self._trig_post_total = 0
        self._trig_n_pre = 0
        self._trig_force_next = False
        self._trig_capture_cnt = 0
        self._has_captured_frame = False
        self._stage_x = deque()
        self._stage_y = deque()
        self._stage_trig_x = None
        self._last_sample_ts = None
        self._avg_dt_ms = None
        self._last_tick_event = None
        self._follower_trig_active = False
        self._follower_mode = "Free"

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

        self.lbl_type = ctk.CTkLabel(self.config_frame, text="Type:")
        self.type_combo = ctk.CTkComboBox(
            self.config_frame,
            variable=self.var_type,
            values=MONITOR_TYPES,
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
            self.display_frame, text="---", font=("Consolas", 20, "bold"), width=120, anchor="w"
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

        for w in (
            self.bf_frame,
            self.bf_ctrl_frame,
            self.bf_rows_frame,
            self.lbl_num_bf,
            self.lbl_bf_max,
            self.lbl_bf_fmt,
        ):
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

        # Oscilloscope Software Trigger Sub-Bar (inside plot_frame)
        self.trig_ctrl_frame = ctk.CTkFrame(self.plot_frame, fg_color="#1B2127", corner_radius=4)
        self.trig_ctrl_frame.pack(fill="x", padx=8, pady=(1, 3))

        self.lbl_trig = ctk.CTkLabel(
            self.trig_ctrl_frame, text="Trig:", font=("Consolas", 11, "bold"), text_color="#80CBC4"
        )
        self.seg_trig_mode = ctk.CTkSegmentedButton(
            self.trig_ctrl_frame,
            values=TRIG_MODES,
            variable=self.trig_mode,
            width=142,
            height=23,
            font=("Consolas", 10, "bold"),
            command=self._on_trig_mode_changed,
        )
        self.cmb_trig_cond = ctk.CTkComboBox(
            self.trig_ctrl_frame,
            variable=self.trig_cond,
            values=TRIG_CONDITIONS,
            width=108,
            height=23,
            font=("Consolas", 10),
            command=self._on_trig_param_changed,
        )
        self.lbl_trig_lvl = ctk.CTkLabel(
            self.trig_ctrl_frame, text="Lvl:", font=("Consolas", 10), text_color="#B0BEC5"
        )
        self.ent_trig_lvl = ctk.CTkEntry(
            self.trig_ctrl_frame,
            textvariable=self.trig_level,
            width=62,
            height=23,
            font=("Consolas", 10),
        )
        self.ent_trig_lvl.bind("<KeyRelease>", lambda _e: self._on_trig_param_changed())
        self.ent_trig_lvl.bind("<Return>", lambda _e: self._on_trig_param_changed(rearm_if_needed=True))

        self.lbl_trig_pre = ctk.CTkLabel(
            self.trig_ctrl_frame, text="Pre:", font=("Consolas", 10), text_color="#B0BEC5"
        )
        self.cmb_trig_pre = ctk.CTkComboBox(
            self.trig_ctrl_frame,
            variable=self.trig_pre_pct,
            values=TRIG_PRE_CHOICES,
            width=62,
            height=23,
            font=("Consolas", 10),
            command=lambda _c: self._on_trig_param_changed(),
        )
        self.btn_trig_arm = ctk.CTkButton(
            self.trig_ctrl_frame,
            text="Arm",
            width=64,
            height=23,
            font=("Consolas", 10, "bold"),
            fg_color="#00838F",
            hover_color="#006064",
            command=self._on_trig_arm_or_force_clicked,
        )
        self.lbl_trig_status = ctk.CTkLabel(
            self.trig_ctrl_frame,
            text="Free-run",
            font=("Consolas", 10, "bold"),
            text_color="#78909C",
            anchor="w",
        )

        trig_tip = (
            "Software-Polled Oscilloscope Trigger (JTAG Sampling):\n"
            "• Free: Continuous scrolling strip-chart.\n"
            "• Single: Captures Pre-Trigger + Post-Trigger window around T=0, then freezes & stops Auto-Poll.\n"
            "• Normal: Holds last triggered frame frozen on screen and updates each time a new trigger completes.\n"
            "• Arm / Force / Re-Arm: Click 'Arm' to start polling & wait; click 'Force' while armed to trigger immediately.\n"
            "• Multi-Plot Cross-Trigger: Use top-bar 'Align Plots' to trigger & freeze multiple Read Var charts together!\n"
            "• SW Trigger Limitation: Evaluates host-polled JTAG samples (~50–1000+ ms/sample with USB jitter).\n"
            "  Pulses shorter than ~2× poll interval can be missed (sub-Nyquist)."
        )
        for tw in (
            self.lbl_trig,
            self.cmb_trig_cond,
            self.ent_trig_lvl,
            self.cmb_trig_pre,
            self.btn_trig_arm,
            self.lbl_trig_status,
        ):
            if hasattr(self.app, "_tip"):
                try:
                    self.app._tip(tw, trig_tip)
                except Exception:
                    pass
        if hasattr(self.app, "_tip"):
            for b in getattr(self.seg_trig_mode, "_buttons_dict", {}).values():
                try:
                    self.app._tip(b, trig_tip)
                except Exception:
                    pass

        self.fig = Figure(figsize=(5.5, 2.0), dpi=100)
        self.fig.patch.set_facecolor("#242424")

        self.ax = self.fig.add_subplot(111)
        self.ax.set_facecolor("#1E1E1E")
        self.ax.tick_params(colors="white", labelsize=8)
        for spine in self.ax.spines.values():
            spine.set_color("#555555")

        (self.line,) = self.ax.plot([], [], color="#00a8ff", linewidth=1.5)
        (self.trig_lvl_line,) = self.ax.plot(
            [], [], color="#26C6DA", linestyle=":", linewidth=1.1, alpha=0.75, visible=False
        )
        (self.trig_pos_line,) = self.ax.plot(
            [], [], color="#FFD740", linestyle="--", linewidth=1.4, alpha=0.92, visible=False
        )
        self.trig_marker_txt = self.ax.text(
            0,
            0,
            "▼ T=0",
            color="#FFD740",
            fontsize=8,
            fontweight="bold",
            visible=False,
            clip_on=True,
        )

        self.canvas = FigureCanvasTkAgg(self.fig, master=self.plot_frame)
        self.canvas.get_tk_widget().pack(fill="both", expand=True, padx=8, pady=(0, 8))

        self._apply_orientation(False)

        self.sym_ctrl = self.register_symbol_controller(
            SymbolAutocomplete(
                entry=self.name_entry,
                textvariable=self.var_name,
                app=self.app,
                owner_widget=self,
                mode="var_any",
                allow_raw_hex=True,
                allow_aggregate_base=False,
                on_validation_changed=self._on_var_validation_changed,
                on_commit=self._on_symbol_committed,
            )
        )
        self._update_trig_ui_state()

    # --- AUTOCOMPLETE & STRICT VALIDATION LOCKING ---
    def is_var_valid(self) -> bool:
        return bool(getattr(self, "sym_ctrl", None) and self.sym_ctrl.is_valid)

    def resolve_address_plan(self, addr_str: str, elem_bytes: int = None):
        if hasattr(self, "sym_ctrl") and addr_str == self.var_name.get():
            if not self.sym_ctrl.is_valid:
                return None, self.sym_ctrl.validation_reason
        return super().resolve_address_plan(addr_str, elem_bytes=elem_bytes)

    def _on_var_validation_changed(self, is_valid: bool, _reason: str, _plan):
        if not is_valid:
            if self.auto_poll.get():
                self.auto_poll.set(False)
            self._plot_synced = False
            self._sync_gen += 1
            self.cancel_poll_timer()
            self._last_raw_val = None
            self.btn_read.configure(state="disabled")
            self.sw_auto.configure(state="disabled")
            self.value_label.configure(text="LOCKED", font=("Consolas", 16, "bold"), text_color="#FF5252")
            self.progress.set(0)
        else:
            self.btn_read.configure(state="normal")
            self.sw_auto.configure(state="normal")
            if self._last_raw_val is None:
                self.value_label.configure(text="---", font=("Consolas", 20, "bold"), text_color="#DCE4EE")
            else:
                self._render_main_value(self._last_raw_val)

    def _sync_bitfield_bounds_for_type(self):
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

    def _on_symbol_committed(self, _expr: str, plan, trigger: str):
        self._last_raw_val = None
        if plan:
            if plan.get("is_float"):
                target_mt = "uint64" if plan.get("suggested_monitor_type") == "uint64" else "uint32"
                if self.var_type.get() != target_mt:
                    self.var_type.set(target_mt)
                    self._sync_bitfield_bounds_for_type()
                self.display_fmt.set("Float")
            elif plan.get("suggested_monitor_type") in MONITOR_TYPES:
                if self.var_type.get() != plan["suggested_monitor_type"]:
                    self.var_type.set(plan["suggested_monitor_type"])
                    self._sync_bitfield_bounds_for_type()

        if trigger == "return" and self.is_var_valid():
            self.execute_read()

    # --- DATA WIDTH, DISPLAY FORMATTING & DYNAMIC BITFIELDS ---
    def _get_data_bits(self) -> int:
        return type_bit_width(self.var_type.get())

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
                min_h += 324
            return min_w, min_h

        min_w, min_h = 675, 115
        if n_bf > 0:
            min_h += 46 + n_bf * 32
        if self.show_plot.get():
            min_h += 264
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

        # Auto-fit font size so 16/32/64-bit binary, octal, hex & decimal readouts stay legible without clipping
        if fmt == "Bin" and bits == 64:
            font_cfg = ("Consolas", 9, "bold")
        elif fmt == "Bin" and bits == 32:
            font_cfg = ("Consolas", 11, "bold")
        elif fmt == "Bin" and bits == 16:
            font_cfg = ("Consolas", 13, "bold")
        elif bits == 64 and fmt in ("Oct", "Hex", "Dec"):
            font_cfg = ("Consolas", 14, "bold")
        elif fmt == "Oct" and bits == 32:
            font_cfg = ("Consolas", 15, "bold")
        else:
            font_cfg = ("Consolas", 20, "bold")

        self.value_label.configure(text=txt, font=font_cfg, text_color="#DCE4EE")

    def _on_format_changed(self, _choice=None):
        """Instantly re-renders cached raw value and plot axis ticks when Fmt or Frac Bits changes."""
        if self._last_raw_val is not None and self.is_var_valid():
            self._render_main_value(self._last_raw_val)
        if self.show_plot.get():
            self.update_plot_visuals()

    def _on_type_changed(self, _choice=None):
        self._sync_bitfield_bounds_for_type()
        if hasattr(self, "sym_ctrl"):
            self.sym_ctrl.revalidate()

        if not self.is_var_valid():
            return

        if self._last_raw_val is not None:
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

        # 5. Oscilloscope Trigger Bar Orientation
        for w in self.trig_ctrl_frame.winfo_children():
            w.grid_forget()
        for c in range(10):
            self.trig_ctrl_frame.grid_columnconfigure(c, weight=0)

        if is_vertical:
            self.trig_ctrl_frame.grid_columnconfigure(3, weight=1)
            self.lbl_trig.grid(row=0, column=0, padx=(4, 2), pady=(3, 1), sticky="w")
            self.seg_trig_mode.grid(row=0, column=1, columnspan=2, padx=2, pady=(3, 1), sticky="w")
            self.btn_trig_arm.grid(row=0, column=3, padx=(2, 4), pady=(3, 1), sticky="e")

            self.cmb_trig_cond.grid(row=1, column=0, columnspan=2, padx=(4, 2), pady=1, sticky="ew")
            self.lbl_trig_lvl.grid(row=1, column=2, padx=(4, 1), pady=1, sticky="e")
            self.ent_trig_lvl.grid(row=1, column=3, padx=(1, 4), pady=1, sticky="ew")

            self.lbl_trig_pre.grid(row=2, column=0, padx=(4, 1), pady=(1, 3), sticky="w")
            self.cmb_trig_pre.grid(row=2, column=1, padx=2, pady=(1, 3), sticky="w")
            self.lbl_trig_status.grid(row=2, column=2, columnspan=2, padx=(4, 4), pady=(1, 3), sticky="ew")
        else:
            self.trig_ctrl_frame.grid_columnconfigure(8, weight=1)
            self.lbl_trig.grid(row=0, column=0, padx=(6, 3), pady=3, sticky="w")
            self.seg_trig_mode.grid(row=0, column=1, padx=2, pady=3)
            self.cmb_trig_cond.grid(row=0, column=2, padx=(5, 3), pady=3)
            self.lbl_trig_lvl.grid(row=0, column=3, padx=(4, 1), pady=3)
            self.ent_trig_lvl.grid(row=0, column=4, padx=(0, 4), pady=3)
            self.lbl_trig_pre.grid(row=0, column=5, padx=(3, 1), pady=3)
            self.cmb_trig_pre.grid(row=0, column=6, padx=(0, 5), pady=3)
            self.btn_trig_arm.grid(row=0, column=7, padx=(2, 6), pady=3)
            self.lbl_trig_status.grid(row=0, column=8, padx=(2, 6), pady=3, sticky="ew")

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
        self._update_trig_ui_state()
        self._recalc_read_tile_height()
        if self.show_bitfields.get():
            if self._last_raw_val is not None:
                self._update_bitfield_labels(self._last_raw_val)
            if self.is_var_valid():
                self.execute_read()

    def toggle_plot(self):
        self._apply_optional_panes()
        self._update_trig_ui_state()
        self._recalc_read_tile_height()
        if not self.show_plot.get() and self._plot_synced:
            self._plot_synced = False
            if self.auto_poll.get() and self.is_var_valid():
                self.execute_read()

    def clear_plot(self):
        self.x_data.clear()
        self.y_data.clear()
        self._stage_x.clear()
        self._stage_y.clear()
        self._sample_idx = 0
        self._trig_x = None
        self._stage_trig_x = None
        self._has_captured_frame = False
        self._trig_prev_val = None
        self._trig_prev_raw = None
        self._trig_force_next = False
        if self.trig_mode.get() in ("Single", "Normal") and self.auto_poll.get():
            self._arm_trigger_state(clear_display=False)
        elif self.trig_mode.get() in ("Single", "Normal"):
            self._trig_state = "IDLE"
        self._update_trig_ui_state()
        if self._plot_synced:
            self._plot_synced = False
            self._follower_trig_active = False
            self._sync_gen += 1
            if self.auto_poll.get() and self.is_var_valid():
                self._poll_start_time = time.monotonic()
                self.execute_read()
        self.update_plot_visuals()

    def toggle_poll(self):
        if self.auto_poll.get():
            if not self.is_var_valid():
                self.auto_poll.set(False)
                return
            if self.trig_mode.get() in ("Single", "Normal"):
                lvl_ok, _, _, err_s = self._get_parsed_trig_level()
                if not lvl_ok:
                    self.auto_poll.set(False)
                    self.app.log_msg(f"[Trigger] Cannot start Auto-Poll: {err_s}.")
                    self._update_trig_ui_state()
                    return
                if self._trig_state in ("IDLE", "CAPTURED"):
                    self._arm_trigger_state(clear_display=(self.trig_mode.get() == "Single"))
            self.app.abort_transfers = False
            self._poll_start_time = time.monotonic()
            self._last_sample_ts = None
            self._plot_synced = False
            self._follower_trig_active = False
            self._sync_gen += 1
            self._update_trig_ui_state()
            if hasattr(self.app, "notify_auto_poll_started"):
                self.app.notify_auto_poll_started(self)
            self.execute_read()
        else:
            self._plot_synced = False
            self._follower_trig_active = False
            self._sync_gen += 1
            self.cancel_poll_timer()
            if self.trig_mode.get() in ("Single", "Normal") and self._trig_state in ("ARMED", "POST"):
                self._trig_state = "IDLE"
            self._update_trig_ui_state()

    # --- SOFTWARE OSCILLOSCOPE TRIGGER ENGINE ---
    def _get_parsed_trig_level(self):
        return parse_trigger_level(self.trig_level.get(), self.trig_cond.get())

    def _format_dt_tag(self) -> str:
        dt = self._avg_dt_ms
        if dt is None:
            dt = float(self.get_poll_interval_ms())
        return f"Δt≈{dt:.0f}ms"

    def _arm_trigger_state(self, clear_display: bool = False):
        buf_sz = self.get_buffer_capacity()
        self._trig_n_pre = parse_pre_trigger_count(self.trig_pre_pct.get(), buf_sz)
        self._trig_state = "ARMED"
        self._trig_prev_val = None
        self._trig_prev_raw = None
        self._trig_post_rem = 0
        self._trig_post_total = 0
        self._trig_force_next = False
        self._stage_x = deque(maxlen=buf_sz)
        self._stage_y = deque(maxlen=buf_sz)
        self._stage_trig_x = None
        if clear_display:
            self.x_data = deque(maxlen=buf_sz)
            self.y_data = deque(maxlen=buf_sz)
            self._trig_x = None
            self._has_captured_frame = False
        elif not self._has_captured_frame:
            while len(self.y_data) > self._trig_n_pre:
                self.x_data.popleft()
                self.y_data.popleft()
            self._trig_x = None

        # If this tile is part of an 'Align Plots' group, arm aligned 'Free' follower plots in lockstep!
        if self._plot_synced and hasattr(self.app, "sync_aligned_followers_on_arm"):
            self.app.sync_aligned_followers_on_arm(self, self._trig_n_pre, self.trig_mode.get(), clear_display)

    def _on_trig_mode_changed(self, _mode_choice=None):
        mode = self.trig_mode.get()
        self._follower_trig_active = False
        self._trig_capture_cnt = 0
        if mode == "Free":
            self._trig_state = "IDLE"
            self._trig_x = None
            self._stage_x.clear()
            self._stage_y.clear()
            self._has_captured_frame = False
            if self._plot_synced and hasattr(self.app, "release_aligned_followers"):
                self.app.release_aligned_followers(self)
        else:
            lvl_ok, _, _, _ = self._get_parsed_trig_level()
            is_streaming = self.auto_poll.get() or bool(getattr(self.app, "read_all_auto", None) and self.app.read_all_auto.get())
            if lvl_ok and is_streaming:
                self._arm_trigger_state(clear_display=(mode == "Single"))
            else:
                self._trig_state = "IDLE"
        self._update_trig_ui_state()
        if self.show_plot.get():
            self.update_plot_visuals()

    def _on_trig_param_changed(self, _choice=None, rearm_if_needed: bool = False):
        if rearm_if_needed and self.trig_mode.get() in ("Single", "Normal"):
            lvl_ok, _, _, _ = self._get_parsed_trig_level()
            if lvl_ok and (self.auto_poll.get() or self._trig_state in ("ARMED", "CAPTURED")):
                self._arm_trigger_state(clear_display=(self.trig_mode.get() == "Single" and self._trig_state == "CAPTURED"))
        self._update_trig_ui_state()
        if self.show_plot.get():
            self.update_plot_visuals()

    def _on_trig_arm_or_force_clicked(self):
        mode = self.trig_mode.get()
        if mode == "Free":
            return
        if not self.is_var_valid():
            self.app.log_msg("[Trigger] Select a valid variable or 0x address before arming.")
            return

        # Clicking 'Force' while ARMED forces T=0 on the next incoming sample!
        if self._trig_state == "ARMED" and (
            self.auto_poll.get() or (hasattr(self.app, "read_all_auto") and self.app.read_all_auto.get())
        ):
            self._trig_force_next = True
            self.lbl_trig_status.configure(text="⚡ Forcing T=0...", text_color="#FFB74D")
            return

        lvl_ok, _, _, err_s = self._get_parsed_trig_level()
        if not lvl_ok:
            self.app.log_msg(f"[Trigger] {err_s}.")
            self._update_trig_ui_state()
            return

        self._trig_capture_cnt = 0
        self._arm_trigger_state(clear_display=True)
        self._update_trig_ui_state()
        if self.show_plot.get():
            self.update_plot_visuals()

        # Start polling automatically if neither widget Auto nor global Read All Auto is running!
        global_auto = bool(hasattr(self.app, "read_all_auto") and self.app.read_all_auto.get())
        if not self.auto_poll.get() and not global_auto:
            if self._plot_synced and hasattr(self.app, "restart_aligned_group_for_trigger"):
                self.app.restart_aligned_group_for_trigger(self)
            else:
                self.auto_poll.set(True)
                self.toggle_poll()

    def _update_trig_ui_state(self):
        if not hasattr(self, "lbl_trig_status") or not self.lbl_trig_status.winfo_exists():
            return
        mode = self.trig_mode.get()
        cond = self.trig_cond.get()

        if mode == "Free":
            self.cmb_trig_cond.configure(state="disabled")
            self.ent_trig_lvl.configure(state="disabled", border_color="#3E4C59")
            self.cmb_trig_pre.configure(state="disabled")
            self.btn_trig_arm.configure(text="Arm", state="disabled", fg_color="#37474F")
            if self._follower_trig_active:
                st_txt = f"⛓ Linked ({self._trig_state})"
                col = "#4DD0E1" if self._trig_state in ("ARMED", "POST") else "#69F0AE"
                self.lbl_trig_status.configure(text=st_txt, text_color=col)
            else:
                self.lbl_trig_status.configure(text="Free-run", text_color="#78909C")
            return

        self.cmb_trig_cond.configure(state="normal")
        self.cmb_trig_pre.configure(state="normal")
        if cond == "Change (≠)":
            self.ent_trig_lvl.configure(state="disabled", border_color="#3E4C59")
            lvl_ok, err_s = True, ""
        else:
            self.ent_trig_lvl.configure(state="normal")
            lvl_ok, _, _, err_s = self._get_parsed_trig_level()
            self.ent_trig_lvl.configure(border_color="#2E7D32" if lvl_ok else "#FF5252")

        if not lvl_ok:
            self.btn_trig_arm.configure(text="Arm", state="disabled", fg_color="#37474F")
            self.lbl_trig_status.configure(text=f"✖ {err_s}", text_color="#FF5252")
            return

        self.btn_trig_arm.configure(state="normal")
        is_streaming = self.auto_poll.get() or bool(
            hasattr(self.app, "read_all_auto") and self.app.read_all_auto.get()
        )

        if self._trig_state == "ARMED" and is_streaming:
            self.btn_trig_arm.configure(text="Force", fg_color="#EF6C00", hover_color="#E65100")
            use_live = (mode == "Single") or (not self._has_captured_frame)
            cur_pre = len(self.y_data if use_live else self._stage_y)
            n_pre = parse_pre_trigger_count(self.trig_pre_pct.get(), self.get_buffer_capacity())
            pre_s = f"Pre {cur_pre}/{n_pre}" if n_pre > 0 else "0% Pre"
            cnt_tag = f"#{self._trig_capture_cnt} • " if (mode == "Normal" and self._trig_capture_cnt > 0) else ""
            self.lbl_trig_status.configure(
                text=f"● {cnt_tag}ARMED ({pre_s}, {self._format_dt_tag()})",
                text_color="#FFD740",
            )
        elif self._trig_state == "POST":
            self.btn_trig_arm.configure(text="Re-Arm", fg_color="#00838F", hover_color="#006064")
            done_n = max(0, self._trig_post_total - self._trig_post_rem)
            self.lbl_trig_status.configure(
                text=f"⚡ TRIG'D (Post {done_n}/{self._trig_post_total})",
                text_color="#4DD0E1",
            )
        elif self._trig_state == "CAPTURED":
            self.btn_trig_arm.configure(text="Re-Arm", fg_color="#00838F", hover_color="#006064")
            tx_s = f" @ X={self._trig_x}" if self._trig_x is not None else ""
            self.lbl_trig_status.configure(
                text=f"✔ CAPTURED{tx_s} ({self._format_dt_tag()})",
                text_color="#00E676",
            )
        else:
            self.btn_trig_arm.configure(text="Arm", fg_color="#00838F", hover_color="#006064")
            self.lbl_trig_status.configure(text="Idle (click Arm)", text_color="#90A4AE")

    def _complete_trigger_capture(self, use_live: bool):
        buf_sz = self.get_buffer_capacity()
        self._trig_capture_cnt += 1
        self._has_captured_frame = True
        if not use_live:
            self.x_data = deque(self._stage_x, maxlen=buf_sz)
            self.y_data = deque(self._stage_y, maxlen=buf_sz)
            self._trig_x = self._stage_trig_x

        mode = self.trig_mode.get()
        self._last_tick_event = ("CAPTURED", mode)

        if mode == "Single":
            self._trig_state = "CAPTURED"
            if self.auto_poll.get() and not self._plot_synced:
                self.auto_poll.set(False)
                self.cancel_poll_timer()
            self.app.log_msg(
                f"[Trigger] Single capture complete on '{self.var_name.get().strip()}' "
                f"({len(self.y_data)} samples, T=0 @ X={self._trig_x}, {self._format_dt_tag()})."
            )
        else:
            # Normal mode: keep captured trace frozen on display and immediately stage next trigger!
            self._stage_x = deque(maxlen=buf_sz)
            self._stage_y = deque(maxlen=buf_sz)
            self._stage_trig_x = None
            self._trig_prev_val = None
            self._trig_prev_raw = None
            self._trig_force_next = False
            self._trig_state = "ARMED"

        self._update_trig_ui_state()
        if self.show_plot.get():
            self.update_plot_visuals()

    # --- FOLLOWER HOOKS FOR MULTI-PLOT 'ALIGN PLOTS' CROSS-TRIGGERING ---
    def _follower_sync_arm(self, n_pre: int, master_mode: str, clear_display: bool, start_x: int):
        buf_sz = self.get_buffer_capacity()
        self._follower_trig_active = True
        self._follower_mode = master_mode
        self._trig_n_pre = n_pre
        self._trig_state = "ARMED"
        self._stage_x = deque(maxlen=buf_sz)
        self._stage_y = deque(maxlen=buf_sz)
        self._stage_trig_x = None
        self._sample_idx = start_x
        if clear_display:
            self.x_data = deque(maxlen=buf_sz)
            self.y_data = deque(maxlen=buf_sz)
            self._trig_x = None
            self._has_captured_frame = False
        self._update_trig_ui_state()
        if self.show_plot.get():
            self.update_plot_visuals()

    def _follower_sync_release(self):
        self._follower_trig_active = False
        self._trig_state = "IDLE"
        self._trig_x = None
        self._stage_x.clear()
        self._stage_y.clear()
        self._has_captured_frame = False
        self._update_trig_ui_state()
        if self.show_plot.get():
            self.update_plot_visuals()

    def _follower_sync_fire(self, trig_x: int, post_total: int):
        if not self._follower_trig_active:
            return
        use_live = (self._follower_mode == "Single") or (not self._has_captured_frame)
        if use_live:
            self._trig_x = trig_x
        else:
            self._stage_trig_x = trig_x
        self._trig_post_total = post_total
        self._trig_post_rem = post_total
        if post_total == 0:
            self._follower_sync_complete()
        else:
            self._trig_state = "POST"
            self._update_trig_ui_state()
            if use_live and self.show_plot.get():
                self.update_plot_visuals()

    def _follower_sync_complete(self):
        if not self._follower_trig_active:
            return
        buf_sz = self.get_buffer_capacity()
        use_live = (self._follower_mode == "Single") or (not self._has_captured_frame)
        self._has_captured_frame = True
        if not use_live:
            self.x_data = deque(self._stage_x, maxlen=buf_sz)
            self.y_data = deque(self._stage_y, maxlen=buf_sz)
            self._trig_x = self._stage_trig_x
        if self._follower_mode == "Single":
            self._trig_state = "CAPTURED"
        else:
            self._stage_x = deque(maxlen=buf_sz)
            self._stage_y = deque(maxlen=buf_sz)
            self._stage_trig_x = None
            self._trig_state = "ARMED"
        self._update_trig_ui_state()
        if self.show_plot.get():
            self.update_plot_visuals()

    def _ingest_plot_sample(self, numeric_val: float, raw_val: int = None):
        now_ts = time.monotonic()
        if self._last_sample_ts is not None:
            dt = (now_ts - self._last_sample_ts) * 1000.0
            if 5.0 <= dt <= 60000.0:
                self._avg_dt_ms = dt if self._avg_dt_ms is None else (0.7 * self._avg_dt_ms + 0.3 * dt)
        self._last_sample_ts = now_ts
        self._last_tick_event = None

        buf_sz = self.get_buffer_capacity()
        mode = self.trig_mode.get()

        # 1. Standard Free-Running Strip Chart
        if mode == "Free" and not self._follower_trig_active:
            self._trig_x = None
            self.x_data.append(self._sample_idx)
            self.y_data.append(numeric_val)
            self._sample_idx += 1
            if self.show_plot.get():
                self.update_plot_visuals()
            return

        # 2. Aligned Follower Plot driven by a Trigger Master in 'Align Plots'
        if mode == "Free" and self._follower_trig_active:
            if self._trig_state == "CAPTURED":
                return
            use_live = (self._follower_mode == "Single") or (not self._has_captured_frame)
            tx, ty = (self.x_data, self.y_data) if use_live else (self._stage_x, self._stage_y)
            sample_x = self._sample_idx
            self._sample_idx += 1
            if self._trig_state == "ARMED":
                if self._trig_n_pre > 0:
                    tx.append(sample_x)
                    ty.append(numeric_val)
                    # Leave +1 slot temporarily so if master fires on this exact tick, T=0 sample is kept!
                    while len(ty) > (self._trig_n_pre + 1):
                        tx.popleft()
                        ty.popleft()
                else:
                    tx.clear()
                    ty.clear()
                    tx.append(sample_x)
                    ty.append(numeric_val)
                if use_live and self.show_plot.get():
                    self.update_plot_visuals()
            elif self._trig_state == "POST":
                tx.append(sample_x)
                ty.append(numeric_val)
                self._trig_post_rem = max(0, self._trig_post_rem - 1)
                if use_live and self.show_plot.get():
                    self.update_plot_visuals()
            return

        # 3. Active Trigger Master ('Single' or 'Normal')
        if self._trig_state == "CAPTURED":
            return

        lvl_ok, lvl_f, lvl_mask, _ = self._get_parsed_trig_level()
        if not lvl_ok:
            return

        if self._trig_state == "IDLE":
            self._arm_trigger_state(clear_display=(mode == "Single"))

        n_pre = parse_pre_trigger_count(self.trig_pre_pct.get(), buf_sz)
        self._trig_n_pre = n_pre
        use_live = (mode == "Single") or (not self._has_captured_frame)
        tx, ty = (self.x_data, self.y_data) if use_live else (self._stage_x, self._stage_y)
        sample_x = self._sample_idx
        self._sample_idx += 1

        if self._trig_state == "ARMED":
            cond = self.trig_cond.get()
            fired = bool(self._trig_force_next) or evaluate_sample_trigger(
                cond=cond,
                curr_val=numeric_val,
                curr_raw=raw_val,
                prev_val=self._trig_prev_val,
                prev_raw=self._trig_prev_raw,
                level_float=lvl_f,
                level_mask=lvl_mask,
            )
            if not math.isnan(numeric_val):
                self._trig_prev_val = numeric_val
                self._trig_prev_raw = raw_val

            if not fired:
                if n_pre > 0:
                    tx.append(sample_x)
                    ty.append(numeric_val)
                    while len(ty) > n_pre:
                        tx.popleft()
                        ty.popleft()
                else:
                    tx.clear()
                    ty.clear()
                self._update_trig_ui_state()
                if use_live and self.show_plot.get():
                    self.update_plot_visuals()
                return

            # Trigger FIRED at sample_x!
            self._trig_force_next = False
            while len(ty) > n_pre:
                tx.popleft()
                ty.popleft()
            tx.append(sample_x)
            ty.append(numeric_val)

            post_total = max(0, buf_sz - n_pre - 1)
            self._trig_post_total = post_total
            self._trig_post_rem = post_total
            if use_live:
                self._trig_x = sample_x
            else:
                self._stage_trig_x = sample_x
            self._last_tick_event = ("FIRED", sample_x, post_total)

            if post_total == 0:
                self._complete_trigger_capture(use_live)
            else:
                self._trig_state = "POST"
                self._update_trig_ui_state()
                if use_live and self.show_plot.get():
                    self.update_plot_visuals()
            return

        if self._trig_state == "POST":
            tx.append(sample_x)
            ty.append(numeric_val)
            self._trig_post_rem = max(0, self._trig_post_rem - 1)
            if self._trig_post_rem == 0:
                self._complete_trigger_capture(use_live)
            else:
                self._update_trig_ui_state()
                if use_live and self.show_plot.get():
                    self.update_plot_visuals()

    def show_special_status(self, label_txt: str, color: str = "#FFB74D", from_sync_tick: bool = False):
        if not self.winfo_exists():
            return
        if not self.is_var_valid():
            self.value_label.configure(text="LOCKED", font=("Consolas", 16, "bold"), text_color="#FF5252")
            self.progress.set(0)
            return
        self.value_label.configure(text=label_txt, font=("Consolas", 18, "bold"), text_color=color)
        self.progress.set(0)
        if from_sync_tick:
            self._ingest_plot_sample(float("nan"), raw_val=None)

    def execute_read(self, halted_only=False):
        if not self.winfo_exists() or not self.is_var_valid():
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
            self.auto_poll.set(False)
            self._plot_synced = False
            self.cancel_poll_timer()
            self.sym_ctrl.revalidate()
            if err_msg:
                self.app.log_msg(err_msg)
            return

        access_align = min(elem_bytes, 4)
        if plan["is_static"] and access_align > 1 and (int(plan["static_addr"], 16) % access_align) != 0:
            sug = plan.get("suggested_type")
            hint = f" Switch Type to '{sug}'." if sug else " Reduce Type width to 8/16-bit."
            self.show_special_status("ALIGN", "#FFB74D")
            self.auto_poll.set(False)
            self._plot_synced = False
            self.cancel_poll_timer()
            self.app.log_msg(
                f"Alignment Guard: '{name.strip()}' resolved to {plan['static_addr']}, "
                f"which is not {access_align}-byte aligned for {v_type}.{hint}"
            )
            return

        req_interval = self.get_poll_interval_ms()
        read_bits = elem_bytes * 8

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
                                addr_hex, p_err = execute_address_plan(plan, ocd, final_align=access_align)
                                if not addr_hex:
                                    special_tag = p_err or "ERR"
                                    return None
                                resolved_hex = addr_hex
                                return ocd.send(format_ocd_read_cmd(addr_hex, bits=read_bits))

                            if halted_only or self.app.target_halted_at_bp:
                                read_output = _do_planned_read()
                            else:
                                state = ocd.send("[target current] curstate")
                                if "halted" in state:
                                    if not (hasattr(self.app, "has_armed_conditional_bp") and self.app.has_armed_conditional_bp()):
                                        self.after(0, self.app.disable_all_auto_poll)
                                    read_output = _do_planned_read()
                                else:
                                    ocd.send("halt; wait_halt")
                                    try:
                                        read_output = _do_planned_read()
                                    finally:
                                        ocd.send("resume")
                            ok = (special_tag in ("NULL", "UNALIGNED")) or (
                                parse_ocd_scalar_word(read_output, bits=read_bits) is not None
                            )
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
                        and self.is_var_valid()
                        and not self._plot_synced
                        and not halted_only
                        and my_gen == self._sync_gen
                        and not getattr(self.app, "abort_transfers", False)
                    ):
                        self._poll_timer = self.after(self.get_poll_interval_ms(), self.execute_read)

                self.after(0, _finish_ui)

        threading.Thread(target=_read_task, daemon=True).start()

    def process_read_result(self, response, sync_gen=None, from_sync_tick=False, skip_plot_append=False):
        if not self.winfo_exists() or not self.is_var_valid():
            return
        if sync_gen is not None and sync_gen != self._sync_gen:
            return

        buf_sz = self.get_buffer_capacity()
        if self.y_data.maxlen != buf_sz:
            self.x_data = deque(self.x_data, maxlen=buf_sz)
            self.y_data = deque(self.y_data, maxlen=buf_sz)

        bits = self._get_data_bits()
        parsed_word = parse_ocd_scalar_word(response, bits=bits)
        if parsed_word is not None:
            try:
                v_type = self.var_type.get()
                is_signed = v_type.startswith("int")
                raw_val = parsed_word & ((1 << bits) - 1)
                self._last_raw_val = raw_val

                val = raw_val
                if is_signed and (raw_val & (1 << (bits - 1))):
                    val = raw_val - (1 << bits)

                fmt = self.display_fmt.get()
                if fmt == "Float" and bits in (16, 32, 64):
                    if bits == 64:
                        f_val = struct.unpack("<d", struct.pack("<Q", raw_val))[0]
                    elif bits == 32:
                        f_val = struct.unpack("<f", struct.pack("<I", raw_val))[0]
                    else:
                        f_val = struct.unpack("<e", struct.pack("<H", raw_val))[0]
                    numeric_val = f_val if math.isfinite(f_val) else float("nan")
                    ratio = 0.0
                else:
                    f_bits = self._get_frac_bits()
                    numeric_val = val / (1 << f_bits) if f_bits > 0 else val
                    min_v = -(1 << (bits - 1)) if is_signed else 0
                    max_v = (1 << (bits - 1)) - 1 if is_signed else (1 << bits) - 1
                    ratio = (val - min_v) / (max_v - min_v) if max_v > min_v else 0

                self._render_main_value(raw_val)
                self.progress.set(max(0.0, min(ratio, 1.0)))

                if self.show_bitfields.get():
                    self._update_bitfield_labels(raw_val)

                if not skip_plot_append:
                    self._ingest_plot_sample(numeric_val, raw_val=raw_val)
                return
            except ValueError:
                pass

        if from_sync_tick and not skip_plot_append:
            self._ingest_plot_sample(float("nan"), raw_val=None)

    def update_plot_visuals(self):
        xs = list(self.x_data)
        # Convert to float64 for Matplotlib/NumPy so uint64 values >= 2^63 never raise OverflowError in C int64 arrays
        ys = [float(v) for v in self.y_data]
        if len(xs) != len(ys):
            xs = list(range(len(ys)))

        buf_sz = self.y_data.maxlen if self.y_data.maxlen else 100
        in_scope_mode = (self.trig_mode.get() != "Free") or self._follower_trig_active
        if in_scope_mode and xs:
            idx_min, idx_max = xs[0], xs[0] + max(1, buf_sz - 1)
        elif xs and xs[-1] >= buf_sz:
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
        is_signed = self.var_type.get().startswith("int")
        lo_b = -(1 << (bits - 1)) if is_signed else 0
        hi_b = (1 << (bits - 1)) - 1 if is_signed else (1 << bits) - 1

        def _val_tick_fmt(v, _pos):
            if not math.isfinite(v):
                return ""
            if fmt in ("Hex", "Bin", "Oct") and f_bits == 0:
                iv = int(round(v))
                if iv < lo_b or iv > hi_b:
                    return ""
                tick_fmt = "Hex" if (fmt == "Bin" and bits >= 32) else fmt
                return format_monitor_word(
                    iv,
                    bits=bits,
                    is_signed=False,
                    fmt=tick_fmt,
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

        # Render optional Trigger Threshold line (cyan ':') and T=0 Trigger Marker (gold '--')
        mode = self.trig_mode.get()
        cond = self.trig_cond.get()
        show_lvl = (mode != "Free") and (cond in LEVEL_LINE_CONDITIONS)
        lvl_ok, lvl_f, _, _ = self._get_parsed_trig_level() if show_lvl else (False, None, None, "")
        if show_lvl and lvl_ok and lvl_f is not None:
            if is_vert:
                self.trig_lvl_line.set_xdata([lvl_f, lvl_f])
                self.trig_lvl_line.set_ydata([idx_min, idx_max])
            else:
                self.trig_lvl_line.set_xdata([idx_min, idx_max])
                self.trig_lvl_line.set_ydata([lvl_f, lvl_f])
            self.trig_lvl_line.set_visible(True)
        else:
            self.trig_lvl_line.set_visible(False)

        tx = self._trig_x
        if in_scope_mode and tx is not None and (idx_min <= tx <= idx_max):
            v_lo, v_hi = val_bounds
            span_v = v_hi - v_lo
            if is_vert:
                self.trig_pos_line.set_xdata([v_lo, v_hi])
                self.trig_pos_line.set_ydata([tx, tx])
                self.trig_marker_txt.set_position((v_hi - 0.03 * span_v, tx))
                self.trig_marker_txt.set_ha("right")
                self.trig_marker_txt.set_va("bottom")
            else:
                self.trig_pos_line.set_xdata([tx, tx])
                self.trig_pos_line.set_ydata([v_lo, v_hi])
                self.trig_marker_txt.set_position((tx, v_hi - 0.03 * span_v))
                self.trig_marker_txt.set_ha("left")
                self.trig_marker_txt.set_va("top")
            self.trig_pos_line.set_visible(True)
            self.trig_marker_txt.set_visible(True)
        else:
            self.trig_pos_line.set_visible(False)
            self.trig_marker_txt.set_visible(False)

        self.canvas.draw_idle()

    # --- LAYOUT PERSISTENCE & CLEANUP ---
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
            "trig_mode": self.trig_mode.get(),
            "trig_cond": self.trig_cond.get(),
            "trig_level": self.trig_level.get(),
            "trig_pre_pct": self.trig_pre_pct.get(),
            "bitfields": bfs,
        }

    def set_state(self, state):
        self._bf_backup.clear()
        self._last_raw_val = None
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

        t_mode = state.get("trig_mode", "Free")
        self.trig_mode.set(t_mode if t_mode in TRIG_MODES else "Free")
        t_cond = state.get("trig_cond", "Rising ↗")
        self.trig_cond.set(t_cond if t_cond in TRIG_CONDITIONS else "Rising ↗")
        self.trig_level.set(str(state.get("trig_level", "1")))
        t_pre = state.get("trig_pre_pct", "25%")
        self.trig_pre_pct.set(t_pre if t_pre in TRIG_PRE_CHOICES else "25%")
        self._trig_state = "IDLE"
        self._trig_x = None
        self._has_captured_frame = False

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

        self.var_name.set(state.get("var_name", ""))
        self.sym_ctrl.revalidate()

        self._apply_optional_panes()
        self._update_trig_ui_state()
        if "h" not in state and (self.show_bitfields.get() or self.show_plot.get()):
            self._recalc_read_tile_height()

        if state.get("auto_poll", False) and self.is_var_valid():
            self.auto_poll.set(True)
            self.toggle_poll()

    def destroy(self):
        self.cancel_poll_timer()
        if self._bf_count_timer is not None:
            try:
                self.after_cancel(self._bf_count_timer)
            except Exception:
                pass
            self._bf_count_timer = None
        if hasattr(self, "fig") and self.fig is not None:
            try:
                self.fig.clear()
            except Exception:
                pass
        super().destroy()