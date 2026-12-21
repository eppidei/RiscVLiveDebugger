# RISC-V Live Memory Tuner, Telemetry & Hardware Breakpoint Dashboard

**Lightweight live parameter tuning, real-time telemetry plotting, hardware breakpoints, and AI-ready MCP verification directly over OpenOCD.**

Designed to complement standard IDE and GDB workflows with a fast, low-overhead live instrument bench—developed and tested on **Microchip PolarFire SoC (`E51` + `4× U54` `RV64`)** and **Mi-V (`RV32`) FPGA soft-cores**, and communicating directly with **OpenOCD's lightweight TCL socket (`port 6666`)** so the same workflow can extend across RISC-V, ARM Cortex-M, and other OpenOCD-supported targets.

---

## Why This Tool Exists

Bringing up real-time embedded systems (motor control, PWM power stages, closed-loop PIDs, FPGA DMA pipelines) often benefits from live visibility and interactive tuning alongside traditional source-level debugging:

| Real-Time Debugging Goal | How RISC-V Live Debugger Helps |
| :--- | :--- |
| **Observe & tune running firmware with minimal CPU disruption.** | **Micro-Halt Bursts & 4-Layer Refresh Guard:** Slices live reads/writes into bounded JTAG windows (`<= 450 ms` cap, `<= 65%` bus-load auto-throttle) with an **Attach-First** safety model that never resets a running board unexpectedly. |
| **Keep long-running telemetry & tuning sessions lightweight.** | **Direct OpenOCD TCL (`port 6666`):** Stateless, mutex-serialized socket transactions directly over OpenOCD, with 1-click global `Pause / Resume` and MATLAB `.mat` / `.csv` / `.json` export. |
| **Visualize waveforms, fixed-point ($Q$-format) values, & register bitfields.** | **2D Modular Instrument Workspace:** Resizable multi-channel strip-chart monitors (`1–4` traces), $Q$-format scalers, dynamic `1–64` bitfield decoders, array histograms, sliders, enum switchers, and 2D ROI mappers. |
| **Inspect structs or load quick RAM test builds standalone.** | **Pure-Python ELF32/ELF64 & DWARF v2–v5 Engine:** Resolves `cfg.pid.kp`, `matrix[1][3]`, and `ptr->field`, drives live role-aware autocomplete, imports SoftConsole `.launch` profiles, and downloads `ELF32` / `ELF64` RAM builds directly over OpenOCD. |
| **Share a single USB JTAG cable with FPGA logic analyzers.** | **1-Click External JTAG Handoff (`Detach / Resume`):** Releases the USB JTAG handle for **Synopsys Identify** or **Microchip SmartDebug** while keeping the CPU frozen in hardware Debug Mode, then reconnects and verifies `PC`/`SP`/`RA`. |
| **Connect AI coding assistants to live hardware verification.** | **Headless MCP Server (`stdio`):** Gives Antigravity, VS Code Copilot, Claude, and Cursor 11 hardware-safe tools (plus private local extensions) to read live RAM, grade step-response/FFT waveforms against specs, and tune allowlisted parameters with instant rollback. |

---

## What You Can Do at a Glance

- **Observe Live Firmware State (`MONITOR`):**
  - **`+ Read Var` (1 to 4 Coherent Channels):** Live scalar, struct, array, or pointer (`ptr->field`) readout with **`+ Ch`** oscilloscope pills (`CH1` Cyan, `CH2` Amber, `CH3` Green, `CH4` Coral—sampled coherently inside **one single JTAG halt**, rendered in a stacked color-coded numerical column and/or overlapping multi-color traces with **`Y: Shared | Norm`** `0..100%` scaling), independent hardware `Type` (`uint8`..`int64`) vs. instant zero-JTAG `Fmt` switching (`Dec`, `Hex`, `Bin`, `Oct`, IEEE-754 `Float` / 64-bit `double`), fixed-point $Q$-format scaling, per-channel 1–64 bitfields, landscape/portrait reflow, and **software-polled oscilloscope triggering** (`Free` / `Single` / `Normal`, internal **`CH1..CH4`** or coherent **External `Src:`** variable, scrolling **`Mark:`** trigger-event overlays, `0–75%` pre-trigger buffer, `▼ T=0` marker, and **`Align Plots`** cross-triggering).
  - **`+ Mem Plotter` & `+ Alive Light`:** Micro-halt-sliced RAM array histograms/waveforms with hover inspection, plus instant boolean heartbeat lamps.
  - **1-Click Freeze & MATLAB Export (`CAPTURE`):** Temporarily pause all active plot & memory `Auto` loops in place (`⏸ Pause` ↔ `▶ Resume` with zero JTAG micro-halts while preserving `Align Plots` and `Single`/`Normal` trigger state), and export coherent waveforms (`x`, `t_s`, `y`, `t0_s`, `Mark:` overlays), 64-bit bit-exact RAM dumps, and scalar/bitfield snapshots directly to **MATLAB `.mat`**, **`.csv`**, or **`.json`**.
