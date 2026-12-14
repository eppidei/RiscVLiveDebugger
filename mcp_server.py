# mcp_server.py
"""
Headless MCP (Model Context Protocol) server entry point for the RISC-V Live Tuner & Telemetry Debugger.

Exposes the 11 v1 tools over `stdio` transport (official Python `mcp`/`fastmcp` SDK if installed,
with automatic fallback to a zero-dependency stdlib JSON-RPC 2.0 `stdio` server).
Supports global target hart discovery/fallback (`--target-hart`), pre-CFG OpenOCD arguments
(`--extra-ocd-cmds`, e.g. `set DEVICE MPFS`), and pre-start JTAG clock speed overrides (`--jtag-speed-khz`).
"""
from __future__ import annotations

import argparse
import inspect
import json
import os
import sys
from typing import Any, Dict, List, Literal, Optional, Sequence, Union

from mcp_core import HeadlessDebuggerCore
from mcp_support import (
    SERVER_NAME,
    SERVER_VERSION,
    ValidVarType,
    WritePolicy,
    json_safe,
    log_stderr,
)

__all__ = [
    "SERVER_NAME",
    "SERVER_VERSION",
    "WritePolicy",
    "HeadlessDebuggerCore",
    "StdlibStdioMCPServer",
    "build_tool_registry",
    "create_core_from_args",
    "main",
]


_READ_ITEM_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "expr": {
            "type": "string",
            "description": "C variable, struct.field, ptr->field, array[idx], or 0x hex RAM address.",
        },
        "var_type": {
            "type": "string",
            "enum": ["auto", "uint8", "uint16", "uint32", "int8", "int16", "int32", "float"],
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
            "type": "number",
            "description": "Numeric engineering or integer value to write.",
        },
        "var_type": {
            "type": "string",
            "enum": ["auto", "uint8", "uint16", "uint32", "int8", "int16", "int32", "float"],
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


def build_tool_registry(core: HeadlessDebuggerCore) -> List[Dict[str, Any]]:
    """Defines the 11 v1 MCP tools, their typed callables, MCP ToolAnnotations, and JSON Schemas."""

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
    ) -> Dict[str, Any]:
        """Load .elf / .map / .lst symbols, OpenOCD .cfg, C source roots, global target hart ('auto', name, or index), extra pre-CFG OCD commands (e.g. 'set DEVICE MPFS'), and JTAG speed override (kHz)."""
        return core.load_firmware_context(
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
        )

    def get_riscv_config(
        include_cfg_text: bool = False,
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Inspect OpenOCD RISC-V target/hart discovery, global hart indicator, SMP/MPFS hints, extra OCD args, JTAG clock speed (cfg vs override vs live), and SBA vs Program Buffer hints."""
        return core.get_riscv_config(include_cfg_text=include_cfg_text, target_hart=target_hart)

    def query_symbols_and_types(
        query: str = "",
        kind: Literal["all", "vars", "funcs", "structs"] = "all",
        expressions: List[str] = [],
        limit: int = 50,
    ) -> Dict[str, Any]:
        """Search variables, functions, and DWARF structs/unions, resolve C expressions, and audit volatile/uncached placement."""
        return core.query_symbols_and_types(query=query, kind=kind, expressions=expressions, limit=limit)

    def inspect_source_context(
        function_name: Optional[str] = None,
        file_line: Optional[str] = None,
        pc_addr: Optional[str] = None,
        context_lines: int = 15,
    ) -> Dict[str, Any]:
        """Read a C source code window around a function, file.c:line, or PC hex address and correlate referenced global symbols."""
        return core.inspect_source_context(
            function_name=function_name,
            file_line=file_line,
            pc_addr=pc_addr,
            context_lines=context_lines,
        )

    def get_target_status(
        include_halt_source_window: bool = True,
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Check OpenOCD connection, global hart indicator, running/halted state, active hardware triggers, and halted PC/RA/SP/C-source context without resuming."""
        return core.get_target_status(
            include_halt_source_window=include_halt_source_window,
            target_hart=target_hart,
        )

    def read_target_values(
        items: List[Dict[str, Any]],
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Batch-read 1..32 C expressions (globals, struct.field, ptr->field, array[idx], hex) with DWARF auto-typing, Q-format scaling, and micro-halt slicing."""
        return core.read_target_values(items=items, target_hart=target_hart)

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
    ) -> Dict[str, Any]:
        """Sample 1..8 C expressions in lockstep over time (interval_ms >= 50, JTAG duty-cycle guarded) into a server-side capture_id."""
        return core.capture_time_series(
            channels=channels,
            num_samples=num_samples,
            interval_ms=interval_ms,
            save_csv_path=save_csv_path,
            target_hart=target_hart,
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
        return core.write_target_values(
            writes=writes,
            verify_readback=verify_readback,
            dry_run=dry_run,
            reason=reason,
            target_hart=target_hart,
        )

    def rollback_target_writes(
        mode: Literal["all_to_initial", "last_transaction"] = "all_to_initial",
        symbols: Optional[List[str]] = None,
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Atomically restore modified target RAM variables to their pre-session initial baseline or undo the last write transaction."""
        return core.rollback_target_writes(mode=mode, symbols=symbols, target_hart=target_hart)

    def _ro_ann(title: str, idempotent: bool = True) -> Dict[str, Any]:
        return {
            "title": title,
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": idempotent,
            "openWorldHint": False,
        }

    return [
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
                        "enum": ["auto", "uint8", "uint16", "uint32", "int8", "int16", "int32", "float"],
                        "default": "auto",
                    },
                    "frac_bits": {"type": "integer", "default": 0},
                    "sample_rate_hz": {"type": ["number", "null"], "default": None},
                    "ring_head_expr": {"type": ["string", "null"], "default": None},
                    "save_csv_path": {"type": ["string", "null"], "default": None},
                    "target_hart": {"type": ["string", "null"], "default": None},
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


class StdlibStdioMCPServer:
    """Zero-dependency MCP JSON-RPC 2.0 `stdio` server (newline-delimited & Content-Length framing)."""

    SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")

    def __init__(self, tools: List[Dict[str, Any]]):
        self._tools = tools
        self._tool_map: Dict[str, Dict[str, Any]] = {t["name"]: t for t in tools}

    def handle_rpc_dict(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if "id" not in msg:
            return None
        method = msg.get("method")
        msg_id = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or "2025-03-26")
            negotiated = client_proto if client_proto in self.SUPPORTED_PROTOCOLS else self.SUPPORTED_PROTOCOLS[0]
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
                            "description": (inspect.getdoc(t["fn"]) or "").strip(),
                            "inputSchema": t["inputSchema"],
                            "annotations": t["annotations"],
                        }
                        for t in self._tools
                    ]
                },
            }

        if method == "tools/call":
            t_name = params.get("name")
            t_args = params.get("arguments") or {}
            spec = self._tool_map.get(str(t_name))
            if not spec:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32602, "message": f"Unknown tool: {t_name!r}"},
                }
            try:
                sig = inspect.signature(spec["fn"])
                filtered_kwargs = {k: v for k, v in t_args.items() if k in sig.parameters}
                raw_res = json_safe(spec["fn"](**filtered_kwargs))
                text_json = json.dumps(raw_res, ensure_ascii=False, allow_nan=False)
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "content": [{"type": "text", "text": text_json}],
                        "structuredContent": raw_res,
                        "isError": not bool(raw_res.get("ok", True)) if isinstance(raw_res, dict) else False,
                    },
                }
            except Exception as e:
                err_obj = {"ok": False, "error": str(e)}
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(err_obj)}],
                        "structuredContent": err_obj,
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
                length = int(stripped.split(b":", 1)[1].strip())
                while True:
                    hdr = in_stream.readline()
                    if not hdr or hdr in (b"\r\n", b"\n"):
                        break
                body = in_stream.read(length)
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

    srv = server_cls(SERVER_NAME)
    tool_sig = inspect.signature(srv.tool)
    supports_annotations_kw = "annotations" in tool_sig.parameters
    supports_direct_hints = "readOnlyHint" in tool_sig.parameters

    for t in tools:
        ann_dict = t["annotations"]
        kwargs: Dict[str, Any] = {"name": t["name"], "description": inspect.getdoc(t["fn"]) or ""}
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


