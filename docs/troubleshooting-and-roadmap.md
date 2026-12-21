[← Main README](../README.md) · [GUI & Widgets](gui-and-widgets.md) · [OpenOCD & ELF Loading](openocd-and-elf-loading.md) · [Firmware Guidelines](firmware-guidelines.md) · [MCP AI Server](mcp-ai-server.md) · **Troubleshooting & Roadmap**

# Architecture, Failure Modes, Troubleshooting & Roadmap

---

## 1. Modular Package Architecture & System Dataflow

The codebase is organized into **four focused subpackages** (`core/`, `gui/`, `widgets/`, and `mcp_stack/`), an **offline regression suite** (`tests/`), and **two root-level entry points** (`RiscVDebugger.py` and `mcp_server.py`):

```text
RiscVLiveDebugger/
├── RiscVDebugger.py                 # Root GUI launcher (`python RiscVDebugger.py`)
├── mcp_server.py                    # Root headless MCP launcher (`python mcp_server.py`)
├── core/                            # Shared zero-GUI-dependency backend, ELF/DWARF, safety & DSP math
│   ├── ocd_backend.py               # OpenOCD TCP client, multi-hart target sync, daemon lifecycle & .map/.lst parsers
│   ├── riscv_stepping.py            # RV32IMC/RV64IMC 16/32-bit decoder, halted context preview & Step Over/Into engine
│   ├── ocd_elf_loader.py            # Hardware trigger cleanup, objcopy resolver, ELF layout check & RAM image loader
│   ├── ocd_logger.py                # Optional thread-safe diagnostic logger (./logs/ocd_debug_*.log) & ANSI viewer
│   ├── elf_dwarf.py                 # Pure-Python ELF32/ELF64 section/symtab + DWARF (v2-v5) .debug_info parser
│   ├── dwarf_lines.py               # LEB128/string binary readers & DWARF (v2-v5) .debug_line state-machine parser
│   ├── elf_expr_planner.py          # DWARF qualifier/type graph queries & C struct/array/pointer expression planner
│   ├── symbol_safety.py             # Headless symbol validator, ISO-C volatile/const & ELF section cache advisor
│   ├── bp_condition.py              # Zero-eval() conditional breakpoint C/Python compiler & JTAG evaluator
│   ├── read_trigger.py              # Software oscilloscope trigger level parser & edge/level/bitmask evaluator
│   ├── softconsole_launch.py        # SoftConsole (.launch) XML parser & multi-hart Reset / Soft-Restart engine
│   ├── telemetry_export.py          # MATLAB Level-5 .mat (SciPy + pure-Python fallback), .csv & .json snapshot exporter
│   └── waveform_analysis.py         # Pure-Python stats, signal health, step-response solver, radix-2 FFT & grading
├── gui/                             # CustomTkinter dashboard shell, toolbar/session mixins & popups
│   ├── app.py                       # ModernOpenOCD_GUI, ToolTip, 3-bar capsule UI, session persistence & footer log
│   ├── gui_session_hart.py          # SessionHartMixin: OpenOCD start/stop, .launch/reset actions & Detach/Resume
│   ├── gui_launch_dialog.py         # SoftConsole (.launch) importer/editor dialog & GDB-vs-OpenOCD Reset Guide
│   ├── gui_symbols_loader.py        # SymbolsLoaderMixin: .elf/.map/.lst merging, Target Mode gating & ELF64 loader UI
│   ├── gui_polling_sync.py          # PollingSyncMixin: Read All / Auto engine, Refresh Guard, Align Plots & Pause/Export
│   ├── gui_workspace.py             # WorkspaceMixin: 2D grid Arrange, Delete All (hw trigger cleanup), Save/Load JSON
│   ├── gui_autocomplete.py          # Floating dark-mode autocomplete popup, 4-color safety legend & red-border lock
│   └── gui_picker_popup.py          # Reusable dark-mode scrollable popup list picker (tk.Toplevel + CTkScrollbar)
├── widgets/                         # Modular 2D workspace tiles & focused UI/engine mixins
│   ├── widgets_base.py              # BaseWidget (2D grid snap, drag/resize, scrollbars) & word/Q-format codecs
│   ├── widgets_read_monitor.py      # ReadMonitor shell, single-halt multi-ch read loop, Shared/Norm plot & reflow
│   ├── read_monitor_channels.py     # ReadMonitorChannelsMixin: 1..4 channel pills, DWARF state & colored readout column
│   ├── read_monitor_bitfields.py    # ReadMonitorBitfieldsMixin: dynamic 1..64 bitfield inspector & formatters
│   ├── read_monitor_trigger.py      # ReadMonitorTriggerMixin: Free/Single/Normal trigger, Src:, Mark: & Align Plots
│   ├── widgets_writers.py           # Active RAM writers: VarSlider, EnumSelectorWidget & MemFileLoader
│   ├── widgets_telemetry.py         # Passive monitors: MemBlockPlotter & AliveLightWidget
│   ├── widgets_breakpoints.py       # BaseBreakpointWidget shell, left-pane target selector & Func/Line/Var BPs
│   ├── bp_watchlist_mixin.py        # BreakpointWatchlistMixin: virtualized watchlist & RAM-bounded coalesced reader
│   ├── bp_engine_mixin.py           # BreakpointEngineMixin: arm/disarm, conditional poll, Step Over/Into & Resume
│   └── widgets_roi.py               # RoiCropWidget (2D rectangular region selector, linear formulas & 4x4 target sync)
├── mcp_stack/                       # Headless Model Context Protocol (MCP) server stack (avoids shadowing PyPI `mcp`)
│   ├── mcp_server.py                # 4-tier JSON/CLI config loader, 11-tool schemas & dual SDK/stdlib stdio transport
│   ├── mcp_core.py                  # HeadlessDebuggerCore: live JTAG status/reads, OpenOCD auto-start & write/rollback
│   ├── mcp_context.py               # DebuggerContextBase: symbols/source correlation, hart indicator & OCD config
│   ├── mcp_support.py               # Offline DWARF qualifier/type introspection, codecs & startup WritePolicy
│   └── mcp_extensions.py            # Private user extension loader (@api.tool decorator & JSON Schema inference)
├── examples/                        # Reference templates (e.g. mcp_extension_template.py for private MCP tools)
├── tests/                           # Offline pure-Python regression suite (`python tests/run_all_tests.py`)
└── docs/                            # Topic-focused technical guides
```

