[← Main README](../README.md) · [GUI & Widgets](gui-and-widgets.md) · [OpenOCD & ELF Loading](openocd-and-elf-loading.md) · **Firmware Guidelines** · [MCP AI Server](mcp-ai-server.md) · [Troubleshooting & Roadmap](troubleshooting-and-roadmap.md)

# C Firmware & Linker Script Best Practices

To enable reliable live parameter tuning, coherent DMA/FPGA telemetry acquisition, GDB-free `.elf` loading, and hardware breakpoints without compiler optimization surprises, follow these five rules in your embedded C project.

---

## 1. Declare Monitored & Tuned Variables `volatile` (Compiler Barrier)

If a variable is not marked `volatile`, GCC optimization passes (`-O1`, `-O2`, `-O3`, `-Os`) keep its value cached inside CPU registers (`s0`–`s11`, `a0`–`a7`) across loop iterations and omit physical RAM loads or stores.

> [!TIP]
> Both the GUI's autocomplete dropdown and MCP's `query_symbols_and_types` automatically audit DWARF `DW_TAG_volatile_type` qualifiers—highlighting `volatile` variables in **Green** and non-`volatile` variables in **Amber**.

```c
/* INCORRECT: Compiler may keep value in a CPU register forever (shown in Amber) */
uint32_t motor_target_rpm = 1000;

/* CORRECT: Forces CPU to emit actual lw/sw instructions on every access (shown in Green) */
volatile uint32_t motor_target_rpm = 1000;
```

---

## 2. Use Global or File-Scope `static` Linkage (Permanent RAM Residency)

Monitored variables must reside permanently in RAM rather than temporarily on the function call stack (`sp`):
- **With `.map` only:** Use **global linkage** (declared at file scope without `static`, or exposed via `-fdata-sections`).
- **With `.elf` (compiled with `-g`):** Both global variables and file-scope `static` RAM variables—including nested structs, unions, multi-dimensional arrays, and global pointers to heap/driver structs—are discovered automatically.
- **Multi-Core Single-`.elf` Naming Tip:** On multi-hart builds linked into one `.elf` (e.g., PolarFire SoC `e51.c` + `u54_1.c`..`u54_4.c`), give per-hart variables distinct names (`count_sw_ints_h1`..`h4`) or group them in a hart-indexed array (`hart_ctx[1].state`) rather than repeating identical `static` variable names across separate `.c` files.

---

## 3. Uncached Memory (LSRAM) & Mandatory `(NOLOAD)` Linker Rule

On Microchip Mi-V and PolarFire SoC cores, OpenOCD accesses memory while halted by injecting RISC-V load/store instructions into the **Debug Program Buffer** through the **halted CPU's own Load/Store Unit (LSU)** and L1 D-Cache:

- **CPU-Only Control Variables (Cached RAM Works):** Global `volatile` variables written by the GUI/MCP and read exclusively by the CPU remain coherent even in cached RAM/DDR.
- **FPGA Fabric / DMA Monitor Buffers (Uncached LSRAM Mandatory):** Buffers written directly by **FPGA fabric logic (AXI4 master / DMA)** bypass the CPU's D-Cache and **must** live in **uncached LSRAM** (e.g., `0x60000000`) or uncached DDR aliases so the CPU's LSU reads physical memory directly.
- **Critical `(NOLOAD)` Rule:** Always mark uncached telemetry/scratch sections **`(NOLOAD)`** in your linker script (`.ld`) and leave them uninitialized at file scope. This prevents multi-hundred-megabyte address padding in Libero `.hex` files, stops OpenOCD `load_image` from writing into fabric buffers, *and* keeps `objcopy -O binary` within the `32 MB` span guard during **`ELF64 (.bin)`** downloads.

```c
/* Uninitialized at global scope so linker honors (NOLOAD); clear in main() if needed */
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

---

## 4. Keep Diagnostic C Functions Visible for `Break on Func` (`noinline` & `BP_TAG`)

Under `-O1`/`-O2`/`-O3`/`-Os`, GCC inlines small or single-caller functions, removing their standalone entry symbol. Use `__attribute__((noinline, used))` on diagnostic functions—or place a zero-overhead `BP_TAG` assembly label on any C line to expose an address even in `.map`-only builds:

```c
#ifdef ENABLE_LIVE_TUNING
    #define DEBUG_FUNC __attribute__((noinline, used))
#else
    #define DEBUG_FUNC static inline
#endif

#define BP_TAG(name) __asm__ volatile (".global " #name "\n" #name ":\n")
```

---

## 5. Isolate Debug Instrumentation with Preprocessor Guards

Define `-DENABLE_LIVE_TUNING` in your `Debug` build configuration (**Project Properties ➔ C/C++ Build ➔ Settings ➔ GNU RISC-V Cross C Compiler ➔ Preprocessor**) and omit it in `Release` so production firmware compiles with zero instrumentation overhead.
