# core/telemetry_export.py
"""
Telemetry & Memory Snapshot Exporter for MATLAB (.mat), CSV (.csv), and JSON (.json).

Produces analysis-ready files from paused or live GUI workspace snapshots:
  - MATLAB Level-5 MAT-file (.mat): Uses scipy.io.savemat (compressed) when available,
    with a zero-dependency pure-Python Level-5 MAT-file binary writer fallback so
    `S = load('capture.mat')` works in MATLAB and GNU Octave in any environment.
  - Wide CSV table (.csv): Strict header-first layout compatible with MATLAB
    `readtable('capture.csv')`, Python `pandas.read_csv()`, and Excel.
  - Strict RFC-8259 JSON (.json): Compatible with MATLAB `jsondecode(fileread(...))`
    and Python `json.load()`, preserving exact 64-bit hex strings alongside numeric values.
"""
import csv
import datetime
import json
import math
import os
import re
import struct
import zlib

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

try:
    from scipy.io import savemat as _scipy_savemat
except ImportError:  # pragma: no cover
    _scipy_savemat = None


_MATLAB_ID_MAX = 63
_NON_ALNUM_RE = re.compile(r"[^A-Za-z0-9_]+")


def sanitize_matlab_field(raw_name: str, used_names: set = None, prefix: str = "ch") -> str:
    """
    Converts an arbitrary C expression / symbol / hex address (e.g. 'g_ctrl.pid.kp',
    'buf[2]', '0x60000000') into a valid, unique MATLAB struct field name (1..63 chars,
    matching ^[A-Za-z][A-Za-z0-9_]*$).
    """
    s = (raw_name or "").strip()
    if s.lower().startswith("0x"):
        s = f"addr_{s}"
    s = _NON_ALNUM_RE.sub("_", s).strip("_")
    if not s:
        s = prefix
    elif not s[0].isalpha():
        s = f"{prefix}_{s}"

    s = s[:_MATLAB_ID_MAX]
    if used_names is None:
        return s

    candidate = s
    suffix_idx = 2
    while candidate in used_names:
        tail = f"_{suffix_idx}"
        candidate = f"{s[:_MATLAB_ID_MAX - len(tail)]}{tail}"
        suffix_idx += 1
    used_names.add(candidate)
    return candidate


def _json_safe_number(val):
    """Converts non-finite floats (NaN/Inf) to None so JSON stays strict RFC-8259 (for MATLAB jsondecode)."""
    if isinstance(val, float):
        return val if math.isfinite(val) else None
    return val


def _json_sanitize(obj):
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {str(k): _json_sanitize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_sanitize(v) for v in obj]
    return obj


def interpolate_time_at_x(xs: list, t_s: list, target_x) -> float:
    """Linearly interpolates relative time (seconds) at fractional or integer sample index target_x."""
    if target_x is None or not xs or len(xs) != len(t_s):
        return float("nan")
    try:
        tx = float(target_x)
    except (TypeError, ValueError):
        return float("nan")
    if not math.isfinite(tx):
        return float("nan")
    if len(xs) == 1:
        return float(t_s[0])
    if tx <= xs[0]:
        dt = (t_s[1] - t_s[0]) / max(1e-9, float(xs[1] - xs[0]))
        return float(t_s[0] + (tx - xs[0]) * dt)
    if tx >= xs[-1]:
        dt = (t_s[-1] - t_s[-2]) / max(1e-9, float(xs[-1] - xs[-2]))
        return float(t_s[-1] + (tx - xs[-1]) * dt)
    for k in range(len(xs) - 1):
        x0, x1 = float(xs[k]), float(xs[k + 1])
        if x0 <= tx <= x1:
            frac = (tx - x0) / max(1e-9, x1 - x0)
            return float(t_s[k] + frac * (t_s[k + 1] - t_s[k]))
    return float("nan")


# =====================================================================
# PURE-PYTHON MATLAB LEVEL-5 (.MAT) FALLBACK WRITER
# =====================================================================
# MAT-File Level 5 data types & array classes
_MI_INT8 = 1
_MI_UINT8 = 2
_MI_INT16 = 3
_MI_UINT16 = 4
_MI_INT32 = 5
_MI_UINT32 = 6
_MI_DOUBLE = 9
_MI_INT64 = 12
_MI_UINT64 = 13
_MI_MATRIX = 14
_MI_COMPRESSED = 15