- **Tune Parameters on the Fly (`WRITE / TUNE`):**
  - **`+ Slider` & `+ Enum`:** Debounced numeric sliders and 1-click mode switchers (`IDLE:0, CLOSED_LOOP:1`), synchronized anytime from live RAM via **`Sync Target`**.
  - **`+ ROI` & `+ Mem Loader`:** Interactive 2D region-of-interest drag box with linear formula mapping to 4 RAM registers (plus $4 \times 4$ inverse sync), and batch `.hex`/`.dat`/`.txt` LUT/BRAM uploader.
- **Catch Faults at Full Clock Speed (`BREAKPOINTS`):**
  - **`+ Func`, `+ Line`, `+ Var`:** Native RISC-V hardware execution triggers (`bp ... hw`) and data watchpoints (`wp ... r|w|a`) with optional **Conditional Breakpoints (`If:`)** (evaluating C/Python comparisons over DWARF `struct.field`/`arr[i]`/`ptr->field`, RISC-V registers `$a0..$a7`, raw `*0xADDR`, and `$hits` with atomic false-hit auto-resume), a live **`STOPPED ▶` / `NEXT ⏭`** execution predictor, C-statement **`Step Over` / `Step Into`**, and a lightweight **Selective `☑` Watchlist** (`+ Tiles`, `+ struct.field / arr[i]`, 1-click **`☑ All Globals`** / **`⚡ Read All`** with RAM-section-bounded block coalescing, and `Δ` gold change highlighting).
- **Role-Aware Compiler & Cache Advisor:**
  - Floating **Symbol Autocomplete** adapts its DWARF/section advisories to each widget's hardware role—treating normal C globals/structs as **Green** as-is inside halted breakpoint watchlists, while gently highlighting **Amber** only where `-O2` loop register-hoisting (live JTAG tuners / LSU watchpoints) or CPU D-Cache shadowing (FPGA/DMA buffers) could matter—and locks invalid inputs in red (`#FF5252`) before any JTAG access occurs.
- **Import SoftConsole `.launch` Configs & Persist Sessions Automatically:**
  - Click **`⚙ .launch`** to directly import Microchip SoftConsole `.launch` XML files (auto-filling `.cfg`, `set DEVICE MPFS`, `.elf`, `thread apply all set $pc=_start`, and entry breakpoints like `e51` / `main`), choose between **All-Harts RAM Soft-Restart (`_start`)** vs. **Hardware Reset (`init` / `halt` / `run`)** with built-in GDB-vs-OpenOCD reset safety warnings, and save OpenOCD settings & 2D widget layouts automatically across sessions.

---

## Quick Start (60 Seconds)

### 1. Install & Launch the GUI
Requires **Python 3.8+** and **OpenOCD** (bundled with Microchip SoftConsole or standalone xPack RISC-V OpenOCD):

```bash
pip install -r requirements.txt
python RiscVDebugger.py
```

### 2. Your First Live Session
1. **Configure OpenOCD (`OPENOCD` bar):** Browse once to `openocd.exe` and your board `.cfg` (automatically remembered next time). *For PolarFire SoC (`microsemi-riscv.cfg`), enter `set DEVICE MPFS` in `Extra Cmds` and select your target hart (e.g., `mpfs.hart0_e51`).*
2. **Connect:** Click **Start OpenOCD** (starts safely in passive `Attach (Running)` mode—never resets or overwrites a running board).
3. **Load Symbols (`SYMBOLS` bar):** Click **Load .elf** *(recommended all-in-one for `ELF32` & `ELF64` compiled with `-g`; standalone `.map` and `.lst` are also supported)*.
4. **Instrument:** Spawn **`+ Read Var`**, **`+ Slider`**, or **`+ Var` (Watchpoint)**, click the symbol box (or press **`↓`**) to pick from color-coded firmware variables, and click **`Read All`** (or toggle **`Auto`** at `1000 ms`).

*(Want to import a SoftConsole `.launch` XML directly or download a compiled `.elf` to target RAM without GDB? Click **`⚙ .launch`** or switch Target Mode from `Attach (Running)` to `Load .elf & Run` / `Load .elf (Launch Config)`—see [OpenOCD & ELF Loading](docs/openocd-and-elf-loading.md).)*

### 3. Debug Existing Firmware As-Is — Add `volatile` / Uncached RAM Only for Contention
You do **not** need to modify your C code for **standard debugging**: halted breakpoint watchlists, C stepping, and `+ Read Var` monitoring of normal globals, `static` state, `struct.field`, `arr[i]`, and `ptr->field` updated across functions or ISRs work **out-of-the-box** on standard `.elf` (`-g`) builds.

