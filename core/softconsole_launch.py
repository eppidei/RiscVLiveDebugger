# core/softconsole_launch.py
"""
Pure-Python Microchip SoftConsole / Eclipse Embedded CDT (.launch) parser and
multi-hart OpenOCD Reset / Soft-Restart execution engine.

Bridges the behavioral gap between GDB-driven SoftConsole launches
(e.g. `monitor reset init` + `thread apply all set $pc=_start` + `hbreak e51`)
and direct OpenOCD TCL (`port 6666`) control.
"""
import glob
import os
import re
import shlex
import shutil
import time
import xml.etree.ElementTree as ET

from core.ocd_logger import debug_logger

debug_logger.register_module("softconsole_launch", __file__)

# User-facing Reset / Restart choices shown in the OPENOCD toolbar
RESET_MODE_RESTART_ALL_HARTS = "↻ Restart @ _start (All Harts)"
RESET_MODE_RESTART_ACTIVE_HART = "↻ Restart @ _start (Active Hart)"
RESET_MODE_LAUNCH_PROFILE = "⚙ Restart (Launch Config)"
RESET_MODE_HW_INIT = "⚡ HW Reset: init (Halted)"
RESET_MODE_HW_HALT = "⚡ HW Reset: halt (Halted)"
RESET_MODE_HW_RUN = "⚡ HW Reset: run (Boot Vector)"

RESET_MODES = [
    RESET_MODE_RESTART_ALL_HARTS,
    RESET_MODE_RESTART_ACTIVE_HART,
    RESET_MODE_LAUNCH_PROFILE,
    RESET_MODE_HW_INIT,
    RESET_MODE_HW_HALT,
    RESET_MODE_HW_RUN,
]

_OPENOCD_ATTR_PREFIXES = (
    "ilg.gnumcueclipse.debug.gdbjtag.openocd.",
    "org.eclipse.embedcdt.debug.gdbjtag.openocd.",
)
_GDBJTAG_CORE_PREFIX = "org.eclipse.cdt.debug.gdbjtag.core."
_CDT_LAUNCH_PREFIX = "org.eclipse.cdt.launch."


def default_launch_profile() -> dict:
    """Returns default SoftConsole-style startup & restart settings."""
    return {
        "launch_filepath": "",
        "launch_name": "",
        # Phase 1: Initialization (before optional ELF load)
        "do_first_reset": True,
        "first_reset_type": "init",       # "init" | "halt" | "run"
        "other_init_tcl": "",             # Translated OpenOCD Tcl commands
        "raw_other_init_cmds": "",
        "enable_semihosting": False,
        # Symbols & Executable
        "load_symbols": True,
        "load_executable": False,         # Safe passive default until user enables or imports debug.launch
        "elf_path": "",
        "symbols_offset": "",
        "executable_offset": "",
        "debug_in_ram": False,
        # Phase 2: Run / Restart
        "do_second_reset": False,
        "second_reset_type": "init",      # "init" | "halt" | "run"
        "pc_mode": "all_harts_start",     # "all_harts_start" | "active_hart_start" | "none"
        "pc_symbol": "_start",
        "set_pc_register": False,
        "pc_register_hex": "",
        "other_run_tcl": "",              # Extra `monitor <tcl>` commands from Run/Restart box
        "raw_other_run_cmds": "thread apply all set $pc=_start",
        "set_stop_at": False,
        "stop_at": "e51",                 # e.g. "e51" or "main"
        "do_continue": True,
    }


def _discover_softconsole_openocd_exe(current_ocd_exe: str = "") -> tuple:
    """Finds openocd.exe from current UI path, SoftConsole installations, or system PATH."""
    cur = (current_ocd_exe or "").strip().strip('"')
    if cur and os.path.isfile(cur):
        return os.path.normpath(cur), "current UI setting"

    candidates = []
    if os.name == "nt":
        for drive in ("C:", "D:"):
            pattern = os.path.join(drive + os.sep, "Microchip", "SoftConsole*", "openocd", "bin", "openocd.exe")
            hits = sorted(glob.glob(pattern), reverse=True)
            candidates.extend(hits)
    else:
        for pattern in ("/opt/microchip/SoftConsole*/openocd/bin/openocd", os.path.expanduser("~/Microchip/SoftConsole*/openocd/bin/openocd")):
            candidates.extend(sorted(glob.glob(pattern), reverse=True))

    for cand in candidates:
        if os.path.isfile(cand):
            return os.path.normpath(cand), "SoftConsole auto-discovery"

    which_hit = shutil.which("openocd.exe" if os.name == "nt" else "openocd")
    if which_hit:
        return os.path.normpath(which_hit), "system PATH"

    return "", "not found"


def _resolve_openocd_cfg_path(cfg_token: str, ocd_exe_path: str, launch_dir: str) -> str:
    """Resolves a relative OpenOCD --file path (e.g. 'board/microsemi-riscv.cfg') to an absolute path."""
    raw = (cfg_token or "").strip().strip('"').strip("'")
    if not raw:
        return ""
    if os.path.isabs(raw) and os.path.isfile(raw):
        return os.path.normpath(raw)

    search_roots = []
    if launch_dir and os.path.isdir(launch_dir):
        search_roots.append(launch_dir)
    if ocd_exe_path and os.path.isfile(ocd_exe_path):
        ocd_bin = os.path.dirname(os.path.abspath(ocd_exe_path))
        search_roots.append(os.path.normpath(os.path.join(ocd_bin, "..", "share", "openocd", "scripts")))
        search_roots.append(os.path.normpath(os.path.join(ocd_bin, "..", "scripts")))
    if os.name == "nt":
        for drive in ("C:", "D:"):
            for sc_scripts in sorted(
                glob.glob(os.path.join(drive + os.sep, "Microchip", "SoftConsole*", "openocd", "share", "openocd", "scripts")),
                reverse=True,
            ):
                if sc_scripts not in search_roots:
                    search_roots.append(sc_scripts)

    for root in search_roots:
        cand = os.path.normpath(os.path.join(root, raw))
        if os.path.isfile(cand):
            return cand
    return raw