> **Offline Regression Suite:** Run `python tests/run_all_tests.py` to execute unit and mocked GUI/MCP verification across all modules without physical hardware or OpenOCD.

```text
+---------------------------------------------+   +-----------------------------------------------+
|   Modular GUI (RiscVDebugger.py -> gui/)    |   |   AI Client (Antigravity / VS Code / Claude)  |
|   gui_session_hart   | gui_symbols_loader   |   |   "Verify loop vs spec" / "Analyze buffer"    |
|   gui_polling_sync   | gui_workspace        |   +-----------------------+-----------------------+
|   gui_autocomplete   | widgets/*            |                           | stdio (JSON-RPC 2.0)
|   [Monitors] [Writers/ROI] [Breakpoints]    |                           v
+----------------------+----------------------+   +-----------------------------------------------+
                       |                          |   Modular Headless MCP Server (mcp_stack/)    |
                       |                          |   mcp_server.py  + mcp_server_config.json     |
                       |                          |   mcp_core.py    + core/waveform_analysis.py  |
                       |                          |   mcp_context.py + mcp_support.py (Policy)    |
                       |                          +-----------------------+-----------------------+
                       +------------------------+-------------------------+
                                                |
                                                v
    Shared Core (core/: elf_dwarf / dwarf_lines / elf_expr_planner / symbol_safety / ocd_backend / ocd_logger)
                                                |
+-----------------------------------------------v-----------------------------------------------+
|              OpenOCD Server Process (port 6666 TCL)  --->  JTAG / SWD Hardware                |
|              Target System (PolarFire FPGA Mi-V / PolarFire SoC E51+4xU54 / ARM / ESP32)      |
+-----------------------------------------------------------------------------------------------+
```

---

## 2. Failure Modes, Edge Cases & Limitations

1. **Hardware Watchdog Timers (WDT):** Halting a CPU at a breakpoint—or polling too aggressively with `Read All Auto` / `capture_time_series`—pauses software WDT service loops. Ensure WDT timeouts have ample margin for micro-halts, and disable WDTs during interactive breakpoint stepping.
2. **CPU Micro-Stutters & Peripheral Read Side-Effects:** On non-SBA cores like `MIV_RV32`, every memory read halts the core briefly via the Debug Program Buffer. Keep global `Read All Auto` at conservative rates (`500–1000+ ms`) on hard real-time control loops, and **never** auto-poll hardware FIFO data registers or clear-on-read interrupt status registers.
3. **PolarFire SoC Default `Auto` Hart (`mpfs.hart4_u54_4`) vs. Boot Hart (`mpfs.hart0_e51`):** When OpenOCD initializes PolarFire SoC (`set DEVICE MPFS`), it leaves **`mpfs.hart4_u54_4`** selected as its default current target. Pin **`mpfs.hart0_e51`** (or your active U54 application hart) in **`TARGET HART`** so reads, writes, `reg pc`, and breakpoints address the intended core.
4. **Multi-Core OpenOCD `target smp` All-Stop Behavior:** Vendor `.cfg` scripts group PolarFire SoC harts under `target smp`. Even on bare-metal AMP firmware, OpenOCD's `target smp` halts grouped harts together on breakpoints or Program Buffer reads unless a custom non-SMP `.cfg` is used.
5. **`ELF64 (.bin)` Flat-Binary Edge Cases (`32 MB` Span Cap, `.bss` & LIM Ways):**
   - *`Sparse Multi-Region ELF64 Layout` (> 32 MB):* Caused by loadable sections spanning distant physical banks (e.g., LIM `0x08000000` + DDR `0x80000000` or an uncached LSRAM section missing `(NOLOAD)`). Mark scratch sections `(NOLOAD)` or use GDB over `port 3333`.
   - *`RAM verify mismatch at entry 0x08000000`:* Target RAM is unclocked, write-protected, or allocated to locked L2 cache ways instead of LIM ways.
   - *Stale `.bss` globals after reload:* Ensure `_start` executes from `Entry PC` to zero `.bss`.
