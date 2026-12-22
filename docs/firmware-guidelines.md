[← Main README](../README.md) · [GUI & Widgets](gui-and-widgets.md) · [OpenOCD & ELF Loading](openocd-and-elf-loading.md) · **Firmware Guidelines** · [MCP AI Server](mcp-ai-server.md) · [Troubleshooting & Roadmap](troubleshooting-and-roadmap.md)

# C Firmware & Linker Script Best Practices

With full `.elf` / DWARF inspection (`static` variables, nested `struct.field`, `arr[i]`, `ptr->field`, hardware breakpoints, and C statement stepping), **most firmware can be debugged and monitored completely as-is with zero source-code changes**.

To avoid unnecessary `volatile` bloat (which hurts `-O2` code generation and breaks standard C signatures like `memcpy`), distinguish between **two operating schemes**:

| Operating Scheme | Typical Dashboard / MCP Usage | Firmware Changes Needed? | Why (Compiler & Bus Reality) |
| :--- | :--- | :--- | :--- |
| **1. Standard Debugging & State Observation** *(Inspect code as-is)* | • Breakpoints (`+ Func`, `+ Line`, `+ Var` watchlist) & `Step Over/Into`<br>• `+ Read Var` / `+ Alive Light` / `+ Mem Plotter` on globals, `static` structs, or CPU arrays updated across functions or ISRs | **None — works out-of-the-box on `.elf` (`-g`) builds** | At halted sequence points—and across C function / ISR boundaries even under `-O2`—the RISC-V ABI commits global and `static` state to RAM automatically. |
| **2. Live Asynchronous Tuning & Hardware/DMA Contention** | • `+ Slider`, `+ Enum`, `+ ROI` tuning read inside a single tight `-O2` loop<br>• `+ Var` hardware watchpoints inside register-hoisted `-O2` loops<br>• `+ Mem Plotter` / `+ Mem Loader` on FPGA AXI / DMA buffers | **Targeted `volatile` and/or `.uncached` RAM** | • **Compiler vs. JTAG (`volatile`):** Prevents GCC from hoisting a variable into a CPU register (`s0`) across an infinite loop.<br>• **CPU D-Cache vs. Bus Masters (`uncached` + `NOLOAD`):** Prevents L1 D-Cache lines from shadowing physical memory written directly by FPGA fabric or DMA. |

---

## 1. When You Need `volatile` — and When You Do Not

`volatile` is a **compiler barrier** (forcing the CPU to emit actual `lw`/`sw` instructions instead of keeping a variable in `s0`–`s11`), **not** a universal requirement for every variable you inspect:

- **Do NOT add `volatile` just to inspect variables:**
  - **Halted Breakpoint Watchlists (`☑` Watchlist / `⚡ Read All`):** The CPU is stopped; normal C globals, `static` state, `struct` fields, and arrays in RAM are read directly as-is (highlighted **Green** in the breakpoint watchlist autocomplete).
  - **Periodic State Variables (`+ Read Var`):** State structs updated in a `1 ms` control ISR, `SysTick`, or state-machine function are written back to RAM before the function returns, so `+ Read Var` observes them accurately without `volatile`.
- **DO use `volatile` for Asynchronous JTAG Loop Tuning & Inner-Loop Watchpoints:**
  1. **Live Tuning Inside a Single Tight Loop (`+ Slider`, `+ Enum`, `+ ROI`):** If `-O1`/`-O2`/`-O3` sees a `while (1)` loop reading `motor_target_rpm` with no opaque external calls modifying it, GCC loads it into a register once before the loop and never re-reads RAM—ignoring JTAG writes unless declared `volatile`.
  2. **Hardware Data Watchpoints (`+ Var` `wp ... r|w|a`) on Optimized Loop Variables:** RISC-V hardware watchpoints snoop **CPU Load/Store Unit (LSU) memory addresses**, not CPU register updates. If `-O2` keeps an inner-loop variable purely in a register until function exit, the watchpoint only trips when spilled to RAM; `volatile` (or compiling Debug builds with `-Og` / `-O0`) forces an `lw`/`sw` on every C access.

```c
/* Standard firmware struct updated across ISRs / functions: inspect as-is (no volatile needed!) */
typedef struct {
    int32_t  measured_rpm;
    int16_t  phase_err;
    uint16_t fault_flags;
} motor_telemetry_t;
static motor_telemetry_t g_motor_state;

/* Asynchronous parameter tuned live via JTAG Slider inside a tight -O2 loop: mark volatile */
volatile uint32_t g_target_rpm = 1000;
```

