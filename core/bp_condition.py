# core/bp_condition.py
"""
Safe, zero-eval() conditional breakpoint expression compiler & JTAG evaluator.

Supports C and Python boolean/comparison expressions over:
  - Loaded .elf (DWARF-typed) and .map symbols, struct fields (cfg.kp), arrays (arr[2]),
    pointer chains (ptr->field, *ptr), and symbol addresses (&my_buf)
  - Raw memory dereferences (*0x20002084 or mem8/mem16/mem32/mem64(addr_expr))
  - Type/sign/float casts (int8..int64, uint8..uint64, float32, float64) and abs(x)
  - RISC-V CPU registers ($pc, $ra, $sp, $gp, $tp, $fp, $a0..$a7, $t0..$t6, $s0..$s11, $x0..$x31)
  - 1-based trigger hit counter ($hits / $hit)
"""
import re
import struct
from typing import Any, Dict, List, Optional, Tuple

from core.elf_expr_planner import execute_address_plan
from core.ocd_backend import format_ocd_read_cmd, parse_ocd_scalar_word
from core.symbol_safety import validate_symbol_input


class ConditionCompileError(ValueError):
    """Raised when a breakpoint condition has invalid syntax or unresolved symbols."""


class ConditionEvalError(RuntimeError):
    """Raised when a compiled condition fails at runtime (e.g. NULL pointer deref or div-by-zero)."""


# Canonical OpenOCD RISC-V register names (maps ABI aliases & architectural x0..x31)
RISCV_REG_ALIASES: Dict[str, str] = {
    "pc": "pc",
    "zero": "zero",
    "ra": "ra",
    "sp": "sp",
    "gp": "gp",
    "tp": "tp",
    "fp": "s0",
    "x0": "zero",
    "x1": "ra",
    "x2": "sp",
    "x3": "gp",
    "x4": "tp",
    "x5": "t0",
    "x6": "t1",
    "x7": "t2",
    "x8": "s0",
    "x9": "s1",
    **{f"t{i}": f"t{i}" for i in range(7)},
    **{f"s{i}": f"s{i}" for i in range(12)},
    **{f"a{i}": f"a{i}" for i in range(8)},
    **{f"x{10 + i}": f"a{i}" for i in range(8)},
    **{f"x{18 + i}": f"s{2 + i}" for i in range(10)},
    **{f"x{28 + i}": f"t{3 + i}" for i in range(4)},
}

_BUILTIN_MEM_FUNCS = {
    "mem8": (8, "uint8"),
    "mem16": (16, "uint16"),
    "mem32": (32, "uint32"),
    "mem64": (64, "uint64"),
}

_BUILTIN_CAST_FUNCS = {
    "int8", "uint8",
    "int16", "uint16",
    "int32", "uint32",
    "int64", "uint64",
    "float32", "float64",
    "abs",
}

_KEYWORDS = {
    "and": ("OP", "&&"),
    "or": ("OP", "||"),
    "not": ("OP", "!"),
    "true": ("NUM", 1),
    "True": ("NUM", 1),
    "false": ("NUM", 0),
    "False": ("NUM", 0),
    "NULL": ("NUM", 0),
    "nullptr": ("NUM", 0),
}

_TOKEN_SPEC = re.compile(
    r"""
    \s*(?:
        (?P<OP2><<|>>|<=|>=|==|!=|&&|\|\||->)
      | (?P<HEX>0[xX][0-9a-fA-F][0-9a-fA-F_]*[uUlL]{0,3})
      | (?P<BIN>0[bB][01][01_]*[uUlL]{0,3})
      | (?P<OCT>0[oO][0-7][0-7_]*[uUlL]{0,3})
      | (?P<FLT>(?:\d[\d_]*\.[\d_]*(?:[eE][+-]?[\d_]+)?|\.\d[\d_]*(?:[eE][+-]?[\d_]+)?|\d[\d_]*[eE][+-]?[\d_]+)[fFlL]?)
      | (?P<DEC>\d[\d_]*[uUlL]{0,3})
      | (?P<DOLLAR>\$[a-zA-Z_]\w*)
      | (?P<IDENT>[a-zA-Z_]\w*)
      | (?P<OP1>[<>!~&|^+\-*/%()\[\].,=])
    )
    """,
    re.VERBOSE,
)

