# widgets/read_monitor_bitfields.py
"""
Dynamic 1..64 bitfield inspector mixin for ReadMonitor (row creation, Landscape/Portrait
reflow, sequential 0..N-1 auto-fill, slice extraction, and Dec/Hex/Bin/Dec+Hex formatting).
"""
import re
import customtkinter as ctk

from widgets.widgets_base import format_monitor_word


class ReadMonitorBitfieldsMixin:
    """Encapsulates the dynamic 1..64 bitfield inspector pane of ReadMonitor."""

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
