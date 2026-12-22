# widgets_read_monitor.py
import threading
import time
from collections import deque
import customtkinter as ctk

from core.elf_dwarf import execute_address_plan
from core.ocd_backend import OpenOCDSession, format_ocd_read_cmd, parse_ocd_scalar_word
from core.ocd_logger import debug_logger
from core.read_trigger import (
    TRIG_CONDITIONS,
    TRIG_MODES,
    TRIG_PRE_CHOICES,
)
from gui.gui_autocomplete import SymbolAutocomplete
from widgets.read_monitor_bitfields import ReadMonitorBitfieldsMixin
from widgets.read_monitor_channels import ReadMonitorChannelsMixin
from widgets.read_monitor_plot import ReadMonitorPlotMixin
from widgets.read_monitor_trigger import ReadMonitorTriggerMixin
from widgets.widgets_base import (
    BITFIELD_FORMATS,
    MONITOR_FORMATS,
    MONITOR_TYPES,
    BaseWidget,
    format_monitor_word,
    type_bit_width,
)

debug_logger.register_module("widgets_read_monitor", __file__)


class ReadMonitor(
    ReadMonitorChannelsMixin,
    ReadMonitorBitfieldsMixin,
    ReadMonitorPlotMixin,
    ReadMonitorTriggerMixin,
    BaseWidget,
):
    # --- SINGLE / MULTI-VARIABLE (1..4 CH) READ, OVERLAPPING PLOT, FORMAT & BITFIELD WIDGET ---
    SUPPORTS_PORTRAIT = True
    MAX_AUTO_TILE_H_LANDSCAPE = 640
    MAX_AUTO_TILE_H_PORTRAIT = 835
    MAX_OVERLAY_LABELS = 6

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
        self.y_axis_mode = ctk.StringVar(value="Shared")  # "Shared" | "Norm"
        self.auto_scale = ctk.BooleanVar(value=True)
        self.y_min = ctk.StringVar(value="-10")
        self.y_max = ctk.StringVar(value="100")

        self.x_data = deque(maxlen=100)
        self._sample_idx = 0

        # Phase-1 Software Oscilloscope Trigger State
        self.trig_mode = ctk.StringVar(value="Free")
        self.trig_cond = ctk.StringVar(value="Rising ↗")
        self.trig_level = ctk.StringVar(value="1")
        self.trig_pre_pct = ctk.StringVar(value="25%")
        self.trig_src = ctk.StringVar(value="")  # Empty/'Self' = CH1, 'CH2'..'CH4', or external expr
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
        self._stage_ts = deque()
        self._init_channels_model(buf_sz=100)
        self._stage_trig_x = None
        self._last_sample_ts = None
        self._avg_dt_ms = None
        self._last_tick_event = None
        self._follower_trig_active = False
        self._follower_mode = "Free"

        # Free-Plot Trigger Event Overlay Markers ('Mark:' from another widget)
        self._x_timestamps = deque(maxlen=100)
        self._overlay_marks = deque(maxlen=64)  # [{"ts": float, "x_pos": float|None, "finalized": bool, "label": str}]
        self._mark_source_spec = "none"         # "none" | "*ALL*" | "var:<name>" | "bp:<key>"
        self._mark_source_widget = None
        self._picker_popup = None
        self.src_sym_ctrl = None

        self._busy = False
        self._poll_timer = None
        self._poll_start_time = 0.0
        self._plot_synced = False
        self._sync_gen = 0
        self._last_logged_array_res = None
        self._last_raw_val = None
        self._bf_count_timer = None
        self._bf_backup = {}

        # --- TOP CHANNEL BAR & CONFIG CONTROLS ---
        self.header_wrap = ctk.CTkFrame(self, fg_color="transparent")
        self.header_wrap.pack(fill="x")

        self.config_frame = ctk.CTkFrame(self.header_wrap, fg_color="transparent")
        self.config_frame.pack(fill="x", padx=10, pady=(4, 4))

        self.lbl_title = ctk.CTkLabel(self.config_frame, text="Read | Name:")
        self.name_entry = ctk.CTkEntry(self.config_frame, textvariable=self.var_name, width=116)
        self.btn_add_ch_inline = ctk.CTkButton(
            self.config_frame,
            text="+ Ch",
            width=40,
            height=24,
            font=("Consolas", 10, "bold"),
            fg_color="#00838F",
            hover_color="#006064",
            command=self.add_channel,
        )
        if hasattr(self.app, "_tip"):
            try:
                self.app._tip(
                    self.btn_add_ch_inline,
                    "Add another variable channel to this monitor (up to 4 channels with color-coded column & overlapping traces)",
                )
            except Exception:
                pass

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

        # --- READOUT (1-CH OR MULTI-CH STACKED COLUMN) & POLL CONTROLS ---
        self.readout_wrap = ctk.CTkFrame(self, fg_color="transparent")
        self.readout_wrap.pack(fill="x")

        self._build_channels_ui()

        self.display_frame = ctk.CTkFrame(self.readout_wrap, fg_color="transparent")
        self.display_frame.pack(fill="x", padx=15, pady=(4, 8))

        self.value_label = ctk.CTkLabel(
            self.display_frame, text="---", font=("Consolas", 20, "bold"), width=120, anchor="w"
        )
        self.progress = ctk.CTkProgressBar(self.display_frame)
        self.progress.set(0)
        self.lbl_multi_poll_hint = ctk.CTkLabel(
            self.display_frame,
            text="Coherent single-halt sampling",
            font=("Consolas", 10),
            text_color="#78909C",
            anchor="w",
        )

        self.ms_entry = ctk.CTkEntry(self.display_frame, textvariable=self.poll_interval, width=50)
        self.lbl_ms = ctk.CTkLabel(self.display_frame, text="ms")
        self.sw_auto = ctk.CTkSwitch(
            self.display_frame, text="Auto", variable=self.auto_poll, command=self.toggle_poll
        )
        self.btn_read = ctk.CTkButton(self.display_frame, text="Read Now", width=80, command=self.execute_read)

        # --- LAZY OPTIONAL PANES (BUILT ON DEMAND WHEN BITFIELDS / PLOT IS ENABLED) ---
        self._bf_ui_built = False
        self.bf_frame = None
        self.bf_ctrl_frame = None
        self.bf_rows_frame = None
        self.bitfield_rows = []

        self._plot_ui_built = False
        self.plot_frame = None
        self.plot_ctrl_frame = None
        self.trig_ctrl_frame = None
        self.fig = None
        self.ax = None
        self.canvas = None
        self.ch_lines = []
        self.line = None
        self._plot_legend = None
        self._last_legend_sig = None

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
                elem_bytes_getter=self._get_elem_bytes,
                on_validation_changed=self._on_var_validation_changed,
                on_commit=self._on_symbol_committed,
            )
        )

    @staticmethod
    def _monotonic_now() -> float:
        """Patch-safe monotonic clock accessor (respects patch('widgets.widgets_read_monitor.time.monotonic'))."""
        return time.monotonic()

    # --- AUTOCOMPLETE & STRICT VALIDATION LOCKING ---
    def _hide_symbol_popups(self):
        super()._hide_symbol_popups()
        if self.src_sym_ctrl is not None:
            try:
                self.src_sym_ctrl.hide_popup()
            except Exception:
                pass
        self._close_picker_popup()

    def on_symbol_files_updated(self):
        super().on_symbol_files_updated()
        self._revalidate_inactive_channels()
        self._apply_overall_validity_ui()
        if self.src_sym_ctrl is not None:
            try:
                self.src_sym_ctrl.revalidate()
            except Exception:
                pass
        self._refresh_channel_pills()
        self._refresh_multi_readout_rows()
        self._update_trig_ui_state()

    def is_var_valid(self) -> bool:
        if self.is_multichannel():
            return self.has_any_valid_channel()
        return bool(getattr(self, "sym_ctrl", None) and self.sym_ctrl.is_valid)

    def _is_active_channel_valid(self) -> bool:
        return bool(getattr(self, "sym_ctrl", None) and self.sym_ctrl.is_valid)

    def resolve_address_plan(self, addr_str: str, elem_bytes: int = None):
        if hasattr(self, "sym_ctrl") and addr_str == self.var_name.get():
            if not self.sym_ctrl.is_valid:
                return None, self.sym_ctrl.validation_reason
        return super().resolve_address_plan(addr_str, elem_bytes=elem_bytes)

    def _apply_overall_validity_ui(self):
        any_valid = self.is_var_valid()
        act_valid = self._is_active_channel_valid()
        if not any_valid:
            if self.auto_poll.get():
                self.auto_poll.set(False)
            self._plot_synced = False
            self._sync_gen += 1
            self.cancel_poll_timer()
            self.btn_read.configure(state="disabled")
            self.sw_auto.configure(state="disabled")
            self.configure(border_color="#FF5252")
        else:
            self.btn_read.configure(state="normal")
            self.sw_auto.configure(state="normal")
            self.configure(border_color=self._base_border_color)

        if not self.is_multichannel():
            if not act_valid:
                self._last_raw_val = None
                self.value_label.configure(text="LOCKED", font=("Consolas", 16, "bold"), text_color="#FF5252")
                self.progress.set(0)
            elif self._last_raw_val is None:
                self.value_label.configure(text="---", font=("Consolas", 20, "bold"), text_color="#DCE4EE")
            else:
                self._render_main_value(self._last_raw_val)

    def _on_var_validation_changed(self, is_valid: bool, reason: str, plan):
        if getattr(self, "channels", None) and 0 <= self.active_ch_idx < len(self.channels):
            ch = self.channels[self.active_ch_idx]
            if not self._switching_channel:
                ch["var_name"] = self.var_name.get()
            ch["is_valid"] = bool(is_valid)
            ch["validation_reason"] = reason or ""
            ch["plan"] = plan if is_valid else None
            if not is_valid:
                ch["last_raw_val"] = None
                ch["special_status"] = None
                self._last_raw_val = None

        self._apply_overall_validity_ui()
        if self.is_multichannel():
            self._refresh_channel_pills()
            self._refresh_multi_readout_rows()

    def _on_symbol_committed(self, _expr: str, plan, trigger: str):
        self._last_raw_val = None
        if getattr(self, "channels", None) and 0 <= self.active_ch_idx < len(self.channels):
            self.channels[self.active_ch_idx]["last_raw_val"] = None
            self.channels[self.active_ch_idx]["special_status"] = None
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

        self._sync_active_vars_to_channel()
        if self.is_multichannel():
            self._refresh_channel_pills()
            self._refresh_multi_readout_rows()

        if trigger == "return" and self.is_var_valid():
            self.execute_read()

    # --- DATA WIDTH & DISPLAY FORMATTING ---
    def _get_data_bits(self) -> int:
        return type_bit_width(self.var_type.get())

    def _get_frac_bits(self) -> int:
        try:
            return max(0, int(self.frac_bits.get()))
        except ValueError:
            return 0

    def _get_min_content_size(self):
        is_vert = getattr(self, "_is_vertical", False) and self.SUPPORTS_PORTRAIT
        if self.show_bitfields.get():
            if self._bf_ui_built:
                n_bf = len(self.bitfield_rows)
            else:
                try:
                    n_bf = max(1, int(self.num_bitfields.get() or 4))
                except ValueError:
                    n_bf = 4
        else:
            n_bf = 0
        n_ch = len(getattr(self, "channels", [None]))
        extra_ch_h = (32 + n_ch * 31) if n_ch > 1 else 0

        if is_vert:
            min_w, min_h = 260, 238 + extra_ch_h
            if n_bf > 0:
                min_h += 58 + n_bf * 54
            if self.show_plot.get():
                min_h += 374
            return min_w, min_h

        min_w, min_h = 695, 115 + extra_ch_h
        if n_bf > 0:
            min_h += 46 + n_bf * 32
        if self.show_plot.get():
            min_h += 292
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
        self._sync_active_vars_to_channel()
        if self._last_raw_val is not None and self._is_active_channel_valid() and not self.is_multichannel():
            self._render_main_value(self._last_raw_val)
        if self.is_multichannel():
            self._refresh_multi_readout_rows()
        if self.show_plot.get():
            self.update_plot_visuals()

    def _on_type_changed(self, _choice=None):
        self._sync_bitfield_bounds_for_type()
        self._sync_active_vars_to_channel()
        if hasattr(self, "sym_ctrl"):
            self.sym_ctrl.revalidate()

        if self.is_multichannel():
            self._refresh_multi_readout_rows()

        if not self.is_var_valid():
            return

        if self._last_raw_val is not None and self._is_active_channel_valid():
            if not self.is_multichannel():
                self._render_main_value(self._last_raw_val)
            if self.show_bitfields.get():
                self._update_bitfield_labels(self._last_raw_val)

        self.execute_read()

    # --- ORIENTATION REFLOW (LANDSCAPE / PORTRAIT) ---
    def _layout_display_frame(self, is_vertical: bool):
        for w in self.display_frame.winfo_children():
            w.grid_forget()
        for c in range(6):
            self.display_frame.grid_columnconfigure(c, weight=0)

        if self.is_multichannel():
            n_ch = len(self.channels)
            self.lbl_multi_poll_hint.configure(text=f"{n_ch} channels • single-halt coherent read")
            if is_vertical:
                self.display_frame.grid_columnconfigure(0, weight=1)
                self.btn_read.grid(row=0, column=0, padx=(2, 4), pady=2, sticky="w")
                self.sw_auto.grid(row=0, column=1, padx=4, pady=2, sticky="w")
                self.ms_entry.grid(row=0, column=2, padx=(4, 2), pady=2, sticky="e")
                self.lbl_ms.grid(row=0, column=3, padx=(0, 2), pady=2, sticky="w")
            else:
                self.display_frame.grid_columnconfigure(0, weight=1)
                self.lbl_multi_poll_hint.grid(row=0, column=0, padx=(2, 8), pady=1, sticky="w")
                self.ms_entry.grid(row=0, column=1, padx=(8, 2), pady=1)
                self.lbl_ms.grid(row=0, column=2, padx=(0, 6), pady=1)
                self.sw_auto.grid(row=0, column=3, padx=6, pady=1)
                self.btn_read.grid(row=0, column=4, padx=(6, 0), pady=1)
            return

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

    def _apply_orientation(self, is_vertical: bool):
        # 1. Config Frame
        for w in self.config_frame.winfo_children():
            w.grid_forget()
        for c in range(13):
            self.config_frame.grid_columnconfigure(c, weight=0)

        if is_vertical:
            self.config_frame.grid_columnconfigure(1, weight=1)
            self.config_frame.grid_columnconfigure(3, weight=1)

            self.lbl_title.grid(row=0, column=0, columnspan=2, padx=(4, 2), pady=(2, 2), sticky="w")
            if not self.is_multichannel():
                self.btn_add_ch_inline.grid(row=0, column=2, padx=2, pady=(2, 2), sticky="e")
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
            col_off = 2
            if not self.is_multichannel():
                self.btn_add_ch_inline.grid(row=0, column=2, padx=(2, 4), pady=2)
                col_off = 3
            self.lbl_type.grid(row=0, column=col_off, padx=(6, 2), pady=2)
            self.type_combo.grid(row=0, column=col_off + 1, padx=2, pady=2)
            self.lbl_fmt.grid(row=0, column=col_off + 2, padx=(6, 2), pady=2)
            self.fmt_combo.grid(row=0, column=col_off + 3, padx=2, pady=2)
            self.lbl_frac.grid(row=0, column=col_off + 4, padx=(6, 2), pady=2)
            self.frac_entry.grid(row=0, column=col_off + 5, padx=2, pady=2)
            self.chk_bf.grid(row=0, column=col_off + 6, padx=(8, 4), pady=2)
            self.chk_plot.grid(row=0, column=col_off + 7, padx=4, pady=2)
            self.btn_close.grid(row=0, column=col_off + 8, padx=(6, 4), pady=2)

        # 2. Readout & Poll Frame
        self._layout_display_frame(is_vertical)
        if self.is_multichannel():
            self._refresh_channel_pills()
            self._refresh_multi_readout_rows()

        # 3. Optional Bitfields & Plot Panes (reflowed only once built)
        if getattr(self, "_bf_ui_built", False):
            self._layout_bitfields_pane(is_vertical)
        else:
            self._update_active_channel_header_accent()

        if getattr(self, "_plot_ui_built", False):
            self._layout_plot_pane(is_vertical)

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
            self._ensure_bitfields_ui()
            bf_pack_kw = {"fill": "x", "padx": 12, "pady": (0, 8), "in_": self._inner_frame}
            if (
                self._plot_ui_built
                and self.plot_frame is not None
                and self.plot_frame.winfo_manager() == "pack"
            ):
                bf_pack_kw["before"] = self.plot_frame
            self.bf_frame.pack(**bf_pack_kw)
            self._adopted_children.add(self.bf_frame)
        elif self._bf_ui_built and self.bf_frame is not None:
            self.bf_frame.pack_forget()

        if self.show_plot.get():
            self._ensure_plot_ui()
            self.plot_frame.pack(fill="both", expand=True, padx=12, pady=(0, 10), in_=self._inner_frame)
            self._adopted_children.add(self.plot_frame)
            self.update_plot_visuals()
        elif self._plot_ui_built and self.plot_frame is not None:
            self.plot_frame.pack_forget()

        self._on_viewport_configure()

    def _recalc_read_tile_height(self):
        is_vert = getattr(self, "_is_vertical", False)
        _, min_content_h = self._get_min_content_size()
        desired_h = ((min_content_h + 30 + self.GRID_SNAP - 1) // self.GRID_SNAP) * self.GRID_SNAP

        if not self.show_bitfields.get() and not self.show_plot.get():
            if not self.is_multichannel():
                target_h = max(self._tile_w + 20, 260) if is_vert else 145
            else:
                target_h = max(self._tile_w + 20, desired_h) if is_vert else max(185, desired_h)
            self.set_tile_size(h=target_h)
            return

        max_auto = self.MAX_AUTO_TILE_H_PORTRAIT if is_vert else self.MAX_AUTO_TILE_H_LANDSCAPE
        if self.is_multichannel():
            max_auto += 120
        if self.show_bitfields.get() and self.show_plot.get():
            max_auto += 180

        cap_h = max(max_auto, self._tile_h) if desired_h > self._tile_h else max_auto
        target_h = min(desired_h, cap_h)
        if is_vert:
            target_h = max(self._tile_w + 20, target_h)
        self.set_tile_size(h=target_h)

    def toggle_poll(self):
        if self.auto_poll.get():
            if not self.is_var_valid():
                self.auto_poll.set(False)
                return
            if self.trig_mode.get() in ("Single", "Normal"):
                if not self.is_trig_src_valid():
                    self.auto_poll.set(False)
                    self.app.log_msg(f"[Trigger] Invalid external Src '{self.trig_src.get().strip()}'.")
                    self._update_trig_ui_state()
                    return
                lvl_ok, _, _, err_s = self._get_parsed_trig_level()
                if not lvl_ok:
                    self.auto_poll.set(False)
                    self.app.log_msg(f"[Trigger] Cannot start Auto-Poll: {err_s}.")
                    self._update_trig_ui_state()
                    return
                if self._trig_state in ("IDLE", "CAPTURED"):
                    self._arm_trigger_state(clear_display=(self.trig_mode.get() == "Single"))
            self.app.abort_transfers = False
            self._poll_start_time = self._monotonic_now()
            self._last_sample_ts = None
            self._plot_synced = False
            self._follower_trig_active = False
            self._sync_gen += 1
            self._update_trig_ui_state()
            if hasattr(self.app, "notify_auto_poll_started"):
                self.app.notify_auto_poll_started(self)
            if getattr(self.app, "acquisition_paused", False):
                self.app.log_msg(
                    f"[Capture] Auto-Poll armed on '{self.var_name.get().strip()}' while paused — "
                    "click '▶ Resume' to start polling."
                )
            else:
                self.execute_read(from_auto=True)
        else:
            self._plot_synced = False
            self._follower_trig_active = False
            self._sync_gen += 1
            self.cancel_poll_timer()
            if self.trig_mode.get() in ("Single", "Normal") and self._trig_state in ("ARMED", "POST"):
                self._trig_state = "IDLE"
            self._update_trig_ui_state()

    def show_special_status(
        self, label_txt: str, color: str = "#FFB74D", from_sync_tick: bool = False, ch_idx: int = None
    ):
        if not self.winfo_exists():
            return
        target_idx = self.active_ch_idx if ch_idx is None else ch_idx
        if 0 <= target_idx < len(self.channels):
            self.channels[target_idx]["special_status"] = (label_txt, color)
        if not self.is_var_valid():
            if not self.is_multichannel():
                self.value_label.configure(text="LOCKED", font=("Consolas", 16, "bold"), text_color="#FF5252")
                self.progress.set(0)
            else:
                self._refresh_multi_readout_rows()
            return
        if self.is_multichannel():
            self._refresh_multi_readout_rows()
        elif target_idx == self.active_ch_idx:
            self.value_label.configure(text=label_txt, font=("Consolas", 18, "bold"), text_color=color)
            self.progress.set(0)
        if from_sync_tick:
            self._ingest_plot_sample(float("nan"), raw_val=None)

    def execute_read(self, halted_only=False, from_auto=False):
        if not self.winfo_exists() or not self.is_var_valid():
            return
        if from_auto and getattr(self.app, "acquisition_paused", False):
            return
        if not self.auto_poll.get() and not halted_only:
            self.app.abort_transfers = False

        if self._busy and not halted_only:
            return

        ch_specs = self.get_channel_read_specs()
        valid_jobs = []  # [(ch_idx, raw_name, v_type, plan, elem_bytes, access_align, read_bits)]
        invalid_statuses = {}

        for ch_idx, raw_name, eb, plan, err_msg in ch_specs:
            v_type = self.channels[ch_idx].get("var_type", "uint32")
            if not plan:
                self.channels[ch_idx]["last_raw_val"] = None
                if not self.is_multichannel() and err_msg:
                    self.app.log_msg(err_msg)
                continue
            access_align = min(eb, 4)
            if plan["is_static"] and access_align > 1 and (int(plan["static_addr"], 16) % access_align) != 0:
                sug = plan.get("suggested_type")
                hint = f" Switch Type to '{sug}'." if sug else " Reduce Type width to 8/16-bit."
                invalid_statuses[ch_idx] = ("ALIGN", "#FFB74D")
                self.app.log_msg(
                    f"Alignment Guard: '{raw_name}' resolved to {plan['static_addr']}, "
                    f"which is not {access_align}-byte aligned for {v_type}.{hint}"
                )
                continue
            valid_jobs.append((ch_idx, raw_name, v_type, plan, eb, access_align, eb * 8))

        for bad_idx, (st_lbl, st_col) in invalid_statuses.items():
            self.show_special_status(st_lbl, st_col, ch_idx=bad_idx)

        if not valid_jobs:
            self.auto_poll.set(False)
            self._plot_synced = False
            self.cancel_poll_timer()
            self.sym_ctrl.revalidate()
            return

        req_interval = self.get_poll_interval_ms()
        ext_spec = self.get_external_trig_read_spec()
        lead_label = valid_jobs[0][1] or "expr"

        self._busy = True
        my_gen = self._sync_gen
        pause_gen = getattr(self.app, "_acq_pause_gen", 0)
        is_manual_while_synced = self._plot_synced and not halted_only

        def _read_task():
            t_start = time.perf_counter()
            jtag_ms = 0.0
            ch_outputs = {}   # {ch_idx: ("OK", raw_str, resolved_hex) | ("SPECIAL", tag, None)}
            ext_output = None
            ok = False
            try:
                with self.app.jtag_lock:
                    if getattr(self.app, "abort_transfers", False):
                        return
                    if from_auto and (
                        getattr(self.app, "acquisition_paused", False)
                        or getattr(self.app, "_acq_pause_gen", 0) != pause_gen
                    ):
                        return
                    t_lock = time.perf_counter()
                    try:
                        with OpenOCDSession(timeout=max(2.0, 1.2 + 0.35 * len(valid_jobs))) as ocd:
                            def _do_all_planned_reads():
                                nonlocal ext_output
                                cache = {}  # {(addr_hex, read_bits): resp_str}
                                for c_i, _nm, _vt, c_plan, _eb, c_align, c_bits in valid_jobs:
                                    addr_hex, p_err = execute_address_plan(c_plan, ocd, final_align=c_align)
                                    if not addr_hex:
                                        ch_outputs[c_i] = ("SPECIAL", p_err or "ERR", None)
                                        continue
                                    ck = (addr_hex, c_bits)
                                    if ck not in cache:
                                        cache[ck] = ocd.send(format_ocd_read_cmd(addr_hex, bits=c_bits))
                                    ch_outputs[c_i] = ("OK", cache[ck], addr_hex)

                                if ext_spec is not None:
                                    e_plan, e_bits, _ = ext_spec
                                    e_align = min(e_bits // 8, 4)
                                    e_addr, _ = execute_address_plan(e_plan, ocd, final_align=e_align)
                                    if e_addr:
                                        eck = (e_addr, e_bits)
                                        if eck not in cache:
                                            cache[eck] = ocd.send(format_ocd_read_cmd(e_addr, bits=e_bits))
                                        ext_output = cache[eck]

                            if halted_only or self.app.target_halted_at_bp:
                                _do_all_planned_reads()
                            else:
                                state = ocd.send("[target current] curstate")
                                if "halted" in state:
                                    if not (
                                        hasattr(self.app, "has_armed_conditional_bp")
                                        and self.app.has_armed_conditional_bp()
                                    ):
                                        self.after(0, self.app.disable_all_auto_poll)
                                    _do_all_planned_reads()
                                else:
                                    ocd.send("halt; wait_halt")
                                    try:
                                        _do_all_planned_reads()
                                    finally:
                                        ocd.send("resume")

                            for c_i, _nm, _vt, _cp, _eb, _ca, c_bits in valid_jobs:
                                kind_o, payload_o, _ = ch_outputs.get(c_i, ("ERR", None, None))
                                if kind_o == "SPECIAL" and payload_o in ("NULL", "UNALIGNED"):
                                    ok = True
                                elif kind_o == "OK" and parse_ocd_scalar_word(payload_o, bits=c_bits) is not None:
                                    ok = True
                    except Exception:
                        ok = False
                    jtag_ms = (time.perf_counter() - t_lock) * 1000.0
            finally:
                cycle_ms = (time.perf_counter() - t_start) * 1000.0

                def _finish_ui():
                    self._busy = False
                    if not self.winfo_exists() or getattr(self.app, "abort_transfers", False):
                        return
                    if from_auto and (
                        getattr(self.app, "acquisition_paused", False)
                        or getattr(self.app, "_acq_pause_gen", 0) != pause_gen
                    ):
                        return

                    if ok and ch_outputs:
                        for c_i, c_nm, c_vt, c_plan, _eb, _ca, _cb in valid_jobs:
                            kind_o, _pay, res_hex = ch_outputs.get(c_i, ("ERR", None, None))
                            if kind_o == "OK" and res_hex and any(tok in c_nm for tok in ("[", ".", "->", "*")):
                                res_key = (c_i, c_nm, c_vt, res_hex)
                                if res_key != self._last_logged_array_res:
                                    self._last_logged_array_res = res_key
                                    kind_lbl = "Ptr" if not c_plan["is_static"] else "Expr"
                                    bit_note = f" [bitfield {c_plan['bit_size']}b]" if c_plan.get("bit_size") else ""
                                    self.app.log_msg(
                                        f"ReadVar {kind_lbl}: '{c_nm}' ({c_vt}) -> {res_hex}{bit_note}"
                                    )
                        ext_sample = None
                        if ext_spec is not None and ext_output is not None:
                            _, e_bits, e_vtype = ext_spec
                            ext_sample = self.decode_external_trig_response(ext_output, e_bits, e_vtype)

                        deliver_map = {}
                        for bad_idx, (st_lbl, _st_col) in invalid_statuses.items():
                            deliver_map[bad_idx] = ("SPECIAL", st_lbl)
                        for c_i, (kind_o, pay_o, _rh) in ch_outputs.items():
                            deliver_map[c_i] = (kind_o, pay_o)

                        self.process_multi_read_results(
                            deliver_map,
                            sync_gen=my_gen,
                            skip_plot_append=is_manual_while_synced,
                            ext_trig_sample=ext_sample,
                        )

                    if not halted_only and hasattr(self.app, "record_refresh_metrics"):
                        self.app.record_refresh_metrics(
                            self, lead_label, req_interval, cycle_ms, jtag_ms, ok
                        )
                    if (
                        self.auto_poll.get()
                        and self.is_var_valid()
                        and not self._plot_synced
                        and not halted_only
                        and my_gen == self._sync_gen
                        and not getattr(self.app, "abort_transfers", False)
                        and not getattr(self.app, "acquisition_paused", False)
                    ):
                        self._poll_timer = self.after(
                            self.get_poll_interval_ms(), lambda: self.execute_read(from_auto=True)
                        )

                self.after(0, _finish_ui)

        threading.Thread(target=_read_task, daemon=True).start()

    def process_multi_read_results(
        self,
        ch_results: dict,
        sync_gen=None,
        from_sync_tick: bool = False,
        skip_plot_append: bool = False,
        ext_trig_sample=None,
    ):
        """
        Decodes and renders a coherent single-halt batch of channel results:
          ch_results: {ch_idx: ("OK", raw_ocd_str) | ("SPECIAL", "NULL"|"ALIGN"|"UNALIGNED") | raw_ocd_str}
        """
        if not self.winfo_exists() or not self.is_var_valid():
            return
        if sync_gen is not None and sync_gen != self._sync_gen:
            return

        self._sync_active_vars_to_channel()
        n_ch = len(self.channels)
        channel_vals = [float("nan")] * n_ch
        channel_raws = [None] * n_ch
        any_decoded = False

        for ch_idx in range(n_ch):
            if ch_idx not in ch_results:
                continue
            entry = ch_results[ch_idx]
            if isinstance(entry, tuple):
                kind, payload = entry[0], entry[1]
            else:
                kind, payload = "OK", entry

            if kind == "SPECIAL":
                lbl = "ALIGN" if payload == "UNALIGNED" else str(payload)
                self.channels[ch_idx]["special_status"] = (lbl, "#FFB74D")
                if not self.is_multichannel() and ch_idx == self.active_ch_idx:
                    self.value_label.configure(text=lbl, font=("Consolas", 18, "bold"), text_color="#FFB74D")
                    self.progress.set(0)
                any_decoded = True
                continue

            bits = self._get_channel_bits(ch_idx)
            parsed_word = parse_ocd_scalar_word(payload, bits=bits)
            if parsed_word is not None:
                try:
                    num_v, masked_raw, _ratio = self.decode_channel_word(ch_idx, parsed_word)
                    channel_vals[ch_idx] = num_v
                    channel_raws[ch_idx] = masked_raw
                    any_decoded = True
                except ValueError:
                    pass

        if self.is_multichannel():
            self._refresh_multi_readout_rows()

        if not skip_plot_append and (any_decoded or from_sync_tick):
            self._ingest_multi_plot_samples(channel_vals, channel_raws, ext_trig_sample=ext_trig_sample)

    def process_read_result(
        self,
        response,
        sync_gen=None,
        from_sync_tick=False,
        skip_plot_append=False,
        ext_trig_sample=None,
    ):
        """Single-channel result entrypoint (updates channel 0 and delegates to process_multi_read_results)."""
        self.process_multi_read_results(
            {0: ("OK", response)},
            sync_gen=sync_gen,
            from_sync_tick=from_sync_tick,
            skip_plot_append=skip_plot_append,
            ext_trig_sample=ext_trig_sample,
        )

    # --- LAYOUT PERSISTENCE & CLEANUP ---
    def get_state(self):
        self._sync_active_vars_to_channel()
        ch0 = self.channels[0]
        ch0_bfs = [{"name": nm, "range": rg} for nm, rg in (ch0.get("bitfields") or [])]
        ch_states = []
        for ch in self.channels:
            ch_states.append(
                {
                    "var_name": ch.get("var_name", ""),
                    "var_type": ch.get("var_type", "uint32"),
                    "display_fmt": ch.get("display_fmt", "Dec"),
                    "bf_display_fmt": ch.get("bf_display_fmt", "Dec+Hex"),
                    "frac_bits": str(ch.get("frac_bits", "0")),
                    "num_bitfields": int(ch.get("num_bitfields") or 4),
                    "bitfields": [{"name": nm, "range": rg} for nm, rg in (ch.get("bitfields") or [])],
                }
            )
        return {
            "widget_type": "read",
            "var_name": ch0.get("var_name", ""),
            "var_type": ch0.get("var_type", "uint32"),
            "display_fmt": ch0.get("display_fmt", "Dec"),
            "bf_display_fmt": ch0.get("bf_display_fmt", "Dec+Hex"),
            "frac_bits": str(ch0.get("frac_bits", "0")),
            "poll_interval": self.poll_interval.get(),
            "show_bitfields": self.show_bitfields.get(),
            "num_bitfields": int(ch0.get("num_bitfields") or 4),
            "show_plot": self.show_plot.get(),
            "plot_buffer_size": self.plot_buffer_size.get(),
            "y_axis_mode": self.y_axis_mode.get(),
            "auto_scale": self.auto_scale.get(),
            "y_min": self.y_min.get(),
            "y_max": self.y_max.get(),
            "trig_mode": self.trig_mode.get(),
            "trig_cond": self.trig_cond.get(),
            "trig_level": self.trig_level.get(),
            "trig_pre_pct": self.trig_pre_pct.get(),
            "trig_src": self.trig_src.get(),
            "mark_source": self._serialize_mark_source(),
            "bitfields": ch0_bfs,
            "active_ch_idx": self.active_ch_idx,
            "channels": ch_states,
        }

    def set_state(self, state):
        self._bf_backup.clear()
        self._last_raw_val = None
        self.poll_interval.set(state.get("poll_interval", "500"))

        self.show_bitfields.set(bool(state.get("show_bitfields", False)))
        self.show_plot.set(bool(state.get("show_plot", False)))
        self.plot_buffer_size.set(state.get("plot_buffer_size", "100"))
        buf_sz = self.get_buffer_capacity()

        ymode = state.get("y_axis_mode", "Shared")
        self.y_axis_mode.set(ymode if ymode in ("Shared", "Norm") else "Shared")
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
        self.trig_src.set(str(state.get("trig_src", "")))
        self._mark_source_spec = str(state.get("mark_source") or "none")
        self._mark_source_widget = None
        self._overlay_marks.clear()
        self._trig_state = "IDLE"
        self._trig_x = None
        self._has_captured_frame = False

        raw_channels = state.get("channels")
        if not isinstance(raw_channels, list) or not raw_channels:
            # Backward-compatible load of single-channel layout JSON
            raw_channels = [
                {
                    "var_name": state.get("var_name", ""),
                    "var_type": state.get("var_type", "uint32"),
                    "display_fmt": state.get("display_fmt", "Dec"),
                    "bf_display_fmt": state.get("bf_display_fmt", "Dec+Hex"),
                    "frac_bits": state.get("frac_bits", "0"),
                    "num_bitfields": state.get("num_bitfields", len(state.get("bitfields", [])) or 4),
                    "bitfields": state.get("bitfields", []),
                }
            ]

        self.channels = []
        for ch_s in raw_channels[: self.MAX_CHANNELS]:
            cd = self._make_channel_dict(buf_sz=buf_sz)
            vt = ch_s.get("var_type", "uint32")
            cd["var_type"] = vt if vt in MONITOR_TYPES else "uint32"
            df = ch_s.get("display_fmt", "Dec")
            cd["display_fmt"] = df if df in MONITOR_FORMATS else "Dec"
            bff = ch_s.get("bf_display_fmt", "Dec+Hex")
            cd["bf_display_fmt"] = bff if bff in BITFIELD_FORMATS else "Dec+Hex"
            cd["frac_bits"] = str(ch_s.get("frac_bits", "0"))
            cd["var_name"] = str(ch_s.get("var_name", ""))
            max_b = type_bit_width(cd["var_type"])
            try:
                n_bf = max(1, min(max_b, int(ch_s.get("num_bitfields", 4))))
            except (ValueError, TypeError):
                n_bf = 4
            cd["num_bitfields"] = n_bf
            bfs_in = ch_s.get("bitfields", [])
            cd["bitfields"] = [
                (str(b.get("name", "")), str(b.get("range", "")))
                for b in bfs_in
                if isinstance(b, dict)
            ]
            cd["bf_backup"] = {i: pair for i, pair in enumerate(cd["bitfields"])}
            self.channels.append(cd)

        self.y_data = self.channels[0]["y_data"]
        self._stage_y = self.channels[0]["stage_y"]

        saved_act = int(state.get("active_ch_idx", 0) or 0)
        target_act = max(0, min(len(self.channels) - 1, saved_act))
        self.active_ch_idx = -1
        self._sync_channel_chrome_layout()
        self.select_channel(target_act)
        self._revalidate_inactive_channels()
        self._apply_overall_validity_ui()
        self._refresh_channel_pills()
        self._refresh_multi_readout_rows()

        if self.src_sym_ctrl is not None:
            self.src_sym_ctrl.revalidate()

        self._on_y_axis_mode_changed()
        self._apply_optional_panes()
        self._apply_orientation(getattr(self, "_is_vertical", False))
        self._update_trig_ui_state()
        if "h" not in state and (self.show_bitfields.get() or self.show_plot.get() or self.is_multichannel()):
            self._recalc_read_tile_height()

        if state.get("auto_poll", False) and self.is_var_valid():
            self.auto_poll.set(True)
            self.toggle_poll()

    def destroy(self):
        self.cancel_poll_timer()
        self._close_picker_popup()
        if self.src_sym_ctrl is not None and hasattr(self.src_sym_ctrl, "cleanup"):
            try:
                self.src_sym_ctrl.cleanup()
            except Exception:
                pass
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