_REG_HEX_RE = re.compile(r"0x([0-9a-fA-F]+)")


def _strip_c_int_suffix(raw: str) -> str:
    return raw.rstrip("uUlL").replace("_", "")


def _strip_c_flt_suffix(raw: str) -> str:
    return raw.rstrip("fFlL").replace("_", "")


def tokenize_condition(expr: str) -> List[Tuple[str, Any]]:
    tokens: List[Tuple[str, Any]] = []
    pos = 0
    n = len(expr)
    while pos < n:
        if expr[pos].isspace():
            pos += 1
            continue
        m = _TOKEN_SPEC.match(expr, pos)
        if not m:
            bad = expr[pos : min(n, pos + 12)]
            raise ConditionCompileError(f"Unexpected syntax near '{bad}'.")
        pos = m.end()
        if m.lastgroup == "OP2":
            tokens.append(("OP", m.group("OP2")))
        elif m.lastgroup == "HEX":
            tokens.append(("NUM", int(_strip_c_int_suffix(m.group("HEX")), 16)))
        elif m.lastgroup == "BIN":
            tokens.append(("NUM", int(_strip_c_int_suffix(m.group("BIN")), 2)))
        elif m.lastgroup == "OCT":
            tokens.append(("NUM", int(_strip_c_int_suffix(m.group("OCT")), 8)))
        elif m.lastgroup == "FLT":
            tokens.append(("NUM", float(_strip_c_flt_suffix(m.group("FLT")))))
        elif m.lastgroup == "DEC":
            tokens.append(("NUM", int(_strip_c_int_suffix(m.group("DEC")), 10)))
        elif m.lastgroup == "DOLLAR":
            tokens.append(("DOLLAR", m.group("DOLLAR")))
        elif m.lastgroup == "IDENT":
            ident = m.group("IDENT")
            if ident in _KEYWORDS:
                tokens.append(_KEYWORDS[ident])
            else:
                tokens.append(("IDENT", ident))
        elif m.lastgroup == "OP1":
            op = m.group("OP1")
            if op == "=":
                raise ConditionCompileError(
                    "Use '==' for equality comparison (single '=' assignment is not allowed)."
                )
            tokens.append(("OP", op))
    return tokens


def decode_scalar_bits(raw_uval: int, val_type: str, bits: int = 32):
    """Converts an unsigned raw OpenOCD word into Python int or float matching C DWARF semantics."""
    mask = (1 << bits) - 1 if bits in (8, 16, 32, 64) else 0xFFFFFFFF
    uval = int(raw_uval) & mask

    if val_type == "float":
        return struct.unpack("<f", struct.pack("<I", uval & 0xFFFFFFFF))[0]
    if val_type == "double":
        return struct.unpack("<d", struct.pack("<Q", uval & 0xFFFFFFFFFFFFFFFF))[0]
    if val_type == "int8":
        v = uval & 0xFF
        return v - 0x100 if (v & 0x80) else v
    if val_type == "uint8":
        return uval & 0xFF
    if val_type == "int16":
        v = uval & 0xFFFF
        return v - 0x10000 if (v & 0x8000) else v
    if val_type == "uint16":
        return uval & 0xFFFF
    if val_type == "int32":
        v = uval & 0xFFFFFFFF
        return v - 0x100000000 if (v & 0x80000000) else v
    if val_type == "uint32":
        return uval & 0xFFFFFFFF
    if val_type == "int64":
        v = uval & 0xFFFFFFFFFFFFFFFF
        return v - (1 << 64) if (v & (1 << 63)) else v
    if val_type == "uint64":
        return uval & 0xFFFFFFFFFFFFFFFF
    return uval


