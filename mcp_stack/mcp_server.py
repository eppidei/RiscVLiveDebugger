# mcp_server.py
"""
Headless MCP (Model Context Protocol) server entry point for the RISC-V Live Tuner & Telemetry Debugger.

Exposes the 11 v1 tools over `stdio` transport (official Python `mcp`/`fastmcp` SDK if installed,
with automatic fallback to a zero-dependency stdlib JSON-RPC 2.0 `stdio` server).

Supports:
  - JSON server configuration file (`--config <path>`, `RISCV_MCP_CONFIG`, or auto-discovered
    `mcp_server_config.json` in CWD / script directory) with named board `--profile` presets
    and inline `write_policy` blocks
  - Global target hart discovery & graceful fallback (`--target-hart`)
  - Pre-CFG OpenOCD arguments (`--extra-ocd-cmds`, e.g. `set DEVICE MPFS`)
  - Pre-start JTAG clock speed overrides (`--jtag-speed-khz`)
"""
from __future__ import annotations

import argparse
import inspect
import json
import os
import sys
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple, Union

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from mcp_stack.mcp_core import HeadlessDebuggerCore
from mcp_stack.mcp_extensions import (
    DEFAULT_LOCAL_EXTENSIONS_DIRNAME,
    ExtensionToolAPI,
    infer_json_schema_from_callable,
    load_user_extensions,
)
from mcp_stack.mcp_support import (
    SERVER_NAME,
    SERVER_VERSION,
    ValidVarType,
    WritePolicy,
    _parse_numeric_or_hex_input,
    json_safe,
    log_stderr,
)

__all__ = [
    "DEFAULT_CONFIG_FILENAME",
    "DEFAULT_LOCAL_EXTENSIONS_DIRNAME",
    "SERVER_NAME",
    "SERVER_VERSION",
    "WritePolicy",
    "HeadlessDebuggerCore",
    "ExtensionToolAPI",
    "StdlibStdioMCPServer",
    "build_tool_registry",
    "create_core_from_args",
    "infer_json_schema_from_callable",
    "load_server_config_file",
    "load_user_extensions",
    "main",
]

DEFAULT_CONFIG_FILENAME = "mcp_server_config.json"

_KNOWN_CONFIG_KEYS = {
    "$schema",
    "_comment",
    "description",
    "active_profile",
    "profiles",
    "ocd_host",
    "ocd_port",
    "target_hart",
    "ocd_exe",
    "ocd_exe_path",
    "ocd_cfg",
    "ocd_cfg_path",
    "extra_ocd_cmds",
    "jtag_speed_khz",
    "jtag_speed",
    "auto_start_openocd",
    "auto_start_ocd",
    "launch",
    "launch_path",
    "elf",
    "elf_path",
    "map",
    "map_path",
    "lst",
    "lst_path",
    "source_roots",
    "source_root",
    "extensions",
    "extension",
    "extension_paths",
    "disable_extensions",
    "no_extensions",
    "allow_writes",
    "read_only",
    "policy",
    "policy_path",
    "write_policy",
    "context_snapshot",
    "context_snapshot_path",
    "stdlib_stdio",
}


# =========================================================================
# SERVER CONFIGURATION FILE LOADER & PRECEDENCE RESOLVER
# =========================================================================

def _parse_env_bool(var_name: str) -> Optional[bool]:
    raw = os.environ.get(var_name)
    if raw is None or not raw.strip():
        return None
    low = raw.strip().lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    log_stderr(f"WARNING: Ignoring invalid boolean env {var_name}={raw!r} (expected 1/0/true/false).")
    return None


def _resolve_cfg_path_value(
    raw_val: Optional[str],
    base_dir: str,
    is_exe: bool = False,
) -> Optional[str]:
    if raw_val is None:
        return None
    expanded = os.path.expandvars(os.path.expanduser(str(raw_val).strip()))
    if not expanded:
        return None
    if os.path.isabs(expanded):
        return os.path.abspath(expanded)
    if is_exe and ("/" not in expanded) and ("\\" not in expanded):
        local_cand = os.path.join(base_dir, expanded)
        if os.path.isfile(local_cand):
            return os.path.abspath(local_cand)
        return expanded  # Preserve bare executable name (e.g. 'openocd') for PATH lookup
    return os.path.abspath(os.path.join(base_dir, expanded))


def _apply_inline_write_policy(
    policy: WritePolicy,
    wp_cfg: Dict[str, Any],
    allow_writes_flag: bool,
    source_label: str,
) -> None:
    """Populates a WritePolicy instance from an inline `write_policy` block in mcp_server_config.json."""
    policy.policy_path = source_label
    policy.load_error = None
    policy.writes_enabled = bool(allow_writes_flag)
    policy.require_allowlist = False
    policy.allowed_symbols = []
    policy.denied_symbols = []
    policy.allowed_address_ranges = []
    policy.clamps = {}

    try:
        if not isinstance(wp_cfg, dict):
            raise ValueError("write_policy must be a JSON object.")

        if "writes_enabled" in wp_cfg:
            policy.writes_enabled = bool(allow_writes_flag or wp_cfg["writes_enabled"])
        policy.require_allowlist = bool(wp_cfg.get("require_allowlist", False))
        policy.allowed_symbols = [str(s).strip() for s in wp_cfg.get("allowed_symbols", []) if str(s).strip()]
        policy.denied_symbols = [str(s).strip() for s in wp_cfg.get("denied_symbols", []) if str(s).strip()]

        for rng in wp_cfg.get("allowed_address_ranges", []):
            if isinstance(rng, (list, tuple)) and len(rng) == 2:
                lo, hi = int(str(rng[0]), 0), int(str(rng[1]), 0)
                policy.allowed_address_ranges.append((min(lo, hi), max(lo, hi)))
            elif isinstance(rng, dict) and "start" in rng and "end" in rng:
                lo, hi = int(str(rng["start"]), 0), int(str(rng["end"]), 0)
                policy.allowed_address_ranges.append((min(lo, hi), max(lo, hi)))

        raw_clamps = wp_cfg.get("clamps", {})
        if isinstance(raw_clamps, dict):
            for pat, rule in raw_clamps.items():
                if isinstance(rule, (list, tuple)) and len(rule) == 2:
                    policy.clamps[str(pat)] = {
                        "min": _parse_numeric_or_hex_input(rule[0]) if rule[0] is not None else None,
                        "max": _parse_numeric_or_hex_input(rule[1]) if rule[1] is not None else None,
                        "action": "clamp",
                    }
                elif isinstance(rule, dict):
                    policy.clamps[str(pat)] = {
                        "min": _parse_numeric_or_hex_input(rule["min"]) if rule.get("min") is not None else None,
                        "max": _parse_numeric_or_hex_input(rule["max"]) if rule.get("max") is not None else None,
                        "action": str(rule.get("action", "clamp")).lower(),
                    }
    except Exception as e:
        policy.load_error = f"Failed to parse inline write_policy in '{source_label}': {e}"
        policy.writes_enabled = False


