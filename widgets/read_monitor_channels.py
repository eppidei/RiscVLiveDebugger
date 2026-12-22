# widgets/read_monitor_channels.py
"""
Multi-Channel (1..4) Oscilloscope Pill Selector & Color-Coded Numerical Column Mixin
for ReadMonitor (`+ Read Var`):
  - Option A UX: Single top `Addr/Name | Type | Fmt | Frac` config bar switched via
    compact colored channel pills (`[● CH1] [● CH2] ... [+ Ch] [- Ch]`) or by clicking
    any row in the numerical readout column.
  - 1-channel mode remains 100% compact and visually identical to single-variable Read Var.
  - 2..4-channel mode displays all variables and their live formatted values stacked in a
    clean color-coded column matching the overlapping plot trace colors.
"""
from collections import deque
import math
import struct
import customtkinter as ctk

from core.symbol_safety import validate_symbol_input
from widgets.widgets_base import (
    BITFIELD_FORMATS,
    MONITOR_FORMATS,
    MONITOR_TYPES,
    format_monitor_word,
    type_bit_width,
)

MAX_READ_CHANNELS = 4

CHANNEL_COLORS = [
    "#00A8FF",  # CH1: Electric Cyan (matches classic 1-channel trace)
    "#FFB74D",  # CH2: Warm Amber
    "#69F0AE",  # CH3: Mint Green
    "#FF80AB",  # CH4: Coral Pink
]