_MX_CELL_CLASS = 1
_MX_STRUCT_CLASS = 2
_MX_CHAR_CLASS = 4
_MX_DOUBLE_CLASS = 6
_MX_INT8_CLASS = 8
_MX_UINT8_CLASS = 9
_MX_INT16_CLASS = 10
_MX_UINT16_CLASS = 11
_MX_INT32_CLASS = 12
_MX_UINT32_CLASS = 13
_MX_INT64_CLASS = 14
_MX_UINT64_CLASS = 15


def _pad8(data: bytes) -> bytes:
    rem = len(data) % 8
    return data if rem == 0 else (data + b"\x00" * (8 - rem))


def _mat_element(mi_type: int, payload: bytes) -> bytes:
    return struct.pack("<II", mi_type, len(payload)) + _pad8(payload)


def _mat_header_element(mx_class: int, rows: int, cols: int, name: str = "") -> bytes:
    flags = _mat_element(_MI_UINT32, struct.pack("<II", mx_class, 0))
    dims = _mat_element(_MI_INT32, struct.pack("<ii", int(rows), int(cols)))
    name_bytes = name.encode("ascii", errors="replace")
    arr_name = _mat_element(_MI_INT8, name_bytes)
    return flags + dims + arr_name


def _encode_mat_char(text: str, name: str = "") -> bytes:
    s = str(text or "")
    u16 = [ord(c) if ord(c) < 0x10000 else ord("?") for c in s]
    rows = 1 if len(u16) > 0 else 0
    cols = len(u16)
    hdr = _mat_header_element(_MX_CHAR_CLASS, rows, cols, name)
    body = _mat_element(_MI_UINT16, struct.pack(f"<{len(u16)}H", *u16) if u16 else b"")
    return _mat_element(_MI_MATRIX, hdr + body)


def _encode_mat_numeric_row(values, mx_class: int, mi_type: int, fmt_char: str, name: str = "") -> bytes:
    seq = list(values)
    rows = 1 if len(seq) > 0 else 0
    cols = len(seq)
    hdr = _mat_header_element(mx_class, rows, cols, name)
    raw = struct.pack(f"<{len(seq)}{fmt_char}", *seq) if seq else b""
    body = _mat_element(mi_type, raw)
    return _mat_element(_MI_MATRIX, hdr + body)