def _parse_gdb_server_other(other_str: str, ocd_exe_path: str, launch_dir: str) -> dict:
    """Splits SoftConsole's `gdbServerOther` CLI string into main `.cfg`, `extra_ocd_cmds`, and `jtag_speed_khz`."""
    cleaned = (other_str or "").replace("\r\n", " ").replace("\n", " ").strip()
    if not cleaned:
        return {"cfg_path": "", "extra_cmds": "", "jtag_speed_khz": None}

    try:
        tokens = shlex.split(cleaned, posix=True)
    except ValueError:
        tokens = cleaned.split()

    cfg_files = []
    extra_parts = []
    jtag_speed_khz = None

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        nxt = tokens[i + 1] if (i + 1) < len(tokens) else None

        if tok in ("-f", "--file") and nxt is not None:
            cfg_files.append(nxt)
            i += 2
            continue
        if tok.startswith("--file="):
            cfg_files.append(tok.split("=", 1)[1])
            i += 1
            continue
        if tok in ("-c", "--command") and nxt is not None:
            cmd_body = nxt.strip()
            m_spd = re.fullmatch(r"(?:adapter_khz|adapter\s+speed)\s+(\d+)", cmd_body, re.IGNORECASE)
            if m_spd:
                jtag_speed_khz = m_spd.group(1)
            else:
                extra_parts.append(cmd_body)
            i += 2
            continue
        if tok.startswith("--command="):
            cmd_body = tok.split("=", 1)[1].strip()
            m_spd = re.fullmatch(r"(?:adapter_khz|adapter\s+speed)\s+(\d+)", cmd_body, re.IGNORECASE)
            if m_spd:
                jtag_speed_khz = m_spd.group(1)
            else:
                extra_parts.append(cmd_body)
            i += 1
            continue
        if tok in ("-s", "--search") and nxt is not None:
            extra_parts.append(f'-s "{nxt}"' if " " in nxt else f"-s {nxt}")
            i += 2
            continue

        extra_parts.append(tok)
        i += 1

    main_cfg = ""
    if cfg_files:
        main_cfg = _resolve_openocd_cfg_path(cfg_files[-1], ocd_exe_path, launch_dir)
        for earlier_cfg in cfg_files[:-1]:
            resolved_early = _resolve_openocd_cfg_path(earlier_cfg, ocd_exe_path, launch_dir)
            extra_parts.append(f'-f "{resolved_early}"')

    # Join simple Tcl statements cleanly with '; ' unless raw CLI flags (-s / -f) are mixed in
    has_cli_flags = any(p.startswith("-") for p in extra_parts)
    if has_cli_flags:
        formatted_extra = " ".join(
            (p if p.startswith("-") else f'-c "{p}"') for p in extra_parts if p
        )
    else:
        formatted_extra = "; ".join(p for p in extra_parts if p)

    return {
        "cfg_path": main_cfg,
        "extra_cmds": formatted_extra,
        "jtag_speed_khz": jtag_speed_khz,
    }


