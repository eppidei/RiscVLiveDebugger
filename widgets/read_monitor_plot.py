# widgets/read_monitor_plot.py
"""
Lazy-constructed Matplotlib waveform & oscilloscope trigger sub-bar mixin for ReadMonitor.

Performance & Factoring Design:
  - Deferring creation of `plot_frame`, `trig_ctrl_frame`, and `FigureCanvasTkAgg` until
    `show_plot` is actually enabled removes ~105 native Win32/Tk child widgets and an Agg
    figure buffer from every numeric-only ReadMonitor tile.
  - All sample ring buffers (`x_data`, `_x_timestamps`, `channels[i]['y_data']`) and
    trigger/overlay state live on `ReadMonitor` from startup, so historical samples collected
    before toggling `☑ Plot` appear immediately when the plot pane is first opened.
  - Reuses Matplotlib legend text artists in place instead of recreating `ax.legend(...)`
    on every sample tick.
"""
from collections import deque
import math
import customtkinter as ctk

from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure
from matplotlib.ticker import FuncFormatter

from core.read_trigger import (
    LEVEL_LINE_CONDITIONS,
    TRIG_CONDITIONS,
    TRIG_MODES,
    TRIG_PRE_CHOICES,
)
from gui.gui_autocomplete import SymbolAutocomplete
from widgets.read_monitor_channels import CHANNEL_COLORS
from widgets.widgets_base import format_monitor_word