def _encode_mat_scalar_or_value(val, name: str = "") -> bytes:
    if isinstance(val, dict):
        return _encode_mat_struct(val, name=name)
    if isinstance(val, str):
        return _encode_mat_char(val, name=name)
    if isinstance(val, bool):
        return _encode_mat_numeric_row([1 if val else 0], _MX_UINT8_CLASS, _MI_UINT8, "B", name=name)
    if isinstance(val, int):
        if 0 <= val <= 0xFFFFFFFFFFFFFFFF:
            if val > 0x7FFFFFFFFFFFFF:
                return _encode_mat_numeric_row([val], _MX_UINT64_CLASS, _MI_UINT64, "Q", name=name)
            return _encode_mat_numeric_row([float(val)], _MX_DOUBLE_CLASS, _MI_DOUBLE, "d", name=name)
        if -(1 << 63) <= val < 0:
            return _encode_mat_numeric_row([val], _MX_INT64_CLASS, _MI_INT64, "q", name=name)
        return _encode_mat_numeric_row([float(val)], _MX_DOUBLE_CLASS, _MI_DOUBLE, "d", name=name)
    if isinstance(val, float):
        return _encode_mat_numeric_row([val], _MX_DOUBLE_CLASS, _MI_DOUBLE, "d", name=name)
    if isinstance(val, tuple) and len(val) == 2 and isinstance(val[0], str) and val[0].startswith("__typed_"):
        tag, seq = val
        type_map = {
            "__typed_uint8__": (_MX_UINT8_CLASS, _MI_UINT8, "B"),
            "__typed_int8__": (_MX_INT8_CLASS, _MI_INT8, "b"),
            "__typed_uint16__": (_MX_UINT16_CLASS, _MI_UINT16, "H"),
            "__typed_int16__": (_MX_INT16_CLASS, _MI_INT16, "h"),
            "__typed_uint32__": (_MX_UINT32_CLASS, _MI_UINT32, "I"),
            "__typed_int32__": (_MX_INT32_CLASS, _MI_INT32, "i"),
            "__typed_uint64__": (_MX_UINT64_CLASS, _MI_UINT64, "Q"),
            "__typed_int64__": (_MX_INT64_CLASS, _MI_INT64, "q"),
            "__typed_double__": (_MX_DOUBLE_CLASS, _MI_DOUBLE, "d"),
        }
        if tag == "__typed_cellstr__":
            return _encode_mat_cellstr(seq, name=name)
        mx_c, mi_t, fc = type_map[tag]
        return _encode_mat_numeric_row(seq, mx_c, mi_t, fc, name=name)
    if np is not None and isinstance(val, np.ndarray):
        dt = val.dtype
        flat = val.reshape(-1).tolist()
        if dt == np.uint8:
            return _encode_mat_numeric_row(flat, _MX_UINT8_CLASS, _MI_UINT8, "B", name=name)
        if dt == np.int8:
            return _encode_mat_numeric_row(flat, _MX_INT8_CLASS, _MI_INT8, "b", name=name)
        if dt == np.uint16:
            return _encode_mat_numeric_row(flat, _MX_UINT16_CLASS, _MI_UINT16, "H", name=name)
        if dt == np.int16:
            return _encode_mat_numeric_row(flat, _MX_INT16_CLASS, _MI_INT16, "h", name=name)
        if dt == np.uint32:
            return _encode_mat_numeric_row(flat, _MX_UINT32_CLASS, _MI_UINT32, "I", name=name)
        if dt == np.int32:
            return _encode_mat_numeric_row(flat, _MX_INT32_CLASS, _MI_INT32, "i", name=name)
        if dt == np.uint64:
            return _encode_mat_numeric_row(flat, _MX_UINT64_CLASS, _MI_UINT64, "Q", name=name)
        if dt == np.int64:
            return _encode_mat_numeric_row(flat, _MX_INT64_CLASS, _MI_INT64, "q", name=name)
        if dt == object:
            return _encode_mat_cellstr([str(x) for x in flat], name=name)
        return _encode_mat_numeric_row([float(x) for x in flat], _MX_DOUBLE_CLASS, _MI_DOUBLE, "d", name=name)
    if isinstance(val, list):
        if all(isinstance(x, str) for x in val) and len(val) > 0:
            return _encode_mat_cellstr(val, name=name)
        return _encode_mat_numeric_row([float(x) for x in val], _MX_DOUBLE_CLASS, _MI_DOUBLE, "d", name=name)
    return _encode_mat_char(str(val), name=name)


def _encode_mat_cellstr(strings: list, name: str = "") -> bytes:
    rows = 1 if len(strings) > 0 else 0
    cols = len(strings)
    hdr = _mat_header_element(_MX_CELL_CLASS, rows, cols, name)
    cells = b"".join(_encode_mat_char(str(s), name="") for s in strings)
    return _mat_element(_MI_MATRIX, hdr + cells)


def _encode_mat_struct(d: dict, name: str = "") -> bytes:
    hdr = _mat_header_element(_MX_STRUCT_CLASS, 1, 1, name)
    field_len = 64  # 63 max identifier chars + NUL terminator
    fn_len_el = struct.pack("<II", (4 << 16) | _MI_INT32, field_len)
    if d:
        names_blob = b"".join(
            k.encode("ascii", errors="replace")[:63].ljust(field_len, b"\x00")
            for k in d.keys()
        )
    else:
        names_blob = b""
    fn_el = _mat_element(_MI_INT8, names_blob)
    fields_blob = b"".join(_encode_mat_scalar_or_value(v, name="") for v in d.values())
    return _mat_element(_MI_MATRIX, hdr + fn_len_el + fn_el + fields_blob)


