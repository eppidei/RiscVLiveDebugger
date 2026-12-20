[← Main README](../README.md) · [GUI & Widgets](gui-and-widgets.md) · [OpenOCD & ELF Loading](openocd-and-elf-loading.md) · [Firmware Guidelines](firmware-guidelines.md) · **MCP AI Server** · [Troubleshooting & Roadmap](troubleshooting-and-roadmap.md)

# Headless MCP Server & AI-Assisted Verification

The headless MCP stack ([mcp_server.py](../mcp_server.py) + `mcp_stack/` + `core/waveform_analysis.py`) exposes the debugger's ELF/DWARF parser, C expression planner, global hart sync engine, and OpenOCD TCL telemetry interface over the **Model Context Protocol (`stdio` transport)**. This allows AI coding assistants (**Antigravity**, **VS Code GitHub Copilot Agent**, **Claude Desktop**, **Claude Code**, **Cursor**) to correlate C firmware against system specs, inspect live or halted target state across multi-hart SoCs, capture and grade waveforms mathematically, and optionally tune bounded supervisor parameters.

---

## 1. Architecture & Hardware Safety Boundaries

- **Modular Zero-GUI Stack (`mcp_stack/`):** Runs directly over `core/` (`elf_dwarf.py`, `ocd_backend.py`, `waveform_analysis.py`) without importing `tkinter`, `customtkinter`, or `matplotlib`:
  - **`mcp_stack/mcp_support.py`:** DWARF `.debug_info` `volatile`/`const` qualifier scanner, C expression type resolver, scalar/$Q$-format/bitfield codecs, and the startup-locked `WritePolicy` validator.
  - **`mcp_stack/mcp_context.py` (`DebuggerContextBase`):** Symbol/source correlation, OpenOCD pre-start CLI/JTAG speed validation (`openocd_launch_config`), live Global Hart Indicator & fallback synchronization, and Group A tools (`#1`–`#4`).
  - **`mcp_stack/mcp_core.py` (`HeadlessDebuggerCore`):** Thread-safe live JTAG status & micro-halt sliced reads, server-side `capture_id` waveform store, and atomic supervisor writes with in-halt readback verification & rollback (`#5`–`#11`).
  - **`mcp_stack/mcp_server.py` (launched via root `mcp_server.py`):** CLI & JSON configuration loader (`mcp_server_config.json`), 11-tool schema registry, and dual `stdio` transport (official Python `mcp` / `fastmcp` SDK if installed, or zero-dependency Python `stdlib` JSON-RPC 2.0 `stdio` fallback).