def _discover_config_file(
    cli_config: Optional[str],
    no_config: bool = False,
) -> Tuple[Optional[str], str, Optional[str]]:
    """
    Locates the server config JSON file.
    Returns (abs_path_or_None, discovery_mode, error_or_None).
    """
    if no_config:
        return None, "disabled", None

    if cli_config is not None and str(cli_config).strip():
        expanded = os.path.abspath(os.path.expandvars(os.path.expanduser(str(cli_config).strip())))
        if not os.path.isfile(expanded):
            return expanded, "cli", f"Config file specified via --config not found: {expanded!r}"
        return expanded, "cli", None

    env_cfg = os.environ.get("RISCV_MCP_CONFIG")
    if env_cfg and env_cfg.strip():
        expanded = os.path.abspath(os.path.expandvars(os.path.expanduser(env_cfg.strip())))
        if not os.path.isfile(expanded):
            return expanded, "env", f"Config file specified via RISCV_MCP_CONFIG not found: {expanded!r}"
        return expanded, "env", None

    cwd_cand = os.path.abspath(os.path.join(os.getcwd(), DEFAULT_CONFIG_FILENAME))
    if os.path.isfile(cwd_cand):
        return cwd_cand, "auto_cwd", None

    root_cand = os.path.abspath(os.path.join(PROJECT_ROOT, DEFAULT_CONFIG_FILENAME))
    if os.path.isfile(root_cand):
        return root_cand, "auto_project_root", None

    script_dir = os.path.dirname(os.path.abspath(__file__))
    script_cand = os.path.abspath(os.path.join(script_dir, DEFAULT_CONFIG_FILENAME))
    if os.path.isfile(script_cand):
        return script_cand, "auto_script_dir", None

    return None, "none", None