def _resolve_project_elf_path(
    launch_dir: str,
    program_name: str,
    project_attr: str,
    use_file_img: bool,
    img_file: str,
    use_file_sym: bool,
    sym_file: str,
    gdb_client_cmds: str,
    auto_build_cfg: bool,
) -> tuple:
    """
    Resolves the firmware .elf path referenced by a SoftConsole .launch file.
    Handles Eclipse variables (${config_name:...}, ${project_loc}, ${workspace_loc:...})
    and renamed/cloned projects where PROGRAM_NAME still names the template binary.
    Returns (resolved_elf_path_or_hint, resolution_note, exists_on_disk).
    """
    raw_candidates = []
    if use_file_img and img_file:
        raw_candidates.append(("imageFileName", img_file))
    if use_file_sym and sym_file and sym_file != img_file:
        raw_candidates.append(("symbolsFileName", sym_file))
    if program_name:
        raw_candidates.append(("PROGRAM_NAME", program_name))

    # Check `file <path.elf>` inside gdbClientOtherCommands as well
    for ln in (gdb_client_cmds or "").splitlines():
        m_f = re.match(r"^\s*file\s+(.+?\.elf)\s*$", ln.strip(), re.IGNORECASE)
        if m_f:
            raw_candidates.append(("gdbClientOtherCommands", m_f.group(1).strip().strip('"')))

    proj_folder_name = os.path.basename(os.path.normpath(launch_dir)) if launch_dir else (project_attr or "")

    # Common SoftConsole build configuration folders in priority order (MPFS + Mi-V RV32)
    build_dirs = [
        "LIM-Debug",
        "Debug",
        "miv32i-Debug",
        "miv32ima-Debug",
        "miv32ima-debug",
        "miv32imc-Debug",
        "miv32imcf-Debug",
        "TCM-Debug",
        "SRAM-Debug",
        "DDR-Debug",
        "Scratchpad-Debug",
        "eNVM-Debug",
        "LIM-Release",
        "Release",
        "miv32i-Release",
        "miv32ima-Release",
        "miv32ima-release",
        "eNVM-Release",
    ]
    # Extract exact build configuration / buildPath folder names from sibling .cproject if present
    cproj_path = os.path.join(launch_dir, ".cproject") if launch_dir else ""
    if cproj_path and os.path.isfile(cproj_path):
        try:
            cp_root = ET.parse(cproj_path).getroot()
            for cfg_el in cp_root.iter("configuration"):
                cname = (cfg_el.attrib.get("name") or "").strip()
                if cname and cname not in build_dirs and cname.lower() != "src":
                    build_dirs.append(cname)
            for bld_el in cp_root.iter("builder"):
                bpath = (bld_el.attrib.get("buildPath") or "").replace("\\", "/").strip()
                bbase = os.path.basename(bpath.rstrip("/"))
                if bbase and "${" not in bbase and bbase not in build_dirs and bbase.lower() != "src":
                    build_dirs.append(bbase)
        except Exception:
            pass

    if launch_dir and os.path.isdir(launch_dir):
        try:
            for entry in sorted(os.listdir(launch_dir)):
                if entry.startswith(".") or entry.lower() == "src" or entry in build_dirs:
                    continue
                full_d = os.path.join(launch_dir, entry)
                if os.path.isdir(full_d):
                    if any(
                        k in entry.lower()
                        for k in ("debug", "release", "lim", "ddr", "envm", "ram", "miv", "tcm", "sram", "lsram", "xip")
                    ):
                        build_dirs.append(entry)
        except OSError:
            pass

    for src_key, raw_p in raw_candidates:
        cleaned = raw_p.strip().strip('"').replace("\\", "/")
        if not cleaned:
            continue

        # Direct path without Eclipse macros
        if "${" not in cleaned:
            cand = cleaned if os.path.isabs(cleaned) else os.path.normpath(os.path.join(launch_dir, cleaned))
            if os.path.isfile(cand):
                return cand, f"Resolved from {src_key}", True

            # Handle cloned/renamed Eclipse projects (e.g. PROGRAM_NAME="Debug/mpfs-hal-ddr-demo.elf"
            # inside folder "mpfs_an4723_v2024p2_df" where "Debug/mpfs_an4723_v2024p2_df.elf" exists!)
            sub_dir = os.path.dirname(cleaned)
            check_dir = os.path.normpath(os.path.join(launch_dir, sub_dir)) if sub_dir else launch_dir
            if os.path.isdir(check_dir):
                if proj_folder_name:
                    renamed_cand = os.path.join(check_dir, f"{proj_folder_name}.elf")
                    if os.path.isfile(renamed_cand):
                        return (
                            os.path.normpath(renamed_cand),
                            f"Auto-matched project binary in '{sub_dir or '.'}/' (launch template named '{os.path.basename(cleaned)}')",
                            True,
                        )
                elfs_in_sub = sorted(
                    glob.glob(os.path.join(check_dir, "*.elf")),
                    key=lambda p: os.path.getmtime(p),
                    reverse=True,
                )
                if len(elfs_in_sub) == 1 or (elfs_in_sub and auto_build_cfg):
                    return (
                        os.path.normpath(elfs_in_sub[0]),
                        f"Found built .elf in '{sub_dir or '.'}/'",
                        True,
                    )

        # Expand Eclipse `${config_name:...}/foo.elf` or `${project_loc}/...` across build subfolders
        elf_base = os.path.basename(cleaned)
        for bdir in build_dirs:
            cand_exact = os.path.normpath(os.path.join(launch_dir, bdir, elf_base))
            if os.path.isfile(cand_exact):
                return cand_exact, f"Expanded ${{config_name}} -> '{bdir}/{elf_base}'", True
            if proj_folder_name:
                cand_proj = os.path.normpath(os.path.join(launch_dir, bdir, f"{proj_folder_name}.elf"))
                if os.path.isfile(cand_proj):
                    return cand_proj, f"Found project binary '{bdir}/{proj_folder_name}.elf'", True

    # Final fallback: search any build subfolder inside launch_dir for newest *.elf
    if launch_dir and os.path.isdir(launch_dir):
        for bdir in build_dirs:
            elfs = sorted(
                glob.glob(os.path.join(launch_dir, bdir, "*.elf")),
                key=lambda p: os.path.getmtime(p),
                reverse=True,
            )
            if elfs:
                rel_b = os.path.relpath(elfs[0], launch_dir)
                return os.path.normpath(elfs[0]), f"Auto-discovered built binary '{rel_b}'", True

    fallback_hint = raw_candidates[0][1] if raw_candidates else ""
    return fallback_hint, "ELF binary not built on disk yet (compile project or Browse to .elf)", False


_RENODE_MONITOR_PREFIXES = (
    "loglevel ",
    "sysbus.",
    "machine ",
    "emulation ",
    "include @",
    "path add ",
    "start",
    "pause",
)


