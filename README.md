# RISC-V Live Memory Tuner, Telemetry & Hardware Breakpoint Dashboard

A standalone, low-intrusion memory inspection, live parameter tuning, hardware breakpoint/stepping, telemetry acquisition GUI, and **headless MCP (Model Context Protocol) AI verification server** for embedded processors and FPGA soft-cores.

While conceived specifically to overcome the limitations of debugging workflows on **Microchip PolarFire SoC and Mi-V (RISC-V)** soft-cores (such as SoftConsole / Eclipse GDB lockups), the architecture connects directly to **OpenOCD's TCL server (`port 6666`)** and is target-agnostic—functioning with any CPU or core supported by OpenOCD (RISC-V, ARM Cortex-M, ESP32, etc.).

---

## Table of Contents

1. [Motivation: The PolarFire / Mi-V Debugging Problem](#1-motivation-the-polarfire--mi-v-debugging-problem)
2. [Target Connection Modes & When GDB Is Still Required](#2-target-connection-modes--when-gdb-is-still-required)
3. [Modular Architecture & Symbol Files (.elf, .map, .lst)](#3-modular-architecture--symbol-files-elf-map-lst)
4. [Firmware Requirements & Best Practices](#4-firmware-requirements--best-practices)
5. [2D Workspace, Toolbars & Widget Reference](#5-2d-workspace-toolbars--widget-reference)
6. [OpenOCD Integration & External JTAG Handoff](#6-openocd-integration--external-jtag-handoff)
7. [Headless MCP Server & AI-Assisted Verification](#7-headless-mcp-server--ai-assisted-verification)
8. [Getting Started & Typical Workflows](#8-getting-started--typical-workflows)
9. [Failure Modes, Edge Cases & Limitations](#9-failure-modes-edge-cases--limitations)
10. [Roadmap & Future Improvements](#10-roadmap--future-improvements)
11. [License & Attribution](#11-license--attribution)

---

## 1. Motivation: The PolarFire / Mi-V Debugging Problem

Developing real-time embedded firmware on FPGA soft-cores (such as the Microchip Mi-V core implemented in PolarFire FPGA fabric) reveals significant deficiencies in traditional IDE-based toolchains (e.g., SoftConsole, Eclipse, and GDB):

- **Invasive Halts Destroy Real-Time Systems:** Traditional debugging relies on heavy GDB sessions. Prolonged halts freeze PWM generation, motor commutation, closed-loop PID controllers, and active communication buses, frequently triggering hardware faults.
- **GDB Polling Instability:** Continuous watch-expression polling over GDB often leads to serial/JTAG packet desynchronization, crashing the GDB server and necessitating complete hardware power cycles.
- **Lack of Specialized Instrumentation:** Standard debuggers cannot natively render live time-series plots, decode fixed-point ($Q$-format) fractions, parse arbitrary hardware bitfield slices dynamically, or plot memory arrays as live histograms with independent numeric bases.
- **Heavyweight Footprint:** Requiring a multi-gigabyte IDE installation just to load a RAM test build, tune control parameters, inspect struct/pointer fields, or test hardware on a lab bench introduces unnecessary overhead.

### The Solution

This dashboard bypasses GDB entirely and communicates directly with OpenOCD's lightweight TCL command interface (`port 6666`). Originally built strictly as a passive live-attach tuner, it now supports **both non-intrusive live attachment and direct RAM `.elf` image loading** while preserving an **Attach-First** safety model:

- **Low-Intrusion Live Tuning & Batch Telemetry:** For live monitoring and parameter adjustments, the core is halted, read/written, and resumed within microsecond windows—protected by a **4-Layer Refresh-Time Safety Guard** that slices large batches into micro-halts (`<= 45 ms`) and auto-throttles JTAG bus load (`<= 65%`).
- **All-in-One ELF/DWARF & C Expression Engine:** Parses `.elf` (DWARF v2–v5), `.map`, and `.lst` files with zero external Python packages—unlocking `struct.field`, multi-dimensional arrays (`matrix[1][3]`), and live pointer dereferencing (`*ptr`, `ptr->field`) with `NULL` and alignment fault guards.
- **Hardware Breakpoints with Visual Stop/Next-Step Inspection:** Uses native RISC-V hardware triggers (`bp` and `wp`) to catch faults at full clock speed, snapshot all RAM variables, preview upcoming branch/call/return destinations, and execute **Step Over** / **Step Into** with visual confirmation.
- **Global Multi-Core / Hart Selection & Pre-Start OpenOCD Overrides:** Supports global target hart/core selection (`Auto` or pinned hart/index with automatic target discovery and graceful fallback), pre-CFG Tcl/CLI overrides (e.g., `set DEVICE MPFS` for PolarFire SoC), and pre-start JTAG clock speed overrides (`kHz`).
- **Optional GDB-Free `.elf` Target Loading:** Downloads compiled `.elf` `PT_LOAD` segments straight into target RAM (`load_image`), verifies entry memory, and launches from `_start` or halts cleanly at `main()`—eliminating the need to open SoftConsole just to push a debug build into LSRAM/DDR.
- **Headless MCP Server for AI-Assisted Verification:** Exposes C source/DWARF correlation, live target telemetry, deterministic waveform/step-response/FFT analysis, and policy-gated supervisor tuning over `stdio` to AI coding assistants (VS Code Copilot, Claude Desktop/Code, Cursor)—while keeping breakpoints, stepping, and write permissions strictly under human control.

---

## 2. Target Connection Modes & When GDB Is Still Required

Earlier versions of this tool required you to boot firmware from non-volatile memory or use SoftConsole/GDB to load RAM builds before detaching GDB and attaching this GUI. With native `.elf` segment parsing and OpenOCD `load_image` integration, the **`OPENOCD`** toolbar now offers a **Target Mode dropdown** supporting two distinct workflows.

### Attach Mode vs. Target `.elf` Load Modes

- **Passive Attach Remains the Default (`Attach (Running)`):** Starting the GUI, clicking **Start OpenOCD**, or even loading an `.elf` file in the **`SYMBOLS`** bar **never** writes code or resets the target automatically. All `"Load .elf ..."` options in the dropdown and the **`Load`** button remain greyed out until a valid executable `.elf` is loaded.
- **Explicit Target `.elf` Download:** Once an executable `.elf` is loaded, you can switch the dropdown from `Attach (Running)` to one of three load strategies and click **`Load`** (mid-session) or **`Start OpenOCD`** (cold start). If the `.elf` file on disk was recompiled, clicking **`Load`** automatically refreshes all symbols, DWARF lines, and segments before downloading.

| Target Mode | OpenOCD Sequence | When to Use |
| :--- | :--- | :--- |
| **`Attach (Running)`** *(Default)* | Passive `curstate` check only (no `halt`, no `reset`, no `load_image`). | Attaching to an already-running board (booted from eNVM/flash/HSS or previously loaded) with zero disruption. |
| **`Load .elf & Run (Soft)`** | `halt; wait_halt` ➔ clear triggers ➔ `load_image` ➔ verify entry halfword ➔ `reg pc <e_entry>` ➔ `resume`. | Reloading LSRAM or pre-initialized DDR firmware **without** pulsing hardware reset (`ndmreset`/`SRST`) on PolarFire FPGA fabric peripherals. |
| **`Load .elf & Run (Reset)`** | `reset init` (fallback `reset halt` / `halt`) ➔ `load_image` ➔ verify entry ➔ `reg pc <e_entry>` ➔ `resume`. | Cold-starting targets whose `.cfg` uses `reset-init` hooks to initialize clocks/controllers, or forcing a clean CPU/peripheral reset before loading. |
| **`Load .elf & Break @ main`** | `halt` ➔ `load_image` ➔ `reg pc <e_entry>` ➔ hw `bp` at `main()` ➔ `resume` through `_start` (`crt0`). | Catching execution right at the start of `main()` after C startup code finishes initializing `sp`, `gp`, `.data`, and `.bss`, ready to **Step Over / Step Into**. |

### Conditions Where This Tool Cannot Substitute a Classical GDB / Vendor Chain

Although **`Load .elf`** replaces GDB for day-to-day RAM firmware loading, live tuning, variable watchpoints, and light C-line/instruction stepping, **it is not a full replacement for a classical GDB toolchain (`riscv64-unknown-elf-gdb` / SoftConsole) or vendor programming tools (Libero / FlashPro)** under the following conditions:

1. **Non-Volatile Flash, eNVM, QSPI & FPGA Bitstream Programming:**
   `load_image` writes `PT_LOAD` segments directly into memory-mapped volatile RAM (LSRAM, ITIM, DTCM, initialized DDR). It **cannot** program FPGA fabric bitstreams (`.stp` / `.job`), configure PolarFire eNVM/sNVM clients, or run flash sector erase/unlock/wear-leveling flows unless custom flash banks are explicitly scripted in OpenOCD. Use **Libero SoC / FlashPro Express** (or dedicated OpenOCD `program` flash scripts) for persistent non-volatile boot images.
2. **Complex Pre-Load `.gdbinit` Bring-Up (Unclocked / Untrained DDR):**
   In some SoC workflows, SoftConsole/GDB runs multi-step `.gdbinit` scripts *before* `load` to configure PLLs, train external DDR controllers, unlock PMP/MPU regions, or run first-stage boot stubs. If target DDR (`0x80000000`) is not already initialized by FPGA fabric, boot ROM/HSS, or OpenOCD's `reset-init` event, `load_image` will fail the entry-point readback verification check.
3. **Stack-Frame Local Variables, Register-Allocated Variables & Backtraces (`bt`):**
   GDB evaluates DWARF `.debug_loc` and `.debug_frame` (CFI) rules to track local variables living temporarily on the stack (`sp`/`fp`) or inside CPU registers (`a0`–`a7`, `s0`–`s11`), and unwinds nested call stacks (`backtrace`). This dashboard's DWARF engine targets **global and `static` RAM-resident variables** (plus heap/struct structures reachable via global pointers such as `ptr->field`) and does not unwind call stacks or inspect register-trapped locals.
4. **Unlimited Software Breakpoints, Complex Hit Conditions & RTOS Thread Awareness:**
   This tool uses **non-intrusive RISC-V hardware triggers (`bp ... hw`, `wp`)**, which are bounded by the core's synthesized trigger registers (`tdata1`/`tdata2`, typically 2–4 on `MIV_RV32`). Use GDB when you need dozens of simultaneous software breakpoints (`ebreak` RAM/flash patching), host-evaluated conditional breakpoints (`break foo if i == 500 && err != 0`), or FreeRTOS/Zephyr task-aware thread switching.
5. **Deep Trap / Exception Post-Mortem, Arbitrary CSR Editing & Semihosting:**
   Diagnosing early boot crashes or Synchronous Traps (`mcause`, `mepc`, `mtval`, `mstatus`), editing arbitrary GPR/FPU/CSR registers interactively, invoking target C functions (`call helper()`), simultaneously monitoring mixed harts across distinct per-widget `.elf` images, and JTAG semihosting (`printf` over JTAG) still require a full GDB session.

---

## 3. Modular Architecture & Symbol Files (.elf, .map, .lst)

The codebase is organized into eight focused Python modules—keeping the interactive GUI (`customtkinter` + `matplotlib`) cleanly decoupled from the zero-GUI-dependency headless core (`elf_dwarf.py`, `ocd_backend.py`, `waveform_analysis.py`, and `mcp_server.py`):

```text
RiscVLiveDebugger/
├── RiscVDebugger.py         # Main GUI, capsule toolbars, OCD args/hart selector, target loader, Refresh Guard, layout manager
├── ocd_backend.py           # OpenOCD TCP client, hart sync/fallback, CLI builder, .map/.lst parsers, RV32IMC step & ELF loader
├── elf_dwarf.py             # Pure-Python ELF32/ELF64 & DWARF (v2-v5) parser and C struct/array/pointer expression planner
├── waveform_analysis.py     # Pure-Python stats, signal health, step-response solver, radix-2 FFT, and spec verifier
├── mcp_server.py            # Headless stdio MCP server (11 tools across context, live reads, waveforms & policy-gated writes)
├── widgets_telemetry.py     # BaseWidget (2D grid/scroll/orient), ReadMonitor, VarSlider, EnumSelector, Plotter, Loader, AliveLight
├── widgets_breakpoints.py   # BaseBreakpointWidget (STOPPED/NEXT inspector, Step Over/Into), BreakOnFunc, BreakOnLine, BreakOnVar
├── widgets_roi.py           # RoiCropWidget (2D rectangular region selector, linear formula evaluator & 4x4 target sync)
├── requirements.txt         # customtkinter, matplotlib (optional: mcp for official SDK transport)
├── README.md
├── LICENSE                  # Apache 2.0
└── NOTICE
```

### System Dataflow

```text
+---------------------------------------------+   +-------------------------------------------+
|   Interactive GUI (CustomTkinter)           |   |   AI Client (VS Code / Claude / Cursor)   |
|   [Monitors] [Tuners/ROI] [Breakpoints]     |   |   "Verify loop vs spec" / "Analyze buffer"|
+----------------------+----------------------+   +---------------------+---------------------+
                       |                                                | stdio (JSON-RPC 2.0)
                       |                                                v
                       |                          +-------------------------------------------+
                       |                          |   Headless MCP Server (mcp_server.py)     |
                       |                          |   + waveform_analysis.py + WritePolicy    |
                       |                          +---------------------+---------------------+
                       |                                                |
                       +-----------------------+------------------------+
                                               |
                                               v
                  Shared Core (elf_dwarf.py + ocd_backend.py / TCP Port 6666)
  - Thread-safe Mutex Lock & Halted-State Preservation (never resumes human-halted cores)
  - Global Target Hart / Core Sync with Automatic Discovery & Graceful Fallback
  - 4-Layer Refresh Guard: Micro-Halt Slicing (<=45 ms) & Duty-Cycle Throttle (<=65%)
  - Hardware Triggers -> Stop/Next-Step Context + Step Over / Step Into + Snapshot
  - Optional ELF PT_LOAD Target Loader & Startup-Gated Supervisor Write Rollback
                                               |
+----------------------------------------------v----------------------------------------------+
|                                   OpenOCD Server Process                                    |
|            (Pre-CFG Extra Cmds + Post-CFG JTAG Speed + Colorized Console Stream)            |
+----------------------------------------------+----------------------------------------------+
                                               |
                                JTAG / SWD Hardware Interface
                                (Microchip FlashPro / FTDI / J-Link)
                                               |
+----------------------------------------------v----------------------------------------------+
|                        Target System (PolarFire FPGA / PolarFire SoC)                       |
|  +-----------------------------+                 +---------------------------------------+  |
|  |  Mi-V / E51+U54 RISC-V Core | <---Bus--->     |     Uncached LSRAM / DDR / ITIM       |  |
|  |   (Debug Program Buffer)    |                 |     Mapped via .elf / .map / .lst     |  |
|  +-----------------------------+                 +---------------------------------------+  |
+---------------------------------------------------------------------------------------------+
```

### Managing `.elf`, `.map`, and `.lst` Without Confusion

The **`SYMBOLS`** capsule (and `load_firmware_context` in MCP) supports three compiler artifacts—from a minimal `.map`-only setup up to full DWARF `.elf` inspection—and prevents stale-file mix-ups automatically:

| File Button | Role & What It Unlocks | Redundancy When `.elf` (with `-g`) Is Loaded |
| :--- | :--- | :--- |
| **`Load .elf`** *(Recommended)* | **All-in-One:** Extracts `.symtab` RAM variables & functions, DWARF `.debug_line` C source lines (plus local `.c`/`.h` snippets), DWARF `.debug_info` struct/union/array/pointer layouts, and `PT_LOAD` segments for target loading. | **Makes `.map` and `.lst` optional.** Status labels automatically display `(via .elf)` and `(lines via .elf)` in cyan. |
| **`Load .map`** | **Classic Standalone Mode:** Parses GNU Linker `.map` files for global RAM variable addresses, 1D arrays (`arr[3]`), raw pointer dereferences (`*ptr`), and function entry points. | Redundant for symbol addresses once `.elf` is loaded (still supported standalone for stripped builds). |
| **`Load .lst`** | **Optional Disassembly Text:** Parses `objdump -S` listing files for interleaved human-readable assembly mnemonics and `file.c:line` addresses. | Optional once `.elf` is loaded; adds exact `objdump` mnemonic text alongside live RV32IMC instruction decoding. |
| **`✕` (Clear)** | Clears all loaded symbol tables and snaps Target Mode back to safe `Attach (Running)`. | — |

- **Priority Merging & Build-Mismatch Guard:** When multiple files are loaded, symbols merge deterministically (**`.elf` > `.map` / `.lst`**). Both the GUI and MCP server cross-check file modification timestamps (`> 5 min` skew warning) and shared symbol addresses—warning or prompting immediately if two files belong to different firmware builds, and auto-reloading when `.elf` is recompiled on disk.

### Supported C Expression Syntax in Widgets & MCP Tools

| Expression Example | Supported Interfaces | Minimum Symbol File Required |
| :--- | :--- | :--- |
| `motor_speed` or `0x60000010` | All GUI widgets & MCP read/capture/write tools | `.map` or `.elf` (or none for raw `0x` hex) |
| `my_array[3]` or `my_array[0x03]` | All GUI widgets & MCP read/capture/write tools | `.map` (uses explicit `Type` stride) or `.elf` (uses DWARF stride) |
| `matrix[1][3]`, `cfg.pid.kp`, `sensors[2].val` | All GUI widgets & MCP read/capture/write tools | **`.elf`** compiled with `-g` (resolves static byte offsets & anonymous unions) |
| `*ptr`, `*(ptr + 2)` | GUI `Read Var` & MCP `read_target_values` / `capture_*` / `write_target_values` | `.map` or **`.elf`** (live two-stage RAM pointer dereference) |
| `ptr->field`, `ptr[2].gain`, `sys.p_cfg->limit` | GUI `Read Var` & MCP `read_target_values` / `capture_*` / `write_target_values` | **`.elf`** compiled with `-g` (live pointer chain with `NULL` & `ALIGN` guards) |

*Pressing `<Return>` after typing a DWARF-backed expression in `Read Var` (or leaving `var_type="auto"` in MCP tools) automatically selects its exact C primitive type (`uint8`..`int32`, plus `float` in MCP). Uninitialized (`0x00000000`) or misaligned pointers safely report `NULL` or `ALIGN`/`UNALIGNED` without faulting the Mi-V Debug Program Buffer.*

---

## 4. Firmware Requirements & Best Practices

To enable live parameter modification, telemetry acquisition, target `.elf` loading, and hardware breakpoints without unexpected optimization or linker side effects, follow five core rules:

### 1. Always Declare Monitored & Tuned Variables as `volatile` (Compiler Barrier)
If a variable is not marked `volatile`, GCC's optimization passes (`-O1`, `-O2`, `-O3`, `-Os`) cache the value inside CPU registers (`s0`–`s11`, `a0`–`a7`) across loop iterations and omit physical memory loads or stores. *(Tip: MCP's `query_symbols_and_types` automatically audits DWARF `DW_TAG_volatile_type` qualifiers and C declarations to catch missing `volatile` bugs!)*

```c
/* INCORRECT: Compiler may keep value in a CPU register forever */
uint32_t motor_target_rpm = 1000;

/* CORRECT: Forces CPU to emit actual lw/sw instructions on every access */
volatile uint32_t motor_target_rpm = 1000;
```

### 2. Global or File-Scope Static Linkage (RAM Residency)
Variables must reside permanently in RAM rather than temporarily on the function call stack (`sp`):
- With **`.map` only**, use **global linkage** (declared outside functions without `static`, or exposed via `-fdata-sections`).
- With **`.elf` (DWARF `-g`)**, both global variables and file-scope `static` RAM variables—including structs, nested unions, arrays, and global pointers to heap/driver structs—are discovered automatically.

### 3. Uncached Memory (LSRAM) & Mandatory `(NOLOAD)` for Target `.elf` Loading
On Microchip Mi-V cores, OpenOCD accesses memory when halted by injecting RISC-V `lw`/`sw` instructions into the **Debug Program Buffer** through the **halted CPU's own Load/Store Unit (LSU)** and L1 D-Cache:

- **CPU-Only Control Variables (Cached RAM Works):** Global `volatile` variables written by the GUI/MCP and read exclusively by the CPU remain coherent even in cached RAM.
- **FPGA Fabric / DMA Monitor Buffers (Uncached LSRAM Mandatory):** Buffers updated directly by **FPGA fabric logic (AXI4 master / DMA)** bypass the CPU's D-Cache and must be placed in **uncached LSRAM** (e.g., `0x60000000`) so the CPU's LSU reads physical RAM directly.
- **Critical `(NOLOAD)` Rule for `.hex` Generation AND OpenOCD `load_image`:** Always mark uncached telemetry sections `(NOLOAD)` in your linker script (`.ld`) and leave them uninitialized at file scope. This prevents multi-hundred-megabyte address gaps in Libero `.hex` files *and* prevents OpenOCD `load_image` from attempting slow JTAG writes into uninitialized fabric sections during **`Load .elf`**.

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

### Grouped 3-Bar Capsule Toolbar
Controls are organized into seven labeled capsules across three compact bars with hover tooltips on every control:

1. **Bar 1 — `OPENOCD` (3 Compact Sub-Rows):**
   - **Connection Row:** `openocd.exe` and `.cfg` selectors, **Start / Stop OpenOCD**, **Detach / Resume Session** (external JTAG handoff), **Reset CPU**, **Target Mode Dropdown** (`Attach (Running)` / `Load .elf & Run (Soft)` / `Load .elf & Run (Reset)` / `Load .elf & Break @ main`), and **Load**.
   - **`OCD ARGS` Sub-Row:** Pre-start **Extra Cmds** entry (for Tcl/CLI overrides applied *before* `-f <.cfg>`, such as `set DEVICE MPFS` on PolarFire SoC) + **`✕`** clear button, and pre-start **JTAG Clock (`kHz`)** selector (`Default (.cfg)` or custom integer kHz applied *after* `-f <.cfg>`). Both fields lock automatically while a managed OpenOCD instance is running.
   - **`TARGET HART` Sub-Row:** Global target hart/core selector (`Auto (OCD Current)`, discovered target names, or hart indices `0..4` / `hart0..hart4`), **`⟳ Probe`** live target discovery button, color-coded **Live Hart Status Badge** (showing active hart, running/halted state, total hart count, and a per-hart state table on hover), and `.cfg` / `MPFS` **`SMP` hint** indicator.
2. **Bar 2 — `SYMBOLS` | `LIVE SYNC` | `LAYOUT`:**
   - **`SYMBOLS`:** **Load .elf**, **Load .map**, **Load .lst**, and **`✕`** (clear symbols).
   - **`LIVE SYNC`:** **Read All**, **Auto** switch + **`ms`** period, **Sync Target**, and **Align Plots**.
   - **`LAYOUT`:** **Arrange**, **Load**, **Save**, and **Delete All**.
3. **Bar 3 — `MONITOR` | `WRITE / TUNE` | `BREAKPOINTS`:** Groups all 10 widget spawners by hardware impact—passive readers (`+ Read Var`, `+ Mem Plotter`, `+ Alive Light`), active RAM writers (`+ Slider`, `+ Enum`, `+ ROI`, `+ Mem Loader`), and CPU-halting hardware triggers (`+ Func`, `+ Line`, `+ Var`).

### Free-Form 2D Tile Workspace & Layout Controls
Every widget is a movable, resizable 2D tile snapped to a `20 px` grid:
- **Move (`⠿`) & Resize (`◢`):** Drag the top-left `⠿` handle to position tiles side-by-side; drag the bottom-right `◢` grip to resize. Automatic viewport scrollbars appear whenever a tile is resized smaller than its natural content.
- **Portrait / Landscape Auto-Reflow (`ReadMonitor`):** Resizing a `Read Var` tile taller than wide automatically reflows controls vertically and rotates its time-series plot into a vertical strip chart (`Auto-X`, `X-Min`, `X-Max`).
- **Arrange (`Arrange`):** Packs scattered or overlapping tiles neatly into open 2D grid gaps while preserving visual row/column order and custom tile sizes.
- **Save / Load (`layout.json`):** Persists all widgets, data types, independent display formats, dynamic bitfields, and `(x, y, w, h)` geometry. *(Global `Read All Auto` always loads safely as `OFF`.)*
- **Clear Workspace (`Delete All`):** Prompts for confirmation, cancels all active polling/debounce timers and Matplotlib figures, destroys all tiles, and automatically sends `rbp all; rwp all` to OpenOCD if any hardware triggers were armed so the target never halts on an orphaned breakpoint (with an option to resume the CPU if currently halted).

---

### Global Batch Polling & Refresh-Time Safety Guard (`LIVE SYNC`)

#### 1. One-Shot Batch Snapshot (`Read All`)
Collects every active **`Read Var`**, **`Alive Light`**, and **`Mem Plotter`** widget on the workspace, deduplicates identical `(address, command, count)` reads, evaluates dynamic pointer chains, and updates all monitors in one coordinated JTAG transaction. *(Also runs automatically in halted-only mode whenever a breakpoint hits or steps.)*

#### 2. Periodic Global Polling (`Read All + Auto`) & 4-Layer Refresh Guard
Toggling **`Auto`** next to **`Read All`** polls all workspace monitors inside a single unified timer loop:
- **Safe Defaults & Explicit Hardware Warning:** Defaults to **`OFF`** at **`1000 ms`** (`1 Hz`) with a hard **`250 ms` minimum floor** (`4 Hz` max). Displays a hardware usage-limitations confirmation dialog on first activation (and whenever `< 500 ms` is chosen), consolidates any individual widget `Auto` or `Align Plots` timers to eliminate duplicate CPU halts, and prompts to skip heavy `Mem Plotter` dumps (`> 256` words) during continuous ticks.
- **4-Layer Refresh-Time Safety Guard:**
  1. **Micro-Halt Slicing (`<= 16` reads, `<= 128` words, `<= 45 ms` max halt):** Automatically releases the running CPU (`resume`) for a `3 ms` execution breather between slices so PWM/PID ISRs and software watchdogs continue servicing hardware.
  2. **Oversized Batch Confirmation (`> 1024` words):** Warns before executing huge manual block dumps on a running target.
  3. **Overrun & JTAG Duty-Cycle Auto-Throttling (`> 65%` bus load):** Tracks wall-clock lock + JTAG transfer times across a rolling 1-second window. If refresh duration exceeds budget for 3 consecutive ticks or cumulative JTAG occupancy exceeds `650 ms/s`, poll periods automatically scale upward (`1.5x`) with a `[Refresh Guard]` log notice.
  4. **3-Strike Failure Circuit Breaker:** Automatically pauses `Auto` polling after 3 consecutive JTAG communication errors.

#### 3. Write Widget Pull (`Sync Target`) & Lockstep Tracing (`Align Plots`)
- **`Sync Target`:** Reads live target RAM once and silently updates `VarSlider`, `EnumSelectorWidget`, and `RoiCropWidget` controls to match current firmware state without echoing writes back to RAM.
- **`Align Plots`:** Locks multiple `Auto`-polling `Read Var` plots onto the longest-running master trace's X axis (`NaN` pre-padded) and samples them together in one halt cycle.

---

### Live Telemetry & Control Widgets (`widgets_telemetry.py` & `widgets_roi.py`)

#### Independent Hardware `Type` vs. Display `Fmt`
Across all three monitor widgets (**`+ Read Var`**, **`+ Mem Plotter`**, and **`+ Alive Light`**), **memory access type (`Type`)** and **visual display base (`Fmt`)** are completely independent:
- **`Type` (`uint8`, `uint16`, `uint32`, `int8`, `int16`, `int32`):** Controls JTAG access width (`mdb` / `mdh` / `mdw`), array stride, two's-complement sign extension, and progress-bar bounds.
- **`Fmt` (`Dec`, `Hex`, `Bin`, `Oct`, `Float`):** Re-renders cached raw words and plot axes **instantly with zero JTAG traffic**—including zero-padded hex (`0x00FF`), nibble-grouped binary (`0b1010_0101`), octal (`0o377`), and IEEE-754 16/32-bit float decoding.

#### 1. Variable Read Monitor (`+ Read Var`)
- **Independent `Type` & `Fmt`:** Auto-scales readout font sizes so full 16/32-bit grouped binary and octal strings stay legible without clipping, and formats plot Y-axis (or portrait X-axis) ticks to match `Fmt`.
- **Fixed-Point Scaling (`Frac`):** Converts raw integers ($Q$-format) in `Dec` mode into engineering units:
  $$\text{Displayed Value} = \frac{\text{Raw Integer}}{2^{\text{Frac Bits}}}$$
- **Dynamic Bitfield Inspector (`Bitfields`, `1 .. Data Width`):** Configurable **`Num Bitfields`** (`-` / `+` buttons or direct entry) scaling dynamically up to **`8`** (`uint8`/`int8`), **`16`** (`uint16`/`int16`), or **`32`** (`uint32`/`int32`) rows. Includes automatic `Type`-change clamping with non-destructive field backup, a one-click **`Fill 0..N-1`** sequential bit populator, and an independent **`BF Fmt`** selector (`Dec+Hex`, `Dec`, `Hex`, `Bin`).
- **Live Time-Series Plot (`Plot`):** Configurable buffer depth, `Auto-Y` (or portrait `Auto-X`) scaling, and manual axis bounds.

#### 2. Memory Block Plotter (`+ Mem Plotter`)
- Dumps contiguous arrays (`uint8`..`int32`) with automatic `128`-word micro-halt slicing when the CPU is running, rendering **Bar (Histogram)** or **Line (Waveform)** plots.
- Supports independent **`Fmt`** (`Dec`, `Hex`, `Bin`, `Oct`, `Float` buffer decoding) on Y-axis ticks plus a live mouse-hover inspector (`[index | +0xOffset] = formatted_value`).

#### 3. Alive Light Indicator (`+ Alive Light`)
- Displays **Green (`TRUE (<formatted_val>)`)** when non-zero, **Gray (`FALSE (<formatted_val>)`)** when zero, and **Red** on JTAG/address errors, with independent **`Type`** and **`Fmt`** selectors.

#### 4. Variable Write Slider (`+ Slider`)
- Continuous parameter tuning (`uint8`..`int32`) debounced by `200 ms` while dragging.

#### 5. Discrete Choice / Enum Switcher (`+ Enum`)
- Single-click state switcher supporting `uint8`..`int32` and IEEE-754 `float` via `Label1:Val1, Label2:Val2` pairs (e.g., `IDLE:0, CLOSED_LOOP:1, FAULT_TEST:2`).

#### 6. 2D Rectangular Region Selector (`+ ROI` / `widgets_roi.py`)
- Interactive 2D virtual frame (`Frame W` × `Frame H`) with mouse pan/corner/edge resize, manual vertex entries (`UL_X`, `UL_Y`, `LR_X`, `LR_Y`), linear expression evaluation (`UL_X..LR_Y`, `FW`, `FH`) mapped to up to 4 RAM outputs in one batch write, and $4 \times 4$ inverse **`Sync Target`** reconstruction.

#### 7. Memory File Loader (`+ Mem Loader`)
- Batch-uploads raw `.hex`, `.dat`, or `.txt` word sequences into target RAM in 30-word chunks for LUTs, filter coefficients, or test vectors.

---

### Hardware Breakpoint, Stepping & Execution Inspector Widgets (`widgets_breakpoints.py`)

All three breakpoint widgets (`+ Func`, `+ Line`, `+ Var`) use native RISC-V Debug Triggers (`hw`) and share a unified **Execution Inspector & Split-Pane Snapshot** UI:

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
| **`+ Func`** | `bp <addr> 2 hw` | Scroll & click any function from `.elf` or `.map` (or enter a hex address). |
| **`+ Line`** | `bp <addr> 2 hw` | Scroll & click any `file.c:line` from `.elf` DWARF `.debug_line` or `.lst` (or enter a hex address). |
| **`+ Var`** | `wp <addr> <len> <r\|w\|a>` | Scroll & click any variable (or enter `struct.field` / `arr[i]`) to halt on **Write (`w`)**, **Read (`r`)**, or **Access (`a`)**. |

---

## 6. OpenOCD Integration & External JTAG Handoff

### Colorized Live Console, Pre-Start CLI Overrides & JTAG Clock Control
- **Start OpenOCD:** Spawns OpenOCD in a colorized live console (`[Launch]` command preview in DarkGray, `Error` in Red, `Warn` in Yellow, `Info` in Cyan) and waits until target JTAG examination completes on `port 6666`:
  ```bash
  openocd -s <search_dirs> [extra_pre_cfg_args] -f <main_cfg> [-c "adapter speed <khz>"]
  ```
- **Pre-Start `Extra Cmds` (`OCD ARGS` Sub-Row):** Injects Tcl variable overrides or extra OpenOCD CLI flags **before** `-f <main_cfg>` so board scripts see them during initialization:
  - **PolarFire SoC (`MPFS`) with `board/microsemi-riscv.cfg`:** Enter `set DEVICE MPFS` (automatically wrapped as `-c "set DEVICE MPFS"`) or paste SoftConsole-style CLI flags (`--command "set DEVICE MPFS"`). Multiple Tcl statements can be separated with semicolons (e.g., `set DEVICE MPFS; set ACTEL_FLASHPRO_PORT FP6`). If `--file` repeats the `.cfg` already selected in `CFG:`, it is deduplicated automatically.
- **Pre-Start `JTAG Clock` Override (`kHz`):** Selecting or typing a speed in `kHz` (e.g., `1000` or `2000`) appends `-c "adapter speed <khz>"` **after** `-f <main_cfg>` so it overrides any hardcoded `adapter speed` inside the `.cfg` script before initial JTAG scan-chain interrogation. Leave at **`Default (.cfg)`** to keep the script's native speed. *(Both pre-start fields lock automatically while OpenOCD is running and are preserved across `Detach` / `Resume Session` restarts.)*
- **Reset CPU:** Dispatches `rbp all; rwp all; reset run`, clearing active hardware triggers before rebooting into free-running execution.

### Global Target Hart / Core Selector & Graceful Fallback (`TARGET HART` Sub-Row)
- **Live Target Discovery (`⟳ Probe` & Auto-Discovery on Connect):** Queries OpenOCD (`target names`, `target current`, and `targets`) to populate the dropdown with all discovered cores/harts (e.g., `MPFS.e51`, `MPFS.u54_1`..`u54_4`, `riscv.cpu0`, or ARM `chip.cpu0`/`cpu1`) and displays a color-coded status pill (`● HART: <name> [running|HALTED] • N harts`) with a full per-hart state table in its hover tooltip.
- **Flexible Selection (`Auto` vs. Pinned Hart):**
  - **`Auto (OCD Current)` *(Default)*:** Uses OpenOCD's active target with zero per-transaction switching overhead—keeping single-core sessions completely transparent.
  - **Pinned Hart / Core:** Select any discovered target name, short alias (`e51`, `u54_1`), or numeric index (`0`..`4`, `hart1`, `cpu0`). Every OpenOCD socket transaction automatically targets that hart.
- **Graceful Fallback Protection:** If you pre-select or type a hart name/index that does not exist on the connected hardware (for example, `hart3` when connecting to a single-core `MIV_RV32` FPGA), the backend never crashes or fails reads/writes—it falls back cleanly to OpenOCD's active target (`Auto`), flashes an amber `⚠ FALLBACK ➔ <active_target>` indicator badge, and logs a clear recovery notice.
- **SMP vs. AMP Halt Visibility:** Passively inspects the `.cfg` file and `Extra Cmds` (`target smp` / `set DEVICE MPFS`) to display an `[SMP in .cfg: breakpoints halt grouped harts]` or `[MPFS override ready • PolarFire SoC 5-hart SMP]` hint so multi-core all-stop breakpoint behavior is immediately clear even on bare-metal AMP firmware.

### External JTAG Handoff (`Detach Session` / `Resume Session`)
Because a single USB JTAG cable (e.g., FlashPro6) cannot be shared simultaneously between OpenOCD and FPGA fabric logic analyzers (such as **Synopsys Identify** or **Microchip SmartDebug**):
1. Halt at a hardware breakpoint (or leave the target running) and click **`Detach Session`**.
2. The GUI freezes polling/step controls (purple border cue), snapshots the active target hart, `PC`/`SP`/`RA`, and armed triggers, and shuts down OpenOCD cleanly so Windows/Linux releases the USB JTAG handle—while the RISC-V hart **remains frozen in Debug Mode (`dcsr`) in hardware**.
3. Perform your FPGA signal inspection in Identify/SmartDebug (avoid issuing a board/core reset if you want to preserve the halted CPU state), close the external tool's JTAG connection, and click **`Resume Session`**.
4. The GUI restarts OpenOCD (re-applying your `Extra Cmds` and `JTAG Clock` overrides automatically), re-selects the snapshotted hart, verifies that `reg pc` (and `sp`/`ra`) still matches the pre-detach halt state, and restores armed hardware triggers and **`Step Over` / `Step Into` / `Resume Code`** controls seamlessly.

---

## 7. Headless MCP Server & AI-Assisted Verification

`mcp_server.py` and `waveform_analysis.py` expose the debugger's ELF/DWARF parser, C expression planner, and OpenOCD TCL telemetry engine over the **Model Context Protocol (`stdio` transport)**. This allows AI coding agents (**VS Code GitHub Copilot Agent**, **Claude Desktop**, **Claude Code**, **Cursor**) to correlate C firmware against system requirements, inspect live or halted target state, capture and post-process waveforms mathematically, and optionally tune bounded supervisor parameters.

### Design Philosophy & Hardware Safety Boundaries

- **Headless & Zero-GUI Dependency:** `mcp_server.py` runs directly on `elf_dwarf.py`, `ocd_backend.py`, and `waveform_analysis.py` without importing `tkinter`, `customtkinter`, or `matplotlib`. It automatically uses the official Python `mcp` SDK (`MCPServer` / `FastMCP`) if installed, and falls back transparently to a built-in zero-dependency Python `stdlib` JSON-RPC 2.0 `stdio` server if `mcp` is not installed.
- **Human Keeps Control of Breakpoints & Stepping:** Setting hardware triggers, stepping instructions, and resuming execution remain strictly under human control. When you pause the target at a GUI breakpoint and ask the AI for help, `get_target_status` and `read_target_values` inspect `PC`, `RA`, `SP`, C source windows, and RAM variables **in place without ever resuming the halted core**, returning structured `advisory_only` break correlation objects.
- **Non-SBA Micro-Halt Slicing & Duty-Cycle Guard:** On running non-SBA cores (e.g., PolarFire Mi-V), MCP reads and buffer dumps apply the same micro-halt slicing (`<= 16` scalar reads or `<= 128` block words per `<= 45 ms` halt with a `3 ms` breather) and `<= 65%` JTAG duty-cycle auto-throttling as the GUI.
- **Server-Side Waveform Store (`capture_id`):** Raw arrays (up to `16,384` samples) stay server-side in memory under a `capture_id` (with optional UTF-8 `.csv` export) rather than flooding LLM context tokens. Capture tools return basic summary stats plus an extrema-preserving 32-point preview, while `analyze_waveform(capture_id, ...)` computes deterministic pure-Python step-response metrics, radix-2 FFT dominant frequencies, and `expected_spec` pass/fail verdicts.
- **Startup-Controlled Write Gate (AI Cannot Self-Unlock):** Target RAM writes are **disabled by default** (`writes_enabled=False`). Only the human operator can unlock writes at server startup via `--allow-writes` or a JSON policy file (`--policy mcp_write_policy.json`) defining symbol/address allowlists and `[min, max]` clamps. Even when writes are disabled, `write_target_values(..., dry_run=True)` always works so the AI can validate and preview exact OpenOCD `mwb`/`mwh`/`mww` commands safely.

### Summary of the 11 v1 MCP Tools

| # | Tool Name | Group | Mode | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| **1** | `load_firmware_context` | A. Context & Code | Setup | Load `.elf` / `.map` / `.lst` / `.cfg`, set C `source_roots`, OpenOCD `host:port`, and `target_hart`. (All args optional; auto-reloads on `.elf` recompile.) |
| **2** | `get_riscv_config` | A. Context & Code | Read-Only | Parse OpenOCD `.cfg` and query live target/hart names, SMP status, adapter speed, and SBA vs. non-SBA Program Buffer hints. |
| **3** | `query_symbols_and_types` | A. Context & Code | Read-Only | Search variables, functions, and DWARF structs/unions; resolve C expressions (`cfg.pid.kp`, `ptr->val`, `arr[3]`); audit `volatile` qualifiers & uncached LSRAM sections. |
| **4** | `inspect_source_context` | A. Context & Code | Read-Only | Read a C source window around a `function_name`, `file.c:line`, or hex `pc_addr` and separate `referenced_global_symbols` from local identifiers. |
| **5** | `get_target_status` | B. Live Status & Read | Read-Only | Check OpenOCD connection, `curstate`, active hardware triggers, and (if halted) `PC`/`RA`/`SP`, RV32IMC decode, next-step preview, C window, & `advisory_only` break correlation. |
| **6** | `read_target_values` | B. Live Status & Read | Read-Only | Coherently read `1..32` C expressions with DWARF auto-typing (`uint8`..`int32`, `float`), $Q$-format `frac_bits`, and named `bitfields` (`{"fault": "7:4"}`). |
| **7** | `capture_memory_buffer` | C. Waveforms & Math | Read-Only | Burst-dump contiguous RAM arrays or circular DMA/ISR ring buffers (unwrapped via `ring_head_expr`) into a `capture_id` + optional `.csv`. |
| **8** | `capture_time_series` | C. Waveforms & Math | Read-Only | Sample `1..8` C expressions in lockstep over time (`interval_ms >= 50`, JTAG duty-cycle guarded) into a `capture_id` + optional `.csv`. |
| **9** | `analyze_waveform` | C. Waveforms & Math | Read-Only | Run deterministic post-analysis on `capture_id`: stats, rail clipping/spikes, step response (`overshoot_pct`, `rise_time_10_90_s`, `settling_time_s`, `steady_state_error`, `damping_regime`), Hann-windowed FFT oscillation, and `expected_spec` pass/fail grading. |
| **10** | `write_target_values` | D. Supervisor Write | Policy-Gated | Atomic `1..16` item write with `dry_run`, `.text`/`.rodata` protection, policy clamping, in-halt readback verification, and pre-write baseline logging. |
| **11** | `rollback_target_writes` | D. Supervisor Write | Policy-Gated | Restore modified RAM addresses atomically to their pre-session initial baseline (`all_to_initial`) or undo the `last_transaction`. |

---

### Configuring the MCP Server (Client Examples)

#### 1. Quick CLI Smoke Test
Before registering the server in your AI client, verify that `mcp_server.py` discovers all 11 tools cleanly:
```bash
python mcp_server.py --self-test
```
*(Optional: `pip install mcp` if you want to run over the official Python MCP SDK transport; otherwise `mcp_server.py` runs out-of-the-box using its built-in zero-dependency `stdlib` JSON-RPC `stdio` server.)*

#### 2. VS Code (GitHub Copilot Agent Mode — `.vscode/mcp.json`)
Create `.vscode/mcp.json` inside your firmware or debugger workspace (read-only mode by default):

```json
{
  "servers": {
    "riscv-debugger": {
      "type": "stdio",
      "command": "python",
      "args": [
        "C:/path/to/RiscVLiveDebugger/mcp_server.py",
        "--ocd-host", "127.0.0.1",
        "--ocd-port", "6666",
        "--elf", "${workspaceFolder}/Debug/firmware.elf",
        "--source-root", "${workspaceFolder}/src"
      ]
    }
  }
}
```
*(Note: `--elf` and `--source-root` are completely optional at startup—you can omit them and either start your debug session manually or let the AI call `load_firmware_context` on demand.)*

#### 3. Claude Desktop (`claude_desktop_config.json`) or Cursor (`.cursor/mcp.json`)
Add the server under `mcpServers` (shown below on Windows with an explicit Python path and an optional supervisor write policy):

```json
{
  "mcpServers": {
    "riscv-debugger": {
      "command": "C:/Users/you/AppData/Local/Programs/Python/Python312/python.exe",
      "args": [
        "C:/path/to/RiscVLiveDebugger/mcp_server.py",
        "--ocd-host", "127.0.0.1",
        "--ocd-port", "6666",
        "--policy", "C:/path/to/firmware_project/mcp_write_policy.json"
      ]
    }
  }
}
```

#### 4. Claude Code CLI
```bash
claude mcp add riscv-debugger -- python /path/to/RiscVLiveDebugger/mcp_server.py --ocd-host 127.0.0.1 --ocd-port 6666
```

#### 5. Optional Supervisor Write Policy (`mcp_write_policy.json`)
To allow the AI to test bounded parameter adjustments (such as PID gains or setpoints) while strictly protecting all other firmware symbols and address spaces, pass `--policy mcp_write_policy.json`:

```json
{
  "writes_enabled": true,
  "require_allowlist": true,
  "allowed_symbols": [
    "pid_cfg.kp",
    "pid_cfg.ki",
    "pid_cfg.kd",
    "motor_target_rpm"
  ],
  "denied_symbols": [
    "safety_*",
    "fault_*"
  ],
  "allowed_address_ranges": [
    ["0x60000000", "0x6000FFFF"]
  ],
  "clamps": {
    "pid_cfg.kp": [0.0, 5.0],
    "pid_cfg.ki": {"min": 0.0, "max": 2.0, "action": "clamp"},
    "motor_target_rpm": {"min": 0, "max": 3000, "action": "reject"}
  }
}
```

#### Example Prompts Once Connected
- **Requirement vs. Code & Live State Verification:**
  *"Load `Debug/firmware.elf` with source root `src/`. Audit the control loop variables for missing `volatile` or cache coherency issues, read their live values from OpenOCD, and verify whether `PID_Compute_Step` matches a 1 kHz anti-windup spec."*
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
3. **OpenOCD & JTAG Drivers:** OpenOCD binary (bundled with SoftConsole or standalone xPack RISC-V OpenOCD) and **Microchip FlashPro Express** / FTDI / J-Link USB drivers.

### Launching the Dashboard
```bash
python RiscVDebugger.py
```

### Workflow A: Passive Live Attach to an Already-Running Board (Default)
1. Leave the Target Mode dropdown in **`Attach (Running)`**, select `openocd.exe` and your `.cfg`.
2. *(Optional — PolarFire SoC / Long Cables)* Enter pre-CFG overrides in **`Extra Cmds`** (e.g., `set DEVICE MPFS` for `board/microsemi-riscv.cfg`), optionally lower **`JTAG Clock`** (e.g., `2000` kHz), and optionally select a specific **`TARGET HART`** (or leave on `Auto (OCD Current)`).
3. Click **Start OpenOCD** (or click **`⟳ Probe`** if attaching to an already-running external OpenOCD server).
4. Click **Load .elf** (recommended all-in-one) *or* **Load .map** (+ optional **Load .lst**).
5. Spawn monitors, writers, or breakpoints; click **Sync Target** if restoring a saved `layout.json` against a running board; use **Read All** (or **Read All + Auto** at `1000 ms`) for coordinated telemetry.

### Workflow B: Loading & Starting a Compiled `.elf` on Target RAM (GDB-Free)
1. Click **Load .elf** in the **`SYMBOLS`** capsule and select your compiled firmware `.elf` (un-greys the Target Mode dropdown).
2. In the **`OPENOCD`** capsule dropdown, select **`Load .elf & Run (Soft)`**, **`Load .elf & Run (Reset)`**, or **`Load .elf & Break @ main`**.
3. Click **Start OpenOCD** (if disconnected) or **Load** (if OpenOCD is already running) and confirm the segment size and `Entry PC` prompt.
4. When iterating on C code, recompile in your build tool and click **Load** again—the dashboard automatically detects the newer `.elf` timestamp, reloads DWARF symbols/lines, downloads the new image, and restarts execution.

### Workflow C: Hybrid Human + AI MCP Debugging Session
1. Start OpenOCD from `RiscVDebugger.py` (or standalone CLI) so TCL `port 6666` is active.
2. Use the GUI interactively to load `.elf`, watch live plots, or arm hardware breakpoints (`+ Func` / `+ Line` / `+ Var`). *(Tip: Pause `Read All Auto` when running long multi-second MCP `capture_time_series` runs so both processes don't compete for JTAG bandwidth.)*
3. Ask your MCP-connected AI assistant to audit firmware vs. live RAM values, diagnose a halted breakpoint context, or capture and grade a step-response buffer.

---

## 9. Failure Modes, Edge Cases & Limitations

1. **Hardware Watchdog Timers (WDT):** Halting a CPU at a breakpoint—or polling too aggressively with `Read All Auto` / `capture_time_series`—pauses software WDT service loops. Ensure WDT timeouts have ample margin for micro-halts, and disable WDTs during interactive breakpoint stepping.
2. **CPU Micro-Stutters & Peripheral Read Side-Effects:** On non-SBA cores like `MIV_RV32`, every memory read halts the core briefly via the Debug Program Buffer. Keep global `Read All Auto` at conservative rates (`500–1000+ ms`) on hard real-time control loops, and **never** auto-poll hardware FIFO data registers or clear-on-read interrupt status registers.
3. **Multi-Core OpenOCD `target smp` All-Stop Behavior:** On multi-core devices like PolarFire SoC (`E51` + `U54_1..U54_4`), vendor `.cfg` scripts frequently group harts under `target smp`. Even when running bare-metal AMP firmware (independent code per hart), OpenOCD's `target smp` coordinates halts across the grouped harts—so hitting a breakpoint or performing a Program Buffer read halts the SMP group together unless a custom non-SMP `.cfg` is used. Also note that flat symbol lookup in a single `.elf` resolves global variables uniquely, whereas identically named file-scope `static` variables across separate per-hart `.c` files share a flat name unless given distinct identifiers or raw addresses.
4. **Concurrent GUI + MCP Socket Contention:** Because OpenOCD's TCL server (`port 6666`) executes commands sequentially, avoid leaving high-rate GUI `Auto` polling active at the exact same moment the MCP server is executing a `capture_time_series` sweep. When the target is halted at a GUI breakpoint, GUI auto-polling disables automatically and MCP tools safely inspect the halted state without resuming the CPU.
5. **Non-SBA `.elf` Download Speed & Pre-Initialized RAM:** Downloading an `.elf` via the Debug Program Buffer transfers at roughly `15–60 KB/s` depending on JTAG `adapter speed`. Small `32–64 KB` LSRAM builds load in `1–3 s`; multi-hundred-kilobyte DDR builds take longer (timeouts scale automatically up to `180 s`), and target DDR must already be clocked/initialized prior to `load_image`.
6. **RISC-V Hardware Trigger Slot Limit:** `MIV_RV32` cores typically synthesize `2` to `4` hardware trigger registers (`tdata1`/`tdata2`). Note that **`Step Over`** temporarily borrows `1` free hardware trigger slot when skipping over a function call (`jal`/`jalr`)—if all hardware slots are already armed, disarm one trigger or use **`Step Into`**.
7. **Zombie OpenOCD Processes:** Closing the GUI window terminates OpenOCD automatically. If Python is force-killed externally, free `port 6666` via `taskkill /F /IM openocd.exe` (Windows) or `pkill openocd` (Linux).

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

Adding an optional **"Non-Halting (SBA) Mode"** toggle is planned for third-party RISC-V cores that implement SBA and ARM Cortex-M targets using AHB-AP/AXI-AP.

### 2. Per-Widget Multi-Core Pinning, Multi-ELF Association & OpenOCD Session Profiles
While both the GUI (`TARGET HART` selector with automatic discovery and graceful fallback) and `mcp_server.py` (`target_hart`) now support **global target hart/core selection**, future enhancements include:
- Persisting OpenOCD startup profiles (`Extra Cmds`, `JTAG Clock`, and preferred `TARGET HART`) inside workspace `.json` files or named board presets.
- Optional per-widget hart pinning and multi-`.elf`/`.map` association for simultaneous mixed-core AMP monitoring across separate firmware binaries.

---

## 11. License & Attribution

This project is licensed under the **Apache License, Version 2.0**. You may freely use, modify, and distribute this software for personal, academic, or commercial purposes.

**Developed by Leonardo Di Carlo.** See the accompanying `NOTICE` file for copyright and attribution details.