def load_server_config_file(
    config_path: str,
    requested_profile: Optional[str] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Loads and validates a JSON MCP server configuration file (including optional `profiles`).
    Returns (normalized_cfg_dict, config_meta_dict).
    """
    abs_cfg = os.path.abspath(config_path)
    base_dir = os.path.dirname(abs_cfg)
    meta: Dict[str, Any] = {
        "loaded": False,
        "config_path": abs_cfg,
        "active_profile": None,
        "available_profiles": [],
        "warnings": [],
        "error": None,
    }

    try:
        with open(abs_cfg, "r", encoding="utf-8") as f:
            raw_root = json.load(f)
        if not isinstance(raw_root, dict):
            raise ValueError("Root of server config JSON must be an object.")
    except Exception as e:
        meta["error"] = f"Failed to parse server config '{abs_cfg}': {e}"
        return {}, meta

    unknown_top = sorted(k for k in raw_root.keys() if not k.startswith("_") and k not in _KNOWN_CONFIG_KEYS)
    if unknown_top:
        meta["warnings"].append(f"Unknown config key(s) ignored in '{os.path.basename(abs_cfg)}': {unknown_top}")

    profiles_map = raw_root.get("profiles")
    avail_profiles: List[str] = []
    if profiles_map is not None:
        if not isinstance(profiles_map, dict):
            meta["error"] = f"'profiles' in '{abs_cfg}' must be a JSON object mapping profile names to settings."
            return {}, meta
        avail_profiles = sorted(str(k) for k in profiles_map.keys())
    meta["available_profiles"] = avail_profiles

    merged: Dict[str, Any] = {
        k: v for k, v in raw_root.items() if k not in ("profiles", "active_profile", "$schema", "description") and not k.startswith("_")
    }

    chosen_prof = (requested_profile or "").strip() or str(raw_root.get("active_profile") or "").strip() or None
    if chosen_prof:
        if not profiles_map or chosen_prof not in profiles_map:
            meta["error"] = (
                f"Profile '{chosen_prof}' not found in '{abs_cfg}'. "
                f"Available profiles: {avail_profiles or 'none'}"
            )
            return {}, meta
        prof_obj = profiles_map[chosen_prof]
        if not isinstance(prof_obj, dict):
            meta["error"] = f"Profile '{chosen_prof}' in '{abs_cfg}' must be a JSON object."
            return {}, meta
        unknown_prof = sorted(
            k for k in prof_obj.keys()
            if not k.startswith("_") and (k not in _KNOWN_CONFIG_KEYS or k in ("profiles", "active_profile"))
        )
        if unknown_prof:
            meta["warnings"].append(f"Unknown key(s) ignored in profile '{chosen_prof}': {unknown_prof}")
        for pk, pv in prof_obj.items():
            if not pk.startswith("_") and pk not in ("profiles", "active_profile", "$schema", "description"):
                merged[pk] = pv
        meta["active_profile"] = chosen_prof

    def _pick(*keys: str) -> Any:
        for k in keys:
            if k in merged and merged[k] is not None:
                return merged[k]
        return None

    raw_roots: List[str] = []
    if isinstance(merged.get("source_roots"), list):
        raw_roots.extend(str(x) for x in merged["source_roots"] if str(x).strip())
    elif isinstance(merged.get("source_roots"), str) and merged["source_roots"].strip():
        raw_roots.append(merged["source_roots"].strip())
    if isinstance(merged.get("source_root"), str) and merged["source_root"].strip():
        raw_roots.append(merged["source_root"].strip())

    resolved_roots = [
        rp for rp in (_resolve_cfg_path_value(r, base_dir) for r in raw_roots) if rp
    ]

    # Collect extension paths from both root and active profile (additive, deduplicated)
    def _extract_ext_list(container: Dict[str, Any]) -> List[str]:
        out_list: List[str] = []
        for k_ext in ("extensions", "extension_paths", "extension"):
            val = container.get(k_ext)
            if isinstance(val, list):
                out_list.extend(str(x) for x in val if str(x).strip())
            elif isinstance(val, str) and val.strip():
                out_list.append(val.strip())
        return out_list

    raw_exts: List[str] = _extract_ext_list(raw_root)
    if chosen_prof and profiles_map and isinstance(profiles_map.get(chosen_prof), dict):
        raw_exts.extend(_extract_ext_list(profiles_map[chosen_prof]))

    resolved_exts: List[str] = []
    for ext_p in raw_exts:
        rp = _resolve_cfg_path_value(ext_p, base_dir)
        if rp and rp not in resolved_exts:
            resolved_exts.append(rp)

    norm: Dict[str, Any] = {
        "ocd_host": str(merged["ocd_host"]).strip() if merged.get("ocd_host") is not None else None,
        "ocd_port": int(merged["ocd_port"]) if merged.get("ocd_port") is not None else None,
        "target_hart": str(merged["target_hart"]).strip() if merged.get("target_hart") is not None else None,
        "ocd_exe": _resolve_cfg_path_value(_pick("ocd_exe", "ocd_exe_path"), base_dir, is_exe=True),
        "ocd_cfg": _resolve_cfg_path_value(_pick("ocd_cfg", "ocd_cfg_path"), base_dir),
        "extra_ocd_cmds": str(merged["extra_ocd_cmds"]).strip() if merged.get("extra_ocd_cmds") is not None else None,
        "jtag_speed_khz": _pick("jtag_speed_khz", "jtag_speed"),
        "auto_start_openocd": (
            bool(_pick("auto_start_openocd", "auto_start_ocd"))
            if _pick("auto_start_openocd", "auto_start_ocd") is not None
            else None
        ),
        "launch": _resolve_cfg_path_value(_pick("launch", "launch_path"), base_dir),
        "elf": _resolve_cfg_path_value(_pick("elf", "elf_path"), base_dir),
        "map": _resolve_cfg_path_value(_pick("map", "map_path"), base_dir),
        "lst": _resolve_cfg_path_value(_pick("lst", "lst_path"), base_dir),
        "source_roots": resolved_roots,
        "extensions": resolved_exts,
        "disable_extensions": (
            bool(_pick("disable_extensions", "no_extensions"))
            if _pick("disable_extensions", "no_extensions") is not None
            else None
        ),
        "allow_writes": bool(merged["allow_writes"]) if merged.get("allow_writes") is not None else None,
        "read_only": bool(merged["read_only"]) if merged.get("read_only") is not None else None,
        "policy": _resolve_cfg_path_value(_pick("policy", "policy_path"), base_dir),
        "write_policy": merged.get("write_policy"),
        "context_snapshot": _resolve_cfg_path_value(_pick("context_snapshot", "context_snapshot_path"), base_dir),
        "stdlib_stdio": bool(merged["stdlib_stdio"]) if merged.get("stdlib_stdio") is not None else None,
    }

    meta["loaded"] = True
    return norm, meta


def _resolve_startup_settings(args: argparse.Namespace) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Merges CLI args > Environment variables > JSON config file > Built-in defaults.
    """
    cli_cfg = getattr(args, "config", None)
    no_cfg = bool(getattr(args, "no_config", False))
    cli_prof = getattr(args, "profile", None) or (os.environ.get("RISCV_MCP_PROFILE") or "").strip() or None

    cfg_path, disc_mode, disc_err = _discover_config_file(cli_cfg, no_config=no_cfg)
    cfg_vals: Dict[str, Any] = {}
    cfg_meta: Dict[str, Any] = {
        "loaded": False,
        "config_path": cfg_path,
        "discovery_mode": disc_mode,
        "active_profile": None,
        "available_profiles": [],
        "warnings": [],
        "error": disc_err,
    }

    if cfg_path and not disc_err:
        cfg_vals, loaded_meta = load_server_config_file(cfg_path, requested_profile=cli_prof)
        loaded_meta["discovery_mode"] = disc_mode
        cfg_meta = loaded_meta
    elif cli_prof and not cfg_path:
        cfg_meta["error"] = f"--profile '{cli_prof}' was requested, but no server config file was found."

    def _first_not_none(*vals: Any, default: Any = None) -> Any:
        for v in vals:
            if v is not None:
                return v
        return default

    def _env_str(name: str) -> Optional[str]:
        val = os.environ.get(name)
        return val.strip() if (val is not None and val.strip()) else None

    env_port_s = _env_str("RISCV_MCP_OCD_PORT")
    try:
        env_port = int(env_port_s) if env_port_s is not None else None
    except ValueError:
        cfg_meta["warnings"].append(f"Invalid integer RISCV_MCP_OCD_PORT={env_port_s!r}; ignoring.")
        env_port = None

    # Deduplicate source roots in priority order: CLI -> ENV -> Config JSON
    cli_roots = [os.path.abspath(os.path.expandvars(os.path.expanduser(r))) for r in (getattr(args, "source_root", None) or []) if str(r).strip()]
    env_roots = [
        os.path.abspath(os.path.expandvars(os.path.expanduser(r)))
        for r in os.environ.get("RISCV_MCP_SOURCE_ROOTS", "").split(os.pathsep)
        if r.strip()
    ]
    cfg_roots = list(cfg_vals.get("source_roots") or [])
    merged_roots: List[str] = []
    for r in cli_roots + env_roots + cfg_roots:
        if r not in merged_roots:
            merged_roots.append(r)

    # Deduplicate user MCP extension paths in priority order: CLI -> ENV -> Config JSON
    cli_exts = [
        os.path.abspath(os.path.expandvars(os.path.expanduser(p)))
        for p in (getattr(args, "extension", None) or [])
        if str(p).strip()
    ]
    env_exts = [
        os.path.abspath(os.path.expandvars(os.path.expanduser(p)))
        for p in os.environ.get("RISCV_MCP_EXTENSIONS", "").split(os.pathsep)
        if p.strip()
    ]
    cfg_exts = list(cfg_vals.get("extensions") or [])
    merged_exts: List[str] = []
    for ep in cli_exts + env_exts + cfg_exts:
        if ep not in merged_exts:
            merged_exts.append(ep)

    cli_no_ext = True if getattr(args, "no_extensions", False) else None
    env_no_ext = _parse_env_bool("RISCV_MCP_NO_EXTENSIONS")
    eff_disable_exts = bool(
        _first_not_none(cli_no_ext, env_no_ext, cfg_vals.get("disable_extensions"), default=False)
    )

    cli_allow = True if getattr(args, "allow_writes", False) else None
    env_allow = _parse_env_bool("RISCV_MCP_ALLOW_WRITES")
    eff_allow_writes = bool(_first_not_none(cli_allow, env_allow, cfg_vals.get("allow_writes"), default=False))

    cli_ro = True if getattr(args, "read_only", False) else None
    env_ro = _parse_env_bool("RISCV_MCP_READ_ONLY")
    eff_read_only = bool(_first_not_none(cli_ro, env_ro, cfg_vals.get("read_only"), default=False))
    if env_allow is False and not cli_allow:
        eff_read_only = True

    cli_stdlib = True if getattr(args, "stdlib_stdio", False) else None
    env_stdlib = _parse_env_bool("RISCV_MCP_STDLIB_STDIO")
    eff_stdlib = bool(_first_not_none(cli_stdlib, env_stdlib, cfg_vals.get("stdlib_stdio"), default=False))

    cli_autostart: Optional[bool] = None
    if getattr(args, "no_auto_start_openocd", False):
        cli_autostart = False
    elif getattr(args, "auto_start_openocd", False):
        cli_autostart = True
    env_autostart = _parse_env_bool("RISCV_MCP_AUTO_START_OPENOCD")
    eff_auto_start_ocd = bool(
        _first_not_none(cli_autostart, env_autostart, cfg_vals.get("auto_start_openocd"), default=False)
    )

    eff_policy_path = _first_not_none(
        getattr(args, "policy", None),
        _env_str("RISCV_MCP_WRITE_POLICY"),
        cfg_vals.get("policy"),
    )
    inline_wp = cfg_vals.get("write_policy")
    if eff_policy_path and inline_wp is not None:
        cfg_meta["warnings"].append(
            f"External policy '{eff_policy_path}' overrides inline 'write_policy' block from config JSON."
        )
        inline_wp = None

    resolved = {
        "ocd_host": _first_not_none(getattr(args, "ocd_host", None), _env_str("RISCV_MCP_OCD_HOST"), cfg_vals.get("ocd_host"), default="127.0.0.1"),
        "ocd_port": int(_first_not_none(getattr(args, "ocd_port", None), env_port, cfg_vals.get("ocd_port"), default=6666)),
        "target_hart": _first_not_none(getattr(args, "target_hart", None), _env_str("RISCV_MCP_TARGET_HART"), cfg_vals.get("target_hart")),
        "ocd_exe": _first_not_none(getattr(args, "ocd_exe", None), _env_str("RISCV_MCP_OCD_EXE"), cfg_vals.get("ocd_exe")),
        "ocd_cfg": _first_not_none(getattr(args, "ocd_cfg", None), _env_str("RISCV_MCP_OCD_CFG"), cfg_vals.get("ocd_cfg")),
        "extra_ocd_cmds": _first_not_none(getattr(args, "extra_ocd_cmds", None), _env_str("RISCV_MCP_EXTRA_OCD_CMDS"), cfg_vals.get("extra_ocd_cmds"), default=""),
        "jtag_speed_khz": _first_not_none(getattr(args, "jtag_speed_khz", None), _env_str("RISCV_MCP_JTAG_SPEED_KHZ"), cfg_vals.get("jtag_speed_khz")),
        "launch": _first_not_none(getattr(args, "launch", None), _env_str("RISCV_MCP_LAUNCH"), cfg_vals.get("launch")),
        "elf": _first_not_none(getattr(args, "elf", None), _env_str("RISCV_MCP_ELF"), cfg_vals.get("elf")),
        "map": _first_not_none(getattr(args, "map", None), _env_str("RISCV_MCP_MAP"), cfg_vals.get("map")),
        "lst": _first_not_none(getattr(args, "lst", None), _env_str("RISCV_MCP_LST"), cfg_vals.get("lst")),
        "source_roots": merged_roots,
        "extensions": merged_exts,
        "disable_extensions": eff_disable_exts,
        "auto_discover_extensions": not (no_cfg or eff_disable_exts),
        "allow_writes": eff_allow_writes,
        "read_only": eff_read_only,
        "policy_path": eff_policy_path,
        "inline_write_policy": inline_wp,
        "context_snapshot": _first_not_none(getattr(args, "context_snapshot", None), _env_str("RISCV_MCP_CONTEXT_SNAPSHOT"), cfg_vals.get("context_snapshot")),
        "stdlib_stdio": eff_stdlib,
        "auto_start_openocd": eff_auto_start_ocd,
    }
    return resolved, cfg_meta


# =========================================================================
# MCP TOOL SCHEMAS & REGISTRY
# =========================================================================

_READ_ITEM_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "expr": {
            "type": "string",
            "description": "C variable, struct.field, ptr->field, array[idx], or 0x hex RAM address.",
        },
        "var_type": {
            "type": "string",
            "enum": [
                "auto", "uint8", "uint16", "uint32", "uint64",
                "int8", "int16", "int32", "int64", "float", "double",
            ],
            "default": "auto",
        },
        "frac_bits": {
            "type": "integer",
            "default": 0,
            "description": "Optional Q-format fixed-point fractional bits (value / 2^frac_bits).",
        },
        "bitfields": {
            "type": ["object", "null"],
            "additionalProperties": {"type": "string"},
            "default": None,
            "description": "Optional named bitfield slices, e.g. {'fault_code': '7:4', 'overcurrent': '0'}.",
        },
    },
    "required": ["expr"],
}