def write_mat_v5_pure_python(filepath: str, mat_dict: dict, compress: bool = True):
    """Writes a MATLAB Level-5 (.mat) file using only the Python standard library."""
    banner = (
        f"MATLAB 5.0 MAT-file, Platform: Python, Created on: "
        f"{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} by RiscVLiveDebugger"
    ).encode("ascii", errors="replace")[:116].ljust(116, b" ")
    subsys = b"\x00" * 8
    endian = struct.pack("<HH", 0x0100, 0x4D49)  # Version 0x0100, little-endian 'IM'

    with open(filepath, "wb") as f:
        f.write(banner + subsys + endian)
        for var_name, val in mat_dict.items():
            elem = _encode_mat_scalar_or_value(val, name=var_name)
            if compress:
                z = zlib.compress(elem)
                f.write(struct.pack("<II", _MI_COMPRESSED, len(z)) + z)
            else:
                f.write(elem)


# =====================================================================
# TYPED ARRAY CONVERSION FOR SCIPY & PURE-PYTHON MAT WRITERS
# =====================================================================
_VAR_TYPE_DTYPE = {
    "uint8": ("uint8", "__typed_uint8__"),
    "int8": ("int8", "__typed_int8__"),
    "uint16": ("uint16", "__typed_uint16__"),
    "int16": ("int16", "__typed_int16__"),
    "uint32": ("uint32", "__typed_uint32__"),
    "int32": ("int32", "__typed_int32__"),
    "uint64": ("uint64", "__typed_uint64__"),
    "int64": ("int64", "__typed_int64__"),
}

_UNSIGNED_BITS_DTYPE = {
    8: ("uint8", "__typed_uint8__"),
    16: ("uint16", "__typed_uint16__"),
    32: ("uint32", "__typed_uint32__"),
    64: ("uint64", "__typed_uint64__"),
}


def _make_mat_row(seq: list, dtype_tag: str, pure_tag: str, use_numpy: bool):
    if use_numpy and np is not None:
        arr = np.asarray(seq, dtype=getattr(np, dtype_tag))
        return arr.reshape((1, len(seq))) if len(seq) > 0 else np.zeros((0, 0), dtype=getattr(np, dtype_tag))
    return (pure_tag, list(seq))


def _make_mat_cellstr(strings: list, use_numpy: bool):
    if use_numpy and np is not None:
        if not strings:
            return np.zeros((0, 0), dtype=object)
        arr = np.empty((1, len(strings)), dtype=object)
        for i, s in enumerate(strings):
            arr[0, i] = str(s)
        return arr
    return ("__typed_cellstr__", [str(s) for s in strings])


