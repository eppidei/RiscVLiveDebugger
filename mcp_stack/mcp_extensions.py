# mcp_extensions.py
"""
Local / private user extension loader and `@api.tool` SDK for the RISC-V Live Debugger MCP server.

Allows users to keep project-specific or proprietary MCP tools outside the public repository:
  1. Drop `*.py` modules into the git-ignored `<repo>/mcp_extensions/` directory, OR
  2. Point `"extensions": [...]` in `mcp_server_config.json` (root or per-profile),
     `--extension <file_or_dir>`, or `RISCV_MCP_EXTENSIONS` to scripts inside a firmware repo.

Extension modules define `register_tools(api)` and register callables with `@api.tool(...)`.
All `api.read(...)` / `api.write(...)` helpers route through `HeadlessDebuggerCore`, inheriting
`jtag_lock` serialization, DWARF resolution, micro-halt slicing, `WritePolicy`, and rollback.
"""
from __future__ import annotations

import functools
import hashlib
import importlib.util
import inspect
import os
import re
import types
from typing import Any, Callable, Dict, List, Literal, Optional, Sequence, Set, Tuple, Union, get_args, get_origin, get_type_hints

from mcp_stack.mcp_core import HeadlessDebuggerCore
from mcp_stack.mcp_support import json_safe, log_stderr

DEFAULT_LOCAL_EXTENSIONS_DIRNAME = "mcp_extensions"
_TOOL_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")
_UNION_ORIGINS = tuple(
    x for x in (Union, getattr(types, "UnionType", None)) if x is not None
)


# =========================================================================
# AUTOMATIC PYTHON TYPE-HINT -> MCP JSON SCHEMA INFERENCE
# =========================================================================

def _py_type_to_json_schema(tp: Any) -> Dict[str, Any]:
    if tp is None or tp is type(None):
        return {"type": "null"}
    if tp is Any or tp is inspect.Parameter.empty:
        return {}
    if tp is bool:
        return {"type": "boolean"}
    if tp is int:
        return {"type": "integer"}
    if tp is float:
        return {"type": "number"}
    if tp is str:
        return {"type": "string"}
    if tp is dict or tp is Dict:
        return {"type": "object"}
    if tp in (list, List, tuple, Tuple, Sequence):
        return {"type": "array"}

    origin = get_origin(tp)
    args = get_args(tp)

    if origin is Literal and args:
        vals = list(args)
        prim_types: List[str] = []
        for v in vals:
            if v is None:
                t_s = "null"
            elif isinstance(v, bool):
                t_s = "boolean"
            elif isinstance(v, int):
                t_s = "integer"
            elif isinstance(v, float):
                t_s = "number"
            elif isinstance(v, str):
                t_s = "string"
            else:
                t_s = ""
            if t_s and t_s not in prim_types:
                prim_types.append(t_s)
        schema: Dict[str, Any] = {"enum": vals}
        if len(prim_types) == 1:
            schema["type"] = prim_types[0]
        elif len(prim_types) > 1:
            schema["type"] = prim_types
        return schema

    if origin in (list, List, Sequence, tuple, Tuple):
        item_tp = args[0] if args else Any
        item_schema = _py_type_to_json_schema(item_tp)
        return {"type": "array", "items": item_schema} if item_schema else {"type": "array"}

    if origin in (dict, Dict):
        if len(args) == 2 and args[1] is not Any:
            val_schema = _py_type_to_json_schema(args[1])
            if val_schema:
                return {"type": "object", "additionalProperties": val_schema}
        return {"type": "object"}

    if origin in _UNION_ORIGINS and args:
        non_none = [a for a in args if a is not type(None)]
        has_none = len(non_none) < len(args)

        if len(non_none) == 1:
            sub = dict(_py_type_to_json_schema(non_none[0]))
            if not has_none:
                return sub
            if "type" in sub:
                cur_t = sub["type"]
                if isinstance(cur_t, list):
                    if "null" not in cur_t:
                        sub["type"] = cur_t + ["null"]
                elif cur_t != "null":
                    sub["type"] = [cur_t, "null"]
                if "enum" in sub and None not in sub["enum"]:
                    sub["enum"] = list(sub["enum"]) + [None]
                return sub
            return {"anyOf": [sub, {"type": "null"}]}

        sub_schemas = [_py_type_to_json_schema(a) for a in non_none]
        if all(set(s.keys()) == {"type"} and isinstance(s["type"], str) for s in sub_schemas):
            merged_types: List[str] = []
            for s in sub_schemas:
                if s["type"] not in merged_types:
                    merged_types.append(s["type"])
            if has_none and "null" not in merged_types:
                merged_types.append("null")
            return {"type": merged_types}

        any_of = list(sub_schemas)
        if has_none:
            any_of.append({"type": "null"})
        return {"anyOf": any_of}

    return {}


