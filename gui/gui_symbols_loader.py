# gui_symbols_loader.py
import os
import threading
from tkinter import filedialog, messagebox

from core.elf_dwarf import parse_elf_file
from core.ocd_backend import (
    DEFAULT_SOFTCONSOLE_GCC_BIN,
    MAX_FLAT_BIN_SPAN_BYTES,
    get_effective_target_hart,
    get_requested_target_hart,
    inspect_elf_binary_layout,
    load_elf_to_target,
    parse_lst_file_detailed,
    parse_map_file,
    resolve_riscv_objcopy,
    set_active_elf_info,
    set_active_lst_meta,
)
from core.ocd_logger import debug_logger
from widgets.widgets_breakpoints import BaseBreakpointWidget, BreakOnFuncWidget

debug_logger.register_module("gui_symbols", __file__)


class SymbolsLoaderMixin:
    """Firmware symbol (.elf/.map/.lst) management, objcopy resolution, and target RAM loading."""

    def notify_symbol_files_updated(self):
        for widget in self.scrollable_frame.winfo_children():
            if hasattr(widget, "on_symbol_files_updated"):
                widget.on_symbol_files_updated()

    # --- OPTIONAL ELF64 -> FLAT .BIN OBJCOPY CONTROLS ---
    def get_objcopy_input_path(self) -> str:
        if hasattr(self, "ent_objcopy_path") and self.ent_objcopy_path.winfo_exists():
            return self.ent_objcopy_path.get().strip()
        return ""

    def set_objcopy_input_path(self, text: str):
        if not hasattr(self, "ent_objcopy_path") or not self.ent_objcopy_path.winfo_exists():
            return
        prev_state = self.ent_objcopy_path.cget("state")
        if prev_state == "disabled":
            self.ent_objcopy_path.configure(state="normal")
        self.ent_objcopy_path.delete(0, "end")
        if text:
            self.ent_objcopy_path.insert(0, text)
        else:
            if self.focus_get() is not getattr(self.ent_objcopy_path, "_entry", None):
                try:
                    self.ent_objcopy_path._activate_placeholder()
                except Exception:
                    pass
        if prev_state == "disabled":
            self.ent_objcopy_path.configure(state="disabled")
        if hasattr(self, "_schedule_save_session_config"):
            self._schedule_save_session_config()

    def _refresh_objcopy_status(self, auto_fill: bool = False, log_result: bool = False) -> str:
        user_val = self.get_objcopy_input_path()
        exe_found, src_lbl, err = resolve_riscv_objcopy(
            user_path=user_val,
            ocd_exe_path=self.ocd_exe_path.get().strip(),
        )
        self._resolved_objcopy_exe = exe_found or ""
        if exe_found:
            if auto_fill and not user_val:
                self.set_objcopy_input_path(exe_found)
            short_nm = os.path.basename(exe_found)
            self.objcopy_status_lbl.configure(
                text=f" ✔ {short_nm} ",
                fg_color="#123B34",
                text_color="#69F0AE",
            )
            self._objcopy_badge_tip.text = f"Resolved objcopy ({src_lbl}):\n{exe_found}"
            if log_result:
                self.log_msg(f"[ELF64 Loader] Using objcopy ({src_lbl}): {exe_found}")
        else:
            self.objcopy_status_lbl.configure(
                text=" ⚠ Objcopy Missing ",
                fg_color="#4E3810",
                text_color="#FFD740",
            )
            self._objcopy_badge_tip.text = err or "Objcopy executable not found."
            if log_result:
                self.log_msg(f"[ELF64 Loader] {err}")
        return self._resolved_objcopy_exe

    def auto_detect_objcopy(self):
        self.set_objcopy_input_path("")
        self._refresh_objcopy_status(auto_fill=True, log_result=True)

    def browse_objcopy(self):
        init_dir = ""
        cur_in = self.get_objcopy_input_path()
        if cur_in:
            cand = os.path.dirname(cur_in) if os.path.isfile(cur_in) else cur_in
            if os.path.isdir(cand):
                init_dir = cand
        if not init_dir and os.path.isdir(DEFAULT_SOFTCONSOLE_GCC_BIN):
            init_dir = DEFAULT_SOFTCONSOLE_GCC_BIN
        if not init_dir:
            ocd_p = self.ocd_exe_path.get().strip()
            if ocd_p and os.path.exists(ocd_p):
                sc_cand = os.path.normpath(
                    os.path.join(os.path.dirname(ocd_p), "..", "..", "riscv-unknown-elf-gcc", "bin")
                )
                if os.path.isdir(sc_cand):
                    init_dir = sc_cand

        fp = filedialog.askopenfilename(
            title="Select RISC-V GNU objcopy Executable",
            initialdir=init_dir or None,
            filetypes=[
                ("RISC-V objcopy", "*objcopy*.exe" if os.name == "nt" else "*objcopy*"),
                ("Executables", "*.exe"),
                ("All Files", "*.*"),
            ],
        )
        if fp:
            self.set_objcopy_input_path(os.path.normpath(fp))
            self._refresh_objcopy_status(auto_fill=False, log_result=True)

    def _on_toggle_elf64_loader(self):
        if self.elf64_loader_enabled.get():
            if not self._elf64_warned_once:
                ok = messagebox.askokcancel(
                    "Enable 64-Bit ELF Flat-Binary Loader (Optional)",
                    "SoftConsole's OpenOCD 'load_image' command rejects 64-bit ELF (ELF64 / RV64) files directly.\n\n"
                    "When 'ELF64 (.bin)' is enabled, the debugger converts ELF64 images via RISC-V GNU objcopy "
                    "('objcopy -O binary') and downloads the flat binary to your lowest PT_LOAD physical address "
                    "(e.g. PolarFire SoC LIM @ 0x08000000).\n\n"
                    "PLEASE NOTE THESE LIMITATIONS:\n"
                    "1. Contiguous RAM Layout & (NOLOAD): Loadable code/data should reside in a contiguous RAM region. "
                    "Mark uncached/fabric scratch sections as (NOLOAD) in your linker script so objcopy does not pad large gaps.\n"
                    "2. Startup (.bss) & Boot Hart: '.bss' relies on your firmware '_start' code to zero it at boot. "
                    "On PolarFire SoC, select your boot hart (typically 'mpfs.hart0_e51') in TARGET HART before loading.\n"
                    "3. Volatile RAM Only: Intended for RAM debugging (LIM / LSRAM / initialized DDR), not eNVM or flash.\n\n"
                    "Enable optional 64-bit ELF flat-binary loading?",
                )
                if not ok:
                    self.elf64_loader_enabled.set(False)
                    return
                self._elf64_warned_once = True

            self.elf64_bar.grid()
            found = self._refresh_objcopy_status(
                auto_fill=not bool(self.get_objcopy_input_path()),
                log_result=False,
            )
            if found:
                self.log_msg(f"[ELF64 Loader] Enabled optional 64-bit flat-binary loader -> {found}")
            else:
                self.log_msg(
                    "[ELF64 Loader] Enabled optional 64-bit flat-binary loader — please browse or paste your "
                    f"SoftConsole toolchain bin path (e.g. {DEFAULT_SOFTCONSOLE_GCC_BIN})."
                )
        else:
            self.elf64_bar.grid_remove()
            self.log_msg(
                "[ELF64 Loader] Disabled optional 64-bit flat-binary loader (native ELF32 load_image mode)."
            )

    # --- SYMBOL MERGING & BUILD-MISMATCH CHECKS ---
    def _register_and_merge_symbol_source(self, kind: str, src_data: dict):
        """
        Cross-checks modification timestamps and shared symbol addresses across loaded
        .elf / .map / .lst files, warns on build mismatches, and merges with priority ELF > MAP/LST.
        """
        new_fp = src_data["filepath"]
        new_fname = os.path.basename(new_fp)
        new_mtime = src_data["mtime"]
        new_syms = src_data.get("symbol_table") or {}

        # 1. Detect address conflicts or stale timestamps against already-loaded files
        conflicts = []
        stale_files = []
        for other_k, other in list(self._symbol_sources.items()):
            if other_k == kind:
                continue
            other_fname = os.path.basename(other["filepath"])
            dt_min = abs(new_mtime - other["mtime"]) / 60.0
            if dt_min > 5.0:
                stale_files.append((other_k, other_fname, dt_min))

            other_syms = other.get("symbol_table") or {}
            if new_syms and other_syms:
                shared = set(new_syms.keys()) & set(other_syms.keys())
                for s in sorted(shared):
                    if new_syms[s] != other_syms[s]:
                        conflicts.append((other_k, other_fname, s, other_syms[s], new_syms[s]))
                        break

        if conflicts:
            _, ofname, sym_ex, old_a, new_a = conflicts[0]
            drop_old = messagebox.askyesno(
                "Firmware Build Mismatch Detected",
                f"'{new_fname}' does not match previously loaded '{ofname}'!\n\n"
                f"Example conflict on '{sym_ex}':\n"
                f"  • {ofname}: {old_a}\n"
                f"  • {new_fname}: {new_a}\n\n"
                "Discard older symbol files and keep only the newly loaded file (Recommended)?",
            )
            if drop_old:
                self._symbol_sources.clear()
                self.log_msg(f"[Symbols] Cleared mismatched symbol files in favor of '{new_fname}'.")
        elif stale_files:
            for _, ofname, dt_min in stale_files:
                self.log_msg(
                    f"[Symbol Sync Warning] '{new_fname}' and '{ofname}' timestamps differ by "
                    f"{dt_min:.0f} min — verify both belong to the same firmware build."
                )

        self._symbol_sources[kind] = src_data
        self._rebuild_merged_symbol_tables()

    def _rebuild_merged_symbol_tables(self):
        elf_src = self._symbol_sources.get("elf")
        map_src = self._symbol_sources.get("map")
        lst_src = self._symbol_sources.get("lst")

        sym_all, sym_vars, sym_funcs = {}, {}, {}
        if map_src:
            sym_all.update(map_src["symbol_table"])
            sym_vars.update(map_src["var_symbols"])
            sym_funcs.update(map_src["func_symbols"])
        if elf_src:
            # .elf .symtab takes priority over .map on shared names
            sym_all.update(elf_src["symbol_table"])
            sym_vars.update(elf_src["var_symbols"])
            sym_funcs.update(elf_src["func_symbols"])

        lst_tbl = {}
        addr_to_line = {}
        merged_meta = {
            "addr_to_line": {},
            "addr_to_asm": {},
            "addr_to_func": {},
            "func_entries": {},
            "line_to_src": {},
            "sorted_addrs": [],
        }

        if lst_src:
            lst_tbl.update(lst_src["lst_table"])
            addr_to_line.update(lst_src["addr_to_line"])
            lmeta = lst_src["lst_meta"]
            merged_meta["addr_to_asm"].update(lmeta.get("addr_to_asm", {}))
            merged_meta["addr_to_func"].update(lmeta.get("addr_to_func", {}))
            merged_meta["func_entries"].update(lmeta.get("func_entries", {}))
            merged_meta["line_to_src"].update(lmeta.get("line_to_src", {}))

        if elf_src and elf_src.get("has_dwarf_lines"):
            # .elf DWARF .debug_line takes priority for accurate C line -> PC mapping
            lst_tbl.update(elf_src["lst_table"])
            addr_to_line.update(elf_src["addr_to_line"])
            emeta = elf_src["lst_meta"]
            merged_meta["addr_to_func"].update(emeta.get("addr_to_func", {}))
            merged_meta["func_entries"].update(emeta.get("func_entries", {}))
            for k, v in emeta.get("line_to_src", {}).items():
                merged_meta["line_to_src"].setdefault(k, v)

        all_addrs = set(addr_to_line.keys()) | set(merged_meta["addr_to_asm"].keys())
        merged_meta["addr_to_line"] = addr_to_line
        merged_meta["sorted_addrs"] = sorted(all_addrs)

        self.symbol_table = sym_all
        self.var_symbols = sym_vars
        self.func_symbols = sym_funcs
        self.lst_table = lst_tbl
        self.lst_addr_to_line = addr_to_line
        self.lst_addr_to_insn = dict(merged_meta["addr_to_asm"])
        self.elf_info = elf_src or {}

        set_active_elf_info(self.elf_info)
        set_active_lst_meta(merged_meta)
        self._refresh_symbol_bar_labels()
        self.notify_symbol_files_updated()

    def _refresh_symbol_bar_labels(self):
        elf_src = self._symbol_sources.get("elf")
        map_src = self._symbol_sources.get("map")
        lst_src = self._symbol_sources.get("lst")

        def _short(fp):
            fn = os.path.basename(fp)
            return (fn[:13] + "…") if len(fn) > 14 else fn

        if elf_src:
            fn = os.path.basename(elf_src["filepath"])
            nv = len(elf_src["var_symbols"])
            nf = len(elf_src["func_symbols"])
            nl = len(elf_src["lst_table"])
            ns = elf_src.get("struct_count", 0)
            bits_tag = "ELF64" if elf_src.get("is_elf64") else "ELF32"
            self.elf_label.configure(text=f"{_short(fn)} ({nv}v/{nl}L)", text_color="#00E676")
            self._elf_tip.text = (
                f"{fn} [{bits_tag}] — {nv} vars, {nf} funcs, {nl} DWARF lines, {ns} struct/union types"
            )
        else:
            self.elf_label.configure(text="Opt .elf", text_color="gray")
            self._elf_tip.text = "Optional .elf not loaded"

        if map_src:
            fn = os.path.basename(map_src["filepath"])
            nv = len(map_src["var_symbols"])
            nf = len(map_src["func_symbols"])
            self.map_label.configure(text=f"{_short(fn)} ({nv}v/{nf}f)", text_color="#4CAF50")
            self._map_tip.text = f"{fn} — {nv} RAM vars, {nf} functions"
        elif elf_src:
            self.map_label.configure(text="(via .elf)", text_color="#4DD0E1")
            self._map_tip.text = "Variables & functions are already provided by the loaded .elf file"
        else:
            self.map_label.configure(text="No .map", text_color="gray")
            self._map_tip.text = "No .map file loaded"

        if lst_src:
            fn = os.path.basename(lst_src["filepath"])
            nl = len(lst_src["lst_table"])
            self.lst_label.configure(text=f"{_short(fn)} ({nl}L)", text_color="#4CAF50")
            self._lst_tip.text = f"{fn} — {nl} source lines + objdump assembly text"
        elif elf_src and elf_src.get("has_dwarf_lines"):
            self.lst_label.configure(text="(lines via .elf)", text_color="#4DD0E1")
            self._lst_tip.text = "Source lines are already provided by DWARF .debug_line in the loaded .elf"
        else:
            self.lst_label.configure(text="Opt .lst", text_color="gray")
            self._lst_tip.text = "Optional .lst file not loaded"

        self._update_target_mode_ui()

    def clear_symbol_files(self):
        if not self._symbol_sources:
            return
        self._symbol_sources.clear()
        self._rebuild_merged_symbol_tables()
        self.log_msg("Cleared all loaded symbol files (.elf / .map / .lst).")

    def load_elf_file(self):
        filepath = filedialog.askopenfilename(
            title="Select Firmware .elf File",
            filetypes=[("ELF Binaries", "*.elf *.axf *.out"), ("All Files", "*.*")],
        )
        if not filepath:
            return
        self.load_elf_from_path(filepath, quiet_elf64_tip=False)

    def load_elf_from_path(self, filepath: str, quiet_elf64_tip: bool = False) -> bool:
        if not filepath or not os.path.isfile(filepath):
            self.log_msg(f"ERROR reading .elf file: File not found: {filepath}")
            return False
        try:
            info = parse_elf_file(filepath)
            layout = inspect_elf_binary_layout(filepath)
            info["elf_layout"] = layout
            info["is_elf64"] = bool(layout.get("is_64"))
            info["mtime"] = os.path.getmtime(filepath)
            self._register_and_merge_symbol_source("elf", info)

            fname = os.path.basename(filepath)
            arch_tag = "ELF64 / 64-bit" if info["is_elf64"] else "ELF32 / 32-bit"
            nv = len(info["var_symbols"])
            nf = len(info["func_symbols"])
            nl = len(info["lst_table"])
            ns = info.get("struct_count", 0)
            if info["has_dwarf_types"] or info["has_dwarf_lines"]:
                self.log_msg(
                    f"Loaded .elf ({fname}) [{arch_tag}]: {nv} vars, {nf} functions, {nl} DWARF C lines, "
                    f"and {ns} struct/union types (.map and .lst are now optional)."
                )
            else:
                self.log_msg(
                    f"Loaded .elf ({fname}) [{arch_tag}]: {nv} vars and {nf} functions from .symtab "
                    "(no DWARF debug info found — compile with '-g' for source lines & struct/pointer fields)."
                )

            if info["is_elf64"] and layout.get("ok"):
                n_ld = len(layout.get("non_empty_loads") or [])
                base_lma = layout.get("base_lma", 0)
                end_lma = layout.get("end_lma", 0)
                pay_kb = layout.get("payload_bytes", 0) / 1024.0
                span_kb = layout.get("flat_span_bytes", 0) / 1024.0
                entry_pc = layout.get("entry_pc", 0)
                self.log_msg(
                    f"[ELF64 Info] Entry PC = 0x{entry_pc:08X} | Base LMA = 0x{base_lma:08X}..0x{end_lma:08X} | "
                    f"{n_ld} loadable PT_LOAD segment(s) | Payload = {pay_kb:.1f} KB (flat .bin span = {span_kb:.1f} KB)."
                )
                if layout.get("flat_span_bytes", 0) > MAX_FLAT_BIN_SPAN_BYTES:
                    self.log_msg(
                        f"[ELF64 Warning] Loadable segments span {span_kb / 1024.0:.1f} MB (> 32 MB flat-binary limit). "
                        "Ensure uncached/fabric RAM sections use (NOLOAD) in your linker script."
                    )
                elif not self.elf64_loader_enabled.get() and not quiet_elf64_tip:
                    self.log_msg(
                        "[ELF64 Tip] Symbols & DWARF work immediately in Attach mode. "
                        "To download this 64-bit ELF into target RAM, toggle 'ELF64 (.bin)' ON in OPENOCD."
                    )
            return True
        except Exception as e:
            self.log_msg(f"ERROR reading .elf file: {e}")
            return False

    def load_map_file(self):
        filepath = filedialog.askopenfilename(
            title="Select .map File", filetypes=[("Map Files", "*.map"), ("All Files", "*.*")]
        )
        if not filepath:
            return
        try:
            sym_all, sym_vars, sym_funcs = parse_map_file(filepath)
            src = {
                "filepath": filepath,
                "mtime": os.path.getmtime(filepath),
                "symbol_table": sym_all,
                "var_symbols": sym_vars,
                "func_symbols": sym_funcs,
            }
            self._register_and_merge_symbol_source("map", src)
            fname = os.path.basename(filepath)
            self.log_msg(
                f"Loaded .map ({fname}): {len(sym_vars)} RAM variables and {len(sym_funcs)} functions ready."
            )
        except Exception as e:
            self.log_msg(f"ERROR reading map file: {e}")

    def load_lst_file(self):
        filepath = filedialog.askopenfilename(
            title="Select .lst File",
            filetypes=[("Disassembly Listing", "*.lst *.txt"), ("All Files", "*.*")],
        )
        if not filepath:
            return
        try:
            lst_tbl, addr_map, lmeta = parse_lst_file_detailed(filepath)
            fn_syms = {fn: f"0x{addr:08X}" for fn, addr in lmeta.get("func_entries", {}).items()}
            src = {
                "filepath": filepath,
                "mtime": os.path.getmtime(filepath),
                "symbol_table": fn_syms,
                "lst_table": lst_tbl,
                "addr_to_line": addr_map,
                "lst_meta": lmeta,
            }
            self._register_and_merge_symbol_source("lst", src)
            fname = os.path.basename(filepath)
            self.log_msg(
                f"Loaded optional .lst ({fname}): {len(lst_tbl)} C lines and "
                f"{len(lmeta.get('addr_to_asm', {}))} assembly instructions ready."
            )
        except Exception as e:
            self.log_msg(f"ERROR reading .lst file: {e}")

    # --- TARGET MODE GATING & ELF32 / ELF64 TARGET DOWNLOAD ---
    def _has_loadable_elf(self) -> bool:
        elf_src = self._symbol_sources.get("elf")
        return bool(elf_src and elf_src.get("is_loadable"))

    def _update_target_mode_ui(self):
        """Greys out 'Load .elf ...' dropdown rows and the Load button whenever no executable .elf is loaded."""
        if not hasattr(self, "target_mode_menu"):
            return

        has_elf = self._has_loadable_elf()
        is_detached = getattr(self, "session_detached", False)

        # Snap back to safe 'Attach (Running)' immediately if .elf was cleared or is not an executable image
        if not has_elf and self.target_mode_var.get() != self.TARGET_MODES[0]:
            self.target_mode_var.set(self.TARGET_MODES[0])

        # Grey out indices 1..3 directly inside CustomTkinter's underlying tk.Menu popup
        dd_menu = getattr(self.target_mode_menu, "_dropdown_menu", None)
        if dd_menu is not None:
            item_state = "normal" if (has_elf and not is_detached and not self._elf_load_busy) else "disabled"
            for idx in range(1, len(self.TARGET_MODES)):
                try:
                    dd_menu.entryconfigure(idx, state=item_state)
                except Exception:
                    pass

        ctrl_state = "disabled" if (is_detached or self._elf_load_busy) else "normal"
        self.target_mode_menu.configure(state=ctrl_state)
        if hasattr(self, "sw_elf64_loader"):
            self.sw_elf64_loader.configure(state=ctrl_state)
        if hasattr(self, "ent_objcopy_path"):
            self.ent_objcopy_path.configure(state=ctrl_state)
        if hasattr(self, "btn_auto_objcopy"):
            self.btn_auto_objcopy.configure(state=ctrl_state)
        if hasattr(self, "btn_browse_objcopy"):
            self.btn_browse_objcopy.configure(state=ctrl_state)

        is_load_mode = has_elf and (self.target_mode_var.get() != self.TARGET_MODES[0])
        if is_load_mode and not is_detached and not self._elf_load_busy:
            self.btn_load_target.configure(state="normal", text="Load", fg_color="#E65100")
            self.target_mode_menu.configure(fg_color="#4E342E", button_color="#6D4C41")
        else:
            lbl = "Loading..." if self._elf_load_busy else "Load"
            self.btn_load_target.configure(state="disabled", text=lbl, fg_color="#3A3A3A")
            self.target_mode_menu.configure(fg_color="#263238", button_color="#37474F")

    def _on_target_mode_changed(self, choice: str):
        if choice != self.TARGET_MODES[0] and not self._has_loadable_elf():
            self.target_mode_var.set(self.TARGET_MODES[0])
            self._update_target_mode_ui()
            self.log_msg("Tip: Load an executable .elf file in SYMBOLS first to enable target ELF loading.")
            return

        self._update_target_mode_ui()
        if choice == self.TARGET_MODES[0]:
            self.log_msg("Target Mode: Attach (Running) — passive live attach active (no code loading or resets).")
        else:
            elf_src = self._symbol_sources["elf"]
            elf_fn = os.path.basename(elf_src["filepath"])
            is_64 = bool(elf_src.get("is_elf64"))
            extra_note = (
                " (ELF64 detected — ensure 'ELF64 (.bin)' is ON before loading.)"
                if (is_64 and not self.elf64_loader_enabled.get())
                else ""
            )
            prof_tag = ""
            if choice == "Load .elf (Launch Config)":
                ln = (getattr(self, "launch_profile", None) or {}).get("launch_name")
                prof_tag = f" [Profile: {ln}.launch]" if ln else " [Profile: ⚙ .launch]"
            self.log_msg(
                f"Target Mode: '{choice}'{prof_tag} selected for {elf_fn}.{extra_note} "
                "Click 'Load' (if OpenOCD is running) or 'Start OpenOCD' to download & start."
            )

    def _sync_breakpoint_inspector_widget(
        self, halt_sym: str, halt_addr: str, bp_armed: bool, is_halted: bool = True
    ):
        """Attaches or updates a BreakOnFuncWidget to reflect a startup/restart halt or armed trigger."""
        bp_w = next(
            (
                w
                for w in self.scrollable_frame.winfo_children()
                if isinstance(w, BreakOnFuncWidget) and w.winfo_exists()
            ),
            None,
        )
        if bp_w is None:
            bp_w = (
                self._spawn_widget(BreakOnFuncWidget)
                if hasattr(self, "_spawn_widget")
                else BreakOnFuncWidget(self.scrollable_frame, self)
            )

        bp_w.is_armed = bp_armed
        bp_w.is_halted_here = is_halted
        self.target_halted_at_bp = is_halted
        bp_w.func_name.set(halt_sym)
        bp_w.addr_preview.configure(text=f"-> {halt_addr}")
        bp_w.active_bp_addr = halt_addr
        bp_w.set_cmd = f"bp {halt_addr} 2 hw" if bp_armed else ""
        bp_w.clear_cmd = f"rbp {halt_addr}"
        bp_w.bp_desc = f"Func: {halt_sym} @ {halt_addr}"
        if bp_armed:
            bp_w.arm_btn.configure(state="normal", text="Disarm", fg_color="#C62828", hover_color="#b71c1c")
        else:
            bp_w.arm_btn.configure(state="normal", text="Arm Breakpoint", fg_color="#00838F", hover_color="#006064")
        if hasattr(bp_w, "_refresh_selector_highlights"):
            bp_w._refresh_selector_highlights()

        if is_halted:
            bp_w.on_breakpoint_hit()
        elif bp_armed:
            bp_w._set_halt_action_buttons(False)
            bp_w.status_lbl.configure(text=f"Armed ({bp_w.bp_desc})", text_color="#FFD740")
            bp_w._set_banner_idle(armed=True)
            bp_w._schedule_halt_poll(200)

    def execute_elf_target_load(self, from_start_ocd: bool = False):
        """Downloads the loaded .elf image to target memory and starts execution according to the selected mode."""
        mode_label = self.target_mode_var.get()
        if mode_label == self.TARGET_MODES[0]:
            return

        if getattr(self, "session_detached", False):
            self.log_msg("Target ELF Load blocked: Session is detached. Click 'Resume Session' first.")
            return

        if self._elf_load_busy:
            return

        elf_src = self._symbol_sources.get("elf")
        if not elf_src or not elf_src.get("is_loadable"):
            self._update_target_mode_ui()
            self.log_msg("Target ELF Load blocked: Load a valid executable .elf file first.")
            return

        # Auto-refresh symbols, DWARF lines, and ELF64 layout if the .elf on disk was recompiled
        fp = elf_src["filepath"]
        if os.path.isfile(fp):
            cur_mtime = os.path.getmtime(fp)
            if abs(cur_mtime - elf_src.get("mtime", 0.0)) > 0.01:
                try:
                    fresh = parse_elf_file(fp)
                    fresh["elf_layout"] = inspect_elf_binary_layout(fp)
                    fresh["is_elf64"] = bool(fresh["elf_layout"].get("is_64"))
                    fresh["mtime"] = cur_mtime
                    self._symbol_sources["elf"] = fresh
                    self._rebuild_merged_symbol_tables()
                    elf_src = fresh
                    self.log_msg(
                        f"[ELF Reload] Detected newer build on disk for '{os.path.basename(fp)}' — "
                        "refreshed symbols, DWARF lines, and segments."
                    )
                except Exception as e:
                    self.log_msg(f"ERROR refreshing recompiled .elf: {e}")
                    return

        layout = elf_src.get("elf_layout")
        if not layout or not layout.get("ok"):
            layout = inspect_elf_binary_layout(fp)
            elf_src["elf_layout"] = layout
            elf_src["is_elf64"] = bool(layout.get("is_64"))

        if not layout.get("ok"):
            self.log_msg(f"Target ELF Load ERROR: {layout.get('error', 'Could not read ELF header.')}")
            return

        fname = os.path.basename(fp)
        is_elf64 = bool(layout.get("is_64"))

        # Guard 1: ELF64 requires explicit opt-in via 'ELF64 (.bin)' switch
        if is_elf64 and not self.elf64_loader_enabled.get():
            self.log_msg(
                f"[ELF64 Load Blocked] '{fname}' is a 64-bit ELF (ELF64). SoftConsole's OpenOCD 'load_image' "
                "only supports 32-bit ELF32 directly — toggle 'ELF64 (.bin)' ON in OPENOCD first."
            )
            messagebox.showwarning(
                "64-Bit ELF Detected — Enable Optional 'ELF64 (.bin)' Loader",
                f"'{fname}' is compiled as a 64-bit RISC-V executable (ELF64 / RV64).\n\n"
                "SoftConsole's OpenOCD 'load_image' rejects 64-bit ELF files with:\n"
                "  'invalid ELF file, only 32bits files are supported'\n\n"
                "To load this image into target RAM:\n"
                "1. Toggle 'ELF64 (.bin)' ON in the OPENOCD -> OCD ARGS row.\n"
                "2. Verify the RISC-V objcopy path (auto-detected from SoftConsole).\n"
                "3. Click 'Load' again.",
            )
            if from_start_ocd:
                self.target_mode_var.set(self.TARGET_MODES[0])
                self._update_target_mode_ui()
            return

        # Guard 2: Pre-verify objcopy & segment span before prompting or halting the CPU
        objcopy_exe = ""
        if is_elf64:
            objcopy_exe = self._refresh_objcopy_status(auto_fill=False, log_result=False)
            if not objcopy_exe:
                self.elf64_bar.grid()
                _, _, obj_err = resolve_riscv_objcopy(
                    user_path=self.get_objcopy_input_path(),
                    ocd_exe_path=self.ocd_exe_path.get().strip(),
                )
                self.log_msg(f"[ELF64 Load ERROR] {obj_err}")
                messagebox.showerror("RISC-V Objcopy Not Found", obj_err)
                if from_start_ocd:
                    self.target_mode_var.set(self.TARGET_MODES[0])
                    self._update_target_mode_ui()
                return

            if layout.get("flat_span_bytes", 0) > MAX_FLAT_BIN_SPAN_BYTES:
                span_mb = layout["flat_span_bytes"] / (1024.0 * 1024.0)
                msg = (
                    f"'{fname}' loadable PT_LOAD segments span {span_mb:.1f} MB "
                    f"(0x{layout['base_lma']:08X}..0x{layout['end_lma']:08X}), exceeding the 32 MB flat-binary cap.\n\n"
                    "Mark non-loadable / uncached fabric sections as (NOLOAD) in your linker script."
                )
                self.log_msg(f"[ELF64 Load Blocked] {msg.splitlines()[0]}")
                messagebox.showerror("Sparse Multi-Region ELF64 Layout", msg)
                return

        prof = dict(getattr(self, "launch_profile", None) or {})
        init_s = f"reset {prof.get('first_reset_type', 'init')}" if prof.get("do_first_reset", True) else "Soft Halt"
        pc_s = (
            f"set PC={prof.get('pc_register_hex') or prof.get('pc_symbol') or '_start'} on ALL harts"
            if prof.get("pc_mode") == "all_harts_start"
            else (
                f"set PC={prof.get('pc_register_hex') or prof.get('pc_symbol') or '_start'} on active hart"
                if (prof.get("pc_mode") == "active_hart_start" or prof.get("set_pc_register"))
                else "keep PC"
            )
        )
        bp_s = f" -> hw bp @ {prof.get('stop_at')}" if (prof.get("set_stop_at") and prof.get("stop_at")) else ""
        cont_s = " -> resume" if prof.get("do_continue", True) else " -> stay HALTED"
        launch_desc = f"{init_s} -> load_image -> {pc_s}{bp_s}{cont_s}"

        mode_map = {
            "Load .elf & Run (Soft)": (
                "soft_run",
                "Soft Halt -> load_image -> verify entry -> set PC -> resume (no fabric reset)",
            ),
            "Load .elf & Run (Reset)": (
                "reset_run",
                "Cold Reset ('reset init') -> load_image -> verify entry -> set PC -> resume",
            ),
            "Load .elf & Break @ main": (
                "break_main",
                "Soft Halt -> load_image -> run _start init -> halt at main() / e51()",
            ),
            "Load .elf (Launch Config)": (
                "launch_profile",
                launch_desc,
            ),
        }
        backend_mode, strategy_desc = mode_map.get(mode_label, ("soft_run", mode_label))

        entry_pc = int(elf_src.get("entry_pc", layout.get("entry_pc", 0)))
        entry_hex = f"0x{entry_pc:08X}"
        base_lma = int(layout.get("base_lma", entry_pc))
        end_lma = int(layout.get("end_lma", entry_pc))
        n_segs = len(layout.get("non_empty_loads") or elf_src.get("load_segments") or [])
        pay_kb = layout.get("payload_bytes", elf_src.get("total_load_bytes", 0)) / 1024.0
        span_kb = layout.get("flat_span_bytes", elf_src.get("total_load_bytes", 0)) / 1024.0
        gap_b = int(layout.get("gap_bytes", 0))

        req_hart = get_requested_target_hart()
        eff_hart = (
            get_effective_target_hart()
            or (self._last_hart_evt or {}).get("active_hart")
            or ("Auto (OCD Current)" if req_hart == "auto" else req_hart)
        )

        # Warn if PolarFire SoC 'Auto' is still on OpenOCD's default hart4_u54_4 instead of hart0_e51
        # (unless Launch Config sets PC across ALL harts, which updates hart0_e51..hart4_u54_4 together!)
        all_harts_launch = (backend_mode == "launch_profile" and prof.get("pc_mode") == "all_harts_start")
        hart0_candidates = [
            t for t in self._known_ocd_targets if ("hart0" in t.lower() or "e51" in t.lower())
        ]
        show_mpfs_hart_warn = bool(
            not all_harts_launch
            and len(self._known_ocd_targets) > 1
            and req_hart == "auto"
            and hart0_candidates
            and eff_hart
            and eff_hart not in hart0_candidates
        )
        hart_warn_block = ""
        if show_mpfs_hart_warn:
            h0 = hart0_candidates[0]
            hart_warn_block = (
                f"\n\n⚠ MULTI-HART BOOT NOTE:\n"
                f"OpenOCD 'Auto' is currently targeting '{eff_hart}'. On PolarFire SoC, '_start' "
                f"usually boots on '{h0}' first — select '{h0}' in TARGET HART if your firmware starts on Hart 0."
            )

        cancel_hint = (
            "\n\n(Clicking Cancel keeps OpenOCD running safely in passive Attach mode.)"
            if from_start_ocd
            else ""
        )

        if is_elf64:
            pad_note = f" (+{gap_b} B padding)" if gap_b > 0 else ""
            confirm_title = "Confirm Target ELF64 Flat-Binary Download"
            confirm_body = (
                f"Convert 64-bit '{fname}' to a flat .bin and write into target RAM?\n\n"
                f"• Mode:        {mode_label}\n"
                f"• Method:      ELF64 -> {os.path.basename(objcopy_exe)} (-O binary) -> load_image bin\n"
                f"• Base LMA:    0x{base_lma:08X} .. 0x{end_lma:08X} ({n_segs} segment(s))\n"
                f"• Binary Size: {span_kb:.1f} KB{pad_note} (payload {pay_kb:.1f} KB)\n"
                f"• Entry PC:    {entry_hex}\n"
                f"• Target Hart: {eff_hart}{' (Auto)' if req_hart == 'auto' else ''}"
                f"{hart_warn_block}"
                f"{cancel_hint}"
            )
        else:
            confirm_title = "Confirm Target ELF Download"
            confirm_body = (
                f"Write '{fname}' into target memory and restart execution?\n\n"
                f"• Mode:        {mode_label}\n"
                f"• Action:      {strategy_desc}\n"
                f"• Image Size:  {pay_kb:.1f} KB across {n_segs} PT_LOAD segment(s)\n"
                f"• Entry PC:    {entry_hex}\n"
                f"• Target Hart: {eff_hart}{' (Auto)' if req_hart == 'auto' else ''}"
                f"{hart_warn_block}"
                f"{cancel_hint}"
            )

        proceed = messagebox.askokcancel(confirm_title, confirm_body)
        if not proceed:
            if from_start_ocd:
                self.target_mode_var.set(self.TARGET_MODES[0])
                self._update_target_mode_ui()
                self.log_msg(
                    "Target ELF load skipped — OpenOCD remains connected in passive Attach (Running) mode."
                )
            return

        if show_mpfs_hart_warn:
            self.log_msg(
                f"[Multi-Hart Warning] Loading with TARGET HART on Auto ('{eff_hart}'). "
                f"Select '{hart0_candidates[0]}' in TARGET HART if your startup code runs on Hart 0."
            )

        # Quiesce polling loops and reset any previous breakpoint UI state before overwriting RAM
        self.stop_all_activity()
        for w in self.scrollable_frame.winfo_children():
            if isinstance(w, BaseBreakpointWidget) and w.winfo_exists():
                w.force_disarm_local()

        self._elf_load_busy = True
        self._update_target_mode_ui()

        allow_64 = bool(self.elf64_loader_enabled.get())
        objcopy_in = self.get_objcopy_input_path()
        ocd_exe_in = self.ocd_exe_path.get().strip()

        if not is_elf64:
            self.log_msg(f"Downloading ELF32 '{fname}' ({pay_kb:.1f} KB) to target [{mode_label}]...")

        def _progress_to_gui(stage_msg: str):
            if not self._closing:
                self.after(0, lambda m=stage_msg: self.log_msg(m))

        def _worker():
            with self.jtag_lock:
                try:
                    res = load_elf_to_target(
                        elf_src,
                        load_mode=backend_mode,
                        allow_elf64_bin=allow_64,
                        objcopy_path=objcopy_in,
                        ocd_exe_path=ocd_exe_in,
                        progress_cb=_progress_to_gui,
                        launch_profile=prof,
                    )
                except Exception as e:
                    res = {"ok": False, "error": str(e)}

            def _finish():
                self._elf_load_busy = False
                self.abort_transfers = False
                self._update_target_mode_ui()

                if not res.get("ok"):
                    self.log_msg(f"Target ELF Load ERROR: {res.get('error', 'Unknown error')}")
                    return

                for note in res.get("notes", []):
                    self.log_msg(f"[ELF Load Info] {note}")

                dt = res.get("elapsed_s", 0.0)
                tot_kb = res.get("total_bytes", 0) / 1024.0
                rate_kbs = tot_kb / max(0.05, dt)
                hart_used = res.get("active_hart") or eff_hart
                method_tag = (
                    f"ELF64 flat .bin @ 0x{res.get('base_lma', base_lma):08X}"
                    if res.get("is_elf64")
                    else "ELF32 native"
                )

                if not res.get("halted"):
                    self.target_halted_at_bp = False
                    self.update_hart_badge_state("running")
                    upd_h = res.get("updated_harts") or []
                    hart_scope = f"{len(upd_h)} harts (active '{hart_used}')" if len(upd_h) > 1 else f"'{hart_used}'"
                    self.log_msg(
                        f"[Load Complete] '{fname}' ({method_tag}, {tot_kb:.1f} KB in {dt:.2f}s, "
                        f"{rate_kbs:.1f} KB/s) -> running from 0x{res.get('entry_pc', entry_pc):08X} on {hart_scope}."
                    )
                else:
                    self.update_hart_badge_state("halted")
                    halt_sym = res.get("halt_sym", "main")
                    halt_addr = res.get("halt_addr", entry_hex)
                    bp_armed = bool(res.get("bp_armed", False))
                    self._sync_breakpoint_inspector_widget(
                        halt_sym=halt_sym, halt_addr=halt_addr, bp_armed=bp_armed, is_halted=True
                    )
                    upd_h = res.get("updated_harts") or []
                    hart_scope = f"{len(upd_h)} harts (active '{hart_used}')" if len(upd_h) > 1 else f"'{hart_used}'"
                    self.log_msg(
                        f"[Load Complete] '{fname}' ({method_tag}, {tot_kb:.1f} KB in {dt:.2f}s, "
                        f"{rate_kbs:.1f} KB/s) -> halted at {halt_sym} ({halt_addr}) on {hart_scope}."
                    )

            if not self._closing:
                self.after(0, _finish)

        threading.Thread(target=_worker, daemon=True).start()