# core/ocd_elf_loader.py
"""
Hardware trigger cleanup, ELF32/ELF64 PT_LOAD layout inspector, RISC-V GNU objcopy
resolver, and checked OpenOCD RAM image loader with SoftConsole (.launch) profile support.
"""
import glob
import os
import re
import shutil
import struct
import subprocess
import tempfile
import time

import core.ocd_backend as _ocd
from core.ocd_logger import debug_logger
from core.riscv_stepping import read_riscv_pc

DEFAULT_SOFTCONSOLE_GCC_BIN = (
    r"C:\Microchip\SoftConsole-v2022.2-RISC-V-747\riscv-unknown-elf-gcc\bin"
)
MAX_FLAT_BIN_SPAN_BYTES = 32 * 1024 * 1024  # 32 MB guard against sparse multi-region padding

_OBJCOPY_CANDIDATE_NAMES = (
    "riscv64-unknown-elf-objcopy.exe",
    "riscv-unknown-elf-objcopy.exe",
    "riscv-none-elf-objcopy.exe",
    "riscv-none-embed-objcopy.exe",
    "riscv32-unknown-elf-objcopy.exe",
    "riscv64-unknown-elf-objcopy",
    "riscv-unknown-elf-objcopy",
    "riscv-none-elf-objcopy",
    "riscv-none-embed-objcopy",
    "riscv32-unknown-elf-objcopy",
)


def clear_all_ocd_triggers(ocd) -> tuple:
    """
    Clears all breakpoints ('rbp all') and any active watchpoints.
    OpenOCD's 'rwp' expects an address rather than 'all', so we query 'wp' first.
    Returns (bp_cleared_bool, wp_removed_count).
    """
    ocd.send("rbp all")
    wp_out = ocd.send("wp") or ""
    wp_addrs = []
    for m in re.finditer(r"address:\s*(0x[0-9a-fA-F]+)", wp_out, re.IGNORECASE):
        addr = m.group(1)
        if addr not in wp_addrs:
            wp_addrs.append(addr)
    for addr in wp_addrs:
        ocd.send(f"rwp {addr}")
    return True, len(wp_addrs)


def _find_objcopy_in_dir(dir_path: str) -> str:
    """Searches a directory (and common toolchain bin/ subfolders) for a RISC-V objcopy binary."""
    if not dir_path:
        return ""
    norm_d = os.path.normpath(dir_path)
    search_subdirs = [
        norm_d,
        os.path.join(norm_d, "bin"),
        os.path.join(norm_d, "riscv-unknown-elf-gcc", "bin"),
        os.path.join(norm_d, "riscv64-unknown-elf-gcc", "bin"),
    ]
    for sub in search_subdirs:
        if not os.path.isdir(sub):
            continue
        for name in _OBJCOPY_CANDIDATE_NAMES:
            cand = os.path.join(sub, name)
            if os.path.isfile(cand):
                return os.path.normpath(cand)
        pattern = "*objcopy*.exe" if os.name == "nt" else "*objcopy*"
        hits = sorted(glob.glob(os.path.join(sub, pattern)))
        for h in hits:
            if os.path.isfile(h):
                return os.path.normpath(h)
    return ""


