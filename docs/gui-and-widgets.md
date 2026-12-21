[← Main README](../README.md) · **GUI & Widgets** · [OpenOCD & ELF Loading](openocd-and-elf-loading.md) · [Firmware Guidelines](firmware-guidelines.md) · [MCP AI Server](mcp-ai-server.md) · [Troubleshooting & Roadmap](troubleshooting-and-roadmap.md)

# GUI Dashboard, 2D Workspace & Widget Reference

This guide covers the interactive dashboard layout, symbol management (`.elf`, `.map`, `.lst`), C expression syntax, live autocomplete & safety color-coding, global refresh guards, and all 10 workspace widgets.

---

## 1. Grouped 3-Bar Capsule Toolbar, Session Persistence & Diagnostic Footer

Controls are organized into eight labeled capsules across three compact top bars—plus an optional diagnostic logger bar in the footer—with hover tooltips on every control:

1. **Bar 1 — `OPENOCD` (3 Compact Sub-Rows + 1 Collapsible `ELF64 BIN` Row):**
   - **Connection Row:** `openocd.exe` and `.cfg` selectors, **Start / Stop OpenOCD**, **Detach / Resume Session** (external JTAG handoff), **`⚙ .launch`** (Microchip SoftConsole `.launch` XML importer & Startup/Restart editor), **Target Mode Dropdown** (`Attach (Running)` / `Load .elf & Run (Soft)` / `Load .elf & Run (Reset)` / `Load .elf & Break @ main` / `Load .elf (Launch Config)`), and **Load**.
   - **`OCD ARGS` Sub-Row:** Pre-start **Extra Cmds** entry (for Tcl/CLI overrides applied *before* `-f <.cfg>`, such as `set DEVICE MPFS` on PolarFire SoC) + **`✕`** clear button, pre-start **JTAG Clock (`kHz`)** selector (`Default (.cfg)` or custom integer kHz applied *after* `-f <.cfg>` via `adapter_khz <khz>`), and the optional **`ELF64 (.bin)`** switch (`OFF` by default). Pre-start fields lock automatically while a managed OpenOCD instance is running.
   - **`TARGET HART` & `RESET` Sub-Row:**
     - *Left (`TARGET HART`):* Global target hart/core selector (`Auto (OCD Current)`, discovered target names such as `mpfs.hart0_e51`, or hart indices `0..4` / `hart0..hart4`), **`⟳ Probe`** live target discovery button, color-coded **Live Hart Status Badge** (showing active hart, running/halted state, total hart count, and a per-hart state table on hover), and `.cfg` / `MPFS` **`SMP` hint** indicator.
     - *Right (`RESET`):* Self-explaining 6-mode **Reset / Soft-Restart Dropdown** (`↻ Restart @ _start (All Harts)`, `↻ Restart @ _start (Active Hart)`, `⚙ Restart (Launch Config)`, `⚡ HW Reset: init`, `⚡ HW Reset: halt`, `⚡ HW Reset: run`), color-coded **`Execute`** button (amber for RAM-safe Soft-Restarts, red with a pre-reset safety confirmation dialog for Hardware Resets), and **`?`** interactive guide explaining SoftConsole (GDB) vs. Direct OpenOCD reset differences.
   - **`ELF64 BIN` Sub-Row *(Collapsible — visible only when `ELF64 (.bin)` is `ON`)*:** **`Objcopy / Bin`** path entry (accepts either a toolchain `bin/` directory like `C:\Microchip\SoftConsole-v2022.2-RISC-V-747\riscv-unknown-elf-gcc\bin` or a direct `*objcopy.exe` path), **`Auto`** discovery button, **`Browse`** button, and a live **`✔ <objcopy.exe>` / `⚠ Objcopy Missing`** resolution badge.
2. **Bar 2 — `SYMBOLS` | `LIVE SYNC` | `LAYOUT`:**
   - **`SYMBOLS`:** **Load .elf**, **Load .map**, **Load .lst**, and **`✕`** (clear symbols).
   - **`LIVE SYNC`:** **Read All**, **Auto** switch + **`ms`** period, **Sync Target**, and **Align Plots**.
   - **`LAYOUT`:** **Arrange**, **Load**, **Save**, and **Delete All**.