Use `volatile` or uncached RAM **only** where asynchronous contention exists (see [C Firmware & Linker Guidelines](docs/firmware-guidelines.md)):
- **Live JTAG Tuning inside tight `-O2` loops (`+ Slider` / `+ Enum` / `+ ROI`):** Mark the tuned variable `volatile` so GCC re-reads RAM instead of keeping it hoisted in a CPU register (`s0`).
- **FPGA Fabric / DMA Shared Buffers (`+ Mem Plotter` / `+ Mem Loader`):** Place buffers written directly by FPGA AXI masters or DMA in uncached RAM marked `(NOLOAD)` in your `.ld` script (`volatile` alone does not bypass CPU L1 D-Cache):

```c
volatile uint32_t motor_target_rpm = 1000;                                  /* Live-tuned inside tight -O2 loop */
__attribute__((section(".uncached_lsram"))) uint32_t dma_hist[64];          /* FPGA/DMA buffer -> (NOLOAD) in .ld */
```

### 4. Headless MCP Server for AI Assistants (Zero Extra Dependencies)
Run the built-in self-test or connect `mcp_server.py` to your AI IDE (Antigravity, VS Code, Claude, Cursor):

```bash
python mcp_server.py --self-test
python mcp_server.py --self-test --config mcp_server_config.json --profile polarfire_soc_hart0
```

---

## Documentation & Deep-Dive Guides

Explore the focused guides in [`docs/`](docs/) whenever you need deeper hardware, widget, or AI configuration details:

| Guide | What You'll Find Inside |
| :--- | :--- |
| **[GUI Dashboard & Widget Reference](docs/gui-and-widgets.md)** | 3-bar toolbar, 2D tile controls, `.elf`/`.map`/`.lst` C expression syntax, 4-color autocomplete advisor, 4-layer Refresh Guard, and all 10 widgets in detail. |
| **[OpenOCD, Multi-Hart & ELF32/64 Loading](docs/openocd-and-elf-loading.md)** | Passive attach vs. RAM `.elf` loading, optional `ELF64 (.bin)` `objcopy` loader, PolarFire SoC multi-hart setup, `Detach / Resume` JTAG handoff, and when GDB is still needed. |
| **[C Firmware & Linker Best Practices](docs/firmware-guidelines.md)** | Standard as-is `.elf` debugging vs. live tuning / DMA contention, when `volatile` is (and isn't) needed, uncached LSRAM + `(NOLOAD)`, and `noinline` / `BP_TAG` helpers. |
| **[Headless MCP Server & AI Verification](docs/mcp-ai-server.md)** | All 11 core MCP tools, private user `@api.tool` extensions (`mcp_extensions/`), hardware write-policy safety gates, `mcp_server_config.json` profiles, and IDE client configs. |
| **[Architecture, Troubleshooting & Roadmap](docs/troubleshooting-and-roadmap.md)** | Package architecture (`core/`, `gui/`, `widgets/`, `mcp_stack/`), PolarFire/OpenOCD edge cases & failure modes, and future SBA / 64-bit roadmap. |

---

## Repository Structure

```text
RiscVLiveDebugger/
├── RiscVDebugger.py          # GUI dashboard entry point (`python RiscVDebugger.py`)
├── mcp_server.py             # Headless MCP server entry point (`python mcp_server.py`)
├── core/                     # Headless OpenOCD TCL client, logger, ELF/DWARF engine, safety & DSP math
├── gui/                      # CustomTkinter main window, toolbar/session mixins & symbol autocomplete
├── widgets/                  # Movable 2D tiles: monitors, writers, 2D ROI & hardware breakpoints
├── mcp_stack/                # 4-layer Model Context Protocol server, user extensions, waveform store & write policy
├── examples/                 # Starter template for private/project-specific user MCP tool extensions
├── docs/                     # Focused user & hardware reference guides
├── mcp_server_config.json    # Multi-board MCP profile template & inline supervisor write_policy
└── requirements.txt          # customtkinter, matplotlib (optional: mcp SDK)
```

---

## Branches & Validation Notes

New features and ongoing improvements are developed on the `development` branch, while `main` tracks a more stable baseline reflecting the offline and hardware tests carried out so far (primarily on PolarFire SoC `RV64` and Mi-V `RV32` platforms). Although the OpenOCD TCL layer is target-agnostic by design, behavior has not been exhaustively validated across every target architecture, debug probe, or OpenOCD build.

---

## License & Attribution

Licensed under the **Apache License, Version 2.0**. See [LICENSE](LICENSE) and [NOTICE](NOTICE) for details.  
**Developed by Leonardo Di Carlo.**
