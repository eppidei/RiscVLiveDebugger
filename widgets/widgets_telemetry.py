# widgets_telemetry.py
import math
import re
import struct
import threading
import time
import customtkinter as ctk

from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure
from matplotlib.ticker import FuncFormatter

from gui.gui_autocomplete import SymbolAutocomplete
from core.ocd_backend import OpenOCDSession, format_ocd_read_cmd, parse_ocd_dump_words, parse_ocd_scalar_word
from core.ocd_logger import debug_logger
from widgets.widgets_base import (
    BITFIELD_FORMATS,
    MONITOR_FORMATS,
    MONITOR_TYPES,
    BaseWidget,
    decode_ocd_word,
    format_monitor_word,
    type_bit_width,
)

debug_logger.register_module("widgets_telemetry", __file__)


class MemBlockPlotter(BaseWidget):
    # --- MEMORY BLOCK DUMP, TYPE/FORMAT INSPECTOR & HISTOGRAM WIDGET ---
    def __init__(self, parent, app):
        self._base_border_color = "#8E24AA"
        super().__init__(parent, corner_radius=10, border_width=2, border_color=self._base_border_color)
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
        self.addr_entry = ctk.CTkEntry(config_frame, textvariable=self.base_addr, width=115)
        self.addr_entry.grid(row=0, column=1, padx=2)

        ctk.CTkLabel(config_frame, text="Type:").grid(row=0, column=2, padx=(8, 2))
        self.type_combo = ctk.CTkComboBox(
            config_frame,
            variable=self.var_type,
            values=MONITOR_TYPES,
            width=82,
            command=self._on_type_changed,
        )
        self.type_combo.grid(row=0, column=3, padx=2)

        ctk.CTkLabel(config_frame, text="Fmt:").grid(row=0, column=4, padx=(8, 2))
        self.fmt_combo = ctk.CTkComboBox(
            config_frame,
            variable=self.display_fmt,
            values=MONITOR_FORMATS,
            width=72,
            command=lambda _c: self.force_redraw(),
        )
        self.fmt_combo.grid(row=0, column=5, padx=2)

        ctk.CTkLabel(config_frame, text="Count:").grid(row=0, column=6, padx=(8, 2))
        self.count_entry = ctk.CTkEntry(config_frame, textvariable=self.word_count, width=48)
        self.count_entry.grid(row=0, column=7, padx=2)

        ctk.CTkLabel(config_frame, text="Style:").grid(row=0, column=8, padx=(8, 2))
        self.style_combo = ctk.CTkComboBox(
            config_frame,
            variable=self.plot_type,
            values=["Bar", "Line"],
            width=72,
            command=lambda _c: self.force_redraw(),
        )
        self.style_combo.grid(row=0, column=9, padx=2)

        ctk.CTkButton(
            config_frame, text="X", width=30, fg_color="#C62828", hover_color="#b71c1c", command=self.destroy
        ).grid(row=0, column=10, padx=(10, 4))

        action_frame = ctk.CTkFrame(self, fg_color="transparent")
        action_frame.pack(fill="x", padx=15, pady=(0, 5))

        self.dump_btn = ctk.CTkButton(action_frame, text="Dump & Plot", width=100, command=self.execute_dump)
        self.dump_btn.pack(side="left")

        self.inspect_lbl = ctk.CTkLabel(
            action_frame,
            text="Hover plot to inspect word",
            font=("Consolas", 11),
            text_color="#CE93D8",
            anchor="w",
        )
        self.inspect_lbl.pack(side="left", padx=(12, 6))

        self.ms_entry = ctk.CTkEntry(action_frame, textvariable=self.poll_interval, width=50)
        self.ms_entry.pack(side="right")
        ctk.CTkLabel(action_frame, text="ms").pack(side="right", padx=(0, 5))
        self.sw_auto = ctk.CTkSwitch(action_frame, text="Auto", variable=self.auto_poll, command=self.toggle_poll)
        self.sw_auto.pack(side="right", padx=(10, 5))

        self.fig = Figure(figsize=(8, 3.5), dpi=100)
        self.fig.patch.set_facecolor("#242424")
        self.fig.subplots_adjust(left=0.13, right=0.98, top=0.90, bottom=0.15)
        self.ax = self.fig.add_subplot(111)
        self.setup_axes()
        (self._line_artist,) = self.ax.plot(
            [], [], color="#E040FB", linewidth=1.5, marker="o", markersize=3, visible=False
        )
        self._bar_container = None
        self._bar_rects = []
        self._cached_y_fmt_spec = None

        self.last_raw_words = []
        self.last_values = []
        self._last_resolved_addr = None
        self.canvas = FigureCanvasTkAgg(self.fig, master=self)
        self.canvas.get_tk_widget().pack(fill="both", expand=True, padx=10, pady=(5, 10))
        self.canvas.mpl_connect("motion_notify_event", self._on_plot_hover)

        self.sym_ctrl = self.register_symbol_controller(
            SymbolAutocomplete(
                entry=self.addr_entry,
                textvariable=self.base_addr,
                app=self.app,
                owner_widget=self,
                mode="var_static",
                allow_raw_hex=True,
                allow_aggregate_base=True,
                on_validation_changed=self._on_var_validation_changed,
                on_commit=self._on_symbol_committed,
            )
        )

    def is_var_valid(self) -> bool:
        return bool(getattr(self, "sym_ctrl", None) and self.sym_ctrl.is_valid)

    def _on_var_validation_changed(self, is_valid: bool, _reason: str, _plan):
        if not is_valid:
            if self.auto_poll.get():
                self.auto_poll.set(False)
            self.cancel_poll_timer()
            self.dump_btn.configure(state="disabled")
            self.sw_auto.configure(state="disabled")
            self.inspect_lbl.configure(text="Locked: Select valid symbol or 0x hex", text_color="#FF5252")
        else:
            self.dump_btn.configure(state="normal")
            self.sw_auto.configure(state="normal")
            if not self.last_raw_words:
                self.inspect_lbl.configure(text="Hover plot to inspect word", text_color="#CE93D8")

    def _on_symbol_committed(self, _expr: str, plan, trigger: str):
        if plan:
            if plan.get("is_float"):
                self.var_type.set("uint64" if plan.get("suggested_monitor_type") == "uint64" else "uint32")
                self.display_fmt.set("Float")
                self._sync_word_size_from_type()
            elif plan.get("suggested_monitor_type") in MONITOR_TYPES:
                self.var_type.set(plan["suggested_monitor_type"])
                self._sync_word_size_from_type()

            arr_len = plan.get("array_len")
            if isinstance(arr_len, int) and 1 <= arr_len <= 4096:
                self.word_count.set(str(arr_len))

        if trigger == "return" and self.is_var_valid():
            self.execute_dump()

    def _get_bits(self) -> int:
        return type_bit_width(self.var_type.get())

    def _sync_word_size_from_type(self) -> str:
        ws = str(self._get_bits())
        if self.word_size.get() != ws:
            self.word_size.set(ws)
        return ws

    def _on_type_changed(self, _choice=None):
        prev_ws = self.word_size.get()
        new_ws = self._sync_word_size_from_type()
        self.sym_ctrl.revalidate()
        if prev_ws == new_ws and self.last_raw_words:
            # Same byte width (e.g. uint16 <-> int16): re-interpret cached dump immediately
            self.force_redraw()
        elif self.last_raw_words and self.is_var_valid():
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
            if fmt == "Float" and bits in (16, 32, 64):
                try:
                    if bits == 64:
                        fv = struct.unpack("<d", struct.pack("<Q", w))[0]
                    elif bits == 32:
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
            self.inspect_lbl.configure(
                text=f"[{idx} | +0x{byte_off:X}] = {formatted}",
                text_color="#CE93D8",
            )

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
            if not self.is_var_valid():
                self.auto_poll.set(False)
                return
            self.app.abort_transfers = False
            if hasattr(self.app, "notify_auto_poll_started"):
                self.app.notify_auto_poll_started(self)
            if getattr(self.app, "acquisition_paused", False):
                self.app.log_msg(
                    f"[Capture] Auto-Poll armed on Plotter '{self.base_addr.get().strip()}' while paused — "
                    "click '▶ Resume' to start polling."
                )
            else:
                self.execute_dump(from_auto=True)
        else:
            self.cancel_poll_timer()

    def force_redraw(self):
        if self.last_raw_words:
            self.last_values = self._decode_raw_words(self.last_raw_words)
            self.draw_graph(self.last_values)
        elif self.last_values:
            self.draw_graph(self.last_values)

    def execute_dump(self, halted_only=False, from_auto=False):
        if not self.winfo_exists() or not self.is_var_valid():
            return
        if from_auto and getattr(self.app, "acquisition_paused", False):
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
            self.sym_ctrl.revalidate()
            return
        self._last_resolved_addr = addr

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
        bits = int(ws)
        access_align = min(bits // 8, 4)
        if access_align > 1 and (int(addr, 16) % access_align) != 0:
            self.auto_poll.set(False)
            self.cancel_poll_timer()
            self.inspect_lbl.configure(
                text=f"Alignment Guard: {addr} is not {access_align}B-aligned for {self.var_type.get()}",
                text_color="#FFB74D",
            )
            self.app.log_msg(
                f"Alignment Guard: Plotter '{name.strip()}' resolved to {addr}, "
                f"which is not {access_align}-byte aligned for {self.var_type.get()}."
            )
            return
        cmd = "mdb" if bits == 8 else ("mdh" if bits == 16 else "mdw")
        ocd_count = count * 2 if bits == 64 else count
        byte_step = 1 if bits == 8 else (2 if bits == 16 else 4)
        self._busy = True
        pause_gen = getattr(self.app, "_acq_pause_gen", 0)

        def _dump_task():
            t_start = time.perf_counter()
            jtag_ms = 0.0
            raw_data = None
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
                    dyn_timeout = min(10.0, max(3.0, 1.5 + ocd_count * 0.015))
                    try:
                        with OpenOCDSession(timeout=dyn_timeout) as ocd:
                            if halted_only or self.app.target_halted_at_bp:
                                raw_data = ocd.send(f"{cmd} {addr} {ocd_count}")
                            else:
                                state = ocd.send("[target current] curstate")
                                if "halted" in state:
                                    if not (hasattr(self.app, "has_armed_conditional_bp") and self.app.has_armed_conditional_bp()):
                                        self.after(0, self.app.disable_all_auto_poll)
                                    raw_data = ocd.send(f"{cmd} {addr} {ocd_count}")
                                else:
                                    base_int = int(addr, 16)
                                    chunks = []
                                    offset = 0
                                    slice_max = (128 & ~1) if bits == 64 else 128
                                    while offset < ocd_count and not getattr(self.app, "abort_transfers", False):
                                        if offset > 0:
                                            time.sleep(0.003)
                                        sub_cnt = min(slice_max, ocd_count - offset)
                                        sub_addr = f"0x{(base_int + offset * byte_step):08X}"
                                        ocd.send("halt; wait_halt")
                                        try:
                                            chunks.append(ocd.send(f"{cmd} {sub_addr} {sub_cnt}"))
                                        finally:
                                            ocd.send("resume")
                                        offset += sub_cnt
                                    raw_data = "\n".join(chunks)
                            ok = bool(parse_ocd_dump_words(raw_data, bits=bits))
                    except Exception:
                        ok = False
                    jtag_ms = (time.perf_counter() - t_lock) * 1000.0
            finally:
                cycle_ms = (time.perf_counter() - t_start) * 1000.0

                def _finish_dump():
                    self._busy = False
                    if not self.winfo_exists() or getattr(self.app, "abort_transfers", False):
                        return
                    if from_auto and (
                        getattr(self.app, "acquisition_paused", False)
                        or getattr(self.app, "_acq_pause_gen", 0) != pause_gen
                    ):
                        return
                    if ok and raw_data is not None:
                        self.process_dump(raw_data)
                    if not halted_only and hasattr(self.app, "record_refresh_metrics"):
                        self.app.record_refresh_metrics(
                            self, name.strip() or addr, req_interval, cycle_ms, jtag_ms, ok
                        )
                    if (
                        self.auto_poll.get()
                        and self.is_var_valid()
                        and not halted_only
                        and not getattr(self.app, "abort_transfers", False)
                        and not getattr(self.app, "acquisition_paused", False)
                    ):
                        try:
                            next_ms = max(100, int(self.poll_interval.get()))
                        except ValueError:
                            next_ms = 1000
                        self._poll_timer = self.after(next_ms, lambda: self.execute_dump(from_auto=True))

                self.after(0, _finish_dump)

        threading.Thread(target=_dump_task, daemon=True).start()

    def process_dump(self, raw_text):
        if not self.winfo_exists():
            return
        raw_words = parse_ocd_dump_words(raw_text, bits=self._get_bits())

        if not raw_words:
            if not self.auto_poll.get():
                self.app.log_msg("Plotter Error: No valid hex data found in OpenOCD response.")
            return

        self.last_raw_words = raw_words
        self.last_values = self._decode_raw_words(self.last_raw_words)
        self.draw_graph(self.last_values)

        if not self.auto_poll.get():
            self.app.log_msg(f"Plotted {len(raw_words)} words from {self.base_addr.get()}.")

    def draw_graph(self, values):
        # Convert to float64 for Matplotlib/NumPy so uint64 values >= 2^63 never raise OverflowError in C int64 arrays
        plot_vals = [float(v) for v in values]
        n_vals = len(plot_vals)

        if self.plot_type.get() == "Bar":
            if self._line_artist.get_visible():
                self._line_artist.set_visible(False)
            if len(self._bar_rects) != n_vals:
                for rect in self._bar_rects:
                    try:
                        rect.remove()
                    except Exception:
                        pass
                if self._bar_container is not None and self._bar_container in self.ax.containers:
                    self.ax.containers.remove(self._bar_container)
                self._bar_container = self.ax.bar(range(n_vals), plot_vals, color="#E040FB", width=0.8)
                self._bar_rects = list(self._bar_container.patches)
            else:
                for rect, val in zip(self._bar_rects, plot_vals):
                    rect.set_y(0.0)
                    rect.set_height(val)
                    if not rect.get_visible():
                        rect.set_visible(True)
        else:
            for rect in self._bar_rects:
                if rect.get_visible():
                    rect.set_visible(False)
            self._line_artist.set_data(range(n_vals), plot_vals)
            if not self._line_artist.get_visible():
                self._line_artist.set_visible(True)

        self.ax.set_xlim(-0.5, max(1, n_vals - 0.5))

        if plot_vals:
            min_v, max_v = min(plot_vals), max(plot_vals)
            margin = (max_v - min_v) * 0.1 if max_v != min_v else max(1.0, abs(max_v) * 0.1)
            self.ax.set_ylim(min_v - margin, max_v + margin)

        fmt = self.display_fmt.get()
        bits = self._get_bits()
        is_signed = self.var_type.get().startswith("int")
        want_y_fmt = (fmt, bits, is_signed)

        if want_y_fmt != self._cached_y_fmt_spec:
            self._cached_y_fmt_spec = want_y_fmt
            if fmt in ("Hex", "Bin", "Oct"):
                tick_fmt = "Hex" if (fmt == "Bin" and bits >= 32) else fmt
                lo_b = -(1 << (bits - 1)) if is_signed else 0
                hi_b = (1 << (bits - 1)) - 1 if is_signed else (1 << bits) - 1

                def _plotter_tick(v, _p):
                    if not math.isfinite(v):
                        return ""
                    iv = int(round(v))
                    if iv < lo_b or iv > hi_b:
                        return ""
                    return format_monitor_word(
                        iv,
                        bits=bits,
                        is_signed=False,
                        fmt=tick_fmt,
                        group_bin=(bits <= 16),
                    )

                self.ax.yaxis.set_major_formatter(FuncFormatter(_plotter_tick))
            else:
                self.ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _p: f"{v:g}"))

        if self.last_raw_words:
            f0 = format_monitor_word(
                self.last_raw_words[0], bits=bits, is_signed=is_signed, fmt=fmt, group_bin=True
            )
            self.inspect_lbl.configure(
                text=f"[0] = {f0}  ({len(self.last_raw_words)} words)",
                text_color="#CE93D8",
            )

        self._request_canvas_draw(self.canvas)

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
        self.word_count.set(state.get("word_count", "64"))

        ws = str(state.get("word_size", "32"))
        saved_type = state.get("var_type", f"uint{ws}" if ws in ("8", "16", "32", "64") else "uint32")
        self.var_type.set(saved_type)
        self._sync_word_size_from_type()

        fmt = state.get("display_fmt", "Dec")
        self.display_fmt.set(fmt if fmt in MONITOR_FORMATS else "Dec")

        self.plot_type.set(state.get("plot_type", "Bar"))
        self.poll_interval.set(state.get("poll_interval", "1000"))
        self.base_addr.set(state.get("base_addr", "0x60000000"))
        self.sym_ctrl.revalidate()

        if state.get("auto_poll", False) and self.is_var_valid():
            self.auto_poll.set(True)
            self.toggle_poll()

    def destroy(self):
        self.cancel_poll_timer()
        if hasattr(self, "fig") and self.fig is not None:
            try:
                self.fig.clear()
            except Exception:
                pass
        super().destroy()