_WRITE_ITEM_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "expr": {
            "type": "string",
            "description": "Target C variable, struct.field, ptr->field, array[idx], or 0x hex RAM address.",
        },
        "value": {
            "type": ["number", "string"],
            "description": "Numeric value or exact decimal / 0x-hex string (use string for 64-bit ints > 2^53 to avoid JS float rounding).",
        },
        "var_type": {
            "type": "string",
            "enum": [
                "auto", "uint8", "uint16", "uint32", "uint64",
                "int8", "int16", "int32", "int64", "float", "double",
            ],
            "default": "auto",
        },
        "frac_bits": {
            "type": "integer",
            "default": 0,
            "description": "Encodes engineering value into fixed-point integer round(value * 2^frac_bits) when > 0.",
        },
    },
    "required": ["expr", "value"],
}


_TRIGGER_SPEC_SCHEMA: Dict[str, Any] = {
    "type": ["object", "null"],
    "default": None,
    "description": (
        "Optional software-polled oscilloscope trigger (bounded synchronous wait, max 25s). "
        "Monitors channels[0] by default or an external `source_expr` sampled in the same JTAG halt."
    ),
    "properties": {
        "condition": {
            "type": "string",
            "enum": [
                "rising", "falling", "either", "above", "below",
                "equal", "change", "bit_set", "bit_rise",
                "Rising ↗", "Falling ↘", "Either ⇅", "Above (>)", "Below (<)",
                "Equal (==)", "Change (≠)", "Bit Set (&)", "Bit Rise (&↗)",
            ],
            "default": "rising",
            "description": "Edge, level, or bitmask trigger condition.",
        },
        "level": {
            "type": ["number", "string", "null"],
            "default": 1,
            "description": "Threshold number or integer bitmask (e.g. 50000, -12.5, '0x08'). Ignored for 'change'.",
        },
        "source_expr": {
            "type": ["string", "null"],
            "default": None,
            "description": "Optional external C variable / struct.field / 0xAddr to trigger on (sampled in the same halt). Omit or 'Self' to trigger on channels[0].",
        },
        "pre_trigger_pct": {
            "type": ["integer", "string"],
            "default": 25,
            "description": "Percentage of num_samples captured BEFORE T=0 (e.g. 0, 25, 50, 75).",
        },
        "timeout_s": {
            "type": "number",
            "default": 5.0,
            "description": "Maximum seconds to wait while armed (clamped to 0.1..25.0s so MCP calls never hang).",
        },
        "on_timeout": {
            "type": "string",
            "enum": ["abort", "force"],
            "default": "abort",
            "description": "'abort' returns timed_out=true error if trigger does not fire; 'force' captures a baseline window immediately on timeout.",
        },
    },
}