> [!TIP]
> The GUI's **Symbol Autocomplete** (`core/symbol_safety.py`) is **role-aware**: normal non-`volatile` DWARF RAM variables appear **Green** inside halted breakpoint watchlists, while showing a non-blocking **Amber** advisory note in live tuners (`+ Slider`), passive monitors (`+ Read Var`), or LSU watchpoints (`+ Var`) so you know exact `-O2` behavior at a glance.

---

## 2. Global & File-Scope `static` RAM Residency (`.elf` vs. `.map`)

JTAG memory monitors and hardware watchpoints target permanent RAM addresses rather than temporary stack frames (`sp`) that vanish when a function returns:
- **With `.elf` compiled with `-g` *(Recommended)*:** Discovers **both** global variables and file-scope `static` variables—plus nested `struct`/`union` offsets, multi-dimensional arrays, and live pointer chains (`ptr->field`)—automatically. *(To inspect temporary local register values mid-function without modifying code, halt with `+ Line` or use `$a0..$s11` in conditional breakpoints `If:`.)*
- **With `.map` only (stripped builds):** Only linker-exported **global** symbols appear in `.map` (file-scope `static` variables and struct member layouts require `.elf`).
- **Multi-Core Single-`.elf` Naming Tip:** On multi-hart builds linked into one `.elf` (e.g., PolarFire SoC `e51.c` + `u54_1.c`..`u54_4.c`), give per-hart `static` variables distinct names (`count_sw_ints_h1`..`h4`) or group them into a hart-indexed array (`hart_ctx[hart_id].state`).

---

## 3. True Hardware Contention: Uncached Memory (LSRAM) & Mandatory `(NOLOAD)`

On Microchip Mi-V and PolarFire SoC cores, OpenOCD reads/writes memory while halted by executing RISC-V load/store instructions through the **halted CPU's own Load/Store Unit (LSU)** and L1 D-Cache.

Because **`volatile` only instructs the C compiler and does NOT bypass or flush the CPU's L1/L2 D-Cache**:
- **CPU-Only Variables & Arrays (Standard Cached RAM Works):** Variables and arrays read and written exclusively by the CPU remain 100% coherent with JTAG Program Buffer reads/writes even in cached RAM/DDR (`0x80000000+`).
- **FPGA Fabric AXI Master / DMA Shared Buffers (Uncached Memory Mandatory):** Buffers written or read directly by **FPGA fabric logic or DMA** bypass the CPU's L1 D-Cache and **must** reside in **uncached LSRAM** (e.g., `0x60000000`) or uncached DDR aliases (`0xA0000000+` / `0x14_0000_0000+`) so the CPU's LSU accesses physical memory directly. *(Also note: external DMA/FPGA writes do not traverse the CPU LSU and therefore will not trip a CPU `+ Var` watchpoint.)*
- **Mandatory `(NOLOAD)` Linker Rule:** Always mark uncached scratch/DMA sections **`(NOLOAD)`** in your linker script (`.ld`) and leave them uninitialized at file scope. This prevents huge zero-fill padding in `.hex` files, stops OpenOCD `load_image` from overwriting live FPGA buffers, and keeps `objcopy -O binary` within the `32 MB` span guard during **`ELF64 (.bin)`** downloads.

```c
/* Uninitialized at global scope so linker honors (NOLOAD); clear in main() if needed */
__attribute__((section(".uncached_lsram"))) uint32_t dma_telemetry_histogram[64];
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

---

## 4. Keep Diagnostic C Functions Visible for `Break on Func` (`noinline` & `BP_TAG`)

Under `-O1`/`-O2`/`-O3`/`-Os`, GCC may inline small single-caller `static` functions, removing their standalone entry address from `.symtab` (though `+ Line` can still break on their inlined source lines via DWARF `.debug_line`). Use `__attribute__((noinline, used))` when you want a guaranteed function-entry symbol—or `BP_TAG` to expose an assembly label even in `.map`-only builds:

```c
#ifdef ENABLE_LIVE_TUNING
    #define DEBUG_FUNC __attribute__((noinline, used))
#else
    #define DEBUG_FUNC static inline
#endif

#define BP_TAG(name) __asm__ volatile (".global " #name "\n" #name ":\n")
```

---

## 5. Optional Preprocessor Guard for Release Builds

If you add targeted `volatile` tuning hooks or `DEBUG_FUNC` attributes during bring-up, you can gate them behind `-DENABLE_LIVE_TUNING` in your `Debug` configuration so `Release` builds compile with zero changes.
