# core/read_trigger.py
"""
Pure-Python oscilloscope trigger level parser and sample-by-sample edge/level evaluator
for Phase-1 software-triggered acquisition on Read Var (ReadMonitor).
"""
import math
from typing import Optional, Tuple

TRIG_MODES = ["Free", "Single", "Normal"]

TRIG_CONDITIONS = [
    "Rising ↗",
    "Falling ↘",
    "Either ⇅",
    "Above (>)",
    "Below (<)",
    "Equal (==)",
    "Change (≠)",
    "Bit Set (&)",
    "Bit Rise (&↗)",
]

TRIG_PRE_CHOICES = ["0%", "25%", "50%", "75%"]

EDGE_CONDITIONS = frozenset({"Rising ↗", "Falling ↘", "Either ⇅", "Change (≠)", "Bit Rise (&↗)"})
BITMASK_CONDITIONS = frozenset({"Bit Set (&)", "Bit Rise (&↗)"})
LEVEL_LINE_CONDITIONS = frozenset({"Rising ↗", "Falling ↘", "Either ⇅", "Above (>)", "Below (<)", "Equal (==)"})

_COND_ALIAS_MAP = {
    "rising": "Rising ↗",
    "rise": "Rising ↗",
    "rising_edge": "Rising ↗",
    "rising ↗": "Rising ↗",
    "falling": "Falling ↘",
    "fall": "Falling ↘",
    "falling_edge": "Falling ↘",
    "falling ↘": "Falling ↘",
    "either": "Either ⇅",
    "both": "Either ⇅",
    "any_edge": "Either ⇅",
    "either ⇅": "Either ⇅",
    "above": "Above (>)",
    "gt": "Above (>)",
    ">": "Above (>)",
    "above (>)": "Above (>)",
    "below": "Below (<)",
    "lt": "Below (<)",
    "<": "Below (<)",
    "below (<)": "Below (<)",
    "equal": "Equal (==)",
    "eq": "Equal (==)",
    "==": "Equal (==)",
    "equal (==)": "Equal (==)",
    "change": "Change (≠)",
    "changed": "Change (≠)",
    "neq": "Change (≠)",
    "!=": "Change (≠)",
    "≠": "Change (≠)",
    "change (≠)": "Change (≠)",
    "bit_set": "Bit Set (&)",
    "bitset": "Bit Set (&)",
    "mask_set": "Bit Set (&)",
    "&": "Bit Set (&)",
    "bit set (&)": "Bit Set (&)",
    "bit_rise": "Bit Rise (&↗)",
    "bitrise": "Bit Rise (&↗)",
    "mask_rise": "Bit Rise (&↗)",
    "&rising": "Bit Rise (&↗)",
    "&↗": "Bit Rise (&↗)",
    "bit rise (&↗)": "Bit Rise (&↗)",
}


def normalize_trigger_condition(raw_cond: Optional[str]) -> Optional[str]:
    """Normalizes ASCII/MCP aliases (e.g. 'rising', 'bit_set', '!=') or GUI labels to canonical TRIG_CONDITIONS."""
    if raw_cond is None:
        return "Rising ↗"
    key = str(raw_cond).strip().lower()
    return _COND_ALIAS_MAP.get(key)


def parse_trigger_level(raw_text: str, cond: str) -> Tuple[bool, Optional[float], Optional[int], str]:
    """
    Parses the trigger threshold / bitmask entry.
    Returns (is_valid, float_level, int_mask, error_reason).
    """
    if cond == "Change (≠)":
        return True, 0.0, 0, ""

    s = (raw_text or "").strip().replace("_", "")
    if not s:
        return False, None, None, "Enter trigger level"

    # Strip optional C integer/float suffixes
    s_clean = s.rstrip("uUlL") if not s.lower().startswith("0x") else s.rstrip("uUlL")

    if cond in BITMASK_CONDITIONS:
        try:
            mask_val = int(s_clean, 0)
        except ValueError:
            return False, None, None, f"Bitmask '{raw_text}' must be an integer (e.g. 0x08, 0b1000, 8)"
        if mask_val == 0:
            return False, None, None, "Bitmask cannot be 0"
        return True, float(mask_val), mask_val, ""

    # Numeric threshold (supports 0x hex, 0b bin, 0o oct, int, and float)
    try:
        if s_clean.lower().startswith(("0x", "-0x", "+0x", "0b", "-0b", "0o", "-0o")):
            iv = int(s_clean, 0)
            return True, float(iv), iv, ""
        fv = float(s_clean.rstrip("fF"))
        if not math.isfinite(fv):
            return False, None, None, "Level must be finite"
        iv_opt = int(fv) if fv.is_integer() else None
        return True, fv, iv_opt, ""
    except ValueError:
        return False, None, None, f"Invalid number '{raw_text}'"


def parse_pre_trigger_count(pre_pct_str: str, buf_capacity: int) -> int:
    """Computes target pre-trigger sample count (0 .. buf_capacity - 1) from '0%'..'75%'."""
    cap = max(2, int(buf_capacity))
    s = (pre_pct_str or "25%").strip().rstrip("%")
    try:
        pct = max(0, min(90, int(s)))
    except ValueError:
        pct = 25
    if pct <= 0:
        return 0
    return max(1, min(cap - 1, int(round((cap * pct) / 100.0))))


def evaluate_sample_trigger(
    cond: str,
    curr_val: float,
    curr_raw: Optional[int],
    prev_val: Optional[float],
    prev_raw: Optional[int],
    level_float: Optional[float],
    level_mask: Optional[int],
    float_tol: float = 1e-9,
) -> bool:
    """
    Evaluates whether the current polled sample satisfies the trigger condition.
    Edge/change conditions require a valid previous sample since arming so they
    never false-fire on the very first static baseline sample.
    """
    if curr_val is None or math.isnan(curr_val):
        return False

    if cond == "Change (≠)":
        if prev_val is None or math.isnan(prev_val):
            return False
        return curr_val != prev_val

    if cond == "Bit Set (&)":
        if curr_raw is None or not level_mask:
            return False
        return (int(curr_raw) & int(level_mask)) != 0

    if cond == "Bit Rise (&↗)":
        if curr_raw is None or prev_raw is None or not level_mask:
            return False
        m = int(level_mask)
        return ((int(prev_raw) & m) == 0) and ((int(curr_raw) & m) != 0)

    if level_float is None:
        return False

    if cond == "Rising ↗":
        if prev_val is None or math.isnan(prev_val):
            return False
        return (prev_val < level_float) and (curr_val >= level_float)

    if cond == "Falling ↘":
        if prev_val is None or math.isnan(prev_val):
            return False
        return (prev_val > level_float) and (curr_val <= level_float)

    if cond == "Either ⇅":
        if prev_val is None or math.isnan(prev_val):
            return False
        up = (prev_val < level_float) and (curr_val >= level_float)
        dn = (prev_val > level_float) and (curr_val <= level_float)
        return up or dn

    if cond == "Above (>)":
        return curr_val > level_float

    if cond == "Below (<)":
        return curr_val < level_float

    if cond == "Equal (==)":
        scale = max(1.0, abs(curr_val), abs(level_float))
        return abs(curr_val - level_float) <= (float_tol * scale)

    return False