class AliveLightWidget(BaseWidget):
    # --- ALIVE LIGHT INDICATOR WIDGET WITH INDEPENDENT DISPLAY FORMAT ---
    def __init__(self, parent, app):
        self._base_border_color = "#FBC02D"
        super().__init__(parent, corner_radius=10, border_width=2, border_color=self._base_border_color)
        self.app = app
        self.pack(fill="x", pady=10, padx=10)

        self.var_name = ctk.StringVar(value="")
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
        self.name_entry = ctk.CTkEntry(config_frame, textvariable=self.var_name, width=125)
        self.name_entry.grid(row=0, column=1, padx=2)

        ctk.CTkLabel(config_frame, text="Type:").grid(row=0, column=2, padx=(8, 2))
        self.type_combo = ctk.CTkComboBox(
            config_frame,
            variable=self.var_type,
            values=MONITOR_TYPES,
            width=82,
            command=self._on_type_changed,
        )
        self.type_combo.grid(row=0, column=3, padx=2)

        ctk.CTkLabel(config_frame, text="Fmt:").grid(row=0, column=4, padx=(8, 2))
        self.fmt_combo = ctk.CTkComboBox(
            config_frame,
            variable=self.display_fmt,
            values=MONITOR_FORMATS,
            width=72,
            command=lambda _c: self._refresh_cached_display(),
        )
        self.fmt_combo.grid(row=0, column=5, padx=2)

        ctk.CTkButton(
            config_frame, text="X", width=30, fg_color="#C62828", hover_color="#b71c1c", command=self.destroy
        ).grid(row=0, column=6, padx=(12, 5))

        display_frame = ctk.CTkFrame(self, fg_color="transparent")
        display_frame.pack(fill="x", padx=15, pady=(5, 10))

        self.light = ctk.CTkLabel(display_frame, text="", width=30, height=30, corner_radius=15, fg_color="#424242")
        self.light.pack(side="left", padx=(10, 15))

        self.status_lbl = ctk.CTkLabel(display_frame, text="Stopped", text_color="gray", font=("Consolas", 14, "bold"))
        self.status_lbl.pack(side="left")

        self.read_btn = ctk.CTkButton(display_frame, text="Read Now", width=80, command=self.execute_read)
        self.read_btn.pack(side="right")
        self.sw_auto = ctk.CTkSwitch(display_frame, text="Auto Poll", variable=self.auto_poll, command=self.toggle_poll)
        self.sw_auto.pack(side="right", padx=(10, 5))
        ctk.CTkLabel(display_frame, text="ms").pack(side="right", padx=(0, 5))
        self.ms_entry = ctk.CTkEntry(display_frame, textvariable=self.poll_interval, width=50)
        self.ms_entry.pack(side="right")

        self.sym_ctrl = self.register_symbol_controller(
            SymbolAutocomplete(
                entry=self.name_entry,
                textvariable=self.var_name,
                app=self.app,
                owner_widget=self,
                mode="var_static",
                allow_raw_hex=True,
                allow_aggregate_base=False,
                on_validation_changed=self._on_var_validation_changed,
                on_commit=self._on_symbol_committed,
            )
        )

    def is_var_valid(self) -> bool:
        return bool(getattr(self, "sym_ctrl", None) and self.sym_ctrl.is_valid)

    def _on_type_changed(self, _choice=None):
        self.sym_ctrl.revalidate()
        self._refresh_cached_display()

    def _on_var_validation_changed(self, is_valid: bool, _reason: str, _plan):
        if not is_valid:
            if self.auto_poll.get():
                self.auto_poll.set(False)
            self.cancel_poll_timer()
            self._last_raw_val = None
            self.read_btn.configure(state="disabled")
            self.sw_auto.configure(state="disabled")
            self.light.configure(fg_color="#4E1C1C")
            self.status_lbl.configure(text="Locked", text_color="#FF5252", font=("Consolas", 14, "bold"))
        else:
            self.read_btn.configure(state="normal")
            self.sw_auto.configure(state="normal")
            if self._last_raw_val is None:
                self.light.configure(fg_color="#424242")
                self.status_lbl.configure(text="Stopped", text_color="gray", font=("Consolas", 14, "bold"))

    def _on_symbol_committed(self, _expr: str, plan, trigger: str):
        if plan and plan.get("suggested_monitor_type") in MONITOR_TYPES:
            self.var_type.set(plan["suggested_monitor_type"])
        if trigger == "return" and self.is_var_valid():
            self.execute_read()

    def _get_bits(self) -> int:
        return type_bit_width(self.var_type.get())

    def _render_alive_value(self, raw_val: int):
        bits = self._get_bits()
        word = raw_val & ((1 << bits) - 1)
        is_signed = self.var_type.get().startswith("int")
        fmt = self.display_fmt.get()
        formatted = format_monitor_word(word, bits=bits, is_signed=is_signed, fmt=fmt, group_bin=True)
        font_sz = 9 if (fmt == "Bin" and bits == 64) else (11 if (fmt == "Bin" and bits == 32) or bits == 64 else 14)

        if word != 0:
            self.light.configure(fg_color="#00E676")
            self.status_lbl.configure(
                text=f"TRUE ({formatted})", text_color="#00E676", font=("Consolas", font_sz, "bold")
            )
        else:
            self.light.configure(fg_color="#424242")
            self.status_lbl.configure(
                text=f"FALSE ({formatted})", text_color="gray", font=("Consolas", font_sz, "bold")
            )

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
            if not self.is_var_valid():
                self.auto_poll.set(False)
                return
            self.app.abort_transfers = False
            if hasattr(self.app, "notify_auto_poll_started"):
                self.app.notify_auto_poll_started(self)
            if getattr(self.app, "acquisition_paused", False):
                self.app.log_msg(
                    f"[Capture] Auto-Poll armed on Alive Light '{self.var_name.get().strip()}' while paused — "
                    "click '▶ Resume' to start polling."
                )
            else:
                self.execute_read(from_auto=True)
        else:
            self.cancel_poll_timer()
            self._last_raw_val = None
            if self.is_var_valid():
                self.light.configure(fg_color="#424242")
                self.status_lbl.configure(text="Stopped", text_color="gray", font=("Consolas", 14, "bold"))

    def execute_read(self, halted_only=False, from_auto=False):
        if not self.winfo_exists() or not self.is_var_valid():
            return
        if from_auto and getattr(self.app, "acquisition_paused", False):
            return
        if not self.auto_poll.get() and not halted_only:
            self.app.abort_transfers = False

        if self._busy and not halted_only:
            return

        name = self.var_name.get()
        addr = self.get_resolved_addr(name)
        if not addr:
            self.auto_poll.set(False)
            self.cancel_poll_timer()
            self.sym_ctrl.revalidate()
            return

        try:
            req_interval = max(50, int(self.poll_interval.get()))
        except ValueError:
            req_interval = 500
            self.poll_interval.set("500")

        bits = self._get_bits()
        access_align = min(bits // 8, 4)
        if access_align > 1 and (int(addr, 16) % access_align) != 0:
            self.auto_poll.set(False)
            self.cancel_poll_timer()
            self.set_error("Unaligned Addr")
            self.app.log_msg(
                f"Alignment Guard: Alive Light '{name.strip()}' resolved to {addr}, "
                f"which is not {access_align}-byte aligned for {self.var_type.get()}."
            )
            return
        read_cmd = format_ocd_read_cmd(addr, bits=bits)
        self._busy = True
        pause_gen = getattr(self.app, "_acq_pause_gen", 0)

        def _read_task():
            t_start = time.perf_counter()
            jtag_ms = 0.0
            output = None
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
                        with OpenOCDSession(timeout=2.0) as ocd:
                            if halted_only or self.app.target_halted_at_bp:
                                output = ocd.send(read_cmd)
                            else:
                                state = ocd.send("[target current] curstate")
                                if "halted" in state:
                                    if not (hasattr(self.app, "has_armed_conditional_bp") and self.app.has_armed_conditional_bp()):
                                        self.after(0, self.app.disable_all_auto_poll)
                                    output = ocd.send(read_cmd)
                                else:
                                    ocd.send("halt; wait_halt")
                                    try:
                                        output = ocd.send(read_cmd)
                                    finally:
                                        ocd.send("resume")
                            ok = parse_ocd_scalar_word(output, bits=bits) is not None
                    except Exception:
                        ok = False
                    jtag_ms = (time.perf_counter() - t_lock) * 1000.0
            finally:
                cycle_ms = (time.perf_counter() - t_start) * 1000.0

                def _finish_alive():
                    self._busy = False
                    if not self.winfo_exists() or getattr(self.app, "abort_transfers", False):
                        return
                    if from_auto and (
                        getattr(self.app, "acquisition_paused", False)
                        or getattr(self.app, "_acq_pause_gen", 0) != pause_gen
                    ):
                        return
                    if ok and output is not None:
                        self.process_read(output)
                    else:
                        self.set_error("Comm Error")
                    if not halted_only and hasattr(self.app, "record_refresh_metrics"):
                        self.app.record_refresh_metrics(
                            self, name.strip() or addr, req_interval, cycle_ms, jtag_ms, ok
                        )
                    if (
                        self.auto_poll.get()
                        and self.is_var_valid()
                        and not halted_only
                        and not getattr(self.app, "abort_transfers", False)
                        and not getattr(self.app, "acquisition_paused", False)
                    ):
                        try:
                            next_ms = max(50, int(self.poll_interval.get()))
                        except ValueError:
                            next_ms = 500
                        self._poll_timer = self.after(next_ms, lambda: self.execute_read(from_auto=True))

                self.after(0, _finish_alive)

        threading.Thread(target=_read_task, daemon=True).start()

    def process_read(self, output):
        if not self.winfo_exists():
            return
        raw_val = parse_ocd_scalar_word(output, bits=self._get_bits())
        if raw_val is not None:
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
        self.var_type.set(state.get("var_type", "uint8"))
        fmt = state.get("display_fmt", "Dec")
        self.display_fmt.set(fmt if fmt in MONITOR_FORMATS else "Dec")
        self.poll_interval.set(state.get("poll_interval", "500"))
        self.var_name.set(state.get("var_name", ""))
        self.sym_ctrl.revalidate()

        if state.get("auto_poll", False) and self.is_var_valid():
            self.auto_poll.set(True)
            self.toggle_poll()

    def destroy(self):
        self.cancel_poll_timer()
        super().destroy()


__all__ = [
    "AliveLightWidget",
    "MemBlockPlotter",
]