class ReadMonitorChannelsMixin:
    """Manages 1..4 channels, pill switcher, per-channel DWARF validation, and stacked numerical column."""

    MAX_CHANNELS = MAX_READ_CHANNELS
    CHANNEL_COLORS = CHANNEL_COLORS

    def _make_channel_dict(self, buf_sz: int = 100, pad_len: int = 0, stage_pad_len: int = 0) -> dict:
        yd = deque([float("nan")] * pad_len, maxlen=buf_sz)
        sd = deque([float("nan")] * stage_pad_len, maxlen=buf_sz)
        return {
            "var_name": "",
            "var_type": "uint32",
            "display_fmt": "Dec",
            "bf_display_fmt": "Dec+Hex",
            "frac_bits": "0",
            "num_bitfields": 4,
            "bitfields": [("", "") for _ in range(4)],
            "bf_backup": {},
            "is_valid": False,
            "validation_reason": "Empty symbol",
            "plan": None,
            "last_raw_val": None,
            "special_status": None,  # None or (label_txt, color_hex)
            "y_data": yd,
            "stage_y": sd,
        }

    def _init_channels_model(self, buf_sz: int = 100):
        self.channels = [self._make_channel_dict(buf_sz=buf_sz)]
        self.active_ch_idx = 0
        self._switching_channel = False
        self._ch_pill_buttons = []
        self._multi_row_widgets = []
        # Keep legacy aliases pointing to CH1 deques for 1-channel callers
        self.y_data = self.channels[0]["y_data"]
        self._stage_y = self.channels[0]["stage_y"]

    def _build_channels_ui(self):
        """Creates the collapsible top channel-pill bar and multi-channel stacked numerical readout card."""
        # Top pill switcher inside self.header_wrap (shown when len(self.channels) >= 2)
        self.ch_bar_frame = ctk.CTkFrame(self.header_wrap, fg_color="#182028", corner_radius=5)

        self.ch_pills_holder = ctk.CTkFrame(self.ch_bar_frame, fg_color="transparent")
        self.ch_pills_holder.pack(side="left", fill="x", expand=True, padx=(6, 4), pady=3)

        self.ch_actions_holder = ctk.CTkFrame(self.ch_bar_frame, fg_color="transparent")
        self.ch_actions_holder.pack(side="right", padx=(2, 6), pady=3)

        self.btn_ch_add = ctk.CTkButton(
            self.ch_actions_holder,
            text="+ Ch",
            width=46,
            height=22,
            font=("Consolas", 10, "bold"),
            fg_color="#00838F",
            hover_color="#006064",
            command=self.add_channel,
        )
        self.btn_ch_add.pack(side="left", padx=(0, 4))

        self.btn_ch_remove = ctk.CTkButton(
            self.ch_actions_holder,
            text="− Ch",
            width=46,
            height=22,
            font=("Consolas", 10, "bold"),
            fg_color="#455A64",
            hover_color="#C62828",
            command=self.remove_channel,
        )
        self.btn_ch_remove.pack(side="left")

        # Stacked color-coded numerical readout card inside self.readout_wrap (shown when len >= 2)
        self.multi_readout_frame = ctk.CTkFrame(
            self.readout_wrap,
            fg_color="#161B22",
            corner_radius=6,
            border_width=1,
            border_color="#2C3846",
        )

        for w in (self.ch_bar_frame, self.ch_pills_holder, self.multi_readout_frame):
            w.bind("<MouseWheel>", self._on_tile_mousewheel, add="+")

        if hasattr(self.app, "_tip"):
            try:
                self.app._tip(
                    self.btn_ch_add,
                    "Add another variable channel (up to 4 channels sampled coherently in 1 JTAG halt)",
                )
                self.app._tip(
                    self.btn_ch_remove,
                    "Remove the currently selected channel",
                )
            except Exception:
                pass

    # --- CHANNEL QUERIES & MODEL SYNCHRONIZATION ---
    def get_channel_color(self, ch_idx: int) -> str:
        return self.CHANNEL_COLORS[ch_idx % len(self.CHANNEL_COLORS)]

    def is_multichannel(self) -> bool:
        return len(self.channels) > 1

    def has_any_valid_channel(self) -> bool:
        self._sync_active_vars_to_channel()
        return any(bool(ch.get("is_valid")) for ch in self.channels)

    def get_active_var_names(self) -> list:
        """Returns non-empty variable expressions across all channels (used by Breakpoint '+ Tiles' & Src picker)."""
        self._sync_active_vars_to_channel()
        out = []
        for ch in self.channels:
            nm = (ch.get("var_name") or "").strip()
            if nm and nm not in out:
                out.append(nm)
        return out

    def _get_channel_bits(self, ch_idx: int) -> int:
        if ch_idx == self.active_ch_idx and not self._switching_channel:
            return type_bit_width(self.var_type.get())
        return type_bit_width(self.channels[ch_idx].get("var_type", "uint32"))

    def _get_channel_elem_bytes(self, ch_idx: int) -> int:
        return max(1, self._get_channel_bits(ch_idx) // 8)

    def _get_channel_frac_bits(self, ch_idx: int) -> int:
        raw = (
            self.frac_bits.get()
            if (ch_idx == self.active_ch_idx and not self._switching_channel)
            else self.channels[ch_idx].get("frac_bits", "0")
        )
        try:
            return max(0, int(str(raw).strip()))
        except ValueError:
            return 0

    def _sync_active_vars_to_channel(self):
        """Mirrors the top bar's active StringVars into self.channels[self.active_ch_idx]."""
        if self._switching_channel or not getattr(self, "channels", None):
            return
        idx = self.active_ch_idx
        if not (0 <= idx < len(self.channels)):
            return
        ch = self.channels[idx]
        ch["var_name"] = self.var_name.get()
        ch["var_type"] = self.var_type.get()
        ch["display_fmt"] = self.display_fmt.get()
        ch["bf_display_fmt"] = self.bf_display_fmt.get()
        ch["frac_bits"] = self.frac_bits.get()
        if getattr(self, "_bf_ui_built", False):
            ch["num_bitfields"] = len(self.bitfield_rows)
            ch["bitfields"] = [(bf["name"].get(), bf["range"].get()) for bf in self.bitfield_rows]
            ch["bf_backup"] = dict(self._bf_backup)

    def _revalidate_inactive_channels(self):
        """Re-runs headless symbol validation on non-selected channels (e.g. after Load .elf)."""
        for idx, ch in enumerate(self.channels):
            if idx == self.active_ch_idx:
                continue
            expr = (ch.get("var_name") or "").strip()
            if not expr:
                ch["is_valid"] = False
                ch["validation_reason"] = "Empty symbol"
                ch["plan"] = None
                continue
            ok, reason, plan = validate_symbol_input(
                expr,
                self.app,
                mode="var_any",
                allow_raw_hex=True,
                allow_aggregate_base=False,
                elem_bytes=self._get_channel_elem_bytes(idx),
            )
            ch["is_valid"] = bool(ok)
            ch["validation_reason"] = reason or ""
            ch["plan"] = plan if ok else None

    def resolve_channel_address_plan(self, ch_idx: int):
        """Returns (plan_dict, err_msg, elem_bytes) for channel ch_idx, or (None, err_msg, elem_bytes)."""
        self._sync_active_vars_to_channel()
        ch = self.channels[ch_idx]
        eb = self._get_channel_elem_bytes(ch_idx)
        raw_name = (ch.get("var_name") or "").strip()
        if not raw_name:
            return None, "Empty variable", eb
        if ch_idx == self.active_ch_idx:
            plan, err_msg = self.resolve_address_plan(self.var_name.get(), elem_bytes=eb)
            ch["is_valid"] = plan is not None
            ch["plan"] = plan
            return plan, err_msg, eb
        if not ch.get("is_valid"):
            return None, ch.get("validation_reason") or f"'{raw_name}' is invalid.", eb
        plan, err_msg = super().resolve_address_plan(raw_name, elem_bytes=eb)
        return plan, err_msg, eb

    def get_channel_read_specs(self) -> list:
        """
        Returns [(ch_idx, raw_name, elem_bytes, plan, err_msg), ...] for all channels in this widget.
        Used by execute_read(), Read All, and Align Plots for coherent single-halt sampling.
        """
        specs = []
        for idx in range(len(self.channels)):
            plan, err_msg, eb = self.resolve_channel_address_plan(idx)
            raw_name = (self.channels[idx].get("var_name") or "").strip()
            specs.append((idx, raw_name, eb, plan, err_msg))
        return specs

    # --- CHANNEL SWITCHING, ADDING & REMOVING ---
    def select_channel(self, idx: int, focus_entry: bool = False):
        if not (0 <= idx < len(self.channels)):
            return
        if idx == self.active_ch_idx and not self._switching_channel:
            self._sync_active_vars_to_channel()
            self._refresh_channel_pills()
            self._refresh_multi_readout_rows()
            if focus_entry:
                self.name_entry.focus_set()
            return

        self._sync_active_vars_to_channel()
        if hasattr(self, "sym_ctrl") and self.sym_ctrl is not None:
            self.sym_ctrl.hide_popup()

        self._switching_channel = True
        try:
            self.active_ch_idx = idx
            ch = self.channels[idx]
            vt = ch.get("var_type", "uint32")
            self.var_type.set(vt if vt in MONITOR_TYPES else "uint32")

            df = ch.get("display_fmt", "Dec")
            self.display_fmt.set(df if df in MONITOR_FORMATS else "Dec")

            bff = ch.get("bf_display_fmt", "Dec+Hex")
            self.bf_display_fmt.set(bff if bff in BITFIELD_FORMATS else "Dec+Hex")

            self.frac_bits.set(str(ch.get("frac_bits", "0")))
            self._last_raw_val = ch.get("last_raw_val")

            # Restore this channel's bitfield definitions (into live UI rows if built, else model-only)
            self._bf_backup = dict(ch.get("bf_backup") or {})
            max_bits = type_bit_width(self.var_type.get())
            n_bf = max(1, min(max_bits, int(ch.get("num_bitfields") or 4)))
            self.num_bitfields.set(str(n_bf))
            saved_bfs = ch.get("bitfields") or []
            for b_i, pair in enumerate(saved_bfs):
                if isinstance(pair, dict):
                    nm_s, rg_s = pair.get("name", ""), pair.get("range", "")
                else:
                    nm_s, rg_s = pair[0], pair[1]
                self._bf_backup[b_i] = (nm_s, rg_s)
            if getattr(self, "_bf_ui_built", False):
                self._set_bitfield_row_count(n_bf, resize_tile=False)
                for b_i, pair in enumerate(saved_bfs):
                    nm_s, rg_s = (
                        (pair.get("name", ""), pair.get("range", ""))
                        if isinstance(pair, dict)
                        else (pair[0], pair[1])
                    )
                    if b_i < len(self.bitfield_rows):
                        self.bitfield_rows[b_i]["name"].set(nm_s)
                        self.bitfield_rows[b_i]["range"].set(rg_s)

            self.var_name.set(ch.get("var_name", ""))
        finally:
            self._switching_channel = False

        if hasattr(self, "sym_ctrl") and self.sym_ctrl is not None:
            self.sym_ctrl.revalidate()

        self._update_active_channel_header_accent()
        self._refresh_channel_pills()
        self._refresh_multi_readout_rows()
        if self.show_bitfields.get() and getattr(self, "_bf_ui_built", False):
            if self._last_raw_val is not None and ch.get("is_valid"):
                self._update_bitfield_labels(self._last_raw_val)
            else:
                for bf in self.bitfield_rows:
                    bf["label"].configure(text="-", text_color="#888888")
        self._update_trig_ui_state()
        if focus_entry:
            self.name_entry.focus_set()

    def add_channel(self):
        if len(self.channels) >= self.MAX_CHANNELS:
            return
        self._sync_active_vars_to_channel()
        buf_sz = self.get_buffer_capacity()
        pad_len = len(self.x_data)
        stage_len = len(self._stage_x)
        new_ch = self._make_channel_dict(buf_sz=buf_sz, pad_len=pad_len, stage_pad_len=stage_len)
        self.channels.append(new_ch)
        new_idx = len(self.channels) - 1

        self._sync_channel_chrome_layout()
        self.select_channel(new_idx, focus_entry=True)
        self._recalc_read_tile_height()
        if self.show_plot.get():
            self.update_plot_visuals()

    def remove_channel(self, idx: int = None):
        if len(self.channels) <= 1:
            return
        self._sync_active_vars_to_channel()
        rm_idx = self.active_ch_idx if idx is None else idx
        if not (0 <= rm_idx < len(self.channels)):
            return

        self.channels.pop(rm_idx)
        # Re-anchor legacy aliases to channel 0 in case CH1 was removed
        self.y_data = self.channels[0]["y_data"]
        self._stage_y = self.channels[0]["stage_y"]

        # Clamp internal CHk trigger source if it referenced the removed highest channel
        raw_src = self.trig_src.get().strip().upper()
        if raw_src in ("CH1", "CH2", "CH3", "CH4"):
            ch_num = int(raw_src[2:])
            if ch_num > len(self.channels):
                self.trig_src.set("")

        next_idx = min(self.active_ch_idx, len(self.channels) - 1)
        # Force reload into top bar even if numeric index stayed 0
        self.active_ch_idx = -1
        self._sync_channel_chrome_layout()
        self.select_channel(next_idx)
        self._recalc_read_tile_height()
        if self.show_plot.get():
            self.update_plot_visuals()

    # --- MULTI-CHANNEL CHROME, PILLS & STACKED NUMERICAL COLUMN ---
    def _update_active_channel_header_accent(self):
        is_vert = getattr(self, "_is_vertical", False)
        bf_built = getattr(self, "_bf_ui_built", False)
        if self.is_multichannel():
            col = self.get_channel_color(self.active_ch_idx)
            tag = f"● CH{self.active_ch_idx + 1}:" if is_vert else f"● CH{self.active_ch_idx + 1} Name:"
            self.lbl_title.configure(text=tag, text_color=col, font=("Consolas", 12, "bold"))
            if bf_built:
                bf_hdr = f"Fields [CH{self.active_ch_idx + 1}]:" if is_vert else f"Num Bitfields [CH{self.active_ch_idx + 1}]:"
                self.lbl_num_bf.configure(text=bf_hdr, text_color=col)
        else:
            self.lbl_title.configure(text="Read | Name:", text_color="#DCE4EE", font=("Consolas", 12))
            if bf_built:
                bf_hdr = "Fields:" if is_vert else "Num Bitfields:"
                self.lbl_num_bf.configure(text=bf_hdr, text_color="#80DEEA")

    def _rebuild_multi_readout_rows(self):
        for row_d in self._multi_row_widgets:
            try:
                row_d["frame"].destroy()
            except Exception:
                pass
        self._multi_row_widgets.clear()

        if not self.is_multichannel():
            return

        for idx in range(len(self.channels)):
            col = self.get_channel_color(idx)
            rf = ctk.CTkFrame(
                self.multi_readout_frame,
                fg_color="#1A212B",
                corner_radius=4,
                border_width=1,
                border_color="#26323F",
            )
            rf.pack(fill="x", padx=6, pady=(4 if idx == 0 else 2, 4 if idx == len(self.channels) - 1 else 2))
            rf.grid_columnconfigure(1, weight=1)

            lbl_ch = ctk.CTkLabel(
                rf,
                text=f"● CH{idx + 1}",
                font=("Consolas", 11, "bold"),
                text_color=col,
                width=54,
                anchor="w",
            )
            lbl_ch.grid(row=0, column=0, padx=(7, 4), pady=3, sticky="w")

            lbl_var = ctk.CTkLabel(
                rf,
                text="(unassigned)",
                font=("Consolas", 12, "bold"),
                text_color=col,
                anchor="w",
            )
            lbl_var.grid(row=0, column=1, padx=(2, 6), pady=3, sticky="ew")

            lbl_meta = ctk.CTkLabel(
                rf,
                text="uint32·Dec",
                font=("Consolas", 10),
                text_color="#78909C",
                anchor="e",
            )
            lbl_meta.grid(row=0, column=2, padx=(4, 8), pady=3, sticky="e")

            lbl_val = ctk.CTkLabel(
                rf,
                text="---",
                font=("Consolas", 14, "bold"),
                text_color=col,
                anchor="e",
            )
            lbl_val.grid(row=0, column=3, padx=(4, 8), pady=3, sticky="e")

            for clickable in (rf, lbl_ch, lbl_var, lbl_meta, lbl_val):
                clickable.bind("<Button-1>", lambda _e, c_i=idx: self.select_channel(c_i))
                clickable.bind("<MouseWheel>", self._on_tile_mousewheel, add="+")

            self._multi_row_widgets.append(
                {
                    "frame": rf,
                    "lbl_ch": lbl_ch,
                    "lbl_var": lbl_var,
                    "lbl_meta": lbl_meta,
                    "lbl_val": lbl_val,
                }
            )

    def _refresh_channel_pills(self):
        if not self.is_multichannel():
            return
        if len(self._ch_pill_buttons) != len(self.channels):
            for b in self._ch_pill_buttons:
                try:
                    b.destroy()
                except Exception:
                    pass
            self._ch_pill_buttons.clear()
            for idx in range(len(self.channels)):
                btn = ctk.CTkButton(
                    self.ch_pills_holder,
                    text=f"● CH{idx + 1}",
                    height=22,
                    width=74,
                    corner_radius=5,
                    border_width=1,
                    font=("Consolas", 10, "bold"),
                    command=lambda c_i=idx: self.select_channel(c_i),
                )
                btn.pack(side="left", padx=(0, 4))
                btn.bind("<MouseWheel>", self._on_tile_mousewheel, add="+")
                self._ch_pill_buttons.append(btn)

        is_vert = getattr(self, "_is_vertical", False)
        max_nm = 7 if is_vert else 13
        for idx, btn in enumerate(self._ch_pill_buttons):
            ch = self.channels[idx]
            col = self.get_channel_color(idx)
            nm = (ch.get("var_name") or "").strip()
            short_nm = (nm[: max_nm - 1] + "…") if len(nm) > max_nm else nm
            pill_txt = f"● CH{idx + 1} {short_nm}" if short_nm else f"● CH{idx + 1}"
            is_sel = idx == self.active_ch_idx
            is_bad = bool(nm and not ch.get("is_valid"))
            b_col = "#FF5252" if is_bad else (col if is_sel else "#344250")
            fg_col = "#263545" if is_sel else "#1B232C"
            txt_col = "#FF8A80" if is_bad else (col if is_sel else "#B0BEC5")
            btn.configure(
                text=pill_txt,
                fg_color=fg_col,
                hover_color="#2D3E50",
                border_color=b_col,
                border_width=2 if is_sel else 1,
                text_color=txt_col,
            )

        self.btn_ch_add.configure(state="normal" if len(self.channels) < self.MAX_CHANNELS else "disabled")
        self.btn_ch_remove.configure(state="normal" if len(self.channels) > 1 else "disabled")

    def _format_channel_value_text(self, ch_idx: int) -> tuple:
        """Returns (display_text, color_hex, font_tuple) for channel ch_idx."""
        ch = self.channels[ch_idx]
        col = self.get_channel_color(ch_idx)
        nm = (ch.get("var_name") or "").strip()
        if not nm:
            return "---", "#607D8B", ("Consolas", 13, "bold")
        if not ch.get("is_valid"):
            return "LOCKED", "#FF5252", ("Consolas", 12, "bold")
        spec = ch.get("special_status")
        if spec is not None:
            return spec[0], spec[1], ("Consolas", 13, "bold")
        raw_val = ch.get("last_raw_val")
        if raw_val is None:
            return "---", col, ("Consolas", 14, "bold")

        bits = self._get_channel_bits(ch_idx)
        vtype = ch.get("var_type", "uint32")
        fmt = ch.get("display_fmt", "Dec")
        f_bits = self._get_channel_frac_bits(ch_idx)
        txt = format_monitor_word(
            raw_val,
            bits=bits,
            is_signed=vtype.startswith("int"),
            fmt=fmt,
            frac_bits=f_bits,
            group_bin=True,
        )
        if fmt == "Bin" and bits == 64:
            f_cfg = ("Consolas", 9, "bold")
        elif fmt == "Bin" and bits == 32:
            f_cfg = ("Consolas", 10, "bold")
        elif bits == 64 and fmt in ("Oct", "Hex", "Dec"):
            f_cfg = ("Consolas", 12, "bold")
        else:
            f_cfg = ("Consolas", 14, "bold")
        return txt, col, f_cfg

    def _refresh_multi_readout_rows(self):
        if not self.is_multichannel():
            return
        if len(self._multi_row_widgets) != len(self.channels):
            self._rebuild_multi_readout_rows()

        is_vert = getattr(self, "_is_vertical", False)
        for idx, rw in enumerate(self._multi_row_widgets):
            ch = self.channels[idx]
            col = self.get_channel_color(idx)
            is_sel = idx == self.active_ch_idx
            nm = (ch.get("var_name") or "").strip()
            vtype = ch.get("var_type", "uint32")
            fmt = ch.get("display_fmt", "Dec")
            fb = self._get_channel_frac_bits(idx)
            q_tag = f"·Q{fb}" if (fb > 0 and fmt == "Dec") else ""
            meta_txt = f"{vtype}·{fmt}{q_tag}"

            rw["frame"].configure(
                fg_color="#222E3C" if is_sel else "#181F28",
                border_color=col if is_sel else "#26323F",
                border_width=1,
            )
            prefix = "▸" if is_sel else " "
            rw["lbl_ch"].configure(text=f"{prefix}● CH{idx + 1}", text_color=col)

            if not nm:
                rw["lbl_var"].configure(text="(click to pick var)", text_color="#607D8B")
            elif not ch.get("is_valid"):
                rw["lbl_var"].configure(text=nm, text_color="#FF8A80")
            else:
                rw["lbl_var"].configure(text=nm, text_color=col)

            if is_vert:
                rw["lbl_meta"].grid_remove()
            else:
                rw["lbl_meta"].grid()
                rw["lbl_meta"].configure(text=meta_txt)

            val_txt, val_col, val_font = self._format_channel_value_text(idx)
            rw["lbl_val"].configure(text=val_txt, text_color=val_col, font=val_font)

    def _sync_channel_chrome_layout(self):
        """Toggles between compact 1-channel chrome and 2..4-channel pill bar + stacked readout card."""
        if self.is_multichannel():
            self.ch_bar_frame.pack(fill="x", padx=10, pady=(6, 0), before=self.config_frame)
            self.multi_readout_frame.pack(fill="x", padx=12, pady=(2, 2), before=self.display_frame)
            self.btn_add_ch_inline.configure(state="normal" if len(self.channels) < self.MAX_CHANNELS else "disabled")
            self._rebuild_multi_readout_rows()
            self._refresh_channel_pills()
            self._refresh_multi_readout_rows()
        else:
            self.ch_bar_frame.pack_forget()
            self.multi_readout_frame.pack_forget()
            self.btn_add_ch_inline.configure(state="normal")
        self._apply_orientation(getattr(self, "_is_vertical", False))
        self._on_viewport_configure()

    def decode_channel_word(self, ch_idx: int, raw_val: int) -> tuple:
        """
        Decodes unsigned raw_val for channel ch_idx into (numeric_val, masked_raw, progress_ratio),
        updating that channel's cached value and UI labels.
        """
        self._sync_active_vars_to_channel()
        ch = self.channels[ch_idx]
        bits = self._get_channel_bits(ch_idx)
        v_type = ch.get("var_type", "uint32")
        is_signed = v_type.startswith("int")
        masked = int(raw_val) & ((1 << bits) - 1)
        ch["last_raw_val"] = masked
        ch["special_status"] = None

        val = masked - (1 << bits) if (is_signed and (masked & (1 << (bits - 1)))) else masked
        fmt = ch.get("display_fmt", "Dec")
        if fmt == "Float" and bits in (16, 32, 64):
            if bits == 64:
                f_val = struct.unpack("<d", struct.pack("<Q", masked))[0]
            elif bits == 32:
                f_val = struct.unpack("<f", struct.pack("<I", masked))[0]
            else:
                f_val = struct.unpack("<e", struct.pack("<H", masked))[0]
            numeric_val = f_val if math.isfinite(f_val) else float("nan")
            ratio = 0.0
        else:
            f_bits = self._get_channel_frac_bits(ch_idx)
            numeric_val = val / (1 << f_bits) if f_bits > 0 else float(val)
            min_v = -(1 << (bits - 1)) if is_signed else 0
            max_v = (1 << (bits - 1)) - 1 if is_signed else (1 << bits) - 1
            ratio = (val - min_v) / (max_v - min_v) if max_v > min_v else 0.0

        if ch_idx == self.active_ch_idx:
            self._last_raw_val = masked
            if not self.is_multichannel():
                self._render_main_value(masked)
                self.progress.set(max(0.0, min(ratio, 1.0)))
            if self.show_bitfields.get():
                self._update_bitfield_labels(masked)

        return float(numeric_val), masked, ratio