def build_mat_dictionary(snapshot: dict, use_numpy: bool = True) -> dict:
    """Builds a MATLAB-compatible struct hierarchy (`meta`, `plots`, `mem_blocks`, `scalars`)."""
    meta_in = snapshot.get("meta", {})
    plots_in = snapshot.get("plots", [])
    mem_in = snapshot.get("mem_blocks", [])
    scalars_in = snapshot.get("scalars", [])

    meta_struct = {
        "exported_at": str(meta_in.get("exported_at", "")),
        "app": str(meta_in.get("app", "RISC-V Live Tuner & Telemetry Dashboard")),
        "paused": _make_mat_row([1 if meta_in.get("paused") else 0], "uint8", "__typed_uint8__", use_numpy),
        "elf_path": str(meta_in.get("elf_path", "")),
        "map_path": str(meta_in.get("map_path", "")),
        "lst_path": str(meta_in.get("lst_path", "")),
        "target_hart": str(meta_in.get("target_hart", "auto")),
        "num_plots": float(len(plots_in)),
        "num_mem_blocks": float(len(mem_in)),
        "num_scalars": float(len(scalars_in)),
    }

    used_plot_names = set()
    plots_struct = {}
    for idx, p in enumerate(plots_in, start=1):
        fname = sanitize_matlab_field(p.get("expr") or f"plot_{idx}", used_plot_names, prefix="plot")
        xs = [float(v) for v in p.get("x", [])]
        ts = [float(v) for v in p.get("t_s", [])]
        ys = [float(v) for v in p.get("y", [])]
        trig_x = p.get("trig_x")
        trig_x_f = float(trig_x) if trig_x is not None else float("nan")
        t0_s = float(p.get("t0_s")) if p.get("t0_s") is not None else float("nan")
        marks = p.get("overlay_marks", [])
        mark_x = [float(m["x_pos"]) for m in marks if m.get("x_pos") is not None]
        mark_t = [
            float(m["t_s"]) if m.get("t_s") is not None else float("nan")
            for m in marks
            if m.get("x_pos") is not None
        ]
        mark_lbls = [str(m.get("label", "TRIG")) for m in marks if m.get("x_pos") is not None]

        plots_struct[fname] = {
            "expr": str(p.get("expr", "")),
            "var_type": str(p.get("var_type", "uint32")),
            "display_fmt": str(p.get("display_fmt", "Dec")),
            "frac_bits": float(p.get("frac_bits", 0)),
            "poll_ms": float(p.get("poll_ms", 500)),
            "aligned": _make_mat_row([1 if p.get("aligned") else 0], "uint8", "__typed_uint8__", use_numpy),
            "x": _make_mat_row(xs, "float64", "__typed_double__", use_numpy),
            "t_s": _make_mat_row(ts, "float64", "__typed_double__", use_numpy),
            "y": _make_mat_row(ys, "float64", "__typed_double__", use_numpy),
            "dt_est_ms": float(p.get("dt_est_ms", p.get("poll_ms", 500))),
            "trig_mode": str(p.get("trig_mode", "Free")),
            "trig_state": str(p.get("trig_state", "IDLE")),
            "trig_cond": str(p.get("trig_cond", "")),
            "trig_level": str(p.get("trig_level", "")),
            "trig_src": str(p.get("trig_src", "Self")),
            "trig_x": trig_x_f,
            "t0_s": t0_s,
            "mark_x": _make_mat_row(mark_x, "float64", "__typed_double__", use_numpy),
            "mark_t_s": _make_mat_row(mark_t, "float64", "__typed_double__", use_numpy),
            "mark_labels": _make_mat_cellstr(mark_lbls, use_numpy),
        }

    used_mem_names = set()
    mem_struct = {}
    for idx, mb in enumerate(mem_in, start=1):
        fname = sanitize_matlab_field(mb.get("expr") or f"mem_{idx}", used_mem_names, prefix="mem")
        bits = int(mb.get("word_bits", 32))
        vtype = str(mb.get("var_type", "uint32"))
        dfmt = str(mb.get("display_fmt", "Dec"))
        raw_words = [int(w) & ((1 << bits) - 1) for w in mb.get("raw_words", [])]
        vals = list(mb.get("values", []))
        addrs = [int(a) & 0xFFFFFFFFFFFFFFFF for a in mb.get("addrs", [])]
        byte_offs = [float(o) for o in mb.get("byte_offsets", [])]
        indices = [float(i) for i in range(len(raw_words))]

        raw_np_dt, raw_pure_dt = _UNSIGNED_BITS_DTYPE.get(bits, ("uint64", "__typed_uint64__"))
        if dfmt == "Float" or vtype not in _VAR_TYPE_DTYPE:
            val_row = _make_mat_row([float(v) for v in vals], "float64", "__typed_double__", use_numpy)
        else:
            v_np_dt, v_pure_dt = _VAR_TYPE_DTYPE[vtype]
            val_row = _make_mat_row([int(v) for v in vals], v_np_dt, v_pure_dt, use_numpy)

        mem_struct[fname] = {
            "expr": str(mb.get("expr", "")),
            "resolved_addr": str(mb.get("resolved_addr", "")),
            "var_type": vtype,
            "display_fmt": dfmt,
            "plot_type": str(mb.get("plot_type", "Bar")),
            "word_bits": float(bits),
            "index": _make_mat_row(indices, "float64", "__typed_double__", use_numpy),
            "byte_offsets": _make_mat_row(byte_offs, "float64", "__typed_double__", use_numpy),
            "addrs": _make_mat_row(addrs, "uint64", "__typed_uint64__", use_numpy),
            "values": val_row,
            "values_double": _make_mat_row([float(v) for v in vals], "float64", "__typed_double__", use_numpy),
            "raw_words": _make_mat_row(raw_words, raw_np_dt, raw_pure_dt, use_numpy),
        }

    used_sc_names = set()
    scalars_struct = {}
    for idx, sc in enumerate(scalars_in, start=1):
        fname = sanitize_matlab_field(sc.get("expr") or f"var_{idx}", used_sc_names, prefix="var")
        has_v = bool(sc.get("has_value", False))
        raw_w = int(sc.get("raw_word") or 0) & 0xFFFFFFFFFFFFFFFF
        num_v = float(sc["value"]) if (has_v and sc.get("value") is not None) else float("nan")

        bf_struct = {}
        used_bf = set()
        for bf_idx, bf in enumerate(sc.get("bitfields", []), start=1):
            bf_key = sanitize_matlab_field(bf.get("name") or f"bf_{bf_idx}", used_bf, prefix="bf")
            bf_raw = int(bf.get("raw") or 0) & 0xFFFFFFFFFFFFFFFF
            bf_struct[bf_key] = {
                "name": str(bf.get("name", "")),
                "range": str(bf.get("range", "")),
                "has_value": _make_mat_row([1 if bf.get("raw") is not None else 0], "uint8", "__typed_uint8__", use_numpy),
                "raw": _make_mat_row([bf_raw], "uint64", "__typed_uint64__", use_numpy),
                "formatted": str(bf.get("formatted", "")),
            }

        scalars_struct[fname] = {
            "widget_type": str(sc.get("widget_type", "ReadMonitor")),
            "expr": str(sc.get("expr", "")),
            "var_type": str(sc.get("var_type", "uint32")),
            "display_fmt": str(sc.get("display_fmt", "Dec")),
            "frac_bits": float(sc.get("frac_bits", 0)),
            "has_value": _make_mat_row([1 if has_v else 0], "uint8", "__typed_uint8__", use_numpy),
            "value": num_v,
            "raw_word": _make_mat_row([raw_w], "uint64", "__typed_uint64__", use_numpy),
            "raw_hex": str(sc.get("raw_hex", "")),
            "formatted": str(sc.get("formatted", "")),
            "bitfields": bf_struct,
        }

    return {
        "meta": meta_struct,
        "plots": plots_struct,
        "mem_blocks": mem_struct,
        "scalars": scalars_struct,
    }


