# widgets/bp_watchlist_mixin.py
"""
Virtualized right-pane watchlist, DWARF scalar/aggregate classifier, RAM-section-bounded
coalesced JTAG burst reader, on-demand 64-bit upgrade, and layout persistence mixin for
BaseBreakpointWidget.
"""
import struct
import threading
import tkinter as tk

from core.elf_expr_planner import get_dwarf_type_size, unwrap_dwarf_type
from core.ocd_backend import parse_ocd_dump_words, parse_ocd_scalar_word
from core.symbol_safety import validate_symbol_input

_MMIO_SEC_HINTS = ("mmio", "periph", "iomem", "fabric", "fpga", "plic", "clint")


class _LightweightStrVar:
    """Zero-Tk-overhead string holder preserving .get()/.set() compatibility for 1000+ variable entries."""

    __slots__ = ("_val", "_on_set")

    def __init__(self, value: str = "Auto", on_set=None):
        self._val = str(value)
        self._on_set = on_set

    def get(self) -> str:
        return self._val

    def set(self, value: str):
        self._val = str(value)
        if self._on_set is not None:
            self._on_set(self._val)


class _LightweightValProxy:
    """Zero-Tk-overhead label proxy exposing .cget('text') over pure-data variable entries."""

    __slots__ = ("_info",)

    def __init__(self, info: dict):
        self._info = info

    def cget(self, key: str):
        if key == "text":
            return self._info.get("formatted", "---")
        if key == "text_color":
            return "#FFD740" if self._info.get("changed") else "#00E676"
        return ""