6. **Concurrent GUI + MCP Socket Contention:** OpenOCD's TCL server (`port 6666`) processes commands sequentially. Pause high-rate GUI `Auto` polling while running MCP `capture_time_series` sweeps. When halted at a GUI breakpoint, GUI auto-polling pauses automatically and MCP tools inspect halted state without resuming the CPU.
7. **Non-SBA Download Speed & Pre-Initialized RAM:** Program Buffer downloads transfer at roughly `15–60 KB/s` depending on `adapter_khz` (`1–3 s` for `32–64 KB` LIM builds; socket timeouts scale automatically up to `180 s` for larger DDR builds). Target DDR must already be trained/clocked prior to `load_image`.
8. **RISC-V Hardware Trigger Slot Limit:** `MIV_RV32` cores typically synthesize `2` to `4` hardware trigger registers (`tdata1`/`tdata2`). **`Step Over`** temporarily borrows `1` free hardware trigger slot when skipping a function call (`jal`/`jalr`)—if all slots are armed, disarm one trigger or use **`Step Into`**.
9. **Zombie OpenOCD Processes:** Closing the GUI terminates OpenOCD and flushes any active diagnostic `.log`. If Python is force-killed externally, free `port 6666` via `taskkill /F /IM openocd.exe` (Windows) or `pkill openocd` (Linux).
10. **64-Bit Scalar Accesses (`uint64`, `int64`, `double`) — RAM-Atomic vs. Live MMIO/DMA & Slider Bounds:**
    - *Two-Beat Bus Access:* For compatibility with SoftConsole OpenOCD (`0.10.0+dev`) across both RV32 and RV64, 64-bit reads and writes execute paired 32-bit `mdw <addr> 2` and `mww <addr> <lo>; mww <addr+4> <hi>` while the CPU is halted. This is **100% atomic with respect to CPU firmware**, **not** single-beat atomic on AXI4/AHB for free-running 64-bit hardware timers (`mtime`), active DMA descriptors, or write-triggered 64-bit FPGA MMIO registers.
    - *53-Bit Float Precision Guard:* `+ Slider` and `+ ROI` remain restricted to 8/16/32-bit integers so `float64` UI sliders never round off the lower 11 bits of 64-bit integers (`> 2^53`); use `+ Enum`, `+ Mem Loader`, or MCP `write_target_values` (passing `"0x..."` or decimal strings) for bit-exact 64-bit writes.
    - *8-Byte Watchpoints (`+ Var`):* `wp <addr> 8 ...` requires RV64 NAPOT hardware trigger support and 8-byte alignment; RV32 (`MIV_RV32`) triggers default to 4-byte width.

---

## 3. Roadmap & Future Improvements

### 1. Non-Halting Mode via System Bus Access (SBA)

| Characteristic | CPU-Mediated Access (Current) | System Bus Access (SBA) |
| :--- | :--- | :--- |
| **Hardware Mechanism** | Injects `lw`/`sw` instructions executed by the halted RISC-V core's LSU. | Dedicated bus master inside the Debug Module connected directly to AXI4 / AHB / TileLink. |
| **Core Halt Required?** | **Yes** (`halt; wait_halt` ➔ `op` ➔ `resume`). | **No.** Reads and writes occur while the CPU runs at full speed. |
| **D-Cache Coherency** | **Coherent** with the CPU's L1 D-Cache (traverses the core's LSU). | **Non-coherent** (bypasses L1 D-Cache; sees physical RAM/bus only). |
| **Uncached Memory Rule** | Mandatory only for FPGA fabric / DMA-shared data. | **Strictly mandatory for all variables** (cached CPU writes are invisible to SBA). |
| **PolarFire Mi-V Support** | **Supported** (`MIV_RV32` / `MIV_ESS`). | **Not implemented** (omitted to conserve FPGA LUT/fabric resources). |

Adding an optional **"Non-Halting (SBA) Mode"** toggle is planned for RISC-V cores that synthesize SBA (including PolarFire SoC MSS SBA paths) and ARM Cortex-M targets using AHB-AP/AXI-AP.

### 2. Per-Segment Pure-Python `ELF64` Slicing (Toolchain-Free Sparse Multi-Region Loading)
Extracting each `ELF64` `PT_LOAD` segment directly in pure Python into per-segment temporary `.bin` slices (`load_image <seg_i.bin> <p_paddr_i> bin`)—plus optional `NOBITS` `.bss` zero-fill via `mww`—so sparse multi-region `RV64` images (e.g., simultaneous LIM + DDR loadable segments) load without external `objcopy`.

### 3. Per-Widget Multi-Core Pinning & True 64-Bit `mdd`/`mwd` MMIO Mode
- Optional single-beat `mdd` / `mwd` mode on OpenOCD 0.11+ RV64 targets for 64-bit AXI MMIO registers.
- Optional per-widget hart pinning and multi-`.elf`/`.map` association for simultaneous mixed-core AMP monitoring across separate firmware binaries.
