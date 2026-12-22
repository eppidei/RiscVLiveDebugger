# gui/app.py
import json
import os
import sys
import threading
import tkinter as tk
from collections import deque
import customtkinter as ctk

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

SESSION_CONFIG_PATH = os.path.join(_PROJECT_ROOT, ".gui_session.json")

import matplotlib
matplotlib.use("TkAgg")

from core.ocd_backend import (
    AUTO_HART_LABEL,
    DEFAULT_SOFTCONSOLE_GCC_BIN,
    set_hart_event_callback,
    set_requested_target_hart,
    stop_openocd_console,
)
from core.ocd_logger import debug_logger, open_log_file_external
from core.softconsole_launch import (
    RESET_MODES,
    RESET_MODE_HW_HALT,
    RESET_MODE_HW_INIT,
    RESET_MODE_HW_RUN,
    RESET_MODE_RESTART_ALL_HARTS,
    default_launch_profile,
)

from widgets.widgets_breakpoints import (
    BreakOnFuncWidget,
    BreakOnLineWidget,
    BreakOnVarWidget,
)
from widgets.widgets_read_monitor import ReadMonitor
from widgets.widgets_roi import RoiCropWidget
from widgets.widgets_telemetry import AliveLightWidget, MemBlockPlotter
from widgets.widgets_writers import EnumSelectorWidget, MemFileLoader, VarSlider

from gui.gui_polling_sync import PollingSyncMixin
from gui.gui_scroll_perf import SmoothScrollableFrame
from gui.gui_session_hart import SessionHartMixin
from gui.gui_symbols_loader import SymbolsLoaderMixin
from gui.gui_workspace import WorkspaceMixin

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

    def cleanup(self):
        self._cancel()
        self._hide()
        self.widget = None