def resolve_riscv_objcopy(user_path: str = "", ocd_exe_path: str = "") -> tuple:
    """
    Resolves a RISC-V GNU objcopy executable.
    Accepts an explicit file path OR toolchain 'bin' directory in user_path,
    falling back to SoftConsole sibling/default directories and system PATH.
    Returns (resolved_exe_or_None, source_label, error_or_None).
    """
    raw_user = (user_path or "").strip().strip('"').strip("'")
    if raw_user:
        expanded = os.path.normpath(os.path.expanduser(os.path.expandvars(raw_user)))
        if os.path.isfile(expanded):
            base_low = os.path.basename(expanded).lower()
            if "objcopy" not in base_low:
                return (
                    None,
                    "invalid_user_file",
                    f"Selected file '{expanded}' is not an objcopy executable (expected *objcopy.exe).",
                )
            return expanded, "custom file", None

        if os.path.isdir(expanded):
            found = _find_objcopy_in_dir(expanded)
            if found:
                return found, "custom directory", None
            return (
                None,
                "invalid_user_dir",
                f"No RISC-V *objcopy executable found inside '{expanded}'.",
            )

        return (
            None,
            "missing_user_path",
            f"Configured objcopy path does not exist: '{expanded}'.",
        )

    # 1. Derive sibling toolchain folder from selected OpenOCD executable (e.g. <SoftConsole>/openocd/bin/openocd.exe)
    raw_ocd = (ocd_exe_path or "").strip().strip('"').strip("'")
    if raw_ocd and ("/" in raw_ocd or "\\" in raw_ocd):
        ocd_abs = os.path.normpath(os.path.abspath(raw_ocd))
        cur = os.path.dirname(ocd_abs)
        for _ in range(4):
            if not cur:
                break
            found = _find_objcopy_in_dir(cur)
            if found:
                return found, "SoftConsole (via OpenOCD path)", None
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent

    # 2. Check standard Microchip SoftConsole installation paths
    found_def = _find_objcopy_in_dir(DEFAULT_SOFTCONSOLE_GCC_BIN)
    if found_def:
        return found_def, "SoftConsole default path", None

    if os.name == "nt":
        for drive in ("C:", "D:"):
            sc_dirs = sorted(
                glob.glob(os.path.join(drive + os.sep, "Microchip", "SoftConsole*")),
                reverse=True,
            )
            for sc_root in sc_dirs:
                found = _find_objcopy_in_dir(sc_root)
                if found:
                    return found, f"SoftConsole ({os.path.basename(sc_root)})", None

    # 3. Check system PATH
    for name in _OBJCOPY_CANDIDATE_NAMES:
        which_hit = shutil.which(name)
        if which_hit:
            return os.path.normpath(which_hit), "system PATH", None

    return (
        None,
        "not_found",
        (
            "Could not auto-detect RISC-V objcopy. Browse to 'riscv64-unknown-elf-objcopy.exe' "
            f"(typically in '{DEFAULT_SOFTCONSOLE_GCC_BIN}') in the ELF64 BIN row."
        ),
    )


