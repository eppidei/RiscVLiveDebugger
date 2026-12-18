# elf_expr_planner.py
"""
DWARF type/qualifier graph queries and C expression static/dynamic pointer address planner.
"""
import re


def unwrap_dwarf_type(types: dict, type_ref):
    """Unwraps typedef/const/volatile/restrict qualifiers and returns (resolved_type_dict, display_name)."""
    cur = type_ref
    alias_name = None
    seen = set()
    while cur is not None and cur not in seen:
        seen.add(cur)
        t = types.get(cur)
        if not t:
            return None, alias_name
        if t["kind"] == "qualifier":
            if t.get("name") and not alias_name:
                alias_name = t["name"]
            cur = t.get("target")
            continue
        disp = alias_name or t.get("name") or t["kind"]
        return t, disp
    return None, alias_name


def inspect_dwarf_qualifiers(types: dict, type_ref, check_array_elems: bool = True) -> dict:
    """
    Walks DWARF qualifier wrappers (and array element types when check_array_elems=True)
    to detect C 'volatile', 'const', and 'atomic' qualifiers.
    """
    is_vol = False
    is_const = False
    if not types or type_ref is None:
        return {"is_volatile": False, "is_const": False}

    cur = type_ref
    seen = set()
    while cur is not None and cur not in seen:
        seen.add(cur)
        t = types.get(cur)
        if not t:
            break
        if t["kind"] == "qualifier":
            q = t.get("qual")
            tag = t.get("tag")
            if q in ("volatile", "atomic") or tag in (0x35, 0x47):
                is_vol = True
            elif q == "const" or tag == 0x26:
                is_const = True
            cur = t.get("target")
            continue
        if check_array_elems and t["kind"] == "array":
            cur = t.get("target")
            continue
        break

    return {"is_volatile": is_vol, "is_const": is_const}


def get_dwarf_type_size(types: dict, type_ref, depth: int = 0) -> int:
    if depth > 12 or type_ref is None:
        return 4
    t, _ = unwrap_dwarf_type(types, type_ref)
    if not t:
        return 4
    k = t["kind"]
    if k in ("base", "pointer", "struct", "union"):
        return max(1, int(t.get("byte_size") or 4))
    if k == "array":
        elem_sz = get_dwarf_type_size(types, t.get("target"), depth + 1)
        total = elem_sz
        for d in t.get("dims", []):
            if isinstance(d, int) and d > 0:
                total *= d
        return max(1, total)
    return 4


def find_struct_member(types: dict, struct_type: dict, field_name: str, depth: int = 0):
    """Finds (total_byte_offset, member_type_ref, bit_size) including inside anonymous structs/unions."""
    if not struct_type or depth > 8:
        return None
    for m_name, m_off, m_tref, m_bits in struct_type.get("members", []):
        if m_name == field_name:
            return m_off, m_tref, m_bits
    for m_name, m_off, m_tref, _ in struct_type.get("members", []):
        if not m_name and m_tref is not None:
            sub_t, _ = unwrap_dwarf_type(types, m_tref)
            if sub_t and sub_t["kind"] in ("struct", "union"):
                sub_hit = find_struct_member(types, sub_t, field_name, depth + 1)
                if sub_hit is not None:
                    return m_off + sub_hit[0], sub_hit[1], sub_hit[2]
    return None


def dwarf_type_to_widget_type(types: dict, type_ref):
    """Maps a resolved primitive DWARF type to ReadMonitor's var_type ('uint8'..'int64') if exact."""
    t, _ = unwrap_dwarf_type(types, type_ref)
    if not t:
        return None
    if t["kind"] == "pointer":
        return "uint64" if t.get("byte_size") == 8 else "uint32"
    if t["kind"] == "base" and not t.get("is_float"):
        sz = t.get("byte_size")
        prefix = "int" if t.get("signed") else "uint"
        if sz == 1:
            return f"{prefix}8"
        if sz == 2:
            return f"{prefix}16"
        if sz == 4:
            return f"{prefix}32"
        if sz == 8:
            return f"{prefix}64"
    return None


_TOK_RE = re.compile(r"\s*(->|\.|\[|\]|\(|\)|\*|&|\+|-|0[xX][0-9a-fA-F]+|\d+|[a-zA-Z_]\w*)")