class ReadMonitorPlotMixin:
    """Encapsulates lazy Plot + Trigger UI construction, orientation layout, and Matplotlib rendering."""

    def _ensure_plot_ui(self):
        """Lazily builds `plot_frame`, `trig_ctrl_frame`, and Matplotlib `FigureCanvasTkAgg` once on demand."""
        if getattr(self, "_plot_ui_built", False) and self.plot_frame is not None:
            return

        parent_frame = getattr(self, "_inner_frame", self)
        self.plot_frame = ctk.CTkFrame(parent_frame, fg_color="#242424", corner_radius=5)

        self.plot_ctrl_frame = ctk.CTkFrame(self.plot_frame, fg_color="transparent")
        self.plot_ctrl_frame.pack(fill="x", padx=8, pady=(5, 2))

        self.lbl_buf = ctk.CTkLabel(self.plot_ctrl_frame, text="Buffer:")
        self.ent_buf = ctk.CTkEntry(self.plot_ctrl_frame, textvariable=self.plot_buffer_size, width=48)
        self.lbl_ymode = ctk.CTkLabel(
            self.plot_ctrl_frame, text="Y:", font=("Consolas", 11, "bold"), text_color="#80DEEA"
        )
        self.seg_y_mode = ctk.CTkSegmentedButton(
            self.plot_ctrl_frame,
            values=["Shared", "Norm"],
            variable=self.y_axis_mode,
            width=96,
            height=23,
            font=("Consolas", 10, "bold"),
            command=lambda _m: self._on_y_axis_mode_changed(),
        )
        if hasattr(self.app, "_tip"):
            y_tip = (
                "Plot Y-Axis Scaling Mode:\n"
                "• Shared: Plots all channels on one shared engineering-unit Y-axis (Auto-Y or Y-Min..Y-Max).\n"
                "• Norm: Normalizes each channel independently to 0..100% of its buffered [min..max] span\n"
                "  (with real [min..max] ranges shown in the legend) to compare signals of very different magnitudes."
            )
            try:
                self.app._tip(self.lbl_ymode, y_tip)
                for b in getattr(self.seg_y_mode, "_buttons_dict", {}).values():
                    self.app._tip(b, y_tip)
            except Exception:
                pass

        self.chk_autoscale = ctk.CTkCheckBox(
            self.plot_ctrl_frame, text="Auto-Y", variable=self.auto_scale, width=65, command=self.update_plot_visuals
        )
        self.lbl_ymin = ctk.CTkLabel(self.plot_ctrl_frame, text="Y-Min:")
        self.ent_ymin = ctk.CTkEntry(self.plot_ctrl_frame, textvariable=self.y_min, width=48)
        self.lbl_ymax = ctk.CTkLabel(self.plot_ctrl_frame, text="Y-Max:")
        self.ent_ymax = ctk.CTkEntry(self.plot_ctrl_frame, textvariable=self.y_max, width=48)
        self.btn_clear = ctk.CTkButton(
            self.plot_ctrl_frame, text="Clear", width=54, fg_color="#555555", command=self.clear_plot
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

        # Context-Sensitive Row 2 inside trig_ctrl_frame ('Src:' vs 'Mark:')
        self.trig_sub_frame = ctk.CTkFrame(self.trig_ctrl_frame, fg_color="transparent")

        self.src_bar = ctk.CTkFrame(self.trig_sub_frame, fg_color="transparent")
        self.lbl_trig_src = ctk.CTkLabel(
            self.src_bar, text="Src:", font=("Consolas", 10, "bold"), text_color="#80CBC4"
        )
        self.lbl_trig_src.pack(side="left", padx=(0, 4))
        self.ent_trig_src = ctk.CTkEntry(
            self.src_bar,
            textvariable=self.trig_src,
            width=210,
            height=22,
            font=("Consolas", 10),
            placeholder_text="Self (or external var / struct.field / 0xAddr)",
        )
        self.ent_trig_src.pack(side="left", padx=(0, 3))
        self.btn_pick_src = ctk.CTkButton(
            self.src_bar,
            text="▾ Tiles",
            width=58,
            height=22,
            font=("Consolas", 10),
            fg_color="#37474F",
            hover_color="#455A64",
            command=self._open_src_tile_picker,
        )
        self.btn_pick_src.pack(side="left", padx=(0, 3))
        self.btn_clear_src = ctk.CTkButton(
            self.src_bar,
            text="✕",
            width=22,
            height=22,
            font=("Consolas", 10, "bold"),
            fg_color="#37474F",
            hover_color="#546E7A",
            command=self._clear_trig_src,
        )
        self.btn_clear_src.pack(side="left", padx=(0, 6))
        self.lbl_trig_src_hint = ctk.CTkLabel(
            self.src_bar,
            text="Self (own plotted signal)",
            font=("Consolas", 10),
            text_color="#78909C",
            anchor="w",
        )
        self.lbl_trig_src_hint.pack(side="left", fill="x", expand=True)

        self.mark_bar = ctk.CTkFrame(self.trig_sub_frame, fg_color="transparent")
        self.lbl_mark = ctk.CTkLabel(
            self.mark_bar, text="Mark:", font=("Consolas", 10, "bold"), text_color="#F48FB1"
        )
        self.lbl_mark.pack(side="left", padx=(0, 4))
        self.btn_mark_picker = ctk.CTkButton(
            self.mark_bar,
            text="None (overlay trigger from widget...) ▾",
            width=255,
            height=22,
            font=("Consolas", 10),
            anchor="w",
            fg_color="#263238",
            hover_color="#37474F",
            border_width=1,
            border_color="#455A64",
            command=self._open_mark_widget_picker,
        )
        self.btn_mark_picker.pack(side="left", padx=(0, 4))
        self.btn_clear_marks = ctk.CTkButton(
            self.mark_bar,
            text="Clear Marks",
            width=76,
            height=22,
            font=("Consolas", 10),
            fg_color="#37474F",
            hover_color="#546E7A",
            command=self.clear_overlay_marks,
        )
        self.btn_clear_marks.pack(side="left", padx=(0, 6))
        self.lbl_mark_hint = ctk.CTkLabel(
            self.mark_bar,
            text="No overlay trigger selected",
            font=("Consolas", 10),
            text_color="#78909C",
            anchor="w",
        )
        self.lbl_mark_hint.pack(side="left", fill="x", expand=True)

        trig_tip = (
            "Software-Polled Oscilloscope Trigger (JTAG Sampling):\n"
            "• Free: Continuous scrolling strip-chart. Use 'Mark:' to overlay vertical event markers (magenta '-.')\n"
            "  whenever another triggered Read Var or Breakpoint widget fires (zero extra JTAG reads)!\n"
            "• Single: Captures Pre-Trigger + Post-Trigger window around T=0, then freezes & stops Auto-Poll.\n"
            "• Normal: Holds last triggered frame frozen on screen and updates each time a new trigger completes.\n"
            "• Src (External Trigger): Leave empty/'Self' to trigger on this variable, or type/pick any external\n"
            "  C symbol / struct.field / 0xAddr (sampled coherently inside the exact same JTAG halt).\n"
            "• SW Trigger Limitation: Evaluates host-polled JTAG samples (~50–1000+ ms/sample with USB jitter).\n"
            "  Pulses shorter than ~2× poll interval can be missed (sub-Nyquist)."
        )
        if hasattr(self.app, "_tip"):
            for tw in (
                self.lbl_trig,
                self.cmb_trig_cond,
                self.ent_trig_lvl,
                self.cmb_trig_pre,
                self.btn_trig_arm,
                self.lbl_trig_status,
                self.lbl_trig_src,
                self.btn_pick_src,
                self.lbl_trig_src_hint,
                self.lbl_mark,
                self.btn_mark_picker,
                self.btn_clear_marks,
                self.lbl_mark_hint,
            ):
                try:
                    self.app._tip(tw, trig_tip)
                except Exception:
                    pass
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

        self.ch_lines = [
            self.ax.plot([], [], color=CHANNEL_COLORS[i], linewidth=1.5, visible=(i == 0))[0]
            for i in range(self.MAX_CHANNELS)
        ]
        self.line = self.ch_lines[0]
        self._plot_legend = None
        self._last_legend_sig = None
        self._cached_axis_fmt_spec = None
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
        (self.overlay_marks_line,) = self.ax.plot(
            [], [], color="#FF4081", linestyle="-.", linewidth=1.25, alpha=0.88, visible=False
        )
        self.overlay_mark_texts = [
            self.ax.text(
                0,
                0,
                "",
                color="#FF80AB",
                fontsize=7.5,
                fontweight="bold",
                visible=False,
                clip_on=True,
            )
            for _ in range(self.MAX_OVERLAY_LABELS)
        ]

        self.canvas = FigureCanvasTkAgg(self.fig, master=self.plot_frame)
        self.canvas.get_tk_widget().pack(fill="both", expand=True, padx=8, pady=(0, 8))

        self.src_sym_ctrl = SymbolAutocomplete(
            entry=self.ent_trig_src,
            textvariable=self.trig_src,
            app=self.app,
            owner_widget=None,
            mode="var_any",
            allow_raw_hex=True,
            allow_aggregate_base=False,
            allow_empty_when=lambda: True,
            custom_validator=self._validate_custom_trig_src,
            custom_candidates_getter=self._get_custom_trig_src_candidates,
            on_validation_changed=self._on_trig_src_validation_changed,
            on_commit=self._on_trig_src_committed,
        )

        self._plot_ui_built = True
        self._adopted_children.add(self.plot_frame)

        is_norm = self.y_axis_mode.get() == "Norm"
        st = "disabled" if is_norm else "normal"
        self.chk_autoscale.configure(state=st)
        self.ent_ymin.configure(state=st)
        self.ent_ymax.configure(state=st)

        self._layout_plot_pane(getattr(self, "_is_vertical", False))
        self.src_sym_ctrl.revalidate()
        self._update_trig_ui_state()

    def _layout_plot_pane(self, is_vertical: bool):
        """Reflows Plot & Oscilloscope Trigger bars between Landscape and Portrait orientations."""
        if not getattr(self, "_plot_ui_built", False):
            return

        for w in self.plot_ctrl_frame.winfo_children():
            w.grid_forget()
        for c in range(11):
            self.plot_ctrl_frame.grid_columnconfigure(c, weight=0)

        if is_vertical:
            self.plot_ctrl_frame.grid_columnconfigure(3, weight=1)
            self.lbl_buf.configure(text="Buf:")
            self.lbl_ymode.configure(text="X:")
            self.chk_autoscale.configure(text="Auto-X")
            self.lbl_ymin.configure(text="X-Min:")
            self.lbl_ymax.configure(text="X-Max:")

            self.lbl_buf.grid(row=0, column=0, padx=(2, 2), pady=2, sticky="w")
            self.ent_buf.grid(row=0, column=1, padx=2, pady=2, sticky="w")
            self.chk_autoscale.grid(row=0, column=2, padx=(6, 4), pady=2, sticky="w")
            self.btn_clear.grid(row=0, column=3, padx=2, pady=2, sticky="e")

            self.lbl_ymin.grid(row=1, column=0, padx=(2, 2), pady=2, sticky="w")
            self.ent_ymin.grid(row=1, column=1, padx=2, pady=2, sticky="w")
            self.lbl_ymax.grid(row=1, column=2, padx=(6, 2), pady=2, sticky="e")
            self.ent_ymax.grid(row=1, column=3, padx=2, pady=2, sticky="w")

            self.lbl_ymode.grid(row=2, column=0, padx=(2, 2), pady=(1, 2), sticky="w")
            self.seg_y_mode.grid(row=2, column=1, columnspan=3, padx=2, pady=(1, 2), sticky="w")

            self.fig.subplots_adjust(left=0.18, right=0.95, top=0.97, bottom=0.08)
        else:
            self.plot_ctrl_frame.grid_columnconfigure(9, weight=1)
            self.lbl_buf.configure(text="Buffer:")
            self.lbl_ymode.configure(text="Y:")
            self.chk_autoscale.configure(text="Auto-Y")
            self.lbl_ymin.configure(text="Y-Min:")
            self.lbl_ymax.configure(text="Y-Max:")

            self.lbl_buf.grid(row=0, column=0, padx=(2, 3), pady=2)
            self.ent_buf.grid(row=0, column=1, padx=2, pady=2)
            self.lbl_ymode.grid(row=0, column=2, padx=(8, 3), pady=2)
            self.seg_y_mode.grid(row=0, column=3, padx=(0, 4), pady=2)
            self.chk_autoscale.grid(row=0, column=4, padx=(6, 3), pady=2)
            self.lbl_ymin.grid(row=0, column=5, padx=(3, 2), pady=2)
            self.ent_ymin.grid(row=0, column=6, padx=2, pady=2)
            self.lbl_ymax.grid(row=0, column=7, padx=(6, 2), pady=2)
            self.ent_ymax.grid(row=0, column=8, padx=2, pady=2)
            self.btn_clear.grid(row=0, column=9, padx=2, pady=2, sticky="e")

            self.fig.subplots_adjust(left=0.12, right=0.98, top=0.90, bottom=0.20)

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

            self.lbl_trig_pre.grid(row=2, column=0, padx=(4, 1), pady=(1, 2), sticky="w")
            self.cmb_trig_pre.grid(row=2, column=1, padx=2, pady=(1, 2), sticky="w")
            self.lbl_trig_status.grid(row=2, column=2, columnspan=2, padx=(4, 4), pady=(1, 2), sticky="ew")
            self.trig_sub_frame.grid(row=3, column=0, columnspan=4, padx=4, pady=(0, 3), sticky="ew")
            self.ent_trig_src.configure(width=125)
            self.btn_mark_picker.configure(width=155)
        else:
            self.trig_ctrl_frame.grid_columnconfigure(8, weight=1)
            self.lbl_trig.grid(row=0, column=0, padx=(6, 3), pady=(3, 1), sticky="w")
            self.seg_trig_mode.grid(row=0, column=1, padx=2, pady=(3, 1))
            self.cmb_trig_cond.grid(row=0, column=2, padx=(5, 3), pady=(3, 1))
            self.lbl_trig_lvl.grid(row=0, column=3, padx=(4, 1), pady=(3, 1))
            self.ent_trig_lvl.grid(row=0, column=4, padx=(0, 4), pady=(3, 1))
            self.lbl_trig_pre.grid(row=0, column=5, padx=(3, 1), pady=(3, 1))
            self.cmb_trig_pre.grid(row=0, column=6, padx=(0, 5), pady=(3, 1))
            self.btn_trig_arm.grid(row=0, column=7, padx=(2, 6), pady=(3, 1))
            self.lbl_trig_status.grid(row=0, column=8, padx=(2, 6), pady=(3, 1), sticky="ew")
            self.trig_sub_frame.grid(row=1, column=0, columnspan=9, padx=6, pady=(0, 3), sticky="ew")
            self.ent_trig_src.configure(width=210)
            self.btn_mark_picker.configure(width=255)

    def _on_y_axis_mode_changed(self):
        if getattr(self, "_plot_ui_built", False):
            is_norm = self.y_axis_mode.get() == "Norm"
            st = "disabled" if is_norm else "normal"
            self.chk_autoscale.configure(state=st)
            self.ent_ymin.configure(state=st)
            self.ent_ymax.configure(state=st)
        if self.show_plot.get():
            self.update_plot_visuals()

    def toggle_plot(self):
        self._apply_optional_panes()
        self._update_trig_ui_state()
        self._recalc_read_tile_height()
        if not self.show_plot.get() and self._plot_synced:
            self._plot_synced = False
            if (
                self.auto_poll.get()
                and self.is_var_valid()
                and not getattr(self.app, "acquisition_paused", False)
            ):
                self.execute_read(from_auto=True)

    def clear_plot(self):
        self.x_data.clear()
        self._x_timestamps.clear()
        self._overlay_marks.clear()
        self._stage_x.clear()
        self._stage_ts.clear()
        for ch in self.channels:
            ch["y_data"].clear()
            ch["stage_y"].clear()
        self.y_data = self.channels[0]["y_data"]
        self._stage_y = self.channels[0]["stage_y"]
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
            if (
                self.auto_poll.get()
                and self.is_var_valid()
                and not getattr(self.app, "acquisition_paused", False)
            ):
                self._poll_start_time = self._monotonic_now()
                self.execute_read(from_auto=True)
        if getattr(self, "_plot_ui_built", False):
            self.update_plot_visuals()

    def update_plot_visuals(self):
        self._sync_active_vars_to_channel()
        buf_sz = self.get_buffer_capacity()
        if self.x_data.maxlen != buf_sz:
            self.x_data = deque(self.x_data, maxlen=buf_sz)
        for ch in self.channels:
            if ch["y_data"].maxlen != buf_sz:
                ch["y_data"] = deque(ch["y_data"], maxlen=buf_sz)
        self.y_data = self.channels[0]["y_data"]

        if not getattr(self, "_plot_ui_built", False) or self.canvas is None:
            return

        xs = list(self.x_data)
        n_ch = len(self.channels)
        raw_ys_per_ch = []
        for c_i in range(n_ch):
            ys_c = [float(v) for v in self.channels[c_i]["y_data"]]
            if len(xs) != len(ys_c):
                if not xs and ys_c:
                    xs = list(range(len(ys_c)))
                elif len(ys_c) < len(xs):
                    ys_c = [float("nan")] * (len(xs) - len(ys_c)) + ys_c
                else:
                    ys_c = ys_c[-len(xs) :]
            raw_ys_per_ch.append(ys_c)

        in_scope_mode = (self.trig_mode.get() != "Free") or self._follower_trig_active
        if in_scope_mode and xs:
            idx_min, idx_max = xs[0], xs[0] + max(1, buf_sz - 1)
        elif xs and xs[-1] >= buf_sz:
            idx_min, idx_max = xs[-1] - buf_sz + 1, xs[-1]
        else:
            idx_min, idx_max = 0, max(1, buf_sz - 1)

        is_norm = self.y_axis_mode.get() == "Norm"
        plot_ys_per_ch = []
        legend_handles = []
        legend_labels = []

        if is_norm:
            val_bounds = (-6.0, 106.0)
            for c_i, ys_c in enumerate(raw_ys_per_ch):
                fin = [v for v in ys_c if math.isfinite(v)]
                nm = (self.channels[c_i].get("var_name") or "").strip() or f"CH{c_i + 1}"
                if fin:
                    cmin, cmax = min(fin), max(fin)
                    if cmax > cmin:
                        span = cmax - cmin
                        nys = [((v - cmin) / span) * 100.0 if math.isfinite(v) else float("nan") for v in ys_c]
                    else:
                        nys = [50.0 if math.isfinite(v) else float("nan") for v in ys_c]
                    rng_s = f" [{cmin:g}..{cmax:g}]"
                else:
                    nys = ys_c
                    rng_s = ""
                plot_ys_per_ch.append(nys)
                legend_handles.append(self.ch_lines[c_i])
                legend_labels.append(f"CH{c_i + 1}: {self._clip_str(nm, 16)}{rng_s}")
        else:
            plot_ys_per_ch = raw_ys_per_ch
            for c_i in range(n_ch):
                nm = (self.channels[c_i].get("var_name") or "").strip() or f"CH{c_i + 1}"
                legend_handles.append(self.ch_lines[c_i])
                legend_labels.append(f"CH{c_i + 1}: {self._clip_str(nm, 20)}")

            val_bounds = (-1.0, 1.0)
            if self.auto_scale.get():
                finite_all = [v for ys_c in plot_ys_per_ch for v in ys_c if math.isfinite(v)]
                if finite_all:
                    vmin, vmax = min(finite_all), max(finite_all)
                    pad = max(1.0, abs(vmin) * 0.1) if vmin == vmax else (vmax - vmin) * 0.08
                    val_bounds = (vmin - pad, vmax + pad)
            else:
                try:
                    vmin = float(self.y_min.get())
                    vmax = float(self.y_max.get())
                    val_bounds = (vmin, vmax) if vmin < vmax else (vmax - 1, vmax + 1)
                except ValueError:
                    pass

        fmts_set = {
            (
                self.channels[i].get("display_fmt", "Dec"),
                self._get_channel_bits(i),
                self._get_channel_frac_bits(i),
                self.channels[i].get("var_type", "uint32").startswith("int"),
            )
            for i in range(n_ch)
        }
        single_fmt_spec = next(iter(fmts_set)) if (not is_norm and len(fmts_set) == 1) else None

        def _val_tick_fmt(v, _pos):
            if not math.isfinite(v):
                return ""
            if is_norm:
                iv = int(round(v))
                return f"{iv}%" if 0 <= iv <= 100 else ""
            if single_fmt_spec is not None:
                fmt, bits, f_bits, is_signed = single_fmt_spec
                if fmt in ("Hex", "Bin", "Oct") and f_bits == 0:
                    lo_b = -(1 << (bits - 1)) if is_signed else 0
                    hi_b = (1 << (bits - 1)) - 1 if is_signed else (1 << bits) - 1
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
        for c_i in range(self.MAX_CHANNELS):
            ln = self.ch_lines[c_i]
            if c_i < n_ch:
                ys_c = plot_ys_per_ch[c_i]
                if is_vert:
                    ln.set_xdata(ys_c)
                    ln.set_ydata(xs)
                else:
                    ln.set_xdata(xs)
                    ln.set_ydata(ys_c)
                ln.set_visible(True)
            else:
                ln.set_xdata([])
                ln.set_ydata([])
                ln.set_visible(False)

        want_fmt_spec = (bool(is_vert), bool(is_norm), single_fmt_spec)
        if is_vert:
            self.ax.set_ylim(idx_min, idx_max)
            self.ax.set_xlim(*val_bounds)
            if want_fmt_spec != self._cached_axis_fmt_spec:
                self.ax.xaxis.set_major_formatter(FuncFormatter(_val_tick_fmt))
                self.ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _p: f"{int(round(v))}"))
                self._cached_axis_fmt_spec = want_fmt_spec
        else:
            self.ax.set_xlim(idx_min, idx_max)
            self.ax.set_ylim(*val_bounds)
            if want_fmt_spec != self._cached_axis_fmt_spec:
                self.ax.yaxis.set_major_formatter(FuncFormatter(_val_tick_fmt))
                self.ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _p: f"{int(round(v))}"))
                self._cached_axis_fmt_spec = want_fmt_spec

        # Reuse legend artists in place whenever channel count is unchanged
        if n_ch > 1 or is_norm:
            want_sig = (n_ch, tuple(legend_labels))
            if self._plot_legend is None or len(self._plot_legend.get_texts()) != n_ch:
                self._plot_legend = self.ax.legend(
                    legend_handles,
                    legend_labels,
                    loc="upper left",
                    fontsize=7.5,
                    framealpha=0.78,
                    facecolor="#141A21",
                    edgecolor="#37474F",
                    labelcolor="linecolor",
                    handlelength=1.4,
                    borderpad=0.35,
                    labelspacing=0.25,
                )
                self._last_legend_sig = want_sig
            elif want_sig != self._last_legend_sig:
                for txt_obj, lbl_txt in zip(self._plot_legend.get_texts(), legend_labels):
                    txt_obj.set_text(lbl_txt)
                self._last_legend_sig = want_sig
        elif self._plot_legend is not None:
            try:
                self._plot_legend.remove()
            except Exception:
                pass
            self._plot_legend = None
            self._last_legend_sig = None

        # Render optional Trigger Threshold line (cyan ':', Shared mode + internal channel trigger)
        mode = self.trig_mode.get()
        cond = self.trig_cond.get()
        show_lvl = (
            (mode != "Free")
            and (not is_norm)
            and (not self.has_external_trig_src())
            and (cond in LEVEL_LINE_CONDITIONS)
        )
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
            raw_src_s = self.trig_src.get().strip()
            t0_lbl = (
                f"▼ T=0 ({self._clip_str(raw_src_s, 14)})"
                if raw_src_s and raw_src_s.lower() != "self"
                else "▼ T=0"
            )
            self.trig_marker_txt.set_text(t0_lbl)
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

        vis_marks = (
            [m for m in self._overlay_marks if m["x_pos"] is not None and (idx_min <= m["x_pos"] <= idx_max)]
            if not in_scope_mode
            else []
        )
        if vis_marks:
            v_lo, v_hi = val_bounds
            span_v = v_hi - v_lo
            seg_x, seg_y = [], []
            nan_f = float("nan")
            for mk in vis_marks:
                mx = mk["x_pos"]
                if is_vert:
                    seg_x.extend([v_lo, v_hi, nan_f])
                    seg_y.extend([mx, mx, nan_f])
                else:
                    seg_x.extend([mx, mx, nan_f])
                    seg_y.extend([v_lo, v_hi, nan_f])
            self.overlay_marks_line.set_xdata(seg_x)
            self.overlay_marks_line.set_ydata(seg_y)
            self.overlay_marks_line.set_visible(True)

            recent_marks = vis_marks[-self.MAX_OVERLAY_LABELS :]
            for idx_lbl, txt_artist in enumerate(self.overlay_mark_texts):
                if idx_lbl < len(recent_marks):
                    mk = recent_marks[idx_lbl]
                    mx = mk["x_pos"]
                    stagger = 0.03 + (idx_lbl % 3) * 0.09
                    txt_artist.set_text(f"▼ {mk['label']}")
                    if is_vert:
                        txt_artist.set_position((v_hi - stagger * span_v, mx))
                        txt_artist.set_ha("right")
                        txt_artist.set_va("bottom")
                    else:
                        txt_artist.set_position((mx, v_hi - stagger * span_v))
                        txt_artist.set_ha("left")
                        txt_artist.set_va("top")
                    txt_artist.set_visible(True)
                else:
                    txt_artist.set_visible(False)
        else:
            self.overlay_marks_line.set_visible(False)
            for txt_artist in self.overlay_mark_texts:
                txt_artist.set_visible(False)

        self._request_canvas_draw(self.canvas)