def inspect_elf_binary_layout(filepath: str) -> dict:
    """
    Parses the ELF header and PT_LOAD program headers directly from disk to detect
    ELF32 vs ELF64, entry PC, lowest load LMA (base_lma for objcopy -O binary),
    flat binary span, padding gaps, and expected 16-bit halfword at entry.
    """
    if not filepath or not os.path.isfile(filepath):
        return {"ok": False, "error": f"ELF file not found: {filepath!r}"}

    try:
        with open(filepath, "rb") as f:
            ident = f.read(16)
            if len(ident) < 16 or ident[:4] != b"\x7fELF":
                return {"ok": False, "error": "File is not a valid ELF binary."}

            ei_class = ident[4]  # 1 = ELF32, 2 = ELF64
            ei_data = ident[5]   # 1 = little-endian, 2 = big-endian
            if ei_class not in (1, 2):
                return {"ok": False, "error": f"Unsupported ELF class ({ei_class})."}
            endian = "<" if ei_data == 1 else (">" if ei_data == 2 else None)
            if endian is None:
                return {"ok": False, "error": f"Unsupported ELF endianness ({ei_data})."}

            is_64 = (ei_class == 2)
            f.seek(0)
            if is_64:
                ehdr = f.read(64)
                if len(ehdr) < 64:
                    return {"ok": False, "error": "Truncated ELF64 header."}
                e_type, e_machine, _, e_entry, e_phoff, _, _, _, e_phentsize, e_phnum = struct.unpack(
                    endian + "HHIQQQIHHH", ehdr[16:58]
                )
            else:
                ehdr = f.read(52)
                if len(ehdr) < 52:
                    return {"ok": False, "error": "Truncated ELF32 header."}
                e_type, e_machine, _, e_entry, e_phoff, _, _, _, e_phentsize, e_phnum = struct.unpack(
                    endian + "HHIIIIIHHH", ehdr[16:46]
                )

            pt_loads = []
            non_empty_loads = []
            entry_hw0 = None

            if e_phoff > 0 and e_phnum > 0 and e_phentsize > 0:
                for idx in range(e_phnum):
                    f.seek(e_phoff + idx * e_phentsize)
                    raw_ph = f.read(e_phentsize)
                    if is_64:
                        if len(raw_ph) < 56:
                            break
                        p_type, p_flags, p_offset, p_vaddr, p_paddr, p_filesz, p_memsz, p_align = (
                            struct.unpack(endian + "IIQQQQQQ", raw_ph[:56])
                        )
                    else:
                        if len(raw_ph) < 32:
                            break
                        p_type, p_offset, p_vaddr, p_paddr, p_filesz, p_memsz, p_flags, p_align = (
                            struct.unpack(endian + "IIIIIIII", raw_ph[:32])
                        )

                    if p_type != 1:  # PT_LOAD
                        continue

                    seg = {
                        "index": idx,
                        "offset": p_offset,
                        "vaddr": p_vaddr,
                        "paddr": p_paddr,
                        "filesz": p_filesz,
                        "memsz": p_memsz,
                        "flags": p_flags,
                        "align": p_align,
                    }
                    pt_loads.append(seg)
                    if p_filesz > 0:
                        non_empty_loads.append(seg)
                        if entry_hw0 is None:
                            for base_a in (p_vaddr, p_paddr):
                                if base_a <= e_entry and (e_entry + 2) <= (base_a + p_filesz):
                                    saved = f.tell()
                                    f.seek(p_offset + (e_entry - base_a))
                                    hw_b = f.read(2)
                                    f.seek(saved)
                                    if len(hw_b) == 2:
                                        entry_hw0 = struct.unpack(endian + "H", hw_b)[0]
                                    break

            payload_bytes = sum(s["filesz"] for s in non_empty_loads)
            if non_empty_loads:
                base_lma = min(s["paddr"] for s in non_empty_loads)
                end_lma = max(s["paddr"] + s["filesz"] for s in non_empty_loads)
                flat_span_bytes = end_lma - base_lma
                gap_bytes = max(0, flat_span_bytes - payload_bytes)
            else:
                base_lma = e_entry
                end_lma = e_entry
                flat_span_bytes = 0
                gap_bytes = 0

            return {
                "ok": True,
                "is_64": is_64,
                "bits": 64 if is_64 else 32,
                "e_type": e_type,
                "e_machine": e_machine,
                "entry_pc": e_entry,
                "pt_loads": pt_loads,
                "non_empty_loads": non_empty_loads,
                "base_lma": base_lma,
                "end_lma": end_lma,
                "payload_bytes": payload_bytes,
                "flat_span_bytes": flat_span_bytes,
                "gap_bytes": gap_bytes,
                "entry_halfword": entry_hw0,
            }
    except Exception as exc:
        return {"ok": False, "error": f"Failed to inspect ELF header: {exc}"}