def _apply_cast_func(fn_name: str, val):
    if fn_name == "abs":
        return abs(val)
    if fn_name == "float32":
        if isinstance(val, float):
            return float(struct.unpack("<f", struct.pack("<f", val))[0])
        return struct.unpack("<f", struct.pack("<I", int(val) & 0xFFFFFFFF))[0]
    if fn_name == "float64":
        if isinstance(val, float):
            return val
        return struct.unpack("<d", struct.pack("<Q", int(val) & 0xFFFFFFFFFFFFFFFF))[0]
    iv = int(val)
    bits_map = {
        "int8": 8, "uint8": 8,
        "int16": 16, "uint16": 16,
        "int32": 32, "uint32": 32,
        "int64": 64, "uint64": 64,
    }
    return decode_scalar_bits(iv, fn_name, bits=bits_map[fn_name])


def _infer_var_read_spec(lval_expr: str, info: dict, var_fmt_overrides: Optional[dict]) -> Tuple[int, str]:
    """Determines (read_bits, val_type) from DWARF metadata, watchlist row format override, or alignment."""
    sug_t = info.get("suggested_type")
    eb_s = info.get("suggested_elem_bits")
    if sug_t in ("int8", "uint8", "int16", "uint16", "int32", "uint32", "int64", "uint64", "float", "double"):
        if sug_t == "double" or "64" in sug_t:
            return 64, sug_t
        if "16" in sug_t:
            return 16, sug_t
        if "8" in sug_t:
            return 8, sug_t
        return 32, sug_t

    # Fallback 1: check explicit row format override set by user in Breakpoint Watchlist
    if var_fmt_overrides:
        ov = var_fmt_overrides.get(lval_expr)
        if ov in ("int8", "uint8", "int16", "uint16", "int32", "uint32", "int64", "uint64", "float", "double"):
            if ov == "double" or "64" in ov:
                return 64, ov
            if "16" in ov:
                return 16, ov
            if "8" in ov:
                return 8, ov
            return 32, ov

    # Fallback 2: DWARF byte width or static address alignment (.map-only symbols)
    if eb_s in ("8", "16", "32", "64"):
        b = int(eb_s)
        return b, f"uint{b}"

    st_addr = info.get("static_addr")
    if st_addr:
        try:
            a_int = int(st_addr, 16)
            if (a_int % 4) == 0:
                return 32, "uint32"
            if (a_int % 2) == 0:
                return 16, "uint16"
            return 8, "uint8"
        except ValueError:
            pass
    return 32, "uint32"


