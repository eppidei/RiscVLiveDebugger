[← Main README](../README.md) · [GUI & Widgets](gui-and-widgets.md) · **OpenOCD & ELF Loading** · [Firmware Guidelines](firmware-guidelines.md) · [MCP AI Server](mcp-ai-server.md) · [Troubleshooting & Roadmap](troubleshooting-and-roadmap.md)

# OpenOCD Setup, Multi-Hart, ELF32/ELF64 Loading & JTAG Handoff

This guide covers passive attachment vs. GDB-free RAM `.elf` loading (`ELF32` and `ELF64`), pre-start OpenOCD CLI/clock overrides, multi-hart selection on PolarFire SoC, external JTAG handoff (`Detach / Resume Session`), and when classical GDB or vendor tools are still required.

---

## 1. Attach Mode vs. Target `.elf` Load Modes

- **Passive Attach Remains the Default (`Attach (Running)`):** Starting the GUI, clicking **Start OpenOCD**, or loading an `.elf` file in the **`SYMBOLS`** bar **never** writes code or resets the target automatically. All `"Load .elf ..."` options in the dropdown and the **`Load`** button remain greyed out until a valid executable `.elf` is loaded.
- **Explicit Target `.elf` Download:** Once an executable `.elf` is loaded, switch the dropdown from `Attach (Running)` to one of three load strategies and click **`Load`** (mid-session) or **`Start OpenOCD`** (cold start). If the `.elf` file on disk was recompiled, clicking **`Load`** automatically refreshes all symbols, DWARF lines, and segment layouts before downloading.

| Target Mode | OpenOCD Sequence | When to Use |
| :--- | :--- | :--- |
| **`Attach (Running)`** *(Default)* | Passive `curstate` check only (no `halt`, no `reset`, no `load_image`). | Attaching to an already-running board (booted from eNVM/flash/HSS or previously loaded) with zero disruption. |
| **`Load .elf & Run (Soft)`** | `halt; wait_halt` ➔ clear `bp`/`wp` triggers ➔ checked `load_image` (`.elf` or flat `.bin @ Base LMA`) ➔ verify entry halfword (`mdh`) ➔ `reg pc <e_entry>` ➔ `resume`. | Reloading LIM, LSRAM, or pre-initialized DDR firmware **without** pulsing hardware reset (`ndmreset`/`SRST`) on PolarFire FPGA fabric peripherals. |
| **`Load .elf & Run (Reset)`** | `reset init` (fallback `reset halt` / `halt`) ➔ clear triggers ➔ checked `load_image` ➔ verify entry ➔ `reg pc <e_entry>` ➔ `resume`. | Cold-starting targets whose `.cfg` uses `reset-init` hooks to initialize clocks/controllers, or forcing a clean CPU/peripheral reset before loading. |
| **`Load .elf & Break @ main`** | `halt` ➔ clear triggers ➔ checked `load_image` ➔ `reg pc <e_entry>` ➔ hw `bp` at `main()` ➔ `resume` through `_start` (`crt0`). | Catching execution right at the start of `main()` after C startup code finishes initializing `sp`, `gp`, `.data`, and `.bss`, ready to **Step Over / Step Into**. |

---

## 2. Optional 64-Bit ELF (`ELF64` / `RV64`) Target Loading & Limitations

### Why SoftConsole Can Load `ELF64` While OpenOCD `load_image` Rejects Them
On 64-bit RISC-V targets such as **Microchip PolarFire SoC (`RV64GC` / `LP64`)**, SoftConsole launches `riscv64-unknown-elf-gdb` over TCP `port 3333`, where GDB parses `ELF64` headers on the host PC and pushes raw segments over RSP. By contrast, the OpenOCD build bundled with SoftConsole (`0.10.0+dev`) contains a 32-bit-only ELF header check inside `load_image`, rejecting 64-bit `.elf` containers with:
```text
invalid ELF file, only 32bits files are supported
```

### How the Optional `ELF64 (.bin)` Flat-Binary Loader Works
To load `RV64` (`ELF64`) RAM builds (such as PolarFire SoC LIM builds at `0x08000000`) without launching GDB or SoftConsole:
1. **Explicit Opt-In (`OFF` by Default):** Toggle **`ELF64 (.bin)`** `ON` at the right end of **`OPENOCD ➔ OCD ARGS`** and review the limitations confirmation prompt.
2. **Automatic SoftConsole `objcopy` Discovery + Manual Override:** Turning **`ELF64 (.bin)`** `ON` reveals the **`ELF64 BIN`** row, which searches for RISC-V GNU `objcopy` (`riscv64-unknown-elf-objcopy.exe`, `riscv-unknown-elf-objcopy.exe`, `riscv-none-elf-objcopy.exe`, `riscv-none-embed-objcopy.exe`) in your custom path/folder, sibling folders next to `openocd.exe`, standard Microchip SoftConsole installations (`C:\Microchip\SoftConsole*`), and system `PATH`.
3. **Exact `Base LMA` Anchoring, Checked Download & Live 4-Stage GUI Log:**
   - Loading an `ELF64` in **`SYMBOLS`** immediately logs `[ELF64 Info]` with `Entry PC`, `Base LMA..End LMA`, loadable `PT_LOAD` count, payload size, and flat `.bin` span.
   - Clicking **`Load`** streams `[ELF64 Load 1/4]` through `[4/4]`: converts the `ELF64` to a temporary flat `.bin` via `objcopy -O binary`, halts the selected hart and clears active triggers, runs `load_image {<tmp.bin>} 0x<Base_LMA> bin` inside a JimTcl `catch`/`capture` wrapper anchored at the **lowest non-empty `PT_LOAD` physical address (`Base LMA`)**, verifies the 16-bit instruction halfword at `Entry PC` (`mdh`), sets `reg pc <Entry PC>`, and removes the temporary `.bin`.