def _run_ocd_load_image_checked(ocd, load_cmd_inner: str) -> tuple:
    """
    Executes an OpenOCD load_image command inside JimTcl catch + capture so
    errors logged via LOG_ERROR/JIM_ERR are always returned over TCP port 6666.
    Returns (ok_bool, detail_message).
    """
    tcl_wrapped = (
        f'if {{[info commands capture] ne ""}} {{ '
        f'if {{[catch {{capture {{{load_cmd_inner}}}}} _ocd_m]}} '
        f'{{ set _ocd_r "OCD_LOAD_ERR:$_ocd_m" }} else {{ set _ocd_r "OCD_LOAD_OK:$_ocd_m" }} '
        f'}} else {{ '
        f'if {{[catch {{{load_cmd_inner}}} _ocd_m]}} '
        f'{{ set _ocd_r "OCD_LOAD_ERR:$_ocd_m" }} else {{ set _ocd_r "OCD_LOAD_OK:$_ocd_m" }} '
        f'}}'
    )
    raw = (ocd.send(tcl_wrapped) or "").strip()
    if raw.startswith("OCD_LOAD_ERR:"):
        detail = raw[len("OCD_LOAD_ERR:"):].strip() or "OpenOCD load_image returned an error."
        return False, detail
    if not raw.startswith("OCD_LOAD_OK:"):
        return False, raw or "OpenOCD load_image returned an empty/unterminated response."
    detail = raw[len("OCD_LOAD_OK:"):].strip()

    low = detail.lower()
    if any(
        err in low
        for err in (
            "error:",
            "invalid elf",
            "only 32bits",
            "failed",
            "timed out",
            "abort",
            "can't ",
            "unable to",
        )
    ):
        return False, detail
    return True, detail