class BreakpointWatchlistMixin:
    """Encapsulates the selective watchlist catalog, coalesced RAM burst reader, and row formatters."""

    # =====================================================================
    # LIGHTWEIGHT WATCHLIST CATALOG & SAFE COALESCED RAM READER
    # =====================================================================
    def _build_ram_section_ranges(self) -> list:
        """Returns [(start_int, end_int, sec_name), ...] for safe non-MMIO RAM data sections."""
        elf_info = getattr(self.app, "elf_info", None) or {}
        secs = elf_info.get("data_sections") or elf_info.get("sections") or []
        ranges = []
        for s in secs:
            sname = (s.get("name") or "").lower()
            sflags = int(s.get("flags", 0x3) or 0)
            saddr = int(s.get("addr", 0) or 0)
            ssz = int(s.get("size", 0) or 0)
            if ssz <= 0 or (sflags & 0x4):  # Skip empty or executable .text sections
                continue
            if any(k in sname for k in _MMIO_SEC_HINTS):
                continue
            ranges.append((saddr, saddr + ssz, sname))
        return ranges

    @staticmethod
    def _span_in_single_ram_section(start_addr: int, end_addr: int, ram_ranges: list) -> bool:
        for lo, hi, _ in ram_ranges:
            if lo <= start_addr and end_addr <= hi:
                return True
        return False

    def _effective_row_fmt(self, info: dict) -> str:
        raw_fmt = info["fmt_var"].get()
        if raw_fmt == "Auto":
            return info.get("auto_fmt", "Hex")
        return raw_fmt

    def _effective_read_bits_for_row(self, info: dict) -> int:
        eff_fmt = self._effective_row_fmt(info)
        base_bits = info.get("bits", 32)
        if eff_fmt in ("uint64", "int64", "double") or base_bits == 64:
            return 64
        if base_bits in (8, 16):
            return base_bits
        return 32

    def _eligible_bulk_var_names(self, names=None) -> list:
        """Filters candidate names down to safe RAM scalar globals (skipping struct/array blobs & MMIO)."""
        ram_ranges = self._build_ram_section_ranges()
        cand_list = list(self.var_rows.keys()) if names is None else list(names)
        out = []
        for vn in cand_list:
            info = self.var_rows.get(vn)
            if not info:
                continue
            if info.get("kind") == "aggregate" and not info.get("is_custom"):
                continue
            a_int = info.get("addr_int")
            if a_int is None:
                continue
            # If ELF data_sections are present, restrict bulk 'All Globals' to known RAM sections
            if ram_ranges and not info.get("is_custom"):
                eb = max(1, self._effective_read_bits_for_row(info) // 8)
                if not self._span_in_single_ram_section(a_int, a_int + eb, ram_ranges):
                    continue
            out.append(vn)
        return out

    def _read_watched_vars_locked(self, ocd) -> dict:
        """Reads ONLY user-checked (☑) watched variables using safe contiguous block coalescing."""
        watched_now = [vn for vn in self.var_rows.keys() if vn in self.watched_vars]
        if not watched_now:
            return {}
        return self._read_vars_coalesced_locked(ocd, watched_now)

    def _read_all_vars_locked(self, ocd, target_names=None) -> dict:
        """Reads the specified variable names (or all eligible scalar globals when None) via coalesced bursts."""
        names = self._eligible_bulk_var_names() if target_names is None else list(target_names)
        if not names:
            return {}
        return self._read_vars_coalesced_locked(ocd, names)

    def _read_vars_coalesced_locked(self, ocd, var_names: list) -> dict:
        """
        Coalesces nearby 4-byte-aligned 32/64-bit reads into bounded 'mdw <base> <count>' bursts:
          - Always merges back-to-back / overlapping variables (gap == 0 -> zero unrequested bus bytes).
          - Bridges small gaps (<= 32B) ONLY when both variables lie inside the same ELF RAM data section.
          - Reads 8-bit ('mdb') and 16-bit ('mdh') scalars accurately without alignment skips.
        """
        results = {}
        word_items = []   # [(addr_int, byte_len, eff_bits, var_name)]
        sub_items = []    # [(addr_int, eff_bits, var_name)]
        ram_ranges = self._build_ram_section_ranges()

        for vn in var_names:
            info = self.var_rows.get(vn)
            if not info:
                continue
            a_int = info.get("addr_int")
            if a_int is None:
                continue
            eff_bits = self._effective_read_bits_for_row(info)
            if eff_bits in (32, 64):
                if (a_int % 4) != 0:
                    continue
                word_items.append((a_int, 8 if eff_bits == 64 else 4, eff_bits, vn))
            elif eff_bits == 16:
                if (a_int % 2) != 0:
                    continue
                sub_items.append((a_int, 16, vn))
            else:
                sub_items.append((a_int, 8, vn))

        # 1. Coalesce 4B-aligned 32/64-bit reads
        word_items.sort(key=lambda it: (it[0], -it[1]))
        spans = []
        for item in word_items:
            a_int, b_len, _, _ = item
            item_end = a_int + b_len
            if not spans:
                spans.append([a_int, item_end, [item]])
                continue
            sp_start, sp_end, sp_members = spans[-1]
            new_end = max(sp_end, item_end)
            new_words = (new_end - sp_start) // 4
            gap = a_int - sp_end
            can_merge = new_words <= self.MAX_COALESCE_WORDS and (
                gap <= 0
                or (
                    gap <= self.MAX_COALESCE_GAP_BYTES
                    and self._span_in_single_ram_section(sp_start, new_end, ram_ranges)
                )
            )
            if can_merge:
                spans[-1][1] = new_end
                sp_members.append(item)
            else:
                spans.append([a_int, item_end, [item]])

        for sp_start, sp_end, sp_members in spans:
            word_cnt = (sp_end - sp_start) // 4
            cmd = f"mdw 0x{sp_start:08X}" if word_cnt == 1 else f"mdw 0x{sp_start:08X} {word_cnt}"
            resp = ocd.send(cmd)
            if word_cnt == 1:
                w0 = parse_ocd_scalar_word(resp, bits=32)
                words = [w0] if w0 is not None else []
            else:
                words = parse_ocd_dump_words(resp, bits=32)

            if len(words) >= word_cnt:
                for a_int, _b_len, eff_bits, vn in sp_members:
                    w_off = (a_int - sp_start) // 4
                    if eff_bits == 64:
                        val = (words[w_off] & 0xFFFFFFFF) | ((words[w_off + 1] & 0xFFFFFFFF) << 32)
                    else:
                        val = words[w_off] & 0xFFFFFFFF
                    self.var_rows[vn]["read_bits"] = eff_bits
                    results[vn] = val
            else:
                # Fallback if target/mock returned partial burst
                for a_int, _b_len, eff_bits, vn in sp_members:
                    single_cmd = f"mdw 0x{a_int:08X} 2" if eff_bits == 64 else f"mdw 0x{a_int:08X}"
                    val = parse_ocd_scalar_word(ocd.send(single_cmd), bits=eff_bits)
                    if val is not None:
                        self.var_rows[vn]["read_bits"] = eff_bits
                        results[vn] = val

        # 2. Deduplicated 8-bit / 16-bit scalar reads
        sub_cache = {}
        for a_int, eff_bits, vn in sub_items:
            ck = (a_int, eff_bits)
            if ck not in sub_cache:
                op = "mdh" if eff_bits == 16 else "mdb"
                sub_cache[ck] = parse_ocd_scalar_word(ocd.send(f"{op} 0x{a_int:08X}"), bits=eff_bits)
            val = sub_cache[ck]
            if val is not None:
                self.var_rows[vn]["read_bits"] = eff_bits
                results[vn] = val

        return results

    def _apply_var_snapshot_ui(self, results: dict, highlight_changes: bool = True) -> int:
        changed_count = 0
        # Clear stale change flags on rows not updated in this snapshot
        for vn, info in self.var_rows.items():
            if vn not in results:
                info["changed"] = False

        for var_name, raw_val in results.items():
            info = self.var_rows.get(var_name)
            if not info:
                continue
            prev_raw = info["raw"]
            changed = highlight_changes and (prev_raw is not None) and (prev_raw != raw_val)
            if changed:
                changed_count += 1
            info["raw"] = raw_val
            info["changed"] = changed
            self._recompute_row_formatted_text(var_name)

        self._render_var_listbox()
        self._sync_selected_row_bar()
        return changed_count

    # =====================================================================
    # PURE-DATA CATALOG BUILDER & VIRTUALIZED LISTBOX RENDERER
    # =====================================================================
    def _classify_dwarf_symbol(self, var_name: str, addr: str, var_types: dict, dwarf_types: dict) -> dict:
        try:
            addr_int = int(addr, 16)
        except ValueError:
            addr_int = None

        t_ref = var_types.get(var_name)
        t_unw, _ = unwrap_dwarf_type(dwarf_types, t_ref) if (t_ref is not None and dwarf_types) else (None, None)

        if t_unw:
            kind_dw = t_unw.get("kind")
            sz = get_dwarf_type_size(dwarf_types, t_ref)
            if kind_dw == "base":
                bits = sz * 8 if sz in (1, 2, 4, 8) else 32
                if t_unw.get("is_float"):
                    auto_fmt = "double" if sz == 8 else ("float" if sz == 4 else "Hex")
                elif sz in (1, 2, 4, 8):
                    auto_fmt = f"{'int' if t_unw.get('signed') else 'uint'}{bits}"
                else:
                    auto_fmt = "Hex"
                return {"kind": "scalar", "bits": bits, "auto_fmt": auto_fmt, "type_tag": auto_fmt, "addr_int": addr_int}

            if kind_dw in ("pointer", "union"):
                bits = sz * 8 if sz in (1, 2, 4, 8) else 32
                tag = f"ptr{bits}" if kind_dw == "pointer" else f"union {sz}B"
                return {"kind": "scalar", "bits": bits, "auto_fmt": "Hex", "type_tag": tag, "addr_int": addr_int}

            if kind_dw in ("struct", "array"):
                return {
                    "kind": "aggregate",
                    "bits": 32,
                    "auto_fmt": "Hex",
                    "type_tag": f"{kind_dw} {sz}B",
                    "addr_int": addr_int,
                }

        # .map-only fallback (no DWARF type info)
        if addr_int is not None:
            fallback_bits = 32 if (addr_int % 4 == 0) else (16 if (addr_int % 2 == 0) else 8)
        else:
            fallback_bits = 32
        return {"kind": "scalar", "bits": fallback_bits, "auto_fmt": "Hex", "type_tag": "", "addr_int": addr_int}

    def _make_var_row_entry(
        self,
        var_name: str,
        addr: str,
        meta: dict,
        is_custom: bool = False,
        prev_entry: dict = None,
    ) -> dict:
        saved_fmt = self._var_fmt_overrides.get(var_name, self.global_fmt.get())
        if saved_fmt not in self.FORMATS:
            saved_fmt = "Auto"

        def _on_fmt_mutated(new_fmt: str, vn: str = var_name):
            if new_fmt == self.global_fmt.get():
                self._var_fmt_overrides.pop(vn, None)
            else:
                self._var_fmt_overrides[vn] = new_fmt

        fmt_holder = _LightweightStrVar(saved_fmt, on_set=_on_fmt_mutated)
        bits = meta["bits"]
        same_layout = bool(
            prev_entry
            and prev_entry.get("addr") == addr
            and prev_entry.get("bits") == bits
        )
        entry = {
            "addr": addr,
            "addr_int": meta["addr_int"],
            "bits": bits,
            "read_bits": prev_entry["read_bits"] if same_layout else bits,
            "raw": prev_entry["raw"] if same_layout else None,
            "changed": False,
            "kind": meta["kind"],
            "auto_fmt": meta["auto_fmt"],
            "type_tag": meta["type_tag"],
            "is_custom": is_custom,
            "fmt_var": fmt_holder,
            "formatted": "---",
        }
        entry["val_lbl"] = _LightweightValProxy(entry)
        return entry

    def populate_var_rows(self):
        old_rows = dict(self.var_rows)
        self.var_rows.clear()

        source_vars = self.app.var_symbols if self.app.var_symbols else self.app.symbol_table
        elf_info = getattr(self.app, "elf_info", None) or {}
        var_types = elf_info.get("var_types") or {}
        dwarf_types = elf_info.get("types") or {}

        # 1. Re-populate user custom expressions first (struct.field, arr[i], 0x hex)
        valid_customs = []
        for c_expr in self._custom_watch_exprs:
            if source_vars and c_expr in source_vars:
                continue
            ok, _reason, info = validate_symbol_input(
                c_expr,
                self.app,
                mode="var_static",
                allow_raw_hex=True,
                allow_aggregate_base=False,
            )
            if ok and info and info.get("static_addr"):
                valid_customs.append(c_expr)
                eb_s = info.get("suggested_elem_bits")
                c_bits = int(eb_s) if eb_s in ("8", "16", "32", "64") else 32
                sug_t = info.get("suggested_type")
                c_auto = sug_t if sug_t in self.FORMATS else "Hex"
                try:
                    a_int = int(info["static_addr"], 16)
                except ValueError:
                    a_int = None
                meta = {
                    "kind": "scalar",
                    "bits": c_bits,
                    "auto_fmt": c_auto,
                    "type_tag": c_auto if c_auto != "Hex" else f"{c_bits}b",
                    "addr_int": a_int,
                }
                self.var_rows[c_expr] = self._make_var_row_entry(
                    c_expr, info["static_addr"], meta, is_custom=True, prev_entry=old_rows.get(c_expr)
                )
                self._recompute_row_formatted_text(c_expr)
        self._custom_watch_exprs = valid_customs

        # 2. Populate top-level .elf / .map symbols with zero Tk widget allocations
        if source_vars:
            for var_name in sorted(source_vars.keys()):
                if var_name in self.var_rows:
                    continue
                addr = source_vars[var_name]
                meta = self._classify_dwarf_symbol(var_name, addr, var_types, dwarf_types)
                self.var_rows[var_name] = self._make_var_row_entry(
                    var_name, addr, meta, is_custom=False, prev_entry=old_rows.get(var_name)
                )
                self._recompute_row_formatted_text(var_name)

        if hasattr(self, "btn_read_all_once") and self.btn_read_all_once.winfo_exists():
            can_snap = self.is_halted_here and bool(self.var_rows) and not getattr(self.app, "session_detached", False)
            self.btn_read_all_once.configure(state="normal" if can_snap else "disabled")

        self.apply_filter()

    def _recompute_row_formatted_text(self, var_name: str):
        info = self.var_rows.get(var_name)
        if not info:
            return
        if info["raw"] is None:
            info["formatted"] = (
                f"[{info['type_tag']}]" if info.get("kind") == "aggregate" and info.get("type_tag") else "---"
            )
            return
        eff_fmt = self._effective_row_fmt(info)
        eff_bits = max(info.get("bits", 32), info.get("read_bits", 32))
        info["formatted"] = self.format_raw_value(info["raw"], eff_fmt, bits=eff_bits)

    def _format_listbox_var_line(self, var_name: str, info: dict) -> str:
        chk = "☑" if var_name in self.watched_vars else "☐"
        delta_ch = "Δ" if info.get("changed") else " "
        nm_disp = self._clip(var_name, 22)
        addr_disp = info["addr"]
        val_disp = self._clip(info.get("formatted", "---"), 21)
        eff_fmt = self._effective_row_fmt(info)
        tag = info["type_tag"] if (info.get("kind") == "aggregate" and info["raw"] is None) else eff_fmt
        return f" {chk} {nm_disp:<22} {addr_disp:<10} {delta_ch}{val_disp:<21} [{tag}]"

    def _update_watch_header_badges(self):
        total_n = len(self.var_rows)
        watched_n = sum(1 for vn in self.watched_vars if vn in self.var_rows)
        if hasattr(self, "watch_count_lbl") and self.watch_count_lbl.winfo_exists():
            if total_n == 0:
                self.watch_count_lbl.configure(text="Watch: 0 / 0", text_color="#78909C")
            elif watched_n == 0:
                self.watch_count_lbl.configure(text=f"Watch: 0 / {total_n} (Fast)", text_color="#4DD0E1")
            elif watched_n > 64:
                self.watch_count_lbl.configure(text=f"Watch: {watched_n} / {total_n}", text_color="#FFD740")
            else:
                self.watch_count_lbl.configure(text=f"Watch: {watched_n} / {total_n}", text_color="#69F0AE")

        if hasattr(self, "btn_select_all_vars") and self.btn_select_all_vars.winfo_exists():
            q = self.filter_var.get().strip().lower()
            if q:
                match_cnt = len(self._get_filter_matching_keys(ignore_view_tab=True))
                self.btn_select_all_vars.configure(text=f"☑ Filter ({match_cnt})")
            else:
                self.btn_select_all_vars.configure(text="☑ All Globals")

    def _get_filter_matching_keys(self, ignore_view_tab: bool = False) -> list:
        query = self.filter_var.get().strip().lower()
        only_watched_tab = (not ignore_view_tab) and (self.watch_view_mode.get() == "Watched")
        matched = []
        # Show custom expressions first, then globals in sorted order
        for var_name, info in self.var_rows.items():
            if only_watched_tab and var_name not in self.watched_vars:
                continue
            if query:
                hay = f"{var_name} {info['addr']} {info.get('type_tag', '')}".lower()
                if query not in hay:
                    continue
            matched.append(var_name)
        return matched

    def apply_filter(self):
        self._render_var_listbox()
        self._update_watch_header_badges()
        self._sync_selected_row_bar()

    def _render_var_listbox(self):
        if not hasattr(self, "var_listbox") or not self.var_listbox.winfo_exists():
            return
        prev_yview = self.var_listbox.yview()
        self.var_listbox.delete(0, "end")
        self._var_visible_keys.clear()

        if not self.var_rows:
            self.var_listbox.insert("end", "  Load .elf or .map (or + add 0x hex) to watch variables.")
            self.var_listbox.itemconfig(0, fg="#78909C")
            self._update_watch_header_badges()
            return

        keys = self._get_filter_matching_keys(ignore_view_tab=False)
        if not keys:
            if self.watch_view_mode.get() == "Watched":
                msg = "  (0 variables checked — switch to 'All', click '+ Tiles', or '+ add expr')"
            else:
                msg = "  (No variables match current filter)"
            self.var_listbox.insert("end", msg)
            self.var_listbox.itemconfig(0, fg="#78909C")
            self._update_watch_header_badges()
            return

        sel_idx_to_restore = None
        lines = []
        special_styles = []  # Only itemconfig rows differing from default (#78909C on #181E24)
        for idx, vn in enumerate(keys):
            info = self.var_rows[vn]
            self._var_visible_keys.append(vn)
            lines.append(self._format_listbox_var_line(vn, info))
            is_w = vn in self.watched_vars
            if info.get("changed"):
                special_styles.append((idx, "#FFD740", "#2B230E"))
            elif is_w:
                special_styles.append((idx, "#00E676" if info["raw"] is not None else "#80CBC4", "#181E24"))
            elif info["raw"] is not None:
                special_styles.append((idx, "#B0BEC5", "#181E24"))
            elif info.get("kind") == "aggregate":
                special_styles.append((idx, "#546E7A", "#181E24"))
            if vn == self._selected_var_key:
                sel_idx_to_restore = idx

        self.var_listbox.insert("end", *lines)
        for idx, fg, bg in special_styles:
            try:
                self.var_listbox.itemconfig(idx, fg=fg, bg=bg)
            except tk.TclError:
                pass

        if sel_idx_to_restore is not None:
            self.var_listbox.selection_set(sel_idx_to_restore)
            self.var_listbox.activate(sel_idx_to_restore)
        if prev_yview and prev_yview[0] > 0.0:
            try:
                self.var_listbox.yview_moveto(prev_yview[0])
            except tk.TclError:
                pass
        self._update_watch_header_badges()

    def _refresh_single_listbox_item(self, var_name: str):
        if var_name not in self._var_visible_keys or not self.var_listbox.winfo_exists():
            self._render_var_listbox()
            return
        idx = self._var_visible_keys.index(var_name)
        info = self.var_rows[var_name]
        was_sel = idx in self.var_listbox.curselection()
        line_s = self._format_listbox_var_line(var_name, info)
        is_w = var_name in self.watched_vars
        if info.get("changed"):
            fg, bg = "#FFD740", "#2B230E"
        elif is_w:
            fg, bg = ("#00E676" if info["raw"] is not None else "#80CBC4"), "#181E24"
        elif info["raw"] is not None:
            fg, bg = "#B0BEC5", "#181E24"
        elif info.get("kind") == "aggregate":
            fg, bg = "#546E7A", "#181E24"
        else:
            fg, bg = "#78909C", "#181E24"
        try:
            self.var_listbox.delete(idx)
            self.var_listbox.insert(idx, line_s)
            self.var_listbox.itemconfig(idx, fg=fg, bg=bg)
            if was_sel:
                self.var_listbox.selection_set(idx)
        except tk.TclError:
            pass
        self._update_watch_header_badges()

    # --- LISTBOX & BOTTOM ROW INSPECTOR INTERACTIONS ---
    def _on_var_listbox_click(self, event):
        if not self._var_visible_keys:
            return
        idx = self.var_listbox.nearest(event.y)
        if not (0 <= idx < len(self._var_visible_keys)):
            return
        vn = self._var_visible_keys[idx]
        self._selected_var_key = vn
        # Clicking in left checkbox gutter (x <= 32 px) toggles ☑ / ☐ directly
        if getattr(event, "x", 999) <= 32:
            self._toggle_watch_var(vn)
        else:
            self._sync_selected_row_bar()

    def _on_var_listbox_double_click(self, event):
        if not self._var_visible_keys:
            return
        idx = self.var_listbox.nearest(event.y)
        if 0 <= idx < len(self._var_visible_keys):
            vn = self._var_visible_keys[idx]
            self._selected_var_key = vn
            self._toggle_watch_var(vn)

    def _on_var_listbox_space(self, _event=None):
        if not self._var_visible_keys:
            return
        sel = self.var_listbox.curselection()
        idx = sel[0] if sel else -1
        if 0 <= idx < len(self._var_visible_keys):
            vn = self._var_visible_keys[idx]
            self._selected_var_key = vn
            self._toggle_watch_var(vn)
            return "break"
        return None

    def _sync_selected_row_bar(self):
        if not hasattr(self, "row_sel_lbl") or not self.row_sel_lbl.winfo_exists():
            return
        vn = self._selected_var_key
        info = self.var_rows.get(vn) if vn else None
        self._syncing_row_bar = True
        try:
            if not info:
                self.row_watch_chk_var.set(False)
                self.row_watch_chk.configure(state="disabled")
                self.row_fmt_combo.configure(state="disabled")
                self.btn_remove_custom.configure(state="disabled")
                self.row_sel_lbl.configure(
                    text="Click ☑ gutter (or double-click / Space) to watch; select row for format",
                    text_color="#78909C",
                )
                return

            self.row_watch_chk.configure(state="normal")
            self.row_watch_chk_var.set(vn in self.watched_vars)
            self.row_fmt_combo.configure(state="normal")
            self.row_fmt_var.set(info["fmt_var"].get())
            self.btn_remove_custom.configure(state="normal" if info.get("is_custom") else "disabled")
            tag_s = f" ({info['type_tag']})" if info.get("type_tag") else ""
            self.row_sel_lbl.configure(
                text=f"{self._clip(vn, 26)} @ {info['addr']}{tag_s}",
                text_color="#E0E6ED",
            )
        finally:
            self._syncing_row_bar = False

    def _on_row_bar_watch_toggled(self):
        if self._syncing_row_bar or not self._selected_var_key:
            return
        self.set_var_watched(self._selected_var_key, bool(self.row_watch_chk_var.get()))

    def _on_row_bar_fmt_changed(self, fmt_choice: str):
        if self._syncing_row_bar or not self._selected_var_key:
            return
        vn = self._selected_var_key
        info = self.var_rows.get(vn)
        if not info:
            return
        info["fmt_var"].set(fmt_choice)
        if not self.is_armed and not self.is_halted_here:
            self._validate_condition_ui()
        self.update_single_row_display(vn)

    def _remove_selected_custom_watch(self):
        vn = self._selected_var_key
        info = self.var_rows.get(vn) if vn else None
        if not info or not info.get("is_custom"):
            return
        self.watched_vars.discard(vn)
        self._var_fmt_overrides.pop(vn, None)
        if vn in self._custom_watch_exprs:
            self._custom_watch_exprs.remove(vn)
        self.var_rows.pop(vn, None)
        self._selected_var_key = None
        self.apply_filter()

    def _toggle_watch_var(self, var_name: str):
        self.set_var_watched(var_name, var_name not in self.watched_vars)

    def set_var_watched(self, var_name: str, watched: bool, read_if_halted: bool = True):
        if watched:
            self.watched_vars.add(var_name)
        else:
            self.watched_vars.discard(var_name)

        if self.watch_view_mode.get() == "Watched":
            self._render_var_listbox()
        else:
            self._refresh_single_listbox_item(var_name)
        self._sync_selected_row_bar()

        if (
            watched
            and read_if_halted
            and var_name in self.var_rows
            and self.is_halted_here
            and not getattr(self.app, "session_detached", False)
        ):
            self._read_specific_vars_while_halted([var_name], highlight_changes=False)

    # --- BULK WATCH SELECTION & CUSTOM EXPRESSION ACTIONS ---
    def _on_add_watch_committed(self, expr: str, info: dict, _trigger: str):
        clean = (expr or "").strip()
        if not clean:
            return
        if clean not in self.var_rows:
            if not info or not info.get("static_addr"):
                return
            if clean not in self._custom_watch_exprs:
                self._custom_watch_exprs.append(clean)
            self.populate_var_rows()

        self.watched_vars.add(clean)
        self._selected_var_key = clean
        self.add_watch_var.set("")
        if self.add_watch_ctrl is not None:
            self.add_watch_ctrl.hide_popup()
        self.apply_filter()

        if clean in self._var_visible_keys:
            try:
                idx = self._var_visible_keys.index(clean)
                self.var_listbox.selection_clear(0, "end")
                self.var_listbox.selection_set(idx)
                self.var_listbox.see(idx)
            except tk.TclError:
                pass

        if self.is_halted_here and not getattr(self.app, "session_detached", False):
            self._read_specific_vars_while_halted([clean], highlight_changes=False)

    def add_workspace_tile_vars(self):
        """Imports all static variables/expressions currently active on other dashboard tiles into ☑ Watchlist."""
        added = []
        for w in self.app.scrollable_frame.winfo_children():
            if w is self or isinstance(w, BreakpointWatchlistMixin) or not w.winfo_exists():
                continue
            cands = []
            if hasattr(w, "get_active_var_names"):
                cands = w.get_active_var_names()
            elif hasattr(w, "var_name"):
                v_s = w.var_name.get().strip()
                if v_s:
                    cands = [v_s]
            for cand in cands:
                if not cand:
                    continue
                if cand in self.var_rows:
                    if cand not in self.watched_vars:
                        self.watched_vars.add(cand)
                        added.append(cand)
                    continue
                ok, _reason, info = validate_symbol_input(
                    cand,
                    self.app,
                    mode="var_static",
                    allow_raw_hex=True,
                    allow_aggregate_base=False,
                )
                if ok and info and info.get("static_addr"):
                    if cand not in self._custom_watch_exprs:
                        self._custom_watch_exprs.append(cand)
                    self.watched_vars.add(cand)
                    added.append(cand)

        if added:
            self.populate_var_rows()
            self.app.log_msg(f"Breakpoint Watchlist: Added {len(added)} variable(s) from active workspace tiles.")
            if self.is_halted_here and not getattr(self.app, "session_detached", False):
                self._read_specific_vars_while_halted(added, highlight_changes=False)
        else:
            self.app.log_msg("Breakpoint Watchlist: No new static variables found on active workspace tiles.")

    def select_all_or_filtered_vars(self):
        """Selects all matching filtered variables (if filter active) or all eligible RAM scalar globals."""
        q = self.filter_var.get().strip()
        if q:
            candidates = self._eligible_bulk_var_names(self._get_filter_matching_keys(ignore_view_tab=True))
        else:
            candidates = self._eligible_bulk_var_names()

        if not candidates:
            self.app.log_msg("Breakpoint Watchlist: No eligible scalar RAM variables to select.")
            return

        newly_checked = [vn for vn in candidates if vn not in self.watched_vars]
        self.watched_vars.update(candidates)
        self.apply_filter()

        scope_lbl = f"filtered '{q}'" if q else "all scalar RAM globals"
        self.app.log_msg(f"Breakpoint Watchlist: Selected {len(candidates)} variable(s) ({scope_lbl}).")

        if newly_checked and self.is_halted_here and not getattr(self.app, "session_detached", False):
            self._read_specific_vars_while_halted(newly_checked, highlight_changes=False)

    def clear_watched_vars(self):
        self.watched_vars.clear()
        self.apply_filter()

    def read_whole_context_once(self):
        """One-shot coalesced read of all eligible scalar globals while halted without altering ☑ Watchlist."""
        if not self.is_halted_here or getattr(self.app, "session_detached", False):
            return
        all_eligible = self._eligible_bulk_var_names()
        if not all_eligible:
            return
        self._read_specific_vars_while_halted(all_eligible, highlight_changes=True, log_label="Whole-context snapshot")

    def _read_specific_vars_while_halted(
        self,
        var_names: list,
        highlight_changes: bool = False,
        log_label: str = None,
    ):
        if not var_names:
            return

        def _task():
            res = {}
            err_msg = None
            with self.app.jtag_lock:
                if not self.is_halted_here or getattr(self.app, "session_detached", False):
                    return
                try:
                    with self._open_ocd_session(timeout=10.0) as ocd:
                        res = self._read_vars_coalesced_locked(ocd, var_names)
                except Exception as e:
                    err_msg = str(e)

            if err_msg is not None:
                try:
                    self.app.after(0, lambda err=err_msg: self.app.log_msg(f"Halted Watch Read ERROR: {err}"))
                except Exception:
                    pass
                return

            def _apply():
                if not self.winfo_exists():
                    return
                for vn, raw_v in res.items():
                    info = self.var_rows.get(vn)
                    if not info:
                        continue
                    prev = info["raw"]
                    info["changed"] = bool(highlight_changes and prev is not None and prev != raw_v)
                    info["raw"] = raw_v
                    self._recompute_row_formatted_text(vn)
                self._render_var_listbox()
                self._sync_selected_row_bar()
                if log_label:
                    self.app.log_msg(f"{log_label}: Read {len(res)} scalar RAM variable(s) via coalesced bursts.")

            try:
                self.app.after(0, _apply)
            except Exception:
                pass

        threading.Thread(target=_task, daemon=True).start()

    # --- FORMATTERS & ON-DEMAND 64-BIT UPGRADE ---
    def apply_global_format(self, fmt_choice):
        self._var_fmt_overrides.clear()
        need_64_upgrade = []
        for var_name, info in self.var_rows.items():
            info["fmt_var"].set(fmt_choice)
            eff_fmt = self._effective_row_fmt(info)
            if (
                eff_fmt in ("uint64", "int64", "double")
                and info.get("read_bits", 32) < 64
                and info["raw"] is not None
                and self.is_halted_here
                and not getattr(self.app, "session_detached", False)
            ):
                need_64_upgrade.append(var_name)
            else:
                self._recompute_row_formatted_text(var_name)
        self._render_var_listbox()
        self._sync_selected_row_bar()
        if not self.is_armed and not self.is_halted_here:
            self._validate_condition_ui()
        if need_64_upgrade:
            self._upgrade_halted_rows_to_64(need_64_upgrade)

    def _upgrade_halted_rows_to_64(self, var_names: list):
        """On-demand 64-bit re-read when a .map-only row (initially 32-bit) is switched to uint64/int64/double while halted."""
        self._read_specific_vars_while_halted(var_names, highlight_changes=False)

    @staticmethod
    def format_raw_value(raw_uval, fmt, bits: int = 32):
        if raw_uval is None:
            return "---"
        raw_u64 = int(raw_uval) & 0xFFFFFFFFFFFFFFFF
        raw_u32 = raw_u64 & 0xFFFFFFFF
        if fmt == "Hex":
            if bits == 64:
                return f"0x{raw_u64:016X}"
            if bits == 16:
                return f"0x{(raw_u32 & 0xFFFF):04X}"
            if bits == 8:
                return f"0x{(raw_u32 & 0xFF):02X}"
            return f"0x{raw_u32:08X}"
        elif fmt == "uint64":
            return str(raw_u64)
        elif fmt == "int64":
            return str(raw_u64 - (1 << 64) if (raw_u64 & (1 << 63)) else raw_u64)
        elif fmt == "uint32":
            return str(raw_u32)
        elif fmt == "int32":
            val = raw_u32 - (1 << 32) if (raw_u32 & 0x80000000) else raw_u32
            return str(val)
        elif fmt == "uint16":
            return str(raw_u32 & 0xFFFF)
        elif fmt == "int16":
            v16 = raw_u32 & 0xFFFF
            return str(v16 - (1 << 16) if (v16 & 0x8000) else v16)
        elif fmt == "uint8":
            return str(raw_u32 & 0xFF)
        elif fmt == "int8":
            v8 = raw_u32 & 0xFF
            return str(v8 - (1 << 8) if (v8 & 0x80) else v8)
        elif fmt == "float":
            try:
                f_val = struct.unpack("<f", struct.pack("<I", raw_u32))[0]
                return f"{f_val:.6g}"
            except Exception:
                return "NaN"
        elif fmt == "double":
            try:
                d_val = struct.unpack("<d", struct.pack("<Q", raw_u64))[0]
                return f"{d_val:.10g}"
            except Exception:
                return "NaN"
        elif fmt == "bin":
            w = bits if bits in (8, 16, 32, 64) else 32
            masked = raw_u64 & ((1 << w) - 1)
            return f"0b{masked:0{w}b}"
        return f"0x{raw_u64:016X}" if bits == 64 else f"0x{raw_u32:08X}"

    def update_single_row_display(self, var_name, allow_halted_upgrade: bool = True):
        info = self.var_rows.get(var_name)
        if not info:
            return
        eff_fmt = self._effective_row_fmt(info)
        if (
            allow_halted_upgrade
            and eff_fmt in ("uint64", "int64", "double")
            and info.get("read_bits", 32) < 64
            and info["raw"] is not None
            and self.is_halted_here
            and not getattr(self.app, "session_detached", False)
        ):
            self._upgrade_halted_rows_to_64([var_name])
            return
        self._recompute_row_formatted_text(var_name)
        self._refresh_single_listbox_item(var_name)
        if var_name == self._selected_var_key:
            self._sync_selected_row_bar()

    # --- SHARED WATCHLIST LAYOUT STATE HELPERS ---
    def _get_watchlist_state(self) -> dict:
        return {
            "global_fmt": self.global_fmt.get(),
            "watch_view_mode": self.watch_view_mode.get(),
            "watched_vars": sorted(self.watched_vars),
            "custom_watch_exprs": list(self._custom_watch_exprs),
            "var_formats": dict(self._var_fmt_overrides),
            "cond_enabled": bool(self.cond_enabled.get()),
            "cond_expr": self.cond_expr.get(),
        }

    def _apply_watchlist_state(self, state: dict):
        fmt = state.get("global_fmt", "Auto")
        if fmt not in self.FORMATS:
            fmt = "Auto"
        self.global_fmt.set(fmt)

        vmode = state.get("watch_view_mode", "All")
        self.watch_view_mode.set(vmode if vmode in ("All", "Watched") else "All")

        self.watched_vars = set(state.get("watched_vars") or [])
        self._custom_watch_exprs = list(state.get("custom_watch_exprs") or [])
        raw_fmts = state.get("var_formats") or {}
        self._var_fmt_overrides = {
            str(k): str(v) for k, v in raw_fmts.items() if str(v) in self.FORMATS
        }
        self._suppress_cond_trace = True
        try:
            saved_cexpr = str(state.get("cond_expr") or "")
            self.cond_expr.set(saved_cexpr)
            self.cond_enabled.set(bool(state.get("cond_enabled", False) and saved_cexpr.strip()))
        finally:
            self._suppress_cond_trace = False
        self.populate_selector_rows()
        self.populate_var_rows()
        self._validate_condition_ui()
