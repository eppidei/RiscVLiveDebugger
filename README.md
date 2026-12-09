# Live Memory Tuner, Telemetry & Hardware Breakpoint Dashboard

A standalone, non-intrusive memory inspection, live parameter tuning, hardware breakpoint/watchpoint, and telemetry acquisition GUI for embedded processors and FPGA soft-cores.

While conceived specifically to overcome the limitations of debugging workflows on **Microchip PolarFire SoC and Mi-V (RISC-V)** soft-cores, the architecture connects directly to **OpenOCD's TCL server (port 6666)** and is target-agnostic—functioning with any CPU or core supported by OpenOCD (RISC-V, ARM Cortex-M, ESP32, etc.).

---

## Table of Contents

1. [Motivation: The PolarFire / Mi-V Debugging Problem](#1-motivation-the-polarfire--mi-v-debugging-problem)
2. [Modular Architecture & Repository Structure](#2-modular-architecture--repository-structure)
3. [Firmware Requirements & Best Practices](#3-firmware-requirements--best-practices)
4. [2D Workspace, Grouped Toolbars & Widget Reference](#4-2d-workspace-grouped-toolbars--widget-reference)
5. [OpenOCD Integration, Colorized Console & External JTAG Handoff](#5-openocd-integration-colorized-console--external-jtag-handoff)
6. [Getting Started & Typical Workflow](#6-getting-started--typical-workflow)
7. [Failure Modes, Edge Cases & Limitations](#7-failure-modes-edge-cases--limitations)
8. [Roadmap & Future Improvements](#8-roadmap--future-improvements)
9. [License & Attribution](#9-license--attribution)

---

## 1. Motivation: The PolarFire / Mi-V Debugging Problem

Developing real-time embedded firmware on FPGA soft-cores (such as the Microchip Mi-V core implemented in PolarFire FPGA fabric) reveals significant deficiencies in traditional IDE-based toolchains (e.g., SoftConsole, Eclipse, and GDB):

- **Invasive Halts Destroy Real-Time Systems:** Traditional debugging relies on heavy GDB sessions. Prolonged halts freeze PWM generation, motor commutation, closed-loop PID controllers, and active communication buses, frequently triggering hardware faults.
- **GDB Polling Instability:** Continuous watch-expression polling over GDB often leads to serial/JTAG packet desynchronization, crashing the GDB server and necessitating complete hardware power cycles.
- **Exclusive JTAG Pin Contention:** On Microchip PolarFire devices, OpenOCD and FPGA fabric logic analyzers / hardware debuggers (such as Synopsys Identify or SmartDebug) cannot share the same physical JTAG pins concurrently.
- **Lack of Specialized Instrumentation:** Standard debuggers cannot natively render live time-series plots, decode fixed-point ($Q$-format) fractions, parse hardware bitfield registers dynamically, or plot memory arrays as histograms.
- **Heavyweight Footprint:** Requiring a multi-gigabyte IDE installation just to tune control parameters, inspect buffers, or test hardware in a lab environment introduces unnecessary overhead.

### The Solution

This tool bypasses GDB entirely and is built as a **live-attach instrumentation and tuning dashboard** rather than a firmware flasher or a full source-level step debugger. It communicates directly with OpenOCD's TCL command interface (`port 6666`) to attach to an already-programmed or running target:

- **Low-Intrusion Live Tuning & Telemetry:** For routine monitoring and parameter adjustments, the core is briefly halted, inspected or updated, and resumed within microsecond windows—avoiding heavy GDB sessions and prolonged halts that disrupt real-time control loops.
- **Cycle-Coherent Breakpoint Snapshots & JTAG Handoff:** Native RISC-V hardware triggers (`bp` and `wp`) halt the target at full clock speed, capture a single-pass snapshot of firmware variables, and optionally allow **detaching OpenOCD** to hand the JTAG pins over to an external FPGA hardware debugger while the CPU remains frozen at the breakpoint.
- **Scoped Data Loading (Not Firmware Flashing):** While the Memory File Loader (`MemFileLoader`) can write data blocks or buffers (such as LUTs, coefficients, or test vectors) into target memory, flashing full executable images, managing flash controllers, or running step-by-step source debugging remains outside this tool's scope and should be handled via your normal build/programming workflow (e.g., SoftConsole, FlashPro, or dedicated OpenOCD flash scripts).

---

## 2. Modular Architecture & Repository Structure

The application is split into five focused Python modules for maintainability:

```text
RiscVLiveDebugger/
├── RiscVDebugger.py         # Main GUI window, grouped capsule toolbars, JTAG handoff, and 2D workspace
├── ocd_backend.py           # OpenOCD TCP socket client, console/detach lifecycle, .map/.lst & array resolver
├── widgets_telemetry.py     # BaseWidget (2D grid/portrait reflow), VarSlider, EnumSelector, ReadMonitor, Plotter, Loader, AliveLight
├── widgets_breakpoints.py   # BaseBreakpointWidget, BreakOnFunc, BreakOnLine, BreakOnVar
├── widgets_roi.py           # RoiCropWidget (2D rectangular region selector & linear formula evaluator)
├── requirements.txt         # customtkinter, matplotlib
├── README.md
├── LICENSE                  # Apache 2.0
└── NOTICE
```

### System Dataflow

```text
+-------------------------------------------------------------------------------+
|       RISC-V Live Tuner & Telemetry Dashboard (CustomTkinter)                 |
| [ReadVar] [Slider] [Enum] [ROI] [MemPlotter] [MemLoader] [BreakOnFunc/Line/..] |
+---------------------------------------+---------------------------------------+
                                        |
                      Local TCP Socket (Port 6666 / TCL IPC)
- Thread-safe Mutex Lock (self.jtag_lock)
- Atomic Halt -> Read/Write -> Resume (Telemetry, Batch Sync & Aligned Plots)
- Hardware Trigger -> Full RAM Snapshot & Optional JTAG Detach/Resume Handoff
                                        |
+---------------------------------------v---------------------------------------+
|                           OpenOCD Server Process                              |
|                    (Colorized PowerShell / Console Stream)                    |
+---------------------------------------+---------------------------------------+
                                        |
                         JTAG / SWD Hardware Interface
                         (Microchip FlashPro / FTDI / J-Link)
                                        |
+---------------------------------------v---------------------------------------+
|                       Target System (PolarFire FPGA)                          |
|  +----------------------+                 +--------------------------------+  |
|  |   Mi-V RISC-V Core   | <---Bus--->     | Uncached LSRAM / DDR RAM       |  |
|  | (Hardware Triggers)  |                 | Mapped via GNU .map/.lst       |  |
|  +----------------------+                 +--------------------------------+  |
+-------------------------------------------------------------------------------+
```

---

## 3. Firmware Requirements & Best Practices

To enable live parameter modification, telemetry acquisition, and function/variable breakpoints without unexpected optimization side effects, structure your C firmware around four core rules:

### 1. Always Declare Monitored & Tuned Variables as `volatile` (Compiler Barrier)
If a variable is not marked `volatile`, GCC's optimization passes (`-O1`, `-O2`, `-O3`, `-Os`) will cache the value inside CPU general-purpose registers (`s0`–`s11`, `a0`–`a7`) across loop iterations and omit physical memory loads or stores.
- **Control variables without `volatile`:** The CPU loads the variable once before entering `while (1)` and never reads RAM again—ignoring GUI slider or choice switcher updates.
- **Monitor variables without `volatile`:** The compiler keeps intermediate counters in registers or eliminates dead stores, leaving stale values in RAM.

```c
/* INCORRECT: Compiler may optimize out memory re-reads */
uint32_t motor_target_rpm = 1000;

/* CORRECT: Forces CPU to emit actual lw/sw instructions on every access */
volatile uint32_t motor_target_rpm = 1000;
```

### 2. Global Linkage for Variables & Arrays (Symbol Table Resolution)
The GUI resolves scalar variable and 1D array base addresses automatically by parsing the GNU Linker `.map` file.
- Variables and arrays must have **global linkage** (declared outside functions without the `static` keyword, or exposed via `-fdata-sections`) so their names and RAM addresses appear in the linker map (`.data`, `.bss`, `.rodata`, `.uncached_lsram`, etc.).
- Do not declare monitored variables as local variables inside a function; local variables live on the stack (`sp`) or in CPU registers and do not have fixed physical RAM addresses.

### 3. When Uncached Memory (LSRAM) Is Strictly Necessary (Hardware Cache Barrier)
On Microchip Mi-V cores, OpenOCD accesses memory when halted by injecting RISC-V load/store instructions (`lw`/`sw`) into the **Debug Program Buffer** and executing them **through the halted CPU's own Load/Store Unit (LSU)**. Because OpenOCD's memory accesses travel through the **exact same L1 Data Cache (D-Cache)** as your firmware:

- **CPU-Only Control Variables (Cached RAM Works):** Global `volatile` variables written by the GUI (`VarSlider`, `EnumSelectorWidget`, `RoiCropWidget`) and read exclusively by the CPU remain naturally coherent even in cached RAM. OpenOCD writes through the halted CPU's LSU directly into the D-Cache; when the CPU resumes, `volatile` forces a load instruction that hits the updated D-Cache line.
- **FPGA Fabric / DMA Monitor Variables (Uncached LSRAM Mandatory):** If a monitored variable or buffer (e.g., hardware counters, DMA transfer buffers, status words, or shared memory windows) is updated by **FPGA fabric logic (AXI4 master / DMA)** rather than the CPU, the CPU's D-Cache will hold stale lines. Placing those buffers in **uncached LSRAM** (typically mapped at `0x60000000` on PolarFire Mi-V designs) forces the CPU's LSU to bypass the D-Cache and read physical memory directly.
- **Deterministic Cache Footprint for Large Dumps:** Placing large arrays read by the **Memory Block Plotter** into uncached LSRAM prevents JTAG block dumps from evicting time-critical firmware data out of the D-Cache (cache thrashing).

```c
/* Place fabric-shared or large telemetry buffers in uncached LSRAM */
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

### 4. Making C Functions Visible in `Break on Func` (Global Linkage & `noinline`)
The **Break on Func** widget populates its scrollable function list by parsing code sections (`.text`, `.ram_code`, `.itim`) in the `.map` file. For a C function to appear cleanly in the list and have a valid hardware breakpoint entry address:

1. **Use Global Linkage (Avoid `static`):**
   In standard C, `static` functions have internal file-scope linkage and are not exported to the global symbol table in the `.map` file. *(Note: While `ocd_backend.py` also extracts `.text.<func_name>` subsections when `-ffunction-sections` is enabled in GCC, `static` functions are still subject to compiler name-mangling such as `my_func.constprop.0` or `my_func.isra.0`).*
2. **Prevent Compiler Inlining (`__attribute__((noinline))`):**
   Under `-O1`, `-O2`, `-O3`, or `-Os`, GCC automatically inlines small functions or functions called only once (`-finline-functions-called-once`) directly into the calling function. Once a function is inlined, it no longer has a standalone entry address in the binary and disappears from the `.map` file completely.
3. **Prevent Dead-Code Stripping (`__attribute__((used))`):**
   If you have diagnostic or fault-handler functions that are not yet called elsewhere, `--gc-sections` will strip them at link time unless marked `used`.

```c
/* Define a clean macro in a shared header */
#ifdef ENABLE_LIVE_TUNING
    /* Debug Build: Global linkage + never inlined -> guaranteed to appear in 'Break on Func' */
    #define DEBUG_FUNC __attribute__((noinline, used))
#else
    /* Release Build: Allow static linkage and full compiler inlining */
    #define DEBUG_FUNC static inline
#endif

/* Usage in your firmware: */
DEBUG_FUNC void PID_Compute_Step(void)
{
    /* Function body is guaranteed to have a discrete entry address in the .map file */
}
```

#### Bonus: Exporting Arbitrary C Lines to the `.map` File Without a `.lst` File
If you want to halt on a specific line inside a large function without loading a `.lst` disassembly file, you can drop a zero-overhead global assembly label onto any C line. Because the label is declared `.global` inside the `.text` section, it automatically appears in the **Break on Func** list:

```c
#define BP_TAG(name) __asm__ volatile (".global " #name "\n" #name ":\n")

void Motor_Control_Loop(void)
{
    Read_Current_Sensors();

    BP_TAG(bp_after_sensors);  /* Appears directly in 'Break on Func' scrollable list! */

    Update_PWM_Duty();
}
```

### 5. Isolate Instrumentation with Build-Controlled Preprocessor Guards
To keep production binaries completely free of debug overhead:
1. In SoftConsole, open **Project Properties ➔ C/C++ Build ➔ Settings ➔ GNU RISC-V Cross C Compiler ➔ Preprocessor**.
2. Add `ENABLE_LIVE_TUNING` to **Defined symbols (`-D`)** for your `Debug` configuration, and omit it from your `Release` configuration.

---

## 4. 2D Workspace, Grouped Toolbars & Widget Reference

### Grouped Capsule Toolbars & Hover Tooltips
The top header is organized into three compact rows of labeled capsules (each with zero-footprint hover tooltips):
- **Bar 1 (`OPENOCD`):** OpenOCD executable & `.cfg` selectors, **`Start / Stop OpenOCD`**, **`Detach Session`**, **`Resume Session`**, and **`Reset CPU`**.
- **Bar 2 (`SYMBOLS` | `LIVE SYNC` | `LAYOUT`):** Separates static symbol loading (**`Load .map`**, **`Load .lst`**) from live target synchronization (**`Sync from Target`**, **`Align Plots`**) and workspace layout tools (**`Arrange`**, **`Load`**, **`Save`**).
- **Bar 3 (`MONITOR` | `WRITE / TUNE` | `BREAKPOINTS`):** Groups widget spawners by target impact—passive read-only monitors (**`+ Read Var`**, **`+ Mem Plotter`**, **`+ Alive Light`**), active RAM writers (**`+ Slider`**, **`+ Enum`**, **`+ ROI`**, **`+ Mem Loader`**), and CPU-halting hardware triggers (**`+ Func`**, **`+ Line`**, **`+ Var`**).

### Free-Form Drag, Drop & Resize Workspace
Every widget on the dashboard is a movable, resizable 2D tile snapped to a `20 px` alignment grid:
- **First-Fit Gap Placement & Auto-Arrange (`Arrange`):** Newly spawned widgets automatically fill open 2D gaps on the workspace and scroll into view. Clicking **`Arrange`** packs scattered or overlapping tiles neatly onto the 2D grid while preserving their visual row/column order and custom sizes.
- **Move Tile (`⠿` Top-Left Handle) with Edge Auto-Scroll:** Drag the `⠿` icon (or widget border) to reposition tiles; dragging near the top or bottom edge of the workspace smoothly auto-scrolls the canvas.
- **Resize Tile (`◢` Bottom-Right Grip) & Portrait Reflow:** Drag the bottom-right corner to resize any widget horizontally or vertically. When a **`Read Var`** tile is resized into a **portrait aspect ratio (`height > width`)**, its controls automatically reflow into a compact vertical column and its live plot rotates into a vertical strip-chart.
- **Automatic Viewport Sliding Bars (`BaseWidget`):** Whenever a tile is resized narrower or shorter than its minimum content bounds, horizontal and/or vertical scrollbars appear automatically inside the tile along with mouse-wheel scrolling and a right-click **Delete Widget** fallback menu.
- **Save / Load Layout (`layout.json`):** Saves all active widgets, their configured symbols/parameters, and their exact `(x, y, width, height)` geometry coordinates.

### Toolbar Synchronization Controls

#### Sync Write Widgets (`Sync from Target`)
- **Explicit User-Triggered Pull:** Loading a `.json` layout initializes write-capable widgets to their saved or default values without automatically halting the CPU. Clicking **`Sync from Target`** reads live RAM values from the running target and updates all write-capable widgets (`VarSlider`, `EnumSelectorWidget`, and `RoiCropWidget`, excluding `MemFileLoader`) to match the firmware's current state.
- **Single-Halt Coherent Batch Read:** Deduplicates all active target addresses across write widgets and reads them in one microsecond `halt ➔ read all ➔ resume` transaction.
- **Silent UI Updates & Safeguards:** Updates sliders, segmented choice buttons, and 2D region coordinates silently without echoing writes back to RAM. Automatically expands `VarSlider` `[Min, Max]` bounds if firmware holds a value outside the current range, deselects `EnumSelectorWidget` buttons if firmware holds an unmatched value, and reconstructs `RoiCropWidget` bounds via a $4 \times 4$ linear solver.
- **Per-Widget Sync:** Right-clicking any individual write-capable widget provides a context-menu **`Sync from Target`** option to sync only that widget.

#### Synchronize Plots (`Align Plots`)
- **Master-Follower X-Axis Alignment:** When multiple `ReadMonitor` widgets have `Plot` and `Auto` enabled at different times, clicking **`Align Plots`** selects the longest-running plot as the reference master and aligns all newer active plots to it.
- **History Preservation (`NaN` Pre-Padding):** Pre-fills newer plots with `NaN` across the master's existing sample history so the master trace remains intact while newer traces start drawing at the exact current sample index, adopting the master's `Buffer` depth and `ms` poll interval.
- **Single-Halt Lockstep Polling:** Transfers all aligned plots to a unified batch polling loop that samples every aligned variable (including indexed 1D array elements) inside a single `halt ➔ read all ➔ resume` cycle so traces never drift apart.

---

### Live Telemetry & Control Widgets (`widgets_telemetry.py` & `widgets_roi.py`)

#### 1. Variable Read Monitor (`+ Read Var`)
- **Scalar & 1D Array Element Addressing:** Accepts global variable names (`status_flags`), raw hex addresses (`0x60000010`), or **1D array elements** using decimal or hex indices (`myarray[3]`, `myarray [3]`, `myarray[0x03]`). Element byte stride (`1`, `2`, or `4` bytes) is automatically derived from the selected **`Type`** (`uint8`/`int8`, `uint16`/`int16`, `uint32`/`int32`) using the base address from `.map`—no `.lst` file required. Helpful diagnostic tips are logged if `.map` is missing or if struct/pointer expressions (which require `.elf` DWARF type info) are entered.
- **Fixed-Point Scaling (`Frac Bits`):** Converts raw integer representations of fixed-point numbers ($Q$-format) into engineering units:
  $$\text{Displayed Value} = \frac{\text{Raw Integer}}{2^{\text{Frac Bits}}}$$
- **Bitfield Inspector (`Bitfields`):** Expands up to four configurable bit slices using `high:low` notation (e.g., `7:4`) or single bits (e.g., `2`), displaying both decimal and hex values.
- **Live Time-Series Plot (`Plot`) & Portrait Strip-Chart Mode:** Embedded matplotlib trace with adjustable sample buffer depth, rolling sample indices when used with **Align Plots**, and manual or auto value scaling. Resizing the widget taller than wide (`height > width`) automatically stacks all controls vertically and flips the plot axes so sample history advances along the vertical axis while signal amplitude scales along the horizontal axis (`Auto-X` / `X-Min` / `X-Max`).

#### 2. Variable Write Slider (`+ Slider`)
- Continuous parameter tuning for `uint8`, `uint16`, `uint32`, `int8`, `int16`, and `int32` targets.
- Debounced by `200 ms` to avoid saturating the JTAG scan chain while dragging.

#### 3. Discrete Choice / Enum Switcher (`+ Enum`)
- Switches a target variable between discrete states with a single click—no C `enum` definition required in firmware.
- Supports `uint8`, `uint16`, `uint32`, `int8`, `int16`, `int32`, and IEEE-754 `float`.
- Configure label-to-value pairs as `Label1:Val1, Label2:Val2` (e.g., `OFF:0, ON:1` or `10Hz:10.0, 50Hz:50.0, 100Hz:100.0`).

#### 4. Memory Block Plotter (`+ Mem Plotter`)
- Dumps contiguous blocks of `8-bit`, `16-bit`, or `32-bit` words (`mdb`, `mdh`, `mdw`) and renders them as a **Bar (Histogram)** or **Line (Waveform)** graph.

#### 5. Memory File Loader (`+ Mem Loader`)
- Batch-uploads `.hex`, `.dat`, or `.txt` datasets into target RAM in 30-word chunks (ideal for LUTs, FIR filter coefficients, or synthetic test vectors).

#### 6. Alive Light Indicator (`+ Alive Light`)
- High-visibility status indicator: **Green (`TRUE`)** when the variable is non-zero, **Gray (`FALSE`)** when zero, and **Red (`ERROR`)** on JTAG/symbol errors.

#### 7. 2D Rectangular Region Selector (`+ ROI` / `widgets_roi.py`)
- Defines a configurable virtual 2D coordinate frame (`Frame W` × `Frame H`, indexed `0 .. FW-1` and `0 .. FH-1`) with aspect-ratio-preserving rendering and exact manual vertex coordinate entry (`UL_X`, `UL_Y`, `LR_X`, `LR_Y`).
- Supports dragging inside the rectangle to pan, dragging corners (`UL`, `UR`, `LL`, `LR`) or edges (`N`, `S`, `E`, `W`) to resize, or dragging outside to draw a new rectangle.
- Exposes all four vertex coordinates and virtual frame bounds to up to four configurable output variables mapped to `.map` symbols or hex addresses:

| Token | Meaning | Rectangle Equivalence |
| :--- | :--- | :--- |
| **`UL_X`**, **`UL_Y`** | **Upper-Left** vertex $(X, Y)$ | $(X_{\min}, Y_{\min})$ |
| **`UR_X`**, **`UR_Y`** | **Upper-Right** vertex $(X, Y)$ | $(X_{\max}, Y_{\min})$ |
| **`LL_X`**, **`LL_Y`** | **Lower-Left** vertex $(X, Y)$ | $(X_{\min}, Y_{\max})$ |
| **`LR_X`**, **`LR_Y`** | **Lower-Right** vertex $(X, Y)$ | $(X_{\max}, Y_{\max})$ |
| **`FW`**, **`FH`** | Virtual **Frame Width** & **Height** | Useful for boundary-relative formulas (e.g. `FW - 1 - UR_X`) |

- Evaluates linear combinations and arithmetic expressions (`+`, `-`, `*`, `/`, `//`, parentheses, and constants) such as `UL_X`, `UL_Y`, `UR_X - UL_X + 1`, `LL_Y - UL_Y + 1`, or `(UR_X - UL_X + 1) // 4`, supporting `uint8`–`int32` and `float`.
- Coalesces drag updates (`100 ms` debounce plus guaranteed flush on mouse release) and writes all active output variables together inside a single `halt` ➔ batch write ➔ `resume` transaction when `Live Write` is enabled (or on `Write Now`).
- Supports **Sync from Target** via a $4 \times 4$ linear system solver to reconstruct rectangle bounds from live target register values.

---

### Hardware Breakpoint & Watchpoint Widgets (`widgets_breakpoints.py`)

All three breakpoint widgets use the RISC-V Debug Trigger Module (`hw` triggers) and share a unified **Split-Pane Freeze-Frame Architecture**:
- **Left Scrollable Pane:** Searchable, click-to-select list of target functions, source lines, or watch variables.
- **Right Scrollable Pane (Variables Snapshot on Hit):** When the breakpoint triggers, the GUI automatically **disables `Auto Poll` on all other widgets** (preventing accidental target resumption), queries `reg pc`, and batch-reads every RAM variable from the `.map` file.
- **Instant Format Switching:** Switch numerical formats (**`Hex`**, **`uint32`**, **`int32`**, **`uint16`**, **`int16`**, **`uint8`**, **`int8`**, **`float`**, **`bin`**) globally or per variable row without re-reading JTAG.
- **One-Click Resume (`Resume Code`):** Temporarily clears the hardware trigger, single-steps (`step`) past the instruction, re-arms the trigger (if **Keep Armed on Resume** is checked), and resumes execution.

| Widget | Trigger Command | Target Source |
| :--- | :--- | :--- |
| **`+ Func`** | `bp <addr> 2 hw` | Scroll & click any function parsed from `.map` (or enter a raw hex address). |
| **`+ Line`** | `bp <addr> 2 hw` | Scroll & click any `file.c:line` parsed from the optional `.lst` disassembly file (or enter a raw hex address). |
| **`+ Var`** | `wp <addr> <len> <r\|w\|a>` | Scroll & click any global variable from `.map` to halt on memory **Write (`w`)**, **Read (`r`)**, or **Access (`a`)**. |

---

## 5. OpenOCD Integration, Colorized Console & External JTAG Handoff

### Colorized Live Console
When clicking **Start OpenOCD**, `ocd_backend.py` launches OpenOCD with `-s <config_dir> -f <main_cfg>` and pipes `stderr`/`stdout` through a real-time color filter:
- **`Error:`** lines highlight in **Red**
- **`Warn :`** lines highlight in **Yellow**
- **`Info :`** lines highlight in **Cyan**
- Routine debug state lines print in **Gray**

### External JTAG Handoff (`Detach Session` / `Resume Session`)
On Microchip PolarFire FPGAs, OpenOCD and FPGA hardware debuggers (such as Synopsys Identify or SmartDebug) share the physical JTAG scan chain and cannot hold the USB FlashPro probe simultaneously. Because RISC-V Debug Mode (`dcsr` / `dpc`) resides inside the soft-core's Debug Module hardware, the CPU remains frozen at a hardware breakpoint even while OpenOCD is disconnected:

1. **Halt & Snapshot:** Arm a **`+ Func`**, **`+ Line`**, or **`+ Var`** trigger and wait for `HALTED @ PC=0x...` (or click **`Detach Session`** while running to optionally halt on the spot).
2. **`Detach Session`:** Records the halted architectural state (`PC`, `SP`, `RA`) and active hardware triggers, pauses all GUI polling, clears OpenOCD triggers cleanly (`rbp all; rwp all`), sends `shutdown` so OpenOCD releases the USB JTAG driver cleanly, and preserves your captured variable snapshot on screen.
3. **Inspect Hardware Fabric:** Open your external JTAG hardware debugger (e.g., Identify / SmartDebug) to inspect FPGA fabric signals while the RISC-V CPU sits frozen at that exact instruction. **Important:** Do **not** issue a CPU or system reset from the external JTAG tool, and close/disconnect the external tool when finished.
4. **`Resume Session`:** Relaunches (or reattaches to) OpenOCD, waits for JTAG target examination, verifies `[target current] curstate` and compares `PC`, `SP`, and `RA` against the pre-detach snapshot.
   - **Verified Intact:** Automatically re-registers your active hardware triggers in the new OpenOCD instance and re-enables **`Resume Code`** so you can single-step and continue firmware execution seamlessly.
   - **Altered State Protection:** If a reset or `PC`/`SP`/`RA` change occurred while detached, the dashboard alerts you immediately and leaves previous triggers disarmed so you never single-step from an unexpected state. *(If you forgot to close the external JTAG tool first, the detached snapshot stays preserved so you can free the USB probe and click **`Resume Session`** again).*

### Target Reset (`reset run`)
Clicking **Reset CPU** dispatches `rbp all; rwp all; reset run` over port 6666, clearing active hardware triggers and rebooting the processor cleanly.

---

## 6. Getting Started & Typical Workflow

### Prerequisites
1. **Python 3.8+** installed.
2. Install required dependencies:
   ```bash
   pip install customtkinter matplotlib
   ```
3. **OpenOCD Binary & Drivers:** Ensure OpenOCD is installed (bundled with SoftConsole or standalone) along with the **Microchip FlashPro Express** USB/JTAG drivers.

### Launching the Dashboard
```bash
python RiscVDebugger.py
```

1. Browse to `openocd.exe` and your target `.cfg` file, then click **Start OpenOCD**.
2. Click **Load .map** and select your compiled firmware's `.map` file.
3. *(Optional)* Click **Load .lst** and select your project's `.lst` disassembly file if you plan to use **Break on Line** (`+ Line`).
4. Add monitor, tuning, region selection, or breakpoint widgets from the grouped palette bar, resize or arrange them (`Arrange`), and click **Save** to persist your workspace (`layout.json`).
5. When loading a saved layout while a target is already running, click **Sync from Target** to pull live software values into write-capable widgets; when running multiple plots in `Auto` mode, click **Align Plots** to lock their sample axes and polling cycles together.
6. When halted at a breakpoint and needing fabric-level JTAG tools, click **Detach Session**, run your external JTAG analyzer without resetting the target, close it, and click **Resume Session**.

---

## 7. Failure Modes, Edge Cases & Limitations

1. **Hardware Watchdog Timers (WDT) & Free-Running Fabric:** Halting a core on a breakpoint (or holding it halted across a **Detach Session** handoff) freezes software loops while FPGA fabric logic, DMAs, and hardware timers continue clocking. Disable the hardware WDT during breakpoint debugging or service it via an independent fabric timer, and check your OpenOCD `.cfg` to ensure attaching does not automatically pulse a target reset.
2. **RISC-V Hardware Trigger Count:** Microchip `MIV_RV32` cores synthesize a fixed number of hardware trigger registers (`tdata1`/`tdata2`, typically 2 to 4). Avoid arming more simultaneous hardware breakpoints/watchpoints than your core supports.
3. **Zombie OpenOCD Processes:** Closing the GUI via the window close button (`X`) automatically terminates the OpenOCD process tree (`taskkill /F /T`). If Python is killed forcibly, run `taskkill /F /IM openocd.exe` before restarting.

---

## 8. Roadmap & Future Improvements

### 1. DWARF `.elf` Type Parser for Struct Fields & Pointer Dereferencing
While 1D array indexing (`myarray[3]`) is resolved directly from `.map` base addresses and the selected data width, `.map` and `.lst` files do not store C `struct` member byte offsets or pointer target types. Adding an optional `.elf` DWARF debug-info parser (via `pyelftools`) is planned to support arbitrary `my_struct.field` and `ptr->field` expressions natively.

### 2. Non-Halting Mode via System Bus Access (SBA)
In the **RISC-V External Debug Support Specification**, a Debug Module can access target memory either via **CPU-Mediated Program Buffer execution** or via a dedicated **System Bus Access (SBA)** master:

| Characteristic | CPU-Mediated Access (Current) | System Bus Access (SBA) |
| :--- | :--- | :--- |
| **Hardware Mechanism** | Injects `lw`/`sw` instructions executed by the halted RISC-V core's LSU. | Dedicated bus master inside the Debug Module connected directly to AXI4 / AHB / TileLink. |
| **Core Halt Required?** | **Yes** (`halt; wait_halt` ➔ `op` ➔ `resume`). | **No.** Reads and writes occur while the CPU runs at full speed. |
| **D-Cache Coherency** | **Coherent** with the CPU's L1 D-Cache (traverses the core's LSU). | **Non-coherent** (bypasses L1 D-Cache; sees physical RAM/bus only). |
| **Uncached Memory Rule** | Mandatory only for FPGA fabric / DMA-shared data. | **Strictly mandatory for all variables** (cached CPU writes are invisible to SBA). |
| **PolarFire Mi-V Support** | **Supported** (`MIV_RV32` / `MIV_ESS`). | **Not implemented** (omitted to conserve FPGA LUT/fabric resources). |

Adding an optional **"Non-Halting (SBA) Mode"** toggle is planned for third-party RISC-V cores that implement SBA and ARM Cortex-M targets using AHB-AP/AXI-AP.

### 3. Multi-Core Target Selector (PolarFire SoC MSS)
Adding a per-widget or global **Core Target Selector (`targets riscv.cpu0` – `riscv.cpu4`)** and multi-`.map` association to support Asymmetric Multiprocessing (AMP) and Symmetric Multiprocessing (SMP) clusters on the 5-core PolarFire SoC.

---

## 9. License & Attribution

This project is licensed under the **Apache License, Version 2.0**. You may freely use, modify, and distribute this software for personal, academic, or commercial purposes.

**Developed by Leonardo Di Carlo.** See the accompanying `NOTICE` file for copyright and attribution details.