### Six Constraints of `ELF64 (.bin)` Flat-Binary Loading
1. **Contiguous Loadable RAM Layout & `32 MB` Span Cap (`(NOLOAD)` Mandatory):**
   `objcopy -O binary` emits bytes continuously from `min(p_paddr)` (`Base LMA`) to `max(p_paddr + p_filesz)`, zero-padding gaps between loadable sections. The loader enforces a **32 MB maximum flat-binary span guard** (`MAX_FLAT_BIN_SPAN_BYTES`) and blocks sparse multi-region `ELF64` layouts—mark uncached scratch/fabric sections (such as `0x60000000`) as **`(NOLOAD)`** in your linker script.
2. **`.bss` (`NOBITS`) Relies on `_start` Startup Zeroing:**
   `objcopy -O binary` omits `NOBITS` sections (`p_filesz == 0`). Zero-initialized C globals rely on your firmware's `_start` (`crt0`) routine to clear `.bss` at runtime (which runs automatically in `Soft`, `Reset`, and `Break @ main`).
3. **PolarFire SoC Multi-Hart Boot Target Selection (`Auto` Defaults to `u54_4`, Not `e51`):**
   On PolarFire SoC (`set DEVICE MPFS`), OpenOCD's default `Auto` target is **`mpfs.hart4_u54_4`**, whereas bare-metal firmware typically boots `_start` on **`mpfs.hart0_e51`**. **Always select your boot hart (typically `mpfs.hart0_e51`) in `TARGET HART` before clicking `Load`**.
4. **No `RV64` ➔ `RV32` Code Conversion (`XLEN` Must Match Target Core):**
   The bytes written into RAM remain 64-bit `RV64` machine instructions and must execute on an `XLEN=64` core (`E51` / `U54`). 32-bit `MIV_RV32` soft-cores must be compiled as `ELF32` (which loads natively without `ELF64 (.bin)`).
5. **Writable Volatile RAM & PolarFire SoC LIM Allocation:**
   Ensure your PolarFire SoC MSS/HSS L2 cache configuration allocates enough LIM ways at `0x08000000` to cover the binary; locked L2 cache ways or unclocked RAM are caught immediately by the post-load `mdh` readback check.
6. **Passive `Attach (Running)` & Headless MCP Need No `objcopy`:**
   `core/elf_dwarf.py` parses `ELF64` symbol tables and DWARF v2–v5 sections natively in pure Python.

---

## 3. OpenOCD CLI Overrides, Diagnostic Logger, Multi-Hart & External JTAG Handoff

### Colorized Live Console, Pre-Start CLI Overrides & JTAG Clock Control
- **Start OpenOCD:** Spawns OpenOCD directly and streams output to a pure-Python ANSI console viewer (`[Launch]` in DarkGray, `Error` in Red, `Warn` in Yellow, `Info` in Cyan):
  ```bash
  openocd -s <search_dirs> [extra_pre_cfg_args] -f <main_cfg> [-c "adapter_khz <khz>"]
  ```
- **Pre-Start `Extra Cmds` (`OCD ARGS` Sub-Row):** Injects Tcl variable overrides or OpenOCD CLI flags **before** `-f <main_cfg>` (e.g., `set DEVICE MPFS` or `set DEVICE MPFS; set ACTEL_FLASHPRO_PORT FP6` for `board/microsemi-riscv.cfg`).
- **Pre-Start `JTAG Clock` Override (`kHz`):** Appends `-c "adapter_khz <khz>"` **after** `-f <main_cfg>`—compatible with Microchip SoftConsole OpenOCD (`0.10.0+dev`) and upstream OpenOCD 0.10/0.11—to override hardcoded `.cfg` speeds on long cables or GPIO headers.
- **Reset CPU & Watchpoint-Aware Trigger Cleanup:** `clear_all_ocd_triggers()` issues `rbp all`, queries active watchpoints via `wp`, removes each watchpoint address individually (`rwp <addr>`), and resets armed breakpoint tiles in the GUI.