- **Human Keeps Control of Breakpoints & Stepping:** Setting hardware triggers, stepping instructions, and resuming execution remain strictly under human control. When you halt at a GUI breakpoint and ask the AI for help, `get_target_status` and `read_target_values` inspect `PC`, `RA`, `SP`, C source windows, and RAM variables **in place without ever resuming the halted core**.
- **Micro-Halt Slicing & Server-Side Waveform Store (`capture_id`):** Running non-SBA targets use micro-halt slicing (`<= 16` scalar reads or `<= 128` block words per `<= 450 ms` halt with a `3 ms` breather) and `<= 65%` JTAG duty-cycle auto-throttling. Raw waveform arrays (up to `16,384` samples) stay server-side under a `capture_id` (with optional `.csv` export), returning summary stats + a 32-point extrema-preserving preview while `analyze_waveform` runs deterministic step-response and radix-2 FFT math.
- **Fail-Closed Startup Write Gate (AI Cannot Self-Unlock):** Target RAM writes default to **disabled** (`writes_enabled=False`) and can only be unlocked at server launch via `--allow-writes`, an external `--policy` JSON, or an inline `write_policy` block inside `mcp_server_config.json` (and can always be forced off via `--read-only`). Even when disabled, `write_target_values(..., dry_run=True)` previews exact OpenOCD `mwb`/`mwh`/`mww` commands safely.
- **Opt-In Headless OpenOCD Auto-Start (`--auto-start-openocd`):** Defaults to **attach-only** (`auto_start_openocd=False`) so a running GUI/SoftConsole session stays in full control of the USB JTAG cable. When opted in at startup (`--auto-start-openocd` or `"auto_start_openocd": true`), `mcp_server.py` probes `ocd_host:ocd_port` first (reusing any running OpenOCD without taking ownership), otherwise spawns headless OpenOCD passively (auto-resolving SoftConsole's `openocd` if needed) and shuts down **only** the instance it spawned on exit.
- **Private / Project-Specific User Tool Extensions (`mcp_extensions/` & `--extension`):** Keep the public server generic while adding project-specific MCP tools locally. Drop `*.py` scripts into git-ignored `<repo>/mcp_extensions/` or list per-board scripts in `"extensions": [...]` inside `mcp_server_config.json` (see [`examples/mcp_extension_template.py`](../examples/mcp_extension_template.py)). Custom `@api.tool` functions infer JSON Schemas from Python type hints and inherit `jtag_lock` + `WritePolicy` safety automatically.

---

## 2. Summary of the 11 MCP Tools

| # | Tool Name | Group | Mode | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| **1** | `load_firmware_context` | A. Context & Code | Setup | Load `.elf` / `.map` / `.lst` / `.cfg` or import a Microchip SoftConsole `launch_path` (`*.launch`), set `source_roots`, `ocd_host:port`, global `target_hart`, `extra_ocd_cmds` (`set DEVICE MPFS`), & `jtag_speed_khz`. (Auto-reloads on `.elf` recompile.) |
| **2** | `get_riscv_config` | A. Context & Code | Read-Only | Inspect `.cfg` & live OpenOCD targets/harts, `hart_indicator`, SMP/MPFS hints, `cfg` vs. `override` vs. `live` JTAG clock speed, launch preview, and SBA vs. Program Buffer hints. |
| **3** | `query_symbols_and_types` | A. Context & Code | Read-Only | Search variables, functions, and DWARF structs/unions; resolve C expressions (`cfg.pid.kp`, `ptr->val`, `arr[3]`); audit `volatile` qualifiers & uncached LSRAM sections. |
| **4** | `inspect_source_context` | A. Context & Code | Read-Only | Read a C source window around a `function_name`, `file.c:line`, or hex `pc_addr` and separate `referenced_global_symbols` from local identifiers. |
| **5** | `get_target_status` | B. Live Status & Read | Read-Only | Check OpenOCD connection, `hart_indicator`, `curstate`, active triggers, halted `PC`/`RA`/`SP`/C window (`advisory_only`), and optionally evaluate 1..16 read-only C/register boolean expressions (`evaluate_conditions`, e.g. `"r_gain > 50000 && $a0 == 1"`). |
| **6** | `read_target_values` | B. Live Status & Read | Read-Only | Coherently read `1..32` C expressions (optional per-call `target_hart`) with DWARF auto-typing (`uint8`..`int64`, `float`, `double`), $Q$-format `frac_bits`, 16-digit `raw_hex` + `value_str` for 64-bit ints, and named `bitfields`. |
| **7** | `capture_memory_buffer` | C. Waveforms & Math | Read-Only | Burst-dump contiguous RAM arrays or circular DMA/ISR ring buffers (`uint8`..`int64`, `float`, `double`, unwrapped via `ring_head_expr`) into a `capture_id` + optional `.csv`. |
| **8** | `capture_time_series` | C. Waveforms & Math | Read-Only | Sample `1..8` C expressions in lockstep over time (`interval_ms >= 50`, JTAG duty-cycle guarded, optional bounded-timeout software oscilloscope `trigger` with `0%–75%` pre-trigger ring, external `source_expr`, `timeout_s <= 25s`, and `on_timeout: "abort" \| "force"`) into a `capture_id` + optional `.csv`. |
| **9** | `analyze_waveform` | C. Waveforms & Math | Read-Only | Run deterministic post-analysis on `capture_id`: stats, rail clipping/spikes, step response (`overshoot_pct`, `rise_time_10_90_s`, `settling_time_s`, `steady_state_error`, `damping_regime`), Hann-windowed FFT oscillation, and `expected_spec` pass/fail grading. |
| **10** | `write_target_values` | D. Supervisor Write | Policy-Gated | Atomic `1..16` item write (`uint8`..`int64`, `float`, `double`; accepts decimal/`0x`-hex strings for 64-bit ints `> 2^53`) with `dry_run`, `.text`/`.rodata` protection, clamps, in-halt readback verification, and baseline logging. |
| **11** | `rollback_target_writes` | D. Supervisor Write | Policy-Gated | Restore modified RAM addresses atomically (optional `target_hart`) to their pre-session initial baseline (`all_to_initial`) or undo the `last_transaction`. |

---

## 3. Configuration Precedence & `mcp_server_config.json`

`mcp_server.py` resolves startup settings across a **4-tier precedence chain**:
1. **CLI Flags** *(Highest priority — e.g. `--profile` or `--read-only`)*
2. **Environment Variables** (`RISCV_MCP_*`)
3. **JSON Server Configuration File** (`--config <path>`, `RISCV_MCP_CONFIG`, or auto-discovered `mcp_server_config.json` in CWD or project root)
4. **Built-In Safe Defaults** (`127.0.0.1:6666`, `target_hart="auto"`, `auto_start_openocd=False`, `writes_enabled=False`)

### Multi-Board Profile Template (`mcp_server_config.json`)

```json
{
  "_comment": "MCP Server startup config for RISC-V Live Debugger",
  "ocd_host": "127.0.0.1",
  "ocd_port": 6666,
  "ocd_exe": "openocd",
  "auto_start_openocd": false,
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

### CLI Flags & Config Keys Reference

| CLI Flag | JSON Config Key | Environment Variable | Description |
| :--- | :--- | :--- | :--- |
| `--config <path>` | — | `RISCV_MCP_CONFIG` | Path to server JSON config (auto-discovers `mcp_server_config.json` in CWD or project root if omitted). |
| `--profile <name>` | `active_profile` | `RISCV_MCP_PROFILE` | Selects a named board/hart preset from `"profiles"`. |
| `--no-config` | — | — | Ignores any auto-discovered `mcp_server_config.json` or policy file. |
| `--ocd-host` / `--ocd-port` | `ocd_host` / `ocd_port` | `RISCV_MCP_OCD_HOST` / `_PORT` | OpenOCD TCL socket endpoint (default `127.0.0.1:6666`). |
| `--target-hart <spec>` | `target_hart` | `RISCV_MCP_TARGET_HART` | Global target hart/core (`"auto"`, `"mpfs.hart0_e51"`, `"0"`, `"hart1"`). |
| `--ocd-exe` / `--ocd-cfg` | `ocd_exe` / `ocd_cfg` | `RISCV_MCP_OCD_EXE` / `_CFG` | Optional OpenOCD binary and target `.cfg` script paths. |
| `--extra-ocd-cmds <str>` | `extra_ocd_cmds` | `RISCV_MCP_EXTRA_OCD_CMDS` | Pre-CFG OpenOCD Tcl/CLI args (e.g., `"set DEVICE MPFS"`). |
| `--jtag-speed-khz <val>` | `jtag_speed_khz` | `RISCV_MCP_JTAG_SPEED_KHZ` | Pre-start JTAG clock override in kHz (`adapter_khz`) or `"Default (.cfg)"`. |
| `--auto-start-openocd` / `--no-auto-start-openocd` | `auto_start_openocd` | `RISCV_MCP_AUTO_START_OPENOCD` | Opt-in headless OpenOCD launcher (default `false`): reuses an already-running OpenOCD if `port 6666` is open, otherwise spawns OpenOCD passively and shuts it down cleanly on server exit. |
| `--launch <path>` | `launch` / `launch_path` | `RISCV_MCP_LAUNCH` | Optional Microchip SoftConsole / Eclipse Embedded CDT `*.launch` file to auto-import `.elf`, `.cfg`, `extra_ocd_cmds` (`set DEVICE MPFS`), and JTAG speed. |
| `--elf` / `--map` / `--lst` | `elf` / `map` / `lst` | `RISCV_MCP_ELF` / `_MAP` / `_LST` | Optional initial firmware symbol/debug files. |
| `--source-root <dir>` | `source_roots` | `RISCV_MCP_SOURCE_ROOTS` | C/H source root directories (repeatable on CLI; list in JSON). |
| `--extension <path>` / `--no-extensions` | `extensions` / `disable_extensions` | `RISCV_MCP_EXTENSIONS` / `RISCV_MCP_NO_EXTENSIONS` | Load local/private user MCP tool `.py` files or folders (also auto-discovers git-ignored `<repo>/mcp_extensions/*.py`). Additive across root + active `profile`. |
| `--allow-writes` | `allow_writes` | `RISCV_MCP_ALLOW_WRITES` | Unlocks supervisor RAM writes at startup (subject to allowlist/clamps). |
| `--read-only` | `read_only` | `RISCV_MCP_READ_ONLY` | Forces `writes_enabled=False` even if config JSON or policy enables writes. |
| `--policy <path>` | `policy` / `write_policy` | `RISCV_MCP_WRITE_POLICY` | External write-policy JSON path (overrides inline `write_policy`). |

---

## 4. Connecting AI Clients & Hybrid Debugging Workflow

### 1. CLI Smoke Test
```bash
python mcp_server.py --self-test
python mcp_server.py --self-test --config mcp_server_config.json --profile polarfire_soc_hart0
```

### 2. VS Code (`.vscode/mcp.json`)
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

### 3. Claude Desktop / Cursor / Antigravity MCP Config
```json
{
  "mcpServers": {
    "riscv-debugger": {
      "command": "python",
      "args": [
        "C:/path/to/RiscVLiveDebugger/mcp_server.py",
        "--config", "C:/path/to/firmware_project/mcp_server_config.json",
        "--profile", "polarfire_soc_hart0"
      ]
    }
  }
}
```

### 4. Claude Code CLI
```bash
claude mcp add riscv-debugger -- python /path/to/RiscVLiveDebugger/mcp_server.py --config /path/to/mcp_server_config.json
```

### Hybrid Human + AI Debugging Workflow & Example Prompts
Start OpenOCD from `RiscVDebugger.py` (pause `Read All Auto` before running multi-second MCP `capture_time_series` sweeps so both processes don't contend on `port 6666`), **or** pass `"--auto-start-openocd"` (or `"auto_start_openocd": true` in `mcp_server_config.json`) for pure headless operation without the GUI, then prompt your AI agent:
- **Multi-Hart & Volatile Audit:** *"Check `get_riscv_config` and `get_target_status` to confirm which PolarFire SoC hart is active. Audit control-loop globals in `src/` for missing `volatile` or cache coherency issues and read their live values."*
- **Halted Breakpoint Assistance & Register/Condition Check:** *"I just hit a hardware watchpoint in the GUI and left the target halted. Call `get_target_status` with `evaluate_conditions=['r_gain > 50000 && $a0 == 1', '(*0x201220A4 & 0x08) != 0']`, inspect the C code around the halted PC, and explain what caused the fault value."*
- **Triggered Multi-Channel Oscilloscope Capture:** *"Call `capture_time_series` on `['motor_rpm', 'iq_meas']` (`num_samples=40`, `interval_ms=50`) with `trigger={'source_expr': 'step_cmd', 'condition': 'rising', 'level': 1, 'pre_trigger_pct': 25, 'timeout_s': 8.0, 'on_timeout': 'abort'}` while the periodic step test runs on the board, then analyze overshoot and settling time."*
- **Step-Response Grading (In-RAM Ring Buffer):** *"Capture `step_ring_buf` using `ring_head_expr='step_ring_idx'` at `sample_rate_hz=2000`, save to `captures/step1.csv`, and run `analyze_waveform` against `setpoint=1000` with `max_overshoot_pct=10` and `max_settling_time_s=0.15`."*

---

## 5. Writing Private / Project-Specific MCP Tool Extensions

When you want domain-specific MCP tools tailored to your firmware (for example, `read_video_pipeline_snapshot` or `set_mpfs_gpio2_led`) **without committing proprietary logic to the public repo**:

1. **Choose a private location:**
   - **Local git-ignored drop-in folder:** Copy [`examples/mcp_extension_template.py`](../examples/mcp_extension_template.py) to `<repo>/mcp_extensions/my_board_tools.py` (`mcp_extensions/` and `*.local.json` are ignored in `.gitignore` and auto-discovered at startup).
   - **Inside your firmware repo (per-profile):** Keep `mcp_tools/my_board_tools.py` inside your firmware project and add `"extensions": ["C:/path/to/firmware/mcp_tools/my_board_tools.py"]` to that board's `"profiles"` block in `mcp_server_config.json` (or pass `--extension <path>`).
2. **Define `register_tools(api)` with `@api.tool`:**
   ```python
   from typing import Dict, Literal

   def register_tools(api):
       @api.tool(read_only=True)
       def read_motor_telemetry() -> Dict[str, object]:
           """Read live motor RPM, bus voltage, and fault flags."""
           return api.read(["motor_rpm", "vbus_mv", "fault_status"])

       @api.tool(read_only=False)
       def set_test_mode(mode: Literal["idle", "closed_loop"]) -> Dict[str, object]:
           """Switch firmware operating mode (enforces WritePolicy allowlists & rollback)."""
           val = 1 if mode == "closed_loop" else 0
           return api.write([{"expr": "ctrl_mode", "value": val}], reason=f"set_test_mode({mode})")
   ```
3. **Safety guarantees:**
   - **Startup-only:** Extensions can only be loaded from startup config/CLI/`mcp_extensions/` — an AI client cannot load `.py` files dynamically at runtime.
   - **Core protection & fault isolation:** Custom tools cannot overwrite the 11 built-in tools; broken scripts or runtime exceptions are isolated and reported cleanly in `python mcp_server.py --self-test`.
   - **Inherits `WritePolicy` & Rich Helpers:** Calling `api.write(...)` automatically enforces `--allow-writes`, allowlists, clamps, readback verification, and `rollback_target_writes`; `api.eval_condition("r_gain > 50000 && $a0 == 1")` and `api.capture_series(..., trigger={...})` expose zero-`eval()` C/register checks and software-triggered captures directly to custom tools.