def _tokenize_c_expr(expr: str):
    tokens = []
    pos = 0
    n = len(expr)
    while pos < n:
        if expr[pos].isspace():
            pos += 1
            continue
        m = _TOK_RE.match(expr, pos)
        if not m:
            raise ValueError(f"Unexpected character '{expr[pos]}' in '{expr}'.")
        tokens.append(m.group(1))
        pos = m.end()
    return tokens


class _ExprParser:
    def __init__(self, tokens: list):
        self.toks = tokens
        self.i = 0

    def peek(self):
        return self.toks[self.i] if self.i < len(self.toks) else None

    def pop(self, expected: str = None):
        t = self.peek()
        if expected is not None and t != expected:
            raise ValueError(f"Expected '{expected}', got '{t or 'end of expression'}'.")
        self.i += 1
        return t

    def parse_additive(self):
        node = self.parse_unary()
        while self.peek() in ("+", "-"):
            op = self.pop()
            rhs = self.parse_unary()
            node = ("binop", op, node, rhs)
        return node

    def parse_unary(self):
        if self.peek() == "&":
            self.pop("&")
            return self.parse_unary()
        if self.peek() == "*":
            self.pop("*")
            return ("deref", self.parse_unary())
        if self.peek() == "-":
            self.pop("-")
            sub = self.parse_unary()
            if sub[0] == "int":
                raw_s = f"-{sub[2]}" if len(sub) > 2 else str(-sub[1])
                return ("int", -sub[1], raw_s)
            raise ValueError("Unary '-' is only valid on integer constants.")
        return self.parse_postfix()

    def parse_postfix(self):
        node = self.parse_primary()
        while True:
            t = self.peek()
            if t == "[":
                self.pop("[")
                if self.peek() == "]":
                    raise ValueError("Empty array index '[]'.")
                idx_node = self.parse_additive()
                self.pop("]")
                if idx_node[0] != "int":
                    raise ValueError("Array index must be an integer constant (e.g. [3] or [0x3]).")
                node = ("index", node, idx_node[1])
            elif t == ".":
                self.pop(".")
                fld = self.pop()
                if not fld or not re.match(r"^[a-zA-Z_]\w*$", fld):
                    raise ValueError(f"Invalid struct member name '{fld or ''}'.")
                node = ("member", node, fld, False)
            elif t == "->":
                self.pop("->")
                fld = self.pop()
                if not fld or not re.match(r"^[a-zA-Z_]\w*$", fld):
                    raise ValueError(f"Invalid pointer member name '{fld or ''}'.")
                node = ("member", node, fld, True)
            else:
                break
        return node

    def parse_primary(self):
        t = self.peek()
        if t is None:
            raise ValueError("Incomplete expression.")
        if t == "(":
            self.pop("(")
            node = self.parse_additive()
            self.pop(")")
            return node
        self.pop()
        if re.fullmatch(r"0[xX][0-9a-fA-F]+|\d+", t):
            return ("int", int(t, 0), t)
        if re.fullmatch(r"[a-zA-Z_]\w*", t):
            return ("ident", t)
        raise ValueError(f"Unexpected token '{t}'.")


_OCD_ADDR_WORD_RE = re.compile(r"^\s*0x[0-9a-fA-F]+\s*:\s*([0-9a-fA-F]+)\b", re.MULTILINE)


def _lookup_symbol_hex(name: str, symbol_table: dict, var_symbols: dict, func_symbols: dict):
    if var_symbols and name in var_symbols:
        return var_symbols[name]
    if symbol_table and name in symbol_table:
        return symbol_table[name]
    if func_symbols and name in func_symbols:
        return func_symbols[name]
    if re.fullmatch(r"0[xX][0-9a-fA-F]+", name):
        return f"0x{int(name, 16):08X}"
    return None


def _append_offset_step(steps: list, delta: int):
    if delta == 0:
        return
    if steps and steps[-1][0] == "add":
        steps[-1] = ("add", steps[-1][1] + delta)
    else:
        steps.append(("add", delta))