def build_tool_registry(
    core: HeadlessDebuggerCore,
    extension_paths: Optional[Sequence[str]] = None,
    include_extensions: bool = True,
) -> List[Dict[str, Any]]:
    """Defines the 11 v1 core MCP tools plus any configured local/private user extension tools."""

    def load_firmware_context(
        elf_path: Optional[str] = None,
        map_path: Optional[str] = None,
        lst_path: Optional[str] = None,
        ocd_cfg_path: Optional[str] = None,
        source_roots: Optional[List[str]] = None,
        ocd_host: Optional[str] = None,
        ocd_port: Optional[int] = None,
        target_hart: Optional[str] = None,
        extra_ocd_cmds: Optional[str] = None,
        jtag_speed_khz: Optional[Union[int, str]] = None,
        ocd_exe_path: Optional[str] = None,
        launch_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Load .elf / .map / .lst symbols, SoftConsole .launch profile, OpenOCD .cfg, C source roots, global target hart ('auto', name, or index), extra pre-CFG OCD commands (e.g. 'set DEVICE MPFS'), and JTAG speed override (kHz)."""
        return json_safe(
            core.load_firmware_context(
                elf_path=elf_path,
                map_path=map_path,
                lst_path=lst_path,
                ocd_cfg_path=ocd_cfg_path,
                source_roots=source_roots,
                ocd_host=ocd_host,
                ocd_port=ocd_port,
                target_hart=target_hart,
                extra_ocd_cmds=extra_ocd_cmds,
                jtag_speed_khz=jtag_speed_khz,
                ocd_exe_path=ocd_exe_path,
                launch_path=launch_path,
            )
        )

    def get_riscv_config(
        include_cfg_text: bool = False,
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Inspect OpenOCD RISC-V target/hart discovery, global hart indicator, SMP/MPFS hints, extra OCD args, JTAG clock speed (cfg vs override vs live), and SBA vs Program Buffer hints."""
        return json_safe(core.get_riscv_config(include_cfg_text=include_cfg_text, target_hart=target_hart))

    def query_symbols_and_types(
        query: str = "",
        kind: Literal["all", "vars", "funcs", "structs"] = "all",
        expressions: Optional[List[str]] = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        """Search variables, functions, and DWARF structs/unions, resolve C expressions, and audit volatile/uncached placement."""
        return json_safe(
            core.query_symbols_and_types(query=query, kind=kind, expressions=expressions, limit=limit)
        )

    def inspect_source_context(
        function_name: Optional[str] = None,
        file_line: Optional[str] = None,
        pc_addr: Optional[str] = None,
        context_lines: int = 15,
    ) -> Dict[str, Any]:
        """Read a C source code window around a function, file.c:line, or PC hex address and correlate referenced global symbols."""
        return json_safe(
            core.inspect_source_context(
                function_name=function_name,
                file_line=file_line,
                pc_addr=pc_addr,
                context_lines=context_lines,
            )
        )

    def get_target_status(
        include_halt_source_window: bool = True,
        target_hart: Optional[str] = None,
        evaluate_conditions: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Check OpenOCD connection, global hart indicator, running/halted state, active hardware triggers, halted PC/RA/SP/C-source context without resuming, and optionally evaluate read-only C/register boolean conditions (e.g. 'r_gain > 50000 && $a0 == 1')."""
        return json_safe(
            core.get_target_status(
                include_halt_source_window=include_halt_source_window,
                target_hart=target_hart,
                evaluate_conditions=evaluate_conditions,
            )
        )

    def read_target_values(
        items: List[Dict[str, Any]],
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Batch-read 1..32 C expressions (globals, struct.field, ptr->field, array[idx], hex) with DWARF auto-typing, Q-format scaling, and micro-halt slicing."""
        return json_safe(core.read_target_values(items=items, target_hart=target_hart))

    def capture_memory_buffer(
        base_expr: str,
        count: Optional[int] = None,
        var_type: ValidVarType = "auto",
        frac_bits: int = 0,
        sample_rate_hz: Optional[float] = None,
        ring_head_expr: Optional[str] = None,
        save_csv_path: Optional[str] = None,
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Burst-dump a contiguous RAM array or circular DMA/ISR ring buffer into a server-side capture_id with summary stats and 32-point preview."""
        return core.capture_memory_buffer(
            base_expr=base_expr,
            count=count,
            var_type=var_type,
            frac_bits=frac_bits,
            sample_rate_hz=sample_rate_hz,
            ring_head_expr=ring_head_expr,
            save_csv_path=save_csv_path,
            target_hart=target_hart,
        )

    def capture_time_series(
        channels: List[Dict[str, Any]],
        num_samples: int = 100,
        interval_ms: int = 100,
        save_csv_path: Optional[str] = None,
        target_hart: Optional[str] = None,
        trigger: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Sample 1..8 C expressions in lockstep over time (interval_ms >= 50, JTAG duty-cycle guarded, optional bounded-timeout software oscilloscope `trigger` with pre/post window and external `source_expr`) into a server-side capture_id."""
        return core.capture_time_series(
            channels=channels,
            num_samples=num_samples,
            interval_ms=interval_ms,
            save_csv_path=save_csv_path,
            target_hart=target_hart,
            trigger=trigger,
        )

    def analyze_waveform(
        capture_id: str,
        signal_channel: Optional[str] = None,
        sample_rate_hz: Optional[float] = None,
        setpoint: Optional[Union[float, str]] = None,
        expected_spec: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Compute deterministic waveform stats, signal health, step-response metrics (overshoot %, rise/settling time, steady-state error, damping), FFT oscillation, and spec pass/fail verdict."""
        return core.analyze_waveform(
            capture_id=capture_id,
            signal_channel=signal_channel,
            sample_rate_hz=sample_rate_hz,
            setpoint=setpoint,
            expected_spec=expected_spec,
        )

    def write_target_values(
        writes: List[Dict[str, Any]],
        verify_readback: bool = True,
        dry_run: bool = False,
        reason: str = "",
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Policy-gated atomic RAM parameter write (1..16 items) with dry_run preview, clamping, before/after readback verification, and rollback logging."""
        return json_safe(
            core.write_target_values(
                writes=writes,
                verify_readback=verify_readback,
                dry_run=dry_run,
                reason=reason,
                target_hart=target_hart,
            )
        )

    def rollback_target_writes(
        mode: Literal["all_to_initial", "last_transaction"] = "all_to_initial",
        symbols: Optional[List[str]] = None,
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Atomically restore modified target RAM variables to their pre-session initial baseline or undo the last write transaction."""
        return json_safe(core.rollback_target_writes(mode=mode, symbols=symbols, target_hart=target_hart))

    def _ro_ann(title: str, idempotent: bool = True) -> Dict[str, Any]:
        return {
            "title": title,
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": idempotent,
            "openWorldHint": False,
        }

    builtin_tools: List[Dict[str, Any]] = [
        {
            "name": "load_firmware_context",
            "fn": load_firmware_context,
            "annotations": {
                "title": "Load Firmware & OpenOCD Context",
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "elf_path": {"type": ["string", "null"], "default": None},
                    "map_path": {"type": ["string", "null"], "default": None},
                    "lst_path": {"type": ["string", "null"], "default": None},
                    "ocd_cfg_path": {"type": ["string", "null"], "default": None},
                    "source_roots": {"type": ["array", "null"], "items": {"type": "string"}, "default": None},
                    "ocd_host": {"type": ["string", "null"], "default": None},
                    "ocd_port": {"type": ["integer", "null"], "default": None},
                    "target_hart": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "Global target hart/core ('auto', target name like 'MPFS.u54_1', or index like '0' / 'hart1').",
                    },
                    "extra_ocd_cmds": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "Optional pre-CFG OpenOCD Tcl or CLI args (e.g. 'set DEVICE MPFS').",
                    },
                    "jtag_speed_khz": {
                        "type": ["integer", "string", "null"],
                        "default": None,
                        "description": "Optional pre-start JTAG clock speed in kHz (e.g. 2000) or 'Default (.cfg)'.",
                    },
                    "ocd_exe_path": {"type": ["string", "null"], "default": None},
                    "launch_path": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "Optional Microchip SoftConsole / Eclipse Embedded CDT *.launch file to auto-import .elf, .cfg, extra_ocd_cmds (e.g. 'set DEVICE MPFS'), and JTAG speed.",
                    },
                },
            },
        },
        {
            "name": "get_riscv_config",
            "fn": get_riscv_config,
            "annotations": _ro_ann("Get RISC-V & OpenOCD Configuration"),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "include_cfg_text": {"type": "boolean", "default": False},
                    "target_hart": {"type": ["string", "null"], "default": None},
                },
            },
        },
        {
            "name": "query_symbols_and_types",
            "fn": query_symbols_and_types,
            "annotations": _ro_ann("Query Symbols, Structs & C Expressions"),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "default": ""},
                    "kind": {"type": "string", "enum": ["all", "vars", "funcs", "structs"], "default": "all"},
                    "expressions": {"type": "array", "items": {"type": "string"}, "default": []},
                    "limit": {"type": "integer", "default": 50},
                },
            },
        },
        {
            "name": "inspect_source_context",
            "fn": inspect_source_context,
            "annotations": _ro_ann("Inspect C Source Window & Symbol Correlation"),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "function_name": {"type": ["string", "null"], "default": None},
                    "file_line": {"type": ["string", "null"], "default": None},
                    "pc_addr": {"type": ["string", "null"], "default": None},
                    "context_lines": {"type": "integer", "default": 15},
                },
            },
        },
        {
            "name": "get_target_status",
            "fn": get_target_status,
            "annotations": _ro_ann("Get Live RISC-V Target Status & Halt Context"),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "include_halt_source_window": {"type": "boolean", "default": True},
                    "target_hart": {"type": ["string", "null"], "default": None},
                    "evaluate_conditions": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "default": None,
                        "description": "Optional 1..16 read-only C/Python boolean expressions over DWARF globals, struct.field, ptr->field, *0xAddr / mem32(), and RISC-V registers ($pc, $ra, $sp, $a0..$a7).",
                    },
                },
            },
        },
        {
            "name": "read_target_values",
            "fn": read_target_values,
            "annotations": _ro_ann("Read Target RAM Variables & Expressions"),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "items": {"type": "array", "minItems": 1, "maxItems": 32, "items": _READ_ITEM_SCHEMA},
                    "target_hart": {"type": ["string", "null"], "default": None},
                },
                "required": ["items"],
            },
        },
        {
            "name": "capture_memory_buffer",
            "fn": capture_memory_buffer,
            "annotations": _ro_ann("Capture In-RAM Array / Ring Buffer Waveform", idempotent=False),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "base_expr": {"type": "string"},
                    "count": {"type": ["integer", "null"], "default": None},
                    "var_type": {
                        "type": "string",
                        "enum": [
                            "auto", "uint8", "uint16", "uint32", "uint64",
                            "int8", "int16", "int32", "int64", "float", "double",
                        ],
                        "default": "auto",
                    },
                    "frac_bits": {"type": "integer", "default": 0},
                    "sample_rate_hz": {"type": ["number", "null"], "default": None},
                    "ring_head_expr": {"type": ["string", "null"], "default": None},
                    "save_csv_path": {"type": ["string", "null"], "default": None},
                    "target_hart": {"type": ["string", "null"], "default": None},
                    "trigger": _TRIGGER_SPEC_SCHEMA,
                },
                "required": ["base_expr"],
            },
        },
        {
            "name": "capture_time_series",
            "fn": capture_time_series,
            "annotations": _ro_ann("Capture Multi-Channel Lockstep Time Series", idempotent=False),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "channels": {"type": "array", "minItems": 1, "maxItems": 8, "items": _READ_ITEM_SCHEMA},
                    "num_samples": {"type": "integer", "default": 100},
                    "interval_ms": {"type": "integer", "default": 100},
                    "save_csv_path": {"type": ["string", "null"], "default": None},
                    "target_hart": {"type": ["string", "null"], "default": None},
                    "trigger": _TRIGGER_SPEC_SCHEMA,
                },
                "required": ["channels"],
            },
        },
        {
            "name": "analyze_waveform",
            "fn": analyze_waveform,
            "annotations": _ro_ann("Analyze Captured Waveform & Verify Physical Spec"),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "capture_id": {"type": "string"},
                    "signal_channel": {"type": ["string", "null"], "default": None},
                    "sample_rate_hz": {"type": ["number", "null"], "default": None},
                    "setpoint": {"type": ["number", "string", "null"], "default": None},
                    "expected_spec": {"type": ["object", "null"], "default": None},
                },
                "required": ["capture_id"],
            },
        },
        {
            "name": "write_target_values",
            "fn": write_target_values,
            "annotations": {
                "title": "Write Policy-Gated Target RAM Values",
                "readOnlyHint": False,
                "destructiveHint": True,
                "idempotentHint": False,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "writes": {"type": "array", "minItems": 1, "maxItems": 16, "items": _WRITE_ITEM_SCHEMA},
                    "verify_readback": {"type": "boolean", "default": True},
                    "dry_run": {"type": "boolean", "default": False},
                    "reason": {"type": "string", "default": ""},
                    "target_hart": {"type": ["string", "null"], "default": None},
                },
                "required": ["writes"],
            },
        },
        {
            "name": "rollback_target_writes",
            "fn": rollback_target_writes,
            "annotations": {
                "title": "Rollback Target RAM Writes",
                "readOnlyHint": False,
                "destructiveHint": True,
                "idempotentHint": False,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["all_to_initial", "last_transaction"],
                        "default": "all_to_initial",
                    },
                    "symbols": {"type": ["array", "null"], "items": {"type": "string"}, "default": None},
                    "target_hart": {"type": ["string", "null"], "default": None},
                },
            },
        },
    ]

    ext_cfg: Optional[Dict[str, Any]] = getattr(core, "extension_config", None)
    if not include_extensions or (ext_cfg is None and extension_paths is None):
        setattr(
            core,
            "extension_summary",
            {
                "enabled": False,
                "auto_discover_dir": None,
                "auto_discover_dir_exists": False,
                "configured_paths": [],
                "loaded_modules": [],
                "custom_tools": [],
                "errors": [],
            },
        )
        return builtin_tools

    cfg_paths = list(extension_paths) if extension_paths is not None else list((ext_cfg or {}).get("paths") or [])
    auto_dir = (ext_cfg or {}).get("auto_discover_dir") if extension_paths is None else None
    disabled = bool((ext_cfg or {}).get("disabled", False)) if extension_paths is None else False

    custom_tools, ext_summary = load_user_extensions(
        core=core,
        builtin_tool_names={t["name"] for t in builtin_tools},
        explicit_paths=cfg_paths,
        auto_discover_dir=auto_dir,
        disabled=disabled,
    )
    setattr(core, "extension_summary", ext_summary)
    return builtin_tools + custom_tools


# =========================================================================
# STDIO JSON-RPC FALLBACK & OFFICIAL MCP SDK ADAPTER
# =========================================================================

class StdlibStdioMCPServer:
    """Zero-dependency MCP JSON-RPC 2.0 `stdio` server (newline-delimited & Content-Length framing)."""

    SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")

    def __init__(self, tools: List[Dict[str, Any]]):
        self._tools = tools
        self._tool_map: Dict[str, Dict[str, Any]] = {t["name"]: t for t in tools}
        self._protocol_version: str = "2025-03-26"

    def handle_rpc_dict(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if "id" not in msg:
            return None
        method = msg.get("method")
        msg_id = msg.get("id")
        if not isinstance(method, str) or not method:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32600, "message": "Invalid Request"}}
        params = msg.get("params") if msg.get("params") is not None else {}
        if not isinstance(params, dict):
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": "params must be an object"}}

        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or "2025-03-26")
            negotiated = client_proto if client_proto in self.SUPPORTED_PROTOCOLS else self.SUPPORTED_PROTOCOLS[0]
            self._protocol_version = negotiated
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "tools": [
                        {
                            "name": t["name"],
                            "description": t.get("description") or (inspect.getdoc(t["fn"]) or "").strip(),
                            "inputSchema": t["inputSchema"],
                            "annotations": t["annotations"],
                        }
                        for t in self._tools
                    ]
                },
            }

        if method == "tools/call":
            t_name = params.get("name")
            raw_args = params.get("arguments")
            t_args = raw_args if raw_args is not None else {}
            if not isinstance(t_args, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32602, "message": "Tool 'arguments' must be a JSON object."},
                }
            spec = self._tool_map.get(str(t_name))
            if not spec:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32602, "message": f"Unknown tool: {t_name!r}"},
                }
            sig = inspect.signature(spec["fn"])
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            unknown_keys = [] if has_var_kw else [k for k in t_args.keys() if k not in sig.parameters]
            if unknown_keys:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {
                        "code": -32602,
                        "message": f"Unknown argument(s) for tool '{t_name}': {unknown_keys}. Allowed: {list(sig.parameters.keys())}",
                    },
                }
            try:
                raw_res = json_safe(spec["fn"](**t_args))
                text_json = json.dumps(raw_res, ensure_ascii=False, allow_nan=False)
                is_err = not bool(raw_res.get("ok", True)) if isinstance(raw_res, dict) else False
                res_payload: Dict[str, Any] = {
                    "content": [{"type": "text", "text": text_json}],
                    "isError": is_err,
                }
                if self._protocol_version >= "2025-06-18" and not is_err:
                    res_payload["structuredContent"] = raw_res
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": res_payload,
                }
            except Exception as e:
                err_obj = {"ok": False, "error": str(e)}
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(err_obj)}],
                        "isError": True,
                    },
                }

        if method == "resources/list":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"resources": []}}

        if method == "prompts/list":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"prompts": []}}

        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}

    def run_stdio(self) -> None:
        in_stream = sys.stdin.buffer
        out_stream = sys.stdout.buffer

        while True:
            raw_line = in_stream.readline()
            if not raw_line:
                break
            stripped = raw_line.strip()
            if not stripped:
                continue

            use_content_length = False
            if stripped.lower().startswith(b"content-length:"):
                use_content_length = True
                try:
                    length = int(stripped.split(b":", 1)[1].strip())
                    if length < 0:
                        raise ValueError("negative Content-Length")
                except ValueError as e:
                    err_resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Malformed Content-Length header: {e}"}}
                    self._write_frame(out_stream, err_resp, True)
                    continue
                eof_in_headers = False
                while True:
                    hdr = in_stream.readline()
                    if not hdr:
                        eof_in_headers = True
                        break
                    if hdr in (b"\r\n", b"\n"):
                        break
                if eof_in_headers:
                    break
                body = in_stream.read(length)
                if not body:
                    break
            else:
                body = stripped

            try:
                payload = json.loads(body.decode("utf-8"))
            except Exception as e:
                err_resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"JSON parse error: {e}"}}
                self._write_frame(out_stream, err_resp, use_content_length)
                continue

            if isinstance(payload, list):
                responses = [
                    r for item in payload if isinstance(item, dict) for r in [self.handle_rpc_dict(item)] if r is not None
                ]
                if responses:
                    self._write_frame(out_stream, responses, use_content_length)
            elif isinstance(payload, dict):
                resp = self.handle_rpc_dict(payload)
                if resp is not None:
                    self._write_frame(out_stream, resp, use_content_length)

    @staticmethod
    def _write_frame(out_stream, obj: Any, use_content_length: bool) -> None:
        encoded = json.dumps(json_safe(obj), ensure_ascii=False, allow_nan=False).encode("utf-8")
        if use_content_length:
            out_stream.write(f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii") + encoded)
        else:
            out_stream.write(encoded + b"\n")
        out_stream.flush()


def _try_build_sdk_server(tools: List[Dict[str, Any]]):
    """Attempts to instantiate official `mcp` / `fastmcp` server if installed."""
    server_cls = None
    sdk_label = None
    for mod_name, cls_name in (
        ("mcp.server", "MCPServer"),
        ("mcp.server.mcpserver", "MCPServer"),
        ("mcp.server.fastmcp", "FastMCP"),
        ("fastmcp", "FastMCP"),
    ):
        try:
            mod = __import__(mod_name, fromlist=[cls_name])
            cand = getattr(mod, cls_name, None)
            if cand is not None:
                server_cls = cand
                sdk_label = f"{mod_name}.{cls_name}"
                break
        except ImportError:
            continue

    if server_cls is None:
        return None, None

    tool_annot_cls = None
    try:
        from mcp.types import ToolAnnotations  # type: ignore
        tool_annot_cls = ToolAnnotations
    except ImportError:
        pass

    try:
        srv = server_cls(SERVER_NAME)
        tool_sig = inspect.signature(srv.tool)
        supports_annotations_kw = "annotations" in tool_sig.parameters
        supports_direct_hints = "readOnlyHint" in tool_sig.parameters

        for t in tools:
            ann_dict = t["annotations"]
            desc_txt = t.get("description") or (inspect.getdoc(t["fn"]) or "")
            kwargs: Dict[str, Any] = {"name": t["name"], "description": desc_txt}
            if supports_annotations_kw:
                if tool_annot_cls is not None:
                    try:
                        kwargs["annotations"] = tool_annot_cls(**ann_dict)
                    except Exception:
                        kwargs["annotations"] = ann_dict
                else:
                    kwargs["annotations"] = ann_dict
            elif supports_direct_hints:
                for hk in ("title", "readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
                    if hk in tool_sig.parameters and hk in ann_dict:
                        kwargs[hk] = ann_dict[hk]
            srv.tool(**kwargs)(t["fn"])
        return srv, sdk_label
    except Exception as exc:
        log_stderr(f"MCP SDK adapter initialization failed ({exc}); falling back to stdlib stdio server.")
        return None, None


# =========================================================================
# CLI & STARTUP ORCHESTRATION
# =========================================================================

def _parse_cli_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=(
            "Headless MCP server (stdio) for the RISC-V Live Tuner & Telemetry Debugger. "
            "Settings resolve in order: CLI flags > RISCV_MCP_* env vars > mcp_server_config.json > defaults."
        )
    )
    p.add_argument(
        "--config",
        default=None,
        help=(
            f"Path to JSON server config file (or set RISCV_MCP_CONFIG; "
            f"auto-loads '{DEFAULT_CONFIG_FILENAME}' from CWD or server folder if present)"
        ),
    )
    p.add_argument(
        "--profile",
        default=None,
        help="Optional named profile inside the JSON config's 'profiles' section (or set RISCV_MCP_PROFILE)",
    )
    p.add_argument(
        "--no-config",
        action="store_true",
        help=f"Ignore any auto-discovered '{DEFAULT_CONFIG_FILENAME}' file",
    )
    p.add_argument("--ocd-host", default=None, help="OpenOCD TCL host (default: 127.0.0.1)")
    p.add_argument("--ocd-port", type=int, default=None, help="OpenOCD TCL port (default: 6666)")
    p.add_argument(
        "--target-hart",
        default=None,
        help="Global target hart/core ('auto', discovered target name, or hart index e.g. '0', 'hart1', 'u54_1')",
    )
    p.add_argument("--ocd-exe", default=None, help="Optional OpenOCD binary path")
    p.add_argument("--ocd-cfg", default=None, help="Optional OpenOCD .cfg path")
    p.add_argument(
        "--extra-ocd-cmds",
        default=None,
        help="Optional pre-CFG OpenOCD Tcl/CLI overrides (e.g. 'set DEVICE MPFS' or '--command \"set DEVICE MPFS\"')",
    )
    p.add_argument(
        "--jtag-speed-khz",
        default=None,
        help="Optional pre-start JTAG clock speed override in kHz (e.g. 2000) or 'Default (.cfg)'",
    )
    p.add_argument(
        "--auto-start-openocd",
        action="store_true",
        default=False,
        help=(
            "Opt-in: auto-launch headless OpenOCD when port 6666 is not already listening "
            "(reuses external/GUI OpenOCD if running; shuts down only MCP-spawned OpenOCD on exit)"
        ),
    )
    p.add_argument(
        "--no-auto-start-openocd",
        action="store_true",
        default=False,
        help="Force auto_start_openocd=False even if enabled in mcp_server_config.json or env",
    )
    p.add_argument(
        "--launch",
        default=None,
        help="Optional Microchip SoftConsole *.launch file to auto-populate .elf, .cfg, extra OCD cmds, and JTAG speed",
    )
    p.add_argument("--elf", default=None, help="Optional initial .elf path")
    p.add_argument("--map", default=None, help="Optional initial .map path")
    p.add_argument("--lst", default=None, help="Optional initial .lst path")
    p.add_argument("--source-root", action="append", default=[], help="C source root directory (repeatable)")
    p.add_argument(
        "--extension",
        action="append",
        default=[],
        help=(
            "Local/private Python MCP tool extension .py file or folder (repeatable; "
            f"also auto-discovers '<repo>/{DEFAULT_LOCAL_EXTENSIONS_DIRNAME}/*.py')"
        ),
    )
    p.add_argument(
        "--no-extensions",
        action="store_true",
        default=False,
        help="Disable all local/configured user MCP tool extensions",
    )
    p.add_argument(
        "--allow-writes",
        action="store_true",
        default=False,
        help="Enable supervisor RAM writes (controlled strictly at server launch)",
    )
    p.add_argument(
        "--read-only",
        action="store_true",
        default=False,
        help="Force writes_enabled=False even if config JSON or policy file enables writes",
    )
    p.add_argument(
        "--policy",
        default=None,
        help="Optional JSON write-policy file (allowed_symbols, allowed_address_ranges, clamps)",
    )
    p.add_argument(
        "--context-snapshot",
        default=None,
        help="Optional JSON snapshot file from an active human session",
    )
    p.add_argument(
        "--stdlib-stdio",
        action="store_true",
        default=False,
        help="Force built-in zero-dependency stdio JSON-RPC server even if `mcp` package is installed",
    )
    p.add_argument(
        "--self-test",
        action="store_true",
        help="Print registered tool summary, config status, hart indicator, OCD launch overrides & write policy to stdout and exit",
    )
    return p.parse_args(argv)


def create_core_from_args(args: argparse.Namespace) -> HeadlessDebuggerCore:
    resolved, cfg_meta = _resolve_startup_settings(args)

    for w_msg in cfg_meta.get("warnings", []):
        log_stderr(f"Config warning: {w_msg}")
    if cfg_meta.get("error"):
        log_stderr(f"ERROR: {cfg_meta['error']}")

    policy = WritePolicy(
        allow_writes_flag=resolved["allow_writes"],
        policy_path=resolved["policy_path"],
        auto_discover=not bool(getattr(args, "no_config", False)),
    )
    if resolved["inline_write_policy"] is not None:
        src_lbl = f"{cfg_meta.get('config_path') or 'config'}#write_policy"
        _apply_inline_write_policy(
            policy,
            wp_cfg=resolved["inline_write_policy"],
            allow_writes_flag=resolved["allow_writes"],
            source_label=src_lbl,
        )

    # Fail-closed safety: any config error or explicit --read-only locks down target RAM writes
    if cfg_meta.get("error") or resolved["read_only"]:
        policy.writes_enabled = False
    if policy.load_error:
        log_stderr(f"WARNING: {policy.load_error}")

    core = HeadlessDebuggerCore(
        write_policy=policy,
        ocd_host=resolved["ocd_host"],
        ocd_port=resolved["ocd_port"],
        target_hart=resolved["target_hart"],
        extra_ocd_cmds=resolved["extra_ocd_cmds"],
        jtag_speed_khz=resolved["jtag_speed_khz"],
        ocd_exe_path=resolved["ocd_exe"],
        context_snapshot_path=resolved["context_snapshot"],
        auto_start_openocd=resolved["auto_start_openocd"],
    )
    setattr(core, "server_config_meta", cfg_meta)
    setattr(core, "force_stdlib_stdio", bool(resolved["stdlib_stdio"]))
    setattr(
        core,
        "extension_config",
        {
            "paths": list(resolved["extensions"]),
            "auto_discover_dir": (
                os.path.join(PROJECT_ROOT, DEFAULT_LOCAL_EXTENSIONS_DIRNAME)
                if resolved["auto_discover_extensions"]
                else None
            ),
            "disabled": bool(resolved["disable_extensions"]),
        },
    )

    if any(
        [
            resolved["launch"],
            resolved["elf"],
            resolved["map"],
            resolved["lst"],
            resolved["ocd_cfg"],
            resolved["source_roots"],
            resolved["target_hart"],
            resolved["extra_ocd_cmds"],
            resolved["jtag_speed_khz"],
            resolved["ocd_exe"],
        ]
    ):
        setattr(core, "_suppress_autostart", True)
        try:
            res = core.load_firmware_context(
                elf_path=resolved["elf"],
                map_path=resolved["map"],
                lst_path=resolved["lst"],
                ocd_cfg_path=resolved["ocd_cfg"],
                source_roots=resolved["source_roots"] or None,
                ocd_host=resolved["ocd_host"],
                ocd_port=resolved["ocd_port"],
                target_hart=resolved["target_hart"],
                extra_ocd_cmds=resolved["extra_ocd_cmds"] if resolved["extra_ocd_cmds"] else None,
                jtag_speed_khz=resolved["jtag_speed_khz"],
                ocd_exe_path=resolved["ocd_exe"],
                launch_path=resolved["launch"],
            )
        finally:
            setattr(core, "_suppress_autostart", False)
        if not res.get("ok"):
            log_stderr(f"Initial context warning: {res.get('error')}")

    return core


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_cli_args(argv)
    core = create_core_from_args(args)
    cfg_meta: Dict[str, Any] = getattr(core, "server_config_meta", {})
    use_stdlib: bool = bool(getattr(core, "force_stdlib_stdio", False) or args.stdlib_stdio)
    tools = build_tool_registry(core)

    if args.self_test:
        _, sdk_lbl = (None, None) if use_stdlib else _try_build_sdk_server(tools)
        cfg_ok = not bool(cfg_meta.get("error"))
        report = {
            "ok": cfg_ok,
            "server": SERVER_NAME,
            "version": SERVER_VERSION,
            "transport_backend": sdk_lbl or "stdlib_stdio_jsonrpc",
            "tool_count": len(tools),
            "tools": [t["name"] for t in tools],
            "extensions": getattr(core, "extension_summary", None),
            "server_config": cfg_meta,
            "ocd_endpoint": f"{core.ocd_host}:{core.ocd_port}",
            "hart_indicator": core.get_hart_indicator_status(),
            "openocd_launch_config": core.get_openocd_launch_config(),
            "write_policy": core.write_policy.to_summary_dict(),
        }
        print(json.dumps(report, indent=2))
        return 0 if cfg_ok else 2

    if cfg_meta.get("error"):
        return 2

    cfg_note = (
        f", config={os.path.basename(cfg_meta['config_path'])}"
        + (f"[{cfg_meta['active_profile']}]" if cfg_meta.get("active_profile") else "")
        if cfg_meta.get("loaded") and cfg_meta.get("config_path")
        else ""
    )

    ext_sum: Dict[str, Any] = getattr(core, "extension_summary", {}) or {}
    custom_n = len(ext_sum.get("custom_tools") or [])
    ext_note = f", custom_tools={custom_n}" if custom_n else ""

    try:
        if core.auto_start_openocd and (core.ocd_cfg_path or core.extra_ocd_cmds):
            core.ensure_openocd_running()

        if not use_stdlib:
            sdk_srv, sdk_lbl = _try_build_sdk_server(tools)
            if sdk_srv is not None:
                log_stderr(
                    f"Starting {SERVER_NAME} v{SERVER_VERSION} via {sdk_lbl} "
                    f"(OCD {core.ocd_host}:{core.ocd_port}, hart={core.target_hart or 'auto'}, "
                    f"auto_start_openocd={core.auto_start_openocd}, "
                    f"writes_enabled={core.write_policy.writes_enabled}{ext_note}{cfg_note})"
                )
                run_sig = inspect.signature(sdk_srv.run)
                if "transport" in run_sig.parameters:
                    sdk_srv.run(transport="stdio")
                else:
                    sdk_srv.run()
                return 0

        log_stderr(
            f"Starting {SERVER_NAME} v{SERVER_VERSION} via built-in stdlib stdio JSON-RPC "
            f"(OCD {core.ocd_host}:{core.ocd_port}, hart={core.target_hart or 'auto'}, "
            f"auto_start_openocd={core.auto_start_openocd}, "
            f"writes_enabled={core.write_policy.writes_enabled}{ext_note}{cfg_note})"
        )
        StdlibStdioMCPServer(tools).run_stdio()
        return 0
    finally:
        core.shutdown_managed_openocd()


if __name__ == "__main__":
    raise SystemExit(main())