def infer_json_schema_from_callable(fn: Callable[..., Any]) -> Dict[str, Any]:
    """Builds an MCP-compatible JSON Schema `inputSchema` from a Python function's signature and type hints."""
    sig = inspect.signature(fn)
    try:
        hints = get_type_hints(fn)
    except Exception:
        hints = getattr(fn, "__annotations__", {}) or {}

    properties: Dict[str, Any] = {}
    required: List[str] = []
    allow_additional = False

    for p_name, param in sig.parameters.items():
        if param.kind == inspect.Parameter.VAR_POSITIONAL:
            continue
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            allow_additional = True
            continue

        ann = hints.get(p_name, param.annotation)
        prop_schema = dict(_py_type_to_json_schema(ann))

        if param.default is inspect.Parameter.empty:
            required.append(p_name)
        else:
            def_val = param.default
            if def_val is None or isinstance(def_val, (bool, int, float, str, list, dict)):
                prop_schema["default"] = def_val
                if def_val is None and "type" in prop_schema:
                    cur_t = prop_schema["type"]
                    if isinstance(cur_t, str) and cur_t != "null":
                        prop_schema["type"] = [cur_t, "null"]
                    elif isinstance(cur_t, list) and "null" not in cur_t:
                        prop_schema["type"] = cur_t + ["null"]

        properties[p_name] = prop_schema

    schema: Dict[str, Any] = {
        "type": "object",
        "properties": properties,
    }
    if required:
        schema["required"] = required
    if allow_additional:
        schema["additionalProperties"] = True
    return schema


# =========================================================================
# USER EXTENSION AUTHORING API (`register_tools(api)`)
# =========================================================================

