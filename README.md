# RISC-V Live Memory Tuner, Telemetry & Hardware Breakpoint Dashboard

A standalone, low-intrusion memory inspection, live parameter tuning, hardware breakpoint/stepping, telemetry acquisition GUI, and **headless MCP (Model Context Protocol) AI verification server** for embedded processors and FPGA soft-cores.

While conceived specifically to overcome the limitations of debugging workflows on **Microchip PolarFire SoC and Mi-V (RISC-V)** soft-cores (such as SoftConsole / Eclipse GDB lockups), the architecture connects directly to **OpenOCD's TCL server (`port 6666`)** and is target-agnostic—functioning with any CPU or core supported by OpenOCD (RISC-V, ARM Cortex-M, ESP32, etc.).

---

## Table of Contents

1. [Motivation: The PolarFire / Mi-V Debugging Problem](#1-motivation-the-polarfire--mi-v-debugging-problem)
2. [Target Connection Modes, 64-Bit ELF Loading & When GDB Is Still Required](#2-target-connection-modes-64-bit-elf-loading--when-gdb-is-still-required)
3. [Modular Architecture & Symbol Files (.elf, .map, .lst)](#3-modular-architecture--symbol-files-elf-map-lst)
4. [Firmware Requirements & Best Practices](#4-firmware-requirements--best-practices)
5. [2D Workspace, Toolbars & Widget Reference](#5-2d-workspace-toolbars--widget-reference)
6. [OpenOCD Integration, Diagnostic Logging & External JTAG Handoff](#6-openocd-integration-diagnostic-logging--external-jtag-handoff)
7. [Headless MCP Server & AI-Assisted Verification](#7-headless-mcp-server--ai-assisted-verification)
8. [Getting Started & Typical Workflows](#8-getting-started--typical-workflows)
9. [Failure Modes, Edge Cases & Limitations](#9-failure-modes-edge-cases--limitations)
10. [Roadmap & Future Improvements](#10-roadmap--future-improvements)
11. [License & Attribution](#11-license--attribution)

---

## 1. Motivation: The PolarFire / Mi-V Debugging Problem

Developing real-time embedded firmware on FPGA soft-cores (such as the Microchip Mi-V core implemented in PolarFire FPGA fabric) and multi-hart SoCs (PolarFire SoC `E51` + `4x U54`) reveals significant deficiencies in traditional IDE-based toolchains (e.g., SoftConsole, Eclipse, and GDB):

- **Invasive Halts Destroy Real-Time Systems:** Traditional debugging relies on heavy GDB sessions. Prolonged halts freeze PWM generation, motor commutation, closed-loop PID controllers, and active communication buses, frequently triggering hardware faults.
- **GDB Polling Instability:** Continuous watch-expression polling over GDB often leads to serial/JTAG packet desynchronization, crashing the GDB server and necessitating complete hardware power cycles.
- **Lack of Specialized Instrumentation:** Standard debuggers cannot natively render live time-series plots, decode fixed-point ($Q$-format) fractions, parse arbitrary hardware bitfield slices dynamically, or plot memory arrays as live histograms with independent numeric bases.
- **Heavyweight Footprint:** Requiring a multi-gigabyte IDE installation just to load a RAM test build, tune control parameters, inspect struct/pointer fields, or test hardware on a lab bench introduces unnecessary overhead.

### The Solution

This dashboard bypasses GDB entirely and communicates directly with OpenOCD's lightweight TCL command interface (`port 6666`). Originally built strictly as a passive live-attach tuner, it now supports **both non-intrusive live attachment and direct RAM `.elf` image loading (32-bit `ELF32` natively and 64-bit `ELF64` via optional `objcopy` flat-binary conversion)** while preserving an **Attach-First** safety model:

- **Low-Intrusion Live Tuning & Batch Telemetry:** For live monitoring and parameter adjustments, the core is halted, read/written, and resumed within microsecond windows—protected by a **4-Layer Refresh-Time Safety Guard** that slices large batches into micro-halts (`<= 45 ms`) and auto-throttles JTAG bus load (`<= 65%`).
- **All-in-One ELF/DWARF & C Expression Engine:** Parses `ELF32` and `ELF64` binaries (DWARF v2–v5), `.map`, and `.lst` files with zero external Python packages—unlocking `struct.field`, multi-dimensional arrays (`matrix[1][3]`), and live pointer dereferencing (`*ptr`, `ptr->field`) with `NULL` and alignment fault guards.
- **Live Symbol Autocomplete, 4-Color `volatile`/Cache Safety Advisor & Red-Border Input Lock:** Floating dark-mode autocomplete dropdown (`gui_autocomplete.py` + `symbol_safety.py`) suggests loaded variables, functions, source lines, and DWARF `.member` / `->member` fields, color-codes symbols with an embedded 4-color `volatile`/cache-coherency legend, keeps raw `0x...` hex addresses open for direct hardware register hacking, and locks invalid/unsupported inputs with a red border (`#FF5252`) and disabled JTAG controls until fixed.
- **Hardware Breakpoints with Visual Stop/Next-Step Inspection:** Uses native RISC-V hardware triggers (`bp` and `wp`) to catch faults at full clock speed, snapshot all RAM variables, preview upcoming branch/call/return destinations, and execute **Step Over** / **Step Into** with visual confirmation.
- **Global Multi-Core / Hart Selection & Pre-Start OpenOCD Overrides:** Supports global target hart/core selection (`Auto` or pinned hart/index with automatic target discovery and graceful fallback), pre-CFG Tcl/CLI overrides (e.g., `set DEVICE MPFS` for PolarFire SoC), and pre-start JTAG clock speed overrides (`adapter_khz <khz>` compatible with Microchip SoftConsole OpenOCD builds).
- **Optional GDB-Free `.elf` Target Loading (`ELF32` & `ELF64`):** Downloads compiled 32-bit `.elf` `PT_LOAD` segments natively (`load_image`)—or optionally converts 64-bit `RV64` (`ELF64`) builds via RISC-V GNU `objcopy` into a `Base LMA`-anchored flat `.bin` to work around SoftConsole OpenOCD's 32-bit ELF parser restriction—verifies entry RAM, and launches from `_start` or halts cleanly at `main()`.
- **Optional Zero-Overhead Diagnostic File Logger:** Built-in session logger (`ocd_logger.py`, `OFF` by default) records OpenOCD launch arguments, console streams, ELF load plans, JimTcl responses, and optional raw `port 6666` TX/RX packets to `./logs/ocd_debug_*.log` on demand.
- **Modular Headless MCP Server & Board Config Profiles:** Exposes C source/DWARF correlation, live target telemetry, deterministic waveform/step-response/FFT analysis, and policy-gated supervisor tuning over `stdio` to AI coding assistants (VS Code Copilot, Claude Desktop/Code, Cursor), backed by single-file JSON profiles (`mcp_server_config.json`) while keeping breakpoints, stepping, and write permissions strictly under human control.

---

## 2. Target Connection Modes, 64-Bit ELF Loading & When GDB Is Still Required

Earlier versions of this tool required you to boot firmware from non-volatile memory or use SoftConsole/GDB to load RAM builds before detaching GDB and attaching this GUI. With native `.elf` segment inspection and OpenOCD `load_image` integration, the **`OPENOCD`** toolbar offers a **Target Mode dropdown** supporting two distinct workflows.

### Attach Mode vs. Target `.elf` Load Modes

- **Passive Attach Remains the Default (`Attach (Running)`):** Starting the GUI, clicking **Start OpenOCD**, or even loading an `.elf` file in the **`SYMBOLS`** bar **never** writes code or resets the target automatically. All `"Load .elf ..."` options in the dropdown and the **`Load`** button remain greyed out until a valid executable `.elf` is loaded.
- **Explicit Target `.elf` Download:** Once an executable `.elf` is loaded, you can switch the dropdown from `Attach (Running)` to one of three load strategies and click **`Load`** (mid-session) or **`Start OpenOCD`** (cold start). If the `.elf` file on disk was recompiled, clicking **`Load`** automatically refreshes all symbols, DWARF lines, and segment layouts before downloading.

| Target Mode | OpenOCD Sequence | When to Use |
| :--- | :--- | :--- |
| **`Attach (Running)`** *(Default)* | Passive `curstate` check only (no `halt`, no `reset`, no `load_image`). | Attaching to an already-running board (booted from eNVM/flash/HSS or previously loaded) with zero disruption. |
| **`Load .elf & Run (Soft)`** | `halt; wait_halt` ➔ clear `bp`/`wp` triggers ➔ checked `load_image` (`.elf` or flat `.bin @ Base LMA`) ➔ verify entry halfword (`mdh`) ➔ `reg pc <e_entry>` ➔ `resume`. | Reloading LIM, LSRAM, or pre-initialized DDR firmware **without** pulsing hardware reset (`ndmreset`/`SRST`) on PolarFire FPGA fabric peripherals. |
| **`Load .elf & Run (Reset)`** | `reset init` (fallback `reset halt` / `halt`) ➔ clear triggers ➔ checked `load_image` ➔ verify entry ➔ `reg pc <e_entry>` ➔ `resume`. | Cold-starting targets whose `.cfg` uses `reset-init` hooks to initialize clocks/controllers, or forcing a clean CPU/peripheral reset before loading. |
| **`Load .elf & Break @ main`** | `halt` ➔ clear triggers ➔ checked `load_image` ➔ `reg pc <e_entry>` ➔ hw `bp` at `main()` ➔ `resume` through `_start` (`crt0`). | Catching execution right at the start of `main()` after C startup code finishes initializing `sp`, `gp`, `.data`, and `.bss`, ready to **Step Over / Step Into**. |

---

### Optional 64-Bit ELF (`ELF64` / `RV64`) Target Loading & Its Limitations

#### Why SoftConsole Can Load `ELF64` Files While OpenOCD `load_image` Rejects Them
On 64-bit RISC-V targets such as **Microchip PolarFire SoC (`RV64GC` / `LP64`)**, SoftConsole does **not** use OpenOCD's `load_image` command to download `.elf` executables—it launches `riscv64-unknown-elf-gdb` over TCP `port 3333`, where GDB parses the `ELF64` headers on the host PC and pushes raw memory segments over RSP. By contrast, the OpenOCD build bundled with SoftConsole (`0.10.0+dev`) contains a 32-bit-only ELF header check inside `load_image`, rejecting 64-bit `.elf` containers directly with:
```text
invalid ELF file, only 32bits files are supported
```

#### How the Optional `ELF64 (.bin)` Flat-Binary Loader Works
To load `RV64` (`ELF64`) RAM builds (such as PolarFire SoC LIM builds at `0x08000000`) without launching GDB or SoftConsole:
1. **Explicit Opt-In (`OFF` by Default):** Toggle **`ELF64 (.bin)`** `ON` at the right end of the **`OPENOCD ➔ OCD ARGS`** sub-row and review the limitations confirmation prompt.
2. **Automatic SoftConsole `objcopy` Discovery + Manual Override:** Turning **`ELF64 (.bin)`** `ON` reveals the **`ELF64 BIN`** row, which searches for a RISC-V GNU `objcopy` binary (`riscv64-unknown-elf-objcopy.exe`, `riscv-unknown-elf-objcopy.exe`, `riscv-none-elf-objcopy.exe`, `riscv-none-embed-objcopy.exe`) in:
   - Your custom file or toolchain `bin/` directory entry (click **`Browse`** or paste a folder/file path),
   - Sibling toolchain folders relative to your selected `openocd.exe`,
   - Standard Microchip SoftConsole installations (e.g., `C:\Microchip\SoftConsole-v2022.2-RISC-V-747\riscv-unknown-elf-gcc\bin` and `C:\Microchip\SoftConsole*`),
   - System `PATH` (click **`Auto`** at any time to re-detect).
3. **Exact `Base LMA` Anchoring, Checked Download & Live 4-Stage GUI Log:**
   - When an `ELF64` file is loaded in **`SYMBOLS`**, `inspect_elf_binary_layout()` immediately logs `[ELF64 Info]` with `Entry PC`, `Base LMA..End LMA`, loadable `PT_LOAD` count, payload size, and flat `.bin` span.
   - On **`Load`**, the backend streams four clear stages into the GUI log (`[ELF64 Load 1/4]` through `[4/4]`): converts the `ELF64` to a temporary flat `.bin` via `objcopy -O binary`, halts the selected hart and clears active breakpoints/watchpoints, executes `load_image {<tmp.bin>} 0x<Base_LMA> bin` inside a JimTcl `catch`/`capture` wrapper anchored at the **lowest non-empty `PT_LOAD` physical address (`Base LMA`)** (so byte `0` always lands at the true load base even if `_start` is offset above `Base LMA`), verifies the 16-bit instruction halfword at `Entry PC` (`mdh`), sets `reg pc <Entry PC>`, and removes the temporary `.bin`.

#### Limitations & Requirements of `ELF64 (.bin)` Flat-Binary Loading
Because `objcopy -O binary` strips ELF program headers into a raw byte stream, **keep these six constraints in mind**:

1. **Contiguous Loadable RAM Layout & `32 MB` Span Cap (`(NOLOAD)` Is Mandatory):**
   A flat `.bin` has no per-segment address table; `objcopy -O binary` outputs bytes continuously from `min(p_paddr)` (`Base LMA`) to `max(p_paddr + p_filesz)`, zero-padding any gaps between loadable sections. Small alignment gaps between `.text`, `.rodata`, and `.data` inside the same RAM region (e.g., PolarFire SoC LIM `0x08000000`) are harmless and reported in the log. However, if loadable sections span far-apart physical regions (for example, code in LIM `0x08000000` *and* initialized loadable data in DDR `0x80000000`), `objcopy` would attempt to emit a multi-gigabyte zero-padded file. The loader enforces a **32 MB maximum flat-binary span guard** (`MAX_FLAT_BIN_SPAN_BYTES`) and blocks sparse multi-region `ELF64` layouts—mark uncached scratch/fabric sections (such as `0x60000000`) as **`(NOLOAD)`** in your linker script.
2. **`.bss` (`NOBITS`) Is Not Zeroed by JTAG — Startup `_start` Must Run:**
   `objcopy -O binary` omits `NOBITS` sections (`p_filesz == 0`) such as `.bss` and stack/heap reservations. Zero-initialized C globals rely on your firmware's `_start` (`crt0`) startup routine to clear `.bss` at runtime—which happens automatically in all three load modes (`Soft`, `Reset`, and `Break @ main`, which runs `_start` from `e_entry` up to a hardware breakpoint at `main()`). Do not build custom linker scripts without `.bss` zeroing in `_start` when using flat-binary loading.
3. **PolarFire SoC Multi-Hart Boot Target Selection (`Auto` Defaults to `u54_4`, Not `e51`):**
   On PolarFire SoC (`set DEVICE MPFS`), OpenOCD's `Auto (OCD Current)` target defaults to **`mpfs.hart4_u54_4`**, whereas bare-metal PolarFire SoC firmware normally boots `_start` on **`mpfs.hart0_e51`** (which initializes hardware and wakes the U54 application harts). Because `reg pc <e_entry>` and `resume` operate on OpenOCD's active target hart, leaving `TARGET HART` on `Auto` (`mpfs.hart4_u54_4`) starts Hart 4 at `_start` instead of Hart 0 (or causes `Break @ main` to time out after `2.5 s` if `main()` runs on Hart 0 or Hart 1). **Always select your boot/target hart (typically `mpfs.hart0_e51`) in `TARGET HART` before clicking `Load`**—the confirmation dialog automatically flags a warning if `Auto` is still pointing to a non-Hart-0 core.
4. **No `RV64` ➔ `RV32` Code Conversion (`XLEN` Must Match Target Core):**
   Writing a flat `.bin` over OpenOCD's 32-bit debug bus only bypasses OpenOCD's 32-bit ELF *file parser*; the bytes written into RAM are still 64-bit `RV64` machine instructions (`ld`/`sd`, 64-bit `LP64` pointers) and must execute on a 64-bit core (`XLEN=64`, such as PolarFire SoC `E51` or `U54`). Soft-cores synthesized as 32-bit (`MIV_RV32`, `XLEN=32`) must be compiled as `ELF32` (`-march=rv32... -mabi=ilp32...`), which load natively without `ELF64 (.bin)`.
5. **Writable Volatile RAM & PolarFire SoC LIM Allocation:**
   Flat `.bin` loading writes directly into volatile RAM (LIM, Scratchpad, LSRAM, or pre-initialized DDR). On PolarFire SoC LIM (`0x08000000`), ensure your MSS/HSS L2 cache configuration allocates enough LIM ways to cover the binary; writing into ways configured exclusively as locked L2 cache or unclocked RAM will be caught immediately by the post-load `mdh` entry-point readback verification check.
6. **Passive `Attach (Running)` & Headless MCP Need No `objcopy`:**
   `elf_dwarf.py` parses `ELF64` symbol tables and DWARF v2–v5 sections natively in pure Python. You only need **`ELF64 (.bin)`** when *downloading* a 64-bit image into target RAM from the GUI; live-attaching to an already-running `RV64` target in the GUI or via `mcp_server.py` works immediately with zero external toolchain dependencies.

---

### Conditions Where This Tool Cannot Substitute a Classical GDB / Vendor Chain

Although **`Load .elf`** (native `ELF32` and optional `ELF64 (.bin)`) replaces GDB for day-to-day RAM firmware loading, live tuning, variable watchpoints, and light C-line/instruction stepping, **it is not a full replacement for a classical GDB toolchain (`riscv64-unknown-elf-gdb` / SoftConsole) or vendor programming tools (Libero / FlashPro)** under the following conditions:

1. **Non-Volatile Flash, eNVM, QSPI & FPGA Bitstream Programming:**
   `load_image` writes segments directly into memory-mapped volatile RAM (LIM, LSRAM, ITIM, DTCM, initialized DDR). It **cannot** program FPGA fabric bitstreams (`.stp` / `.job`), configure PolarFire eNVM/sNVM clients, or run flash sector erase/unlock/wear-leveling flows unless custom flash banks are explicitly scripted in OpenOCD. Use **Libero SoC / FlashPro Express** (or dedicated OpenOCD `program` flash scripts) for persistent non-volatile boot images.
2. **Sparse Multi-Region `ELF64` Downloads or Complex Pre-Load `.gdbinit` Bring-Up:**
   If a 64-bit `ELF64` image places initialized loadable `PT_LOAD` segments across non-contiguous memory banks separated by `> 32 MB` (e.g., simultaneous loadable segments in LIM `0x08000000` and DDR `0x80000000`), or relies on multi-step `.gdbinit` scripts to configure PLLs, train DDR, or unlock PMP/MPU regions *before* loading, use `riscv64-unknown-elf-gdb` / SoftConsole so GDB can run pre-load initialization and push each `PT_LOAD` segment individually over port `3333`.
3. **Stack-Frame Local Variables, Register-Allocated Variables & Backtraces (`bt`):**
   GDB evaluates DWARF `.debug_loc` and `.debug_frame` (CFI) rules to track local variables living temporarily on the stack (`sp`/`fp`) or inside CPU registers (`a0`–`a7`, `s0`–`s11`), and unwinds nested call stacks (`backtrace`). This dashboard's DWARF engine targets **global and `static` RAM-resident variables** (plus heap/struct structures reachable via global pointers such as `ptr->field`) and does not unwind call stacks or inspect register-trapped locals.
4. **Unlimited Software Breakpoints, Complex Hit Conditions & RTOS Thread Awareness:**
   This tool uses **non-intrusive RISC-V hardware triggers (`bp ... hw`, `wp`)**, which are bounded by the core's synthesized trigger registers (`tdata1`/`tdata2`, typically 2–4 on `MIV_RV32`). Use GDB when you need dozens of simultaneous software breakpoints (`ebreak` RAM/flash patching), host-evaluated conditional breakpoints (`break foo if i == 500 && err != 0`), or FreeRTOS/Zephyr task-aware thread switching.
5. **Deep Trap / Exception Post-Mortem, Arbitrary CSR Editing & Semihosting:**
   Diagnosing early boot crashes or Synchronous Traps (`mcause`, `mepc`, `mtval`, `mstatus`), editing arbitrary GPR/FPU/CSR registers interactively, invoking target C functions (`call helper()`), simultaneously monitoring mixed harts across distinct per-widget `.elf` images, and JTAG semihosting (`printf` over JTAG) still require a full GDB session.

---

## 3. Modular Architecture & Symbol Files (.elf, .map, .lst)

The codebase is organized into **four focused subpackages** (`core/`, `gui/`, `widgets/`, and `mcp_stack/`) plus **two root-level entry points** (`RiscVDebugger.py` and `mcp_server.py`)—splitting the interactive GUI (`customtkinter` + `matplotlib`) into a slim shell, four GUI mixins, a floating symbol autocomplete/legend controller, and six modular widget tiles, backed by a zero-GUI-dependency shared `core/` package and the 4-layer headless `mcp_stack/` server:

```text
RiscVLiveDebugger/
├── RiscVDebugger.py                 # Root GUI launcher (`python RiscVDebugger.py`)
├── mcp_server.py                    # Root headless MCP launcher (`python mcp_server.py`)
├── core/                            # Shared zero-GUI-dependency backend, ELF/DWARF, safety & DSP math
│   ├── ocd_backend.py               # OpenOCD TCP client, checked load_image, hart sync, RV32/RV64 step & ELF loader
│   ├── ocd_logger.py                # Optional thread-safe diagnostic logger (./logs/ocd_debug_*.log) & ANSI viewer
│   ├── elf_dwarf.py                 # Pure-Python ELF32/ELF64 section/symtab + DWARF (v2-v5) .debug_info parser
│   ├── dwarf_lines.py               # LEB128/string binary readers & DWARF (v2-v5) .debug_line state-machine parser
│   ├── elf_expr_planner.py          # DWARF qualifier/type graph queries & C struct/array/pointer expression planner
│   ├── symbol_safety.py             # Headless symbol validator, ISO-C volatile/const & ELF section cache advisor
│   └── waveform_analysis.py         # Pure-Python stats, signal health, step-response solver, radix-2 FFT & grading
├── gui/                             # CustomTkinter dashboard shell, toolbar/session mixins & autocomplete
│   ├── app.py                       # ModernOpenOCD_GUI, ToolTip, 3-bar capsule UI builder & footer Debug Log controls
│   ├── gui_session_hart.py          # SessionHartMixin: OpenOCD start/stop, OCD ARGS/clock, Hart probe & Detach/Resume
│   ├── gui_symbols_loader.py        # SymbolsLoaderMixin: .elf/.map/.lst merging, Target Mode gating & ELF64 loader UI
│   ├── gui_polling_sync.py          # PollingSyncMixin: Read All / Auto micro-halt engine, Refresh Guard & Sync Target
│   ├── gui_workspace.py             # WorkspaceMixin: 2D grid Arrange, Delete All (hw trigger cleanup), Save/Load JSON
│   └── gui_autocomplete.py          # Floating dark-mode autocomplete popup, 4-color safety legend & red-border lock
├── widgets/                         # Modular 2D workspace tiles (monitors, writers, ROI & breakpoints)
│   ├── widgets_base.py              # BaseWidget (2D grid snap, drag/resize, scrollbars) & word/Q-format codecs
│   ├── widgets_read_monitor.py      # ReadMonitor (independent Type/Fmt, Q-format Frac, 1..32 bitfields, plot/portrait)
│   ├── widgets_writers.py           # Active RAM writers: VarSlider, EnumSelectorWidget & MemFileLoader
│   ├── widgets_telemetry.py         # Passive monitors: MemBlockPlotter & AliveLightWidget
│   ├── widgets_breakpoints.py       # BaseBreakpointWidget (STOPPED/NEXT inspector, Step Over/Into), Func/Line/Var BPs
│   └── widgets_roi.py               # RoiCropWidget (2D rectangular region selector, linear formulas & 4x4 target sync)
├── mcp_stack/                       # Headless Model Context Protocol (MCP) server stack (avoids shadowing PyPI `mcp`)
│   ├── mcp_server.py                # 4-tier JSON/CLI config loader, 11-tool schemas & dual SDK/stdlib stdio transport
│   ├── mcp_core.py                  # HeadlessDebuggerCore: live JTAG status/reads, waveform store & write/rollback
│   ├── mcp_context.py               # DebuggerContextBase: symbols/source correlation, hart indicator & OCD config
│   └── mcp_support.py               # Offline DWARF qualifier/type introspection, codecs & startup WritePolicy
├── mcp_server_config.json           # Multi-board MCP startup config template & inline supervisor write_policy
├── requirements.txt                 # customtkinter, matplotlib (optional: mcp for official SDK transport)
├── README.md
├── LICENSE                          # Apache 2.0
└── NOTICE
```

### System Dataflow

```text
+---------------------------------------------+   +-----------------------------------------------+
|   Modular GUI (RiscVDebugger.py -> gui/)    |   |   AI Client (VS Code / Claude / Cursor)       |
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
  - Thread-safe Mutex Lock & Halted-State Preservation (never resumes human-halted cores)
  - Live Autocomplete, Red-Border Invalid Lock & 4-Color Volatile / Cache Coherency Advisor
  - Global Target Hart / Core Sync with Automatic Discovery & Graceful Fallback
  - 4-Layer Refresh Guard: Micro-Halt Slicing (<=45 ms) & Duty-Cycle Throttle (<=65%)
  - Hardware Triggers + Watchpoint-Aware Cleanup -> Stop/Next-Step + Step Over / Step Into
  - Native ELF32 load_image + Optional ELF64 objcopy Flat-.bin Loader & Supervisor Write Rollback
  - Optional Zero-Overhead Session Diagnostic Logger (./logs/ocd_debug_*.log)
                                                |
+-----------------------------------------------v-----------------------------------------------+
|                                    OpenOCD Server Process                                     |
|        (Pre-CFG Extra Cmds + Post-CFG adapter_khz Clock + Colorized Console Stream)           |
+-----------------------------------------------+-----------------------------------------------+
                                                |
                                 JTAG / SWD Hardware Interface
                                 (Microchip FlashPro / FTDI / J-Link)
                                                |
+-----------------------------------------------v-----------------------------------------------+
|                         Target System (PolarFire FPGA / PolarFire SoC)                        |
|  +-----------------------------+                 +-----------------------------------------+  |
|  |  Mi-V / E51+U54 RISC-V Core | <---Bus--->     |    LIM / Uncached LSRAM / DDR / ITIM    |  |
|  |   (Debug Program Buffer)    |                 |      Mapped via .elf / .map / .lst      |  |
|  +-----------------------------+                 +-----------------------------------------+  |
+-----------------------------------------------------------------------------------------------+
```

### Managing `.elf`, `.map`, and `.lst` Without Confusion

The **`SYMBOLS`** capsule (and `load_firmware_context` in MCP) supports three compiler artifacts—from a minimal `.map`-only setup up to full DWARF `.elf` inspection—and prevents stale-file mix-ups automatically:

| File Button | Role & What It Unlocks | Redundancy When `.elf` (with `-g`) Is Loaded |
| :--- | :--- | :--- |
| **`Load .elf`** *(Recommended)* | **All-in-One:** Extracts `.symtab` RAM variables/functions + ELF data section metadata, DWARF `.debug_line` C source lines (plus local `.c`/`.h` snippets), DWARF `.debug_info` struct/union/array/pointer layouts & `volatile`/`const` qualifiers, and `ELF32`/`ELF64` `PT_LOAD` layout metadata (`Base LMA`, `Entry PC`, flat `.bin` span) for target loading. | **Makes `.map` and `.lst` optional.** Status labels automatically display `(via .elf)` and `(lines via .elf)` in cyan, and unlocks 4-color `volatile`/cache advisories in widget autocomplete. |
| **`Load .map`** | **Classic Standalone Mode:** Parses GNU Linker `.map` files for global RAM variable addresses, 1D arrays (`arr[3]`), raw pointer dereferences (`*ptr`), and function entry points. | Redundant for symbol addresses once `.elf` is loaded (still supported standalone for stripped builds; symbols show in neutral gray as unverified for `volatile`). |
| **`Load .lst`** | **Optional Disassembly Text:** Parses `objdump -S` listing files for interleaved human-readable assembly mnemonics and `file.c:line` addresses. | Optional once `.elf` is loaded; adds exact `objdump` mnemonic text alongside live RV32IMC instruction decoding. |
| **`✕` (Clear)** | Clears all loaded symbol tables, re-validates all open widget entries, and snaps Target Mode back to safe `Attach (Running)`. | — |

- **Priority Merging & Build-Mismatch Guard:** When multiple files are loaded, symbols merge deterministically (**`.elf` > `.map` / `.lst`**). Both the GUI and MCP server cross-check file modification timestamps (`> 5 min` skew warning) and shared symbol addresses—warning or prompting immediately if two files belong to different firmware builds, and auto-reloading when `.elf` is recompiled on disk.

### Supported C Expression Syntax in Widgets & MCP Tools

| Expression Example | Supported Interfaces | Minimum Symbol File Required |
| :--- | :--- | :--- |
| `motor_speed` or `0x60000010` | All GUI widgets & MCP read/capture/write tools | `.map` or `.elf` (or none for raw `0x` hex) |
| `my_array[3]` or `my_array[0x03]` | All GUI widgets & MCP read/capture/write tools | `.map` (uses explicit `Type` stride) or `.elf` (uses DWARF stride) |
| `matrix[1][3]`, `cfg.pid.kp`, `sensors[2].val` | All GUI widgets & MCP read/capture/write tools | **`.elf`** compiled with `-g` (resolves static byte offsets & anonymous unions) |
| `*ptr`, `*(ptr + 2)` | GUI `Read Var` & MCP `read_target_values` / `capture_*` / `write_target_values` | `.map` or **`.elf`** (live two-stage RAM pointer dereference) |
| `ptr->field`, `ptr[2].gain`, `sys.p_cfg->limit` | GUI `Read Var` & MCP `read_target_values` / `capture_*` / `write_target_values` | **`.elf`** compiled with `-g` (live pointer chain with `NULL` & `ALIGN` guards) |

*Selecting a DWARF-backed symbol from autocomplete or pressing `<Return>` automatically selects its exact C primitive `Type` (`uint8`..`int32`, `Fmt="Float"` for 32-bit floats, array `Count` in `Mem Plotter`, and byte width `1`/`2`/`4` in `Break on Var`). Uninitialized (`0x00000000`) or misaligned pointers safely report `NULL` or `ALIGN`/`UNALIGNED` without faulting the Mi-V Debug Program Buffer.*

---

## 4. Firmware Requirements & Best Practices

To enable live parameter modification, telemetry acquisition, target `.elf` loading, and hardware breakpoints without unexpected optimization or linker side effects, follow five core rules:

### 1. Always Declare Monitored & Tuned Variables as `volatile` (Compiler Barrier)
If a variable is not marked `volatile`, GCC's optimization passes (`-O1`, `-O2`, `-O3`, `-Os`) cache the value inside CPU registers (`s0`–`s11`, `a0`–`a7`) across loop iterations and omit physical memory loads or stores. *(Tip: Both the GUI's colorized autocomplete popup and MCP's `query_symbols_and_types` automatically audit DWARF `DW_TAG_volatile_type` qualifiers to highlight `volatile` variables in **Green** and non-`volatile` variables in **Amber**!)*

```c
/* INCORRECT: Compiler may keep value in a CPU register forever (shown in Amber in GUI) */
uint32_t motor_target_rpm = 1000;

/* CORRECT: Forces CPU to emit actual lw/sw instructions on every access (shown in Green in GUI) */
volatile uint32_t motor_target_rpm = 1000;
```

### 2. Global or File-Scope Static Linkage (RAM Residency)
Variables must reside permanently in RAM rather than temporarily on the function call stack (`sp`):
- With **`.map` only**, use **global linkage** (declared outside functions without `static`, or exposed via `-fdata-sections`).
- With **`.elf` (DWARF `-g`)**, both global variables and file-scope `static` RAM variables—including structs, nested unions, arrays, and global pointers to heap/driver structs—are discovered automatically.
- **Multi-Core Single-`.elf` Naming Tip:** On multi-hart builds linked into a single `.elf` (such as PolarFire SoC `e51.c` + `u54_1.c`..`u54_4.c`), give per-hart variables distinct names (e.g., `count_sw_ints_h1`..`h4`) or group them in a hart-indexed array/struct (`hart_ctx[1].state`) rather than repeating identical file-scope `static` variable names across multiple `.c` files.

### 3. Uncached Memory (LSRAM) & Mandatory `(NOLOAD)` for `.hex`, `ELF32` & `ELF64 (.bin)` Loading
On Microchip Mi-V and PolarFire SoC cores, OpenOCD accesses memory when halted by injecting RISC-V load/store instructions into the **Debug Program Buffer** through the **halted CPU's own Load/Store Unit (LSU)** and L1 D-Cache:

- **CPU-Only Control Variables (Cached RAM Works):** Global `volatile` variables written by the GUI/MCP and read exclusively by the CPU remain coherent even in cached RAM.
- **FPGA Fabric / DMA Monitor Buffers (Uncached LSRAM Mandatory):** Buffers updated directly by **FPGA fabric logic (AXI4 master / DMA)** bypass the CPU's D-Cache and must be placed in **uncached LSRAM** (e.g., `0x60000000`) so the CPU's LSU reads physical RAM directly.
- **Critical `(NOLOAD)` Rule for `.hex` Generation, `load_image`, AND `ELF64 (.bin)` `objcopy`:** Always mark uncached telemetry/scratch sections `(NOLOAD)` in your linker script (`.ld`) and leave them uninitialized at file scope. This prevents multi-hundred-megabyte address gaps in Libero `.hex` files, stops OpenOCD `load_image` from writing into uninitialized fabric sections, *and* prevents `objcopy -O binary` from exceeding the `32 MB` flat-binary span cap during **`ELF64 (.bin)`** downloads.

```c
/* Uninitialized at global scope so linker honours (NOLOAD); clear in main() if needed */
__attribute__((section(".uncached_lsram"))) volatile uint32_t telemetry_histogram[64];
```

```ld
/* In your linker script (.ld): */
MEMORY
{
    DDR_CACHED (rwx)    : ORIGIN = 0x80000000, LENGTH = 256M
    LSRAM_UNCACHED (rw) : ORIGIN = 0x60000000, LENGTH = 64K
}

SECTIONS
{
    .uncached_lsram (NOLOAD) :
    {
        *(.uncached_lsram*)
    } > LSRAM_UNCACHED
}
```

### 4. Making C Functions Visible in `Break on Func` (`noinline` & `BP_TAG`)
Under `-O1`/`-O2`/`-O3`/`-Os`, GCC automatically inlines small or single-caller functions, removing their standalone entry address. Use `__attribute__((noinline, used))` for diagnostic functions—or drop a zero-overhead `BP_TAG` assembly label onto any C line to expose it even in `.map`-only mode:

```c
#ifdef ENABLE_LIVE_TUNING
    #define DEBUG_FUNC __attribute__((noinline, used))
#else
    #define DEBUG_FUNC static inline
#endif

#define BP_TAG(name) __asm__ volatile (".global " #name "\n" #name ":\n")
```

### 5. Isolate Instrumentation with Build-Controlled Preprocessor Guards
Add `ENABLE_LIVE_TUNING` under **Project Properties ➔ C/C++ Build ➔ Settings ➔ GNU RISC-V Cross C Compiler ➔ Preprocessor (`-D`)** in your `Debug` configuration, and omit it in `Release` so production builds compile with zero instrumentation overhead.

---

## 5. 2D Workspace, Toolbars & Widget Reference

### Grouped 3-Bar Capsule Toolbar & Diagnostic Footer
Controls are organized into seven labeled capsules across three compact top bars—plus an optional diagnostic logger bar in the footer—with hover tooltips on every control:

1. **Bar 1 — `OPENOCD` (3 Compact Sub-Rows + 1 Collapsible `ELF64 BIN` Row):**
   - **Connection Row:** `openocd.exe` and `.cfg` selectors, **Start / Stop OpenOCD**, **Detach / Resume Session** (external JTAG handoff), **Reset CPU**, **Target Mode Dropdown** (`Attach (Running)` / `Load .elf & Run (Soft)` / `Load .elf & Run (Reset)` / `Load .elf & Break @ main`), and **Load**.
   - **`OCD ARGS` Sub-Row:** Pre-start **Extra Cmds** entry (for Tcl/CLI overrides applied *before* `-f <.cfg>`, such as `set DEVICE MPFS` on PolarFire SoC) + **`✕`** clear button, pre-start **JTAG Clock (`kHz`)** selector (`Default (.cfg)` or custom integer kHz applied *after* `-f <.cfg>` via `adapter_khz <khz>`), and the optional **`ELF64 (.bin)`** switch (`OFF` by default). Pre-start fields lock automatically while a managed OpenOCD instance is running.
   - **`TARGET HART` Sub-Row:** Global target hart/core selector (`Auto (OCD Current)`, discovered target names such as `mpfs.hart0_e51`, or hart indices `0..4` / `hart0..hart4`), **`⟳ Probe`** live target discovery button, color-coded **Live Hart Status Badge** (showing active hart, running/halted state, total hart count, and a per-hart state table on hover), and `.cfg` / `MPFS` **`SMP` hint** indicator.
   - **`ELF64 BIN` Sub-Row *(Collapsible — visible only when `ELF64 (.bin)` is `ON`)*:** **`Objcopy / Bin`** path entry (accepts either a toolchain `bin/` directory like `C:\Microchip\SoftConsole-v2022.2-RISC-V-747\riscv-unknown-elf-gcc\bin` or a direct `*objcopy.exe` path), **`Auto`** discovery button, **`Browse`** button, and a live **`✔ <objcopy.exe>` / `⚠ Objcopy Missing`** resolution badge.
2. **Bar 2 — `SYMBOLS` | `LIVE SYNC` | `LAYOUT`:**
   - **`SYMBOLS`:** **Load .elf**, **Load .map**, **Load .lst**, and **`✕`** (clear symbols).
   - **`LIVE SYNC`:** **Read All**, **Auto** switch + **`ms`** period, **Sync Target**, and **Align Plots**.
   - **`LAYOUT`:** **Arrange**, **Load**, **Save**, and **Delete All**.
3. **Bar 3 — `MONITOR` | `WRITE / TUNE` | `BREAKPOINTS`:** Groups all 10 widget spawners by hardware impact—passive readers (`+ Read Var`, `+ Mem Plotter`, `+ Alive Light`), active RAM writers (`+ Slider`, `+ Enum`, `+ ROI`, `+ Mem Loader`), and CPU-halting hardware triggers (`+ Func`, `+ Line`, `+ Var`).
4. **Footer — Optional Diagnostic Logger (`Debug Log` | `Standard` / `Verbose TCL` | `Open Log`):** Right-aligned footer controls (`OFF` by default for zero polling overhead) to toggle timestamped session logging into `./logs/ocd_debug_*.log`, switch verbosity on the fly, and open the active `.log` file in your system editor.

### Free-Form 2D Tile Workspace & Layout Controls
Every widget is a movable, resizable 2D tile snapped to a `20 px` grid (`widgets_base.py`):
- **Move (`⠿`) & Resize (`◢`):** Drag the top-left `⠿` handle to position tiles side-by-side; drag the bottom-right `◢` grip to resize. Automatic viewport scrollbars appear whenever a tile is resized smaller than its natural content.
- **Portrait / Landscape Auto-Reflow (`ReadMonitor`):** Resizing a `Read Var` tile taller than wide automatically reflows controls vertically and rotates its time-series plot into a vertical strip chart (`Auto-X`, `X-Min`, `X-Max`).
- **Arrange (`Arrange`):** Packs scattered or overlapping tiles neatly into open 2D grid gaps while preserving visual row/column order and custom tile sizes.
- **Save / Load (`layout.json`):** Persists all widgets, data types, independent display formats, dynamic bitfields, and `(x, y, w, h)` geometry. *(If a `layout.json` is loaded before `.elf`/`.map`, saved symbol names stay intact in a red-locked state and unlock automatically the moment symbol files are loaded. Global `Read All Auto` and `ELF64 (.bin)` always start safely as `OFF`.)*
- **Clear Workspace (`Delete All`):** Prompts for confirmation, cancels all active polling/debounce timers and Matplotlib figures, destroys all tiles, and automatically runs `clear_all_ocd_triggers()` (`rbp all` plus per-address `rwp <addr>` watchpoint removal) on OpenOCD if any hardware triggers were armed so the target never halts on an orphaned trigger (with an option to resume the CPU if currently halted).

---

### Live Symbol Autocomplete, Red-Border Lock & 4-Color Safety Advisor (`gui_autocomplete.py` & `symbol_safety.py`)

Every target/variable entry across all 10 widgets attaches a **`SymbolAutocomplete`** controller:

- **Floating Scrollable Dropdown & DWARF Member Completion:** Click an empty/locked entry, type any prefix/substring, or press **`↓`** to open a dark-mode `Toplevel` suggestion list that floats above compact resized tiles without clipping. Navigate with **`↑`/`↓`**, commit with **`Tab`/`Enter`** or mouse click, and dismiss with **`Esc`**. When an `.elf` with `-g` is loaded, selecting or typing `struct_var.` or `ptr->` automatically expands into that struct/union's member fields with byte offsets (`+0x14`), and array picks insert `[0]` with `0` pre-selected for quick index editing.
- **Raw `0x...` Hex Pass-Through & Red-Border Control Lock:**
  - **Raw `0x...` Hex Allowed:** Direct memory addresses (e.g., `0x60000010`) are always accepted so you can hack on memory-mapped FPGA fabric or peripheral registers absent from `.symtab`.
  - **Strict Invalid-Input Lock (`#FF5252` Red):** Unknown names, typos, unprefixed decimal numbers, `.text` function names typed into RAM variable slots, or bare struct/array names in scalar widgets **turn both the entry border and outer widget tile border bright red (`#FF5252`)** and lock that widget's JTAG controls (`Read Now`, `Auto`, slider drag, enum buttons, `Upload`, `Write Now`, `Arm Breakpoint`) until resolved. *(On `RoiCropWidget`, unchecking an unused row's `On` checkbox cleanly bypasses that row without locking the tile.)*
- **Non-Blocking 4-Color `volatile` & Cache-Safety Legend:** Every dropdown includes an embedded **4-color Legend Footer** and hover tooltip giving quick, non-blocking "good-to-know" guidance tailored to the widget's role (scalar reader/writer vs. block DMA/buffer tool):

| Color | Legend Tier | Good-to-Know Meaning |
| :--- | :--- | :--- |
| **Green (`#69F0AE`)** | **Guideline-Safe** | Declared `volatile` in C (safe for CPU JTAG tuning/monitoring), or placed in uncached/MMIO/FPGA fabric memory (`.uncached`, `nocache`, `.dma`, `0x4000_0000..0x7FFF_FFFF`, `0xA000_0000+`) for block dump/loader tools. |
| **Amber (`#FFD740`)** | **Check `volatile` / Cache** | Non-`volatile` variable in DWARF (GCC `-O1`/`-O2` may cache in a register), `const`/`.rodata` target in a write widget, or standard cached RAM/DDR (`0x8000_0000+`, `.data`/`.bss`) in a block buffer tool where DMA/FPGA sharing would require uncached RAM. |
| **Cyan (`#4DD0E1`)** | **Raw `0x` Hex** | Manual `0x...` hex address override (unverified against C symbol table). |
| **Gray (`#CFD8DC`)** | **`.map` (No DWARF) / Code** | Address resolved from a `.map` file or stripped `.elf` without DWARF `-g` qualifier info, or hardware execution breakpoint target (`Func` / `Line`). |

---

### Global Batch Polling & Refresh-Time Safety Guard (`LIVE SYNC`)

#### 1. One-Shot Batch Snapshot (`Read All`)
Collects every active, valid **`Read Var`**, **`Alive Light`**, and **`Mem Plotter`** widget on the workspace, deduplicates identical `(address, command, count)` reads, evaluates dynamic pointer chains, and updates all monitors in one coordinated JTAG transaction. *(Also runs automatically in halted-only mode whenever a breakpoint hits or steps.)*

#### 2. Periodic Global Polling (`Read All + Auto`) & 4-Layer Refresh Guard
Toggling **`Auto`** next to **`Read All`** polls all workspace monitors inside a single unified timer loop:
- **Safe Defaults & Explicit Hardware Warning:** Defaults to **`OFF`** at **`1000 ms`** (`1 Hz`) with a hard **`250 ms` minimum floor** (`4 Hz` max). Displays a hardware usage-limitations confirmation dialog on first activation (and whenever `< 500 ms` is chosen), consolidates any individual widget `Auto` or `Align Plots` timers to eliminate duplicate CPU halts, and prompts to skip heavy `Mem Plotter` dumps (`> 256` words) during continuous ticks.
- **4-Layer Refresh-Time Safety Guard:**
  1. **Micro-Halt Slicing (`<= 16` reads, `<= 128` words, `<= 45 ms` max halt):** Automatically releases the running CPU (`resume`) for a `3 ms` execution breather between slices so PWM/PID ISRs and software watchdogs continue servicing hardware.
  2. **Oversized Batch Confirmation (`> 1024` words):** Warns before executing huge manual block dumps on a running target.
  3. **Overrun & JTAG Duty-Cycle Auto-Throttling (`> 65%` bus load):** Tracks wall-clock lock + JTAG transfer times across a rolling 1-second window. If refresh duration exceeds budget for 3 consecutive ticks or cumulative JTAG occupancy exceeds `650 ms/s`, poll periods automatically scale upward (`1.5x`) with a `[Refresh Guard]` log notice.
  4. **3-Strike Failure Circuit Breaker:** Automatically pauses `Auto` polling after 3 consecutive JTAG communication errors.

#### 3. Write Widget Pull (`Sync Target`) & Lockstep Tracing (`Align Plots`)
- **`Sync Target`:** Reads live target RAM once and silently updates valid `VarSlider`, `EnumSelectorWidget`, and `RoiCropWidget` controls to match current firmware state without echoing writes back to RAM.
- **`Align Plots`:** Locks multiple `Auto`-polling `Read Var` plots onto the longest-running master trace's X axis (`NaN` pre-padded) and samples them together in one halt cycle.

---

### Live Telemetry & Control Widgets (`widgets_read_monitor.py`, `widgets_telemetry.py`, `widgets_writers.py` & `widgets_roi.py`)

#### Independent Hardware `Type` vs. Display `Fmt`
Across all three monitor widgets (**`+ Read Var`**, **`+ Mem Plotter`**, and **`+ Alive Light`**), **memory access type (`Type`)** and **visual display base (`Fmt`)** are completely independent:
- **`Type` (`uint8`, `uint16`, `uint32`, `int8`, `int16`, `int32`):** Controls JTAG access width (`mdb` / `mdh` / `mdw`), array stride, two's-complement sign extension, and progress-bar bounds.
- **`Fmt` (`Dec`, `Hex`, `Bin`, `Oct`, `Float`):** Re-renders cached raw words and plot axes **instantly with zero JTAG traffic**—including zero-padded hex (`0x00FF`), nibble-grouped binary (`0b1010_0101`), octal (`0o377`), and IEEE-754 16/32-bit float decoding.

#### 1. Variable Read Monitor (`+ Read Var` / `widgets_read_monitor.py`)
- **Static, Struct, Array & Dynamic Pointer Expressions:** Supports loaded RAM symbols, static DWARF struct/array expressions, runtime pointer chains (`*ptr`, `ptr->field`), and raw `0x` hex addresses.
- **Independent `Type` & `Fmt`:** Auto-scales readout font sizes so full 16/32-bit grouped binary and octal strings stay legible without clipping, and formats plot Y-axis (or portrait X-axis) ticks to match `Fmt`.
- **Fixed-Point Scaling (`Frac`):** Converts raw integers ($Q$-format) in `Dec` mode into engineering units:
  $$\text{Displayed Value} = \frac{\text{Raw Integer}}{2^{\text{Frac Bits}}}$$
- **Dynamic Bitfield Inspector (`Bitfields`, `1 .. Data Width`):** Configurable **`Num Bitfields`** (`-` / `+` buttons or direct entry) scaling dynamically up to **`8`** (`uint8`/`int8`), **`16`** (`uint16`/`int16`), or **`32`** (`uint32`/`int32`) rows. Includes automatic `Type`-change clamping with non-destructive field backup, a one-click **`Fill 0..N-1`** sequential bit populator, and an independent **`BF Fmt`** selector (`Dec+Hex`, `Dec`, `Hex`, `Bin`).
- **Live Time-Series Plot (`Plot`):** Configurable buffer depth, `Auto-Y` (or portrait `Auto-X`) scaling, and manual axis bounds.

#### 2. Memory Block Plotter (`+ Mem Plotter` / `widgets_telemetry.py`)
- Dumps contiguous arrays (`uint8`..`int32`) with automatic `128`-word micro-halt slicing when the CPU is running, rendering **Bar (Histogram)** or **Line (Waveform)** plots. Accepts bare array/buffer symbol names (auto-filling `Type` and array `Count` from DWARF) or raw `0x` hex base addresses.
- Supports independent **`Fmt`** (`Dec`, `Hex`, `Bin`, `Oct`, `Float` buffer decoding) on Y-axis ticks plus a live mouse-hover inspector (`[index | +0xOffset] = formatted_value`).

#### 3. Alive Light Indicator (`+ Alive Light` / `widgets_telemetry.py`)
- Displays **Green (`TRUE (<formatted_val>)`)** when non-zero, **Gray (`FALSE (<formatted_val>)`)** when zero, and **Red** on JTAG/locked errors, with independent **`Type`** and **`Fmt`** selectors.

#### 4. Variable Write Slider (`+ Slider` / `widgets_writers.py`)
- Continuous parameter tuning (`uint8`..`int32`) debounced by `200 ms` while dragging, with live autocomplete and red-border slider locking on invalid targets.

#### 5. Discrete Choice / Enum Switcher (`+ Enum` / `widgets_writers.py`)
- Single-click state switcher supporting `uint8`..`int32` and IEEE-754 `float` via `Label1:Val1, Label2:Val2` pairs (e.g., `IDLE:0, CLOSED_LOOP:1, FAULT_TEST:2`).

#### 6. 2D Rectangular Region Selector (`+ ROI` / `widgets_roi.py`)
- Interactive 2D virtual frame (`Frame W` × `Frame H`) with mouse pan/corner/edge resize, manual vertex entries (`UL_X`, `UL_Y`, `LR_X`, `LR_Y`), linear expression evaluation (`UL_X..LR_Y`, `FW`, `FH`) mapped to up to 4 RAM outputs (each with checkbox-gated autocomplete validation) in one batch write, and $4 \times 4$ inverse **`Sync Target`** reconstruction.

#### 7. Memory File Loader (`+ Mem Loader` / `widgets_writers.py`)
- Batch-uploads raw `.hex`, `.dat`, or `.txt` word sequences into target RAM or FPGA BRAM in 30-word chunks for LUTs, filter coefficients, or test vectors.

---

### Hardware Breakpoint, Stepping & Execution Inspector Widgets (`widgets_breakpoints.py`)

All three breakpoint widgets (`+ Func`, `+ Line`, `+ Var`) use native RISC-V Debug Triggers (`hw`), include live target autocomplete with `-> 0xXXXXXXXX` address preview and red-border `Arm Breakpoint` locking on invalid targets (plus automatic input locking while armed), and share a unified **Execution Inspector & Split-Pane Snapshot** UI:

- **3-Row Visual Execution & Next-Step Inspector (`exec_card`):**
  - **State Badge & Step Confirmation Header:** Displays live status pills (`● ARMED — WAITING`, `● STOPPED AT BREAKPOINT [<active_hart>]`, `⏳ STEP OVER...`, `✔ STEP #N CONFIRMED`, `✔ ENTERED <func>`, `✔ RETURNED`, `↻ SAME C LINE`) with exact transition telemetry: `old_PC (old_line) ➔ new_PC (new_line) [+bytes, insts, calls skipped, vars changed]`.
  - **`STOPPED ▶` Row:** Shows halted `PC`, enclosing `[function+0xOffset]`, `file.c:line`, C source statement snippet (from `.elf` local source files or `.lst`), and the exact RISC-V instruction mnemonic (from `.lst` or live RV32IMC hardware instruction decoding). On **`+ Var`** watchpoints, this immediately pinpoints the exact function and C statement that accessed the watched variable.
  - **`NEXT ⏭` Preview Row:** Predicts the upcoming execution path *before* you step—displaying both post-call return line (`Step Over`) and callee entry (`Step Into`) on function calls, fall-through vs. jump targets on conditional branches, loop back-edges, or live caller destinations via `reg ra` on `ret`.
- **`Step Over` & `Step Into` Engine:**
  - When `.elf` (DWARF) or `.lst` line tables are loaded, steps across complete multi-instruction C statements; otherwise steps single RV32IMC (`16`/`32`-bit) instructions.
  - **`Step Over`** executes `call` / `jal` / `jalr` subroutines at full CPU speed using a temporary hardware breakpoint at `PC + insn_len` (with a `3.0 s` safety timeout halt if a callee blocks).
- **Multi-Core / Hart Switch Awareness:** When debugging an SMP-grouped multi-core target (such as PolarFire SoC where OpenOCD stops all grouped harts together on a breakpoint), switching the global **`TARGET HART`** selector automatically re-reads the newly selected halted hart's `PC`, C line, next-step preview, and variable snapshot (or safely parks step/resume controls if switching to a running AMP core).
- **Visual Border Flash, Cursor Walk & Changed-Variable Highlighting:**
  - The halted breakpoint tile highlights in coral-red (`#FF5252`), flashes emerald-green (`#00E676`) for `850 ms` on every confirmed step, walks a crimson `▶` cursor automatically through the left function/line list, refreshes all workspace monitors, and highlights any RAM snapshot variables whose value changed during that step in gold (`#FFD740`).

| Widget | Trigger Command | Target Source |
| :--- | :--- | :--- |
| **`+ Func`** | `bp <addr> 2 hw` | Autocomplete or scroll & click any function from `.elf` or `.map` (or enter a `0x` hex address). |
| **`+ Line`** | `bp <addr> 2 hw` | Autocomplete or scroll & click any `file.c:line` from `.elf` DWARF `.debug_line` or `.lst` (or enter a `0x` hex address). |
| **`+ Var`** | `wp <addr> <len> <r\|w\|a>` | Autocomplete or scroll & click any variable (or enter `struct.field` / `arr[i]` / `0x` hex) to halt on **Write (`w`)**, **Read (`r`)**, or **Access (`a`)**. |

---

## 6. OpenOCD Integration, Diagnostic Logging & External JTAG Handoff

### Colorized Live Console, Pre-Start CLI Overrides & JTAG Clock Control
- **Start OpenOCD:** Spawns OpenOCD in a colorized live console (`[Launch]` command preview in DarkGray, `Error` in Red, `Warn` in Yellow, `Info` in Cyan) and waits until target JTAG examination completes on `port 6666`:
  ```bash
  openocd -s <search_dirs> [extra_pre_cfg_args] -f <main_cfg> [-c "adapter_khz <khz>"]
  ```
- **Pre-Start `Extra Cmds` (`OCD ARGS` Sub-Row):** Injects Tcl variable overrides or extra OpenOCD CLI flags **before** `-f <main_cfg>` so board scripts see them during initialization:
  - **PolarFire SoC (`MPFS`) with `board/microsemi-riscv.cfg`:** Enter `set DEVICE MPFS` (automatically wrapped as `-c "set DEVICE MPFS"`) or paste SoftConsole-style CLI flags (`--command "set DEVICE MPFS"`). Multiple Tcl statements can be separated with semicolons (e.g., `set DEVICE MPFS; set ACTEL_FLASHPRO_PORT FP6`). If `--file` repeats the `.cfg` already selected in `CFG:`, it is deduplicated automatically.
- **Pre-Start `JTAG Clock` Override (`kHz`):** Selecting or typing a speed in `kHz` (e.g., `1000` or `2000`) appends `-c "adapter_khz <khz>"` **after** `-f <main_cfg>`—supporting both Microchip SoftConsole OpenOCD (`0.10.0+dev`, which rejects `adapter speed`) and modern upstream OpenOCD—so it overrides any hardcoded clock inside the `.cfg` script before initial JTAG scan-chain interrogation. Leave at **`Default (.cfg)`** to keep the script's native speed. *(Both pre-start fields lock automatically while OpenOCD is running and are preserved across `Detach` / `Resume Session` restarts.)*
- **Reset CPU & Watchpoint-Aware Trigger Cleanup:** Because OpenOCD's `rwp` command requires an explicit watchpoint address rather than `all`, `clear_all_ocd_triggers()` issues `rbp all`, queries active watchpoints via `wp`, and removes each watchpoint address individually (`rwp <addr>`) before `Reset CPU` dispatches `reset run` (or before `Load`, `Delete All`, or `Detach Session` modifies target state).

### Optional Diagnostic File Logger (`ocd_logger.py`) & Checked TCL Execution
- **Zero-Overhead Default (`OFF`):** Toggle **`Debug Log`** in the bottom-right footer whenever diagnosing OpenOCD startup, multi-hart selection, or `.elf` downloads. Logs write to `./logs/ocd_debug_<YYYYMMDD_HHMMSS>.log` and can be opened directly via **`Open Log`**.
- **Two Verbosity Levels:**
  - **`Standard`:** Records module versions, OpenOCD launch `argv`/`cwd`, live OpenOCD console stdout/stderr lines, ELF32/ELF64 segment load plans, control TCL commands, and JTAG errors while coalescing repetitive background polling ticks.
  - **`Verbose TCL`:** Logs every raw TX command and RX response packet exchanged over TCP `port 6666` with millisecond timestamps.
- **JimTcl `catch` + `capture` Error Visibility:** OpenOCD's TCL server (`port 6666`) normally suppresses `LOG_ERROR` console messages unless wrapped in `capture`. Target image downloads (`load_image`) automatically wrap execution in JimTcl `catch` + `capture` so file/ELF/memory errors surface verbatim in both the GUI log and diagnostic `.log`.

### Global Target Hart / Core Selector & Graceful Fallback (`TARGET HART` Sub-Row)
- **Live Target Discovery (`⟳ Probe` & Auto-Discovery on Connect):** Queries OpenOCD (`target names`, `target current`, and `targets`) to populate the dropdown with all discovered cores/harts (e.g., `mpfs.hart0_e51`, `mpfs.hart1_u54_1`..`mpfs.hart4_u54_4`, `riscv.cpu0`, or ARM `chip.cpu0`/`cpu1`) and displays a color-coded status pill (`● HART: <name> [running|HALTED] • N harts`) with a full per-hart state table in its hover tooltip.
- **Flexible Selection (`Auto` vs. Pinned Hart):**
  - **`Auto (OCD Current)` *(Default)*:** Uses OpenOCD's active target with zero per-transaction switching overhead—keeping single-core sessions completely transparent.
  - **Pinned Hart / Core:** Select any discovered target name, short alias (`e51`, `u54_1`), or numeric index (`0`..`4`, `hart0`..`hart4`, `cpu0`). Every OpenOCD socket transaction automatically targets that hart.
- **Graceful Fallback Protection:** If you pre-select or type a hart name/index that does not exist on the connected hardware (for example, `hart3` when connecting to a single-core `MIV_RV32` FPGA), the backend never crashes or fails reads/writes—it falls back cleanly to OpenOCD's active target (`Auto`), flashes an amber `⚠ FALLBACK ➔ <active_target>` indicator badge, and logs a clear recovery notice.
- **SMP vs. AMP Halt Visibility:** Passively inspects the `.cfg` file and `Extra Cmds` (`target smp` / `set DEVICE MPFS`) to display an `[SMP in .cfg: breakpoints halt grouped harts]` or `[MPFS override ready • PolarFire SoC 5-hart SMP]` hint so multi-core all-stop breakpoint behavior is immediately clear even on bare-metal AMP firmware.

### External JTAG Handoff (`Detach Session` / `Resume Session`)
Because a single USB JTAG cable (e.g., FlashPro6) cannot be shared simultaneously between OpenOCD and FPGA fabric logic analyzers (such as **Synopsys Identify** or **Microchip SmartDebug**):
1. Halt at a hardware breakpoint (or leave the target running) and click **`Detach Session`**.
2. The GUI freezes polling/step controls (purple border cue), snapshots the active target hart, `PC`/`SP`/`RA`, and armed triggers, clears hardware triggers cleanly, and shuts down OpenOCD so Windows/Linux releases the USB JTAG handle—while the RISC-V hart **remains frozen in Debug Mode (`dcsr`) in hardware**.
3. Perform your FPGA signal inspection in Identify/SmartDebug (avoid issuing a board/core reset if you want to preserve the halted CPU state), close the external tool's JTAG connection, and click **`Resume Session`**.
4. The GUI restarts OpenOCD (re-applying your `Extra Cmds` and `JTAG Clock` overrides automatically), re-selects the snapshotted hart, verifies that `reg pc` (and `sp`/`ra`) still matches the pre-detach halt state, and restores armed hardware triggers and **`Step Over` / `Step Into` / `Resume Code`** controls seamlessly.

---

## 7. Headless MCP Server & AI-Assisted Verification

The headless MCP stack (`mcp_server.py`, `mcp_core.py`, `mcp_context.py`, `mcp_support.py`, and `waveform_analysis.py`) exposes the debugger's ELF/DWARF parser, C expression planner, global hart sync engine, and OpenOCD TCL telemetry interface over the **Model Context Protocol (`stdio` transport)**. This allows AI coding agents (**VS Code GitHub Copilot Agent**, **Claude Desktop**, **Claude Code**, **Cursor**) to correlate C firmware against system requirements, inspect live or halted target state across single- or multi-hart SoCs, capture and post-process waveforms mathematically, and optionally tune bounded supervisor parameters.

### 4-Module Internal Design & Hardware Safety Boundaries

- **Modular Zero-GUI Stack:** Runs directly over `elf_dwarf.py`, `ocd_backend.py`, and `waveform_analysis.py` without importing `tkinter`, `customtkinter`, or `matplotlib`:
  - **`mcp_support.py`:** DWARF `.debug_info` `volatile`/`const` qualifier scanner, C expression type resolver, scalar/$Q$-format/bitfield codecs, and the startup-locked `WritePolicy` validator.
  - **`mcp_context.py` (`DebuggerContextBase`):** Symbol/source correlation, OpenOCD pre-start CLI/JTAG speed validation (`openocd_launch_config`), live `ocd_backend.py` **Global Hart Indicator** & graceful fallback synchronization, and Group A tools (`#1`–`#4`).
  - **`mcp_core.py` (`HeadlessDebuggerCore`):** Thread-safe live JTAG status & micro-halt sliced reads, server-side `capture_id` waveform store, and atomic supervisor writes with in-halt readback verification & rollback (`#5`–`#11`).
  - **`mcp_server.py`:** CLI & JSON configuration loader (`mcp_server_config.json`), 11-tool schema registry, and dual `stdio` transport (automatically uses the official Python `mcp` / `fastmcp` SDK if installed, or falls back transparently to a built-in zero-dependency Python `stdlib` JSON-RPC 2.0 `stdio` server).
- **Shared Global Hart Indicator, Extra OCD Args & JTAG Clock Sync:** Uses the exact same `ocd_backend.py` hart discovery, alias/index matching (`auto`, `mpfs.hart0_e51`, `hart1`, `0`), and graceful fallback engine as the GUI. Every live tool returns a `hart_indicator` block (`requested_hart`, `active_hart`, `mode`, `state`, `known_targets`, `target_states`, `smp_hint`, `mpfs_override`, `fallback`) and accepts an optional per-call `target_hart` override without disturbing the persistent global hart. `get_riscv_config` also compares `.cfg` JTAG speed, pre-start `jtag_speed_khz` overrides, and live adapter clock speed on OpenOCD.
- **Human Keeps Control of Breakpoints & Stepping:** Setting hardware triggers, stepping instructions, and resuming execution remain strictly under human control. When you pause the target at a GUI breakpoint and ask the AI for help, `get_target_status` and `read_target_values` inspect `PC`, `RA`, `SP`, C source windows, and RAM variables **in place without ever resuming the halted core**, returning structured `advisory_only` break correlation objects.
- **Non-SBA Micro-Halt Slicing & Server-Side Waveform Store (`capture_id`):** Running non-SBA targets use micro-halt slicing (`<= 16` scalar reads or `<= 128` block words per `<= 45 ms` halt with a `3 ms` breather) and `<= 65%` JTAG duty-cycle auto-throttling. Raw waveform arrays (up to `16,384` samples) remain server-side under a `capture_id` (with optional `.csv` export), returning summary stats + a 32-point extrema-preserving preview while `analyze_waveform` runs deterministic step-response and radix-2 FFT math.
- **Fail-Closed Startup Write Gate (AI Cannot Self-Unlock):** Target RAM writes default to **disabled** (`writes_enabled=False`) and can only be unlocked at server launch via `--allow-writes`, an external `--policy` JSON, or an inline `write_policy` block inside `mcp_server_config.json` (and can always be forced off via `--read-only`). Even when writes are disabled, `write_target_values(..., dry_run=True)` works at any time to validate expressions and preview exact OpenOCD `mwb`/`mwh`/`mww` commands.

### Summary of the 11 v1 MCP Tools

| # | Tool Name | Group | Mode | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| **1** | `load_firmware_context` | A. Context & Code | Setup | Load `.elf` / `.map` / `.lst` / `.cfg`, set `source_roots`, `ocd_host:port`, global `target_hart`, `extra_ocd_cmds` (`set DEVICE MPFS`), & `jtag_speed_khz`. (All args optional; auto-reloads on `.elf` recompile.) |
| **2** | `get_riscv_config` | A. Context & Code | Read-Only | Inspect `.cfg` & live OpenOCD targets/harts, `hart_indicator`, SMP/MPFS hints, `cfg` vs. `override` vs. `live` JTAG clock speed, launch command preview, and SBA vs. Program Buffer hints. |
| **3** | `query_symbols_and_types` | A. Context & Code | Read-Only | Search variables, functions, and DWARF structs/unions; resolve C expressions (`cfg.pid.kp`, `ptr->val`, `arr[3]`); audit `volatile` qualifiers & uncached LSRAM sections. |
| **4** | `inspect_source_context` | A. Context & Code | Read-Only | Read a C source window around a `function_name`, `file.c:line`, or hex `pc_addr` and separate `referenced_global_symbols` from local identifiers. |
| **5** | `get_target_status` | B. Live Status & Read | Read-Only | Check OpenOCD connection, `hart_indicator`, `curstate`, active triggers, and (if halted) `PC`/`RA`/`SP`, RV32IMC decode, next-step preview, C window, & `advisory_only` break correlation. |
| **6** | `read_target_values` | B. Live Status & Read | Read-Only | Coherently read `1..32` C expressions (optional per-call `target_hart`) with DWARF auto-typing (`uint8`..`int32`, `float`), $Q$-format `frac_bits`, and named `bitfields` (`{"fault": "7:4"}`). |
| **7** | `capture_memory_buffer` | C. Waveforms & Math | Read-Only | Burst-dump contiguous RAM arrays or circular DMA/ISR ring buffers (unwrapped via `ring_head_expr`, optional `target_hart`) into a `capture_id` + optional `.csv`. |
| **8** | `capture_time_series` | C. Waveforms & Math | Read-Only | Sample `1..8` C expressions in lockstep over time (`interval_ms >= 50`, JTAG duty-cycle guarded, optional `target_hart`) into a `capture_id` + optional `.csv`. |
| **9** | `analyze_waveform` | C. Waveforms & Math | Read-Only | Run deterministic post-analysis on `capture_id`: stats, rail clipping/spikes, step response (`overshoot_pct`, `rise_time_10_90_s`, `settling_time_s`, `steady_state_error`, `damping_regime`), Hann-windowed FFT oscillation, and `expected_spec` pass/fail grading. |
| **10** | `write_target_values` | D. Supervisor Write | Policy-Gated | Atomic `1..16` item write (optional `target_hart`) with `dry_run`, `.text`/`.rodata` protection, policy clamping, in-halt readback verification, and pre-write baseline logging. |
| **11** | `rollback_target_writes` | D. Supervisor Write | Policy-Gated | Restore modified RAM addresses atomically (optional `target_hart`) to their pre-session initial baseline (`all_to_initial`) or undo the `last_transaction`. |

---

### Startup vs. Runtime Configuration & `mcp_server_config.json`

Instead of passing long command-line flag lists in every IDE/client config, `mcp_server.py` resolves startup settings across a **4-tier precedence chain**:

1. **CLI Flags** *(Highest priority — ideal for quick one-off overrides like `--profile` or `--read-only`)*
2. **Environment Variables** (`RISCV_MCP_*`)
3. **JSON Server Configuration File** (`--config <path>`, `RISCV_MCP_CONFIG`, or auto-discovered `mcp_server_config.json` in the current working directory or next to `mcp_server.py`)
4. **Built-In Safe Defaults** (`127.0.0.1:6666`, `target_hart="auto"`, `writes_enabled=False`)

#### What Must Be Set at Startup vs. What Can Change at Runtime
- **Fixed at Server Startup (Human-Controlled Safety Boundary):** Write permissions and bounds (`allow_writes` / `--allow-writes`, `read_only` / `--read-only`, inline `write_policy`, or external `--policy`) and `stdio` transport mode (`stdlib_stdio`) are locked when `mcp_server.py` launches—the AI cannot escalate write permissions mid-session, and any config parse error fails closed (`writes_enabled=False`).
- **Pre-Loaded at Startup OR Updated Live via MCP:** Firmware/OpenOCD context (`elf`, `map`, `lst`, `ocd_cfg`, `ocd_exe`, `source_roots`, `ocd_host`, `ocd_port`, `target_hart`, `extra_ocd_cmds`, `jtag_speed_khz`) can be pre-populated via `mcp_server_config.json` (with relative paths resolved against the config file's directory) *or* omitted at startup so the AI calls `load_firmware_context` dynamically during chat.

#### Single-File Server Config with Multi-Board Profiles (`mcp_server_config.json`)
Place `mcp_server_config.json` next to `mcp_server.py` (for zero-argument auto-discovery) or inside your firmware project folder (and pass `--config`):

```json
{
  "_comment": "MCP Server startup config for RISC-V Live Debugger",
  "ocd_host": "127.0.0.1",
  "ocd_port": 6666,
  "ocd_exe": "openocd",
  "jtag_speed_khz": "Default (.cfg)",
  "active_profile": "polarfire_soc_hart0",

  "profiles": {
    "polarfire_soc_hart0": {
      "ocd_cfg": "C:/Microchip/SoftConsole-v2022.2-RISC-V-747/openocd/share/openocd/scripts/board/microsemi-riscv.cfg",
      "extra_ocd_cmds": "set DEVICE MPFS",
      "jtag_speed_khz": 2000,
      "target_hart": "mpfs.hart0_e51",
      "elf": "Debug/mpfs_firmware.elf",
      "source_roots": ["src"]
    },
    "miv_fpga": {
      "ocd_cfg": "C:/Microchip/SoftConsole-v2022.2-RISC-V-747/openocd/share/openocd/scripts/board/microsemi-riscv.cfg",
      "extra_ocd_cmds": "",
      "jtag_speed_khz": 6000,
      "target_hart": "auto",
      "elf": "Debug/miv_app.elf",
      "source_roots": ["src"]
    }
  },

  "write_policy": {
    "writes_enabled": false,
    "require_allowlist": true,
    "allowed_symbols": ["pid_cfg.kp", "pid_cfg.ki", "pid_cfg.kd", "motor_target_rpm"],
    "denied_symbols": ["safety_*", "fault_*"],
    "allowed_address_ranges": [["0x60000000", "0x6000FFFF"]],
    "clamps": {
      "pid_cfg.kp": [0.0, 5.0],
      "pid_cfg.ki": {"min": 0.0, "max": 2.0, "action": "clamp"},
      "motor_target_rpm": {"min": 0, "max": 3000, "action": "reject"}
    }
  }
}
```
*(Note: You can either embed `"write_policy": { ... }` directly inside `mcp_server_config.json` as shown above, or keep a separate `mcp_write_policy.json` file and reference it via `"policy": "mcp_write_policy.json"` or `--policy`.)*

#### Key CLI Flags & Config Keys Reference

| CLI Flag | JSON Config Key | Environment Variable | Description |
| :--- | :--- | :--- | :--- |
| `--config <path>` | — | `RISCV_MCP_CONFIG` | Path to server JSON config (auto-discovers `mcp_server_config.json` in CWD or server directory if omitted). |
| `--profile <name>` | `active_profile` | `RISCV_MCP_PROFILE` | Selects a named board/hart preset from the JSON `"profiles"` dictionary. |
| `--no-config` | — | — | Ignores any auto-discovered `mcp_server_config.json` file. |
| `--ocd-host` / `--ocd-port` | `ocd_host` / `ocd_port` | `RISCV_MCP_OCD_HOST` / `_PORT` | OpenOCD TCL socket endpoint (default `127.0.0.1:6666`). |
| `--target-hart <spec>` | `target_hart` | `RISCV_MCP_TARGET_HART` | Global target hart/core (`"auto"`, target name like `"mpfs.hart0_e51"`, or index `"0"` / `"hart1"`). |
| `--ocd-exe` / `--ocd-cfg` | `ocd_exe` / `ocd_cfg` | `RISCV_MCP_OCD_EXE` / `_CFG` | Optional OpenOCD binary and target `.cfg` script paths. |
| `--extra-ocd-cmds <str>` | `extra_ocd_cmds` | `RISCV_MCP_EXTRA_OCD_CMDS` | Pre-CFG OpenOCD Tcl/CLI args (e.g., `"set DEVICE MPFS"`). |
| `--jtag-speed-khz <val>` | `jtag_speed_khz` | `RISCV_MCP_JTAG_SPEED_KHZ` | Pre-start JTAG clock override in kHz (`1..100000` via `adapter_khz`) or `"Default (.cfg)"`. |
| `--elf` / `--map` / `--lst` | `elf` / `map` / `lst` | `RISCV_MCP_ELF` / `_MAP` / `_LST` | Optional initial firmware symbol/debug files. |
| `--source-root <dir>` | `source_roots` | `RISCV_MCP_SOURCE_ROOTS` | C/H source root directories (repeatable on CLI; list in JSON). |
| `--allow-writes` | `allow_writes` | `RISCV_MCP_ALLOW_WRITES` | Unlocks supervisor RAM writes at startup (subject to any allowlist/clamps). |
| `--read-only` | `read_only` | `RISCV_MCP_READ_ONLY` | Forces `writes_enabled=False` even if config JSON or policy enables writes. |
| `--policy <path>` | `policy` / `write_policy` | `RISCV_MCP_WRITE_POLICY` | External write-policy JSON path (overrides inline `write_policy` if both exist). |

---

### Configuring MCP Clients (Examples)

#### 1. Quick CLI Smoke Test
Verify tool registration, config/profile resolution, hart indicator, OpenOCD command preview, and write-policy status before connecting an AI client:

```bash
# Default smoke test (auto-discovers mcp_server_config.json if present)
python mcp_server.py --self-test

# Test an explicit config file, named board profile, or one-off CLI override
python mcp_server.py --self-test --config mcp_server_config.json --profile polarfire_soc_hart0
```

#### 2. VS Code (GitHub Copilot Agent Mode — `.vscode/mcp.json`)
With `mcp_server_config.json` in your workspace (or next to `mcp_server.py`), your `.vscode/mcp.json` stays compact:

```json
{
  "servers": {
    "riscv-debugger": {
      "type": "stdio",
      "command": "python",
      "args": [
        "C:/path/to/RiscVLiveDebugger/mcp_server.py",
        "--config", "${workspaceFolder}/mcp_server_config.json"
      ]
    }
  }
}
```

#### 3. Claude Desktop (`claude_desktop_config.json`) or Cursor (`.cursor/mcp.json`)
Add the server under `mcpServers` (if `mcp_server_config.json` is saved next to `mcp_server.py`, even `--config` is optional; you can still append `--profile` or `--read-only` per project):

```json
{
  "mcpServers": {
    "riscv-debugger": {
      "command": "C:/Users/you/AppData/Local/Programs/Python/Python312/python.exe",
      "args": [
        "C:/path/to/RiscVLiveDebugger/mcp_server.py",
        "--config", "C:/path/to/firmware_project/mcp_server_config.json",
        "--profile", "polarfire_soc_hart0"
      ]
    }
  }
}
```

#### 4. Claude Code CLI
```bash
claude mcp add riscv-debugger -- python /path/to/RiscVLiveDebugger/mcp_server.py --config /path/to/mcp_server_config.json
```

#### Example Prompts Once Connected
- **Requirement vs. Code & Multi-Hart State Verification:**
  *"Check `get_riscv_config` and `get_target_status` to confirm which PolarFire SoC hart is active. Audit the control loop variables in `src/` for missing `volatile` or cache coherency issues, read their live values, and verify whether `PID_Compute_Step` matches a 1 kHz anti-windup spec."*
- **Halted Breakpoint Assistance (Human-in-the-Loop):**
  *"I just hit a hardware watchpoint in the GUI and left the target halted. Check `get_target_status`, inspect the C code around the halted PC, and explain what caused the fault value."*
- **Waveform Capture & Control-Loop Post-Processing:**
  *"Capture `step_ring_buf` using `ring_head_expr='step_ring_idx'` at `sample_rate_hz=2000`, save to `captures/step1.csv`, and run `analyze_waveform` against `setpoint=1000` with `max_overshoot_pct=10` and `max_settling_time_s=0.15`. Diagnose any ringing or steady-state error."*

---

## 8. Getting Started & Typical Workflows

### Prerequisites
1. **Python 3.8+** installed.
2. Install required Python packages for the GUI:
   ```bash
   pip install customtkinter matplotlib
   ```
   *(For headless MCP usage only, zero third-party packages are required; optionally `pip install mcp` for the official MCP SDK wrapper.)*
3. **OpenOCD & JTAG Drivers:** OpenOCD binary (bundled with SoftConsole or standalone xPack RISC-V OpenOCD) and **Microchip FlashPro Express** / FTDI / J-Link USB drivers. *(Optional: RISC-V GNU `objcopy`, bundled with SoftConsole under `riscv-unknown-elf-gcc\bin`, is only needed if downloading 64-bit `ELF64` builds into target RAM via `ELF64 (.bin)`.)*

### Launching the Dashboard
```bash
python RiscVDebugger.py
```

### Workflow A: Passive Live Attach to an Already-Running Board (Default)
1. Leave the Target Mode dropdown in **`Attach (Running)`**, select `openocd.exe` and your `.cfg`.
2. *(Optional — PolarFire SoC / Long Cables)* Enter pre-CFG overrides in **`Extra Cmds`** (e.g., `set DEVICE MPFS` for `board/microsemi-riscv.cfg`), optionally lower **`JTAG Clock`** (e.g., `2000` kHz), and select your **`TARGET HART`** (e.g., `mpfs.hart0_e51` on PolarFire SoC, or `Auto (OCD Current)` on single-core targets).
3. Click **Start OpenOCD** (or click **`⟳ Probe`** if attaching to an already-running external OpenOCD server).
4. Click **Load .elf** (recommended all-in-one; works identically for `ELF32` and `ELF64`) *or* **Load .map** (+ optional **Load .lst**).
5. Spawn monitors, writers, or breakpoints; click inside any widget's symbol box (or press **`↓`**) to pick from color-coded loaded symbols (or enter a raw `0x...` hex address); click **Sync Target** if restoring a saved `layout.json` against a running board; use **Read All** (or **Read All + Auto** at `1000 ms`) for coordinated telemetry.

### Workflow B: Loading & Starting a Compiled `.elf` (`ELF32` or `ELF64`) on Target RAM (GDB-Free)
1. Click **Load .elf** in the **`SYMBOLS`** capsule and select your compiled firmware `.elf`. The GUI log reports whether the image is **`[ELF32 / 32-bit]`** or **`[ELF64 / 64-bit]`** (along with `[ELF64 Info]` `Entry PC`, `Base LMA`, and flat `.bin` span for 64-bit builds).
2. **For 64-Bit `RV64` (`ELF64`) Builds Only (e.g., PolarFire SoC LIM @ `0x08000000`):**
   - Toggle **`ELF64 (.bin)`** `ON` in **`OCD ARGS`**, accept the flat-binary limitations warning, and verify the green **`✔ riscv64-unknown-elf-objcopy.exe`** badge in the **`ELF64 BIN`** row (or click **`Browse`** to point to your SoftConsole `riscv-unknown-elf-gcc\bin` directory).
   - Select your boot hart (typically **`mpfs.hart0_e51`**) in **`TARGET HART`** so OpenOCD sets `PC` and resumes execution on the core that actually runs `_start` / `main()`.
3. In the **`OPENOCD`** Target Mode dropdown, select **`Load .elf & Run (Soft)`**, **`Load .elf & Run (Reset)`**, or **`Load .elf & Break @ main`**.
4. Click **Start OpenOCD** (if disconnected) or **Load** (if OpenOCD is already running) and confirm the download summary dialog.
5. When iterating on C code, recompile in your build tool and click **Load** again—the dashboard automatically detects the newer `.elf` timestamp, refreshes symbols and DWARF lines, re-converts/downloads the updated image, verifies entry RAM, and restarts execution.

### Workflow C: Hybrid Human + AI MCP Debugging Session
1. Start OpenOCD from `RiscVDebugger.py` (or standalone CLI) so TCL `port 6666` is active.
2. Configure your board/firmware paths once in `mcp_server_config.json` (or let the AI call `load_firmware_context` dynamically) and use the GUI interactively to watch live plots or arm hardware breakpoints (`+ Func` / `+ Line` / `+ Var`). *(Tip: Pause `Read All Auto` when running multi-second MCP `capture_time_series` sweeps so both processes don't compete for JTAG bandwidth.)*
3. Ask your MCP-connected AI assistant to audit firmware vs. live RAM values, diagnose a halted breakpoint context, or capture and grade a step-response buffer.

---

## 9. Failure Modes, Edge Cases & Limitations

1. **Hardware Watchdog Timers (WDT):** Halting a CPU at a breakpoint—or polling too aggressively with `Read All Auto` / `capture_time_series`—pauses software WDT service loops. Ensure WDT timeouts have ample margin for micro-halts, and disable WDTs during interactive breakpoint stepping.
2. **CPU Micro-Stutters & Peripheral Read Side-Effects:** On non-SBA cores like `MIV_RV32`, every memory read halts the core briefly via the Debug Program Buffer. Keep global `Read All Auto` at conservative rates (`500–1000+ ms`) on hard real-time control loops, and **never** auto-poll hardware FIFO data registers or clear-on-read interrupt status registers.
3. **PolarFire SoC Default `Auto` Hart (`mpfs.hart4_u54_4`) vs. Boot Hart (`mpfs.hart0_e51`):** When OpenOCD initializes PolarFire SoC (`set DEVICE MPFS`), it enumerates `hart0_e51` through `hart4_u54_4` and leaves **`mpfs.hart4_u54_4`** selected as its default current target. If `TARGET HART` is left on `Auto (OCD Current)` during RAM loading or inspection, the badge and `[Load Complete]` message will report `mpfs.hart4_u54_4` even when your code boots or runs primarily on `mpfs.hart0_e51` (or `u54_1`). Pin **`mpfs.hart0_e51`** (or the specific U54 application hart) in **`TARGET HART`** so reads, writes, `reg pc`, and breakpoints address the intended core.
4. **Multi-Core OpenOCD `target smp` All-Stop Behavior:** On multi-core devices like PolarFire SoC, vendor `.cfg` scripts group harts under `target smp`. Even when running bare-metal AMP firmware (independent code per hart), OpenOCD's `target smp` coordinates halts across the grouped harts—so hitting a breakpoint or performing a Program Buffer read halts the SMP group together unless a custom non-SMP `.cfg` is used. Also note that flat symbol lookup in a single `.elf` resolves global variables uniquely, whereas identically named file-scope `static` variables across separate per-hart `.c` files share a flat name unless given distinct identifiers or raw addresses.
5. **`ELF64 (.bin)` Flat-Binary Edge Cases (`32 MB` Span Cap, `.bss` & LIM Ways):**
   - *`Sparse Multi-Region ELF64 Layout` (> 32 MB):* Caused by loadable sections spanning separate physical memory banks (e.g., LIM `0x08000000` + DDR `0x80000000` or an uncached LSRAM section missing `(NOLOAD)`). Mark non-loadable scratch sections `(NOLOAD)` or use GDB over `port 3333` for multi-bank loadable images.
   - *`RAM verify mismatch at entry 0x08000000`:* Target RAM is unclocked, write-protected, or (on PolarFire SoC LIM) allocated to locked L2 cache ways instead of LIM ways.
   - *Stale `.bss` globals after reload:* Ensure `_start` executes from `Entry PC` to zero `.bss`, as flat `.bin` images do not include `NOBITS` zero-fill segments.
6. **Concurrent GUI + MCP Socket Contention:** Because OpenOCD's TCL server (`port 6666`) executes commands sequentially, avoid leaving high-rate GUI `Auto` polling active at the exact same moment the MCP server is executing a `capture_time_series` sweep. When the target is halted at a GUI breakpoint, GUI auto-polling disables automatically and MCP tools safely inspect the halted state without resuming the CPU.
7. **Non-SBA Download Speed & Pre-Initialized RAM:** Downloading an `.elf` or flat `.bin` via the Debug Program Buffer transfers at roughly `15–60 KB/s` depending on JTAG clock (`adapter_khz`). Small `32–64 KB` LIM/LSRAM builds load in `1–3 s`; multi-hundred-kilobyte DDR builds take longer (socket timeouts scale automatically up to `180 s`), and target DDR must already be clocked/initialized prior to `load_image`.
8. **RISC-V Hardware Trigger Slot Limit:** `MIV_RV32` cores typically synthesize `2` to `4` hardware trigger registers (`tdata1`/`tdata2`). Note that **`Step Over`** temporarily borrows `1` free hardware trigger slot when skipping over a function call (`jal`/`jalr`)—if all hardware slots are already armed, disarm one trigger or use **`Step Into`**.
9. **Zombie OpenOCD Processes:** Closing the GUI window terminates OpenOCD and flushes any active diagnostic `.log` automatically. If Python is force-killed externally, free `port 6666` via `taskkill /F /IM openocd.exe` (Windows) or `pkill openocd` (Linux).

---

## 10. Roadmap & Future Improvements

### 1. Non-Halting Mode via System Bus Access (SBA)
In the **RISC-V External Debug Support Specification**, a Debug Module can access target memory either via **CPU-Mediated Program Buffer execution** or via a dedicated **System Bus Access (SBA)** master:

| Characteristic | CPU-Mediated Access (Current) | System Bus Access (SBA) |
| :--- | :--- | :--- |
| **Hardware Mechanism** | Injects `lw`/`sw` instructions executed by the halted RISC-V core's LSU. | Dedicated bus master inside the Debug Module connected directly to AXI4 / AHB / TileLink. |
| **Core Halt Required?** | **Yes** (`halt; wait_halt` ➔ `op` ➔ `resume`). | **No.** Reads and writes occur while the CPU runs at full speed. |
| **D-Cache Coherency** | **Coherent** with the CPU's L1 D-Cache (traverses the core's LSU). | **Non-coherent** (bypasses L1 D-Cache; sees physical RAM/bus only). |
| **Uncached Memory Rule** | Mandatory only for FPGA fabric / DMA-shared data. | **Strictly mandatory for all variables** (cached CPU writes are invisible to SBA). |
| **PolarFire Mi-V Support** | **Supported** (`MIV_RV32` / `MIV_ESS`). | **Not implemented** (omitted to conserve FPGA LUT/fabric resources). |

Adding an optional **"Non-Halting (SBA) Mode"** toggle is planned for RISC-V cores that synthesize SBA (including PolarFire SoC MSS SBA paths) and ARM Cortex-M targets using AHB-AP/AXI-AP.

### 2. Per-Segment Pure-Python `ELF64` Slicing (Toolchain-Free Sparse Multi-Region Loading)
Extracting each `ELF64` `PT_LOAD` segment directly in pure Python into per-segment temporary `.bin` slices (`load_image <seg_i.bin> <p_paddr_i> bin`)—plus optional `NOBITS` `.bss` zero-fill via `mww`—is planned so sparse multi-region `RV64` images (e.g., simultaneous LIM + DDR loadable segments) can be loaded without requiring external `objcopy` or contiguous segment spans.

### 3. GUI Session Profiles, Per-Widget Multi-Core Pinning & Multi-ELF Association
While global target hart/core selection (`TARGET HART` in the GUI and `target_hart` in MCP) and named MCP board presets (`profiles` in `mcp_server_config.json`) are now supported, future GUI enhancements include:
- Persisting GUI OpenOCD startup settings (`Extra Cmds`, `JTAG Clock`, preferred `TARGET HART`, and `Objcopy / Bin` path) inside workspace `layout.json` files and GUI board preset menus.
- Optional per-widget hart pinning and multi-`.elf`/`.map` association for simultaneous mixed-core AMP monitoring across separate firmware binaries.

---

## 11. License & Attribution

This project is licensed under the **Apache License, Version 2.0**. You may freely use, modify, and distribute this software for personal, academic, or commercial purposes.

**Developed by Leonardo Di Carlo.** See the accompanying `NOTICE` file for copyright and attribution details.