def _translate_gdb_commands(raw_cmds: str, strip_renode: bool = False) -> dict:
    """
    Translates SoftConsole GDB startup/restart commands into OpenOCD actions:
      - `thread apply all set $pc=<sym_or_hex>` -> pc_mode='all_harts_start', pc_symbol=<sym_or_hex>
      - `set $pc=<sym_or_hex>`                  -> pc_mode='active_hart_start', pc_symbol=<sym_or_hex>
      - `monitor <tcl_cmd>`                     -> forwarded to OpenOCD TCL (unless Renode-only command)
      - GDB-only client settings (`set mem ...`, `set architecture ...`, `file ...`) -> noted & skipped safely
    """
    pc_mode = None
    pc_symbol = "_start"
    tcl_cmds = []
    skipped_gdb = []
    stripped_renode_cmds = []

    for raw_ln in (raw_cmds or "").splitlines():
        ln = raw_ln.strip()
        if not ln or ln.startswith("#"):
            continue

        m_all_pc = re.match(
            r"^thread\s+apply\s+all\s+set\s+\$pc\s*=\s*([a-zA-Z0-9_.$]+)\s*$",
            ln,
            re.IGNORECASE,
        )
        if m_all_pc:
            pc_mode = "all_harts_start"
            pc_symbol = m_all_pc.group(1).strip()
            continue

        m_one_pc = re.match(r"^set\s+\$pc\s*=\s*([a-zA-Z0-9_.$]+)\s*$", ln, re.IGNORECASE)
        if m_one_pc:
            pc_mode = "active_hart_start"
            pc_symbol = m_one_pc.group(1).strip()
            continue

        m_mon = re.match(r"^(?:monitor|mon)\s+(.+)$", ln, re.IGNORECASE)
        if m_mon:
            mon_body = m_mon.group(1).strip()
            low_mon = mon_body.lower()
            if strip_renode or low_mon.startswith(_RENODE_MONITOR_PREFIXES):
                stripped_renode_cmds.append(mon_body)
            else:
                tcl_cmds.append(mon_body)
            continue

        skipped_gdb.append(ln)

    return {
        "pc_mode": pc_mode,
        "pc_symbol": pc_symbol,
        "tcl_cmds": "; ".join(tcl_cmds),
        "skipped_gdb_cmds": skipped_gdb,
        "stripped_renode_cmds": stripped_renode_cmds,
    }


