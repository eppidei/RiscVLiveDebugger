# gui/gui_launch_dialog.py
"""
Intuitive, self-explaining SoftConsole (.launch) Startup & Reset Configuration Dialog
and GDB vs. Direct OpenOCD Reset Behavior Guide / Safety Warning.
"""
import os
import tkinter as tk
from tkinter import filedialog
import customtkinter as ctk

from core.ocd_backend import inspect_elf_binary_layout
from core.ocd_logger import debug_logger
from core.softconsole_launch import (
    RESET_MODE_HW_HALT,
    RESET_MODE_HW_INIT,
    RESET_MODE_HW_RUN,
    RESET_MODE_LAUNCH_PROFILE,
    RESET_MODE_RESTART_ALL_HARTS,
    default_launch_profile,
    inspect_cfg_reset_quirks,
    parse_softconsole_launch_file,
)

debug_logger.register_module("gui_launch_dialog", __file__)


def ask_or_show_gdb_vs_openocd_reset_guide(
    app,
    requested_hw_mode: str = None,
) -> str:
    """
    Displays an intuitive, self-explaining guide comparing SoftConsole (GDB) Reset/Restart
    vs. Direct OpenOCD Reset.

    When `requested_hw_mode` is None: opens as a reference guide ('Got It' button) and returns 'ok'.
    When `requested_hw_mode` is set: acts as a smart pre-reset confirmation guard returning:
      - 'restart_start' : switch to safe `↻ Restart @ _start (All Harts)` instead
      - 'proceed_hw'    : execute the requested OpenOCD `reset init/halt/run`
      - 'cancel'        : abort
    """
    quirks = inspect_cfg_reset_quirks(
        app.ocd_cfg_path.get().strip(),
        app.get_ocd_extra_cmds() if hasattr(app, "get_ocd_extra_cmds") else "",
    )
    has_elf = bool(getattr(app, "_symbol_sources", {}).get("elf"))

    dlg = ctk.CTkToplevel(app)
    dlg.title(
        "Confirm Hardware Reset — GDB vs. Direct OpenOCD Behavior"
        if requested_hw_mode
        else "Reset & Restart Guide — SoftConsole (GDB) vs. Direct OpenOCD"
    )
    dlg.geometry("760x560" if requested_hw_mode else "760x510")
    dlg.minsize(680, 470)
    dlg.transient(app)
    dlg.grab_set()
    dlg.configure(fg_color="#16181A")

    result = {"choice": "cancel" if requested_hw_mode else "ok"}

    # Header
    hdr = ctk.CTkFrame(dlg, fg_color="#1F2428", corner_radius=8, border_width=1, border_color="#37474F")
    hdr.pack(fill="x", padx=16, pady=(14, 8))

    title_txt = (
        f"⚠  You selected '{requested_hw_mode}' — Read Before Resetting"
        if requested_hw_mode
        else "ℹ  Why Reset / Restart Behaves Differently: SoftConsole (GDB) vs. Direct OpenOCD"
    )
    title_col = "#FFD740" if requested_hw_mode else "#80DEEA"
    ctk.CTkLabel(
        hdr, text=title_txt, font=("Consolas", 13, "bold"), text_color=title_col, anchor="w"
    ).pack(fill="x", padx=14, pady=(10, 2))

    sub_parts = []
    if quirks["is_microsemi_cfg"]:
        sub_parts.append("Detected 'microsemi-riscv.cfg' (stubbed init_reset & reg pc 0 on reset init)")
    if quirks["is_mpfs"]:
        sub_parts.append("PolarFire SoC 5-Hart SMP (E51 + 4x U54)")
    elif quirks.get("is_miv"):
        sub_parts.append("Mi-V RV32 Soft-Core (fpga.miv via FlashPro UJTAG)")
    if has_elf:
        elf_fn = os.path.basename(app._symbol_sources["elf"]["filepath"])
        sub_parts.append(f"Loaded ELF: {elf_fn}")
    if sub_parts:
        ctk.CTkLabel(
            hdr,
            text="Active Setup: " + "  •  ".join(sub_parts),
            font=("Consolas", 10),
            text_color="#B0BEC5",
            anchor="w",
        ).pack(fill="x", padx=14, pady=(0, 8))

    body = ctk.CTkScrollableFrame(dlg, fg_color="#1B1E22", corner_radius=8)
    body.pack(fill="both", expand=True, padx=16, pady=4)

    def _add_card(parent, badge_txt, badge_fg, title_s, detail_s):
        card = ctk.CTkFrame(parent, fg_color="#23272D", corner_radius=6, border_width=1, border_color="#343B42")
        card.pack(fill="x", padx=6, pady=5)
        top = ctk.CTkFrame(card, fg_color="transparent")
        top.pack(fill="x", padx=10, pady=(8, 3))
        ctk.CTkLabel(
            top,
            text=f" {badge_txt} ",
            font=("Consolas", 10, "bold"),
            fg_color=badge_fg,
            text_color="#FFFFFF",
            corner_radius=4,
            height=20,
        ).pack(side="left", padx=(0, 8))
        ctk.CTkLabel(top, text=title_s, font=("Consolas", 12, "bold"), text_color="#ECEFF1", anchor="w").pack(
            side="left", fill="x", expand=True
        )
        ctk.CTkLabel(
            card,
            text=detail_s,
            font=("Consolas", 11),
            text_color="#CFD8DC",
            justify="left",
            anchor="w",
            wraplength=670,
        ).pack(fill="x", padx=12, pady=(0, 9))

    _add_card(
        body,
        "1. ENTRY PC vs RESET VECTOR",
        "#00695C",
        "SoftConsole 'Restart' Jumps to `_start` — NOT the Silicon / Fabric Reset Vector!",
        "• In SoftConsole RAM/TCM builds (Mi-V RV32 @ 0x80000000 SRAM / 0x40000000 TCM, or PolarFire SoC @ 0x08000000 LIM), "
        "'Pre-run/Restart reset' is UNCHECKED. Restart moves PC to your .elf `_start` entry (zeroing `.bss`/`.sbss` and "
        "resetting `sp`/`gp`/`mtvec`; re-Load `.elf` if in-place `.data` globals were modified).\n"
        "• By contrast, OpenOCD '⚡ HW Reset (run / halt / init)' targets the hardware boot vector (e.g. MPFS eNVM "
        "0x20220000 or non-volatile boot flash), abandoning code downloaded only to volatile RAM!",
    )

    _add_card(
        body,
        "2. MICROSEMI-RISCV.CFG QUIRK",
        "#E65100",
        "What OpenOCD `reset init` vs `reset run` Actually Does on Mi-V RV32 & PolarFire SoC",
        "• Microchip's bundled 'target/microsemi-riscv.cfg' overrides `proc init_reset` as an empty no-op and binds "
        "`reset-init` -> `init_regs` -> `reg pc 0` on BOTH `fpga.miv` (Mi-V RV32) and `mpfs.hart*`!\n"
        "  - `HW Reset: init` halts the CPU and forces PC = 0x00000000 — NOT your Mi-V Reset Vector (0x80000000 / "
        "0x40000000) or MPFS LIM! Resuming from 0x0 without setting PC or loading `.elf` faults immediately.\n"
        "  - `HW Reset: run` / `halt` skips `init_regs` and (because `init_reset` is empty under `trst_only` / `UJTAG`) "
        "often resumes from whatever current PC the core was already at without restarting `_start`!",
    )

    _add_card(
        body,
        "3. MULTI-HART, SINGLE-HART & TRIGGERS",
        "#1565C0",
        "Works Seamlessly on Single-Hart Mi-V (`fpga.miv`) & 5-Hart PolarFire SoC (`MPFS`)",
        "• '↻ Restart @ _start (All Harts)' updates PC on all 5 PolarFire SoC harts (`thread apply all set $pc=_start`), "
        "and on single-hart Mi-V RV32 (`fpga.miv`) cleanly sets `reg pc <_start>` on the single core.\n"
        "• GDB patches RAM instructions with `ebreak` software breakpoints; direct OpenOCD uses non-intrusive RISC-V "
        "hardware triggers (`bp ... hw`, 2–4 slots) supporting `main` (Mi-V RV32) or `e51` (PolarFire SoC).",
    )

    dont_warn_var = ctk.BooleanVar(value=bool(getattr(app, "_suppress_hw_reset_warn", False)))

    footer = ctk.CTkFrame(dlg, fg_color="transparent")
    footer.pack(fill="x", padx=16, pady=(6, 14))

    if requested_hw_mode:
        ctk.CTkCheckBox(
            footer,
            text="Don't warn again this session",
            variable=dont_warn_var,
            font=("Consolas", 11),
            checkbox_width=18,
            checkbox_height=18,
        ).pack(side="left", padx=(2, 10))

        def _choose(val: str):
            if val == "proceed_hw" and dont_warn_var.get():
                app._suppress_hw_reset_warn = True
            result["choice"] = val
            dlg.destroy()

        ctk.CTkButton(
            footer,
            text="Cancel",
            width=80,
            height=30,
            fg_color="#455A64",
            hover_color="#37474F",
            command=lambda: _choose("cancel"),
        ).pack(side="right", padx=(6, 0))

        ctk.CTkButton(
            footer,
            text=f"Run {requested_hw_mode.replace('⚡ ', '')}",
            width=175,
            height=30,
            fg_color="#D84315",
            hover_color="#BF360C",
            command=lambda: _choose("proceed_hw"),
        ).pack(side="right", padx=6)

        if has_elf:
            ctk.CTkButton(
                footer,
                text="↻ Use Restart @ _start (All Harts)",
                width=235,
                height=30,
                fg_color="#00695C",
                hover_color="#004D40",
                command=lambda: _choose("restart_start"),
            ).pack(side="right", padx=6)
    else:
        ctk.CTkButton(
            footer,
            text="Got It",
            width=110,
            height=30,
            fg_color="#00695C",
            hover_color="#004D40",
            command=dlg.destroy,
        ).pack(side="right")

    dlg.protocol("WM_DELETE_WINDOW", dlg.destroy)
    app.wait_window(dlg)
    return result["choice"]