class _ConditionCompiler:
    def __init__(self, tokens: List[Tuple[str, Any]], app, var_fmt_overrides: Optional[dict] = None):
        self.toks = tokens
        self.i = 0
        self.app = app
        self.var_fmt_overrides = var_fmt_overrides or {}
        self.summary_tags: List[str] = []
        self._seen_tags = set()

    def _add_tag(self, tag: str):
        if tag not in self._seen_tags:
            self._seen_tags.add(tag)
            self.summary_tags.append(tag)

    def peek(self, offset: int = 0) -> Optional[Tuple[str, Any]]:
        idx = self.i + offset
        return self.toks[idx] if 0 <= idx < len(self.toks) else None

    def pop(self, exp_kind: Optional[str] = None, exp_val: Any = None) -> Tuple[str, Any]:
        t = self.peek()
        if t is None:
            want = exp_val or exp_kind or "expression"
            raise ConditionCompileError(f"Unexpected end of condition (expected '{want}').")
        if exp_kind is not None and t[0] != exp_kind:
            raise ConditionCompileError(f"Expected {exp_val or exp_kind}, got '{t[1]}'.")
        if exp_val is not None and t[1] != exp_val:
            raise ConditionCompileError(f"Expected '{exp_val}', got '{t[1]}'.")
        self.i += 1
        return t

    def _match_op(self, *ops: str) -> Optional[str]:
        t = self.peek()
        if t and t[0] == "OP" and t[1] in ops:
            self.i += 1
            return t[1]
        return None

    def parse(self):
        if not self.toks:
            return None
        node = self.parse_or()
        rem = self.peek()
        if rem is not None:
            raise ConditionCompileError(f"Unexpected token '{rem[1]}' in condition.")
        return node

    def parse_or(self):
        node = self.parse_and()
        while self._match_op("||"):
            rhs = self.parse_and()
            node = ("or", node, rhs)
        return node

    def parse_and(self):
        node = self.parse_bitor()
        while self._match_op("&&"):
            rhs = self.parse_bitor()
            node = ("and", node, rhs)
        return node

    def parse_bitor(self):
        node = self.parse_bitxor()
        while self._match_op("|"):
            rhs = self.parse_bitxor()
            node = ("binop", "|", node, rhs)
        return node

    def parse_bitxor(self):
        node = self.parse_bitand()
        while self._match_op("^"):
            rhs = self.parse_bitand()
            node = ("binop", "^", node, rhs)
        return node

    def parse_bitand(self):
        node = self.parse_equality()
        while self._match_op("&"):
            rhs = self.parse_equality()
            node = ("binop", "&", node, rhs)
        return node

    def parse_equality(self):
        node = self.parse_relational()
        while True:
            op = self._match_op("==", "!=")
            if not op:
                break
            rhs = self.parse_relational()
            node = ("cmp", op, node, rhs)
        return node

    def parse_relational(self):
        node = self.parse_shift()
        while True:
            op = self._match_op("<", "<=", ">", ">=")
            if not op:
                break
            rhs = self.parse_shift()
            node = ("cmp", op, node, rhs)
        return node

    def parse_shift(self):
        node = self.parse_additive()
        while True:
            op = self._match_op("<<", ">>")
            if not op:
                break
            rhs = self.parse_additive()
            node = ("binop", op, node, rhs)
        return node

    def parse_additive(self):
        node = self.parse_multiplicative()
        while True:
            op = self._match_op("+", "-")
            if not op:
                break
            rhs = self.parse_multiplicative()
            node = ("binop", op, node, rhs)
        return node

    def parse_multiplicative(self):
        node = self.parse_unary()
        while True:
            op = self._match_op("*", "/", "%")
            if not op:
                break
            rhs = self.parse_unary()
            node = ("binop", op, node, rhs)
        return node

    def _consume_c_lvalue_string(self, leading_stars: int = 0) -> str:
        """Consumes an identifier plus any trailing .member, ->member, or [const] postfixes."""
        base_tok = self.pop("IDENT")
        parts = ["*" * leading_stars + base_tok[1]]
        while True:
            t = self.peek()
            if not t or t[0] != "OP":
                break
            if t[1] in (".", "->"):
                op_s = self.pop("OP")[1]
                fld = self.pop("IDENT")[1]
                parts.append(f"{op_s}{fld}")
            elif t[1] == "[":
                self.pop("OP", "[")
                sign = ""
                if self.peek() and self.peek()[0] == "OP" and self.peek()[1] == "-":
                    self.pop("OP", "-")
                    sign = "-"
                idx_tok = self.pop("NUM")
                if not isinstance(idx_tok[1], int):
                    raise ConditionCompileError("Array index must be an integer constant.")
                self.pop("OP", "]")
                parts.append(f"[{sign}{idx_tok[1]}]")
            else:
                break
        return "".join(parts)

    def _compile_c_lvalue(self, lval_expr: str):
        ok, reason, info = validate_symbol_input(
            lval_expr,
            self.app,
            mode="var_any",
            allow_raw_hex=False,
            allow_aggregate_base=False,
        )
        if not ok or not info:
            raise ConditionCompileError(reason or f"Cannot resolve symbol '{lval_expr}'.")
        bits, val_type = _infer_var_read_spec(lval_expr, info, self.var_fmt_overrides)
        self._add_tag(f"{lval_expr} [{val_type}]")
        return ("var", lval_expr, info, bits, val_type)

    def parse_unary(self):
        op = self._match_op("!", "~", "+", "-")
        if op:
            return ("unary", op, self.parse_unary())

        # Address-of C symbol (&my_var, &cfg.field, &arr[2])
        if self._match_op("&"):
            nxt = self.peek()
            if not nxt or nxt[0] != "IDENT":
                raise ConditionCompileError("Address-of '&' requires a loaded symbol name (e.g. '&my_var').")
            lval = self._consume_c_lvalue_string(leading_stars=0)
            ok, reason, info = validate_symbol_input(
                lval,
                self.app,
                mode="var_static",
                allow_raw_hex=False,
                allow_aggregate_base=True,
            )
            if not ok or not info or not info.get("static_addr"):
                # Also allow &func_name from .text
                func_syms = getattr(self.app, "func_symbols", None) or {}
                if lval in func_syms:
                    f_addr = int(func_syms[lval], 16)
                    self._add_tag(f"&{lval}")
                    return ("num", f_addr)
                raise ConditionCompileError(reason or f"Cannot take static address of '{lval}'.")
            addr_int = int(info["static_addr"], 16)
            self._add_tag(f"&{lval}")
            return ("num", addr_int)

        # Dereference (*ptr or *0x20002084 or *(addr_expr))
        if self._match_op("*"):
            stars = 1
            while self._match_op("*"):
                stars += 1
            nxt = self.peek()
            if nxt and nxt[0] == "IDENT" and nxt[1] not in _BUILTIN_MEM_FUNCS and nxt[1] not in _BUILTIN_CAST_FUNCS:
                # Peek ahead: if IDENT is not a function call 'ident(...)', compile as C pointer l-value (*ptr)
                after_ident = self.peek(1)
                if not (after_ident and after_ident == ("OP", "(")):
                    lval = self._consume_c_lvalue_string(leading_stars=stars)
                    return self._compile_c_lvalue(lval)
            # Otherwise treat each '*' as a 32-bit raw memory dereference: *0x20002084 -> mem32(0x20002084)
            sub = self.parse_unary()
            for _ in range(stars):
                self._add_tag("*mem32")
                sub = ("mem", 32, "uint32", sub)
            return sub

        return self.parse_primary()

    def parse_primary(self):
        t = self.peek()
        if t is None:
            raise ConditionCompileError("Incomplete condition expression.")

        if t == ("OP", "("):
            self.pop("OP", "(")
            node = self.parse_or()
            self.pop("OP", ")")
            return node

        if t[0] == "NUM":
            self.pop("NUM")
            return ("num", t[1])

        if t[0] == "DOLLAR":
            raw_d = self.pop("DOLLAR")[1]
            key = raw_d[1:]
            key_low = key.lower()
            if key_low in ("hits", "hit"):
                self._add_tag("$hits")
                return ("hits",)
            ocd_reg = RISCV_REG_ALIASES.get(key_low)
            if not ocd_reg:
                raise ConditionCompileError(
                    f"Unknown RISC-V token '{raw_d}' (use $hits, $pc, $sp, $ra, $a0..$a7, $t0..$t6, $s0..$s11, or $x0..$x31)."
                )
            self._add_tag(f"${key_low}")
            return ("reg", f"${key_low}", ocd_reg)

        if t[0] == "IDENT":
            ident = t[1]
            nxt = self.peek(1)
            # Built-in memory / cast helper call
            if nxt == ("OP", "("):
                self.pop("IDENT")
                self.pop("OP", "(")
                if ident in _BUILTIN_MEM_FUNCS:
                    bits, vtype = _BUILTIN_MEM_FUNCS[ident]
                    arg = self.parse_or()
                    self.pop("OP", ")")
                    self._add_tag(f"{ident}()")
                    return ("mem", bits, vtype, arg)
                if ident in _BUILTIN_CAST_FUNCS:
                    arg = self.parse_or()
                    self.pop("OP", ")")
                    return ("cast", ident, arg)
                raise ConditionCompileError(
                    f"Unknown helper function '{ident}()' (supported: mem8/16/32/64, int8..64, uint8..64, float32/64, abs)."
                )

            lval = self._consume_c_lvalue_string(leading_stars=0)
            return self._compile_c_lvalue(lval)

        raise ConditionCompileError(f"Unexpected token '{t[1]}' in condition.")