3. **Bar 3 — `MONITOR` | `WRITE / TUNE` | `BREAKPOINTS` | `CAPTURE`:** Groups all 10 widget spawners by hardware impact—passive readers (`+ Read Var`, `+ Mem Plotter`, `+ Alive Light`), active RAM writers (`+ Slider`, `+ Enum`, `+ ROI`, `+ Mem Loader`), and CPU-halting hardware triggers (`+ Func`, `+ Line`, `+ Var`)—plus right-aligned **`⏸ Pause` ↔ `▶ Resume`** and **`📥 Export`** (`*.mat` / `*.csv` / `*.json`) controls.
4. **Footer — Optional Diagnostic Logger (`Debug Log` | `Standard` / `Verbose TCL` | `Open Log`):** Right-aligned footer controls (`OFF` by default for zero polling overhead) to toggle timestamped session logging into `./logs/ocd_debug_*.log`, switch verbosity on the fly, and open the active `.log` file in your system editor.

### Automatic Last-Session Menu Persistence (`.gui_session.json`)
Your OpenOCD `Exe:`, `CFG:`, `Extra Cmds:`, `JTAG Clock:`, `Objcopy / Bin:` path, `Read All` interval (`ms`), selected `RESET` mode, and `⚙ .launch` profile settings are saved automatically to a git-ignored `.gui_session.json` file whenever modified, when OpenOCD starts, and on window close—and restored on the next launch (seeding `Browse` dialogs to your last-used directories). For hardware safety and target neutrality, `TARGET HART` always starts at **`Auto (OCD Current)`**, `Target Mode` always starts in passive **`Attach (Running)`**, and **`ELF64 (.bin)`** / **`Read All Auto`** always start **`OFF`**.

---

## 2. Free-Form 2D Tile Workspace & Layout Controls

Every widget is a movable, resizable 2D tile snapped to a `20 px` grid (`widgets/widgets_base.py`):
- **Move (`⠿`) & Resize (`◢`):** Drag the top-left `⠿` handle to position tiles side-by-side; drag the bottom-right `◢` grip to resize. Automatic viewport scrollbars appear whenever a tile is resized smaller than its natural content.
- **Portrait / Landscape Auto-Reflow (`ReadMonitor`):** Resizing a `Read Var` tile taller than wide automatically reflows controls vertically and rotates its time-series plot into a vertical strip chart (`Auto-X`, `X-Min`, `X-Max`).
- **Arrange (`Arrange`):** Packs scattered or overlapping tiles neatly into open 2D grid gaps while preserving visual row/column order and custom tile sizes.
- **Save / Load (`layout.json`):** Persists all widgets, data types, independent display formats, dynamic bitfields, and `(x, y, w, h)` geometry. *(If a `layout.json` is loaded before `.elf`/`.map`, saved symbol names stay intact in a red-locked state and unlock automatically the moment symbol files are loaded.)*
- **Clear Workspace (`Delete All`):** Prompts for confirmation, cancels all active polling/debounce timers and Matplotlib figures, destroys all tiles, and automatically runs `clear_all_ocd_triggers()` (`rbp all` plus per-address `rwp <addr>` watchpoint removal) on OpenOCD if any hardware triggers were armed so the target never halts on an orphaned trigger (with an option to resume the CPU if currently halted).

---

## 3. Managing `.elf`, `.map`, `.lst` & C Expressions

The **`SYMBOLS`** capsule (and `load_firmware_context` in MCP) supports three compiler artifacts—from a minimal `.map`-only setup up to full DWARF `.elf` inspection—and prevents stale-file mix-ups automatically:

| File Button | Role & What It Unlocks | Redundancy When `.elf` (with `-g`) Is Loaded |
| :--- | :--- | :--- |
| **`Load .elf`** *(Recommended)* | **All-in-One:** Extracts `.symtab` RAM variables/functions + ELF data section metadata, DWARF `.debug_line` C source lines (plus local `.c`/`.h` snippets), DWARF `.debug_info` struct/union/array/pointer layouts & `volatile`/`const` qualifiers, and `ELF32`/`ELF64` `PT_LOAD` layout metadata (`Base LMA`, `Entry PC`, flat `.bin` span) for target loading. | **Makes `.map` and `.lst` optional.** Status labels automatically display `(via .elf)` and `(lines via .elf)` in cyan, and unlocks 4-color `volatile`/cache advisories in widget autocomplete. |
| **`Load .map`** | **Classic Standalone Mode:** Parses GNU Linker `.map` files for global RAM variable addresses, 1D arrays (`arr[3]`), raw pointer dereferences (`*ptr`), and function entry points. | Redundant for symbol addresses once `.elf` is loaded (still supported standalone for stripped builds; symbols show in neutral gray as unverified for `volatile`). |
| **`Load .lst`** | **Optional Disassembly Text:** Parses `objdump -S` listing files for interleaved human-readable assembly mnemonics and `file.c:line` addresses. | Optional once `.elf` is loaded; adds exact `objdump` mnemonic text alongside live RV32/RV64 instruction decoding. |
| **`✕` (Clear)** | Clears all loaded symbol tables, re-validates all open widget entries, and snaps Target Mode back to safe `Attach (Running)`. | — |