class SoftConsoleLaunchDialog(ctk.CTkToplevel):
    """
    Visual SoftConsole (.launch) importer and startup/restart editor modeled directly
    on SoftConsole's Startup tab, with live OpenOCD sequence preview.
    """

    PC_CHOICES = [
        "All Harts -> _start  (thread apply all set $pc=_start)",
        "Active Hart Only -> _start  (set $pc=_start)",
        "Custom Symbol / Hex PC (entered below)",
        "Do Not Modify PC",
    ]

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.title("SoftConsole Launch Configuration & Reset Options")
        self.geometry("790x720")
        self.minsize(720, 640)
        self.transient(app)
        self.grab_set()
        self.configure(fg_color="#16181A")

        prof = dict(default_launch_profile())
        prof.update(getattr(app, "launch_profile", {}) or {})
        self._imported_ocd_meta = {}

        # Pre-populate ELF path from dashboard if already loaded and profile ELF is empty
        cur_elf_src = getattr(app, "_symbol_sources", {}).get("elf")
        if not prof.get("elf_path") and cur_elf_src:
            prof["elf_path"] = cur_elf_src.get("filepath", "")

        # State variables
        self.launch_path_var = ctk.StringVar(value=prof.get("launch_filepath", ""))
        self.launch_name_var = ctk.StringVar(value=prof.get("launch_name", ""))

        self.do_first_reset_var = ctk.BooleanVar(value=bool(prof.get("do_first_reset", True)))
        self.first_reset_type_var = ctk.StringVar(value=prof.get("first_reset_type", "init") or "init")
        self.other_init_tcl_var = ctk.StringVar(value=prof.get("other_init_tcl", ""))

        self.load_symbols_var = ctk.BooleanVar(value=bool(prof.get("load_symbols", True)))
        self.load_executable_var = ctk.BooleanVar(value=bool(prof.get("load_executable", False)))
        self.elf_path_var = ctk.StringVar(value=prof.get("elf_path", ""))

        self.do_second_reset_var = ctk.BooleanVar(value=bool(prof.get("do_second_reset", False)))
        self.second_reset_type_var = ctk.StringVar(value=prof.get("second_reset_type", "init") or "init")

        init_pc_choice = self._pc_choice_from_profile(prof)
        self.pc_choice_var = ctk.StringVar(value=init_pc_choice)
        init_pc_target = (
            prof.get("pc_register_hex")
            if prof.get("set_pc_register") and prof.get("pc_register_hex")
            else (prof.get("pc_symbol") or "_start")
        )
        self.pc_target_var = ctk.StringVar(value=init_pc_target)
        self.other_run_tcl_var = ctk.StringVar(value=prof.get("other_run_tcl", ""))

        self.set_stop_at_var = ctk.BooleanVar(value=bool(prof.get("set_stop_at", False)))
        self.stop_at_var = ctk.StringVar(value=prof.get("stop_at") or "e51")
        self.do_continue_var = ctk.BooleanVar(value=bool(prof.get("do_continue", True)))

        self._build_dialog_ui()
        self._install_preview_traces()
        self._refresh_elf_badge()
        self._refresh_preview()

    def _pc_choice_from_profile(self, prof: dict) -> str:
        if prof.get("set_pc_register") and prof.get("pc_register_hex"):
            return self.PC_CHOICES[2]
        mode = prof.get("pc_mode", "all_harts_start")
        sym = (prof.get("pc_symbol") or "_start").strip()
        if mode == "all_harts_start":
            return self.PC_CHOICES[0] if sym == "_start" else self.PC_CHOICES[2]
        if mode == "active_hart_start":
            return self.PC_CHOICES[1] if sym == "_start" else self.PC_CHOICES[2]
        return self.PC_CHOICES[3]

    def _build_dialog_ui(self):
        # 1. Top Import Banner
        top_card = ctk.CTkFrame(self, fg_color="#1E252B", corner_radius=8, border_width=1, border_color="#00838F")
        top_card.pack(fill="x", padx=16, pady=(12, 6))

        r0 = ctk.CTkFrame(top_card, fg_color="transparent")
        r0.pack(fill="x", padx=12, pady=(8, 4))

        ctk.CTkButton(
            r0,
            text="📂 Import SoftConsole .launch File...",
            width=255,
            height=28,
            fg_color="#00838F",
            hover_color="#006064",
            font=("Consolas", 11, "bold"),
            command=self._browse_and_import_launch,
        ).pack(side="left", padx=(0, 10))

        self.launch_badge_lbl = ctk.CTkLabel(
            r0,
            text=(
                f" Active: {self.launch_name_var.get()}.launch "
                if self.launch_name_var.get()
                else " Manual Profile (or import a SoftConsole .launch XML) "
            ),
            font=("Consolas", 11, "bold"),
            fg_color="#263238",
            text_color="#80DEEA" if self.launch_name_var.get() else "#B0BEC5",
            corner_radius=5,
            height=26,
        )
        self.launch_badge_lbl.pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            r0,
            text="ℹ GDB vs. OpenOCD Guide",
            width=175,
            height=26,
            fg_color="#37474F",
            hover_color="#455A64",
            font=("Consolas", 10),
            command=lambda: ask_or_show_gdb_vs_openocd_reset_guide(self.app, requested_hw_mode=None),
        ).pack(side="right")

        self.import_summary_lbl = ctk.CTkLabel(
            top_card,
            text="Imports OpenOCD .cfg + Extra Cmds (e.g. 'set DEVICE MPFS'), .elf binary, Initial Reset, 'thread apply all set $pc=_start', & entry breakpoint.",
            font=("Consolas", 10),
            text_color="#90A4AE",
            anchor="w",
            justify="left",
            wraplength=730,
        )
        self.import_summary_lbl.pack(fill="x", padx=12, pady=(0, 8))

        # Main Scrollable Form (mirrors SoftConsole Startup Tab)
        scroll = ctk.CTkScrollableFrame(self, fg_color="#1A1D20", corner_radius=8)
        scroll.pack(fill="both", expand=True, padx=16, pady=4)

        # --- SECTION A: INITIALIZATION COMMANDS ---
        sec_init = self._make_section(
            scroll,
            "1. Initialization Commands  (Executed Once Before Target ELF Download)",
            "#80CBC4",
        )
        row_ir = ctk.CTkFrame(sec_init, fg_color="transparent")
        row_ir.pack(fill="x", padx=10, pady=(4, 2))

        ctk.CTkCheckBox(
            row_ir,
            text="Initial Reset",
            variable=self.do_first_reset_var,
            font=("Consolas", 11, "bold"),
            checkbox_width=18,
            checkbox_height=18,
        ).pack(side="left", padx=(0, 12))

        ctk.CTkLabel(row_ir, text="Type:", font=("Consolas", 11)).pack(side="left", padx=(0, 5))
        self.first_rst_combo = ctk.CTkOptionMenu(
            row_ir,
            variable=self.first_reset_type_var,
            values=["init", "halt", "run"],
            width=86,
            height=24,
            font=("Consolas", 11),
            fg_color="#263238",
            button_color="#37474F",
        )
        self.first_rst_combo.pack(side="left", padx=(0, 12))

        ctk.CTkLabel(
            row_ir,
            text="(Halts target & runs .cfg reset-init hooks prior to writing RAM)",
            font=("Consolas", 10),
            text_color="#90A4AE",
        ).pack(side="left")

        row_icmd = ctk.CTkFrame(sec_init, fg_color="transparent")
        row_icmd.pack(fill="x", padx=10, pady=(3, 8))
        ctk.CTkLabel(row_icmd, text="Extra Init Tcl:", width=115, anchor="w", font=("Consolas", 11)).pack(
            side="left"
        )
        ctk.CTkEntry(
            row_icmd,
            textvariable=self.other_init_tcl_var,
            height=24,
            font=("Consolas", 11),
            placeholder_text="Optional OpenOCD Tcl commands before load (leave empty for standard SoftConsole)",
        ).pack(side="left", fill="x", expand=True)

        # --- SECTION B: LOAD SYMBOLS & EXECUTABLE ---
        sec_elf = self._make_section(
            scroll,
            "2. Load Symbols & Executable  (.elf Firmware Binary)",
            "#90CAF9",
        )
        row_ef = ctk.CTkFrame(sec_elf, fg_color="transparent")
        row_ef.pack(fill="x", padx=10, pady=(4, 4))
        ctk.CTkLabel(row_ef, text="Firmware .elf:", width=115, anchor="w", font=("Consolas", 11)).pack(side="left")
        ent_elf = ctk.CTkEntry(row_ef, textvariable=self.elf_path_var, height=25, font=("Consolas", 11))
        ent_elf.pack(side="left", fill="x", expand=True, padx=(0, 6))
        ent_elf.bind("<FocusOut>", lambda _e: self._refresh_elf_badge(), add="+")
        ctk.CTkButton(row_ef, text="Browse", width=64, height=25, command=self._browse_elf).pack(
            side="left", padx=(0, 6)
        )
        self.elf_arch_badge = ctk.CTkLabel(
            row_ef,
            text=" No .elf ",
            font=("Consolas", 10, "bold"),
            fg_color="#2A2E33",
            text_color="#90A4AE",
            corner_radius=4,
            height=24,
        )
        self.elf_arch_badge.pack(side="left")

        row_echk = ctk.CTkFrame(sec_elf, fg_color="transparent")
        row_echk.pack(fill="x", padx=10, pady=(2, 8))
        ctk.CTkCheckBox(
            row_echk,
            text="Load symbols (.symtab & DWARF)",
            variable=self.load_symbols_var,
            font=("Consolas", 11),
            checkbox_width=18,
            checkbox_height=18,
        ).pack(side="left", padx=(0, 20))
        ctk.CTkCheckBox(
            row_echk,
            text="Load executable into Target RAM  (Uncheck for passive Attach-Only)",
            variable=self.load_executable_var,
            font=("Consolas", 11, "bold"),
            checkbox_width=18,
            checkbox_height=18,
        ).pack(side="left")

        # --- SECTION C: RUN / RESTART COMMANDS ---
        sec_run = self._make_section(
            scroll,
            "3. Run / Restart Commands  (Post-Load Startup & Toolbar 'Restart')",
            "#FFB74D",
        )
        row_sr = ctk.CTkFrame(sec_run, fg_color="transparent")
        row_sr.pack(fill="x", padx=10, pady=(4, 3))
        ctk.CTkCheckBox(
            row_sr,
            text="Pre-run / Restart HW Reset",
            variable=self.do_second_reset_var,
            font=("Consolas", 11),
            checkbox_width=18,
            checkbox_height=18,
        ).pack(side="left", padx=(0, 10))
        ctk.CTkLabel(row_sr, text="Type:", font=("Consolas", 11)).pack(side="left", padx=(0, 5))
        ctk.CTkOptionMenu(
            row_sr,
            variable=self.second_reset_type_var,
            values=["init", "halt", "run"],
            width=86,
            height=24,
            font=("Consolas", 11),
            fg_color="#263238",
            button_color="#37474F",
        ).pack(side="left", padx=(0, 10))
        ctk.CTkLabel(
            row_sr,
            text="⚠ Keep OFF for RAM builds (HW reset jumps to Boot ROM / PC=0x0!)",
            font=("Consolas", 10),
            text_color="#FFD54F",
        ).pack(side="left")

        row_pc = ctk.CTkFrame(sec_run, fg_color="transparent")
        row_pc.pack(fill="x", padx=10, pady=3)
        ctk.CTkLabel(row_pc, text="PC Restart Mode:", width=125, anchor="w", font=("Consolas", 11, "bold")).pack(
            side="left"
        )
        ctk.CTkOptionMenu(
            row_pc,
            variable=self.pc_choice_var,
            values=self.PC_CHOICES,
            width=375,
            height=25,
            font=("Consolas", 11),
            fg_color="#263238",
            button_color="#37474F",
            command=self._on_pc_choice_changed,
        ).pack(side="left", padx=(0, 8))
        ctk.CTkLabel(row_pc, text="Symbol/Hex:", font=("Consolas", 11)).pack(side="left", padx=(0, 4))
        self.ent_pc_target = ctk.CTkEntry(row_pc, textvariable=self.pc_target_var, width=105, height=25, font=("Consolas", 11))
        self.ent_pc_target.pack(side="left")

        row_bp = ctk.CTkFrame(sec_run, fg_color="transparent")
        row_bp.pack(fill="x", padx=10, pady=3)
        ctk.CTkCheckBox(
            row_bp,
            text="Set Hardware Breakpoint at:",
            variable=self.set_stop_at_var,
            font=("Consolas", 11, "bold"),
            checkbox_width=18,
            checkbox_height=18,
        ).pack(side="left", padx=(0, 8))

        bp_suggestions = self._build_bp_symbol_suggestions()
        self.stop_at_combo = ctk.CTkComboBox(
            row_bp,
            variable=self.stop_at_var,
            values=bp_suggestions,
            width=165,
            height=25,
            font=("Consolas", 11),
        )
        self.stop_at_combo.pack(side="left", padx=(0, 10))
        ctk.CTkLabel(
            row_bp,
            text="(PolarFire SoC Hart 0 typically uses 'e51'; standard C builds use 'main')",
            font=("Consolas", 10),
            text_color="#90A4AE",
        ).pack(side="left")

        row_cont = ctk.CTkFrame(sec_run, fg_color="transparent")
        row_cont.pack(fill="x", padx=10, pady=(3, 8))
        ctk.CTkCheckBox(
            row_cont,
            text="Continue Execution",
            variable=self.do_continue_var,
            font=("Consolas", 11, "bold"),
            checkbox_width=18,
            checkbox_height=18,
        ).pack(side="left", padx=(0, 12))
        ctk.CTkLabel(
            row_cont,
            text="(ON = runs from _start and stops at breakpoint if set; OFF = stays HALTED at _start ready to Step)",
            font=("Consolas", 10),
            text_color="#90A4AE",
        ).pack(side="left")

        # --- LIVE SEQUENCE PREVIEW ---
        prev_card = ctk.CTkFrame(
            self, fg_color="#14191D", corner_radius=8, border_width=1, border_color="#2E3B43"
        )
        prev_card.pack(fill="x", padx=16, pady=(4, 6))
        ctk.CTkLabel(
            prev_card,
            text="LIVE PREVIEW — Exact Direct-OpenOCD Sequence",
            font=("Consolas", 10, "bold"),
            text_color="#4DD0E1",
            anchor="w",
        ).pack(fill="x", padx=12, pady=(6, 2))
        self.preview_lbl = ctk.CTkLabel(
            prev_card,
            text="",
            font=("Consolas", 10),
            text_color="#CFD8DC",
            justify="left",
            anchor="w",
            wraplength=730,
        )
        self.preview_lbl.pack(fill="x", padx=12, pady=(0, 8))

        # --- FOOTER BUTTONS ---
        btn_bar = ctk.CTkFrame(self, fg_color="transparent")
        btn_bar.pack(fill="x", padx=16, pady=(4, 12))

        ctk.CTkButton(
            btn_bar,
            text="Close",
            width=80,
            height=30,
            fg_color="#455A64",
            hover_color="#37474F",
            command=self.destroy,
        ).pack(side="right", padx=(6, 0))

        ctk.CTkButton(
            btn_bar,
            text="Apply & Run on Target",
            width=185,
            height=30,
            fg_color="#E65100",
            hover_color="#BF360C",
            font=("Consolas", 11, "bold"),
            command=lambda: self._apply_to_app(execute_now=True),
        ).pack(side="right", padx=6)

        ctk.CTkButton(
            btn_bar,
            text="Apply to Dashboard",
            width=160,
            height=30,
            fg_color="#00695C",
            hover_color="#004D40",
            font=("Consolas", 11, "bold"),
            command=lambda: self._apply_to_app(execute_now=False),
        ).pack(side="right", padx=6)

    @staticmethod
    def _make_section(parent, title_s: str, color_s: str):
        frame = ctk.CTkFrame(parent, fg_color="#22262B", corner_radius=7, border_width=1, border_color="#333A42")
        frame.pack(fill="x", padx=4, pady=5)
        ctk.CTkLabel(
            frame, text=title_s, font=("Consolas", 11, "bold"), text_color=color_s, anchor="w"
        ).pack(fill="x", padx=10, pady=(7, 2))
        return frame

    def _build_bp_symbol_suggestions(self) -> list:
        base = ["e51", "main", "u54_1", "u54_2", "u54_3", "u54_4", "_start"]
        funcs = getattr(self.app, "func_symbols", {}) or {}
        out = []
        for s in base:
            if s in funcs and s not in out:
                out.append(s)
        for s in base:
            if s not in out:
                out.append(s)
        return out

    def _on_pc_choice_changed(self, choice: str):
        if choice in (self.PC_CHOICES[0], self.PC_CHOICES[1]):
            self.pc_target_var.set("_start")
        self._refresh_preview()

    def _install_preview_traces(self):
        for var in (
            self.do_first_reset_var,
            self.first_reset_type_var,
            self.other_init_tcl_var,
            self.load_symbols_var,
            self.load_executable_var,
            self.elf_path_var,
            self.do_second_reset_var,
            self.second_reset_type_var,
            self.pc_choice_var,
            self.pc_target_var,
            self.set_stop_at_var,
            self.stop_at_var,
            self.do_continue_var,
        ):
            var.trace_add("write", lambda *_a: self._refresh_preview())

    def _refresh_elf_badge(self):
        fp = self.elf_path_var.get().strip()
        if not fp:
            self.elf_arch_badge.configure(text=" No .elf ", fg_color="#2A2E33", text_color="#90A4AE")
            return
        if not os.path.isfile(fp):
            self.elf_arch_badge.configure(text=" ⚠ Missing ", fg_color="#4E3810", text_color="#FFD740")
            return
        layout = inspect_elf_binary_layout(fp)
        if not layout.get("ok"):
            self.elf_arch_badge.configure(text=" ⚠ Invalid ", fg_color="#4E1C1C", text_color="#FF8A80")
            return
        if layout.get("is_64"):
            self.elf_arch_badge.configure(text=" ✔ ELF64 (RV64) ", fg_color="#123B34", text_color="#69F0AE")
        else:
            self.elf_arch_badge.configure(text=" ✔ ELF32 (RV32) ", fg_color="#123B34", text_color="#69F0AE")

    def _browse_elf(self):
        cur = self.elf_path_var.get().strip()
        init_dir = os.path.dirname(cur) if (cur and os.path.isdir(os.path.dirname(cur))) else None
        if not init_dir and self.launch_path_var.get():
            ld = os.path.dirname(self.launch_path_var.get())
            if os.path.isdir(ld):
                init_dir = ld
        fp = filedialog.askopenfilename(
            parent=self,
            title="Select Firmware .elf Binary",
            initialdir=init_dir,
            filetypes=[("ELF Binaries", "*.elf *.axf *.out"), ("All Files", "*.*")],
        )
        if fp:
            self.elf_path_var.set(os.path.normpath(fp))
            self._refresh_elf_badge()

    def _browse_and_import_launch(self):
        cur_lp = self.launch_path_var.get().strip()
        init_dir = os.path.dirname(cur_lp) if (cur_lp and os.path.isdir(os.path.dirname(cur_lp))) else None
        fp = filedialog.askopenfilename(
            parent=self,
            title="Select Microchip SoftConsole (.launch) Configuration",
            initialdir=init_dir,
            filetypes=[("SoftConsole / Eclipse Launch", "*.launch"), ("XML Files", "*.xml"), ("All Files", "*.*")],
        )
        if not fp:
            return
        self.import_launch_file(fp)

    def import_launch_file(self, fp: str):
        parsed = parse_softconsole_launch_file(fp, current_ocd_exe=self.app.ocd_exe_path.get().strip())
        if not parsed.get("ok"):
            self.import_summary_lbl.configure(
                text=f"Import Error: {parsed.get('error')}", text_color="#FF8A80"
            )
            return

        self._imported_ocd_meta = parsed
        prof = parsed["profile"]

        self.launch_path_var.set(prof["launch_filepath"])
        self.launch_name_var.set(prof["launch_name"])
        if parsed.get("is_renode_launch"):
            self.launch_badge_lbl.configure(
                text=f" ⚠ {prof['launch_name']}.launch (Renode) ", text_color="#FFD740", fg_color="#4E3810"
            )
        else:
            self.launch_badge_lbl.configure(
                text=f" ✔ {prof['launch_name']}.launch ", text_color="#69F0AE", fg_color="#123B34"
            )

        self.do_first_reset_var.set(bool(prof["do_first_reset"]))
        self.first_reset_type_var.set(prof["first_reset_type"] or "init")
        self.other_init_tcl_var.set(prof["other_init_tcl"] or "")

        self.load_symbols_var.set(bool(prof["load_symbols"]))
        self.load_executable_var.set(bool(prof["load_executable"]))
        if prof.get("elf_path"):
            self.elf_path_var.set(prof["elf_path"])

        self.do_second_reset_var.set(bool(prof["do_second_reset"]))
        self.second_reset_type_var.set(prof["second_reset_type"] or "init")
        self.pc_choice_var.set(self._pc_choice_from_profile(prof))
        self.pc_target_var.set(
            prof["pc_register_hex"]
            if (prof.get("set_pc_register") and prof.get("pc_register_hex"))
            else (prof.get("pc_symbol") or "_start")
        )
        self.other_run_tcl_var.set(prof.get("other_run_tcl") or "")
        self.set_stop_at_var.set(bool(prof["set_stop_at"]))
        if prof.get("stop_at"):
            self.stop_at_var.set(prof["stop_at"])
        self.do_continue_var.set(bool(prof["do_continue"]))

        self._refresh_elf_badge()
        self._refresh_preview()

        cfg_short = os.path.basename(parsed["ocd_cfg_path"]) if parsed.get("ocd_cfg_path") else "(unchanged)"
        extra_s = parsed.get("extra_ocd_cmds") or "(none — Mi-V / default)"
        elf_status = parsed.get("elf_note") or ""
        if parsed.get("is_renode_launch"):
            self.import_summary_lbl.configure(
                text=(
                    "⚠ Renode Simulator .launch detected (doStartGdbServer=false; stripped Renode monitor commands). "
                    "For FPGA hardware JTAG, prefer '... hw debug.launch' or '... hw attach.launch'."
                ),
                text_color="#FFD740",
            )
        else:
            self.import_summary_lbl.configure(
                text=f"Imported CFG: {cfg_short}  |  Extra Cmds: {extra_s}  |  ELF: {elf_status}",
                text_color="#80DEEA",
            )

    def _collect_profile_dict(self) -> dict:
        pc_choice = self.pc_choice_var.get()
        pc_target = self.pc_target_var.get().strip() or "_start"
        set_pc_reg = False
        pc_reg_hex = ""

        if pc_choice == self.PC_CHOICES[0]:
            pc_mode = "all_harts_start"
            pc_sym = "_start"
        elif pc_choice == self.PC_CHOICES[1]:
            pc_mode = "active_hart_start"
            pc_sym = "_start"
        elif pc_choice == self.PC_CHOICES[2]:
            if pc_target.lower().startswith("0x"):
                pc_mode = "active_hart_start"
                pc_sym = pc_target
                set_pc_reg = True
                pc_reg_hex = pc_target
            else:
                pc_mode = "all_harts_start"
                pc_sym = pc_target
        else:
            pc_mode = "none"
            pc_sym = ""

        prof = default_launch_profile()
        prof.update(
            {
                "launch_filepath": self.launch_path_var.get().strip(),
                "launch_name": self.launch_name_var.get().strip(),
                "do_first_reset": bool(self.do_first_reset_var.get()),
                "first_reset_type": self.first_reset_type_var.get().strip() or "init",
                "other_init_tcl": self.other_init_tcl_var.get().strip(),
                "load_symbols": bool(self.load_symbols_var.get()),
                "load_executable": bool(self.load_executable_var.get()),
                "elf_path": self.elf_path_var.get().strip(),
                "do_second_reset": bool(self.do_second_reset_var.get()),
                "second_reset_type": self.second_reset_type_var.get().strip() or "init",
                "pc_mode": pc_mode,
                "pc_symbol": pc_sym,
                "set_pc_register": set_pc_reg,
                "pc_register_hex": pc_reg_hex,
                "other_run_tcl": self.other_run_tcl_var.get().strip(),
                "set_stop_at": bool(self.set_stop_at_var.get()),
                "stop_at": self.stop_at_var.get().strip() or "main",
                "do_continue": bool(self.do_continue_var.get()),
            }
        )
        return prof

    def _refresh_preview(self):
        prof = self._collect_profile_dict()
        lines = []
        if not prof["load_executable"]:
            lines.append("• Cold Launch Mode : Passive Attach (Running) — will NOT overwrite target RAM.")
        else:
            init_part = (
                f"reset {prof['first_reset_type']}" if prof["do_first_reset"] else "halt (no hardware reset)"
            )
            pc_part = (
                f"set PC={prof['pc_register_hex'] or prof['pc_symbol']} on ALL harts"
                if prof["pc_mode"] == "all_harts_start"
                else (
                    f"set PC={prof['pc_register_hex'] or prof['pc_symbol']} on active hart"
                    if (prof["pc_mode"] == "active_hart_start" or prof["set_pc_register"])
                    else "leave PC unchanged"
                )
            )
            bp_part = f" -> arm hw bp @ '{prof['stop_at']}'" if prof["set_stop_at"] else ""
            cont_part = (
                (" -> resume until breakpoint" if prof["set_stop_at"] else " -> resume execution")
                if prof["do_continue"]
                else " -> stay HALTED at entry ready to Step / Resume"
            )
            lines.append(f"• On Load (.elf)   : {init_part} -> load_image -> {pc_part}{bp_part}{cont_part}")

        rst_pre = f"reset {prof['second_reset_type']} -> " if prof["do_second_reset"] else "halt -> "
        rst_pc = (
            f"set PC={prof['pc_register_hex'] or prof['pc_symbol'] or '_start'} on ALL harts"
            if prof["pc_mode"] == "all_harts_start"
            else (
                f"set PC={prof['pc_register_hex'] or prof['pc_symbol'] or '_start'} on active hart"
                if (prof["pc_mode"] == "active_hart_start" or prof["set_pc_register"])
                else "no PC change"
            )
        )
        rst_bp = f" -> arm hw bp @ '{prof['stop_at']}'" if prof["set_stop_at"] else ""
        rst_cont = " -> resume" if prof["do_continue"] else " -> stay HALTED"
        lines.append(f"• On Toolbar Reset : {rst_pre}{rst_pc}{rst_bp}{rst_cont}")

        self.preview_lbl.configure(text="\n".join(lines))

    def _apply_to_app(self, execute_now: bool = False):
        prof = self._collect_profile_dict()
        self.app.apply_softconsole_launch_profile(
            prof,
            imported_ocd_meta=self._imported_ocd_meta,
            execute_now=execute_now,
        )
        self.destroy()