class CompiledCondition:
    """Pre-validated, zero-eval() condition executable over a halted OpenOCDSession."""

    def __init__(self, expr: str, ast_root: tuple, summary_tags: List[str]):
        self.expr = expr.strip()
        self.ast = ast_root
        self.summary_tags = list(summary_tags)

    def describe_targets(self, max_items: int = 3) -> str:
        if not self.summary_tags:
            return "constant expression"
        shown = self.summary_tags[:max_items]
        extra = len(self.summary_tags) - len(shown)
        base = ", ".join(shown)
        return f"{base} +{extra} more" if extra > 0 else base

    def evaluate(self, ocd, hit_count: int = 1) -> Tuple[bool, Dict[str, Any]]:
        """
        Evaluates the compiled condition on an already-halted OpenOCDSession.
        Returns (matched: bool, observed_values: dict).
        Raises ConditionEvalError on runtime faults (NULL pointer deref, unaligned access, div-by-zero).
        """
        observed: Dict[str, Any] = {}
        mem_cache: Dict[Tuple[int, int], int] = {}
        reg_cache: Dict[str, int] = {}
        var_cache: Dict[str, Any] = {}

        def _read_mem_raw(addr_int: int, bits: int, label: str) -> int:
            if addr_int < 0:
                raise ConditionEvalError(f"Negative memory address ({addr_int}) in '{label}'.")
            align = min(bits // 8, 4)
            if align > 1 and (addr_int % align) != 0:
                raise ConditionEvalError(f"Unaligned {bits}-bit read at 0x{addr_int:08X} in '{label}'.")
            ck = (addr_int, bits)
            if ck not in mem_cache:
                addr_hex = f"0x{addr_int:08X}"
                resp = ocd.send(format_ocd_read_cmd(addr_hex, bits=bits))
                parsed = parse_ocd_scalar_word(resp, bits=bits)
                if parsed is None:
                    raise ConditionEvalError(f"JTAG memory read failed at {addr_hex} for '{label}'.")
                mem_cache[ck] = parsed
            return mem_cache[ck]

        def _eval(node) -> Any:
            kind = node[0]
            if kind == "num":
                return node[1]

            if kind == "hits":
                observed["$hits"] = int(hit_count)
                return int(hit_count)

            if kind == "reg":
                disp_name, ocd_reg = node[1], node[2]
                if ocd_reg == "zero":
                    observed[disp_name] = 0
                    return 0
                if ocd_reg not in reg_cache:
                    out = ocd.send(f"reg {ocd_reg}") or ""
                    m = _REG_HEX_RE.search(out)
                    if not m:
                        raise ConditionEvalError(f"Could not read RISC-V register '{disp_name}' ({out.strip() or 'no response'}).")
                    reg_cache[ocd_reg] = int(m.group(1), 16)
                observed[disp_name] = f"0x{reg_cache[ocd_reg]:X}"
                return reg_cache[ocd_reg]

            if kind == "var":
                _, lval, plan, bits, val_type = node
                if lval not in var_cache:
                    align = min(bits // 8, 4)
                    addr_hex, p_err = execute_address_plan(plan, ocd, final_align=align)
                    if not addr_hex:
                        if p_err == "NULL":
                            raise ConditionEvalError(f"NULL pointer dereference while reading '{lval}'.")
                        if p_err == "UNALIGNED":
                            raise ConditionEvalError(f"Unaligned pointer/address while reading '{lval}'.")
                        raise ConditionEvalError(f"Pointer resolution failed for '{lval}' ({p_err or 'ERR'}).")
                    raw_u = _read_mem_raw(int(addr_hex, 16), bits, lval)
                    var_cache[lval] = decode_scalar_bits(raw_u, val_type, bits=bits)
                val = var_cache[lval]
                observed[lval] = round(val, 6) if isinstance(val, float) else val
                return val

            if kind == "mem":
                _, bits, val_type, addr_node = node
                addr_val = int(_eval(addr_node))
                lbl = f"mem{bits}(0x{addr_val:08X})"
                raw_u = _read_mem_raw(addr_val, bits, lbl)
                val = decode_scalar_bits(raw_u, val_type, bits=bits)
                observed[lbl] = f"0x{val:X}"
                return val

            if kind == "cast":
                _, fn_name, arg_node = node
                return _apply_cast_func(fn_name, _eval(arg_node))

            if kind == "unary":
                _, op, sub_node = node
                v = _eval(sub_node)
                if op == "!":
                    return int(not bool(v))
                if op == "~":
                    if isinstance(v, float):
                        raise ConditionEvalError("Bitwise '~' cannot be applied to floating-point value.")
                    return ~int(v)
                if op == "-":
                    return -v
                return +v

            # Short-circuit boolean operators (protects 'ptr != 0 && ptr->val > 5' from NULL deref!)
            if kind == "and":
                if not bool(_eval(node[1])):
                    return 0
                return int(bool(_eval(node[2])))

            if kind == "or":
                if bool(_eval(node[1])):
                    return 1
                return int(bool(_eval(node[2])))

            if kind == "cmp":
                _, op, lhs_n, rhs_n = node
                a = _eval(lhs_n)
                b = _eval(rhs_n)
                if op == "==":
                    return int(a == b)
                if op == "!=":
                    return int(a != b)
                if op == "<":
                    return int(a < b)
                if op == "<=":
                    return int(a <= b)
                if op == ">":
                    return int(a > b)
                if op == ">=":
                    return int(a >= b)

            if kind == "binop":
                _, op, lhs_n, rhs_n = node
                a = _eval(lhs_n)
                b = _eval(rhs_n)
                if op == "+":
                    return a + b
                if op == "-":
                    return a - b
                if op == "*":
                    return a * b
                if op in ("/", "%"):
                    if b == 0:
                        raise ConditionEvalError(f"Division/modulo by zero in '{self.expr}'.")
                    if isinstance(a, float) or isinstance(b, float):
                        return (a / b) if op == "/" else (a % b)
                    # C integer division & remainder (truncates toward zero)
                    q = int(abs(a) // abs(b))
                    if (a < 0) ^ (b < 0):
                        q = -q
                    return q if op == "/" else (a - q * b)
                if isinstance(a, float) or isinstance(b, float):
                    raise ConditionEvalError(f"Bitwise operator '{op}' requires integer operands.")
                ia, ib = int(a), int(b)
                if op == "&":
                    return ia & ib
                if op == "|":
                    return ia | ib
                if op == "^":
                    return ia ^ ib
                if op == "<<":
                    if ib < 0 or ib > 64:
                        raise ConditionEvalError(f"Invalid shift count ({ib}) in '{self.expr}'.")
                    return ia << ib
                if op == ">>":
                    if ib < 0 or ib > 64:
                        raise ConditionEvalError(f"Invalid shift count ({ib}) in '{self.expr}'.")
                    return ia >> ib

            raise ConditionEvalError(f"Unsupported AST node '{kind}'.")

        res = _eval(self.ast)
        return bool(res), observed


def compile_bp_condition(
    expr: str,
    app,
    var_fmt_overrides: Optional[dict] = None,
) -> Optional[CompiledCondition]:
    """
    Compiles a breakpoint condition string against loaded symbols/DWARF types.
    Returns None if expr is empty/whitespace; raises ConditionCompileError if invalid.
    """
    clean = (expr or "").strip()
    if not clean:
        return None
    tokens = tokenize_condition(clean)
    compiler = _ConditionCompiler(tokens, app=app, var_fmt_overrides=var_fmt_overrides)
    ast_root = compiler.parse()
    if ast_root is None:
        return None
    return CompiledCondition(clean, ast_root, compiler.summary_tags)