def _parse_cli_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Headless MCP server (stdio) for the RISC-V Live Tuner & Telemetry Debugger."
    )
    p.add_argument("--ocd-host", default=os.environ.get("RISCV_MCP_OCD_HOST", "127.0.0.1"))
    p.add_argument("--ocd-port", type=int, default=int(os.environ.get("RISCV_MCP_OCD_PORT", "6666")))
    p.add_argument(
        "--target-hart",
        default=os.environ.get("RISCV_MCP_TARGET_HART") or None,
        help="Global target hart/core ('auto', discovered target name, or hart index e.g. '0', 'hart1', 'u54_1')",
    )
    p.add_argument("--ocd-exe", default=os.environ.get("RISCV_MCP_OCD_EXE") or None, help="Optional OpenOCD binary path")
    p.add_argument("--ocd-cfg", default=os.environ.get("RISCV_MCP_OCD_CFG") or None, help="Optional OpenOCD .cfg path")
    p.add_argument(
        "--extra-ocd-cmds",
        default=os.environ.get("RISCV_MCP_EXTRA_OCD_CMDS") or "",
        help="Optional pre-CFG OpenOCD Tcl/CLI overrides (e.g. 'set DEVICE MPFS' or '--command \"set DEVICE MPFS\"')",
    )
    p.add_argument(
        "--jtag-speed-khz",
        default=os.environ.get("RISCV_MCP_JTAG_SPEED_KHZ") or None,
        help="Optional pre-start JTAG clock speed override in kHz (e.g. 2000) or 'Default (.cfg)'",
    )
    p.add_argument("--elf", default=os.environ.get("RISCV_MCP_ELF") or None, help="Optional initial .elf path")
    p.add_argument("--map", default=os.environ.get("RISCV_MCP_MAP") or None, help="Optional initial .map path")
    p.add_argument("--lst", default=os.environ.get("RISCV_MCP_LST") or None, help="Optional initial .lst path")
    p.add_argument("--source-root", action="append", default=[], help="C source root directory (repeatable)")
    p.add_argument(
        "--allow-writes",
        action="store_true",
        default=(os.environ.get("RISCV_MCP_ALLOW_WRITES", "").strip().lower() in ("1", "true", "yes")),
        help="Enable supervisor RAM writes (controlled strictly at server launch)",
    )
    p.add_argument(
        "--policy",
        default=os.environ.get("RISCV_MCP_WRITE_POLICY") or None,
        help="Optional JSON write-policy file (allowed_symbols, allowed_address_ranges, clamps)",
    )
    p.add_argument(
        "--context-snapshot",
        default=os.environ.get("RISCV_MCP_CONTEXT_SNAPSHOT") or None,
        help="Optional JSON snapshot file from an active human session",
    )
    p.add_argument(
        "--stdlib-stdio",
        action="store_true",
        help="Force built-in zero-dependency stdio JSON-RPC server even if `mcp` package is installed",
    )
    p.add_argument(
        "--self-test",
        action="store_true",
        help="Print registered tool summary, hart indicator, OpenOCD launch overrides & write policy to stdout and exit",
    )
    return p.parse_args(argv)