def plan_c_expression(
    expr: str,
    symbol_table: dict,
    var_symbols: dict = None,
    func_symbols: dict = None,
    elem_bytes: int = 4,
    lst_table: dict = None,
    elf_info: dict = None,
):
    """
    Compiles a C variable / array / struct / pointer expression into an execution plan.
    Returns (plan_or_None, error_or_tip_or_None).
    """
    raw = (expr or "").strip()
    if not raw:
        return None, "Wait: Enter a variable name, array[idx], struct.field, *ptr, ptr->field, or 0x hex address."

    raw_types = (elf_info or {}).get("types") or {}
    types = dict(raw_types)
    synth_counter = 0

    def _alloc_synth_type(synth_dict: dict) -> int:
        nonlocal synth_counter
        synth_counter -= 1
        while synth_counter in types:
            synth_counter -= 1
        types[synth_counter] = synth_dict
        return synth_counter

    var_types = (elf_info or {}).get("var_types") or {}
    has_elf = bool(elf_info)
    has_dwarf_types = bool(raw_types and var_types)
    ptr_default_sz = (elf_info or {}).get("addr_size", 4)

    direct = _lookup_symbol_hex(raw, symbol_table, var_symbols, func_symbols)
    if direct:
        t_ref = var_types.get(raw)
        sug = dwarf_type_to_widget_type(types, t_ref) if t_ref is not None else None
        return {
            "expr": raw,
            "base_addr": int(direct, 16),
            "steps": [],
            "is_static": True,
            "static_addr": direct,
            "suggested_type": sug,
            "bit_size": None,
        }, None

    try:
        toks = _tokenize_c_expr(raw)
        parser = _ExprParser(toks)
        ast_root = parser.parse_additive()
        if parser.peek() is not None:
            return None, f"Syntax Error near '{parser.peek()}' in '{raw}'."
    except ValueError as e:
        return None, f"Expression Syntax Error: {e}"

    def _missing_dwarf_tip(feature_desc: str) -> str:
        if not symbol_table and not has_elf:
            lst_hint = " (.lst only maps code lines, not RAM structs/pointers)" if lst_table else ""
            return (
                f"Tip: Cannot resolve '{raw}' — no .elf or .map file is loaded{lst_hint}. "
                f"Click 'Load .elf' to resolve {feature_desc} automatically."
            )
        if has_elf and not has_dwarf_types:
            return (
                f"Tip: Loaded .elf has no DWARF type info (compile firmware with '-g') — "
                f"needed to resolve {feature_desc} in '{raw}'."
            )
        return (
            f"Tip: '{raw}' requires C type layout info for {feature_desc} — "
            "click 'Load .elf' above (.map and .lst do not store struct offsets)."
        )

    def _eval_lvalue(node):
        kind = node[0]

        if kind == "int":
            raw_tok = node[2] if len(node) > 2 else ""
            if not raw_tok.lower().startswith("0x") and len(raw_tok) < 6:
                raise LookupError(f"'{raw_tok}' is an integer literal, not a valid 0x hex RAM address.")
            return node[1], [], None, None

        if kind == "ident":
            sym = node[1]
            hex_a = _lookup_symbol_hex(sym, symbol_table, var_symbols, func_symbols)
            if not hex_a:
                if not symbol_table and not has_elf:
                    lst_note = " (.lst only maps code lines, not RAM variables)" if lst_table else ""
                    raise LookupError(
                        f"Tip: Cannot resolve '{raw}' because no .elf or .map file is loaded{lst_note}. "
                        "Click 'Load .elf' or 'Load .map' first."
                    )
                raise LookupError(f"Wait: Symbol '{sym}' (in '{raw}') was not found in loaded symbols!")
            return int(hex_a, 16), [], var_types.get(sym), None

        if kind == "binop":
            _, op, lhs, rhs = node
            if rhs[0] != "int":
                raise LookupError(f"Pointer arithmetic in '{raw}' only supports '+ N' or '- N' integer offsets.")
            base_a, steps, t_ref, _ = _eval_lvalue(lhs)
            delta_elems = rhs[1] if op == "+" else -rhs[1]
            t_unw, _ = unwrap_dwarf_type(types, t_ref)
            if t_unw and t_unw["kind"] == "pointer":
                psz = t_unw.get("byte_size", ptr_default_sz)
                steps.append(("deref", psz, raw))
                stride = get_dwarf_type_size(types, t_unw.get("target")) if t_unw.get("target") else elem_bytes
                _append_offset_step(steps, delta_elems * stride)
                return base_a, steps, t_unw.get("target"), None
            if t_unw and t_unw["kind"] == "array":
                stride = get_dwarf_type_size(types, t_unw.get("target"))
                _append_offset_step(steps, delta_elems * stride)
                return base_a, steps, t_unw.get("target"), None
            steps.append(("deref", ptr_default_sz, raw))
            _append_offset_step(steps, delta_elems * elem_bytes)
            return base_a, steps, None, None

        if kind == "deref":
            sub = node[1]
            if sub[0] == "binop":
                return _eval_lvalue(sub)
            base_a, steps, t_ref, _ = _eval_lvalue(sub)
            t_unw, _ = unwrap_dwarf_type(types, t_ref)
            if t_unw:
                if t_unw["kind"] == "pointer":
                    steps.append(("deref", t_unw.get("byte_size", ptr_default_sz), raw))
                    return base_a, steps, t_unw.get("target"), None
                if t_unw["kind"] == "array":
                    rem_dims = t_unw.get("dims", [])[1:]
                    if rem_dims:
                        synth_id = _alloc_synth_type({"kind": "array", "target": t_unw.get("target"), "dims": rem_dims})
                        return base_a, steps, synth_id, None
                    return base_a, steps, t_unw.get("target"), None
                raise LookupError(f"Type Error: Cannot dereference non-pointer '{raw}' (type is {t_unw['kind']}).")
            steps.append(("deref", ptr_default_sz, raw))
            return base_a, steps, None, None

        if kind == "index":
            _, sub, idx = node
            if idx < 0:
                raise LookupError(f"Array Index Error: Negative index [{idx}] in '{raw}'.")
            base_a, steps, t_ref, _ = _eval_lvalue(sub)
            t_unw, _ = unwrap_dwarf_type(types, t_ref)

            if t_unw:
                if t_unw["kind"] == "array":
                    dims = t_unw.get("dims", [])
                    elem_t = t_unw.get("target")
                    if len(dims) > 1:
                        sub_count = 1
                        for d in dims[1:]:
                            if not isinstance(d, int) or d <= 0:
                                raise LookupError(f"Incomplete multi-dimensional array bounds in '{raw}'.")
                            sub_count *= d
                        stride = sub_count * get_dwarf_type_size(types, elem_t)
                        _append_offset_step(steps, idx * stride)
                        synth_id = _alloc_synth_type({"kind": "array", "target": elem_t, "dims": dims[1:]})
                        return base_a, steps, synth_id, None
                    stride = get_dwarf_type_size(types, elem_t)
                    _append_offset_step(steps, idx * stride)
                    return base_a, steps, elem_t, None

                if t_unw["kind"] == "pointer":
                    psz = t_unw.get("byte_size", ptr_default_sz)
                    elem_t = t_unw.get("target")
                    stride = get_dwarf_type_size(types, elem_t) if elem_t is not None else elem_bytes
                    steps.append(("deref", psz, raw))
                    _append_offset_step(steps, idx * stride)
                    return base_a, steps, elem_t, None

                raise LookupError(f"Type Error: '{raw}' indexes a non-array/non-pointer ({t_unw['kind']}).")

            if sub[0] == "index":
                raise LookupError(_missing_dwarf_tip("multi-dimensional array strides"))
            _append_offset_step(steps, idx * max(1, int(elem_bytes)))
            return base_a, steps, None, None

        if kind == "member":
            _, sub, field_name, via_arrow = node
            base_a, steps, t_ref, _ = _eval_lvalue(sub)
            if not has_dwarf_types:
                raise LookupError(_missing_dwarf_tip(f"struct/pointer member '{field_name}'"))
            if t_ref is None:
                raise LookupError(f"Type info not found in .elf for base expression of '.{field_name}' in '{raw}'.")

            t_unw, t_disp = unwrap_dwarf_type(types, t_ref)
            if not t_unw:
                raise LookupError(f"Could not resolve DWARF type definition for '{raw}'.")

            if via_arrow:
                if t_unw["kind"] != "pointer":
                    raise LookupError(
                        f"Tip: Base of '->{field_name}' is a {t_unw['kind']} (not a pointer) — use '.{field_name}' instead."
                    )
                steps.append(("deref", t_unw.get("byte_size", ptr_default_sz), raw))
                t_unw, t_disp = unwrap_dwarf_type(types, t_unw.get("target"))
                if not t_unw:
                    raise LookupError(f"Pointer in '{raw}' has incomplete target struct type (void* or forward decl).")
            elif t_unw["kind"] == "pointer":
                raise LookupError(
                    f"Tip: Base of '.{field_name}' is a pointer in .elf — use '->{field_name}' (or '(*ptr).{field_name}')."
                )

            if t_unw["kind"] not in ("struct", "union"):
                raise LookupError(f"Type Error: '{t_disp}' is not a struct or union (cannot access '.{field_name}').")

            hit = find_struct_member(types, t_unw, field_name)
            if hit is None:
                avail = [m[0] for m in t_unw.get("members", []) if m[0]]
                preview = f" Available: {', '.join(avail[:8])}" if avail else ""
                raise LookupError(f"Member '{field_name}' not found in '{t_disp}'.{preview}")

            m_off, m_tref, m_bits = hit
            _append_offset_step(steps, m_off)
            return base_a, steps, m_tref, m_bits

        raise LookupError(f"Unsupported expression construct in '{raw}'.")

    try:
        base_addr, steps, final_tref, bit_size = _eval_lvalue(ast_root)
    except LookupError as e:
        return None, str(e)

    has_deref = any(s[0] == "deref" for s in steps)
    if not has_deref:
        total_off = sum(s[1] for s in steps if s[0] == "add")
        final_int = base_addr + total_off
        if final_int < 0:
            return None, f"Address Error: Computed negative address for '{raw}'."
        static_hex = f"0x{final_int:08X}"
    else:
        static_hex = None

    sug_type = dwarf_type_to_widget_type(types, final_tref) if final_tref is not None else None

    return {
        "expr": raw,
        "base_addr": base_addr,
        "steps": steps,
        "is_static": not has_deref,
        "static_addr": static_hex,
        "suggested_type": sug_type,
        "bit_size": bit_size,
    }, None