### Optional Diagnostic File Logger (`core/ocd_logger.py`)
- **Zero-Overhead Default (`OFF`):** Toggle **`Debug Log`** in the bottom-right footer to record timestamped diagnostics to `./logs/ocd_debug_<YYYYMMDD_HHMMSS>.log` and open via **`Open Log`**.
- **`Standard` vs. `Verbose TCL`:** `Standard` records launch `argv`/`cwd`, OpenOCD stdout/stderr, ELF load plans, control TCL commands, and errors (coalescing routine background polls); `Verbose TCL` logs every raw TX/RX packet on `port 6666`.

### Global Target Hart / Core Selector (`TARGET HART` Sub-Row)
- **Live Target Discovery (`⟳ Probe` & Auto-Discovery on Connect):** Queries `target names`, `target current`, and `targets` to populate all harts (e.g., `mpfs.hart0_e51`..`mpfs.hart4_u54_4`, `riscv.cpu0`) and displays a color-coded status pill with a full per-hart hover table.
- **Graceful Fallback Protection:** If a requested hart/index is absent on connected hardware (e.g., `hart3` on a single-core `MIV_RV32`), the backend falls back cleanly to `Auto` with an amber `⚠ FALLBACK` badge rather than failing reads/writes.
- **SMP vs. AMP Visibility:** Passively inspects `.cfg` and `Extra Cmds` (`target smp` / `set DEVICE MPFS`) to display multi-core all-stop breakpoint hints.

### External JTAG Handoff (`Detach Session` / `Resume Session`)
To share a single USB JTAG cable (e.g., FlashPro6) with FPGA logic analyzers (**Synopsys Identify** or **Microchip SmartDebug**):
1. Halt at a hardware breakpoint (or leave running) and click **`Detach Session`**.
2. The GUI snapshots the active hart, `PC`/`SP`/`RA`, and armed triggers, clears OpenOCD triggers cleanly, and closes OpenOCD to release the USB JTAG handle—while the RISC-V hart **remains frozen in Debug Mode (`dcsr`) in hardware**.
3. Inspect FPGA signals in Identify/SmartDebug (avoid issuing a board/core reset), close the external tool's JTAG connection, and click **`Resume Session`**.
4. The GUI restarts OpenOCD (re-applying `Extra Cmds` and `JTAG Clock`), re-selects the snapshotted hart, verifies `PC`/`SP`/`RA` match pre-detach state, and restores armed triggers and stepping controls.

---

## 4. Typical Step-by-Step Workflows

### Workflow A: Passive Live Attach to an Already-Running Board (Default)
1. Leave Target Mode in **`Attach (Running)`** and select `openocd.exe` and `.cfg` (saved automatically for future sessions).
2. *(Optional — PolarFire SoC / Long Cables)* Enter `set DEVICE MPFS` in **`Extra Cmds`**, optionally set **`JTAG Clock`** (e.g., `2000` kHz), and select **`TARGET HART`** (`mpfs.hart0_e51` or `Auto`).
3. Click **Start OpenOCD** (or **`⟳ Probe`** if attaching to an external OpenOCD instance).
4. Click **Load .elf** (recommended; supports `ELF32` and `ELF64`) *or* **Load .map** (+ optional **Load .lst**).
5. Spawn monitors, writers, or breakpoints; click **`Sync Target`** when restoring a saved `layout.json`; use **`Read All`** (or **`Read All + Auto`** at `1000 ms`) for coordinated telemetry.

### Workflow B: GDB-Free `.elf` (`ELF32` or `ELF64`) Target RAM Download
1. Click **Load .elf** in **`SYMBOLS`** and select your compiled `.elf`.
2. **For 64-Bit `ELF64` Builds Only:** Toggle **`ELF64 (.bin)`** `ON`, verify the green **`✔ *objcopy.exe`** badge in **`ELF64 BIN`**, and select your boot hart (e.g., **`mpfs.hart0_e51`**) in **`TARGET HART`**.
3. Choose **`Load .elf & Run (Soft)`**, **`Load .elf & Run (Reset)`**, or **`Load .elf & Break @ main`**, then click **Start OpenOCD** or **Load**.
4. After recompiling C code, simply click **Load** again—symbols, DWARF lines, and target RAM refresh automatically.

---

## 5. When Classical GDB or Vendor Tools Are Still Required

This tool does **not** replace `riscv64-unknown-elf-gdb` / SoftConsole or **Libero / FlashPro** for:
1. **Non-Volatile Flash, eNVM, QSPI & FPGA Bitstream Programming** (`.stp` / `.job` / persistent boot flash).
2. **Sparse Multi-Region `ELF64` Downloads (`> 32 MB` span)** or complex pre-load `.gdbinit` DDR training / PLL bring-up scripts.
3. **Stack-Frame Locals (`sp`/`fp`), Register-Allocated Variables, & Call-Stack Backtraces (`bt`)** (this engine targets global/`static` RAM variables and heap/struct chains reachable via global pointers).
4. **Unlimited Software Breakpoints (`ebreak`), Complex Host-Evaluated Hit Conditions, & RTOS Task-Aware Thread Switching**.
5. **Deep Trap Post-Mortem (`mcause`/`mepc`/`mtval`), Arbitrary Interactive CSR Editing, Target Function Calls (`call fn()`), & JTAG Semihosting**.