- **Priority Merging & Build-Mismatch Guard:** When multiple files are loaded, symbols merge deterministically (**`.elf` > `.map` / `.lst`**). Both the GUI and MCP server cross-check file modification timestamps (`> 5 min` skew warning) and shared symbol addresses—warning or prompting immediately if two files belong to different firmware builds, and auto-reloading when `.elf` is recompiled on disk.

### Supported C Expression Syntax

| Expression Example | Supported Interfaces | Minimum Symbol File Required |
| :--- | :--- | :--- |
| `motor_speed` or `0x60000010` | All GUI widgets & MCP read/capture/write tools | `.map` or `.elf` (or none for raw `0x` hex) |
| `my_array[3]` or `my_array[0x03]` | All GUI widgets & MCP read/capture/write tools | `.map` (uses explicit `Type` stride) or `.elf` (uses DWARF stride) |
| `matrix[1][3]`, `cfg.pid.kp`, `sensors[2].val` | All GUI widgets & MCP read/capture/write tools | **`.elf`** compiled with `-g` (resolves static byte offsets & anonymous unions) |
| `*ptr`, `*(ptr + 2)` | GUI `Read Var` & MCP `read_target_values` / `capture_*` / `write_target_values` | `.map` or **`.elf`** (live two-stage RAM pointer dereference) |
| `ptr->field`, `ptr[2].gain`, `sys.p_cfg->limit` | GUI `Read Var` & MCP `read_target_values` / `capture_*` / `write_target_values` | **`.elf`** compiled with `-g` (live pointer chain with `NULL` & `ALIGN` guards) |

*Selecting a DWARF-backed symbol from autocomplete or pressing `<Return>` automatically selects its exact C primitive `Type` (`uint8`..`int64`, `Fmt="Float"` for 32-bit `float` and 64-bit `double`, array `Count` in `Mem Plotter`, and byte width `1`/`2`/`4`/`8` in `Break on Var`). Uninitialized (`0x00000000`) or misaligned pointers safely report `NULL` or `ALIGN`/`UNALIGNED` without faulting the Mi-V Debug Program Buffer.*

---

## 4. Live Symbol Autocomplete, Red-Border Lock & 4-Color Safety Advisor

Every target/variable entry across all 10 widgets attaches a **`SymbolAutocomplete`** controller (`gui/gui_autocomplete.py` & `core/symbol_safety.py`):

- **Floating Scrollable Dropdown & DWARF Member Completion:** Click an empty/locked entry, type any prefix/substring, or press **`↓`** to open a dark-mode `Toplevel` suggestion list that floats above compact resized tiles without clipping. Navigate with **`↑`/`↓`**, commit with **`Tab`/`Enter`** or mouse click, and dismiss with **`Esc`**. When an `.elf` with `-g` is loaded, selecting or typing `struct_var.` or `ptr->` automatically expands into that struct/union's member fields with byte offsets (`+0x14`), and array picks insert `[0]` with `0` pre-selected for quick index editing.
- **Raw `0x...` Hex Pass-Through & Red-Border Control Lock:**
  - **Raw `0x...` Hex Allowed:** Direct memory addresses (e.g., `0x60000010`) are always accepted for memory-mapped FPGA fabric or peripheral registers absent from `.symtab`.
  - **Strict Invalid-Input Lock (`#FF5252` Red):** Unknown names, typos, unprefixed decimal numbers, `.text` function names typed into RAM variable slots, or bare struct/array names in scalar widgets **turn both the entry border and outer widget tile border bright red (`#FF5252`)** and lock that widget's JTAG controls until resolved. *(On `RoiCropWidget`, unchecking an unused row's `On` checkbox cleanly bypasses that row without locking the tile.)*
- **Role-Aware 4-Color `volatile` & Cache-Safety Advisor:**
  Rather than treating `volatile` as a blanket requirement everywhere, `SymbolAutocomplete` tailors its non-blocking color legend and hover explanation to each widget's actual hardware access role:

| Color | Legend Tier | Role-Aware Meaning Across Widgets |
| :--- | :--- | :--- |
| **Green (`#69F0AE`)** | **Role-Safe** | • **Halted Breakpoint Watchlist (`+ var / struct.field`):** *All* DWARF-resolved RAM globals, `static` variables, and struct/array fields (CPU is halted—valid as-is without `volatile`).<br>• **Live Tuners / Monitors / `+ Var` Watchpoints:** Declared `volatile` in C (every access emits `lw`/`sw`).<br>• **Block Buffers (`Mem Plotter` / `Mem Loader`):** Placed in uncached/MMIO/FPGA memory (`.uncached`, `nocache`, `.dma`, `0x4000_0000..0x7FFF_FFFF`, `0xA000_0000+`). |
| **Amber (`#FFD740`)** | **Context Advisory** *(Never blocks)* | • **Live Tuners (`Slider` / `Enum` / `ROI`):** Non-`volatile` (a tight `-O2` loop may hoist into a register and ignore JTAG writes) or `const`/`.rodata`.<br>• **Live Monitors (`Read Var` / `Alive Light`):** Standard non-`volatile` C variable (works as-is across functions/ISRs; add `volatile` only if mutated inside a never-returning `-O2` loop).<br>• **`+ Var` Hardware Watchpoint:** Non-`volatile` (RISC-V watchpoints snoop CPU LSU `lw`/`sw` instructions—`-O2` inner-loop register caching won't trip until spilled to RAM; external DMA writes bypass CPU LSU).<br>• **Block Buffers:** Standard cached RAM/DDR (fine for CPU-only arrays; use uncached RAM + `(NOLOAD)` if shared with FPGA/DMA). |
| **Cyan (`#4DD0E1`)** | **Raw `0x` Hex** | Manual `0x...` hex address override (unverified against C symbol table). |
| **Gray (`#CFD8DC`)** | **`.map` (No DWARF) / Code** | Address resolved from a `.map` file or stripped `.elf` without DWARF `-g` qualifier info, or hardware execution breakpoint target (`Func` / `Line`). |

---

## 5. Global Batch Polling & Refresh-Time Safety Guard (`LIVE SYNC`)

### 1. One-Shot Batch Snapshot (`Read All`)
Collects every active, valid **`Read Var`**, **`Alive Light`**, and **`Mem Plotter`** widget on the workspace, deduplicates identical `(address, command, count)` reads, evaluates dynamic pointer chains, and updates all monitors in one coordinated JTAG transaction. *(Also runs automatically in halted-only mode whenever a breakpoint hits or steps.)*

### 2. Periodic Global Polling (`Read All + Auto`) & 4-Layer Refresh Guard
Toggling **`Auto`** next to **`Read All`** polls all workspace monitors inside a single unified timer loop:
- **Safe Defaults & Explicit Hardware Warning:** Defaults to **`OFF`** at **`1000 ms`** (`1 Hz`) with a hard **`250 ms` minimum floor** (`4 Hz` max). Displays a hardware usage-limitations confirmation dialog on first activation (and whenever `< 500 ms` is chosen), consolidates individual widget `Auto` or `Align Plots` timers to eliminate duplicate CPU halts, and prompts to skip heavy `Mem Plotter` dumps (`> 256` words) during continuous ticks.
- **4-Layer Refresh-Time Safety Guard:**
  1. **Micro-Halt Slicing (`<= 16` reads, `<= 128` words, `<= 450 ms` max halt):** Automatically releases the running CPU (`resume`) for a `3 ms` execution breather between slices so PWM/PID ISRs and software watchdogs continue servicing hardware.
  2. **Oversized Batch Confirmation (`> 1024` words):** Warns before executing huge manual block dumps on a running target.
  3. **Overrun & JTAG Duty-Cycle Auto-Throttling (`> 65%` bus load):** Tracks wall-clock lock + JTAG transfer times across a rolling 1-second window. If refresh duration exceeds budget for 3 consecutive ticks or cumulative JTAG occupancy exceeds `650 ms/s`, poll periods automatically scale upward (`1.5x`) with a `[Refresh Guard]` log notice.
  4. **3-Strike Failure Circuit Breaker:** Automatically pauses `Auto` polling after 3 consecutive JTAG communication errors.

### 3. Write Widget Pull (`Sync Target`) & Lockstep Tracing (`Align Plots`)
- **`Sync Target`:** Reads live target RAM once and silently updates valid `VarSlider`, `EnumSelectorWidget`, and `RoiCropWidget` controls to match current firmware state without echoing writes back to RAM.
- **`Align Plots`:** Locks multiple `Auto`-polling `Read Var` plots onto the longest-running master trace's X axis (`NaN` pre-padded) and samples them together in one halt cycle.

### 4. Global Acquisition Freeze & MATLAB / CSV / JSON Export (`CAPTURE` Capsule)
- **`⏸ Pause` ↔ `▶ Resume` (Non-Destructive Global Freeze):**
  - Freezes all active polling loops in place—including **`Read All + Auto`**, **`Align Plots`** lockstep groups, and individual **`Auto`** timers on `Read Var`, `Mem Plotter`, and `Alive Light`—and drops any late in-flight auto-poll JTAG workers so screen buffers stay 100% static and the target CPU runs with **zero JTAG micro-halts**.
  - Preserves your exact polling & trigger topology (`Auto` switches, `Align Plots` membership, and `ARMED` / `POST` / `CAPTURED` oscilloscope trigger windows). Clicking **`▶ Resume`** restores the active loops and resets per-plot wall-clock `Δt` baselines so the pause duration never skews `Δt≈...ms` or `Mark:` interpolation. *(Manual one-shot `Read Now` / `Dump & Plot` / `Read All` clicks remain available while paused without restarting periodic timers, and hitting a hardware breakpoint or clicking `Delete All` clears pause state automatically.)*
- **`📥 Export` (`core/telemetry_export.py`):**
  - Opens a Save-As dialog (`capture_YYYYMMDD_HHMMSS.mat`) supporting **MATLAB MAT-File (`*.mat`, default)**, **CSV Table (`*.csv`)**, and **Strict RFC-8259 JSON (`*.json`)**:
    - **MATLAB `.mat` (`S = load('capture.mat')`):** Uses `scipy.io.savemat` (compressed) with a zero-dependency pure-Python Level-5 `.mat` fallback so `.mat` export works in MATLAB and GNU Octave even without `scipy`. Exports `S.meta`, `S.plots.<var>` (`expr`, `x`, relative seconds `t_s`, `y`, trigger `trig_x` & interpolated `t0_s`, and `mark_x` / `mark_t_s` / `mark_labels`), `S.mem_blocks.<buf>` (`addrs` as `uint64`, native typed `values`, `values_double`, and bit-exact unsigned `uint8`..`uint64` `raw_words` without 53-bit float rounding), and `S.scalars.<var>` (including decoded `bitfields`).
    - **Example MATLAB Inspection:**
      ```matlab
      S = load('capture_20261221_143000.mat');
      ch = S.plots.motor_rpm;
      plot(ch.t_s - ch.t0_s, ch.y, 'LineWidth', 1.5); grid on;
      xlabel('Time relative to Trigger T=0 (s)'); ylabel(ch.expr);
      ```
    - **CSV (`T = readtable('capture.csv')`) & JSON (`jsondecode(fileread('capture.json'))`):** Header-first multi-column CSV (padded across varying buffer lengths) for Excel/pandas/MATLAB `readtable`, and RFC-8259 JSON (`NaN` -> `null`, plus exact `0x...` hex & decimal strings for 64-bit integers).

---

## 6. Complete Widget Reference (`widgets/`)

### Independent Hardware `Type` vs. Display `Fmt` (& 64-Bit Boundaries)
Across all three monitor widgets (**`+ Read Var`**, **`+ Mem Plotter`**, and **`+ Alive Light`**), **memory access type (`Type`)** and **visual display base (`Fmt`)** are completely independent:
- **`Type` (`uint8`, `uint16`, `uint32`, `uint64`, `int8`, `int16`, `int32`, `int64`):** Controls JTAG access width (`mdb` / `mdh` / `mdw` / paired `mdw <addr> 2`), array stride, two's-complement sign extension, and progress-bar bounds.
- **`Fmt` (`Dec`, `Hex`, `Bin`, `Oct`, `Float`):** Re-renders cached raw words and plot axes **instantly with zero JTAG traffic**—including zero-padded hex (`0x00FF` .. 64-bit `0x0000000000000000`), nibble-grouped binary, octal, and IEEE-754 16/32/64-bit (`half` / `float` / `double`) decoding.
- **64-Bit Hardware & Precision Boundaries:**
  - *RAM-Atomic vs. Live MMIO/DMA:* 64-bit reads/writes execute paired 32-bit `mdw <addr> 2` / `mww <addr> <lo>; mww <addr+4> <hi>` inside a **single CPU halt** (compatible with SoftConsole OpenOCD `0.10.0+dev` on both RV32 and RV64). They are **100% atomic with respect to halted CPU firmware**, **not** single-beat atomic for free-running 64-bit FPGA MMIO counters or active DMA descriptors.
  - *53-Bit Float Axis/Slider Guard:* Text readouts, hover values, `Bitfields` (`0..63`), `+ Enum`, and `+ Mem Loader` are 64-bit bit-exact, whereas Matplotlib plot axes quantize raw integers above $2^{53}$, and **`+ Slider` / `+ ROI` are intentionally restricted to 8/16/32-bit** so float slider rounding never corrupts the lower 11 bits of a 64-bit integer.

### Passive Monitors & Active Writers
1. **Variable Read Monitor (`+ Read Var` / `widgets/widgets_read_monitor.py` & `widgets/read_monitor_channels.py`):**
   - Supports loaded RAM symbols (`uint8`..`int64`, `float`, `double`), static DWARF struct/array expressions, runtime pointer chains (`*ptr`, `ptr->field`), and raw `0x` hex addresses.
   - **Multi-Channel Oscilloscope Mode (`+ Ch`, `1 .. 4` Coherent Channels):**
     - Starts as a compact 1-channel monitor; click **`+ Ch`** to add up to **4 channels** (`CH1` Cyan `#00A8FF`, `CH2` Amber `#FFB74D`, `CH3` Green `#69F0AE`, `CH4` Coral `#FF80AB`) sampled together inside **one single deduplicated JTAG micro-halt**.
     - **Clutter-Free Pill Switcher (Option A):** Colored channel pills (`[● CH1 ...] [● CH2 ...] [+ Ch] [− Ch]`)—or clicking any row in the numerical column—switch which channel the single top `Name | Type | Fmt | Frac` bar (and `Bitfields` pane) is configuring, while all active channels remain visible simultaneously in a **stacked color-coded numerical column** (`● CHk  var_name  type·fmt  VALUE`).
   - **Fixed-Point Scaling (`Frac`):** Converts raw integers ($Q$-format) in `Dec` mode into engineering units ($\text{Displayed Value} = \text{Raw Integer} / 2^{\text{Frac Bits}}$) independently per channel.
   - **Dynamic Bitfield Inspector (`Bitfields`, `1 .. Data Width`):** Configurable **`Num Bitfields`** (scoped to the currently selected channel `CH1..CH4`, with per-channel state preserved across channel switches) scaling up to `8`, `16`, `32`, or `64` rows with one-click **`Fill 0..N-1`** and independent **`BF Fmt`** (`Dec+Hex`, `Dec`, `Hex`, `Bin`).
   - **Live Overlapping Time-Series Plot, `Y: Shared | Norm` Toggle & Oscilloscope Trigger (`Plot` / `core/read_trigger.py`):**
     - Overlays all active channels on the chart in matching `CH1..CH4` colors with a compact color-coded legend, configurable buffer depth, `Auto-Y` (or portrait `Auto-X`) scaling, and manual axis bounds.
     - **`Y: Shared | Norm` Scaling Toggle:** **`Shared`** plots all channels on a common engineering-unit axis, while **`Norm`** normalizes each channel independently to `0..100%` of its buffered `[min..max]` span (displaying real `[min..max]` engineering ranges in the legend) so signals with vastly different magnitudes (e.g., `0..1` logic flag vs. `0..3000` RPM) can be compared edge-for-edge.
     - **Oscilloscope Trigger Modes (`Trig: Free | Single | Normal`):**
       - **`Free`:** Continuous scrolling strip-chart.
       - **`Single`:** Streams into a rolling pre-trigger window (`Pre: 0% / 25% / 50% / 75%`), marks **`▼ T=0`** (gold dashed line) when the trigger condition fires, captures the remaining post-trigger samples across **all channels in the tile**, freezes the waveforms, and stops `Auto` polling automatically.
       - **`Normal`:** Holds the last completed triggered frame frozen on screen while staging the next pre/post capture in the background, swapping the display atomically each time a new event completes.
       - **Slopes & Conditions:** `Rising ↗`, `Falling ↘`, `Either ⇅` (true edge crossings requiring a baseline sample), `Above (>)`, `Below (<)`, `Equal (==)` (with dotted cyan threshold line on chart in `Shared` mode), `Change (≠)`, `Bit Set (&)`, and `Bit Rise (&↗)`, plus 1-click **`Arm` / `Force` / `Re-Arm`**.
       - **Internal (`CH1..CH4`) & External Trigger Source (`Src:` in `Single` / `Normal`):** Leave empty/`Self` to trigger on `CH1`, select **`CH2`..`CH4`** from **`▾ Tiles`** (zero extra JTAG reads), or type/autocomplete any external C symbol / `struct.field` / `0xAddr` to sample coherently inside the **same single JTAG halt** and trigger on `Src`.
       - **Free-Plot Trigger Overlay Markers (`Mark:` in `Free`):** Select another triggered `Read Var` or Breakpoint widget (or `★ All Active Triggers`) from the scrollable **`Mark:`** popup to stamp wall-clock interpolated magenta vertical event markers (`▼ label`) onto a free-running strip chart with **zero extra JTAG reads** (`Clear Marks` wipes old markers without clearing the trace).
       - **Multi-Channel Cross-Triggering (`Align Plots`):** Aligning 2+ `Read Var` plots and arming a trigger on one channel links all aligned `Free` channels (`⛓ Linked`) to capture and freeze the exact same `[Pre + T=0 + Post]` sample window together.
       - **SW Trigger Limitations:** Evaluates host-polled JTAG samples (`~50–1000+ ms/sample`, shown live as `Δt≈...ms` in the trigger badge) with USB/OS scheduling jitter; pulses shorter than `~2×` the poll period can be missed (sub-Nyquist).
2. **Memory Block Plotter (`+ Mem Plotter` / `widgets/widgets_telemetry.py`):**
   - Dumps contiguous arrays (`uint8`..`int64`, `float`, `double`) with automatic `128`-word micro-halt slicing when running, rendering **Bar (Histogram)** or **Line (Waveform)** plots with auto-filled DWARF `Type`/`Count`, independent **`Fmt`**, and mouse-hover value inspection (`[index | +0xOffset] = formatted_value`).
3. **Alive Light Indicator (`+ Alive Light` / `widgets/widgets_telemetry.py`):**
   - Displays **Green (`TRUE (<val>)`)** when non-zero, **Gray (`FALSE (<val>)`)** when zero, and **Red** on JTAG/locked errors (`uint8`..`int64`).
4. **Variable Write Slider (`+ Slider` / `widgets/widgets_writers.py`):**
   - Continuous parameter tuning (`uint8`..`int32` — intentionally capped at 32-bit to avoid 53-bit float slider rounding on 64-bit ints) debounced by `200 ms` while dragging, with range clamping and red-border locking on invalid targets.
5. **Discrete Choice / Enum Switcher (`+ Enum` / `widgets/widgets_writers.py`):**
   - Single-click state switcher supporting `uint8`..`int64`, IEEE-754 `float`, and 64-bit `double` via `Label1:Val1, Label2:Val2` pairs (e.g., `IDLE:0, CLOSED_LOOP:1, MASK64:0x0123456789ABCDEF`).
6. **2D Rectangular Region Selector (`+ ROI` / `widgets/widgets_roi.py`):**
   - Interactive 2D virtual frame (`Frame W` × `Frame H`) with mouse pan/corner/edge resize, manual vertex entries (`UL_X..LR_Y`), linear formula evaluation mapped to up to 4 RAM outputs in one batch write (`uint8`..`int32`), and $4 \times 4$ inverse **`Sync Target`** reconstruction.
7. **Memory File Loader (`+ Mem Loader` / `widgets/widgets_writers.py`):**
   - Batch-uploads 8/16/32/64-bit Intel HEX (`.hex`) or raw `.dat`/`.txt` hex word sequences (supporting `0x` prefixes and `//`, `#`, `/*...*/` comments) into target RAM or FPGA BRAM.

### Hardware Breakpoint, Stepping & Execution Inspector Widgets (`widgets/widgets_breakpoints.py`)
All three breakpoint widgets (`+ Func`, `+ Line`, `+ Var`) use native RISC-V Debug Triggers (`hw`) and share a unified **Execution Inspector & Split-Pane Snapshot** UI:

| Widget | Trigger Command | Target Source |
| :--- | :--- | :--- |
| **`+ Func`** | `bp <addr> 2 hw` | Autocomplete or scroll & click any function from `.elf` or `.map` (or enter a `0x` hex address). |
| **`+ Line`** | `bp <addr> 2 hw` | Autocomplete or scroll & click any `file.c:line` from `.elf` DWARF `.debug_line` or `.lst` (or enter a `0x` hex address). |
| **`+ Var`** | `wp <addr> <len> <r\|w\|a>` | Autocomplete or scroll & click any variable (`1`/`2`/`4`/`8` bytes; `8`-byte auto-selected on RV64 and capped at `4`-byte on RV32 triggers) to halt on **Write (`w`)**, **Read (`r`)**, or **Access (`a`)**. |

- **Optional Conditional Breakpoints (`If:` Row — Shared Across `+ Func`, `+ Line`, & `+ Var`):**
  - **Zero-`eval()` C / Python Expression Compiler (`core/bp_condition.py`):** Supports `==`, `!=`, `<`, `<=`, `>`, `>=`, `&&`/`and`, `||`/`or`, `!`/`not`, bitwise `&`, `|`, `^`, `<<`, `>>`, `+`, `-`, `*`, `/`, `%`, DWARF-typed variables (`r_gain > 50000`, `cfg.kp < 0.5`, `arr[2] != 0`, `ptr != 0 && ptr->val > 10`), symbol addresses (`$a0 == &ch0_cfg`), raw memory dereferences (`*0x20002084 == 1`, `mem8/16/32/64(addr)`), type/sign casts (`int8..64`, `uint8..64`, `float32/64`, `abs`), RISC-V CPU registers (`$a0..$a7`, `$t0..$t6`, `$s0..$s11`, `$x0..$x31`, `$sp`, `$ra`, `$pc`), and 1-based hit counter **`$hits`** (e.g. `$hits >= 10` or `$hits % 25 == 0`).
  - **Live Validation & Atomic Auto-Resume:** Validates syntax and symbols as you type (locking `Arm Breakpoint` in red if a symbol or register is misspelled). When armed, false hits evaluate, step past the trigger, re-arm, and resume inside a single atomic `jtag_lock` window—incrementing a live **`Skipped: N`** counter without interrupting active `Auto Poll` plots. On **`+ Var`** watchpoints, the single triggering store/load instruction is stepped before evaluating the condition so RAM reflects the newly written value.
  - **Real-Time JTAG Limitation:** Because RISC-V hardware triggers match addresses in silicon, software-evaluated conditions briefly halt the CPU over JTAG (~15–40 ms per false hit). Ideal for moderate-rate paths (<25 hits/s, state transitions, shared drivers, rare faults); avoid arming conditions inside multi-kHz tight loops/ISRs (an amber `⚠ >4 hits/s` advisor warns automatically if false-hit rate is high).
- **3-Row Visual Execution & Next-Step Inspector (`exec_card`):**
  - **State Badge & Step Confirmation Header:** Live status pills (`● ARMED — WAITING`, `● STOPPED AT BREAKPOINT [<active_hart>]`, `⏳ STEP OVER...`, `✔ STEP #N CONFIRMED`, `✔ ENTERED <func>`, `✔ RETURNED`, `↻ SAME C LINE`) with exact transition telemetry.
  - **`STOPPED ▶` Row:** Shows halted `PC`, enclosing `[function+0xOffset]`, `file.c:line`, C source snippet, and RISC-V instruction mnemonic. On **`+ Var`** watchpoints, immediately pinpoints the function and C statement that accessed the variable.
  - **`NEXT ⏭` Preview Row:** Predicts the upcoming execution path *before* stepping—showing post-call return (`Step Over`) vs. callee entry (`Step Into`), conditional branch targets, or `reg ra` return destinations.
- **`Step Over` & `Step Into` Engine (RV32 & RV64 Aware):**
  - Steps across complete multi-instruction C statements when `.elf` (DWARF) or `.lst` line tables are loaded, or single `16`/`32`-bit RISC-V instructions otherwise.
  - **`Step Over`** executes `call` / `jal` / `jalr` subroutines at full CPU speed using a temporary hardware trigger at `PC + insn_len` (with a `3.0 s` safety timeout halt if a callee blocks).
- **Lightweight Selective Watchlist & 1-Click Whole-Context Snapshot:**
  - **Virtualized Zero-Lag Lists:** Both the left target selector (`+ Func` / `+ Line` / `+ Var`) and the right snapshot watchlist use virtualized dark lists so firmware images with 1,000+ globals and 2,000+ source lines open and filter instantaneously.
  - **Selective `☑` Watchlist (Fast Hit & Step):** By default, only checked (`☑`) variables are read on Breakpoint Hit and `Step Over` / `Step Into` (`+ Var` automatically checks its watched target variable). Click `+ Tiles` to import variables from your active dashboard widgets, or type/autocomplete any `struct.field`, `arr[idx]`, or `0x` hex address in `+ var / struct.field / arr[i]`. Checking a variable while already halted reads its live value immediately to establish a diff baseline.
  - **1-Click Whole Context (`☑ All Globals`, `☑ Filter (K)`, `⚡ Read All`):** Click `☑ All Globals` (or `☑ Filter (K)` when filtering) to select all scalar RAM globals, or click `⚡ Read All` while halted for a one-shot full-context dump without adding hundreds of variables to subsequent steps.
  - **Hardware-Safe RAM Block Coalescing:** Nearby 32/64-bit globals are coalesced into bounded `mdw <base> <count>` bursts (`<= 64` words). Gaps (`<= 32` bytes) are bridged **only** within the same ELF `.data`/`.bss` RAM section (never across `.map`-only gaps or MMIO/peripheral sections), and raw `struct`/`array` aggregate blobs are skipped during bulk `All Globals` selection unless checked individually.
- **Multi-Core / Hart Switch Awareness & Changed-Variable Highlighting:**
  - Switching **`TARGET HART`** while halted re-reads the newly selected halted hart's `PC`, C line, preview, and watched variable snapshot (or parks step controls if switching to a running AMP core). Changed variables highlight in gold (`#FFD740` with `Δ` marker), and watchlist selections/formats persist in saved layout `.json` files.