def create_core_from_args(args: argparse.Namespace) -> HeadlessDebuggerCore:
    env_roots = [r for r in os.environ.get("RISCV_MCP_SOURCE_ROOTS", "").split(os.pathsep) if r.strip()]
    all_roots = list(args.source_root or []) + env_roots

    policy = WritePolicy(allow_writes_flag=args.allow_writes, policy_path=args.policy)
    if policy.load_error:
        log_stderr(f"WARNING: {policy.load_error}")

    core = HeadlessDebuggerCore(
        write_policy=policy,
        ocd_host=args.ocd_host,
        ocd_port=args.ocd_port,
        target_hart=args.target_hart,
        extra_ocd_cmds=args.extra_ocd_cmds,
        jtag_speed_khz=args.jtag_speed_khz,
        ocd_exe_path=args.ocd_exe,
        context_snapshot_path=args.context_snapshot,
    )

    if any([args.elf, args.map, args.lst, args.ocd_cfg, all_roots, args.target_hart, args.extra_ocd_cmds, args.jtag_speed_khz]):
        res = core.load_firmware_context(
            elf_path=args.elf,
            map_path=args.map,
            lst_path=args.lst,
            ocd_cfg_path=args.ocd_cfg,
            source_roots=all_roots or None,
            ocd_host=args.ocd_host,
            ocd_port=args.ocd_port,
            target_hart=args.target_hart,
            extra_ocd_cmds=args.extra_ocd_cmds if args.extra_ocd_cmds else None,
            jtag_speed_khz=args.jtag_speed_khz,
            ocd_exe_path=args.ocd_exe,
        )
        if not res.get("ok"):
            log_stderr(f"Initial context warning: {res.get('error')}")

    return core


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_cli_args(argv)
    core = create_core_from_args(args)
    tools = build_tool_registry(core)

    if args.self_test:
        _, sdk_lbl = (None, None) if args.stdlib_stdio else _try_build_sdk_server(tools)
        report = {
            "ok": True,
            "server": SERVER_NAME,
            "version": SERVER_VERSION,
            "transport_backend": sdk_lbl or "stdlib_stdio_jsonrpc",
            "tool_count": len(tools),
            "tools": [t["name"] for t in tools],
            "ocd_endpoint": f"{core.ocd_host}:{core.ocd_port}",
            "hart_indicator": core.get_hart_indicator_status(),
            "openocd_launch_config": core.get_openocd_launch_config(),
            "write_policy": core.write_policy.to_summary_dict(),
        }
        print(json.dumps(report, indent=2))
        return 0

    if not args.stdlib_stdio:
        sdk_srv, sdk_lbl = _try_build_sdk_server(tools)
        if sdk_srv is not None:
            log_stderr(
                f"Starting {SERVER_NAME} v{SERVER_VERSION} via {sdk_lbl} "
                f"(OCD {core.ocd_host}:{core.ocd_port}, hart={core.target_hart or 'auto'}, "
                f"writes_enabled={core.write_policy.writes_enabled})"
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
        f"writes_enabled={core.write_policy.writes_enabled})"
    )
    StdlibStdioMCPServer(tools).run_stdio()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())