class ExtensionToolAPI:
    """
    Passed to each user extension module's `register_tools(api)` entry point.
    Provides `@api.tool(...)` registration plus safe shortcuts onto `HeadlessDebuggerCore`.
    """

    def __init__(
        self,
        core: HeadlessDebuggerCore,
        source_path: str,
        reserved_names: Set[str],
        registered_out: List[Dict[str, Any]],
        errors_out: List[str],
    ):
        self.core = core
        self.source_path = source_path
        self._reserved_names = reserved_names
        self._registered_out = registered_out
        self._errors_out = errors_out

    # --- Safe convenience helpers (always enforce jtag_lock & WritePolicy) ---

    def status(self, include_halt_source_window: bool = False, target_hart: Optional[str] = None) -> Dict[str, Any]:
        """Shortcut for `core.get_target_status(...)`."""
        return json_safe(
            self.core.get_target_status(
                include_halt_source_window=include_halt_source_window,
                target_hart=target_hart,
            )
        )

    def read(
        self,
        items: Sequence[Union[str, Dict[str, Any]]],
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Shortcut for `core.read_target_values(...)` (accepts expression strings or ReadItem dicts)."""
        norm_items = [{"expr": it} if isinstance(it, str) else dict(it) for it in items]
        return json_safe(self.core.read_target_values(items=norm_items, target_hart=target_hart))

    def read_one(
        self,
        expr: str,
        var_type: str = "auto",
        frac_bits: int = 0,
        bitfields: Optional[Dict[str, str]] = None,
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Reads a single C expression or raw 0x hex address and returns its result record."""
        item: Dict[str, Any] = {"expr": expr, "var_type": var_type, "frac_bits": frac_bits}
        if bitfields:
            item["bitfields"] = bitfields
        res = self.core.read_target_values(items=[item], target_hart=target_hart)
        results = res.get("results") or []
        if not res.get("ok") or not results:
            return json_safe({"ok": False, "expr": expr, "error": res.get("error") or "No result returned"})
        rec = dict(results[0])
        rec["ok"] = rec.get("status") == "OK"
        return json_safe(rec)

    def write(
        self,
        writes: Sequence[Dict[str, Any]],
        verify_readback: bool = True,
        dry_run: bool = False,
        reason: str = "",
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Policy-gated shortcut for `core.write_target_values(...)` (enforces allowlists, clamps, and rollback)."""
        return json_safe(
            self.core.write_target_values(
                writes=list(writes),
                verify_readback=verify_readback,
                dry_run=dry_run,
                reason=reason,
                target_hart=target_hart,
            )
        )

    def rollback(
        self,
        mode: Literal["all_to_initial", "last_transaction"] = "last_transaction",
        symbols: Optional[List[str]] = None,
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Shortcut for `core.rollback_target_writes(...)`."""
        return json_safe(self.core.rollback_target_writes(mode=mode, symbols=symbols, target_hart=target_hart))

    def capture_buffer(self, base_expr: str, **kwargs: Any) -> Dict[str, Any]:
        """Shortcut for `core.capture_memory_buffer(...)`."""
        return json_safe(self.core.capture_memory_buffer(base_expr=base_expr, **kwargs))

    def capture_series(self, channels: Sequence[Union[str, Dict[str, Any]]], **kwargs: Any) -> Dict[str, Any]:
        """Shortcut for `core.capture_time_series(...)`."""
        norm_ch = [{"expr": c} if isinstance(c, str) else dict(c) for c in channels]
        return json_safe(self.core.capture_time_series(channels=norm_ch, **kwargs))

    def analyze(self, capture_id: str, **kwargs: Any) -> Dict[str, Any]:
        """Shortcut for `core.analyze_waveform(...)`."""
        return json_safe(self.core.analyze_waveform(capture_id=capture_id, **kwargs))

    def eval_condition(self, expr: str, target_hart: Optional[str] = None) -> Dict[str, Any]:
        """
        Read-only evaluation of a C/Python boolean expression over DWARF globals, struct/pointer
        chains, raw memory (*0xAddr / mem32()), and RISC-V CPU registers ($pc, $ra, $sp, $a0..$a7).
        """
        res = self.core.evaluate_conditions([expr], target_hart=target_hart)
        evals = res.get("evaluations") or []
        if not res.get("ok") or not evals:
            return json_safe({"ok": False, "expr": expr, "error": res.get("error") or "No result returned"})
        return json_safe(evals[0])

    def eval_conditions(self, conditions: Sequence[str], target_hart: Optional[str] = None) -> Dict[str, Any]:
        """Batch read-only evaluation of 1..16 C/register boolean expressions inside a single JTAG session."""
        return json_safe(self.core.evaluate_conditions(conditions=conditions, target_hart=target_hart))

    # --- Tool registration ---

    def add_tool(
        self,
        fn: Callable[..., Any],
        *,
        name: Optional[str] = None,
        title: Optional[str] = None,
        description: Optional[str] = None,
        read_only: bool = True,
        destructive: Optional[bool] = None,
        idempotent: Optional[bool] = None,
        open_world: bool = False,
        input_schema: Optional[Dict[str, Any]] = None,
    ) -> Callable[..., Any]:
        if not callable(fn):
            msg = f"[{os.path.basename(self.source_path)}] Cannot register non-callable object {fn!r}."
            self._errors_out.append(msg)
            log_stderr(f"Extension error: {msg}")
            return fn

        tool_name = (name or getattr(fn, "__name__", "")).strip()
        if not _TOOL_NAME_RE.match(tool_name):
            msg = (
                f"[{os.path.basename(self.source_path)}] Invalid tool name {tool_name!r} "
                "(must match ^[a-zA-Z][a-zA-Z0-9_-]{0,63}$)."
            )
            self._errors_out.append(msg)
            log_stderr(f"Extension error: {msg}")
            return fn

        if tool_name in self._reserved_names:
            msg = (
                f"[{os.path.basename(self.source_path)}] Tool name {tool_name!r} collides with a built-in "
                "or already-registered tool and was skipped."
            )
            self._errors_out.append(msg)
            log_stderr(f"Extension warning: {msg}")
            return fn

        doc_desc = (description or inspect.getdoc(fn) or f"Custom user tool '{tool_name}'.").strip()
        human_title = (title or tool_name.replace("_", " ").replace("-", " ").title()).strip()
        eff_ro = bool(read_only)
        eff_destr = (not eff_ro) if destructive is None else bool(destructive)
        eff_idemp = eff_ro if idempotent is None else bool(idempotent)
        schema = dict(input_schema) if isinstance(input_schema, dict) else infer_json_schema_from_callable(fn)

        @functools.wraps(fn)
        def _safe_wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                out = fn(*args, **kwargs)
                return json_safe(out)
            except Exception as exc:
                return json_safe(
                    {
                        "ok": False,
                        "tool": tool_name,
                        "extension": os.path.basename(self.source_path),
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )

        _safe_wrapper.__doc__ = doc_desc

        self._reserved_names.add(tool_name)
        self._registered_out.append(
            {
                "name": tool_name,
                "fn": _safe_wrapper,
                "description": doc_desc,
                "annotations": {
                    "title": human_title,
                    "readOnlyHint": eff_ro,
                    "destructiveHint": eff_destr,
                    "idempotentHint": eff_idemp,
                    "openWorldHint": bool(open_world),
                },
                "inputSchema": schema,
                "source": self.source_path,
            }
        )
        return fn

    def tool(
        self,
        _fn: Optional[Callable[..., Any]] = None,
        *,
        name: Optional[str] = None,
        title: Optional[str] = None,
        description: Optional[str] = None,
        read_only: bool = True,
        destructive: Optional[bool] = None,
        idempotent: Optional[bool] = None,
        open_world: bool = False,
        input_schema: Optional[Dict[str, Any]] = None,
    ) -> Callable[..., Any]:
        """Decorator `@api.tool` or `@api.tool(read_only=False, ...)` to register a custom MCP tool."""
        def _decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            return self.add_tool(
                func,
                name=name,
                title=title,
                description=description,
                read_only=read_only,
                destructive=destructive,
                idempotent=idempotent,
                open_world=open_world,
                input_schema=input_schema,
            )

        if callable(_fn):
            return _decorator(_fn)
        return _decorator


# =========================================================================
# STARTUP DISCOVERY & FAULT-ISOLATED MODULE LOADER
# =========================================================================

def _expand_extension_targets(
    explicit_paths: Sequence[str],
    auto_discover_dir: Optional[str],
) -> Tuple[List[str], List[str]]:
    """
    Expands explicit `.py` files / folders and optional auto-discovered `mcp_extensions/` folder
    into a deduplicated ordered list of `.py` file paths.
    Returns (py_files, errors).
    """
    py_files: List[str] = []
    seen_real: Set[str] = set()
    errors: List[str] = []

    def _add_file(fp: str) -> None:
        real_key = os.path.normcase(os.path.realpath(fp))
        if real_key not in seen_real:
            seen_real.add(real_key)
            py_files.append(os.path.abspath(fp))

    if auto_discover_dir and os.path.isdir(auto_discover_dir):
        for entry in sorted(os.listdir(auto_discover_dir)):
            if entry.startswith(("_", ".")) or not entry.lower().endswith(".py"):
                continue
            full_p = os.path.join(auto_discover_dir, entry)
            if os.path.isfile(full_p):
                _add_file(full_p)

    for raw_p in explicit_paths:
        if not raw_p or not str(raw_p).strip():
            continue
        exp_p = os.path.abspath(os.path.expandvars(os.path.expanduser(str(raw_p).strip())))
        if os.path.isfile(exp_p):
            if not exp_p.lower().endswith(".py"):
                errors.append(f"Extension file must be a .py script: {exp_p!r}")
                continue
            _add_file(exp_p)
        elif os.path.isdir(exp_p):
            for entry in sorted(os.listdir(exp_p)):
                if entry.startswith(("_", ".")) or not entry.lower().endswith(".py"):
                    continue
                full_p = os.path.join(exp_p, entry)
                if os.path.isfile(full_p):
                    _add_file(full_p)
        else:
            errors.append(f"Configured MCP extension path not found: {exp_p!r}")

    return py_files, errors


def load_user_extensions(
    core: HeadlessDebuggerCore,
    builtin_tool_names: Set[str],
    explicit_paths: Optional[Sequence[str]] = None,
    auto_discover_dir: Optional[str] = None,
    disabled: bool = False,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    Loads local/private user MCP tool modules at server startup.
    Returns (custom_tool_specs, extension_summary_dict).
    """
    summary: Dict[str, Any] = {
        "enabled": not bool(disabled),
        "auto_discover_dir": os.path.abspath(auto_discover_dir) if auto_discover_dir else None,
        "auto_discover_dir_exists": bool(auto_discover_dir and os.path.isdir(auto_discover_dir)),
        "configured_paths": [str(p) for p in (explicit_paths or []) if str(p).strip()],
        "loaded_modules": [],
        "custom_tools": [],
        "errors": [],
    }

    if disabled:
        return [], summary

    py_files, path_errors = _expand_extension_targets(
        explicit_paths=explicit_paths or [],
        auto_discover_dir=auto_discover_dir,
    )
    for err in path_errors:
        summary["errors"].append(err)
        log_stderr(f"Extension warning: {err}")

    reserved = set(builtin_tool_names)
    custom_tools: List[Dict[str, Any]] = []

    for py_fp in py_files:
        short_hash = hashlib.sha1(os.path.normcase(py_fp).encode("utf-8")).hexdigest()[:10]
        stem = re.sub(r"[^a-zA-Z0-9_]", "_", os.path.splitext(os.path.basename(py_fp))[0])
        mod_name = f"_riscv_mcp_user_ext_{stem}_{short_hash}"

        try:
            spec = importlib.util.spec_from_file_location(mod_name, py_fp)
            if spec is None or spec.loader is None:
                raise RuntimeError(f"Could not create Python module spec for {py_fp!r}")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        except Exception as exc:
            msg = f"Failed importing extension {py_fp!r}: {type(exc).__name__}: {exc}"
            summary["errors"].append(msg)
            log_stderr(f"Extension error: {msg}")
            continue

        reg_fn = getattr(module, "register_tools", None) or getattr(module, "register_mcp_tools", None)
        if not callable(reg_fn):
            msg = f"Extension {py_fp!r} does not define a callable `register_tools(api)` function; skipped."
            summary["errors"].append(msg)
            log_stderr(f"Extension warning: {msg}")
            continue

        mod_tools: List[Dict[str, Any]] = []
        mod_errors: List[str] = []
        api = ExtensionToolAPI(
            core=core,
            source_path=py_fp,
            reserved_names=reserved,
            registered_out=mod_tools,
            errors_out=mod_errors,
        )

        try:
            reg_fn(api)
        except Exception as exc:
            msg = f"Error inside register_tools() of {py_fp!r}: {type(exc).__name__}: {exc}"
            summary["errors"].append(msg)
            log_stderr(f"Extension error: {msg}")
            continue

        summary["errors"].extend(mod_errors)
        custom_tools.extend(mod_tools)
        summary["loaded_modules"].append(
            {
                "path": py_fp,
                "tools": [t["name"] for t in mod_tools],
            }
        )
        summary["custom_tools"].extend(t["name"] for t in mod_tools)

    return custom_tools, summary
