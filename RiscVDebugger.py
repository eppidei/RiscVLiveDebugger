# RiscVDebugger.py
import json
import math
import os
import re
import threading
import time
import traceback
import tkinter as tk
from collections import deque
import customtkinter as ctk
from tkinter import filedialog, messagebox

import matplotlib
matplotlib.use("TkAgg")

from ocd_backend import (
    AUTO_HART_LABEL,
    DEFAULT_SOFTCONSOLE_GCC_BIN,
    MAX_FLAT_BIN_SPAN_BYTES,
    OpenOCDSession,
    build_openocd_command,
    start_openocd_console,
    stop_openocd_console,
    graceful_shutdown_openocd,
    wait_for_openocd_ready,
    set_session_detached,
    set_active_elf_info,
    set_active_lst_meta,
    normalize_hart_spec,
    set_hart_event_callback,
    set_requested_target_hart,
    get_requested_target_hart,
    get_effective_target_hart,
    clear_openocd_target_cache,
    probe_openocd_targets,
    parse_map_file,
    parse_lst_file_detailed,
    clear_all_ocd_triggers,
    inspect_elf_binary_layout,
    resolve_riscv_objcopy,
    load_elf_to_target,
)

from ocd_logger import debug_logger, open_log_file_external
from elf_dwarf import parse_elf_file, execute_address_plan

from widgets_telemetry import (
    BaseWidget,
    VarSlider,
    EnumSelectorWidget,
    ReadMonitor,
    MemBlockPlotter,
    MemFileLoader,
    AliveLightWidget,
)
from widgets_breakpoints import (
    BaseBreakpointWidget,
    BreakOnFuncWidget,
    BreakOnLineWidget,
    BreakOnVarWidget,
)
from widgets_roi import RoiCropWidget

debug_logger.register_module("gui", __file__)

ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")


class ToolTip:
    """Lightweight hover tooltip that adds clarity without taking screen space."""

    def __init__(self, widget, text: str, delay_ms: int = 450):
        self.widget = widget
        self.text = text
        self.delay_ms = delay_ms
        self._after_id = None
        self._tip_win = None

        widget.bind("<Enter>", self._on_enter, add="+")
        widget.bind("<Leave>", self._on_leave, add="+")
        widget.bind("<ButtonPress>", self._on_leave, add="+")

    def _on_enter(self, _event=None):
        self._cancel()
        if self.text:
            self._after_id = self.widget.after(self.delay_ms, self._show)

    def _on_leave(self, _event=None):
        self._cancel()
        self._hide()

    def _cancel(self):
        if self._after_id is not None:
            try:
                self.widget.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None

    def _show(self):
        self._after_id = None
        if self._tip_win is not None or not self.text:
            return
        try:
            if not self.widget.winfo_exists():
                return
            tw = tk.Toplevel(self.widget)
            tw.wm_overrideredirect(True)
            tw.wm_attributes("-topmost", True)

            lbl = tk.Label(
                tw,
                text=self.text,
                bg="#111111",
                fg="#E0E0E0",
                font=("Consolas", 10),
                padx=8,
                pady=4,
                justify="left",
                highlightthickness=1,
                highlightbackground="#555555",
            )
            lbl.pack()
            tw.update_idletasks()

            tip_w = tw.winfo_reqwidth()
            screen_w = self.widget.winfo_screenwidth()
            x = min(self.widget.winfo_rootx() + 8, max(10, screen_w - tip_w - 12))
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
            tw.wm_geometry(f"+{x}+{y}")
            self._tip_win = tw
        except tk.TclError:
            self._tip_win = None

    def _hide(self):
        if self._tip_win is not None:
            try:
                self._tip_win.destroy()
            except Exception:
                pass
            self._tip_win = None