class ModernOpenOCD_GUI(
    SessionHartMixin,
    SymbolsLoaderMixin,
    PollingSyncMixin,
    WorkspaceMixin,
    ctk.CTk,
):
    def __init__(self):
        super().__init__()
        self.title("RISC-V Live Tuner & Telemetry Dashboard")
        self.geometry("1280x880")

        self.symbol_table = {}
        self.var_symbols = {}
        self.func_symbols = {}
        self.lst_table = {}
        self.lst_addr_to_line = {}
        self.lst_addr_to_insn = {}
        self.elf_info = {}
        self._symbol_sources = {}  # {'elf': {...}, 'map': {...}, 'lst': {...}}
        self.TARGET_MODES = [
            "Attach (Running)",
            "Load .elf & Run (Soft)",
            "Load .elf & Run (Reset)",
            "Load .elf & Break @ main",
            "Load .elf (Launch Config)",
        ]
        self.target_mode_var = ctk.StringVar(value=self.TARGET_MODES[0])
        self.reset_mode_var = ctk.StringVar(value=RESET_MODE_RESTART_ALL_HARTS)
        self.launch_profile = default_launch_profile()
        self._suppress_hw_reset_warn = False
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
        self.acquisition_paused = False
        self._acq_pause_gen = 0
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
        set_requested_target_hart("auto")
        self.target_hart_var = ctk.StringVar(value=AUTO_HART_LABEL)
        self._known_ocd_targets = []
        self._last_hart_evt = None
        self._hart_probe_busy = False
        self._suppress_hart_cb = False
        self._cfg_has_smp = False
        self._closing = False
        self._loading_session_cfg = False
        self._session_save_timer = None

        self.protocol("WM_DELETE_WINDOW", self.on_closing)

        self.build_ui()
        restored = self._load_session_config()
        self._install_session_persistence_traces()
        set_hart_event_callback(self._schedule_backend_hart_event)
        if restored:
            self.log_msg("Ready. Restored OpenOCD & menu settings from last session.")
        else:
            self.log_msg("Ready. Load a .elf or .map file (and optional .lst file for Break on Line).")
        self.after(300, lambda: self.probe_target_harts(silent_if_offline=True))

    def _tip(self, widget, text: str):
        tp = ToolTip(widget, text)
        self._tooltips.append(tp)
        return tp

    def _spawn_widget(self, widget_cls):
        return widget_cls(self.scrollable_frame, self)

    def _make_capsule(
        self, parent, tag_text: str, tag_color: str = "#8A8A8A", border_color: str = "#383838"
    ):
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
        ctk.CTkEntry(ocd_frame, textvariable=self.ocd_exe_path, width=115, height=26).grid(
            row=0, column=2, padx=2, pady=5, sticky="ew"
        )
        btn_exe = ctk.CTkButton(ocd_frame, text="Browse", width=54, height=26, command=self.browse_exe)
        btn_exe.grid(row=0, column=3, padx=(2, 8), pady=5)
        self._tip(btn_exe, "Select openocd executable")

        ctk.CTkLabel(ocd_frame, text="CFG:").grid(row=0, column=4, padx=(4, 4), pady=5)
        ctk.CTkEntry(ocd_frame, textvariable=self.ocd_cfg_path, width=115, height=26).grid(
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

        self.btn_launch_cfg = ctk.CTkButton(
            ocd_frame,
            text="⚙ .launch",
            width=84,
            height=26,
            fg_color="#00838F",
            hover_color="#006064",
            font=("Consolas", 11, "bold"),
            command=self.open_softconsole_launch_dialog,
        )
        self.btn_launch_cfg.grid(row=0, column=10, padx=(0, 6), pady=5)
        self._launch_btn_tip = self._tip(
            self.btn_launch_cfg,
            "SoftConsole (.launch) Importer & Startup/Reset Options:\n"
            "• Directly import a Microchip SoftConsole / Eclipse '.launch' XML file.\n"
            "• Auto-fills OpenOCD .cfg, Extra Cmds (e.g. 'set DEVICE MPFS'), .elf path, Initial Reset,\n"
            "  'thread apply all set $pc=_start', custom entry breakpoint (e.g. 'e51' / 'main'), & Continue.",
        )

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
            width=182,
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
            "• Load .elf & Break @ main: Downloads .elf, runs _start init, and halts at main() / e51().\n"
            "• Load .elf (Launch Config): Executes the SoftConsole Startup sequence configured in '⚙ .launch'.\n"
            "(Load options are greyed out until a valid .elf file is loaded in SYMBOLS or '⚙ .launch'.)",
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
        self.ent_ocd_extra.bind("<Return>", lambda e: (self._refresh_cfg_smp_hint(), self.save_session_config()), add="+")
        self.ent_ocd_extra.bind("<FocusOut>", lambda e: (self._refresh_cfg_smp_hint(), self._schedule_save_session_config()), add="+")
        self.ent_ocd_extra.bind("<KeyRelease>", lambda e: self._schedule_save_session_config(), add="+")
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
            "• Select or type an integer in kHz (e.g. 1000 or 2000): Appends -c \"adapter_khz <khz>\" AFTER -f <.cfg> "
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
            width=185,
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
            width=66,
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
        self.hart_indicator_badge.pack(side="left", padx=(0, 6))
        self._hart_badge_tip = self._tip(
            self.hart_indicator_badge,
            "OpenOCD not connected yet. Start OpenOCD (or click '⟳ Probe' if external OpenOCD is running).",
        )

        self.hart_hint_lbl = ctk.CTkLabel(
            hart_bar,
            text="",
            font=("Consolas", 10),
            text_color="#78909C",
            anchor="w",
        )
        self.hart_hint_lbl.pack(side="left", padx=(2, 4))

        # Self-Explaining Reset / Soft-Restart Group (Right side of Row 2)
        rst_box = ctk.CTkFrame(hart_bar, fg_color="transparent")
        rst_box.pack(side="right", padx=(4, 0))

        sep_rst = ctk.CTkFrame(rst_box, width=1, height=16, fg_color="#333333")
        sep_rst.pack(side="left", padx=(0, 8), pady=2)

        ctk.CTkLabel(
            rst_box, text="RESET:", font=("Consolas", 10, "bold"), text_color="#FFAB91"
        ).pack(side="left", padx=(0, 5))

        self.reset_mode_menu = ctk.CTkOptionMenu(
            rst_box,
            variable=self.reset_mode_var,
            values=RESET_MODES,
            width=226,
            height=24,
            fg_color="#263238",
            button_color="#37474F",
            button_hover_color="#455A64",
            font=("Consolas", 11),
            command=self._on_reset_mode_changed,
        )
        self.reset_mode_menu.pack(side="left", padx=(0, 4))
        self._tip(
            self.reset_mode_menu,
            "Choose Soft-Restart (RAM Entry PC) vs. Hardware Reset (Silicon Boot Vector):\n"
            "• ↻ Restart @ _start (All Harts): [Recommended for RAM / MPFS] Halts, sets PC=_start on ALL harts\n"
            "  ('thread apply all set $pc=_start'), and resumes — preserves firmware downloaded to RAM!\n"
            "• ↻ Restart @ _start (Active Hart): Sets PC=_start only on the selected hart and resumes.\n"
            "• ⚙ Restart (Launch Config): Runs the Run/Restart sequence configured in '⚙ .launch'\n"
            "  (optional reset, multi-hart PC, breakpoint @ e51/main, Continue ON/OFF).\n"
            "• ⚡ HW Reset: init (Halted): OpenOCD 'reset init' — WARNING: on microsemi-riscv.cfg sets PC=0x0!\n"
            "• ⚡ HW Reset: halt (Halted): OpenOCD 'reset halt' — halts after hardware reset without init_regs.\n"
            "• ⚡ HW Reset: run (Boot Vector): OpenOCD 'reset run' — boots from eNVM / Boot ROM (abandons RAM builds!).",
        )

        self.btn_rst = ctk.CTkButton(
            rst_box,
            text="Execute",
            width=68,
            height=24,
            fg_color="#E65100",
            hover_color="#BF360C",
            font=("Consolas", 11, "bold"),
            command=self.reset_target,
        )
        self.btn_rst.pack(side="left", padx=(0, 4))
        self._rst_btn_tip = self._tip(
            self.btn_rst,
            "Execute the selected Reset or Soft-Restart mode (clears stale hardware triggers first)",
        )

        self.btn_rst_help = ctk.CTkButton(
            rst_box,
            text="?",
            width=24,
            height=24,
            fg_color="#37474F",
            hover_color="#455A64",
            font=("Consolas", 11, "bold"),
            command=self.open_reset_behavior_guide,
        )
        self.btn_rst_help.pack(side="left")
        self._tip(
            self.btn_rst_help,
            "Explain GDB (SoftConsole) vs. Direct OpenOCD Reset differences\n"
            "(Entry _start vs. Hardware Reset Vector, microsemi-riscv.cfg PC=0x0, & Multi-Hart SMP)",
        )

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
            "<Return>",
            lambda e: (self._refresh_objcopy_status(auto_fill=False, log_result=True), self.save_session_config()),
            add="+",
        )
        self.ent_objcopy_path.bind(
            "<FocusOut>",
            lambda e: (self._refresh_objcopy_status(auto_fill=False, log_result=False), self._schedule_save_session_config()),
            add="+",
        )
        self.ent_objcopy_path.bind("<KeyRelease>", lambda e: self._schedule_save_session_config(), add="+")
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
        # BAR 3: WIDGET PALETTE & CAPTURE (MONITOR | WRITE / TUNE | BREAKPOINTS | CAPTURE)
        # =====================================================================
        palette_bar = ctk.CTkFrame(self, fg_color="transparent")
        palette_bar.pack(fill="x", padx=20, pady=(3, 6))

        # Group 3A: Passive Telemetry / Read-Only Monitors
        mon_cap = self._make_capsule(palette_bar, "MONITOR", tag_color="#64B5F6", border_color="#283B4A")
        mon_cap.pack(side="left")

        b_read = ctk.CTkButton(
            mon_cap,
            text="+ Read Var",
            width=80,
            height=btn_h,
            fg_color="#0277BD",
            hover_color="#01579B",
            command=lambda: ReadMonitor(self.scrollable_frame, self),
        )
        b_read.pack(side="left", padx=(0, 5), pady=4)
        self._tip(
            b_read,
            "Read single variable (8/16/32/64-bit ints, float & double) with Q-format scaling, 1..64 bitfields, & plot\n"
            "(Note: 64-bit reads use paired 32-bit 'mdw <addr> 2' while CPU is halted — RAM-exact, not atomic for live 64b MMIO counters)",
        )

        b_plot = ctk.CTkButton(
            mon_cap,
            text="+ Mem Plotter",
            width=92,
            height=btn_h,
            fg_color="#8E24AA",
            hover_color="#6A1B9A",
            command=lambda: MemBlockPlotter(self.scrollable_frame, self),
        )
        b_plot.pack(side="left", padx=(0, 5), pady=4)
        self._tip(b_plot, "Dump and plot contiguous RAM arrays as histogram bars or waveforms")

        b_alive = ctk.CTkButton(
            mon_cap,
            text="+ Alive Light",
            width=84,
            height=btn_h,
            fg_color="#FBC02D",
            hover_color="#F9A825",
            text_color="black",
            command=lambda: AliveLightWidget(self.scrollable_frame, self),
        )
        b_alive.pack(side="left", padx=(0, 8), pady=4)
        self._tip(b_alive, "Boolean/heartbeat status indicator lamp (non-zero = TRUE)")

        # Group 3B: Active Target Memory Writers / Tuners
        wrt_cap = self._make_capsule(palette_bar, "WRITE / TUNE", tag_color="#81C784", border_color="#263E2A")
        wrt_cap.pack(side="left", padx=8)

        b_slider = ctk.CTkButton(
            wrt_cap,
            text="+ Slider",
            width=68,
            height=btn_h,
            fg_color="#2E7D32",
            hover_color="#1B5E20",
            command=lambda: VarSlider(self.scrollable_frame, self),
        )
        b_slider.pack(side="left", padx=(0, 5), pady=4)
        self._tip(
            b_slider,
            "Debounced continuous numeric write slider (8/16/32-bit integers — restricted from 64-bit to prevent float slider rounding)",
        )

        b_enum = ctk.CTkButton(
            wrt_cap,
            text="+ Enum",
            width=64,
            height=btn_h,
            fg_color="#3F51B5",
            hover_color="#303F9F",
            command=lambda: EnumSelectorWidget(self.scrollable_frame, self),
        )
        b_enum.pack(side="left", padx=(0, 5), pady=4)
        self._tip(
            b_enum,
            "Discrete mode/choice segmented button writer (uint8..int64, float & double; 64-bit writes paired mww in 1 CPU halt)",
        )

        b_roi = ctk.CTkButton(
            wrt_cap,
            text="+ ROI",
            width=58,
            height=btn_h,
            fg_color="#00ACC1",
            hover_color="#00838F",
            text_color="black",
            command=lambda: RoiCropWidget(self.scrollable_frame, self),
        )
        b_roi.pack(side="left", padx=(0, 5), pady=4)
        self._tip(b_roi, "Interactive 2D rectangular region selector with linear formula outputs")

        b_loader = ctk.CTkButton(
            wrt_cap,
            text="+ Mem Loader",
            width=88,
            height=btn_h,
            fg_color="#F57C00",
            hover_color="#E65100",
            command=lambda: MemFileLoader(self.scrollable_frame, self),
        )
        b_loader.pack(side="left", padx=(0, 8), pady=4)
        self._tip(b_loader, "Batch-upload 8/16/32/64-bit .hex/.dat/.txt buffer data into target RAM")

        # Group 3C: Hardware Breakpoints & Watchpoints (CPU Halting)
        bp_cap = self._make_capsule(palette_bar, "BREAKPOINTS", tag_color="#FF8A65", border_color="#4A2C23")
        bp_cap.pack(side="left")

        b_bpf = ctk.CTkButton(
            bp_cap,
            text="+ Func",
            width=62,
            height=btn_h,
            fg_color="#00838F",
            hover_color="#006064",
            command=lambda: BreakOnFuncWidget(self.scrollable_frame, self),
        )
        b_bpf.pack(side="left", padx=(0, 5), pady=4)
        self._tip(b_bpf, "Hardware execution breakpoint on C function entry (.map)")

        b_bpl = ctk.CTkButton(
            bp_cap,
            text="+ Line",
            width=62,
            height=btn_h,
            fg_color="#00695C",
            hover_color="#004D40",
            command=lambda: BreakOnLineWidget(self.scrollable_frame, self),
        )
        b_bpl.pack(side="left", padx=(0, 5), pady=4)
        self._tip(b_bpl, "Hardware execution breakpoint on source file:line (.lst)")

        b_bpv = ctk.CTkButton(
            bp_cap,
            text="+ Var",
            width=60,
            height=btn_h,
            fg_color="#D84315",
            hover_color="#BF360C",
            command=lambda: BreakOnVarWidget(self.scrollable_frame, self),
        )
        b_bpv.pack(side="left", padx=(0, 8), pady=4)
        self._tip(
            b_bpv,
            "Hardware data watchpoint on variable read/write/access (.elf/.map, 1/2/4/8B)\n"
            "(Note: 8-byte watchpoints require RV64 NAPOT trigger support & 8B alignment; RV32 defaults to 4B)",
        )

        # Group 3D: Global Acquisition Pause / Resume & MATLAB / CSV / JSON Export
        cap_cap = self._make_capsule(palette_bar, "CAPTURE", tag_color="#FFD54F", border_color="#4A3F23")
        cap_cap.pack(side="right")

        self.btn_pause_acq = ctk.CTkButton(
            cap_cap,
            text="⏸ Pause",
            width=72,
            height=btn_h,
            fg_color="#455A64",
            hover_color="#37474F",
            text_color="#DCE4EE",
            command=self.toggle_pause_acquisition,
        )
        self.btn_pause_acq.pack(side="left", padx=(0, 5), pady=4)
        self._tip(
            self.btn_pause_acq,
            "Temporarily freeze all active plot & memory Auto-Poll loops in place (zero JTAG micro-halts).\n"
            "Click '▶ Resume' to restore the exact pre-pause polling & trigger configuration.",
        )

        self.btn_export_data = ctk.CTkButton(
            cap_cap,
            text="📥 Export",
            width=72,
            height=btn_h,
            fg_color="#00897B",
            hover_color="#00695C",
            command=self.export_workspace_data,
        )
        self.btn_export_data.pack(side="left", padx=(0, 8), pady=4)
        self._tip(
            self.btn_export_data,
            "Export all Read Var waveforms (with timestamps, trigger T=0 & Mark: overlays), Mem Plotter RAM dumps\n"
            "(exact 64-bit unsigned raw words), and scalar/bitfield snapshots to MATLAB (.mat), CSV (.csv), or JSON (.json).",
        )

        # =====================================================================
        # 2D WIDGET WORKSPACE, LOG CONSOLE & FOOTER
        # =====================================================================
        self.scrollable_frame = SmoothScrollableFrame(self, corner_radius=10)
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

    # --- PERSISTENT LAST-SESSION MENU CONFIGURATION ---
    def _load_session_config(self) -> bool:
        """Restores OpenOCD exe, cfg, extra args, JTAG speed, objcopy & poll period from last session (TARGET HART always starts at Auto)."""
        if not os.path.isfile(SESSION_CONFIG_PATH):
            return False
        self._loading_session_cfg = True
        try:
            with open(SESSION_CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return False

            exe_p = str(data.get("ocd_exe_path") or "").strip()
            cfg_p = str(data.get("ocd_cfg_path") or "").strip()
            extra_s = str(data.get("extra_ocd_cmds") or "").strip()
            spd_s = str(data.get("jtag_speed") or "").strip()
            objcopy_s = str(data.get("objcopy_path") or "").strip()
            iv_s = str(data.get("read_all_interval") or "").strip()
            rst_mode_s = str(data.get("reset_mode") or "").strip()
            saved_prof = data.get("launch_profile")

            if exe_p:
                self.ocd_exe_path.set(exe_p)
            if cfg_p:
                self.ocd_cfg_path.set(cfg_p)
            if extra_s:
                self.set_ocd_extra_cmds(extra_s)
            if spd_s:
                self.ocd_jtag_speed.set(spd_s)
            if objcopy_s:
                self.set_objcopy_input_path(objcopy_s)
            if iv_s.isdigit():
                self.read_all_interval.set(str(max(250, min(60000, int(iv_s)))))
            if rst_mode_s in RESET_MODES:
                self.reset_mode_var.set(rst_mode_s)
            if isinstance(saved_prof, dict):
                merged_prof = default_launch_profile()
                for k in merged_prof:
                    if k in saved_prof:
                        merged_prof[k] = saved_prof[k]
                self.launch_profile = merged_prof

            # Always start TARGET HART at Auto (OCD Current) with clean default choices
            set_requested_target_hart("auto")
            self.hart_combo.configure(values=self.DEFAULT_HART_CHOICES)
            self._set_hart_combo_display(AUTO_HART_LABEL)
            self._set_hart_badge_offline(connecting=False)

            self._refresh_cfg_smp_hint()
            self._refresh_launch_btn_badge()
            self._refresh_reset_button_style()
            return bool(
                exe_p
                or cfg_p
                or extra_s
                or (spd_s and spd_s != "Default (.cfg)")
                or self.launch_profile.get("launch_name")
            )
        except Exception as exc:
            debug_logger.log_exception("GUI", "Could not load .gui_session.json", exc)
            return False
        finally:
            self._loading_session_cfg = False

    def _install_session_persistence_traces(self):
        def _on_cfg_var_changed(*_args):
            if self._loading_session_cfg:
                return
            self._refresh_cfg_smp_hint()
            self._schedule_save_session_config()

        def _on_var_changed(*_args):
            if self._loading_session_cfg:
                return
            self._schedule_save_session_config()

        self.ocd_exe_path.trace_add("write", _on_var_changed)
        self.ocd_cfg_path.trace_add("write", _on_cfg_var_changed)
        self.ocd_jtag_speed.trace_add("write", _on_var_changed)
        self.read_all_interval.trace_add("write", _on_var_changed)
        self.reset_mode_var.trace_add("write", _on_var_changed)

    def _schedule_save_session_config(self, delay_ms: int = 250):
        if self._loading_session_cfg or self._closing:
            return
        if self._session_save_timer is not None:
            try:
                self.after_cancel(self._session_save_timer)
            except Exception:
                pass
            self._session_save_timer = None
        try:
            self._session_save_timer = self.after(delay_ms, self.save_session_config)
        except Exception:
            pass

    def save_session_config(self):
        if self._loading_session_cfg:
            return
        if self._session_save_timer is not None:
            try:
                self.after_cancel(self._session_save_timer)
            except Exception:
                pass
            self._session_save_timer = None

        payload = {
            "ocd_exe_path": self.ocd_exe_path.get().strip(),
            "ocd_cfg_path": self.ocd_cfg_path.get().strip(),
            "extra_ocd_cmds": self.get_ocd_extra_cmds(),
            "jtag_speed": self.ocd_jtag_speed.get().strip() or "Default (.cfg)",
            "objcopy_path": self.get_objcopy_input_path(),
            "read_all_interval": self.read_all_interval.get().strip() or "1000",
            "reset_mode": self.reset_mode_var.get().strip() or RESET_MODE_RESTART_ALL_HARTS,
            "launch_profile": dict(self.launch_profile) if isinstance(self.launch_profile, dict) else default_launch_profile(),
        }
        tmp_path = SESSION_CONFIG_PATH + ".tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            os.replace(tmp_path, SESSION_CONFIG_PATH)
        except Exception as exc:
            debug_logger.log_exception("GUI", "Failed saving .gui_session.json", exc)
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass

    def after(self, ms, func=None, *args, **kw):
        if threading.current_thread() is not threading.main_thread():
            if getattr(self, "_closing", False):
                return None
            try:
                return super().after(ms, func, *args, **kw)
            except (RuntimeError, tk.TclError):
                return None
        return super().after(ms, func, *args, **kw)

    def on_closing(self):
        self.save_session_config()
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
        if self._closing or not hasattr(self, "log_text") or not self.log_text.winfo_exists():
            return
        self.log_text.configure(state="normal")
        self.log_text.insert("end", msg + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")


def main():
    app = ModernOpenOCD_GUI()
    app.mainloop()


if __name__ == "__main__":
    main()