def parse_softconsole_launch_file(filepath: str, current_ocd_exe: str = "") -> dict:
    """
    Parses a Microchip SoftConsole / Eclipse Embedded CDT `.launch` XML file and returns
    a structured dictionary ready to populate the GUI and OpenOCD launch/reset engine.
    """
    if not filepath or not os.path.isfile(filepath):
        return {"ok": False, "error": f"Launch file not found: {filepath!r}"}

    try:
        tree = ET.parse(filepath)
        root = tree.getroot()
    except Exception as exc:
        return {"ok": False, "error": f"Invalid XML in .launch file: {exc}"}

    if root.tag != "launchConfiguration":
        return {"ok": False, "error": f"Expected <launchConfiguration> root XML tag, found <{root.tag}>."}

    launch_cfg_type = (root.attrib.get("type") or "").strip()
    if launch_cfg_type and "openocd" not in launch_cfg_type.lower() and "gdbjtag" not in launch_cfg_type.lower():
        return {
            "ok": False,
            "error": (
                f"Unsupported Eclipse launch type '{launch_cfg_type}' (e.g. Renode External Tool or Launch Group). "
                "Please select an OpenOCD hardware '.launch' file (such as '... hw debug.launch' or '... hw attach.launch')."
            ),
        }

    attrs = {}
    for elem in root:
        key = elem.attrib.get("key", "")
        if not key:
            continue
        if elem.tag == "booleanAttribute":
            attrs[key] = elem.attrib.get("value", "false").strip().lower() == "true"
        elif elem.tag == "intAttribute":
            try:
                attrs[key] = int(elem.attrib.get("value", "0"))
            except ValueError:
                attrs[key] = 0
        elif elem.tag == "stringAttribute":
            attrs[key] = elem.attrib.get("value", "")

    def _ocd_attr(short_key: str, default=None):
        for pfx in _OPENOCD_ATTR_PREFIXES:
            full_k = pfx + short_key
            if full_k in attrs:
                return attrs[full_k]
        return default

    def _core_attr(short_key: str, default=None):
        return attrs.get(_GDBJTAG_CORE_PREFIX + short_key, default)

    def _cdt_attr(short_key: str, default=None):
        return attrs.get(_CDT_LAUNCH_PREFIX + short_key, default)

    launch_abs = os.path.abspath(filepath)
    launch_dir = os.path.dirname(launch_abs)
    launch_name = os.path.splitext(os.path.basename(launch_abs))[0]

    # 1. OpenOCD server binary, .cfg script, extra Tcl commands & JTAG speed
    raw_ocd_exe = str(_ocd_attr("gdbServerExecutable", "") or "").strip()
    if raw_ocd_exe and "${" not in raw_ocd_exe and os.path.isfile(raw_ocd_exe):
        resolved_ocd_exe = os.path.normpath(raw_ocd_exe)
        ocd_exe_src = ".launch explicit path"
    else:
        resolved_ocd_exe, ocd_exe_src = _discover_softconsole_openocd_exe(current_ocd_exe)

    raw_ocd_other = str(_ocd_attr("gdbServerOther", "") or "")
    ocd_parsed = _parse_gdb_server_other(raw_ocd_other, resolved_ocd_exe, launch_dir)

    tcl_port_raw = _ocd_attr("gdbServerTclPortNumber", 6666)
    try:
        tcl_port = int(str(tcl_port_raw).strip() or "6666")
    except ValueError:
        tcl_port = 6666

    # 2. Symbols & Executable (.elf)
    load_image = bool(_core_attr("loadImage", False))
    load_symbols = bool(_core_attr("loadSymbols", True))
    use_file_img = bool(_core_attr("useFileForImage", False))
    img_file = str(_core_attr("imageFileName", "") or "").strip()
    img_offset = str(_core_attr("imageOffset", "") or "").strip()
    use_file_sym = bool(_core_attr("useFileForSymbols", False))
    sym_file = str(_core_attr("symbolsFileName", "") or "").strip()
    sym_offset = str(_core_attr("symbolsOffset", "") or "").strip()
    program_name = str(_cdt_attr("PROGRAM_NAME", "") or "").strip()
    project_attr = str(_cdt_attr("PROJECT_ATTR", "") or "").strip()
    auto_build_cfg = bool(_cdt_attr("PROJECT_BUILD_CONFIG_AUTO_ATTR", False))
    gdb_client_cmds = str(_ocd_attr("gdbClientOtherCommands", "") or "")

    resolved_elf, elf_note, elf_exists = _resolve_project_elf_path(
        launch_dir=launch_dir,
        program_name=program_name,
        project_attr=project_attr,
        use_file_img=use_file_img,
        img_file=img_file,
        use_file_sym=use_file_sym,
        sym_file=sym_file,
        gdb_client_cmds=gdb_client_cmds,
        auto_build_cfg=auto_build_cfg,
    )

    # 3. Initialization Commands (Phase 1) & Renode simulator detection
    do_start_gdb_server = bool(_ocd_attr("doStartGdbServer", True))
    raw_other_init = str(_ocd_attr("otherInitCommands", "") or "").strip()
    raw_other_run = str(_ocd_attr("otherRunCommands", "") or "").strip()

    is_renode_launch = (not do_start_gdb_server) and (
        "renode" in launch_name.lower()
        or "sysbus." in raw_other_init.lower()
        or "loglevel " in raw_other_init.lower()
    )

    do_first_reset = bool(_ocd_attr("doFirstReset", False))
    first_reset_type = str(_ocd_attr("firstResetType", "init") or "init").strip().lower()
    if first_reset_type not in ("init", "halt", "run"):
        first_reset_type = "init"
    init_trans = _translate_gdb_commands(raw_other_init, strip_renode=is_renode_launch)
    enable_semihosting = bool(_ocd_attr("enableSemihosting", False))
    debug_in_ram = bool(_ocd_attr("doDebugInRam", False))

    # 4. Run / Restart Commands (Phase 2)
    do_second_reset = bool(_ocd_attr("doSecondReset", False))
    second_reset_type = str(_ocd_attr("secondResetType", "") or "").strip().lower()
    if second_reset_type not in ("init", "halt", "run"):
        second_reset_type = "init"

    run_trans = _translate_gdb_commands(raw_other_run, strip_renode=is_renode_launch)

    set_pc_reg = bool(_core_attr("setPcRegister", False))
    pc_reg_hex = str(_core_attr("pcRegister", "") or "").strip()
    if pc_reg_hex and not pc_reg_hex.lower().startswith("0x"):
        if re.fullmatch(r"[0-9a-fA-F]+", pc_reg_hex):
            pc_reg_hex = "0x" + pc_reg_hex

    set_stop_at = bool(_core_attr("setStopAt", False))
    stop_at_sym = str(_core_attr("stopAt", "") or "").strip()

    # In GNU MCU Eclipse OpenOCD plugin, `doContinue` is the OpenOCD Startup tab's Continue checkbox
    if _ocd_attr("doContinue", None) is not None:
        do_continue = bool(_ocd_attr("doContinue", False))
    else:
        do_continue = bool(_core_attr("setResume", False))

    if run_trans["pc_mode"]:
        pc_mode = run_trans["pc_mode"]
        pc_symbol = run_trans["pc_symbol"]
    elif load_image:
        pc_mode = "active_hart_start"
        pc_symbol = "_start"
    else:
        pc_mode = "none"
        pc_symbol = "_start"

    is_passive_attach = (
        not load_image
        and not do_first_reset
        and not do_second_reset
        and pc_mode == "none"
        and not set_pc_reg
    )

    profile = default_launch_profile()
    profile.update(
        {
            "launch_filepath": launch_abs,
            "launch_name": launch_name,
            "do_first_reset": do_first_reset,
            "first_reset_type": first_reset_type,
            "other_init_tcl": init_trans["tcl_cmds"],
            "raw_other_init_cmds": raw_other_init,
            "enable_semihosting": enable_semihosting,
            "load_symbols": load_symbols,
            "load_executable": load_image,
            "elf_path": resolved_elf,
            "symbols_offset": sym_offset,
            "executable_offset": img_offset,
            "debug_in_ram": debug_in_ram,
            "do_second_reset": do_second_reset,
            "second_reset_type": second_reset_type,
            "pc_mode": pc_mode,
            "pc_symbol": pc_symbol,
            "set_pc_register": set_pc_reg,
            "pc_register_hex": pc_reg_hex,
            "other_run_tcl": run_trans["tcl_cmds"],
            "raw_other_run_cmds": raw_other_run,
            "set_stop_at": set_stop_at,
            "stop_at": stop_at_sym or "main",
            "do_continue": do_continue,
        }
    )

    notes = []
    if is_renode_launch:
        notes.append(
            "⚠ Detected Renode Simulator .launch (doStartGdbServer=false); stripped Renode-only monitor commands. "
            "For FPGA JTAG hardware, prefer '... hw debug.launch' or '... hw attach.launch'."
        )
    elif not do_start_gdb_server:
        notes.append("Note: doStartGdbServer=false in .launch (expects external OpenOCD / GDB server already running).")
    if tcl_port != 6666:
        notes.append(f"Note: .launch specifies OpenOCD TCL port {tcl_port} (dashboard default is 6666).")
    if enable_semihosting:
        notes.append("Note: Semihosting was enabled in .launch (requires GDB; ignored in direct OpenOCD TCL mode).")
    if sym_offset or img_offset:
        notes.append(
            f"Note: Symbol/Image hex offset ({sym_offset or img_offset}) specified in .launch — verify LMA alignment."
        )
    if is_passive_attach:
        notes.append("Detected Attach-Only .launch configuration (no reset, no RAM download).")

    return {
        "ok": True,
        "launch_filepath": launch_abs,
        "launch_name": launch_name,
        "is_passive_attach": is_passive_attach,
        "is_renode_launch": is_renode_launch,
        "ocd_exe_path": resolved_ocd_exe,
        "ocd_exe_source": ocd_exe_src,
        "ocd_cfg_path": ocd_parsed["cfg_path"],
        "extra_ocd_cmds": ocd_parsed["extra_cmds"],
        "jtag_speed_khz": ocd_parsed["jtag_speed_khz"],
        "tcl_port": tcl_port,
        "elf_path": resolved_elf,
        "elf_exists": elf_exists,
        "elf_note": elf_note,
        "profile": profile,
        "notes": notes,
    }