def load_elf_to_target(
    elf_info: dict,
    load_mode: str = "soft_run",
    allow_elf64_bin: bool = False,
    objcopy_path: str = "",
    ocd_exe_path: str = "",
    progress_cb=None,
    launch_profile: dict = None,
) -> dict:
    """
    Downloads an ELF32 binary natively via OpenOCD 'load_image', or (when allow_elf64_bin=True)
    converts an ELF64 binary via RISC-V GNU objcopy into a flat .bin anchored at its lowest
    PT_LOAD LMA ('load_image <bin> <base_lma> bin'), verifies entry RAM, and starts execution.
    """
    def _emit(msg: str):
        debug_logger.log_event("ELF-LOAD", msg)
        if progress_cb is not None:
            try:
                progress_cb(msg)
            except Exception:
                pass

    if not elf_info or not elf_info.get("is_loadable"):
        return {
            "ok": False,
            "error": "Loaded .elf has no executable PT_LOAD segments (is it an unlinked .o file?).",
        }

    filepath = elf_info.get("filepath", "")
    if not filepath or not os.path.isfile(filepath):
        return {"ok": False, "error": f"ELF file not found on disk: {filepath!r}"}

    debug_logger.log_elf_load_plan(elf_info, load_mode)

    layout = inspect_elf_binary_layout(filepath)
    if not layout.get("ok"):
        return {"ok": False, "error": layout.get("error", "Invalid ELF binary header.")}

    is_64 = bool(layout.get("is_64"))
    non_empty_loads = layout.get("non_empty_loads") or []
    if not non_empty_loads:
        return {
            "ok": False,
            "error": "ELF contains no non-empty PT_LOAD segments (all segments have filesz == 0).",
        }

    entry_pc = int(elf_info.get("entry_pc", layout.get("entry_pc", 0)))
    base_lma = int(layout["base_lma"])
    end_lma = int(layout["end_lma"])
    payload_bytes = max(1, int(layout["payload_bytes"]))
    flat_span_bytes = max(1, int(layout["flat_span_bytes"]))
    gap_bytes = int(layout["gap_bytes"])
    exp_hw0 = elf_info.get("entry_halfword")
    if exp_hw0 is None:
        exp_hw0 = layout.get("entry_halfword")

    notes = []
    tmp_bin_path = None
    objcopy_exe = None

    # Pre-validate ELF64 -> flat .bin conversion before halting the target
    if is_64:
        if not allow_elf64_bin:
            return {
                "ok": False,
                "error": (
                    "64-bit ELF (ELF64) detected. SoftConsole's OpenOCD 'load_image' only accepts "
                    "32-bit ELF32 files directly — enable 'ELF64 (.bin)' in the OPENOCD bar to load via objcopy."
                ),
            }

        if flat_span_bytes > MAX_FLAT_BIN_SPAN_BYTES:
            seg_desc = ", ".join(
                f"seg#{s['index']} LMA=0x{s['paddr']:08X} ({s['filesz']}B)" for s in non_empty_loads[:4]
            )
            return {
                "ok": False,
                "error": (
                    f"ELF64 loadable segments span {flat_span_bytes / (1024 * 1024):.1f} MB "
                    f"(0x{base_lma:08X}..0x{end_lma:08X}: {seg_desc}), exceeding the 32 MB flat-binary safety limit. "
                    "Mark non-loadable/fabric sections as (NOLOAD) in your linker script."
                ),
            }

        objcopy_exe, obj_src, obj_err = resolve_riscv_objcopy(
            user_path=objcopy_path,
            ocd_exe_path=ocd_exe_path,
        )
        if not objcopy_exe:
            return {"ok": False, "error": obj_err}

        _emit(
            f"[ELF64 Load 1/4] Converting '{os.path.basename(filepath)}' -> flat .bin via "
            f"{os.path.basename(objcopy_exe)} ({obj_src}) | {len(non_empty_loads)} segment(s), "
            f"LMA 0x{base_lma:08X}..0x{end_lma:08X} "
            f"(payload {payload_bytes / 1024.0:.1f} KB, flat span {flat_span_bytes / 1024.0:.1f} KB)..."
        )

        fd, tmp_bin_path = tempfile.mkstemp(prefix="ocd_elf64_", suffix=".bin")
        os.close(fd)
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
        try:
            proc_res = subprocess.run(
                [objcopy_exe, "-O", "binary", filepath, tmp_bin_path],
                capture_output=True,
                text=True,
                timeout=30.0,
                creationflags=no_win,
            )
        except Exception as exc:
            if tmp_bin_path and os.path.exists(tmp_bin_path):
                try:
                    os.remove(tmp_bin_path)
                except OSError:
                    pass
            return {"ok": False, "error": f"Failed to execute objcopy ({objcopy_exe}): {exc}"}

        if proc_res.returncode != 0:
            stderr_txt = (proc_res.stderr or proc_res.stdout or "").strip()
            if tmp_bin_path and os.path.exists(tmp_bin_path):
                try:
                    os.remove(tmp_bin_path)
                except OSError:
                    pass
            return {
                "ok": False,
                "error": f"objcopy failed (code {proc_res.returncode}): {stderr_txt or 'unknown error'}",
            }

        try:
            bin_size = os.path.getsize(tmp_bin_path)
        except OSError:
            bin_size = 0

        if bin_size <= 0:
            if tmp_bin_path and os.path.exists(tmp_bin_path):
                try:
                    os.remove(tmp_bin_path)
                except OSError:
                    pass
            return {
                "ok": False,
                "error": "objcopy produced an empty (0-byte) .bin image — check ELF loadable sections.",
            }

        if gap_bytes > 0:
            notes.append(
                f"Flat .bin includes {gap_bytes} B of inter-section alignment padding between "
                f"0x{base_lma:08X} and 0x{end_lma:08X}."
            )
        if abs(bin_size - flat_span_bytes) > 64:
            notes.append(
                f"objcopy output size ({bin_size} B) differs from PT_LOAD span ({flat_span_bytes} B); "
                "verify all non-loadable sections use (NOLOAD)."
            )
        transfer_bytes = bin_size
    else:
        transfer_bytes = max(1, int(elf_info.get("total_load_bytes", payload_bytes)))

    # Scale socket timeout generously for non-SBA Program Buffer JTAG speeds (~3 KB/s worst-case floor)
    dyn_timeout = max(15.0, min(180.0, 10.0 + (transfer_bytes / 3072.0)))

    try:
        with _ocd.OpenOCDSession(timeout=dyn_timeout) as ocd:
            active_hart = (ocd.send("target current") or "").strip()
            if _ocd._is_ocd_target_error(active_hart) or not active_hart:
                active_hart = _ocd.get_effective_target_hart() or "target"

            if is_64:
                _emit(
                    f"[ELF64 Load 2/4] Halting target hart '{active_hart}' and clearing active triggers..."
                )

            state = (ocd.send("[target current] curstate") or "").strip().lower()
            if "halted" not in state:
                ocd.send("halt; wait_halt")
            _, wp_cleared = clear_all_ocd_triggers(ocd)
            if wp_cleared > 0:
                notes.append(f"Cleared {wp_cleared} active hardware watchpoint(s) prior to load.")

            prof = launch_profile or {}
            use_launch_prof = (load_mode == "launch_profile")

            want_init_reset = (load_mode == "reset_run") or (
                use_launch_prof and bool(prof.get("do_first_reset", True))
            )
            init_rst_type = (
                (prof.get("first_reset_type") or "init").strip().lower()
                if use_launch_prof
                else "init"
            )
            if init_rst_type not in ("init", "halt", "run"):
                init_rst_type = "init"

            if want_init_reset:
                rst_cmd = "reset init" if init_rst_type == "init" else (
                    "reset halt" if init_rst_type == "halt" else "reset run; halt; wait_halt 1000"
                )
                rst_out = ocd.send(rst_cmd) or ""
                state = (ocd.send("[target current] curstate") or "").strip().lower()
                if "halted" not in state:
                    ocd.send("reset halt")
                    state = (ocd.send("[target current] curstate") or "").strip().lower()
                if "halted" not in state:
                    ocd.send("halt; wait_halt")
                    state = (ocd.send("[target current] curstate") or "").strip().lower()
                    notes.append(
                        f"'{rst_cmd}' did not halt core (ndmreset/TRST unwired?); fell back to Debug Module halt."
                    )
                elif "error" in rst_out.lower():
                    notes.append(f"Initial reset note: {rst_out.strip()}")
            else:
                state = (ocd.send("[target current] curstate") or "").strip().lower()

            if use_launch_prof and prof.get("other_init_tcl"):
                ocd.send(prof["other_init_tcl"])
                notes.append(f"Ran launch init Tcl: {prof['other_init_tcl']}")

            if "halted" not in state:
                return {
                    "ok": False,
                    "error": f"Target '{active_hart}' could not be halted prior to download (state: {state!r}).",
                }

            # Download image to target RAM
            t0 = time.perf_counter()
            if is_64:
                tcl_bin_path = os.path.abspath(tmp_bin_path).replace("\\", "/")
                _emit(
                    f"[ELF64 Load 3/4] Writing {transfer_bytes / 1024.0:.1f} KB flat .bin to RAM "
                    f"@ base LMA 0x{base_lma:08X} (hart: '{active_hart}')..."
                )
                ok_ld, load_out = _run_ocd_load_image_checked(
                    ocd, f"load_image {{{tcl_bin_path}}} 0x{base_lma:08X} bin"
                )
            else:
                tcl_elf_path = os.path.abspath(filepath).replace("\\", "/")
                ok_ld, load_out = _run_ocd_load_image_checked(
                    ocd, f"load_image {{{tcl_elf_path}}}"
                )
            elapsed_s = time.perf_counter() - t0

            if not ok_ld:
                return {"ok": False, "error": f"OpenOCD load_image failed: {load_out}"}

            if load_out:
                first_line = " | ".join(
                    ln.strip() for ln in load_out.splitlines() if ln.strip()
                )
                if first_line:
                    notes.append(f"OpenOCD: {first_line}")

            # Fast 2-byte readback check at entry_pc to catch uninitialized/unclocked RAM or bus faults
            verified_hw = None
            if exp_hw0 is not None and entry_pc >= 0:
                chk_resp = ocd.send(f"mdh 0x{entry_pc:08X} 1") or ""
                got_word = _ocd.parse_ocd_scalar_word(chk_resp)
                if got_word is None:
                    return {
                        "ok": False,
                        "error": (
                            f"RAM readback failed at entry 0x{entry_pc:08X} "
                            f"(OpenOCD response: {chk_resp.strip()!r})."
                        ),
                    }
                got_hw0 = got_word & 0xFFFF
                if got_hw0 != (exp_hw0 & 0xFFFF):
                    return {
                        "ok": False,
                        "error": (
                            f"RAM verify mismatch at entry 0x{entry_pc:08X} "
                            f"(expected 0x{exp_hw0:04X}, read 0x{got_hw0:04X}). "
                            "Check that target RAM/LIM/DDR is clocked and writable."
                        ),
                    }
                verified_hw = got_hw0

            from core.softconsole_launch import resolve_pc_target_address, set_pc_across_openocd_targets

            if use_launch_prof and prof.get("do_second_reset"):
                sec_t = (prof.get("second_reset_type") or "init").strip().lower()
                if sec_t not in ("init", "halt", "run"):
                    sec_t = "init"
                ocd.send(f"reset {sec_t}")
                st_sec = (ocd.send("[target current] curstate") or "").strip().lower()
                if "halted" not in st_sec:
                    ocd.send("halt; wait_halt 1000")
                notes.append(f"Executed pre-run 'reset {sec_t}'.")

            if use_launch_prof and prof.get("other_run_tcl"):
                ocd.send(prof["other_run_tcl"])
                notes.append(f"Ran post-load Tcl: {prof['other_run_tcl']}")

            target_pc = entry_pc
            if use_launch_prof:
                if prof.get("set_pc_register") and prof.get("pc_register_hex"):
                    ov_pc, _, _ = resolve_pc_target_address(
                        prof["pc_register_hex"], elf_info=elf_info, func_symbols=elf_info.get("func_symbols")
                    )
                    if ov_pc is not None:
                        target_pc = ov_pc
                elif prof.get("pc_mode") in ("all_harts_start", "active_hart_start") and prof.get("pc_symbol"):
                    sym_pc, _, _ = resolve_pc_target_address(
                        prof["pc_symbol"], elf_info=elf_info, func_symbols=elf_info.get("func_symbols")
                    )
                    if sym_pc is not None:
                        target_pc = sym_pc

            pc_all_harts = bool(prof.get("pc_mode") == "all_harts_start")
            restore_hart = active_hart
            if pc_all_harts and _ocd.get_requested_target_hart() == "auto" and "u54_" in active_hart.lower():
                raw_names = (ocd.send("target names") or "").strip()
                for t in raw_names.split():
                    if "e51" in t.lower() or "hart0" in t.lower():
                        restore_hart = t
                        break

            if not use_launch_prof or prof.get("pc_mode") != "none" or prof.get("set_pc_register"):
                updated_harts, active_hart = set_pc_across_openocd_targets(
                    ocd, target_pc, all_harts=pc_all_harts, preferred_restore_hart=restore_hart
                )
            else:
                updated_harts = [active_hart]

            if is_64:
                ver_txt = f"verified 0x{verified_hw:04X}, " if verified_hw is not None else ""
                hart_scope = f"{len(updated_harts)} harts" if len(updated_harts) > 1 else f"'{active_hart}'"
                _emit(
                    f"[ELF64 Load 4/4] Entry @ 0x{target_pc:08X} ({ver_txt}PC updated on {hart_scope})."
                )

            base_result = {
                "ok": True,
                "mode": load_mode,
                "is_elf64": is_64,
                "load_method": "elf64_objcopy_bin" if is_64 else "elf32_native",
                "objcopy_exe": objcopy_exe or "",
                "active_hart": active_hart,
                "updated_harts": updated_harts,
                "base_lma": base_lma,
                "entry_pc": target_pc,
                "total_bytes": transfer_bytes,
                "elapsed_s": elapsed_s,
                "load_output": load_out.strip(),
                "notes": notes,
            }

            # Mode A / B: Start running immediately from _start
            if load_mode in ("soft_run", "reset_run"):
                ocd.send("resume")
                base_result["halted"] = False
                return base_result

            # Mode C (`break_main`) OR Mode D (`launch_profile`)
            func_syms = elf_info.get("func_symbols") or {}
            if use_launch_prof:
                want_bp = bool(prof.get("set_stop_at")) and bool((prof.get("stop_at") or "").strip())
                stop_sym = (prof.get("stop_at") or "").strip() if want_bp else ""
                do_continue = bool(prof.get("do_continue", True))
            else:
                want_bp = True
                stop_sym = "main" if ("main" in func_syms or "e51" not in func_syms) else "e51"
                do_continue = True

            stop_addr_int = None
            if want_bp and stop_sym:
                stop_addr_int, _, _ = resolve_pc_target_address(
                    stop_sym, elf_info=elf_info, func_symbols=func_syms
                )

            if want_bp and stop_addr_int is not None:
                bp_resp = (ocd.send(f"bp 0x{stop_addr_int:08X} 2 hw") or "").lower()
                if any(err in bp_resp for err in ("error", "can't add", "failed", "resource")):
                    notes.append(f"Could not allocate hardware trigger for '{stop_sym}'; left halted at entry.")
                    base_result.update(
                        {
                            "halted": True,
                            "halt_sym": "_start",
                            "halt_addr": f"0x{target_pc:08X}",
                            "bp_armed": False,
                        }
                    )
                    return base_result

                if not do_continue:
                    notes.append(
                        f"Continue=OFF: Left halted at entry 0x{target_pc:08X} with hw breakpoint armed at '{stop_sym}' (0x{stop_addr_int:08X})."
                    )
                    base_result.update(
                        {
                            "halted": True,
                            "halt_sym": stop_sym,
                            "halt_addr": f"0x{stop_addr_int:08X}",
                            "bp_armed": True,
                        }
                    )
                    return base_result

                if stop_addr_int == target_pc:
                    base_result.update(
                        {
                            "halted": True,
                            "halt_sym": stop_sym,
                            "halt_addr": f"0x{stop_addr_int:08X}",
                            "bp_armed": True,
                        }
                    )
                    return base_result

                ocd.send("resume")
                deadline = time.monotonic() + 2.5
                hit_stop = False
                while time.monotonic() < deadline:
                    st = (ocd.send("[target current] curstate") or "").strip().lower()
                    if "halted" in st:
                        hit_stop = True
                        break
                    time.sleep(0.025)

                if not hit_stop:
                    ocd.send("halt; wait_halt")
                    cur_pc = read_riscv_pc(ocd)
                    notes.append(
                        f"Startup on '{active_hart}' did not reach {stop_sym}() within 2.5s "
                        f"(paused at 0x{cur_pc:08X}; bp @ {stop_sym} kept armed — verify '{active_hart}' executes {stop_sym}())."
                    )
                else:
                    cur_pc = read_riscv_pc(ocd)
                    if cur_pc is not None and abs(cur_pc - stop_addr_int) > 4:
                        notes.append(
                            f"Target halted early at PC=0x{cur_pc:08X} before reaching {stop_sym}() (0x{stop_addr_int:08X}) — "
                            "check for startup ebreak/trap (e.g. Mi-V mtvec / linker address or RVC ISA mismatch)."
                        )

                base_result.update(
                    {
                        "halted": True,
                        "halt_sym": stop_sym,
                        "halt_addr": f"0x{stop_addr_int:08X}",
                        "bp_armed": True,
                    }
                )
                return base_result

            # No breakpoint requested (or symbol absent) in launch_profile / break_main
            if use_launch_prof and not want_bp:
                if do_continue:
                    ocd.send("resume")
                    base_result["halted"] = False
                    return base_result
                base_result.update(
                    {
                        "halted": True,
                        "halt_sym": "_start",
                        "halt_addr": f"0x{target_pc:08X}",
                        "bp_armed": False,
                    }
                )
                return base_result

            notes.append(f"Symbol '{stop_sym or 'main'}' not found in .elf; left halted at entry point.")
            base_result.update(
                {
                    "halted": True,
                    "halt_sym": f"0x{target_pc:08X}",
                    "halt_addr": f"0x{target_pc:08X}",
                    "bp_armed": False,
                }
            )
            return base_result
    finally:
        if tmp_bin_path and os.path.exists(tmp_bin_path):
            try:
                os.remove(tmp_bin_path)
            except OSError:
                pass