def _write_csv_snapshot(filepath: str, snapshot: dict):
    """Writes a header-first wide CSV table suitable for MATLAB `readtable()`, pandas, and Excel."""
    columns = []  # List of (header_name, values_list)
    used_cols = set()

    for idx, p in enumerate(snapshot.get("plots", []), start=1):
        base = sanitize_matlab_field(p.get("expr") or f"plot_{idx}", used_cols, prefix="plot")
        xs = list(p.get("x", []))
        ts = list(p.get("t_s", []))
        ys = list(p.get("y", []))
        trig_x = p.get("trig_x")
        columns.append((f"{base}_x", [f"{x:g}" if isinstance(x, float) else str(x) for x in xs]))
        columns.append((f"{base}_t_s", [f"{t:.6f}" if math.isfinite(float(t)) else "" for t in ts]))
        columns.append((f"{base}_y", [f"{y:.12g}" if math.isfinite(float(y)) else "NaN" for y in ys]))
        if trig_x is not None:
            columns.append((f"{base}_is_t0", ["1" if x == trig_x else "0" for x in xs]))

    for idx, mb in enumerate(snapshot.get("mem_blocks", []), start=1):
        base = sanitize_matlab_field(mb.get("expr") or f"mem_{idx}", used_cols, prefix="mem")
        bits = int(mb.get("word_bits", 32))
        hex_w = max(2, bits // 4)
        addrs = mb.get("addrs", [])
        vals = mb.get("values", [])
        raw_words = mb.get("raw_words", [])
        columns.append((f"{base}_idx", [str(i) for i in range(len(raw_words))]))
        columns.append((f"{base}_addr_hex", [f"0x{int(a):08X}" for a in addrs]))
        columns.append(
            (
                f"{base}_value",
                [
                    (f"{v:.12g}" if math.isfinite(v) else "NaN") if isinstance(v, float) else str(v)
                    for v in vals
                ],
            )
        )
        columns.append((f"{base}_raw_hex", [f"0x{int(w):0{hex_w}X}" for w in raw_words]))

    for idx, sc in enumerate(snapshot.get("scalars", []), start=1):
        base = sanitize_matlab_field(sc.get("expr") or f"var_{idx}", used_cols, prefix="var")
        has_v = bool(sc.get("has_value", False))
        v = sc.get("value")
        val_str = ""
        if has_v and v is not None:
            val_str = (f"{v:.12g}" if math.isfinite(v) else "NaN") if isinstance(v, float) else str(v)
        columns.append((f"{base}_scalar", [val_str] if has_v else []))
        columns.append((f"{base}_raw_hex", [str(sc.get("raw_hex", ""))] if has_v else []))

    if not columns:
        columns.append(("exported_at", [str(snapshot.get("meta", {}).get("exported_at", ""))]))

    max_rows = max((len(col_vals) for _, col_vals in columns), default=0)
    headers = [h for h, _ in columns]

    with open(filepath, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        for row_idx in range(max_rows):
            writer.writerow([col_vals[row_idx] if row_idx < len(col_vals) else "" for _, col_vals in columns])


def _write_json_snapshot(filepath: str, snapshot: dict):
    """Writes a strict RFC-8259 JSON snapshot (NaN -> null, 64-bit exact hex/decimal strings included)."""
    safe_payload = _json_sanitize(snapshot)
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(safe_payload, f, indent=2, allow_nan=False)


def export_telemetry_snapshot(
    snapshot: dict,
    filepath: str,
    fmt: str = "auto",
    force_pure_python_mat: bool = False,
) -> dict:
    """
    Exports a workspace telemetry & memory snapshot to `.mat`, `.csv`, or `.json`.

    Returns summary dict:
      {"filepath": str, "format": "mat"|"csv"|"json", "writer": str,
       "num_plots": int, "num_mem_blocks": int, "num_scalars": int}
    """
    if not filepath:
        raise ValueError("Export filepath cannot be empty.")

    ext = os.path.splitext(filepath)[1].lower()
    chosen = (fmt or "auto").strip().lower()
    if chosen == "auto":
        if ext == ".csv":
            chosen = "csv"
        elif ext == ".json":
            chosen = "json"
        else:
            chosen = "mat"
            if not ext:
                filepath = filepath + ".mat"

    parent_dir = os.path.dirname(os.path.abspath(filepath))
    if parent_dir and not os.path.isdir(parent_dir):
        os.makedirs(parent_dir, exist_ok=True)

    writer_used = chosen
    if chosen == "mat":
        if _scipy_savemat is not None and np is not None and not force_pure_python_mat:
            mat_dict = build_mat_dictionary(snapshot, use_numpy=True)
            _scipy_savemat(filepath, mat_dict, do_compression=True, oned_as="row")
            writer_used = "scipy.io.savemat"
        else:
            mat_dict = build_mat_dictionary(snapshot, use_numpy=False)
            write_mat_v5_pure_python(filepath, mat_dict, compress=True)
            writer_used = "pure_python_mat_v5"
    elif chosen == "csv":
        _write_csv_snapshot(filepath, snapshot)
        writer_used = "csv"
    elif chosen == "json":
        _write_json_snapshot(filepath, snapshot)
        writer_used = "json"
    else:
        raise ValueError(f"Unsupported export format '{chosen}' (expected 'mat', 'csv', or 'json').")

    return {
        "filepath": os.path.abspath(filepath),
        "format": chosen,
        "writer": writer_used,
        "num_plots": len(snapshot.get("plots", [])),
        "num_mem_blocks": len(snapshot.get("mem_blocks", [])),
        "num_scalars": len(snapshot.get("scalars", [])),
    }