def inspect_cfg_reset_quirks(cfg_path: str, extra_cmds: str = "") -> dict:
    """
    Checks whether the selected OpenOCD .cfg uses Microchip's `microsemi-riscv.cfg`
    (which stubs `proc init_reset` and sets `reg pc 0` in `init_regs`) and/or `target smp`.
    """
    cfg_low = (cfg_path or "").replace("\\", "/").lower()
    is_microsemi_cfg = "microsemi-riscv.cfg" in cfg_low
    is_mpfs = bool(re.search(r"\bset\s+DEVICE\s+(?:MPFS|G5SOC)", extra_cmds or "", re.IGNORECASE))
    has_empty_init_reset = is_microsemi_cfg
    has_pc_zero_init_regs = is_microsemi_cfg

    if cfg_path and os.path.isfile(cfg_path) and not is_microsemi_cfg:
        try:
            with open(cfg_path, "r", encoding="utf-8", errors="ignore") as f:
                txt = f.read()
            if "microsemi-riscv.cfg" in txt.lower():
                is_microsemi_cfg = True
                has_empty_init_reset = True
                has_pc_zero_init_regs = True
            if re.search(r"proc\s+init_regs\s*\{\}\s*\{\s*reg\s+pc\s+0\b", txt):
                has_pc_zero_init_regs = True
        except OSError:
            pass

    is_miv = bool(is_microsemi_cfg and not is_mpfs)

    return {
        "is_microsemi_cfg": is_microsemi_cfg,
        "is_mpfs": is_mpfs,
        "is_miv": is_miv,
        "has_empty_init_reset": has_empty_init_reset,
        "has_pc_zero_init_regs": has_pc_zero_init_regs,
    }


def resolve_pc_target_address(
    pc_spec: str,
    elf_info: dict = None,
    func_symbols: dict = None,
    symbol_table: dict = None,
) -> tuple:
    """
    Resolves `_start`, a C function name, or a `0x...` hex address to `(addr_int, label_str, err_or_None)`.
    """
    spec = (pc_spec or "").strip()
    if not spec:
        spec = "_start"

    if re.fullmatch(r"0[xX][0-9a-fA-F]+", spec):
        val = int(spec, 16)
        return val, f"0x{val:08X}", None

    # Check symbol dictionaries first
    for tbl in (func_symbols, (elf_info or {}).get("func_symbols"), symbol_table):
        if tbl and spec in tbl:
            try:
                val = int(tbl[spec], 16)
                return val, f"{spec} (0x{val:08X})", None
            except ValueError:
                pass

    # `_start` fallback to ELF header `entry_pc` (`e_entry`)
    if spec in ("_start", "__start", "entry") and elf_info and elf_info.get("entry_pc") is not None:
        val = int(elf_info["entry_pc"])
        return val, f"{spec} / Entry PC (0x{val:08X})", None

    if elf_info and elf_info.get("entry_pc") is not None and not func_symbols and not symbol_table:
        val = int(elf_info["entry_pc"])
        return val, f"Entry PC (0x{val:08X})", None

    return None, "", (
        f"Cannot resolve restart address '{spec}' — load your .elf (or .map) file in SYMBOLS first, "
        "or enter an explicit 0x hex PC in the SoftConsole Launch / Reset configuration."
    )


def set_pc_across_openocd_targets(ocd, pc_int: int, all_harts: bool, preferred_restore_hart: str = "") -> tuple:
    """
    Sets `reg pc 0x<pc_int>` either on all discovered OpenOCD targets (`thread apply all set $pc=...`)
    or only on the currently active target, then restores `preferred_restore_hart` (or previous target).
    Returns (updated_harts_list, active_hart_after).
    """
    from core.ocd_backend import _is_ocd_target_error

    cur_before = (ocd.send("target current") or "").strip()
    if _is_ocd_target_error(cur_before):
        cur_before = ""

    updated = []
    if all_harts:
        raw_names = (ocd.send("target names") or "").strip()
        names = [t for t in raw_names.split() if t] if (raw_names and not _is_ocd_target_error(raw_names)) else []
        if len(names) > 1:
            for t_name in names:
                sw_resp = ocd.send(f"targets {{{t_name}}}")
                if not _is_ocd_target_error(sw_resp):
                    st = (ocd.send("[target current] curstate") or "").strip().lower()
                    if "halted" not in st:
                        ocd.send("halt; wait_halt 800")
                    ocd.send(f"reg pc 0x{pc_int:08X}")
                    updated.append(t_name)
            restore = preferred_restore_hart or cur_before or names[0]
            if restore in names:
                ocd.send(f"targets {{{restore}}}")
                return updated, restore
            return updated, (names[0] if names else cur_before)

    # Single-target or single-hart path
    ocd.send(f"reg pc 0x{pc_int:08X}")
    active_lbl = cur_before or preferred_restore_hart or "target"
    updated.append(active_lbl)
    return updated, active_lbl


