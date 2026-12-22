# widgets/read_monitor_bitfields.py
"""
Dynamic 1..64 bitfield inspector mixin for ReadMonitor (lazy UI creation, Landscape/Portrait
reflow, sequential 0..N-1 auto-fill, slice extraction, and Dec/Hex/Bin/Dec+Hex formatting).
"""
import re
import customtkinter as ctk

from widgets.widgets_base import BITFIELD_FORMATS, format_monitor_word


class ReadMonitorBitfieldsMixin:
    """Encapsulates the lazy-constructed dynamic 1..64 bitfield inspector pane of ReadMonitor."""

    def _ensure_bitfields_ui(self):
        """Lazily builds `bf_frame`, controls, and the active channel's bitfield rows on first open."""
        if getattr(self, "_bf_ui_built", False) and self.bf_frame is not None:
            return

        parent_frame = getattr(self, "_inner_frame", self)
        self.bf_frame = ctk.CTkFrame(parent_frame, fg_color="#1E1E1E", corner_radius=5)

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

        self._bf_ui_built = True
        self._adopted_children.add(self.bf_frame)
        self.bitfield_rows = []

        # Hydrate rows from active channel's persisted bitfield model
        ch = self.channels[self.active_ch_idx] if getattr(self, "channels", None) else {}
        self._bf_backup = dict(ch.get("bf_backup") or {})
        max_bits = self._get_data_bits()
        try:
            n_bf = max(1, min(max_bits, int(ch.get("num_bitfields") or self.num_bitfields.get() or 4)))
        except (ValueError, TypeError):
            n_bf = min(max_bits, 4)
        self.num_bitfields.set(str(n_bf))
        self._set_bitfield_row_count(n_bf, resize_tile=False)

        saved_bfs = ch.get("bitfields") or []
        for b_i, pair in enumerate(saved_bfs):
            if isinstance(pair, dict):
                nm_s, rg_s = pair.get("name", ""), pair.get("range", "")
            else:
                nm_s, rg_s = pair[0], pair[1]
            self._bf_backup[b_i] = (nm_s, rg_s)
            if b_i < len(self.bitfield_rows):
                self.bitfield_rows[b_i]["name"].set(nm_s)
                self.bitfield_rows[b_i]["range"].set(rg_s)

        self._layout_bitfields_pane(getattr(self, "_is_vertical", False))
        self._update_active_channel_header_accent()
        if self._last_raw_val is not None and self.show_bitfields.get():
            self._update_bitfield_labels(self._last_raw_val)

    def _layout_bitfields_pane(self, is_vertical: bool):
        """Reflows Bitfields header controls and rows between Landscape and Portrait."""
        if not getattr(self, "_bf_ui_built", False):
            return

        for w in self.bf_ctrl_frame.winfo_children():
            w.grid_forget()
        for c in range(9):
            self.bf_ctrl_frame.grid_columnconfigure(c, weight=0)

        if is_vertical:
            self.bf_ctrl_frame.grid_columnconfigure(4, weight=1)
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
            self.lbl_num_bf.grid(row=0, column=0, padx=(4, 6), pady=2, sticky="w")
            self.btn_bf_dec.grid(row=0, column=1, padx=2, pady=2)
            self.ent_num_bf.grid(row=0, column=2, padx=2, pady=2)
            self.btn_bf_inc.grid(row=0, column=3, padx=2, pady=2)
            self.lbl_bf_max.grid(row=0, column=4, padx=(6, 4), pady=2, sticky="w")
            self.lbl_bf_fmt.grid(row=0, column=5, padx=(8, 3), pady=2, sticky="e")
            self.bf_fmt_combo.grid(row=0, column=6, padx=(0, 6), pady=2, sticky="e")
            self.btn_bf_autofill.grid(row=0, column=7, padx=4, pady=2, sticky="e")

        self._update_active_channel_header_accent()
        for idx, bf in enumerate(self.bitfield_rows):
            self._layout_single_bitfield_row(idx, bf, is_vertical)

    def _sync_bitfield_bounds_for_type(self):
        max_bits = self._get_data_bits()
        if not getattr(self, "_bf_ui_built", False):
            try:
                typed_count = int(self.num_bitfields.get().strip())
            except ValueError:
                typed_count = min(4, max_bits)
            if typed_count > max_bits:
                self.num_bitfields.set(str(max_bits))
                if getattr(self, "channels", None) and 0 <= self.active_ch_idx < len(self.channels):
                    ch = self.channels[self.active_ch_idx]
                    ch["num_bitfields"] = max_bits
                    if len(ch.get("bitfields") or []) > max_bits:
                        for b_i in range(max_bits, len(ch["bitfields"])):
                            ch.setdefault("bf_backup", {})[b_i] = ch["bitfields"][b_i]
                        ch["bitfields"] = ch["bitfields"][:max_bits]
                self.app.log_msg(
                    f"ReadVar Bitfields: Clamped num_bitfields to {max_bits} (max bits for {self.var_type.get()})."
                )
            return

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

    def _step_num_bitfields(self, delta: int):
        self._ensure_bitfields_ui()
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
        if not self.winfo_exists() or not getattr(self, "_bf_ui_built", False):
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
        if not getattr(self, "_bf_ui_built", False):
            return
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
        self._ensure_bitfields_ui()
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
        if getattr(self, "_bf_ui_built", False) and self._last_raw_val is not None and self.show_bitfields.get():
            self._update_bitfield_labels(self._last_raw_val)

    def _format_bitfield_slice(self, bf_val: int, width: int, bf_fmt: str = None) -> str:
        eff_fmt = bf_fmt if bf_fmt in ("Dec", "Hex", "Bin", "Dec+Hex") else self.bf_display_fmt.get()
        if eff_fmt == "Dec":
            return str(bf_val)
        if eff_fmt == "Hex":
            nibbles = max(1, (width + 3) // 4)
            return f"0x{bf_val:0{nibbles}X}"
        if eff_fmt == "Bin":
            return format_monitor_word(bf_val, bits=width, is_signed=False, fmt="Bin", group_bin=True)
        # Default "Dec+Hex"
        return f"{bf_val}" if width == 1 else f"{bf_val} (0x{bf_val:X})"

    def _update_bitfield_labels(self, raw_val: int):
        if not getattr(self, "_bf_ui_built", False):
            return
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

    def toggle_bitfields(self):
        self._apply_optional_panes()
        self._update_trig_ui_state()
        self._recalc_read_tile_height()
        if self.show_bitfields.get():
            if self._last_raw_val is not None:
                self._update_bitfield_labels(self._last_raw_val)
            if self.is_var_valid():
                self.execute_read()