def execute_address_plan(plan: dict, ocd, final_align: int = 1):
    """Executes an address plan over an already-halted OpenOCDSession."""
    if not plan:
        return None, "ERR"
    if plan["is_static"]:
        addr_int = int(plan["static_addr"], 16)
        if final_align > 1 and (addr_int % final_align) != 0:
            return None, "UNALIGNED"
        return plan["static_addr"], None

    cur_addr = plan["base_addr"]
    for op in plan["steps"]:
        if op[0] == "add":
            cur_addr += op[1]
        elif op[0] == "deref":
            ptr_sz = op[1]
            if cur_addr == 0:
                return None, "NULL"
            if (cur_addr % min(4, ptr_sz)) != 0:
                return None, "UNALIGNED"
            if ptr_sz == 8:
                resp = ocd.send(f"mdw 0x{cur_addr:08X} 2")
                words = []
                for ln in (resp or "").splitlines():
                    m_ln = re.match(r"^\s*0x[0-9a-fA-F]+\s*:\s*(.+)$", ln)
                    if m_ln:
                        for tok in m_ln.group(1).split():
                            if re.fullmatch(r"(?:0[xX])?[0-9a-fA-F]+", tok):
                                words.append(int(tok, 16))
                            else:
                                break
                if len(words) >= 2:
                    ptr_val = (words[0] & 0xFFFFFFFF) | ((words[1] & 0xFFFFFFFF) << 32)
                elif len(words) == 1:
                    # Fallback if a custom stub ignored count=2 on 'mdw'
                    resp_hi = ocd.send(f"mdw 0x{(cur_addr + 4):08X}")
                    m_hi = _OCD_ADDR_WORD_RE.search(resp_hi or "")
                    if not m_hi:
                        return None, "ERR"
                    ptr_val = (words[0] & 0xFFFFFFFF) | ((int(m_hi.group(1), 16) & 0xFFFFFFFF) << 32)
                else:
                    return None, "ERR"
            else:
                resp = ocd.send(f"mdw 0x{cur_addr:08X}")
                m = _OCD_ADDR_WORD_RE.search(resp or "")
                if not m:
                    return None, "ERR"
                ptr_val = int(m.group(1), 16)
            if ptr_val == 0:
                return None, "NULL"
            cur_addr = ptr_val

    if cur_addr <= 0:
        return None, "NULL"
    if final_align > 1 and (cur_addr % final_align) != 0:
        return None, "UNALIGNED"
    return f"0x{cur_addr:08X}", None