def execute_target_reset_or_restart(
    reset_mode: str,
    elf_info: dict = None,
    func_symbols: dict = None,
    symbol_table: dict = None,
    launch_profile: dict = None,
) -> dict:
    """
    Executes one of the 6 explicit Reset / Soft-Restart modes over OpenOCD port 6666
    and reads back the resulting hart state and Program Counter (`PC`) for transparent feedback.
    """
    from core.ocd_backend import (
        OpenOCDSession,
        _is_ocd_target_error,
        clear_all_ocd_triggers,
        get_effective_target_hart,
        get_requested_target_hart,
        probe_openocd_targets,
        read_riscv_pc,
    )

    prof = launch_profile or default_launch_profile()
    notes = []

    # Pre-validate PC target before touching hardware when doing a PC Soft-Restart
    need_pc_target = reset_mode in (
        RESET_MODE_RESTART_ALL_HARTS,
        RESET_MODE_RESTART_ACTIVE_HART,
    ) or (
        reset_mode == RESET_MODE_LAUNCH_PROFILE
        and (prof.get("set_pc_register") or prof.get("pc_mode") in ("all_harts_start", "active_hart_start"))
    )

    target_pc_int = None
    target_pc_label = ""
    if need_pc_target:
        if reset_mode == RESET_MODE_LAUNCH_PROFILE and prof.get("set_pc_register") and prof.get("pc_register_hex"):
            pc_spec = prof["pc_register_hex"]
        elif reset_mode == RESET_MODE_LAUNCH_PROFILE:
            pc_spec = prof.get("pc_symbol") or "_start"
        else:
            pc_spec = "_start"

        target_pc_int, target_pc_label, pc_err = resolve_pc_target_address(
            pc_spec, elf_info=elf_info, func_symbols=func_symbols, symbol_table=symbol_table
        )
        if target_pc_int is None:
            return {"ok": False, "error": pc_err}

    with OpenOCDSession(timeout=15.0) as ocd:
        active_hart = (ocd.send("target current") or "").strip()
        if _is_ocd_target_error(active_hart) or not active_hart:
            active_hart = get_effective_target_hart() or "target"

        # 1. Always disarm stale hardware triggers before resetting/restarting
        st_before = (ocd.send("[target current] curstate") or "").strip().lower()
        if reset_mode in (RESET_MODE_RESTART_ALL_HARTS, RESET_MODE_RESTART_ACTIVE_HART, RESET_MODE_LAUNCH_PROFILE):
            if "halted" not in st_before:
                ocd.send("halt; wait_halt 1000")
        clear_all_ocd_triggers(ocd)

        # 2A. Pure Hardware Reset Modes (`reset init` / `reset halt` / `reset run`)
        if reset_mode in (RESET_MODE_HW_INIT, RESET_MODE_HW_HALT, RESET_MODE_HW_RUN):
            ocd_cmd = (
                "reset init"
                if reset_mode == RESET_MODE_HW_INIT
                else ("reset halt" if reset_mode == RESET_MODE_HW_HALT else "reset run")
            )
            rst_out = (ocd.send(ocd_cmd) or "").strip()
            if rst_out:
                notes.append(f"OpenOCD '{ocd_cmd}': {rst_out.splitlines()[0]}")
            probe_res = probe_openocd_targets(ocd=ocd, emit_event=False)
            st_after = (ocd.send("[target current] curstate") or "").strip().lower()
            is_halted = "halted" in st_after
            pc_after = read_riscv_pc(ocd) if is_halted else None
            return {
                "ok": True,
                "action": ocd_cmd,
                "active_hart": active_hart,
                "updated_harts": [active_hart],
                "halted": is_halted,
                "pc_after": pc_after,
                "bp_armed": False,
                "halt_sym": f"0x{pc_after:08X}" if pc_after is not None else "",
                "halt_addr": f"0x{pc_after:08X}" if pc_after is not None else "",
                "probe_res": probe_res,
                "notes": notes,
            }

        # 2B. SoftConsole Restart Profile OR Direct Soft Restart @ _start
        if reset_mode == RESET_MODE_LAUNCH_PROFILE and prof.get("do_second_reset"):
            sec_type = prof.get("second_reset_type") or "init"
            if sec_type not in ("init", "halt", "run"):
                sec_type = "init"
            ocd.send(f"reset {sec_type}")
            notes.append(f"Executed pre-restart 'reset {sec_type}'.")
            st_mid = (ocd.send("[target current] curstate") or "").strip().lower()
            if "halted" not in st_mid:
                ocd.send("halt; wait_halt 1000")

        if reset_mode == RESET_MODE_LAUNCH_PROFILE and prof.get("other_run_tcl"):
            ocd.send(prof["other_run_tcl"])
            notes.append(f"Executed extra restart Tcl: {prof['other_run_tcl']}")

        # On PolarFire SoC Auto mode (`mpfs.hart4_u54_4`), prefer restoring `hart0_e51` on all-hart restart
        restore_hart = active_hart
        if get_requested_target_hart() == "auto" and "u54_" in active_hart.lower():
            raw_names = (ocd.send("target names") or "").strip()
            for t in raw_names.split():
                if "e51" in t.lower() or "hart0" in t.lower():
                    restore_hart = t
                    break

        updated_harts = [active_hart]
        if target_pc_int is not None:
            all_harts = (
                reset_mode == RESET_MODE_RESTART_ALL_HARTS
                or (reset_mode == RESET_MODE_LAUNCH_PROFILE and prof.get("pc_mode") == "all_harts_start")
            )
            updated_harts, active_hart = set_pc_across_openocd_targets(
                ocd, target_pc_int, all_harts=all_harts, preferred_restore_hart=restore_hart
            )

        # Optional Breakpoint (`Set breakpoint at: e51 / main`) & `Continue` handling
        want_bp = reset_mode == RESET_MODE_LAUNCH_PROFILE and bool(prof.get("set_stop_at")) and bool(prof.get("stop_at"))
        do_continue = True if reset_mode != RESET_MODE_LAUNCH_PROFILE else bool(prof.get("do_continue", True))

        bp_armed = False
        bp_sym = ""
        bp_addr_int = None
        if want_bp:
            bp_sym = prof["stop_at"].strip()
            bp_addr_int, _, bp_err = resolve_pc_target_address(
                bp_sym, elf_info=elf_info, func_symbols=func_symbols, symbol_table=symbol_table
            )
            if bp_addr_int is not None:
                bp_resp = (ocd.send(f"bp 0x{bp_addr_int:08X} 2 hw") or "").lower()
                if any(err in bp_resp for err in ("error", "can't add", "failed", "resource")):
                    notes.append(f"Could not arm hw trigger at '{bp_sym}' ({bp_resp.strip()}).")
                else:
                    bp_armed = True
            elif bp_err:
                notes.append(f"Stop-at symbol '{bp_sym}' not found in loaded symbols; skipped breakpoint.")

        if not do_continue:
            # Leave target HALTED at `_start` (with optional breakpoint armed at `e51` / `main`)
            probe_res = probe_openocd_targets(ocd=ocd, emit_event=False)
            pc_now = read_riscv_pc(ocd)
            return {
                "ok": True,
                "action": f"Soft Restart ({target_pc_label or 'halted'}, Continue=OFF)",
                "active_hart": active_hart,
                "updated_harts": updated_harts,
                "halted": True,
                "pc_after": pc_now,
                "bp_armed": bp_armed,
                "halt_sym": bp_sym if bp_armed else "_start",
                "halt_addr": f"0x{bp_addr_int:08X}" if (bp_armed and bp_addr_int is not None) else f"0x{pc_now:08X}",
                "probe_res": probe_res,
                "notes": notes,
            }

        # `do_continue == True`: Resume execution!
        if bp_armed and bp_addr_int is not None and target_pc_int == bp_addr_int:
            probe_res = probe_openocd_targets(ocd=ocd, emit_event=False)
            return {
                "ok": True,
                "action": f"Halted @ {bp_sym} (0x{bp_addr_int:08X})",
                "active_hart": active_hart,
                "updated_harts": updated_harts,
                "halted": True,
                "pc_after": bp_addr_int,
                "bp_armed": True,
                "halt_sym": bp_sym,
                "halt_addr": f"0x{bp_addr_int:08X}",
                "probe_res": probe_res,
                "notes": notes,
            }

        ocd.send("resume")
        if bp_armed and bp_addr_int is not None:
            # Wait briefly (up to 2.0s) to see if startup hits `e51` / `main` immediately
            deadline = time.monotonic() + 2.0
            hit_bp = False
            while time.monotonic() < deadline:
                st = (ocd.send("[target current] curstate") or "").strip().lower()
                if "halted" in st:
                    hit_bp = True
                    break
                time.sleep(0.025)
            probe_res = probe_openocd_targets(ocd=ocd, emit_event=False)
            pc_now = read_riscv_pc(ocd) if hit_bp else None
            early_trap = bool(hit_bp and pc_now is not None and abs(pc_now - bp_addr_int) > 4)
            if early_trap:
                notes.append(
                    f"Target halted early at PC=0x{pc_now:08X} before reaching '{bp_sym}' (0x{bp_addr_int:08X}) — "
                    "check for startup ebreak/trap (e.g. Mi-V mtvec / linker address or RVC mismatch)."
                )
            return {
                "ok": True,
                "action": (
                    f"Soft Restart -> Early Halt @ 0x{pc_now:08X} (before {bp_sym})"
                    if early_trap
                    else f"Soft Restart -> {'Hit ' + bp_sym if hit_bp else 'Running (bp @ ' + bp_sym + ' armed)'}"
                ),
                "active_hart": active_hart,
                "updated_harts": updated_harts,
                "halted": hit_bp,
                "pc_after": pc_now,
                "bp_armed": True,
                "halt_sym": bp_sym,
                "halt_addr": f"0x{bp_addr_int:08X}",
                "probe_res": probe_res,
                "notes": notes,
            }

        probe_res = probe_openocd_targets(ocd=ocd, emit_event=False)
        return {
            "ok": True,
            "action": f"Soft Restart @ {target_pc_label} ({len(updated_harts)} hart(s) resumed)",
            "active_hart": active_hart,
            "updated_harts": updated_harts,
            "halted": False,
            "pc_after": None,
            "bp_armed": False,
            "halt_sym": "",
            "halt_addr": "",
            "probe_res": probe_res,
            "notes": notes,
        }