class ModernOpenOCD_GUI(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("RISC-V Live Tuner & Telemetry Dashboard")
        self.geometry("1280x880")

        self.symbol_table = {}
        self.var_symbols = {}
        self.func_symbols = {}
        self.lst_table = {}
        self.lst_addr_to_line = {}
        self.elf_info = {}
        self._symbol_sources = {}  # {'elf': {...}, 'map': {...}, 'lst': {...}}
        self.TARGET_MODES = [
            "Attach (Running)",
            "Load .elf & Run (Soft)",
            "Load .elf & Run (Reset)",
            "Load .elf & Break @ main",
        ]
        self.target_mode_var = ctk.StringVar(value=self.TARGET_MODES[0])
        self._elf_load_busy = False
        self.elf64_loader_enabled = ctk.BooleanVar(value=False)
        self._resolved_objcopy_exe = ""
        self._elf64_warned_once = False

        self.jtag_lock = threading.Lock()
        self.target_halted_at_bp = False
        self.abort_transfers = False
        self.ocd_process = None
        self.session_detached = False
        self.detached_context = None

        self._sync_plot_timer = None
        self._sync_plot_busy = False
        self._sync_plot_interval = 500
        self._sync_overrun_streak = 0
        self._sync_fail_streak = 0
        self.read_all_auto = ctk.BooleanVar(value=False)
        self.read_all_interval = ctk.StringVar(value="1000")
        self._read_all_timer = None
        self._read_all_busy = False
        self._read_all_warned_once = False
        self._read_all_allow_heavy_plotters = False
        self._read_all_skipped_plotters_logged = set()
        self._read_all_fail_streak = 0
        self._read_all_overrun_streak = 0
        self._jtag_busy_history = deque()
        self._last_global_throttle_ts = 0.0
        self._tooltips = []

        self.ocd_exe_path = ctk.StringVar()
        self.ocd_cfg_path = ctk.StringVar()

        self.JTAG_SPEED_CHOICES = [
            "Default (.cfg)",
            "500",
            "1000",
            "2000",
            "3000",
            "4000",
            "6000",
            "10000",
            "15000",
        ]
        self.ocd_jtag_speed = ctk.StringVar(value="Default (.cfg)")

        self.DEFAULT_HART_CHOICES = [AUTO_HART_LABEL, "hart0", "hart1", "hart2", "hart3", "hart4"]
        self.target_hart_var = ctk.StringVar(value=AUTO_HART_LABEL)
        self._known_ocd_targets = []
        self._last_hart_evt = None
        self._hart_probe_busy = False
        self._suppress_hart_cb = False
        self._cfg_has_smp = False
        self._closing = False

        self.protocol("WM_DELETE_WINDOW", self.on_closing)

        self.build_ui()
        set_hart_event_callback(self._schedule_backend_hart_event)
        self.log_msg("Ready. Load a .elf or .map file (and optional .lst file for Break on Line).")
        self.after(300, lambda: self.probe_target_harts(silent_if_offline=True))

    def _tip(self, widget, text: str):
        tp = ToolTip(widget, text)
        self._tooltips.append(tp)
        return tp

    def _make_capsule(self, parent, tag_text: str, tag_color: str = "#8A8A8A", border_color: str = "#383838"):
        """Creates a compact labeled toolbar group capsule."""
        cap = ctk.CTkFrame(
            parent,
            fg_color="#1B1B1B",
            border_width=1,
            border_color=border_color,
            corner_radius=6,
        )
        tag = ctk.CTkLabel(
            cap,
            text=tag_text,
            font=("Consolas", 10, "bold"),
            text_color=tag_color,
        )
        tag.pack(side="left", padx=(8, 6), pady=4)

        sep = ctk.CTkFrame(cap, width=1, height=18, fg_color="#333333")
        sep.pack(side="left", padx=(0, 6), pady=5)
        return cap

    def build_ui(self):
        btn_h = 25

        # =====================================================================
        # BAR 1: OPENOCD SERVER & TARGET CONNECTION
        # =====================================================================
        ocd_frame = ctk.CTkFrame(
            self,
            fg_color="#1B1B1B",
            border_width=1,
            border_color="#383838",
            corner_radius=6,
        )
        ocd_frame.pack(fill="x", padx=20, pady=(10, 3))
        ocd_frame.grid_columnconfigure(2, weight=1)
        ocd_frame.grid_columnconfigure(5, weight=1)

        ctk.CTkLabel(
            ocd_frame, text="OPENOCD", font=("Consolas", 10, "bold"), text_color="#80CBC4"
        ).grid(row=0, column=0, padx=(10, 6), pady=5)

        ctk.CTkLabel(ocd_frame, text="Exe:").grid(row=0, column=1, padx=(4, 4), pady=5)
        ctk.CTkEntry(ocd_frame, textvariable=self.ocd_exe_path, width=130, height=26).grid(
            row=0, column=2, padx=2, pady=5, sticky="ew"
        )
        btn_exe = ctk.CTkButton(ocd_frame, text="Browse", width=54, height=26, command=self.browse_exe)
        btn_exe.grid(row=0, column=3, padx=(2, 8), pady=5)
        self._tip(btn_exe, "Select openocd executable")

        ctk.CTkLabel(ocd_frame, text="CFG:").grid(row=0, column=4, padx=(4, 4), pady=5)
        ctk.CTkEntry(ocd_frame, textvariable=self.ocd_cfg_path, width=130, height=26).grid(
            row=0, column=5, padx=2, pady=5, sticky="ew"
        )
        btn_cfg = ctk.CTkButton(ocd_frame, text="Browse", width=54, height=26, command=self.browse_cfg)
        btn_cfg.grid(row=0, column=6, padx=(2, 10), pady=5)
        self._tip(btn_cfg, "Select target OpenOCD .cfg script")

        self.btn_start_ocd = ctk.CTkButton(
            ocd_frame,
            text="Start OpenOCD",
            width=106,
            height=26,
            fg_color="#00695C",
            hover_color="#004D40",
            command=self.toggle_openocd,
        )
        self.btn_start_ocd.grid(row=0, column=7, padx=(2, 4), pady=5)
        self._tip(self.btn_start_ocd, "Start or stop the local OpenOCD server (port 6666)")

        self.btn_detach_ocd = ctk.CTkButton(
            ocd_frame,
            text="Detach Session",
            width=104,
            height=26,
            fg_color="#6A1B9A",
            hover_color="#4A148C",
            command=self.detach_openocd_session,
        )
        self.btn_detach_ocd.grid(row=0, column=8, padx=(0, 4), pady=5)
        self._tip(
            self.btn_detach_ocd,
            "Snapshot halted CPU state & close OpenOCD to free JTAG pins for external tools (e.g. Identify). Do NOT reset target while detached.",
        )

        self.btn_resume_ocd = ctk.CTkButton(
            ocd_frame,
            text="Resume Session",
            width=108,
            height=26,
            fg_color="#2E7D32",
            hover_color="#1B5E20",
            state="disabled",
            command=self.resume_openocd_session,
        )
        self.btn_resume_ocd.grid(row=0, column=9, padx=(0, 4), pady=5)
        self._tip(
            self.btn_resume_ocd,
            "Reconnect OpenOCD after closing external JTAG client, verify halted PC/SP/RA state, and restore breakpoint controls.",
        )

        self.btn_rst = ctk.CTkButton(
            ocd_frame,
            text="Reset CPU",
            width=80,
            height=26,
            fg_color="#D84315",
            hover_color="#BF360C",
            command=self.reset_target,
        )
        self.btn_rst.grid(row=0, column=10, padx=(0, 8), pady=5)
        self._tip(self.btn_rst, "Clear all hardware triggers and issue 'reset run'")

        # Target Mode Dropdown + Load Button (gridded into ocd_frame's next free column)
        next_col = ocd_frame.grid_size()[0]
        mode_box = ctk.CTkFrame(ocd_frame, fg_color="transparent")
        mode_box.grid(row=0, column=next_col, padx=(2, 8), pady=4)

        sep_mode = ctk.CTkFrame(mode_box, width=1, height=18, fg_color="#333333")
        sep_mode.pack(side="left", padx=(2, 6), pady=1)

        self.target_mode_menu = ctk.CTkOptionMenu(
            mode_box,
            variable=self.target_mode_var,
            values=self.TARGET_MODES,
            width=162,
            height=26,
            fg_color="#263238",
            button_color="#37474F",
            button_hover_color="#455A64",
            font=("Consolas", 11),
            command=self._on_target_mode_changed,
        )
        self.target_mode_menu.pack(side="left", padx=(0, 4))
        self._tip(
            self.target_mode_menu,
            "Target Connection Mode:\n"
            "• Attach (Running): Default passive attach — never writes code or resets target.\n"
            "• Load .elf & Run (Soft): Halts, downloads .elf to RAM, jumps to entry, and runs (no fabric reset).\n"
            "• Load .elf & Run (Reset): Runs 'reset init', downloads .elf, and runs.\n"
            "• Load .elf & Break @ main: Downloads .elf, runs _start init, and halts at main().\n"
            "(Load options are greyed out until a valid .elf file is loaded in SYMBOLS.)",
        )

        self.btn_load_target = ctk.CTkButton(
            mode_box,
            text="Load",
            width=50,
            height=26,
            fg_color="#3A3A3A",
            hover_color="#BF360C",
            state="disabled",
            command=lambda: self.execute_elf_target_load(from_start_ocd=False),
        )
        self.btn_load_target.pack(side="left", padx=(0, 2))
        self._tip(
            self.btn_load_target,
            "Download loaded .elf to target and start according to the selected mode (greyed out in Attach mode or without .elf)",
        )

        # Sub-row 1 inside ocd_frame: Pre-Start OpenOCD Extra Commands, JTAG Clock & Optional ELF64 Switch
        args_bar = ctk.CTkFrame(ocd_frame, fg_color="transparent")
        args_bar.grid(row=1, column=0, columnspan=next_col + 1, sticky="ew", padx=(10, 8), pady=(0, 3))

        ctk.CTkLabel(
            args_bar, text="OCD ARGS", font=("Consolas", 10, "bold"), text_color="#80CBC4"
        ).pack(side="left", padx=(0, 14))

        sep_args = ctk.CTkFrame(args_bar, width=1, height=16, fg_color="#333333")
        sep_args.pack(side="left", padx=(0, 8), pady=2)

        ctk.CTkLabel(args_bar, text="Extra Cmds:", font=("Consolas", 11)).pack(side="left", padx=(0, 5))

        # Omit textvariable so CustomTkinter renders placeholder_text cleanly when empty
        self.ent_ocd_extra = ctk.CTkEntry(
            args_bar,
            height=24,
            font=("Consolas", 11),
            placeholder_text='Optional pre-CFG Tcl / CLI args — e.g.  set DEVICE MPFS  or  --command "set DEVICE MPFS"',
        )
        self.ent_ocd_extra.pack(side="left", fill="x", expand=True, padx=(0, 4))
        self.ent_ocd_extra.bind("<Return>", lambda e: self._refresh_cfg_smp_hint(), add="+")
        self.ent_ocd_extra.bind("<FocusOut>", lambda e: self._refresh_cfg_smp_hint(), add="+")
        self._tip(
            self.ent_ocd_extra,
            "Optional Pre-Start OpenOCD Commands / CLI Overrides (applied BEFORE -f <.cfg>):\n"
            "• PolarFire SoC (MPFS) with board/microsemi-riscv.cfg:\n"
            "    set DEVICE MPFS\n"
            "  (or SoftConsole syntax:  --command \"set DEVICE MPFS\" )\n"
            "• Multiple Tcl overrides (semicolon-separated):\n"
            "    set DEVICE MPFS; set ACTEL_FLASHPRO_PORT FP6\n"
            "• Full OpenOCD CLI flags (-c / --command / -s / --file) are also accepted.\n"
            "(Pre-start setting: stop OpenOCD first before modifying.)",
        )

        self.btn_clr_extra = ctk.CTkButton(
            args_bar,
            text="✕",
            width=24,
            height=24,
            fg_color="#424242",
            hover_color="#616161",
            command=self.clear_ocd_extra_cmds,
        )
        self.btn_clr_extra.pack(side="left", padx=(0, 10))
        self._tip(self.btn_clr_extra, "Clear Extra OpenOCD Commands field")

        sep_spd = ctk.CTkFrame(args_bar, width=1, height=16, fg_color="#333333")
        sep_spd.pack(side="left", padx=(0, 8), pady=2)

        ctk.CTkLabel(args_bar, text="JTAG Clock:", font=("Consolas", 11)).pack(side="left", padx=(0, 5))

        self.jtag_speed_combo = ctk.CTkComboBox(
            args_bar,
            variable=self.ocd_jtag_speed,
            values=self.JTAG_SPEED_CHOICES,
            width=124,
            height=24,
            font=("Consolas", 11),
        )
        self.jtag_speed_combo.pack(side="left", padx=(0, 4))
        self._tip(
            self.jtag_speed_combo,
            "Pre-Start JTAG Clock Override (kHz):\n"
            "• Default (.cfg): Uses the adapter speed configured inside your .cfg script (typically 6000 kHz on FlashPro).\n"
            "• Select or type an integer in kHz (e.g. 1000 or 2000): Appends -c \"adapter speed <khz>\" AFTER -f <.cfg> "
            "so initial JTAG scan-chain discovery runs at your chosen clock.\n"
            "(Tip: Lower to 500–2000 kHz for long cables, GPIO JTAG headers, or signal-integrity checks.)",
        )

        ctk.CTkLabel(args_bar, text="kHz", font=("Consolas", 11), text_color="#B0BEC5").pack(
            side="left", padx=(0, 4)
        )

        sep_e64 = ctk.CTkFrame(args_bar, width=1, height=16, fg_color="#333333")
        sep_e64.pack(side="left", padx=(8, 8), pady=2)

        self.sw_elf64_loader = ctk.CTkSwitch(
            args_bar,
            text="ELF64 (.bin)",
            variable=self.elf64_loader_enabled,
            width=104,
            switch_width=32,
            switch_height=16,
            progress_color="#EF6C00",
            font=("Consolas", 11),
            command=self._on_toggle_elf64_loader,
        )
        self.sw_elf64_loader.pack(side="left", padx=(0, 4))
        self._tip(
            self.sw_elf64_loader,
            "Optional 64-bit RISC-V ELF (RV64) Flat-Binary Target Loader (OFF by default):\n"
            "• SoftConsole's OpenOCD 'load_image' rejects 64-bit ELF containers directly.\n"
            "• When enabled, converts ELF64 -> flat .bin via RISC-V GNU objcopy and writes to base LMA (e.g. LIM 0x08000000).\n"
            "• Reveals the 'ELF64 BIN' row to auto-detect or browse to riscv64-unknown-elf-objcopy.exe.",
        )

        # Sub-row 2 inside ocd_frame: Global Target Hart Selector & Live Status Indicator
        hart_bar = ctk.CTkFrame(ocd_frame, fg_color="transparent")
        hart_bar.grid(row=2, column=0, columnspan=next_col + 1, sticky="ew", padx=(10, 8), pady=(0, 5))

        ctk.CTkLabel(
            hart_bar, text="TARGET HART", font=("Consolas", 10, "bold"), text_color="#80CBC4"
        ).pack(side="left", padx=(0, 6))

        sep_hart = ctk.CTkFrame(hart_bar, width=1, height=16, fg_color="#333333")
        sep_hart.pack(side="left", padx=(0, 8), pady=2)

        ctk.CTkLabel(hart_bar, text="Select:", font=("Consolas", 11)).pack(side="left", padx=(0, 4))

        self.hart_combo = ctk.CTkComboBox(
            hart_bar,
            variable=self.target_hart_var,
            values=self.DEFAULT_HART_CHOICES,
            width=195,
            height=24,
            font=("Consolas", 11),
            command=self._on_hart_selected,
        )
        self.hart_combo.pack(side="left", padx=(0, 5))
        hart_entry = getattr(self.hart_combo, "_entry", None)
        if hart_entry is not None:
            hart_entry.bind("<Return>", self._on_hart_entry_commit, add="+")
            hart_entry.bind("<FocusOut>", self._on_hart_entry_commit, add="+")
        self._tip(
            self.hart_combo,
            "Global Target Hart / Core:\n"
            "• Auto (OCD Current): Uses OpenOCD's currently active target.\n"
            "• Or select/type a discovered target name (e.g. mpfs.hart0_e51, riscv.cpu0) or hart index (0..4, hart0).\n"
            "• Graceful Fallback: If a requested hart/index is missing on the connected device, "
            "automatically recovers to OpenOCD's active target without failing reads/writes.",
        )

        self.btn_probe_harts = ctk.CTkButton(
            hart_bar,
            text="⟳ Probe",
            width=68,
            height=24,
            fg_color="#37474F",
            hover_color="#263238",
            font=("Consolas", 11),
            command=lambda: self.probe_target_harts(silent_if_offline=False, user_switched=False),
        )
        self.btn_probe_harts.pack(side="left", padx=(0, 8))
        self._tip(self.btn_probe_harts, "Query live OpenOCD targets/harts and refresh active hart status")

        self.hart_indicator_badge = ctk.CTkLabel(
            hart_bar,
            text=" ○ HART: Auto (Offline) ",
            font=("Consolas", 11, "bold"),
            fg_color="#2A2E33",
            text_color="#90A4AE",
            corner_radius=5,
            height=24,
        )
        self.hart_indicator_badge.pack(side="left", padx=(0, 8))
        self._hart_badge_tip = self._tip(
            self.hart_indicator_badge,
            "OpenOCD not connected yet. Start OpenOCD (or click '⟳ Probe' if external OpenOCD is running).",
        )

        self.hart_hint_lbl = ctk.CTkLabel(
            hart_bar,
            text="Global target for reads, writes & breakpoints",
            font=("Consolas", 10),
            text_color="#78909C",
            anchor="e",
        )
        self.hart_hint_lbl.pack(side="right", padx=(4, 2))

        # Sub-row 3 inside ocd_frame: Collapsible ELF64 Objcopy Path Selector (shown only when ELF64 (.bin) is ON)
        self.elf64_bar = ctk.CTkFrame(ocd_frame, fg_color="transparent")
        self.elf64_bar.grid(row=3, column=0, columnspan=next_col + 1, sticky="ew", padx=(10, 8), pady=(0, 5))

        ctk.CTkLabel(
            self.elf64_bar, text="ELF64 BIN", font=("Consolas", 10, "bold"), text_color="#FFB74D"
        ).pack(side="left", padx=(0, 14))

        sep_e64_row = ctk.CTkFrame(self.elf64_bar, width=1, height=16, fg_color="#333333")
        sep_e64_row.pack(side="left", padx=(0, 8), pady=2)

        ctk.CTkLabel(self.elf64_bar, text="Objcopy / Bin:", font=("Consolas", 11)).pack(
            side="left", padx=(0, 5)
        )

        self.ent_objcopy_path = ctk.CTkEntry(
            self.elf64_bar,
            height=24,
            font=("Consolas", 11),
            placeholder_text=f"Auto-detect or enter path (e.g. {DEFAULT_SOFTCONSOLE_GCC_BIN})",
        )
        self.ent_objcopy_path.pack(side="left", fill="x", expand=True, padx=(0, 4))
        self.ent_objcopy_path.bind(
            "<Return>", lambda e: self._refresh_objcopy_status(auto_fill=False, log_result=True), add="+"
        )
        self.ent_objcopy_path.bind(
            "<FocusOut>", lambda e: self._refresh_objcopy_status(auto_fill=False, log_result=False), add="+"
        )
        self._tip(
            self.ent_objcopy_path,
            "Path to RISC-V GNU objcopy executable OR toolchain 'bin' directory:\n"
            f"• Typical SoftConsole dir: {DEFAULT_SOFTCONSOLE_GCC_BIN}\n"
            "• Accepts either the 'bin' folder path or full '*objcopy.exe' file path.\n"
            "• Leave empty or click 'Auto' to auto-detect from OpenOCD / SoftConsole / PATH.",
        )

        self.btn_auto_objcopy = ctk.CTkButton(
            self.elf64_bar,
            text="Auto",
            width=48,
            height=24,
            fg_color="#37474F",
            hover_color="#263238",
            font=("Consolas", 11),
            command=self.auto_detect_objcopy,
        )
        self.btn_auto_objcopy.pack(side="left", padx=(0, 4))
        self._tip(self.btn_auto_objcopy, "Auto-detect RISC-V objcopy from SoftConsole / OpenOCD sibling folder / PATH")

        self.btn_browse_objcopy = ctk.CTkButton(
            self.elf64_bar,
            text="Browse",
            width=56,
            height=24,
            command=self.browse_objcopy,
        )
        self.btn_browse_objcopy.pack(side="left", padx=(0, 6))
        self._tip(self.btn_browse_objcopy, "Browse directly to riscv64-unknown-elf-objcopy.exe")

        self.objcopy_status_lbl = ctk.CTkLabel(
            self.elf64_bar,
            text=" ○ Not Checked ",
            font=("Consolas", 10, "bold"),
            fg_color="#2A2E33",
            text_color="#90A4AE",
            corner_radius=5,
            height=24,
        )
        self.objcopy_status_lbl.pack(side="left", padx=(0, 2))
        self._objcopy_badge_tip = self._tip(self.objcopy_status_lbl, "RISC-V objcopy resolution status")

        self.elf64_bar.grid_remove()
        self._update_target_mode_ui()

        # =====================================================================
        # BAR 2: SYMBOLS  |  LIVE SYNC  |  LAYOUT
        # =====================================================================
        mid_bar = ctk.CTkFrame(self, fg_color="transparent")
        mid_bar.pack(fill="x", padx=20, pady=3)

        # Group 2A: Firmware Symbols (.elf All-in-One | .map | .lst | Clear)
        sym_cap = self._make_capsule(mid_bar, "SYMBOLS", tag_color="#90CAF9")
        sym_cap.pack(side="left")

        btn_elf = ctk.CTkButton(
            sym_cap,
            text="Load .elf",
            width=72,
            height=btn_h,
            fg_color="#00695C",
            hover_color="#004D40",
            command=self.load_elf_file,
        )
        btn_elf.pack(side="left", padx=(0, 4), pady=4)
        self._tip(
            btn_elf,
            "All-in-One (Recommended): Loads RAM vars, functions, C lines, AND struct/pointer types from .elf (makes .map & .lst optional)",
        )

        self.elf_label = ctk.CTkLabel(sym_cap, text="Opt .elf", text_color="gray", font=("Consolas", 11))
        self.elf_label.pack(side="left", padx=(0, 8), pady=4)
        self._elf_tip = self._tip(self.elf_label, "Optional .elf not loaded")

        btn_map = ctk.CTkButton(sym_cap, text="Load .map", width=72, height=btn_h, command=self.load_map_file)
        btn_map.pack(side="left", padx=(0, 4), pady=4)
        self._tip(btn_map, "Classic linker .map: Loads global variable & function addresses (works standalone without .elf)")

        self.map_label = ctk.CTkLabel(sym_cap, text="No .map", text_color="gray", font=("Consolas", 11))
        self.map_label.pack(side="left", padx=(0, 8), pady=4)
        self._map_tip = self._tip(self.map_label, "No .map file loaded")

        btn_lst = ctk.CTkButton(
            sym_cap,
            text="Load .lst",
            width=70,
            height=btn_h,
            fg_color="#37474F",
            hover_color="#263238",
            command=self.load_lst_file,
        )
        btn_lst.pack(side="left", padx=(0, 4), pady=4)
        self._tip(btn_lst, "Optional objdump -S .lst: Adds interleaved assembly mnemonics & C line addresses")

        self.lst_label = ctk.CTkLabel(sym_cap, text="Opt .lst", text_color="gray", font=("Consolas", 11))
        self.lst_label.pack(side="left", padx=(0, 6), pady=4)
        self._lst_tip = self._tip(self.lst_label, "Optional .lst file not loaded")

        btn_clr_sym = ctk.CTkButton(
            sym_cap,
            text="✕",
            width=24,
            height=btn_h,
            fg_color="#424242",
            hover_color="#616161",
            command=self.clear_symbol_files,
        )
        btn_clr_sym.pack(side="left", padx=(0, 6), pady=4)
        self._tip(btn_clr_sym, "Clear all loaded symbol files (.elf / .map / .lst)")

        # Group 2C: Workspace Layout Geometry & Persistence (Far Right)
        layout_cap = self._make_capsule(mid_bar, "LAYOUT", tag_color="#B0BEC5")
        layout_cap.pack(side="right")

        btn_arrange = ctk.CTkButton(
            layout_cap,
            text="Arrange",
            width=62,
            height=btn_h,
            fg_color="#455A64",
            hover_color="#37474F",
            command=self.arrange_layout,
        )
        btn_arrange.pack(side="left", padx=(0, 4), pady=4)
        self._tip(btn_arrange, "Pack scattered or overlapping widgets neatly into the 2D grid")

        btn_load = ctk.CTkButton(
            layout_cap,
            text="Load",
            width=48,
            height=btn_h,
            fg_color="#555555",
            hover_color="#424242",
            command=self.load_layout,
        )
        btn_load.pack(side="left", padx=(0, 4), pady=4)
        self._tip(btn_load, "Restore dashboard widgets and 2D tile positions from JSON")

        btn_save = ctk.CTkButton(
            layout_cap,
            text="Save",
            width=48,
            height=btn_h,
            fg_color="#555555",
            hover_color="#424242",
            command=self.save_layout,
        )
        btn_save.pack(side="left", padx=(0, 5), pady=4)
        self._tip(btn_save, "Save current widgets, parameters, and 2D tile sizes/positions to JSON")

        sep_lay = ctk.CTkFrame(layout_cap, width=1, height=18, fg_color="#333333")
        sep_lay.pack(side="left", padx=(0, 5), pady=5)

        btn_del_all = ctk.CTkButton(
            layout_cap,
            text="Delete All",
            width=74,
            height=btn_h,
            fg_color="#C62828",
            hover_color="#B71C1C",
            command=self.delete_all_widgets,
        )
        btn_del_all.pack(side="left", padx=(0, 8), pady=4)
        self._tip(btn_del_all, "Remove all widgets from the workspace and disarm active triggers")

        # Group 2B: Live Target & Plot Synchronization (Middle-Right)
        sync_cap = self._make_capsule(mid_bar, "LIVE SYNC", tag_color="#4DD0E1")
        sync_cap.pack(side="right", padx=(0, 8))

        self.btn_read_all = ctk.CTkButton(
            sync_cap,
            text="Read All",
            width=68,
            height=btn_h,
            fg_color="#1565C0",
            hover_color="#0D47A1",
            command=self.read_all_widgets,
        )
        self.btn_read_all.pack(side="left", padx=(0, 5), pady=4)
        self._tip(
            self.btn_read_all,
            "One-shot batch read of all Read Var, Alive Light, and Mem Plotter widgets with micro-halt slicing",
        )

        self.sw_read_all_auto = ctk.CTkSwitch(
            sync_cap,
            text="Auto",
            variable=self.read_all_auto,
            width=54,
            switch_width=32,
            switch_height=16,
            progress_color="#00C853",
            font=("Consolas", 11),
            command=self.toggle_read_all_auto,
        )
        self.sw_read_all_auto.pack(side="left", padx=(2, 4), pady=4)
        self._tip(
            self.sw_read_all_auto,
            "Periodic global Read All (min 250 ms, default 1000 ms).\n"
            "Caution: Halts non-SBA cores briefly each cycle; avoid FIFO/clear-on-read registers and tight WDTs.",
        )

        self.ent_read_all_ms = ctk.CTkEntry(
            sync_cap,
            textvariable=self.read_all_interval,
            width=48,
            height=btn_h,
            justify="center",
            font=("Consolas", 11),
        )
        self.ent_read_all_ms.pack(side="left", padx=(0, 2), pady=4)
        self.ent_read_all_ms.bind("<Return>", lambda e: self._sanitize_read_all_interval(log_clamp=True))
        self.ent_read_all_ms.bind("<FocusOut>", lambda e: self._sanitize_read_all_interval(log_clamp=True))
        self._tip(self.ent_read_all_ms, "Global Read All Auto-Poll period in ms (clamped to 250..60000 ms)")

        ctk.CTkLabel(sync_cap, text="ms", font=("Consolas", 11), text_color="#B0BEC5").pack(
            side="left", padx=(0, 6), pady=4
        )

        sep_sync = ctk.CTkFrame(sync_cap, width=1, height=18, fg_color="#333333")
        sep_sync.pack(side="left", padx=(0, 6), pady=5)

        btn_sync = ctk.CTkButton(
            sync_cap,
            text="Sync Target",
            width=88,
            height=btn_h,
            fg_color="#00838F",
            hover_color="#006064",
            command=self.sync_write_widgets,
        )
        btn_sync.pack(side="left", padx=(0, 5), pady=4)
        self._tip(btn_sync, "Read live target RAM values into write widgets (Slider, Enum, ROI)")

        btn_align = ctk.CTkButton(
            sync_cap,
            text="Align Plots",
            width=78,
            height=btn_h,
            fg_color="#0277BD",
            hover_color="#01579B",
            command=self.align_read_plots,
        )
        btn_align.pack(side="left", padx=(0, 8), pady=4)
        self._tip(btn_align, "Align active Auto-Poll Read plots on the X-axis and poll together in one halt")

        # =====================================================================
        # BAR 3: WIDGET PALETTE GROUPED BY ROLE (MONITOR | WRITE / TUNE | BREAKPOINTS)
        # =====================================================================
        palette_bar = ctk.CTkFrame(self, fg_color="transparent")
        palette_bar.pack(fill="x", padx=20, pady=(3, 6))

        # Group 3A: Passive Telemetry / Read-Only Monitors
        mon_cap = self._make_capsule(palette_bar, "MONITOR", tag_color="#64B5F6", border_color="#283B4A")
        mon_cap.pack(side="left")

        b_read = ctk.CTkButton(
            mon_cap, text="+ Read Var", width=80, height=btn_h, fg_color="#0277BD", hover_color="#01579B",
            command=lambda: ReadMonitor(self.scrollable_frame, self),
        )
        b_read.pack(side="left", padx=(0, 5), pady=4)
        self._tip(b_read, "Read single variable with fixed-point scaling, bitfields, and live plot")

        b_plot = ctk.CTkButton(
            mon_cap, text="+ Mem Plotter", width=92, height=btn_h, fg_color="#8E24AA", hover_color="#6A1B9A",
            command=lambda: MemBlockPlotter(self.scrollable_frame, self),
        )
        b_plot.pack(side="left", padx=(0, 5), pady=4)
        self._tip(b_plot, "Dump and plot contiguous RAM arrays as histogram bars or waveforms")

        b_alive = ctk.CTkButton(
            mon_cap, text="+ Alive Light", width=84, height=btn_h, fg_color="#FBC02D", hover_color="#F9A825",
            text_color="black", command=lambda: AliveLightWidget(self.scrollable_frame, self),
        )
        b_alive.pack(side="left", padx=(0, 8), pady=4)
        self._tip(b_alive, "Boolean/heartbeat status indicator lamp (non-zero = TRUE)")

        # Group 3B: Active Target Memory Writers / Tuners
        wrt_cap = self._make_capsule(palette_bar, "WRITE / TUNE", tag_color="#81C784", border_color="#263E2A")
        wrt_cap.pack(side="left", padx=8)

        b_slider = ctk.CTkButton(
            wrt_cap, text="+ Slider", width=68, height=btn_h, fg_color="#2E7D32", hover_color="#1B5E20",
            command=lambda: VarSlider(self.scrollable_frame, self),
        )
        b_slider.pack(side="left", padx=(0, 5), pady=4)
        self._tip(b_slider, "Debounced continuous numeric write slider")

        b_enum = ctk.CTkButton(
            wrt_cap, text="+ Enum", width=64, height=btn_h, fg_color="#3F51B5", hover_color="#303F9F",
            command=lambda: EnumSelectorWidget(self.scrollable_frame, self),
        )
        b_enum.pack(side="left", padx=(0, 5), pady=4)
        self._tip(b_enum, "Discrete mode/choice segmented button writer (ints or floats)")

        b_roi = ctk.CTkButton(
            wrt_cap, text="+ ROI", width=58, height=btn_h, fg_color="#00ACC1", hover_color="#00838F",
            text_color="black", command=lambda: RoiCropWidget(self.scrollable_frame, self),
        )
        b_roi.pack(side="left", padx=(0, 5), pady=4)
        self._tip(b_roi, "Interactive 2D rectangular region selector with linear formula outputs")

        b_loader = ctk.CTkButton(
            wrt_cap, text="+ Mem Loader", width=88, height=btn_h, fg_color="#F57C00", hover_color="#E65100",
            command=lambda: MemFileLoader(self.scrollable_frame, self),
        )
        b_loader.pack(side="left", padx=(0, 8), pady=4)
        self._tip(b_loader, "Batch-upload .hex/.dat/.txt buffer data into target RAM")

        # Group 3C: Hardware Breakpoints & Watchpoints (CPU Halting)
        bp_cap = self._make_capsule(palette_bar, "BREAKPOINTS", tag_color="#FF8A65", border_color="#4A2C23")
        bp_cap.pack(side="left")

        b_bpf = ctk.CTkButton(
            bp_cap, text="+ Func", width=62, height=btn_h, fg_color="#00838F", hover_color="#006064",
            command=lambda: BreakOnFuncWidget(self.scrollable_frame, self),
        )
        b_bpf.pack(side="left", padx=(0, 5), pady=4)
        self._tip(b_bpf, "Hardware execution breakpoint on C function entry (.map)")

        b_bpl = ctk.CTkButton(
            bp_cap, text="+ Line", width=62, height=btn_h, fg_color="#00695C", hover_color="#004D40",
            command=lambda: BreakOnLineWidget(self.scrollable_frame, self),
        )
        b_bpl.pack(side="left", padx=(0, 5), pady=4)
        self._tip(b_bpl, "Hardware execution breakpoint on source file:line (.lst)")

        b_bpv = ctk.CTkButton(
            bp_cap, text="+ Var", width=60, height=btn_h, fg_color="#D84315", hover_color="#BF360C",
            command=lambda: BreakOnVarWidget(self.scrollable_frame, self),
        )
        b_bpv.pack(side="left", padx=(0, 8), pady=4)
        self._tip(b_bpv, "Hardware data watchpoint on variable read/write/access (.map)")

        # =====================================================================
        # 2D WIDGET WORKSPACE, LOG CONSOLE & FOOTER
        # =====================================================================
        self.scrollable_frame = ctk.CTkScrollableFrame(self, corner_radius=10)
        self.scrollable_frame.pack(side="top", fill="both", expand=True, padx=20, pady=4)

        self.log_text = ctk.CTkTextbox(self, height=100, state="disabled", font=("Consolas", 12))
        self.log_text.pack(pady=(10, 4), padx=20, fill="x")

        footer_frame = ctk.CTkFrame(self, fg_color="transparent")
        footer_frame.pack(fill="x", padx=20, pady=(0, 8))

        author_lbl = ctk.CTkLabel(
            footer_frame,
            text="RISC-V Live Tuner & Telemetry Dashboard  |  Developed by Leonardo Di Carlo",
            font=("Consolas", 11),
            text_color="#777777",
            anchor="w",
        )
        author_lbl.pack(side="left")

        # Optional Diagnostic Logger Controls (right side of footer, OFF by default)
        self.btn_open_dbg_log = ctk.CTkButton(
            footer_frame,
            text="Open Log",
            width=68,
            height=20,
            font=("Consolas", 10),
            fg_color="#37474F",
            hover_color="#455A64",
            state="normal" if debug_logger.log_filepath else "disabled",
            command=self._open_debug_log_file,
        )
        self.btn_open_dbg_log.pack(side="right", padx=(4, 0))
        self._tip(self.btn_open_dbg_log, "Open the active diagnostic .log file in your default editor")

        self.dbg_log_level_var = ctk.StringVar(
            value="Verbose TCL" if debug_logger.verbose_tcl else "Standard"
        )
        self.dbg_log_level_menu = ctk.CTkOptionMenu(
            footer_frame,
            variable=self.dbg_log_level_var,
            values=["Standard", "Verbose TCL"],
            width=104,
            height=20,
            font=("Consolas", 10),
            fg_color="#263238",
            button_color="#37474F",
            command=self._on_debug_log_level_changed,
        )
        self.dbg_log_level_menu.pack(side="right", padx=(4, 2))
        self._tip(
            self.dbg_log_level_menu,
            "Diagnostic Log Verbosity:\n"
            "• Standard: OpenOCD launch argv/cwd, console output, ELF segments, control TCL & errors (polls coalesced).\n"
            "• Verbose TCL: Logs every raw TX/RX packet on port 6666.",
        )

        self.dbg_log_enabled_var = ctk.BooleanVar(value=debug_logger.enabled)
        self.sw_dbg_log = ctk.CTkSwitch(
            footer_frame,
            text="Debug Log",
            variable=self.dbg_log_enabled_var,
            width=86,
            switch_width=30,
            switch_height=15,
            progress_color="#00ACC1",
            font=("Consolas", 10),
            text_color="#90A4AE",
            command=self._toggle_debug_logger,
        )
        self.sw_dbg_log.pack(side="right", padx=(0, 4))
        self._tip(
            self.sw_dbg_log,
            "Optional file logger (./logs/ocd_debug_*.log). OFF by default for zero polling overhead.",
        )

    def _cancel_sync_plot_timer(self):
        if self._sync_plot_timer is not None:
            try:
                self.after_cancel(self._sync_plot_timer)
            except Exception:
                pass
            self._sync_plot_timer = None

    def _cancel_read_all_timer(self):
        if self._read_all_timer is not None:
            try:
                self.after_cancel(self._read_all_timer)
            except Exception:
                pass
            self._read_all_timer = None

    def disable_all_auto_poll(self):
        """Disables global Read All Auto, aligned plot timers, and per-widget Auto Poll immediately."""
        self._cancel_sync_plot_timer()
        self._cancel_read_all_timer()
        if self.read_all_auto.get():
            self.read_all_auto.set(False)
        for widget in self.scrollable_frame.winfo_children():
            try:
                if hasattr(widget, "_plot_synced"):
                    widget._plot_synced = False
                    widget._sync_gen = getattr(widget, "_sync_gen", 0) + 1
                if hasattr(widget, "cancel_poll_timer"):
                    widget.cancel_poll_timer()
                if hasattr(widget, "auto_poll") and widget.auto_poll.get():
                    widget.auto_poll.set(False)
                    if isinstance(widget, AliveLightWidget):
                        widget.toggle_poll()
            except Exception:
                pass

    def stop_all_activity(self):
        """Flushes queued JTAG threads, stops all auto-polling, and disarms breakpoint timers."""
        self.abort_transfers = True
        self.target_halted_at_bp = False
        self.disable_all_auto_poll()
        for widget in self.scrollable_frame.winfo_children():
            if hasattr(widget, "is_armed") and widget.is_armed:
                widget.is_armed = False
                widget.is_halted_here = False
                if hasattr(widget, "arm_btn"):
                    widget.arm_btn.configure(text="Arm Breakpoint", fg_color="#00838F", hover_color="#006064")
                if hasattr(widget, "_set_halt_action_buttons"):
                    widget._set_halt_action_buttons(False)
                elif hasattr(widget, "resume_btn"):
                    widget.resume_btn.configure(state="disabled")
                if hasattr(widget, "status_lbl"):
                    widget.status_lbl.configure(text="Status: Disarmed", text_color="gray")

    # --- 2D WORKSPACE AUTO-ARRANGE ---
    def arrange_layout(self):
        """Packs all active widgets neatly into the 2D grid while preserving sizes and visual order."""
        tiles = [
            w for w in self.scrollable_frame.winfo_children()
            if isinstance(w, BaseWidget) and w.winfo_exists()
        ]
        if not tiles:
            self.log_msg("Arrange Layout: No widgets on the workspace.")
            return

        # Group roughly aligned horizontal rows (within 50px Y) so left-to-right order is preserved
        by_y = sorted(tiles, key=lambda w: (w._tile_y, w._tile_x))
        ordered_tiles = []
        current_band = [by_y[0]]
        band_anchor_y = by_y[0]._tile_y

        for w in by_y[1:]:
            if abs(w._tile_y - band_anchor_y) <= 50:
                current_band.append(w)
            else:
                ordered_tiles.extend(sorted(current_band, key=lambda t: t._tile_x))
                current_band = [w]
                band_anchor_y = w._tile_y
        ordered_tiles.extend(sorted(current_band, key=lambda t: t._tile_x))

        self.scrollable_frame.update_idletasks()
        placed = []
        for w in ordered_tiles:
            nx, ny = w._find_first_free_spot(placed)
            w._tile_x = int(nx)
            w._tile_y = int(ny)
            w.place(x=w._tile_x, y=w._tile_y)
            w._lift_handles()
            placed.append(w)

        placed[-1]._update_canvas_height(allow_shrink=True)
        p_canvas = placed[-1]._get_workspace_canvas()
        if p_canvas is not None and p_canvas.winfo_exists():
            p_canvas.yview_moveto(0.0)

        self.log_msg(f"Arranged {len(placed)} widget(s) neatly onto the 2D grid.")

    def delete_all_widgets(self):
        """Removes all widgets from the workspace after confirmation and cleans up timers/triggers."""
        tiles = [
            w for w in self.scrollable_frame.winfo_children()
            if isinstance(w, BaseWidget) and w.winfo_exists()
        ]
        if not tiles:
            self.log_msg("Delete All: Workspace is already empty.")
            return

        armed_bps = [w for w in tiles if getattr(w, "is_armed", False)]
        any_halted = self.target_halted_at_bp or any(getattr(w, "is_halted_here", False) for w in tiles)
        is_detached = getattr(self, "session_detached", False)

        resume_cpu_after = False
        clear_hw_triggers = False

        if any_halted and not is_detached:
            ans = messagebox.askyesnocancel(
                "Delete All Widgets — Target Currently Halted",
                f"Remove all {len(tiles)} widget(s) from the workspace?\n\n"
                "The target CPU is currently HALTED at a breakpoint:\n"
                "• YES: Delete all widgets, disarm hardware triggers, and RESUME CPU.\n"
                "• NO: Delete all widgets and disarm triggers, leaving CPU HALTED.\n"
                "• CANCEL: Keep current workspace.",
            )
            if ans is None:
                return
            resume_cpu_after = bool(ans)
            clear_hw_triggers = True
        else:
            bp_note = (
                f"\n\n({len(armed_bps)} armed hardware trigger(s) will also be disarmed on the target.)"
                if (armed_bps and not is_detached)
                else ""
            )
            ok = messagebox.askyesno(
                "Delete All Widgets",
                f"Remove all {len(tiles)} widget(s) from the workspace?\n\n"
                f"Unsaved widget configurations and positions will be lost.{bp_note}",
            )
            if not ok:
                return
            clear_hw_triggers = bool(armed_bps) and not is_detached

        # 1. Stop polling loops and widget-local timers before destroying tiles
        self.stop_all_activity()
        if is_detached and getattr(self, "detached_context", None):
            self.detached_context["armed_bps"] = []

        for w in tiles:
            for t_attr in ("slider_timer", "_debounce_timer", "_bf_count_timer", "_poll_timer", "_flash_timer"):
                tid = getattr(w, t_attr, None)
                if tid is not None:
                    try:
                        w.after_cancel(tid)
                    except Exception:
                        pass
                    setattr(w, t_attr, None)
            if hasattr(w, "fig"):
                try:
                    w.fig.clear()
                except Exception:
                    pass

        # 2. Destroy all workspace widgets and reset canvas scroll region to top
        for widget in list(self.scrollable_frame.winfo_children()):
            widget.destroy()

        if hasattr(self.scrollable_frame, "_tile_spacer"):
            self.scrollable_frame._tile_spacer = None
            self.scrollable_frame._tile_spacer_h = 0

        p_canvas = getattr(self.scrollable_frame, "_parent_canvas", None)
        if p_canvas is not None and p_canvas.winfo_exists():
            vp_h = max(100, p_canvas.winfo_height())
            vp_w = max(100, p_canvas.winfo_width())
            win_id = getattr(self.scrollable_frame, "_create_window_id", None)
            if win_id is not None:
                p_canvas.itemconfigure(win_id, height=vp_h)
            p_canvas.configure(scrollregion=(0, 0, vp_w, vp_h))
            p_canvas.yview_moveto(0.0)

        self.abort_transfers = False
        self.log_msg(f"Cleared workspace: deleted {len(tiles)} widget(s).")

        # 3. Cleanly disarm any active hardware triggers in OpenOCD so target never halts on orphaned triggers
        if clear_hw_triggers or resume_cpu_after:
            def _cleanup_hw_triggers():
                with self.jtag_lock:
                    try:
                        with OpenOCDSession(timeout=2.0) as ocd:
                            state = (ocd.send("[target current] curstate") or "").strip().lower()
                            was_running = "running" in state
                            if was_running:
                                ocd.send("halt; wait_halt")
                            clear_all_ocd_triggers(ocd)
                            if was_running or resume_cpu_after:
                                ocd.send("resume")
                        tail = "and resumed CPU." if resume_cpu_after else "on target."
                        self.after(0, lambda: self.log_msg(f"Disarmed active hardware triggers {tail}"))
                    except Exception as e:
                        self.after(0, lambda err=str(e): self.log_msg(f"Trigger cleanup note: {err}"))

            threading.Thread(target=_cleanup_hw_triggers, daemon=True).start()

# --- PLOT X-AXIS ALIGNMENT & SINGLE-HALT LOCKSTEP POLLING ---
    def align_read_plots(self):
        """Aligns newer active ReadMonitor plots to the oldest running master plot and locks their polling tick."""
        if self.read_all_auto.get():
            self._cancel_read_all_timer()
            self.read_all_auto.set(False)
            self.log_msg("Align Plots: Paused global 'Read All Auto' so aligned plots own the polling loop.")

        self.abort_transfers = False

        raw_candidates = [
            w for w in self.scrollable_frame.winfo_children()
            if isinstance(w, ReadMonitor)
            and w.winfo_exists()
            and w.show_plot.get()
            and w.auto_poll.get()
        ]

        candidates = []
        for w in raw_candidates:
            name = w.var_name.get()
            plan, err_msg = w.resolve_address_plan(name)
            if plan:
                candidates.append(w)
            else:
                w.show_special_status("ERR", "#FF5252")
                w.auto_poll.set(False)
                w._plot_synced = False
                w.cancel_poll_timer()
                self.log_msg(f"Align Plots Skip: {err_msg or f'{name!r} is invalid.'}")

        if len(candidates) < 2:
            self.log_msg("Align Plots: Enable both 'Plot' and 'Auto' on at least two valid Read Var widgets first.")
            return

        self._cancel_sync_plot_timer()

        synced_existing = [w for w in candidates if w._plot_synced and len(w.y_data) > 0]
        if synced_existing:
            master = min(synced_existing, key=lambda w: w._poll_start_time)
        else:
            master = min(candidates, key=lambda w: w._poll_start_time)

        buf_sz = master.get_buffer_capacity()
        interval = master.get_poll_interval_ms()
        master_x = list(master.x_data)
        master_sample_idx = master._sample_idx

        newly_aligned = 0
        for w in candidates:
            w.cancel_poll_timer()
            w._sync_gen += 1

            if w is master or (w._plot_synced and list(w.x_data) == master_x):
                w._plot_synced = True
                if w.y_data.maxlen != buf_sz:
                    w.plot_buffer_size.set(str(buf_sz))
                    w.x_data = deque(w.x_data, maxlen=buf_sz)
                    w.y_data = deque(w.y_data, maxlen=buf_sz)
                w.poll_interval.set(str(interval))
                w.update_plot_visuals()
            else:
                w.plot_buffer_size.set(str(buf_sz))
                w.poll_interval.set(str(interval))
                w.x_data = deque(master_x, maxlen=buf_sz)
                w.y_data = deque([float("nan")] * len(master_x), maxlen=buf_sz)
                w._sample_idx = master_sample_idx
                w._plot_synced = True
                w.update_plot_visuals()
                newly_aligned += 1

        self._sync_plot_interval = interval
        self.log_msg(
            f"Aligned {len(candidates)} plots ({newly_aligned} newly joined) to master "
            f"'{master.var_name.get()}' at X={master_sample_idx} ({interval} ms, buffer={buf_sz})."
        )
        self._run_synced_plot_tick()

    # --- REFRESH-TIME SAFETY GUARD & BATCH READ / AUTO-POLL ENGINE ---
    MAX_READS_PER_HALT = 16          # Max scalar commands before brief firmware resume breather
    MAX_WORDS_PER_SLICE = 128        # Max 8/16/32-bit words read in a single halt window
    MAX_HALT_SLICE_MS = 45.0         # Max wall-clock ms to hold a running CPU halted per slice
    HALT_BREATHER_S = 0.003          # 3 ms CPU execution window between micro-halt slices
    MAX_SAFE_BATCH_WORDS = 1024      # Confirmation threshold for huge manual 'Read All' dumps
    MAX_AUTO_PLOTTER_WORDS = 256     # Safe per-plotter word cap during continuous 'Read All Auto'
    MIN_READ_ALL_AUTO_MS = 250       # Hard floor (4 Hz max) for workspace-wide 'Read All Auto'
    MAX_JTAG_DUTY_MS_PER_SEC = 650   # Max cumulative JTAG busy ms per 1s rolling window (65%)

    def _sanitize_read_all_interval(self, log_clamp: bool = False) -> int:
        raw = self.read_all_interval.get().strip()
        try:
            val = int(raw)
        except ValueError:
            self.read_all_interval.set("1000")
            if log_clamp:
                self.log_msg("Read All Auto: Invalid period — reset to safe default 1000 ms.")
            return 1000

        if val < self.MIN_READ_ALL_AUTO_MS:
            self.read_all_interval.set(str(self.MIN_READ_ALL_AUTO_MS))
            if log_clamp:
                self.log_msg(
                    f"[Refresh Guard] Clamped Read All Auto period to {self.MIN_READ_ALL_AUTO_MS} ms minimum "
                    "to prevent JTAG bus saturation and CPU starvation."
                )
            return self.MIN_READ_ALL_AUTO_MS

        if val > 60000:
            self.read_all_interval.set("60000")
            return 60000
        return val

    def toggle_read_all_auto(self):
        """Enables/disables periodic global Read All with explicit hardware usage warnings and safeguards."""
        if not self.read_all_auto.get():
            self._cancel_read_all_timer()
            self._read_all_fail_streak = 0
            self._read_all_overrun_streak = 0
            self.log_msg("Read All Auto-Poll stopped.")
            return

        if getattr(self, "session_detached", False):
            self.read_all_auto.set(False)
            self.log_msg("Read All Auto blocked: OpenOCD session is detached. Click 'Resume Session' first.")
            return

        if self.target_halted_at_bp:
            self.read_all_auto.set(False)
            self.log_msg("Read All Auto blocked: Target is currently halted at a breakpoint (use one-shot 'Read All').")
            return

        monitors = [
            w for w in self.scrollable_frame.winfo_children()
            if w.winfo_exists() and isinstance(w, (ReadMonitor, AliveLightWidget, MemBlockPlotter))
        ]
        if not monitors:
            self.read_all_auto.set(False)
            self.log_msg("Read All Auto: Add at least one Read Var, Alive Light, or Mem Plotter widget first.")
            return

        interval_ms = self._sanitize_read_all_interval(log_clamp=True)

        # 1. Explicit Usage Limitations Confirmation (first enable per session, or whenever < 500 ms)
        if not self._read_all_warned_once or interval_ms < 500:
            rate_warn = (
                f"\n⚠ Fast global rate selected ({interval_ms} ms): 1000 ms+ is recommended for real-time loops.\n"
                if interval_ms < 500
                else ""
            )
            ok = messagebox.askokcancel(
                "Read All Auto-Poll — Target Usage Limitations",
                "Enabling global Read All Auto-Poll will periodically halt, read, and resume the target CPU.\n"
                f"{rate_warn}\n"
                "PLEASE VERIFY BEFORE CONTINUING:\n"
                "1. CPU Micro-Stutters (Non-SBA Cores): On PolarFire Mi-V, memory reads execute via the "
                "Debug Program Buffer and briefly pause PWM/PID/ISR loops each cycle.\n"
                "2. Hardware Watchdogs (WDT): Ensure your WDT timeout has sufficient margin for periodic micro-halts.\n"
                "3. Peripheral Side-Effects: Do NOT poll clear-on-read status registers or hardware FIFOs.\n"
                "4. Multi-Slice Snapshots: Large batches slice across 3 ms breathers and are not single-cycle coherent "
                "(use Breakpoints for cycle-exact freeze-frames).\n\n"
                f"Start Read All Auto-Poll at {interval_ms} ms?",
            )
            if not ok:
                self.read_all_auto.set(False)
                return
            self._read_all_warned_once = True

        # 2. Heavy MemBlockPlotter Guard (> 256 words)
        heavy_plotters = []
        for w in monitors:
            if isinstance(w, MemBlockPlotter):
                try:
                    cnt = max(1, int(w.word_count.get()))
                except ValueError:
                    cnt = 64
                if cnt > self.MAX_AUTO_PLOTTER_WORDS:
                    heavy_plotters.append((w.base_addr.get().strip() or "Plotter", cnt))

        self._read_all_allow_heavy_plotters = False
        self._read_all_skipped_plotters_logged.clear()

        if heavy_plotters:
            desc = ", ".join(f"{nm} ({c}w)" for nm, c in heavy_plotters[:3])
            choice = messagebox.askyesnocancel(
                "Heavy Mem Plotter Detected — Protect Real-Time Loop?",
                f"Large Mem Plotter dump(s) detected: {desc}.\n\n"
                "Polling large memory arrays continuously can saturate JTAG bandwidth and increase CPU halt jitter.\n\n"
                f"• YES (Recommended): Skip Mem Plotters > {self.MAX_AUTO_PLOTTER_WORDS} words during automatic ticks "
                "(poll scalar variables & small buffers only).\n"
                "• NO: Include all Mem Plotters anyway (sliced into 128-word micro-halts).\n"
                "• CANCEL: Abort Read All Auto-Poll.",
            )
            if choice is None:
                self.read_all_auto.set(False)
                return
            self._read_all_allow_heavy_plotters = not bool(choice)

        # 3. Consolidate any active individual widget Auto-Poll / Aligned-Plot timers to prevent double halts
        self._cancel_sync_plot_timer()
        paused_indep = 0
        for w in monitors:
            if hasattr(w, "_plot_synced") and w._plot_synced:
                w._plot_synced = False
                w._sync_gen += 1
            if hasattr(w, "cancel_poll_timer"):
                w.cancel_poll_timer()
            if hasattr(w, "auto_poll") and w.auto_poll.get():
                w.auto_poll.set(False)
                paused_indep += 1

        if paused_indep:
            self.log_msg(
                f"[Read All Auto] Consolidated {paused_indep} individual Auto-Poll widget(s) into the unified batch loop."
            )

        self.abort_transfers = False
        self._read_all_fail_streak = 0
        self._read_all_overrun_streak = 0
        self.log_msg(
            f"[Read All Auto] Active @ {interval_ms} ms (micro-halt guard: <={self.MAX_READS_PER_HALT} reads / "
            f"<={self.MAX_WORDS_PER_SLICE} words / <={int(self.MAX_HALT_SLICE_MS)} ms per halt)."
        )
        self._run_read_all_auto_tick()

    def _run_read_all_auto_tick(self):
        self._read_all_timer = None
        if not self.read_all_auto.get() or self.abort_transfers or getattr(self, "session_detached", False):
            return
        if self.target_halted_at_bp:
            self.read_all_auto.set(False)
            return
        if self._read_all_busy:
            # Natural backpressure: never stack overlapping batch threads
            self._read_all_timer = self.after(self._sanitize_read_all_interval(), self._run_read_all_auto_tick)
            return
        self.read_all_widgets(from_auto_tick=True)

    def _record_jtag_busy_window(self, jtag_ms: float):
        """Tracks rolling 1-second cumulative JTAG lock/halt time on the GUI thread."""
        now = time.monotonic()
        self._jtag_busy_history.append((now, max(0.0, float(jtag_ms))))
        cutoff = now - 1.0
        while self._jtag_busy_history and self._jtag_busy_history[0][0] < cutoff:
            self._jtag_busy_history.popleft()

        if (now - self._last_global_throttle_ts) < 2.0 or len(self._jtag_busy_history) < 3:
            return

        span_s = now - self._jtag_busy_history[0][0]
        if span_s < 0.75:
            return

        busy_ms_per_sec = sum(ms for _, ms in self._jtag_busy_history) / max(0.75, span_s)
        if busy_ms_per_sec <= self.MAX_JTAG_DUTY_MS_PER_SEC:
            return

        active_pollers = [
            w for w in self.scrollable_frame.winfo_children()
            if w.winfo_exists() and hasattr(w, "auto_poll") and w.auto_poll.get()
        ]
        scaled_any = False

        if self.read_all_auto.get():
            cur_ra = self._sanitize_read_all_interval()
            new_ra = min(60000, max(cur_ra + 100, int(math.ceil((cur_ra * 1.5) / 50.0) * 50)))
            self.read_all_interval.set(str(new_ra))
            scaled_any = True

        for w in active_pollers:
            try:
                cur_ms = max(50, int(w.poll_interval.get()))
            except ValueError:
                cur_ms = 500
            new_ms = min(10000, max(cur_ms + 50, int(math.ceil((cur_ms * 1.5) / 50.0) * 50)))
            w.poll_interval.set(str(new_ms))
            scaled_any = True

        if not scaled_any:
            return

        self._last_global_throttle_ts = now
        if self._sync_plot_timer is not None or self._sync_plot_busy:
            self._sync_plot_interval = min(
                10000,
                max(self._sync_plot_interval + 50, int(math.ceil((self._sync_plot_interval * 1.5) / 50.0) * 50)),
            )

        self.log_msg(
            f"[Refresh Guard] High aggregate JTAG load ({busy_ms_per_sec:.0f} ms/s > 65% bus time). "
            "Auto-scaled active poll period(s) by 1.5x to protect target CPU."
        )

    def notify_auto_poll_started(self, widget):
        """Warns if individual widget Auto-Poll is turned on alongside global Read All Auto or >6 widgets."""
        widget._fail_streak = 0
        widget._overrun_streak = 0
        if self.read_all_auto.get():
            self.log_msg(
                "[Refresh Guard] Note: Global 'Read All Auto' is already active — running individual widget "
                "Auto-Poll simultaneously adds extra CPU halts."
            )
            return
        indep_pollers = [
            w for w in self.scrollable_frame.winfo_children()
            if w.winfo_exists()
            and hasattr(w, "auto_poll")
            and w.auto_poll.get()
            and not getattr(w, "_plot_synced", False)
        ]
        if len(indep_pollers) > 6:
            self.log_msg(
                f"[Refresh Guard] {len(indep_pollers)} independent Auto-Poll widgets active "
                "(each halts CPU separately). Tip: Use 'Read All + Auto' or 'Align Plots' to batch reads."
            )

    def record_refresh_metrics(
        self, widget, label: str, interval_ms: int, cycle_ms: float, jtag_ms: float, success: bool
    ):
        """Evaluates single-widget refresh health, auto-throttling overruns and pausing dead links."""
        if not widget.winfo_exists():
            return

        self._record_jtag_busy_window(jtag_ms)

        if not success:
            streak = getattr(widget, "_fail_streak", 0) + 1
            widget._fail_streak = streak
            if streak >= 3 and hasattr(widget, "auto_poll") and widget.auto_poll.get():
                widget._fail_streak = 0
                widget.auto_poll.set(False)
                if hasattr(widget, "cancel_poll_timer"):
                    widget.cancel_poll_timer()
                if isinstance(widget, AliveLightWidget):
                    widget.set_error("Comm Error")
                elif hasattr(widget, "value_label"):
                    widget.value_label.configure(text="ERR")
                self.log_msg(
                    f"[Refresh Guard] Paused Auto-Poll on '{label}' after 3 consecutive JTAG read failures."
                )
            return

        widget._fail_streak = 0
        if not (hasattr(widget, "auto_poll") and widget.auto_poll.get()):
            widget._overrun_streak = 0
            return

        if cycle_ms > 0.80 * interval_ms:
            ostreak = getattr(widget, "_overrun_streak", 0) + 1
            widget._overrun_streak = ostreak
            if ostreak >= 3:
                widget._overrun_streak = 0
                new_ms = min(10000, max(interval_ms + 50, int(math.ceil((cycle_ms / 0.45) / 50.0) * 50)))
                widget.poll_interval.set(str(new_ms))
                self.log_msg(
                    f"[Refresh Guard] '{label}' refresh took {cycle_ms:.0f} ms (>{interval_ms} ms budget). "
                    f"Auto-throttled poll period to {new_ms} ms to prevent JTAG saturation."
                )
        else:
            widget._overrun_streak = 0

    def read_all_widgets(self, halted_only: bool = False, silent: bool = False, from_auto_tick: bool = False):
        """Reads all ReadMonitor, AliveLight, and MemBlockPlotter widgets with micro-halt slicing."""
        quiet_ok = silent or from_auto_tick

        if getattr(self, "session_detached", False):
            if from_auto_tick:
                self.read_all_auto.set(False)
                self._cancel_read_all_timer()
            if not silent:
                self.log_msg("Read All blocked: OpenOCD session is detached. Click 'Resume Session' first.")
            return

        if self._read_all_busy:
            if not quiet_ok:
                self.log_msg("Read All: A batch read is already in progress.")
            return

        if not halted_only and not quiet_ok:
            self.abort_transfers = False

        read_widgets = [
            w for w in self.scrollable_frame.winfo_children()
            if w.winfo_exists() and isinstance(w, (ReadMonitor, AliveLightWidget, MemBlockPlotter))
        ]
        if not read_widgets:
            if from_auto_tick:
                self.read_all_auto.set(False)
                self._cancel_read_all_timer()
                self.log_msg("Read All Auto stopped: No monitor widgets remaining on the workspace.")
            elif not silent:
                self.log_msg("Read All: No Read Var, Alive Light, or Mem Plotter widgets on the workspace.")
            return

        unique_keys = []
        seen = set()
        widget_jobs = []
        total_words = 0

        for w in read_widgets:
            if isinstance(w, ReadMonitor):
                raw_name = w.var_name.get()
                eb = w._get_elem_bytes()
                plan, err_msg = w.resolve_address_plan(raw_name, elem_bytes=eb)
                if not plan:
                    w.show_special_status("ERR", "#FF5252")
                    w.auto_poll.set(False)
                    w._plot_synced = False
                    w.cancel_poll_timer()
                    if not quiet_ok:
                        self.log_msg(err_msg or f"Read All Skip: '{raw_name}' is invalid.")
                    continue
                cmd = "mdb" if eb == 1 else ("mdh" if eb == 2 else "mdw")
                if plan["is_static"]:
                    if eb > 1 and (int(plan["static_addr"], 16) % eb) != 0:
                        w.show_special_status("ALIGN", "#FFB74D")
                        continue
                    key = ("scalar", plan["static_addr"], cmd, 1)
                    widget_jobs.append((w, "read", key, w._sync_gen))
                    if key not in seen:
                        seen.add(key)
                        unique_keys.append(key)
                        total_words += 1
                else:
                    key = ("dyn_ptr", id(w), cmd, eb, plan)
                    widget_jobs.append((w, "read_ptr", key, w._sync_gen))
                    unique_keys.append(key)
                    total_words += 2

            elif isinstance(w, AliveLightWidget):
                raw_name = w.var_name.get()
                addr, err_msg = (
                    w.resolve_target_addr(raw_name)
                    if hasattr(w, "resolve_target_addr")
                    else (w.get_resolved_addr(raw_name), None)
                )
                if not addr:
                    w.set_error("Invalid Address")
                    w.auto_poll.set(False)
                    if hasattr(w, "cancel_poll_timer"):
                        w.cancel_poll_timer()
                    if not quiet_ok:
                        self.log_msg(err_msg or f"Read All Skip: '{raw_name}' is invalid.")
                    continue
                vt = w.var_type.get()
                cmd = "mdb" if "8" in vt else ("mdh" if "16" in vt else "mdw")
                key = ("scalar", addr, cmd, 1)
                widget_jobs.append((w, "alive", key, 0))
                if key not in seen:
                    seen.add(key)
                    unique_keys.append(key)
                    total_words += 1

            elif isinstance(w, MemBlockPlotter):
                raw_name = w.base_addr.get()
                addr, err_msg = (
                    w.resolve_target_addr(raw_name)
                    if hasattr(w, "resolve_target_addr")
                    else (w.get_resolved_addr(raw_name), None)
                )
                if not addr:
                    w.auto_poll.set(False)
                    if hasattr(w, "cancel_poll_timer"):
                        w.cancel_poll_timer()
                    if not quiet_ok:
                        self.log_msg(err_msg or f"Read All Skip: Plotter '{raw_name}' is invalid.")
                    continue
                try:
                    cnt = max(1, int(w.word_count.get()))
                except ValueError:
                    cnt = 64

                # Protect continuous Read All Auto from newly added or oversized block dumps
                if from_auto_tick and not self._read_all_allow_heavy_plotters and cnt > self.MAX_AUTO_PLOTTER_WORDS:
                    if id(w) not in self._read_all_skipped_plotters_logged:
                        self._read_all_skipped_plotters_logged.add(id(w))
                        self.log_msg(
                            f"[Refresh Guard] Skipping heavy Mem Plotter '{raw_name.strip()}' ({cnt} words > "
                            f"{self.MAX_AUTO_PLOTTER_WORDS}w auto cap) during Read All Auto. "
                            "Use manual 'Read All' or 'Dump & Plot' for large buffers."
                        )
                    continue

                ws = w.word_size.get()
                cmd = "mdb" if ws == "8" else ("mdh" if ws == "16" else "mdw")
                key = ("block", addr, cmd, cnt)
                widget_jobs.append((w, "plotter", key, 0))
                if key not in seen:
                    seen.add(key)
                    unique_keys.append(key)
                    total_words += cnt

        if not widget_jobs:
            if from_auto_tick:
                self.read_all_auto.set(False)
                self._cancel_read_all_timer()
                self.log_msg("Read All Auto stopped: No valid/eligible widgets to poll.")
            return

        if (
            not halted_only
            and not quiet_ok
            and not self.target_halted_at_bp
            and total_words > self.MAX_SAFE_BATCH_WORDS
        ):
            proceed = messagebox.askyesno(
                "Refresh Safety Check — Large JTAG Read",
                f"Read All is about to fetch {total_words} words across {len(widget_jobs)} widget(s).\n\n"
                f"Reads will be sliced into micro-halts (max {self.MAX_WORDS_PER_SLICE} words / "
                f"{int(self.MAX_HALT_SLICE_MS)} ms per halt) to protect watchdogs and control loops, "
                "but very large dumps can still introduce real-time jitter.\n\n"
                "Proceed with Read All?",
            )
            if not proceed:
                return

        self._read_all_busy = True
        if not from_auto_tick and hasattr(self, "btn_read_all"):
            self.btn_read_all.configure(text="Reading...", state="disabled")

        def _batch_worker():
            t_req_start = time.perf_counter()
            outputs = {}
            err_msg = None
            halt_slices = 0
            max_slice_ms = 0.0
            jtag_ms = 0.0

            try:
                with self.jtag_lock:
                    if self.abort_transfers or getattr(self, "session_detached", False):
                        return
                    t_lock = time.perf_counter()
                    dyn_timeout = min(12.0, max(2.5, 1.5 + total_words * 0.015))

                    try:
                        with OpenOCDSession(timeout=dyn_timeout) as ocd:
                            if halted_only or self.target_halted_at_bp:
                                externally_halted = True
                            else:
                                state = (ocd.send("[target current] curstate") or "").strip().lower()
                                if "halted" in state:
                                    externally_halted = True
                                    self.after(0, self.disable_all_auto_poll)
                                else:
                                    externally_halted = False

                            if externally_halted:
                                for item in unique_keys:
                                    if self.abort_transfers:
                                        break
                                    if item[0] == "dyn_ptr":
                                        _, _, cmd_p, eb_p, plan_p = item
                                        a_hex, p_err = execute_address_plan(plan_p, ocd, final_align=eb_p)
                                        outputs[item] = (p_err, ocd.send(f"{cmd_p} {a_hex}") if a_hex else "")
                                    elif item[0] == "scalar":
                                        _, addr, cmd, _ = item
                                        outputs[item] = ocd.send(f"{cmd} {addr}")
                                    else:
                                        _, addr, cmd, cnt = item
                                        outputs[item] = ocd.send(f"{cmd} {addr} {cnt}")
                            else:
                                currently_halted = False
                                slice_reads = 0
                                slice_words = 0
                                slice_t0 = 0.0

                                def _close_slice():
                                    nonlocal currently_halted, max_slice_ms
                                    if currently_halted:
                                        held = (time.perf_counter() - slice_t0) * 1000.0
                                        if held > max_slice_ms:
                                            max_slice_ms = held
                                        ocd.send("resume")
                                        currently_halted = False

                                def _open_slice_for(words_needed: int):
                                    nonlocal currently_halted, halt_slices, slice_reads, slice_words, slice_t0
                                    if currently_halted:
                                        held = (time.perf_counter() - slice_t0) * 1000.0
                                        if (
                                            slice_reads >= self.MAX_READS_PER_HALT
                                            or (slice_words + words_needed) > self.MAX_WORDS_PER_SLICE
                                            or held >= self.MAX_HALT_SLICE_MS
                                        ):
                                            _close_slice()
                                    if not currently_halted:
                                        if halt_slices > 0:
                                            time.sleep(self.HALT_BREATHER_S)
                                        ocd.send("halt; wait_halt")
                                        currently_halted = True
                                        halt_slices += 1
                                        slice_reads = 0
                                        slice_words = 0
                                        slice_t0 = time.perf_counter()

                                try:
                                    for item in unique_keys:
                                        if self.abort_transfers:
                                            break
                                        if item[0] == "dyn_ptr":
                                            _, _, cmd_p, eb_p, plan_p = item
                                            _open_slice_for(2)
                                            a_hex, p_err = execute_address_plan(plan_p, ocd, final_align=eb_p)
                                            outputs[item] = (p_err, ocd.send(f"{cmd_p} {a_hex}") if a_hex else "")
                                            slice_reads += 2
                                            slice_words += 2
                                        elif item[0] == "scalar":
                                            _, addr, cmd, _ = item
                                            _open_slice_for(1)
                                            outputs[item] = ocd.send(f"{cmd} {addr}")
                                            slice_reads += 1
                                            slice_words += 1
                                        else:
                                            _, addr, cmd, cnt = item
                                            byte_step = 1 if cmd == "mdb" else (2 if cmd == "mdh" else 4)
                                            base_int = int(addr, 16)
                                            chunks = []
                                            offset = 0
                                            while offset < cnt and not self.abort_transfers:
                                                sub_cnt = min(self.MAX_WORDS_PER_SLICE, cnt - offset)
                                                _open_slice_for(sub_cnt)
                                                sub_addr = f"0x{(base_int + offset * byte_step):08X}"
                                                chunks.append(ocd.send(f"{cmd} {sub_addr} {sub_cnt}"))
                                                slice_reads += 1
                                                slice_words += sub_cnt
                                                offset += sub_cnt
                                                if offset < cnt:
                                                    _close_slice()
                                            outputs[item] = "\n".join(chunks)
                                finally:
                                    if currently_halted and not self.target_halted_at_bp:
                                        try:
                                            _close_slice()
                                        except Exception:
                                            pass
                    except Exception as e:
                        err_msg = str(e)

                    jtag_ms = (time.perf_counter() - t_lock) * 1000.0
            finally:
                total_ms = (time.perf_counter() - t_req_start) * 1000.0

                def _deliver_all():
                    self._read_all_busy = False
                    if not from_auto_tick and hasattr(self, "btn_read_all") and not getattr(self, "session_detached", False):
                        self.btn_read_all.configure(text="Read All", state="normal")

                    if jtag_ms > 0:
                        self._record_jtag_busy_window(jtag_ms)

                    if self.abort_transfers:
                        return

                    if err_msg or not outputs:
                        if from_auto_tick:
                            self._read_all_fail_streak += 1
                            if self._read_all_fail_streak >= 3:
                                self._read_all_fail_streak = 0
                                self.read_all_auto.set(False)
                                self._cancel_read_all_timer()
                                self.log_msg(
                                    f"[Refresh Guard] Disabled Read All Auto-Poll after 3 consecutive JTAG failures "
                                    f"({err_msg or 'empty response'})."
                                )
                                return
                        elif not silent:
                            self.log_msg(f"Read All ERROR (Is OpenOCD connected?): {err_msg or 'No response'}")
                    else:
                        self._read_all_fail_streak = 0
                        updated = 0
                        for w, kind, key, gen in widget_jobs:
                            if not w.winfo_exists() or key not in outputs:
                                continue
                            resp = outputs[key]
                            if kind == "read":
                                w.value_label.configure(text_color="#DCE4EE")
                                w.process_read_result(
                                    resp,
                                    sync_gen=gen,
                                    skip_plot_append=bool(w._plot_synced and not halted_only),
                                )
                            elif kind == "read_ptr":
                                p_err, ptr_resp = resp
                                if p_err == "NULL":
                                    w.show_special_status("NULL", "#FFB74D")
                                elif p_err == "UNALIGNED":
                                    w.show_special_status("ALIGN", "#FFB74D")
                                else:
                                    w.value_label.configure(text_color="#DCE4EE")
                                    w.process_read_result(
                                        ptr_resp,
                                        sync_gen=gen,
                                        skip_plot_append=bool(w._plot_synced and not halted_only),
                                    )
                            elif kind == "alive":
                                w.process_read(resp)
                            elif kind == "plotter":
                                w.process_dump(resp)
                            updated += 1

                        if from_auto_tick and self.read_all_auto.get():
                            cur_iv = self._sanitize_read_all_interval()
                            if total_ms > 0.65 * cur_iv:
                                self._read_all_overrun_streak += 1
                                if self._read_all_overrun_streak >= 3:
                                    self._read_all_overrun_streak = 0
                                    new_iv = min(
                                        60000,
                                        max(cur_iv + 100, int(math.ceil((total_ms / 0.40) / 50.0) * 50)),
                                    )
                                    self.read_all_interval.set(str(new_iv))
                                    self.log_msg(
                                        f"[Refresh Guard] Read All Auto batch took {total_ms:.0f} ms "
                                        f"(>{cur_iv} ms budget). Auto-throttled period to {new_iv} ms."
                                    )
                            else:
                                self._read_all_overrun_streak = 0
                        elif not silent:
                            if halt_slices > 1:
                                self.log_msg(
                                    f"Read All: Updated {updated} widget(s) ({len(unique_keys)} cmd(s), "
                                    f"{total_words} words sliced into {halt_slices} micro-halts, "
                                    f"max halt {max_slice_ms:.0f} ms) in {total_ms:.0f} ms."
                                )
                            else:
                                self.log_msg(
                                    f"Read All: Updated {updated} widget(s) ({len(unique_keys)} unique read(s), "
                                    f"{total_words} words) in {total_ms:.0f} ms."
                                )
                            if max_slice_ms > 80.0:
                                self.log_msg(
                                    f"[Refresh Guard] Notice: Single JTAG halt lasted {max_slice_ms:.0f} ms "
                                    "(check JTAG TCK speed or reduce block dump sizes if watchdogs trip)."
                                )

                    if (
                        from_auto_tick
                        and self.read_all_auto.get()
                        and not self.abort_transfers
                        and not getattr(self, "session_detached", False)
                        and not self.target_halted_at_bp
                    ):
                        next_iv = self._sanitize_read_all_interval()
                        self._read_all_timer = self.after(next_iv, self._run_read_all_auto_tick)

                self.after(0, _deliver_all)

        threading.Thread(target=_batch_worker, daemon=True).start()

    def _run_synced_plot_tick(self):
        self._sync_plot_timer = None
        if self.abort_transfers or getattr(self, "session_detached", False):
            return

        synced_widgets = [
            w for w in self.scrollable_frame.winfo_children()
            if isinstance(w, ReadMonitor)
            and w.winfo_exists()
            and w._plot_synced
            and w.auto_poll.get()
            and w.show_plot.get()
        ]
        if not synced_widgets:
            return

        interval = synced_widgets[0].get_poll_interval_ms()
        self._sync_plot_interval = interval

        if self._sync_plot_busy:
            self._sync_plot_timer = self.after(interval, self._run_synced_plot_tick)
            return

        static_jobs = []
        dynamic_jobs = []
        unique_reads = []
        seen = set()
        cmd_map = {1: "mdb", 2: "mdh", 4: "mdw"}

        for w in synced_widgets:
            eb = w._get_elem_bytes()
            plan, _ = w.resolve_address_plan(w.var_name.get(), elem_bytes=eb)
            if not plan:
                w.show_special_status("ERR", "#FF5252")
                w.auto_poll.set(False)
                w._plot_synced = False
                continue
            mem_cmd = cmd_map.get(eb, "mdw")
            if plan["is_static"]:
                key = (plan["static_addr"], mem_cmd)
                if key not in seen:
                    seen.add(key)
                    unique_reads.append(key)
                static_jobs.append((w, key, w._sync_gen))
            else:
                dynamic_jobs.append((w, plan, mem_cmd, eb, w._sync_gen))

        if not static_jobs and not dynamic_jobs:
            return

        self._sync_plot_busy = True

        def _batch_read_task():
            t_start = time.perf_counter()
            jtag_ms = 0.0
            outputs = {}
            had_error = False
            try:
                with self.jtag_lock:
                    if self.abort_transfers or getattr(self, "session_detached", False):
                        return
                    t_lock = time.perf_counter()
                    total_ops = len(unique_reads) + 2 * len(dynamic_jobs)
                    try:
                        with OpenOCDSession(timeout=max(2.5, 1.5 + total_ops * 0.04)) as ocd:
                            def _eval_dyn_halted():
                                for idx_d, (_, plan_d, cmd_d, eb_d, _) in enumerate(dynamic_jobs):
                                    a_hex, p_err = execute_address_plan(plan_d, ocd, final_align=eb_d)
                                    outputs[("dyn", idx_d)] = (p_err, ocd.send(f"{cmd_d} {a_hex}") if a_hex else "")

                            if self.target_halted_at_bp:
                                for addr, mem_cmd in unique_reads:
                                    outputs[(addr, mem_cmd)] = ocd.send(f"{mem_cmd} {addr}")
                                _eval_dyn_halted()
                            else:
                                state = (ocd.send("[target current] curstate") or "").strip().lower()
                                if "halted" in state:
                                    self.after(0, self.disable_all_auto_poll)
                                    for addr, mem_cmd in unique_reads:
                                        outputs[(addr, mem_cmd)] = ocd.send(f"{mem_cmd} {addr}")
                                    _eval_dyn_halted()
                                else:
                                    currently_halted = False
                                    slice_reads = 0
                                    slice_t0 = 0.0
                                    halt_slices = 0

                                    def _ensure_halt():
                                        nonlocal currently_halted, slice_reads, slice_t0, halt_slices
                                        if currently_halted and (
                                            slice_reads >= self.MAX_READS_PER_HALT
                                            or (time.perf_counter() - slice_t0) * 1000.0 >= self.MAX_HALT_SLICE_MS
                                        ):
                                            ocd.send("resume")
                                            currently_halted = False
                                        if not currently_halted:
                                            if halt_slices > 0:
                                                time.sleep(self.HALT_BREATHER_S)
                                            ocd.send("halt; wait_halt")
                                            currently_halted = True
                                            halt_slices += 1
                                            slice_reads = 0
                                            slice_t0 = time.perf_counter()

                                    try:
                                        for addr, mem_cmd in unique_reads:
                                            if self.abort_transfers:
                                                break
                                            _ensure_halt()
                                            outputs[(addr, mem_cmd)] = ocd.send(f"{mem_cmd} {addr}")
                                            slice_reads += 1
                                        for idx_d, (_, plan_d, cmd_d, eb_d, _) in enumerate(dynamic_jobs):
                                            if self.abort_transfers:
                                                break
                                            _ensure_halt()
                                            a_hex, p_err = execute_address_plan(plan_d, ocd, final_align=eb_d)
                                            outputs[("dyn", idx_d)] = (
                                                p_err,
                                                ocd.send(f"{cmd_d} {a_hex}") if a_hex else "",
                                            )
                                            slice_reads += 2
                                    finally:
                                        if currently_halted and not self.target_halted_at_bp:
                                            ocd.send("resume")
                    except Exception:
                        had_error = True
                    jtag_ms = (time.perf_counter() - t_lock) * 1000.0
            finally:
                cycle_ms = (time.perf_counter() - t_start) * 1000.0

                def _finish_synced_tick():
                    self._sync_plot_busy = False
                    if jtag_ms > 0:
                        self._record_jtag_busy_window(jtag_ms)

                    if self.abort_transfers or getattr(self, "session_detached", False):
                        return

                    if had_error or not outputs:
                        self._sync_fail_streak += 1
                        if self._sync_fail_streak >= 3:
                            self._sync_fail_streak = 0
                            self.disable_all_auto_poll()
                            self.log_msg(
                                "[Refresh Guard] Paused aligned plot polling after 3 consecutive JTAG read failures."
                            )
                            return
                    else:
                        self._sync_fail_streak = 0
                        for w, key, gen in static_jobs:
                            if w.winfo_exists() and w._plot_synced:
                                w.value_label.configure(text_color="#DCE4EE")
                                w.process_read_result(outputs.get(key, ""), sync_gen=gen, from_sync_tick=True)
                        for idx_d, (w, _, _, _, gen) in enumerate(dynamic_jobs):
                            if w.winfo_exists() and w._plot_synced:
                                p_err, resp_d = outputs.get(("dyn", idx_d), ("ERR", ""))
                                if p_err == "NULL":
                                    w.show_special_status("NULL", "#FFB74D", from_sync_tick=True)
                                elif p_err == "UNALIGNED":
                                    w.show_special_status("ALIGN", "#FFB74D", from_sync_tick=True)
                                else:
                                    w.value_label.configure(text_color="#DCE4EE")
                                    w.process_read_result(resp_d, sync_gen=gen, from_sync_tick=True)

                        if cycle_ms > 0.70 * self._sync_plot_interval:
                            self._sync_overrun_streak += 1
                            if self._sync_overrun_streak >= 3:
                                self._sync_overrun_streak = 0
                                old_ms = self._sync_plot_interval
                                new_ms = min(
                                    10000,
                                    max(old_ms + 50, int(math.ceil((cycle_ms / 0.45) / 50.0) * 50)),
                                )
                                self._sync_plot_interval = new_ms
                                for w, _, _ in static_jobs:
                                    if w.winfo_exists() and w._plot_synced:
                                        w.poll_interval.set(str(new_ms))
                                for w, _, _, _, _ in dynamic_jobs:
                                    if w.winfo_exists() and w._plot_synced:
                                        w.poll_interval.set(str(new_ms))
                                self.log_msg(
                                    f"[Refresh Guard] Aligned batch took {cycle_ms:.0f} ms (>{old_ms} ms budget). "
                                    f"Auto-throttled aligned period to {new_ms} ms."
                                )
                        else:
                            self._sync_overrun_streak = 0

                    self._schedule_next_synced_tick()

                self.after(0, _finish_synced_tick)

        threading.Thread(target=_batch_read_task, daemon=True).start()

    def _schedule_next_synced_tick(self):
        if self.abort_transfers or self._sync_plot_timer is not None or getattr(self, "session_detached", False):
            return
        any_active = any(
            isinstance(w, ReadMonitor)
            and w.winfo_exists()
            and w._plot_synced
            and w.auto_poll.get()
            and w.show_plot.get()
            for w in self.scrollable_frame.winfo_children()
        )
        if any_active:
            self._sync_plot_timer = self.after(self._sync_plot_interval, self._run_synced_plot_tick)

    def refresh_other_widgets_halted(self):
        """Updates all read/monitor widgets in one deduplicated socket transaction while halted."""
        self.read_all_widgets(halted_only=True, silent=True)

    def notify_symbol_files_updated(self):
        for widget in self.scrollable_frame.winfo_children():
            if hasattr(widget, "on_symbol_files_updated"):
                widget.on_symbol_files_updated()

    def browse_exe(self):
        fp = filedialog.askopenfilename(
            title="Select openocd.exe",
            filetypes=[("Executable", "*.exe"), ("All Files", "*.*")],
        )
        if fp:
            self.ocd_exe_path.set(fp)
            if self.elf64_loader_enabled.get():
                self._refresh_objcopy_status(auto_fill=not bool(self.get_objcopy_input_path()), log_result=False)

    def browse_cfg(self):
        fp = filedialog.askopenfilename(
            title="Select main OpenOCD .cfg",
            filetypes=[("Config Files", "*.cfg"), ("All Files", "*.*")],
        )
        if fp:
            self.ocd_cfg_path.set(fp)
            self._refresh_cfg_smp_hint()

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
            if self.focus_get() is not self.ent_objcopy_path._entry:
                try:
                    self.ent_objcopy_path._activate_placeholder()
                except Exception:
                    pass
        if prev_state == "disabled":
            self.ent_objcopy_path.configure(state="disabled")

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
                ("All Files", "*.*")],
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

    def get_ocd_extra_cmds(self) -> str:
        if hasattr(self, "ent_ocd_extra") and self.ent_ocd_extra.winfo_exists():
            return self.ent_ocd_extra.get().strip()
        return ""

    def set_ocd_extra_cmds(self, text: str):
        if not hasattr(self, "ent_ocd_extra") or not self.ent_ocd_extra.winfo_exists():
            return
        prev_state = self.ent_ocd_extra.cget("state")
        if prev_state == "disabled":
            self.ent_ocd_extra.configure(state="normal")
        self.ent_ocd_extra.delete(0, "end")
        if text:
            self.ent_ocd_extra.insert(0, text)
        else:
            # Trigger placeholder_text restoration when unfocused
            if self.focus_get() is not self.ent_ocd_extra._entry:
                try:
                    self.ent_ocd_extra._activate_placeholder()
                except Exception:
                    pass
        if prev_state == "disabled":
            self.ent_ocd_extra.configure(state="disabled")
        self._refresh_cfg_smp_hint()

    def clear_ocd_extra_cmds(self):
        if getattr(self, "ocd_process", None) is not None or getattr(self, "session_detached", False):
            return
        self.set_ocd_extra_cmds("")
        self.focus_set()

    def _set_prestart_ocd_controls_state(self, enabled: bool):
        st = "normal" if enabled else "disabled"
        if hasattr(self, "ent_ocd_extra") and self.ent_ocd_extra.winfo_exists():
            self.ent_ocd_extra.configure(state=st)
        if hasattr(self, "btn_clr_extra") and self.btn_clr_extra.winfo_exists():
            self.btn_clr_extra.configure(state=st)
        if hasattr(self, "jtag_speed_combo") and self.jtag_speed_combo.winfo_exists():
            self.jtag_speed_combo.configure(state=st)

    def _refresh_cfg_smp_hint(self):
        """Passively inspects .cfg and Extra Cmds for 'target smp' / 'DEVICE MPFS' multicore hints."""
        cfg = self.ocd_cfg_path.get().strip()
        extra = self.get_ocd_extra_cmds()
        has_smp = False
        has_mpfs = bool(re.search(r"\bset\s+DEVICE\s+MPFS\b", extra, re.IGNORECASE))

        if cfg and os.path.isfile(cfg):
            try:
                with open(cfg, "r", encoding="utf-8", errors="ignore") as f:
                    for raw_line in f:
                        line = raw_line.split("#", 1)[0].strip()
                        if re.match(r"^target\s+smp\b", line):
                            has_smp = True
                            break
            except Exception:
                pass

        self._cfg_has_smp = has_smp or has_mpfs
        if hasattr(self, "hart_hint_lbl") and self.hart_hint_lbl.winfo_exists():
            if has_mpfs:
                self.hart_hint_lbl.configure(
                    text="[MPFS override ready • PolarFire SoC 5-hart SMP]",
                    text_color="#80CBC4",
                )
            elif has_smp:
                self.hart_hint_lbl.configure(
                    text="[SMP in .cfg: breakpoints halt grouped harts]",
                    text_color="#80CBC4",
                )
            else:
                self.hart_hint_lbl.configure(
                    text="Global target for reads, writes & breakpoints",
                    text_color="#78909C",
                )

    # --- GLOBAL HART SELECTOR, LIVE INDICATOR & GRACEFUL FALLBACK ---
    def _set_hart_combo_display(self, text: str):
        self._suppress_hart_cb = True
        try:
            self.target_hart_var.set(text)
        finally:
            self._suppress_hart_cb = False

    def _set_hart_badge_offline(self, connecting: bool = False):
        if not hasattr(self, "hart_indicator_badge") or not self.hart_indicator_badge.winfo_exists():
            return
        req = get_requested_target_hart()
        if connecting:
            disp = "Auto" if req == "auto" else req
            self.hart_indicator_badge.configure(
                text=f" ⏳ HART: Connecting ({disp})... ",
                fg_color="#1E3A4C",
                text_color="#80DEEA",
            )
            return

        if req == "auto":
            self.hart_indicator_badge.configure(
                text=" ○ HART: Auto (Offline) ",
                fg_color="#2A2E33",
                text_color="#90A4AE",
            )
            self._hart_badge_tip.text = (
                "Target Hart: Auto (OCD Current) — Offline.\n"
                "Start OpenOCD or click '⟳ Probe' to discover available harts."
            )
        else:
            self.hart_indicator_badge.configure(
                text=f" ○ HART: {req} (Pending — Offline) ",
                fg_color="#2E353B",
                text_color="#B0BEC5",
            )
            self._hart_badge_tip.text = (
                f"Requested Hart: '{req}' (buffered while OpenOCD is offline).\n"
                "Will verify & apply automatically on connect, or fall back safely if absent."
            )

    def _schedule_backend_hart_event(self, evt: dict):
        if self._closing:
            return
        try:
            self.after(0, lambda e=dict(evt): self._apply_hart_event_ui(e))
        except Exception:
            pass

    def _apply_hart_event_ui(self, evt: dict):
        if self._closing or not self.winfo_exists() or not evt or not evt.get("ok"):
            return

        self._last_hart_evt = dict(evt)
        targets = evt.get("targets") or []
        states = evt.get("states") or {}
        active = evt.get("active_hart") or "default"
        st = (evt.get("state") or states.get(active) or "ready").strip().lower()
        mode = evt.get("mode", "auto")
        is_fallback = bool(evt.get("fallback"))
        failed_hart = evt.get("failed_hart")

        self._known_ocd_targets = list(targets)
        combo_vals = ([AUTO_HART_LABEL] + self._known_ocd_targets) if self._known_ocd_targets else self.DEFAULT_HART_CHOICES
        self.hart_combo.configure(values=combo_vals)

        if mode == "auto":
            self._set_hart_combo_display(AUTO_HART_LABEL)
        elif active:
            self._set_hart_combo_display(active)

        n_t = len(targets)
        halted_cnt = sum(1 for t in targets if "halted" in (states.get(t) or ""))
        if n_t > 1:
            if halted_cnt > 0:
                multi_tag = f" • {halted_cnt}/{n_t} halted"
            else:
                multi_tag = f" • {n_t} harts"
        elif n_t == 1:
            multi_tag = " • 1 hart"
        else:
            multi_tag = ""

        mode_tag = " (Auto)" if mode == "auto" else ""

        if is_fallback:
            avail_str = ", ".join(targets) if targets else (active or "none")
            self.hart_indicator_badge.configure(
                text=f" ⚠ FALLBACK ➔ {active} [{st.upper() if 'halted' in st else st}] ('{failed_hart}' missing) ",
                fg_color="#4E3810",
                text_color="#FFD740",
            )
            self.log_msg(
                f"[Hart Fallback] Requested hart '{failed_hart}' not present on target "
                f"(available: {avail_str}). Gracefully recovered to '{active}' (Auto)."
            )
        elif "halted" in st:
            self.hart_indicator_badge.configure(
                text=f" ● HART: {active} [HALTED]{mode_tag}{multi_tag} ",
                fg_color="#4E1C1C",
                text_color="#FF8A80",
            )
        else:
            self.hart_indicator_badge.configure(
                text=f" ● HART: {active} [{st}]{mode_tag}{multi_tag} ",
                fg_color="#123B34",
                text_color="#69F0AE",
            )

        # Build detailed multi-hart hover tooltip
        tip_lines = [
            f"Active Target Hart: {active} ({st})",
            f"Selection Mode:     {'Auto (OpenOCD Current)' if mode == 'auto' else 'Pinned Manual Selection'}",
        ]
        if is_fallback:
            tip_lines.append(f"Last Recovery:      '{failed_hart}' not found -> fell back to '{active}'")
        if self._cfg_has_smp:
            tip_lines.append("OpenOCD Config:     'target smp' detected in .cfg (breakpoints halt grouped harts)")
        if targets:
            tip_lines.append(f"Discovered Targets ({len(targets)}):")
            for idx, t_name in enumerate(targets):
                mark = "▶" if t_name == active else " "
                t_st = states.get(t_name, "unknown")
                tip_lines.append(f"  {mark} [{idx}] {t_name:<20} — {t_st}")
        self._hart_badge_tip.text = "\n".join(tip_lines)

    def update_hart_badge_state(self, new_state: str):
        """Fast UI-only state update called when breakpoints hit or resume without extra JTAG traffic."""
        if self._closing or not self._last_hart_evt or getattr(self, "session_detached", False):
            return
        evt = dict(self._last_hart_evt)
        active = evt.get("active_hart")
        st_low = (new_state or "").strip().lower()
        evt["state"] = st_low
        evt["fallback"] = False
        evt["failed_hart"] = None
        if active and isinstance(evt.get("states"), dict):
            evt["states"] = dict(evt["states"])
            evt["states"][active] = st_low
        self._apply_hart_event_ui(evt)

    def _on_hart_selected(self, choice: str):
        if self._suppress_hart_cb or getattr(self, "session_detached", False):
            return
        set_requested_target_hart(choice)
        self.probe_target_harts(silent_if_offline=True, user_switched=True)

    def _on_hart_entry_commit(self, event=None):
        if self._suppress_hart_cb or getattr(self, "session_detached", False):
            return
        typed = self.target_hart_var.get()
        norm = normalize_hart_spec(typed)
        is_return = bool(event is not None and getattr(event, "keysym", "") == "Return")
        if norm != get_requested_target_hart() or is_return:
            set_requested_target_hart(typed)
            self.probe_target_harts(silent_if_offline=True, user_switched=True)

    def probe_target_harts(self, silent_if_offline: bool = False, user_switched: bool = False):
        """Queries OpenOCD targets, applies/validates selected hart (with fallback), and syncs UI."""
        if getattr(self, "session_detached", False):
            if not silent_if_offline:
                self.log_msg("Hart Probe blocked: OpenOCD session is detached. Click 'Resume Session' first.")
            return
        if self._hart_probe_busy:
            return

        self._refresh_cfg_smp_hint()
        self._hart_probe_busy = True

        def _worker():
            with self.jtag_lock:
                res = probe_openocd_targets(emit_event=False)

            def _finish():
                self._hart_probe_busy = False
                if self._closing or not self.winfo_exists():
                    return

                if not res.get("ok"):
                    self._last_hart_evt = None
                    self._set_hart_badge_offline(connecting=False)
                    req = get_requested_target_hart()
                    disp = AUTO_HART_LABEL if req == "auto" else req
                    if user_switched:
                        self.log_msg(
                            f"[Target Hart] Selected '{disp}' (OpenOCD offline — will verify & apply on connect)."
                        )
                    elif not silent_if_offline:
                        self.log_msg(f"Hart Probe: OpenOCD not reachable on port 6666 ({res.get('error', 'offline')}).")
                    return

                prev_active = self._last_hart_evt.get("active_hart") if self._last_hart_evt else None
                self._apply_hart_event_ui(res)

                active = res.get("active_hart") or "default"
                st = (res.get("state") or "").lower()
                mode = res.get("mode", "auto")

                if user_switched and not res.get("fallback"):
                    mode_lbl = "Auto" if mode == "auto" else "Pinned"
                    n_t = len(res.get("targets") or [])
                    self.log_msg(
                        f"[Target Hart] Active hart -> '{active}' ({mode_lbl}, state: {st or 'ready'}, "
                        f"{n_t or 1} target(s))."
                    )

                # Synchronize halted breakpoint context cleanly when switching harts
                if user_switched and prev_active and active and prev_active != active:
                    halted_bps = [
                        w for w in self.scrollable_frame.winfo_children()
                        if isinstance(w, BaseBreakpointWidget) and w.winfo_exists() and w.is_halted_here
                    ]
                    if halted_bps:
                        if "halted" in st:
                            for bw in halted_bps:
                                if hasattr(bw, "refresh_halted_hart_context"):
                                    bw.refresh_halted_hart_context()
                        else:
                            self.target_halted_at_bp = False
                            for bw in halted_bps:
                                if hasattr(bw, "park_halt_on_hart_switch"):
                                    bw.park_halt_on_hart_switch(active)
                            self.log_msg(
                                f"[Target Hart] Switched to running hart '{active}'; "
                                f"parked halt controls from '{prev_active}'."
                            )

            self.after(0, _finish)

        threading.Thread(target=_worker, daemon=True).start()

    @staticmethod
    def _read_reg_hex(ocd, reg_name: str):
        """Reads a RISC-V register via OpenOCD TCL and returns ('0xXXXXXXXX', int_val) or (None, None)."""
        try:
            out = ocd.send(f"reg {reg_name}")
            m = re.search(r"0x([0-9a-fA-F]+)", out or "")
            if m:
                val = int(m.group(1), 16)
                return f"0x{val:08X}", val
        except Exception:
            pass
        return None, None

    def toggle_openocd(self):
        # Escape hatch if user wants to abandon a detached session without reconnecting
        if self.session_detached:
            set_session_detached(False)
            clear_openocd_target_cache()
            self.session_detached = False
            self.detached_context = None
            self.stop_all_activity()
            for w in self.scrollable_frame.winfo_children():
                if hasattr(w, "mark_state_altered"):
                    w.mark_state_altered("Detach Aborted")
            self.btn_start_ocd.configure(text="Start OpenOCD", fg_color="#00695C", hover_color="#004D40", state="normal")
            self.btn_detach_ocd.configure(text="Detach Session", state="normal")
            self.btn_resume_ocd.configure(text="Resume Session", state="disabled")
            self.btn_rst.configure(state="normal")
            self.hart_combo.configure(state="normal")
            self.btn_probe_harts.configure(state="normal")
            self._set_prestart_ocd_controls_state(True)
            self._set_hart_badge_offline(connecting=False)
            self._update_target_mode_ui()
            self.log_msg("Detached session aborted. Ready to start a fresh OpenOCD session.")
            return

        if self.ocd_process is None:
            exe = self.ocd_exe_path.get().strip()
            cfg = self.ocd_cfg_path.get().strip()
            extra = self.get_ocd_extra_cmds()
            spd_raw = self.ocd_jtag_speed.get().strip()

            _, _, cmd_err, notes = build_openocd_command(
                exe_path=exe,
                cfg_path=cfg,
                extra_cmds=extra,
                jtag_speed_khz=spd_raw,
            )
            if cmd_err:
                self.log_msg(f"ERROR: {cmd_err}")
                return

            for n in notes:
                self.log_msg(f"[OCD Args] {n}")

            try:
                set_session_detached(False)
                clear_openocd_target_cache()
                self._refresh_cfg_smp_hint()
                self.abort_transfers = False
                proc = start_openocd_console(
                    exe,
                    cfg,
                    extra_cmds=extra,
                    jtag_speed_khz=spd_raw,
                )
                self.ocd_process = proc
                self.btn_start_ocd.configure(text="Stop OpenOCD", fg_color="#C62828", hover_color="#b71c1c")
                self.btn_detach_ocd.configure(text="Detach Session", state="normal")
                self.btn_resume_ocd.configure(text="Resume Session", state="disabled")
                self._set_prestart_ocd_controls_state(False)
                self._set_hart_badge_offline(connecting=True)

                ovr_parts = []
                if extra:
                    ovr_parts.append(f"Extra: {extra}")
                if spd_raw and spd_raw.lower() not in ("default", "default (.cfg)", "auto", ".cfg", "cfg"):
                    ovr_parts.append(f"JTAG: {spd_raw} kHz")
                ovr_tag = f" [{', '.join(ovr_parts)}]" if ovr_parts else ""
                self.log_msg(f"OpenOCD started in colorized console window{ovr_tag}.")

                def _wait_ready_and_discover():
                    ready, err = wait_for_openocd_ready(proc=proc, timeout=12.0)
                    if self._closing or self.ocd_process is not proc or self.session_detached:
                        return
                    if not ready:
                        self.after(0, lambda: self._set_hart_badge_offline(connecting=False))
                        if self.target_mode_var.get() != "Attach (Running)":
                            self.after(0, lambda e=err: self.log_msg(f"Target ELF Auto-Load skipped: {e}"))
                        else:
                            self.after(0, lambda e=err: self.log_msg(f"OpenOCD readiness note: {e}"))
                        return

                    with self.jtag_lock:
                        probe_res = probe_openocd_targets(emit_event=False)

                    def _after_ready():
                        if self._closing or self.ocd_process is not proc or self.session_detached:
                            return
                        if probe_res.get("ok"):
                            self._apply_hart_event_ui(probe_res)
                        if self.target_mode_var.get() != "Attach (Running)":
                            self.execute_elf_target_load(from_start_ocd=True)

                    self.after(0, _after_ready)

                threading.Thread(target=_wait_ready_and_discover, daemon=True).start()
            except Exception as e:
                self._set_prestart_ocd_controls_state(True)
                self.log_msg(f"Failed to start OpenOCD: {e}")
        else:
            set_session_detached(False)
            self.stop_all_activity()
            stop_openocd_console(self.ocd_process)
            self.ocd_process = None
            clear_openocd_target_cache()
            self._last_hart_evt = None
            self._set_prestart_ocd_controls_state(True)
            self._set_hart_badge_offline(connecting=False)
            self.btn_start_ocd.configure(text="Start OpenOCD", fg_color="#00695C", hover_color="#004D40")
            self.log_msg("OpenOCD server stopped. All polling and queued reads flushed.")

    def detach_openocd_session(self):
        """Snapshots target state, warns user, clears OpenOCD triggers cleanly, and releases JTAG pins."""
        if self.session_detached:
            return
        self.btn_detach_ocd.configure(text="Checking...", state="disabled")

        def _probe_task():
            with self.jtag_lock:
                try:
                    with OpenOCDSession(timeout=2.0, ignore_detach=True) as ocd:
                        state = ocd.send("[target current] curstate").strip().lower()
                        was_halted = "halted" in state
                        pc_str, pc_int = self._read_reg_hex(ocd, "pc") if was_halted else (None, None)
                        sp_str, sp_int = self._read_reg_hex(ocd, "sp") if was_halted else (None, None)
                        ra_str, ra_int = self._read_reg_hex(ocd, "ra") if was_halted else (None, None)
                except Exception as e:
                    self.after(0, lambda err=str(e): self._on_detach_probe_failed(err))
                    return

            self.after(
                0,
                lambda: self._confirm_and_execute_detach(
                    state, was_halted, pc_str, pc_int, sp_str, sp_int, ra_str, ra_int
                ),
            )

        threading.Thread(target=_probe_task, daemon=True).start()

    def _on_detach_probe_failed(self, err_msg: str):
        self.btn_detach_ocd.configure(text="Detach Session", state="normal")
        self.log_msg(f"Detach Failed (Is OpenOCD running on port 6666?): {err_msg}")

    def _confirm_and_execute_detach(self, state, was_halted, pc_str, pc_int, sp_str, sp_int, ra_str, ra_int):
        halt_before_detach = False
        active_hart = get_effective_target_hart() or "target"

        if not was_halted:
            ans = messagebox.askyesnocancel(
                "Target Running — Halt Before Detaching?",
                f"Target ({active_hart}) is currently RUNNING (not halted at a breakpoint).\n\n"
                "• YES: Halt the CPU right now to freeze its PC before releasing JTAG.\n"
                "• NO: Detach OpenOCD while leaving the CPU free-running.\n"
                "• CANCEL: Abort detach.\n\n"
                "Note: Do NOT issue a reset in your external JTAG client while detached.",
            )
            if ans is None:
                self.btn_detach_ocd.configure(text="Detach Session", state="normal")
                return
            halt_before_detach = bool(ans)
        else:
            ok = messagebox.askokcancel(
                "Detach OpenOCD Session — JTAG Handoff Warning",
                f"Target ({active_hart}) is currently HALTED at PC = {pc_str or 'unknown'}.\n\n"
                "OpenOCD will shut down cleanly to release the USB JTAG pins for your hardware debugger "
                "(e.g. Synopsys Identify / SmartDebug).\n\n"
                "IMPORTANT HANDOFF RULES:\n"
                "1. Do NOT reset the CPU/FPGA in the external JTAG tool.\n"
                "2. Free-running FPGA fabric logic, DMAs, and watchdogs keep clocking while halted.\n"
                "3. Disconnect/close the external JTAG tool before clicking 'Resume Session'.",
            )
            if not ok:
                self.btn_detach_ocd.configure(text="Detach Session", state="normal")
                return

        # Freeze auto-polling without wiping armed breakpoint widgets
        self.abort_transfers = True
        self.disable_all_auto_poll()

        armed_bps = []
        for w in self.scrollable_frame.winfo_children():
            if getattr(w, "is_armed", False) and w.winfo_exists():
                armed_bps.append(
                    {
                        "widget": w,
                        "set_cmd": getattr(w, "set_cmd", None),
                        "was_halted_here": bool(getattr(w, "is_halted_here", False)),
                    }
                )

        proc_to_close = self.ocd_process
        self.btn_detach_ocd.configure(text="Detaching...", state="disabled")

        def _detach_worker():
            nonlocal was_halted, pc_str, pc_int, sp_str, sp_int, ra_str, ra_int
            snap_hart = get_effective_target_hart()
            with self.jtag_lock:
                try:
                    with OpenOCDSession(timeout=2.0, ignore_detach=True) as ocd:
                        snap_hart = get_effective_target_hart() or snap_hart
                        if halt_before_detach:
                            ocd.send("halt; wait_halt")
                            was_halted = True
                            pc_str, pc_int = self._read_reg_hex(ocd, "pc")
                            sp_str, sp_int = self._read_reg_hex(ocd, "sp")
                            ra_str, ra_int = self._read_reg_hex(ocd, "ra")
                        # Clear triggers cleanly so no orphaned tdata1 trigger remains while detached; CPU stays halted
                        clear_all_ocd_triggers(ocd)
                        ocd.send("shutdown")
                except Exception:
                    pass

                graceful_shutdown_openocd(proc_to_close)
                clear_openocd_target_cache()
                set_session_detached(True)

            def _apply_detached_ui():
                self.ocd_process = None
                self.session_detached = True
                self.detached_context = {
                    "active_hart": snap_hart,
                    "was_halted": was_halted,
                    "halted_by_detach": halt_before_detach,
                    "pc_str": pc_str,
                    "pc_int": pc_int,
                    "sp_str": sp_str,
                    "sp_int": sp_int,
                    "ra_str": ra_str,
                    "ra_int": ra_int,
                    "armed_bps": armed_bps,
                }

                for b in armed_bps:
                    if b["widget"].winfo_exists() and hasattr(b["widget"], "set_detached_ui"):
                        b["widget"].set_detached_ui(True, pc_str)

                self.btn_start_ocd.configure(text="Abort Detach", fg_color="#555555", hover_color="#424242", state="normal")
                self.btn_detach_ocd.configure(text="Detached", state="disabled")
                self.btn_resume_ocd.configure(text="Resume Session", state="normal")
                self.btn_rst.configure(state="disabled")
                self.hart_combo.configure(state="disabled")
                self.btn_probe_harts.configure(state="disabled")
                self._set_prestart_ocd_controls_state(False)
                self.hart_indicator_badge.configure(
                    text=f" 🔌 DETACHED: {snap_hart or 'target'} ",
                    fg_color="#3B1B54",
                    text_color="#E1BEE7",
                )
                self._update_target_mode_ui()

                state_desc = f"HALTED at PC={pc_str}" if was_halted else "RUNNING"
                self.log_msg(
                    f"[DETACHED] OpenOCD closed & JTAG pins released ({snap_hart or 'target'}: {state_desc}). "
                    "Close external JTAG tool before clicking 'Resume Session'."
                )

            self.after(0, _apply_detached_ui)

        threading.Thread(target=_detach_worker, daemon=True).start()

    def resume_openocd_session(self):
        """Re-launches/reconnects OpenOCD, verifies target state & PC/SP/RA, and restores hardware triggers."""
        if not self.session_detached or not self.detached_context:
            return

        exe = self.ocd_exe_path.get().strip()
        cfg = self.ocd_cfg_path.get().strip()
        extra = self.get_ocd_extra_cmds()
        spd_raw = self.ocd_jtag_speed.get().strip()

        self.btn_resume_ocd.configure(text="Reconnecting...", state="disabled")
        self.btn_start_ocd.configure(state="disabled")

        def _resume_worker():
            spawned_proc = None
            already_up, _ = wait_for_openocd_ready(proc=None, timeout=0.4)
            if not already_up:
                _, _, cmd_err, _ = build_openocd_command(
                    exe_path=exe,
                    cfg_path=cfg,
                    extra_cmds=extra,
                    jtag_speed_khz=spd_raw,
                )
                if cmd_err:
                    self.after(
                        0,
                        lambda msg=cmd_err: self._on_resume_failed(
                            f"{msg} (or start external OpenOCD before clicking 'Resume Session')."
                        ),
                    )
                    return
                try:
                    spawned_proc = start_openocd_console(
                        exe,
                        cfg,
                        extra_cmds=extra,
                        jtag_speed_khz=spd_raw,
                    )
                except Exception as e:
                    self.after(0, lambda err=str(e): self._on_resume_failed(f"Failed to launch OpenOCD: {err}"))
                    return

            ready, state_or_err = wait_for_openocd_ready(proc=spawned_proc, timeout=12.0)
            if not ready:
                if spawned_proc is not None:
                    stop_openocd_console(spawned_proc)
                self.after(
                    0,
                    lambda err=state_or_err: self._on_resume_failed(
                        f"{err}\n\nEnsure your other JTAG client (e.g. Identify / SmartDebug) is closed so the USB JTAG probe is free."
                    ),
                )
                return

            ctx = self.detached_context
            probe_res = None
            with self.jtag_lock:
                try:
                    with OpenOCDSession(timeout=2.5, ignore_detach=True) as ocd:
                        # Ensure we verify registers against the exact hart snapshotted before Detach
                        snap_hart = ctx.get("active_hart")
                        if snap_hart and get_requested_target_hart() == "auto":
                            ocd.send(f"targets {{{snap_hart}}}")
                        probe_res = probe_openocd_targets(ocd=ocd, emit_event=False)
                        if snap_hart and get_requested_target_hart() == "auto":
                            ocd.send(f"targets {{{snap_hart}}}")

                        curstate = ocd.send("[target current] curstate").strip().lower()
                        now_halted = "halted" in curstate
                        new_pc_str, new_pc_int = self._read_reg_hex(ocd, "pc") if now_halted else (None, None)
                        new_sp_str, new_sp_int = self._read_reg_hex(ocd, "sp") if now_halted else (None, None)
                        new_ra_str, new_ra_int = self._read_reg_hex(ocd, "ra") if now_halted else (None, None)

                        expected_halted = ctx["was_halted"]
                        pc_matches = (ctx["pc_int"] == new_pc_int) if (expected_halted and now_halted) else False
                        state_intact = (expected_halted and now_halted and pc_matches) or (
                            not expected_halted and not now_halted
                        )

                        resynced_count = 0
                        if state_intact:
                            for b in ctx["armed_bps"]:
                                if b["widget"].winfo_exists() and b["set_cmd"]:
                                    ocd.send(b["set_cmd"])
                                    resynced_count += 1
                except Exception as e:
                    if spawned_proc is not None:
                        stop_openocd_console(spawned_proc)
                    self.after(0, lambda err=str(e): self._on_resume_failed(f"JTAG verification query failed: {err}"))
                    return

                set_session_detached(False)
                self.abort_transfers = False

            self.after(
                0,
                lambda: self._finish_resume_session(
                    spawned_proc,
                    probe_res,
                    curstate,
                    now_halted,
                    new_pc_str,
                    new_pc_int,
                    new_sp_str,
                    new_sp_int,
                    new_ra_str,
                    new_ra_int,
                    state_intact,
                    resynced_count,
                ),
            )

        threading.Thread(target=_resume_worker, daemon=True).start()

    def _on_resume_failed(self, msg: str):
        """Keeps detached snapshot alive so the user can close Identify and retry 'Resume Session'."""
        self.btn_resume_ocd.configure(text="Resume Session", state="normal")
        self.btn_start_ocd.configure(state="normal")
        self.log_msg(f"Resume Session Failed: {msg.splitlines()[0]}")
        messagebox.showerror("Resume Session Failed — JTAG Busy or Unreachable", msg)

    def _finish_resume_session(
        self,
        spawned_proc,
        probe_res,
        curstate,
        now_halted,
        new_pc_str,
        new_pc_int,
        new_sp_str,
        new_sp_int,
        new_ra_str,
        new_ra_int,
        state_intact,
        resynced_count,
    ):
        ctx = self.detached_context
        self.detached_context = None
        self.session_detached = False
        if spawned_proc is not None:
            self.ocd_process = spawned_proc

        if self.ocd_process is not None:
            self.btn_start_ocd.configure(text="Stop OpenOCD", fg_color="#C62828", hover_color="#b71c1c", state="normal")
        else:
            self.btn_start_ocd.configure(text="Start OpenOCD", fg_color="#00695C", hover_color="#004D40", state="normal")
        self.btn_detach_ocd.configure(text="Detach Session", state="normal")
        self.btn_resume_ocd.configure(text="Resume Session", state="disabled")
        self.btn_rst.configure(state="normal")
        self.hart_combo.configure(state="normal")
        self.btn_probe_harts.configure(state="normal")
        self._set_prestart_ocd_controls_state(self.ocd_process is None)
        self._update_target_mode_ui()
        if probe_res and probe_res.get("ok"):
            self._apply_hart_event_ui(probe_res)

        expected_halted = ctx["was_halted"]

        # Case 1: Halted state & PC verified intact
        if expected_halted and state_intact:
            any_bp_halted = any(b["was_halted_here"] and b["widget"].winfo_exists() for b in ctx["armed_bps"])
            self.target_halted_at_bp = any_bp_halted
            for b in ctx["armed_bps"]:
                if b["widget"].winfo_exists() and hasattr(b["widget"], "set_detached_ui"):
                    b["widget"].set_detached_ui(False, new_pc_str)

            self.refresh_other_widgets_halted()

            sp_changed = ctx["sp_int"] is not None and new_sp_int is not None and ctx["sp_int"] != new_sp_int
            ra_changed = ctx["ra_int"] is not None and new_ra_int is not None and ctx["ra_int"] != new_ra_int
            if sp_changed or ra_changed:
                warn = (
                    f"PC still matches ({new_pc_str}), but SP/RA changed while detached:\n"
                    f"  SP: {ctx['sp_str']} -> {new_sp_str}\n"
                    f"  RA: {ctx['ra_str']} -> {new_ra_str}\n\n"
                    "Target was kept HALTED. Inspect variables before resuming execution."
                )
                self.log_msg(f"[RESUME WARNING] PC={new_pc_str} matched, but SP/RA changed during detach!")
                messagebox.showwarning("Register Change Detected During Detach", warn)
                return

            self.log_msg(
                f"[RESUMED SESSION] Verified CPU still HALTED at PC={new_pc_str} (SP/RA intact). "
                f"Re-synced {resynced_count} trigger(s)."
            )

            if ctx.get("halted_by_detach") and not any_bp_halted:
                if messagebox.askyesno(
                    "Session Verified — Resume CPU Execution?",
                    f"Verified CPU still halted at PC = {new_pc_str}.\n\nResume firmware execution now?",
                ):
                    def _unpause():
                        with self.jtag_lock:
                            try:
                                with OpenOCDSession(timeout=2.0) as ocd:
                                    ocd.send("resume")
                                self.after(0, lambda: self.update_hart_badge_state("running"))
                                self.after(0, lambda: self.log_msg("Target CPU resumed after JTAG handoff."))
                            except Exception as e:
                                self.after(0, lambda err=str(e): self.log_msg(f"Resume CPU error: {err}"))

                    threading.Thread(target=_unpause, daemon=True).start()
            return

        # Case 2: Detached while running and still running
        if not expected_halted and state_intact:
            self.target_halted_at_bp = False
            for b in ctx["armed_bps"]:
                if b["widget"].winfo_exists() and hasattr(b["widget"], "set_detached_ui"):
                    b["widget"].set_detached_ui(False)
            self.log_msg(f"[RESUMED SESSION] Reattached to running target; re-armed {resynced_count} trigger(s).")
            return

        # Case 3: Target state or PC was altered while detached!
        self.target_halted_at_bp = False
        if expected_halted and not now_halted:
            reason = "Target Now Running"
            detail_msg = (
                f"Expected CPU HALTED at PC = {ctx['pc_str']}, but target is now RUNNING ({curstate}).\n\n"
                "A reset or resume occurred while detached (check your external JTAG tool or OpenOCD .cfg script). "
                "Previous breakpoints were left disarmed for safety."
            )
        elif expected_halted and now_halted:
            reason = f"PC Moved -> {new_pc_str}"
            self.refresh_other_widgets_halted()
            detail_msg = (
                f"CPU is halted, but Program Counter changed while detached!\n\n"
                f"  Before Detach: PC = {ctx['pc_str']}\n"
                f"  On Reconnect:  PC = {new_pc_str}\n\n"
                "Target remains HALTED for inspection, and previous breakpoints were disarmed so you don't step from an unexpected state."
            )
        else:
            reason = f"Halted @ {new_pc_str}"
            self.refresh_other_widgets_halted()
            detail_msg = f"Target was running before detach, but is now HALTED at PC = {new_pc_str}."

        for b in ctx["armed_bps"]:
            if b["widget"].winfo_exists() and hasattr(b["widget"], "mark_state_altered"):
                b["widget"].mark_state_altered(reason)

        self.log_msg(f"[STATE ALTERED] {reason} detected on Resume Session! Triggers left disarmed.")
        messagebox.showwarning("Target State Altered During JTAG Detach", detail_msg)

    def reset_target(self):
        def _task():
            with self.jtag_lock:
                try:
                    with OpenOCDSession(timeout=2.0) as ocd:
                        clear_all_ocd_triggers(ocd)
                        ocd.send("reset run")
                        probe_res = probe_openocd_targets(ocd=ocd, emit_event=False)
                    self.target_halted_at_bp = False

                    def _after_rst():
                        if probe_res.get("ok"):
                            self._apply_hart_event_ui(probe_res)
                        else:
                            self.update_hart_badge_state("running")
                        self.log_msg("Cleared triggers and sent 'reset run' to target.")

                    self.after(0, _after_rst)
                except Exception as e:
                    self.after(0, lambda err=str(e): self.log_msg(f"Reset failed (Is OpenOCD running?): {err}"))

        threading.Thread(target=_task, daemon=True).start()

    def on_closing(self):
        self._closing = True
        set_hart_event_callback(None)
        try:
            self.stop_all_activity()
        except Exception:
            pass
        try:
            stop_openocd_console(self.ocd_process)
            self.ocd_process = None
        finally:
            debug_logger.close_on_exit()
            self.destroy()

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
            self._elf_tip.text = f"{fn} [{bits_tag}] — {nv} vars, {nf} funcs, {nl} DWARF lines, {ns} struct/union types"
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
                elif not self.elf64_loader_enabled.get():
                    self.log_msg(
                        "[ELF64 Tip] Symbols & DWARF work immediately in Attach mode. "
                        "To download this 64-bit ELF into target RAM, toggle 'ELF64 (.bin)' ON in OPENOCD."
                    )
        except Exception as e:
            self.log_msg(f"ERROR reading .elf file: {e}")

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
            self.log_msg(
                f"Target Mode: '{choice}' selected for {elf_fn}.{extra_note} "
                "Click 'Load' (if OpenOCD is running) or 'Start OpenOCD' to download & start."
            )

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
                "Soft Halt -> load_image -> run _start init -> halt at main()",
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
        hart0_candidates = [
            t for t in self._known_ocd_targets if ("hart0" in t.lower() or "e51" in t.lower())
        ]
        show_mpfs_hart_warn = bool(
            len(self._known_ocd_targets) > 1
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
                w.is_armed = False
                w.is_halted_here = False
                w.arm_btn.configure(
                    state="normal", text="Arm Breakpoint", fg_color="#00838F", hover_color="#006064"
                )
                w._set_halt_action_buttons(False)
                w.status_lbl.configure(text="Status: Disarmed", text_color="gray")
                w._set_banner_idle(armed=False)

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
                    self.log_msg(
                        f"[Load Complete] '{fname}' ({method_tag}, {tot_kb:.1f} KB in {dt:.2f}s, "
                        f"{rate_kbs:.1f} KB/s) -> running from {entry_hex} on '{hart_used}'."
                    )
                else:
                    self.update_hart_badge_state("halted")
                    halt_sym = res.get("halt_sym", "main")
                    halt_addr = res.get("halt_addr", entry_hex)
                    bp_armed = bool(res.get("bp_armed", False))

                    # Find or create a BreakOnFuncWidget to own the initial halt at main()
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

                    bp_w.func_name.set(halt_sym)
                    bp_w.addr_preview.configure(text=f"-> {halt_addr}")
                    bp_w.active_bp_addr = halt_addr
                    bp_w.set_cmd = f"bp {halt_addr} 2 hw"
                    bp_w.clear_cmd = f"rbp {halt_addr}"
                    bp_w.bp_desc = f"Func: {halt_sym} @ {halt_addr}"
                    bp_w.is_armed = bp_armed
                    bp_w.is_halted_here = True
                    self.target_halted_at_bp = True
                    if bp_armed:
                        bp_w.arm_btn.configure(text="Disarm", fg_color="#C62828", hover_color="#b71c1c")
                    bp_w._refresh_selector_highlights()
                    bp_w.on_breakpoint_hit()

                    self.log_msg(
                        f"[Load Complete] '{fname}' ({method_tag}, {tot_kb:.1f} KB in {dt:.2f}s, "
                        f"{rate_kbs:.1f} KB/s) -> halted at {halt_sym} ({halt_addr}) on '{hart_used}'."
                    )

            self.after(0, _finish)

        threading.Thread(target=_worker, daemon=True).start()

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

    def sync_write_widgets(self, target_widgets=None):
        """Reads live target RAM values once and updates write widgets (excluding MemFileLoader)."""
        self.abort_transfers = False

        if target_widgets is None:
            widgets = [
                w for w in self.scrollable_frame.winfo_children()
                if w.winfo_exists() and hasattr(w, "get_sync_requests")
            ]
        else:
            widgets = [w for w in target_widgets if w.winfo_exists() and hasattr(w, "get_sync_requests")]

        if not widgets:
            self.log_msg("Sync: No write-capable widgets on the workspace to sync.")
            return

        unique_reqs = []
        seen = set()
        active_widgets = []
        for w in widgets:
            reqs = w.get_sync_requests()
            if reqs:
                active_widgets.append(w)
                for key in reqs:
                    if key not in seen:
                        seen.add(key)
                        unique_reqs.append(key)

        if not unique_reqs:
            return

        def _sync_task():
            raw_results = {}
            with self.jtag_lock:
                if self.abort_transfers:
                    return
                try:
                    with OpenOCDSession(timeout=2.5) as ocd:
                        state = ocd.send("[target current] curstate")
                        was_running = "running" in state
                        if was_running:
                            ocd.send("halt; wait_halt")
                        try:
                            for addr, mem_cmd in unique_reqs:
                                resp = ocd.send(f"{mem_cmd} {addr}")
                                m = re.search(r":\s*([0-9a-fA-F]+)", resp)
                                if m:
                                    raw_results[(addr, mem_cmd)] = int(m.group(1), 16)
                        finally:
                            if was_running and not self.target_halted_at_bp:
                                ocd.send("resume")
                except Exception as e:
                    self.after(0, lambda: self.log_msg(f"Sync ERROR (Is OpenOCD connected?): {e}"))
                    return

            def _apply_all():
                synced = 0
                for w in active_widgets:
                    if w.winfo_exists():
                        w.apply_sync_results(raw_results)
                        synced += 1
                self.log_msg(f"Synced {synced} write widget(s) from target RAM.")

            self.after(0, _apply_all)

        threading.Thread(target=_sync_task, daemon=True).start()

    def save_layout(self):
        filepath = filedialog.asksaveasfilename(
            title="Save Dashboard Layout",
            defaultextension=".json",
            filetypes=[("JSON Layouts", "*.json"), ("All Files", "*.*")],
        )
        if not filepath:
            return
        layout_data = []
        for w in self.scrollable_frame.winfo_children():
            if isinstance(w, BaseWidget) and hasattr(w, "get_state"):
                st = dict(w.get_state())
                st.update(w.get_geometry_state())
                layout_data.append(st)
        try:
            with open(filepath, "w", encoding="utf-8") as f:
                json.dump(layout_data, f, indent=4)
            self.log_msg(f"Layout saved successfully ({len(layout_data)} widgets) -> {os.path.basename(filepath)}")
        except Exception as e:
            self.log_msg(f"ERROR saving layout: {e}")

    def load_layout(self):
        filepath = filedialog.askopenfilename(
            title="Load Dashboard Layout",
            filetypes=[("JSON Layouts", "*.json"), ("All Files", "*.*")],
        )
        if not filepath:
            return
        widget_factory = {
            "write": VarSlider,
            "enum_selector": EnumSelectorWidget,
            "roi_crop": RoiCropWidget,
            "read": ReadMonitor,
            "plotter": MemBlockPlotter,
            "loader": MemFileLoader,
            "alive_light": AliveLightWidget,
            "bp_func": BreakOnFuncWidget,
            "bp_line": BreakOnLineWidget,
            "bp_var": BreakOnVarWidget,
        }
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                layout_data = json.load(f)

            self.stop_all_activity()
            self.abort_transfers = False

            for widget in list(self.scrollable_frame.winfo_children()):
                widget.destroy()
            if hasattr(self.scrollable_frame, "_tile_spacer"):
                self.scrollable_frame._tile_spacer = None

            loaded_count = 0
            for state in layout_data:
                w_type = state.get("widget_type")
                cls = widget_factory.get(w_type)
                if cls:
                    new_w = cls(self.scrollable_frame, self)
                    new_w._adopt_children_into_viewport()
                    new_w.set_state(state)
                    new_w.set_geometry_state(state)
                    loaded_count += 1
                else:
                    self.log_msg(f"Warning: Unknown widget_type '{w_type}' skipped.")

            self.log_msg(f"Layout loaded successfully ({loaded_count} widgets) <- {os.path.basename(filepath)}")
        except Exception as e:
            self.log_msg(f"ERROR loading layout: {e}\n{traceback.format_exc()}")

    # --- OPTIONAL DIAGNOSTIC LOGGER CONTROLS ---
    def _toggle_debug_logger(self):
        if self.dbg_log_enabled_var.get():
            verbose = self.dbg_log_level_var.get() == "Verbose TCL"
            fp = debug_logger.enable(verbose_tcl=verbose)
            self.btn_open_dbg_log.configure(state="normal")
            self.log_msg(f"[Debug Log] Recording diagnostics -> {fp}")
        else:
            debug_logger.disable()
            self.log_msg("[Debug Log] Diagnostic file logging paused.")

    def _on_debug_log_level_changed(self, choice: str):
        debug_logger.set_verbose_tcl(choice == "Verbose TCL")
        if debug_logger.enabled:
            self.log_msg(f"[Debug Log] Verbosity set to '{choice}'.")

    def _open_debug_log_file(self):
        ok, info = open_log_file_external(debug_logger.log_filepath)
        if not ok:
            self.log_msg(f"[Debug Log] {info}")

    def log_msg(self, msg):
        debug_logger.log_gui_message(msg)
        self.log_text.configure(state="normal")
        self.log_text.insert("end", msg + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")


if __name__ == "__main__":
    app = ModernOpenOCD_GUI()
    app.mainloop()