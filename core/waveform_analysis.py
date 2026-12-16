# waveform_analysis.py
"""
Pure-Python deterministic waveform statistics, signal-health checks,
control-loop step-response solver, radix-2 FFT spectral analyzer,
and specification verifier for the RISC-V Debugger MCP server.

Zero external dependencies beyond the Python standard library; all
returned dictionaries are strictly JSON-safe (no raw NaN or Infinity).
"""
from __future__ import annotations

import csv
import math
import os
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union


NumberOrNone = Optional[Union[int, float]]


# =========================================================================
# JSON-SAFE NUMERIC & BUFFER HELPERS
# =========================================================================

def _is_finite(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _json_float(val: Optional[float], digits: int = 6) -> Optional[float]:
    """Converts a float to a rounded JSON-safe number, mapping NaN/Inf/None to None."""
    if val is None or not _is_finite(val):
        return None
    f = float(val)
    if abs(f) < 1e-15:
        return 0.0
    return round(f, digits)


def unwrap_ring_buffer(values: Sequence[NumberOrNone], head_index: int) -> List[NumberOrNone]:
    """
    Unwraps a circular ring buffer into chronological [oldest ... newest] order.
    Assumes `head_index` is the firmware's next-write index (modulo len(values)).
    """
    n = len(values)
    if n == 0:
        return []
    pivot = int(head_index) % n
    if pivot == 0:
        return list(values)
    return list(values[pivot:]) + list(values[:pivot])


def downsample_preview(values: Sequence[NumberOrNone], max_points: int = 32) -> List[Optional[float]]:
    """
    Produces a compact JSON-safe waveform preview (<= max_points) while preserving
    local extrema (peaks, troughs, overshoots, and spikes) across buckets.
    """
    max_points = max(4, int(max_points))
    cleaned: List[Optional[float]] = [
        _json_float(float(v), 5) if _is_finite(v) else None for v in values
    ]
    n = len(cleaned)
    if n <= max_points:
        return cleaned

    # Reserve first and last samples; allocate middle buckets as min/max pairs or midpoints
    preview: List[Optional[float]] = [cleaned[0]]
    rem_slots = max_points - 2
    interior = cleaned[1:-1]
    m = len(interior)

    if rem_slots >= 4:
        num_buckets = rem_slots // 2
        for b in range(num_buckets):
            lo = int(round(b * m / num_buckets))
            hi = int(round((b + 1) * m / num_buckets))
            bucket = interior[lo:max(lo + 1, hi)]
            finite_pts = [(idx, val) for idx, val in enumerate(bucket) if val is not None]
            if not finite_pts:
                preview.extend([None, None])
            elif len(finite_pts) == 1:
                preview.append(finite_pts[0][1])
            else:
                min_pt = min(finite_pts, key=lambda p: p[1])
                max_pt = max(finite_pts, key=lambda p: p[1])
                if min_pt[0] <= max_pt[0]:
                    preview.append(min_pt[1])
                    if len(preview) < max_points - 1:
                        preview.append(max_pt[1])
                else:
                    preview.append(max_pt[1])
                    if len(preview) < max_points - 1:
                        preview.append(min_pt[1])
        # Fill any odd remaining slot before the final sample
        while len(preview) < max_points - 1:
            mid_idx = min(m - 1, int(round((len(preview) / max_points) * m)))
            preview.append(interior[mid_idx])
    else:
        for s in range(rem_slots):
            idx = min(m - 1, int(round((s + 0.5) * m / rem_slots)))
            preview.append(interior[idx])

    preview.append(cleaned[-1])
    return preview[:max_points]


def export_capture_csv(
    csv_path: str,
    channels: Dict[str, Sequence[NumberOrNone]],
    sample_rate_hz: Optional[float] = None,
    timestamps_s: Optional[Sequence[float]] = None,
) -> str:
    """
    Exports a single- or multi-channel capture to UTF-8 CSV and returns the absolute file path.
    """
    abs_path = os.path.abspath(csv_path)
    parent_dir = os.path.dirname(abs_path)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    ch_names = list(channels.keys())
    n_rows = max((len(v) for v in channels.values()), default=0)
    valid_ts = (
        timestamps_s is not None
        and len(timestamps_s) == n_rows
        and n_rows > 0
        and _is_finite(timestamps_s[0])
    )
    valid_fs = _is_finite(sample_rate_hz) and float(sample_rate_hz) > 0.0
    has_time = valid_ts or valid_fs

    header = ["sample_index"]
    if has_time:
        header.append("time_s")
    header.extend(ch_names)

    with open(abs_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        for i in range(n_rows):
            row: List[Any] = [i]
            if has_time:
                if valid_ts and _is_finite(timestamps_s[i]):
                    t_val: Optional[float] = float(timestamps_s[i]) - float(timestamps_s[0])
                elif valid_fs:
                    t_val = i / float(sample_rate_hz)
                else:
                    t_val = None
                row.append("" if t_val is None else f"{t_val:.6f}")
            for ch in ch_names:
                seq = channels[ch]
                val = seq[i] if i < len(seq) else None
                row.append("" if not _is_finite(val) else val)
            writer.writerow(row)

    return abs_path


# =========================================================================
# BASIC SUMMARY STATISTICS
# =========================================================================

def _median_sorted(sorted_vals: List[float]) -> Optional[float]:
    m = len(sorted_vals)
    if m == 0:
        return None
    mid = m // 2
    if m % 2 == 1:
        return sorted_vals[mid]
    return 0.5 * (sorted_vals[mid - 1] + sorted_vals[mid])


def compute_basic_summary(values: Sequence[NumberOrNone]) -> Dict[str, Any]:
    """Computes compact JSON-safe summary statistics used by capture tools."""
    total_n = len(values)
    finite = [float(v) for v in values if _is_finite(v)]
    nan_count = total_n - len(finite)

    if not finite:
        return {
            "count": total_n,
            "valid_count": 0,
            "nan_count": nan_count,
            "min": None,
            "max": None,
            "mean": None,
            "std": None,
            "rms": None,
            "pk_to_pk": None,
        }

    m = len(finite)
    vmin = min(finite)
    vmax = max(finite)
    mean_v = sum(finite) / m
    var_v = sum((x - mean_v) ** 2 for x in finite) / m
    std_v = math.sqrt(max(0.0, var_v))
    rms_v = math.sqrt(sum(x * x for x in finite) / m)

    return {
        "count": total_n,
        "valid_count": m,
        "nan_count": nan_count,
        "min": _json_float(vmin),
        "max": _json_float(vmax),
        "mean": _json_float(mean_v),
        "std": _json_float(std_v),
        "rms": _json_float(rms_v),
        "pk_to_pk": _json_float(vmax - vmin),
    }


def _compute_full_stats(values: Sequence[NumberOrNone]) -> Tuple[Dict[str, Any], List[float]]:
    total_n = len(values)
    finite = [float(v) for v in values if _is_finite(v)]
    nan_count = total_n - len(finite)

    if not finite:
        return (
            {
                "count": total_n,
                "valid_count": 0,
                "nan_count": nan_count,
                "min": None,
                "max": None,
                "mean": None,
                "median": None,
                "rms": None,
                "std_dev": None,
                "pk_to_pk": None,
            },
            [],
        )

    m = len(finite)
    s_vals = sorted(finite)
    vmin = s_vals[0]
    vmax = s_vals[-1]
    mean_v = sum(finite) / m
    med_v = _median_sorted(s_vals)
    var_v = sum((x - mean_v) ** 2 for x in finite) / m
    std_v = math.sqrt(max(0.0, var_v))
    rms_v = math.sqrt(sum(x * x for x in finite) / m)

    stats = {
        "count": total_n,
        "valid_count": m,
        "nan_count": nan_count,
        "min": _json_float(vmin),
        "max": _json_float(vmax),
        "mean": _json_float(mean_v),
        "median": _json_float(med_v),
        "rms": _json_float(rms_v),
        "std_dev": _json_float(std_v),
        "pk_to_pk": _json_float(vmax - vmin),
    }
    return stats, finite


# =========================================================================
# INTERPOLATION & TIMING HELPERS
# =========================================================================

def _build_interpolated_series(
    values: Sequence[NumberOrNone],
    sample_rate_hz: Optional[float],
    timestamps_s: Optional[Sequence[float]],
) -> Tuple[List[float], List[float], Optional[float], Optional[float]]:
    """
    Linearly interpolates across isolated NaN gaps for time/spectral continuity
    and resolves uniform or measured timestamps + effective sample rate.
    Returns (clean_series, rel_times_s, effective_fs_hz, dt_jitter_pct).
    """
    n = len(values)
    if n == 0:
        return [], [], None, None

    # Fill isolated NaNs via linear interpolation (or nearest valid edge)
    valid_pairs = [(i, float(v)) for i, v in enumerate(values) if _is_finite(v)]
    if not valid_pairs:
        return [], [], None, None

    interp = [0.0] * n
    first_i, first_v = valid_pairs[0]
    for i in range(first_i + 1):
        interp[i] = first_v

    for (i0, v0), (i1, v1) in zip(valid_pairs, valid_pairs[1:]):
        interp[i0] = v0
        span = i1 - i0
        for k in range(1, span):
            frac = k / span
            interp[i0 + k] = v0 + frac * (v1 - v0)
        interp[i1] = v1

    last_i, last_v = valid_pairs[-1]
    for i in range(last_i, n):
        interp[i] = last_v

    # Resolve timestamps & sample rate
    eff_fs: Optional[float] = None
    jitter_pct: Optional[float] = None

    if timestamps_s is not None and len(timestamps_s) == n and all(_is_finite(t) for t in timestamps_s):
        t0 = float(timestamps_s[0])
        rel_t = [max(0.0, float(t) - t0) for t in timestamps_s]
        if n >= 2 and rel_t[-1] > 0.0:
            dts = [rel_t[i + 1] - rel_t[i] for i in range(n - 1) if (rel_t[i + 1] - rel_t[i]) > 0.0]
            if dts:
                mean_dt = rel_t[-1] / (n - 1)
                eff_fs = 1.0 / mean_dt if mean_dt > 0.0 else None
                if len(dts) >= 2 and mean_dt > 0.0:
                    max_dev = max(abs(dt - mean_dt) for dt in dts)
                    jitter_pct = (max_dev / mean_dt) * 100.0
        if _is_finite(sample_rate_hz) and float(sample_rate_hz) > 0.0 and eff_fs is None:
            eff_fs = float(sample_rate_hz)
    elif _is_finite(sample_rate_hz) and float(sample_rate_hz) > 0.0:
        eff_fs = float(sample_rate_hz)
        rel_t = [i / eff_fs for i in range(n)]
    else:
        # Unit-sample index timeline when sample_rate_hz is not supplied
        rel_t = [float(i) for i in range(n)]

    return interp, rel_t, eff_fs, jitter_pct


# =========================================================================
# SIGNAL HEALTH (RAIL CLIPPING, GLITCH SPIKES, MONOTONICITY)
# =========================================================================

def _compute_signal_health(
    series: List[float],
    valid_range: Optional[Tuple[float, float]] = None,
    dt_jitter_pct: Optional[float] = None,
) -> Dict[str, Any]:
    n = len(series)
    if n == 0:
        return {
            "clipped_low_samples": 0,
            "clipped_high_samples": 0,
            "saturation_pct": 0.0,
            "spike_outliers": 0,
            "is_constant": True,
            "is_monotonic": False,
            "sample_jitter_pct": None,
        }

    vmin = min(series)
    vmax = max(series)
    pk2pk = vmax - vmin
    eps = max(1e-12, 1e-6 * max(1.0, pk2pk))
    is_constant = pk2pk <= eps

    # Monotonicity check (ignoring tiny floating-point roundoff)
    if n >= 2 and not is_constant:
        diffs = [series[i + 1] - series[i] for i in range(n - 1)]
        mono_tol = max(1e-12, 1e-5 * pk2pk)
        non_dec = all(d >= -mono_tol for d in diffs)
        non_inc = all(d <= mono_tol for d in diffs)
        is_monotonic = non_dec or non_inc
    else:
        is_monotonic = False

    # Rail / saturation clipping detection
    clipped_low = 0
    clipped_high = 0
    if valid_range is not None and len(valid_range) == 2:
        lo_rail, hi_rail = float(valid_range[0]), float(valid_range[1])
        if lo_rail > hi_rail:
            lo_rail, hi_rail = hi_rail, lo_rail
        rail_tol = max(1e-9, 1e-5 * max(1.0, hi_rail - lo_rail))
        clipped_low = sum(1 for x in series if x <= lo_rail + rail_tol)
        clipped_high = sum(1 for x in series if x >= hi_rail - rail_tol)
    elif n >= 6 and not is_constant:
        # Heuristic flat-top/flat-bottom transient saturation detector when rails are unspecified:
        # Flag consecutive runs (>= 3 samples) pinned at global max/min ONLY when that extreme
        # sits materially outside the steady-state tail (avoids false-flagging normal settling).
        tail_n = max(3, min(25, n // 5))
        tail_mean = sum(series[-tail_n:]) / tail_n
        head_mean = series[0]
        extreme_tol = max(1e-9, 1e-4 * pk2pk)

        def _count_flat_runs(target_extreme: float) -> int:
            total = 0
            run = 0
            for x in series:
                if abs(x - target_extreme) <= extreme_tol:
                    run += 1
                else:
                    if run >= 3:
                        total += run
                    run = 0
            if run >= 3:
                total += run
            return total

        if vmax > max(tail_mean, head_mean) + 0.08 * pk2pk:
            clipped_high = _count_flat_runs(vmax)
        if vmin < min(tail_mean, head_mean) - 0.08 * pk2pk:
            clipped_low = _count_flat_runs(vmin)

    # Single-sample glitch / spike outlier detection (robust against sharp step edges)
    spike_outliers = 0
    if n >= 5 and not is_constant:
        abs_diffs = sorted(abs(series[i + 1] - series[i]) for i in range(n - 1))
        med_diff = _median_sorted(abs_diffs) or 0.0
        spike_thresh = max(6.0 * med_diff, 0.15 * pk2pk)
        for i in range(1, n - 1):
            d_prev = series[i] - series[i - 1]
            d_next = series[i] - series[i + 1]
            # Must jump away from BOTH neighbors in the same direction
            if d_prev * d_next > 0.0 and min(abs(d_prev), abs(d_next)) > spike_thresh:
                spike_outliers += 1

    sat_pct = ((clipped_low + clipped_high) / n) * 100.0
    return {
        "clipped_low_samples": clipped_low,
        "clipped_high_samples": clipped_high,
        "saturation_pct": _json_float(sat_pct, 3),
        "spike_outliers": spike_outliers,
        "is_constant": is_constant,
        "is_monotonic": is_monotonic,
        "sample_jitter_pct": _json_float(dt_jitter_pct, 3),
    }


# =========================================================================
# PURE-PYTHON RADIX-2 FFT & SPECTRAL / OSCILLATION ANALYZER
# =========================================================================

def _next_pow2(n: int) -> int:
    p = 1
    while p < n:
        p <<= 1
    return p


def _fft_radix2(buf: List[complex]) -> List[complex]:
    """In-place iterative Cooley-Tukey radix-2 FFT (len(buf) must be a power of 2)."""
    n = len(buf)
    a = list(buf)
    if n <= 1:
        return a

    # Bit-reversal permutation
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            a[i], a[j] = a[j], a[i]

    length = 2
    while length <= n:
        half = length >> 1
        angle = -2.0 * math.pi / length
        w_step = complex(math.cos(angle), math.sin(angle))
        for start in range(0, n, length):
            w = 1.0 + 0.0j
            for k in range(half):
                u = a[start + k]
                v = a[start + k + half] * w
                a[start + k] = u + v
                a[start + k + half] = u - v
                w *= w_step
        length <<= 1

    return a


def _detrend_linear(y: List[float]) -> List[float]:
    """Removes best-fit straight line (DC + linear drift) prior to spectral analysis."""
    m = len(y)
    if m <= 2:
        mean_y = sum(y) / max(1, m)
        return [v - mean_y for v in y]
    mean_x = 0.5 * (m - 1)
    mean_y = sum(y) / m
    sxx = sum((i - mean_x) ** 2 for i in range(m))
    if sxx <= 0.0:
        return [v - mean_y for v in y]
    sxy = sum((i - mean_x) * (y[i] - mean_y) for i in range(m))
    slope = sxy / sxx
    intercept = mean_y - slope * mean_x
    return [y[i] - (intercept + slope * i) for i in range(m)]


def _compute_spectral_metrics(
    series: List[float],
    eff_fs: Optional[float],
    step_ctx: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Computes dominant oscillation frequency/period and classifies whether oscillation
    is damped, sustained (limit cycle), or growing (divergent).
    When a step response is present, analyzes the post-first-crossing residual around
    steady-state so step-edge 1/f energy never masks real loop ringing.
    """
    n = len(series)
    empty_res = {
        "dominant_freq_hz": None,
        "dominant_period_s": None,
        "dominant_period_samples": None,
        "dominant_power_ratio": None,
        "zero_crossing_freq_hz": None,
        "oscillation_sustained": False,
        "oscillation_growing": False,
    }
    if n < 6:
        return empty_res

    total_pk2pk = max(series) - min(series)
    if total_pk2pk <= 1e-12:
        return empty_res

    # Isolate oscillatory residual
    ref_scale = total_pk2pk
    if step_ctx and step_ctx.get("detected_step"):
        ss_val = step_ctx["raw_steady_state"]
        first_cross = step_ctx.get("first_target_cross_idx")
        ref_scale = max(abs(step_ctx["raw_step_span"]), total_pk2pk, 1e-9)
        if first_cross is not None and (n - first_cross) >= 6:
            residual = [series[i] - ss_val for i in range(first_cross, n)]
        else:
            # Overdamped / never crossed target: remove smooth first-order step curve
            residual = _detrend_linear(series[step_ctx["step_start_index"]:])
    else:
        residual = _detrend_linear(series)

    m = len(residual)
    if m < 6:
        return empty_res

    res_pk2pk = max(residual) - min(residual)
    if res_pk2pk <= max(1e-12, 0.005 * ref_scale):
        # Residual is < 0.5% of signal span (effectively flat/settled noise-free response)
        return empty_res

    # Zero-crossing rate sanity check & envelope evolution
    zc_indices: List[float] = []
    deadband = 0.03 * res_pk2pk
    last_sign = 0
    last_idx = 0
    for i, val in enumerate(residual):
        if abs(val) <= deadband:
            continue
        sgn = 1 if val > 0.0 else -1
        if last_sign != 0 and sgn != last_sign:
            denom = abs(residual[i]) + abs(residual[last_idx])
            frac = abs(residual[last_idx]) / denom if denom > 0.0 else 0.5
            zc_indices.append(last_idx + frac * (i - last_idx))
        last_sign = sgn
        last_idx = i

    zc_period_samples: Optional[float] = None
    if len(zc_indices) >= 3:
        half_periods = [zc_indices[k + 1] - zc_indices[k] for k in range(len(zc_indices) - 1)]
        mean_hp = sum(half_periods) / len(half_periods)
        if mean_hp > 0.0:
            zc_period_samples = 2.0 * mean_hp

    # Hann-windowed zero-padded radix-2 FFT
    hann = [0.5 * (1.0 - math.cos(2.0 * math.pi * i / (m - 1))) for i in range(m)]
    windowed = [residual[i] * hann[i] for i in range(m)]

    # Zero-pad 4x (capped at 65536) for sub-bin frequency precision
    n_fft = min(65536, max(256, _next_pow2(m) * 4))
    if n_fft < _next_pow2(m):
        n_fft = _next_pow2(m)
    fft_in = [complex(v, 0.0) for v in windowed] + [0.0j] * (n_fft - m)
    spec = _fft_radix2(fft_in)

    half_n = n_fft // 2
    mags = [abs(spec[k]) for k in range(half_n + 1)]
    powers = [mg * mg for mg in mags]

    # Exclude DC / sub-1-cycle drift bins: require at least ~1.1 cycles inside window m
    min_bin = max(1, int(math.ceil(1.1 * n_fft / m)))
    if min_bin >= half_n:
        min_bin = 1

    search_powers = powers[min_bin : half_n + 1]
    total_ac_power = sum(search_powers)
    if total_ac_power <= 1e-24:
        return empty_res

    rel_peak = max(range(len(search_powers)), key=lambda idx: search_powers[idx])
    k_peak = min_bin + rel_peak

    # Parabolic log-magnitude interpolation for sub-bin frequency peak
    k_interp = float(k_peak)
    if 1 <= k_peak < half_n and mags[k_peak - 1] > 0.0 and mags[k_peak] > 0.0 and mags[k_peak + 1] > 0.0:
        a_ln = math.log(mags[k_peak - 1])
        b_ln = math.log(mags[k_peak])
        c_ln = math.log(mags[k_peak + 1])
        denom = a_ln - 2.0 * b_ln + c_ln
        if abs(denom) > 1e-12:
            delta = 0.5 * (a_ln - c_ln) / denom
            if -1.0 <= delta <= 1.0:
                k_interp = k_peak + delta

    # Measure spectral concentration in narrow main-lobe neighborhood around k_peak
    lobe_half = max(2, int(math.ceil(2.0 * n_fft / m)))
    lo_b = max(min_bin, k_peak - lobe_half)
    hi_b = min(half_n, k_peak + lobe_half)
    peak_band_power = sum(powers[lo_b : hi_b + 1])
    power_ratio = peak_band_power / total_ac_power

    dom_freq_norm = k_interp / n_fft  # cycles per sample
    if dom_freq_norm <= 0.0:
        return empty_res

    period_samples = 1.0 / dom_freq_norm
    dom_freq_hz = (dom_freq_norm * eff_fs) if eff_fs else None
    dom_period_s = (period_samples / eff_fs) if eff_fs else None
    zc_freq_hz = (eff_fs / zc_period_samples) if (eff_fs and zc_period_samples) else None

    # Envelope evolution across early vs. late half of residual
    mid = m // 2
    early = residual[:max(2, mid)]
    late = residual[max(2, mid):]
    rms_early = math.sqrt(sum(x * x for x in early) / len(early))
    rms_late = math.sqrt(sum(x * x for x in late) / len(late))
    late_pk2pk = (max(late) - min(late)) if late else 0.0

    enough_cycles = (m / period_samples) >= 1.75 and len(zc_indices) >= 3
    coherent_tone = power_ratio >= 0.25

    osc_growing = bool(
        enough_cycles
        and rms_early > 0.0
        and rms_late > 1.20 * rms_early
        and late_pk2pk >= 0.03 * ref_scale
    )
    osc_sustained = bool(
        enough_cycles
        and coherent_tone
        and (
            osc_growing
            or (rms_early > 0.0 and rms_late >= 0.55 * rms_early and late_pk2pk >= 0.02 * ref_scale)
        )
    )

    return {
        "dominant_freq_hz": _json_float(dom_freq_hz, 4),
        "dominant_period_s": _json_float(dom_period_s, 4),
        "dominant_period_samples": _json_float(period_samples, 3),
        "dominant_power_ratio": _json_float(power_ratio, 4),
        "zero_crossing_freq_hz": _json_float(zc_freq_hz, 4),
        "oscillation_sustained": osc_sustained,
        "oscillation_growing": osc_growing,
    }


# =========================================================================
# STEP-RESPONSE SOLVER
# =========================================================================

def _first_level_crossing_time(
    y: List[float],
    t: List[float],
    start_idx: int,
    level: float,
    direction: float,
) -> Tuple[Optional[float], Optional[int]]:
    """
    Finds the linearly interpolated time `t_cross` and post-crossing index
    where `direction * (y - level)` transitions from < 0 to >= 0.
    """
    n = len(y)
    if start_idx >= n:
        return None, None
    if direction * (y[start_idx] - level) >= 0.0:
        return t[start_idx], start_idx

    for i in range(start_idx, n - 1):
        d0 = direction * (y[i] - level)
        d1 = direction * (y[i + 1] - level)
        if d0 < 0.0 <= d1:
            denom = y[i + 1] - y[i]
            frac = (level - y[i]) / denom if abs(denom) > 1e-15 else 0.5
            frac = max(0.0, min(1.0, frac))
            t_cross = t[i] + frac * (t[i + 1] - t[i])
            return t_cross, i + 1
    return None, None


def _compute_settling_time(
    y: List[float],
    t: List[float],
    start_idx: int,
    center_val: float,
    band_half_width: float,
) -> Tuple[Optional[float], bool]:
    """
    Returns (settling_time_delta, is_settled) relative to t[start_idx].
    If the final samples lie outside `center_val +- band_half_width`, returns (None, False).
    """
    n = len(y)
    if n - start_idx < 2 or band_half_width <= 0.0:
        return None, False

    # Require final samples to remain inside the settling band
    tail_chk = min(3, n - start_idx)
    if any(abs(y[n - 1 - k] - center_val) > band_half_width for k in range(tail_chk)):
        return None, False

    last_out_idx = None
    for i in range(n - 1, start_idx - 1, -1):
        if abs(y[i] - center_val) > band_half_width:
            last_out_idx = i
            break

    if last_out_idx is None:
        return 0.0, True

    if last_out_idx >= n - 1:
        return None, False

    # Linearly interpolate between last_out_idx (outside) and last_out_idx + 1 (inside)
    err_out = abs(y[last_out_idx] - center_val)
    err_in = abs(y[last_out_idx + 1] - center_val)
    denom = err_out - err_in
    frac = (err_out - band_half_width) / denom if denom > 1e-15 else 1.0
    frac = max(0.0, min(1.0, frac))
    t_enter = t[last_out_idx] + frac * (t[last_out_idx + 1] - t[last_out_idx])
    return max(0.0, t_enter - t[start_idx]), True


def _resolve_setpoint_input(
    setpoint: Optional[Union[int, float, Sequence[NumberOrNone]]],
    n_samples: int,
) -> Tuple[Optional[float], Optional[int]]:
    """
    Resolves either a scalar numeric setpoint or a reference setpoint channel array.
    If the reference channel steps mid-capture, also returns the exact step index!
    """
    if setpoint is None:
        return None, None
    if _is_finite(setpoint):
        return float(setpoint), None
    if isinstance(setpoint, Sequence) and not isinstance(setpoint, (str, bytes)):
        ref_clean = [float(v) for v in setpoint if _is_finite(v)]
        if not ref_clean:
            return None, None
        r_min, r_max = min(ref_clean), max(ref_clean)
        r_span = r_max - r_min
        tail_n = max(1, min(20, len(ref_clean) // 5 or 1))
        final_sp = sum(ref_clean[-tail_n:]) / tail_n

        # Detect step edge in reference channel if it changed significantly mid-capture
        ref_step_idx: Optional[int] = None
        if len(setpoint) == n_samples and r_span > max(1e-9, 1e-3 * abs(final_sp)):
            interp_ref, _, _, _ = _build_interpolated_series(setpoint, None, None)
            mid_lvl = interp_ref[0] + 0.5 * (final_sp - interp_ref[0])
            direction = 1.0 if final_sp >= interp_ref[0] else -1.0
            for i in range(n_samples - 1):
                if direction * (interp_ref[i] - mid_lvl) < 0.0 <= direction * (interp_ref[i + 1] - mid_lvl):
                    ref_step_idx = i
                    break
        return final_sp, ref_step_idx
    return None, None


def _compute_step_response(
    series: List[float],
    rel_t: List[float],
    eff_fs: Optional[float],
    setpoint_val: Optional[float],
    ref_step_idx: Optional[int],
    settling_band_pct: float = 2.0,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Solves step-response parameters and returns (public_step_dict, internal_step_ctx).
    """
    n = len(series)
    has_real_time = eff_fs is not None and eff_fs > 0.0
    if n < 4:
        return (
            {
                "detected_step": False,
                "setpoint": _json_float(setpoint_val),
                "initial_value": _json_float(series[0]) if series else None,
                "steady_state_value": _json_float(series[-1]) if series else None,
                "steady_state_error": None,
                "steady_state_error_pct": None,
                "rise_time_10_90_s": None,
                "peak_value": None,
                "overshoot_pct": None,
                "settling_band_pct": _json_float(settling_band_pct, 2),
                "settling_time_2pct_s": None,
                "settling_time_s": None,
                "settled": False,
                "damping_regime": "insufficient_samples",
            },
            {"detected_step": False},
        )

    pk2pk = max(series) - min(series)
    tail_n = max(3, min(32, n // 6))
    steady_state = sum(series[-tail_n:]) / tail_n

    # Determine step_start_index and initial_value
    if ref_step_idx is not None and 0 <= ref_step_idx < n - 2:
        step_idx = ref_step_idx
        pre_slice = series[: max(1, step_idx + 1)]
        initial_val = sum(pre_slice) / len(pre_slice)
    else:
        # Check for a leading flat baseline around series[0]; if series[1] already jumps,
        # the capture started immediately at t = 0 of the step.
        lead_tol = max(1e-9, 0.025 * pk2pk)
        flat_len = 1
        while flat_len < (n - tail_n) and abs(series[flat_len] - series[0]) <= lead_tol:
            flat_len += 1
        if flat_len >= 2:
            initial_val = sum(series[:flat_len]) / flat_len
            step_idx = flat_len - 1
        else:
            initial_val = series[0]
            step_idx = 0

    target_val = setpoint_val if setpoint_val is not None else steady_state
    cmd_span = target_val - initial_val
    resp_span = steady_state - initial_val

    # Steady-state error (signed: steady_state - setpoint, matching control diagnostic schema)
    ss_err: Optional[float] = None
    ss_err_pct: Optional[float] = None
    if setpoint_val is not None:
        ss_err = steady_state - setpoint_val
        denom_sp = abs(cmd_span) if abs(cmd_span) > max(1e-9, 0.05 * abs(setpoint_val)) else abs(setpoint_val)
        if denom_sp > 1e-12:
            ss_err_pct = (abs(ss_err) / denom_sp) * 100.0
        else:
            ss_err_pct = 0.0 if abs(ss_err) <= 1e-9 else None

    # Decide if an actual step transient occurred
    if setpoint_val is not None:
        cmd_exceeds_floor = abs(cmd_span) > max(1e-9, 0.08 * max(pk2pk, abs(setpoint_val) * 0.01))
        signal_actually_moved = pk2pk > max(1e-9, 0.03 * abs(cmd_span))
        detected_step = cmd_exceeds_floor and signal_actually_moved
    else:
        detected_step = pk2pk > 1e-9 and abs(resp_span) >= 0.35 * pk2pk

    if not detected_step:
        at_target = (
            abs(target_val - steady_state) <= max(1e-9, (settling_band_pct / 100.0) * max(1.0, abs(target_val)))
            if setpoint_val is not None
            else pk2pk <= max(1e-9, (settling_band_pct / 100.0) * max(1.0, abs(target_val)))
        )
        no_resp = setpoint_val is not None and not at_target
        return (
            {
                "detected_step": False,
                "step_start_index": step_idx,
                "setpoint": _json_float(setpoint_val),
                "initial_value": _json_float(initial_val),
                "steady_state_value": _json_float(steady_state),
                "steady_state_error": _json_float(ss_err),
                "steady_state_error_pct": _json_float(ss_err_pct, 4),
                "rise_time_10_90_s": None,
                "rise_time_10_90_samples": None,
                "peak_value": _json_float(max(series)),
                "overshoot_pct": None if no_resp else (0.0 if setpoint_val is not None else None),
                "settling_band_pct": _json_float(settling_band_pct, 2),
                "settling_time_2pct_s": None,
                "settling_time_s": None,
                "settled": at_target,
                "damping_regime": "no_response" if no_resp else "steady_state_no_step",
            },
            {"detected_step": False},
        )

    direction = 1.0 if cmd_span >= 0.0 else -1.0
    span_mag = abs(cmd_span)
    post_vals = series[step_idx:]

    # Peak excursion in the step direction & undershoot in the reverse direction
    peak_rel_idx = max(range(len(post_vals)), key=lambda k: direction * post_vals[k])
    peak_val = post_vals[peak_rel_idx]
    peak_abs_idx = step_idx + peak_rel_idx
    peak_dt = max(0.0, rel_t[peak_abs_idx] - rel_t[step_idx])

    trough_val = min(post_vals, key=lambda v: direction * v)
    undershoot_exc = max(0.0, direction * (initial_val - trough_val))
    undershoot_pct = (undershoot_exc / span_mag) * 100.0 if span_mag > 1e-12 else 0.0

    # Overshoot % relative to target (setpoint if supplied, else steady_state)
    overshoot_exc = max(0.0, direction * (peak_val - target_val))
    overshoot_pct = (overshoot_exc / span_mag) * 100.0 if span_mag > 1e-12 else 0.0

    # Also compute overshoot relative to actual steady_state for damping classification
    resp_mag = abs(resp_span)
    if resp_mag > 1e-12:
        os_vs_ss_pct = max(0.0, (direction * (peak_val - steady_state) / resp_mag) * 100.0)
    else:
        os_vs_ss_pct = overshoot_pct

    # 10% -> 90% Rise Time
    lvl_10 = initial_val + 0.10 * cmd_span
    lvl_90 = initial_val + 0.90 * cmd_span
    t10, _ = _first_level_crossing_time(series, rel_t, step_idx, lvl_10, direction)
    t90, _ = _first_level_crossing_time(series, rel_t, step_idx, lvl_90, direction)
    rise_dt = (t90 - t10) if (t10 is not None and t90 is not None and t90 >= t10) else None

    # First crossing of steady_state (used to isolate post-rise ringing for FFT)
    _, first_ss_cross_idx = _first_level_crossing_time(
        series,
        rel_t,
        step_idx,
        initial_val + 0.98 * resp_span,
        1.0 if resp_span >= 0.0 else -1.0,
    )

    # Settling time around steady_state within +-2% and +-settling_band_pct of step span
    band_scale = span_mag if span_mag > 1e-12 else max(abs(steady_state), 1.0)
    settle_2_dt, settled_2 = _compute_settling_time(
        series, rel_t, step_idx, steady_state, 0.02 * band_scale
    )
    req_band = max(0.1, float(settling_band_pct))
    settle_req_dt, settled_req = _compute_settling_time(
        series, rel_t, step_idx, steady_state, (req_band / 100.0) * band_scale
    )

    rise_s = rise_dt if has_real_time else None
    rise_samples = (rise_dt * eff_fs) if (has_real_time and rise_dt is not None) else rise_dt

    settle_2_s = settle_2_dt if has_real_time else None
    settle_req_s = settle_req_dt if has_real_time else None
    settle_samples = (settle_req_dt * eff_fs) if (has_real_time and settle_req_dt is not None) else settle_req_dt

    # Initial damping regime (refined once spectral oscillation flags are evaluated)
    if not settled_req and os_vs_ss_pct > 5.0:
        damping = "underdamped"
    elif os_vs_ss_pct > 1.5:
        damping = "underdamped"
    elif os_vs_ss_pct > 0.15 or (
        rise_dt is not None and settle_2_dt is not None and rise_dt > 0.0 and (settle_2_dt / rise_dt) <= 1.85
    ):
        damping = "critically_damped"
    else:
        damping = "overdamped"

    step_dict = {
        "detected_step": True,
        "step_start_index": step_idx,
        "setpoint": _json_float(target_val),
        "initial_value": _json_float(initial_val),
        "steady_state_value": _json_float(steady_state),
        "steady_state_error": _json_float(ss_err),
        "steady_state_error_pct": _json_float(ss_err_pct, 4),
        "rise_time_10_90_s": _json_float(rise_s, 5),
        "rise_time_10_90_samples": _json_float(rise_samples, 3),
        "peak_value": _json_float(peak_val),
        "peak_time_s": _json_float(peak_dt if has_real_time else None, 5),
        "overshoot_pct": _json_float(overshoot_pct, 3),
        "overshoot_vs_steady_state_pct": _json_float(os_vs_ss_pct, 3),
        "undershoot_pct": _json_float(undershoot_pct, 3),
        "settling_band_pct": _json_float(req_band, 2),
        "settling_time_2pct_s": _json_float(settle_2_s, 5),
        "settling_time_s": _json_float(settle_req_s, 5),
        "settling_time_samples": _json_float(settle_samples, 3),
        "settled": settled_req,
        "damping_regime": damping,
    }

    internal_ctx = {
        "detected_step": True,
        "step_start_index": step_idx,
        "raw_steady_state": steady_state,
        "raw_step_span": cmd_span,
        "first_target_cross_idx": first_ss_cross_idx,
    }
    return step_dict, internal_ctx


# =========================================================================
# SPECIFICATION GRADING & DIAGNOSTICS
# =========================================================================

def _evaluate_expected_spec(
    expected_spec: Optional[Dict[str, Any]],
    stats: Dict[str, Any],
    signal_health: Dict[str, Any],
    step_response: Dict[str, Any],
    spectral: Dict[str, Any],
    has_sample_rate: bool,
) -> Optional[Dict[str, Any]]:
    if not expected_spec:
        return None

    violations: List[str] = []
    checks: Dict[str, Dict[str, Any]] = {}

    def _record(rule: str, passed: bool, actual: Any, limit: Any, msg_on_fail: str):
        checks[rule] = {"passed": passed, "actual": actual, "expected": limit}
        if not passed:
            violations.append(msg_on_fail)

    # 1. Max overshoot %
    if expected_spec.get("max_overshoot_pct") is not None:
        lim = float(expected_spec["max_overshoot_pct"])
        act = step_response.get("overshoot_pct")
        if act is None:
            _record("max_overshoot_pct", False, None, lim, "Could not measure overshoot_pct (no step detected).")
        else:
            _record(
                "max_overshoot_pct",
                act <= lim + 1e-9,
                act,
                lim,
                f"overshoot_pct ({act:.2f}%) exceeds max_overshoot_pct ({lim:.2f}%)",
            )

    # 2. Max settling time (s)
    if expected_spec.get("max_settling_time_s") is not None:
        lim = float(expected_spec["max_settling_time_s"])
        band = step_response.get("settling_band_pct", 2.0)
        act = step_response.get("settling_time_s")
        if not has_sample_rate:
            _record(
                "max_settling_time_s",
                False,
                None,
                lim,
                "Cannot verify max_settling_time_s without sample_rate_hz.",
            )
        elif not step_response.get("settled") or act is None:
            _record(
                "max_settling_time_s",
                False,
                act,
                lim,
                f"Signal did not settle within +-{band}% band during capture.",
            )
        else:
            _record(
                "max_settling_time_s",
                act <= lim + 1e-9,
                act,
                lim,
                f"settling_time_s ({act:.4f} s) exceeds max_settling_time_s ({lim:.4f} s)",
            )

    # 3. Max rise time (s)
    if expected_spec.get("max_rise_time_s") is not None:
        lim = float(expected_spec["max_rise_time_s"])
        act = step_response.get("rise_time_10_90_s")
        if not has_sample_rate:
            _record("max_rise_time_s", False, None, lim, "Cannot verify max_rise_time_s without sample_rate_hz.")
        elif act is None:
            _record("max_rise_time_s", False, None, lim, "Signal never reached 90% of step target (rise time undefined).")
        else:
            _record(
                "max_rise_time_s",
                act <= lim + 1e-9,
                act,
                lim,
                f"rise_time_10_90_s ({act:.4f} s) exceeds max_rise_time_s ({lim:.4f} s)",
            )

    # 4. Max steady-state error (%)
    if expected_spec.get("max_steady_state_error_pct") is not None:
        lim = float(expected_spec["max_steady_state_error_pct"])
        act = step_response.get("steady_state_error_pct")
        if act is None:
            _record(
                "max_steady_state_error_pct",
                False,
                None,
                lim,
                "Cannot evaluate steady_state_error_pct without a non-zero setpoint.",
            )
        else:
            _record(
                "max_steady_state_error_pct",
                act <= lim + 1e-9,
                act,
                lim,
                f"steady_state_error_pct ({act:.3f}%) exceeds max_steady_state_error_pct ({lim:.3f}%)",
            )

    # 5. Max absolute steady-state error (useful when setpoint == 0)
    if expected_spec.get("max_steady_state_error") is not None:
        lim = float(expected_spec["max_steady_state_error"])
        raw_err = step_response.get("steady_state_error")
        act = abs(raw_err) if raw_err is not None else None
        if act is None:
            _record("max_steady_state_error", False, None, lim, "Cannot evaluate steady_state_error without a setpoint.")
        else:
            _record(
                "max_steady_state_error",
                act <= lim + 1e-9,
                round(act, 6),
                lim,
                f"|steady_state_error| ({act:.4f}) exceeds max_steady_state_error ({lim:.4f})",
            )

    # 6. Valid range / rail bounds
    if expected_spec.get("valid_range") is not None:
        vr = expected_spec["valid_range"]
        if isinstance(vr, (list, tuple)) and len(vr) == 2:
            lo, hi = float(vr[0]), float(vr[1])
            if lo > hi:
                lo, hi = hi, lo
            vmin = stats.get("min")
            vmax = stats.get("max")
            in_bounds = (vmin is not None and vmax is not None and vmin >= lo - 1e-9 and vmax <= hi + 1e-9)
            _record(
                "valid_range",
                in_bounds,
                [vmin, vmax],
                [lo, hi],
                f"Signal range [{vmin}, {vmax}] exceeded valid_range [{lo}, {hi}]",
            )

    # 7. Sustained oscillation check (forbidden by default if allow_sustained_oscillation is False)
    if expected_spec.get("allow_sustained_oscillation") is False:
        osc = bool(spectral.get("oscillation_sustained") or spectral.get("oscillation_growing"))
        _record(
            "allow_sustained_oscillation",
            not osc,
            osc,
            False,
            "Sustained or growing oscillation detected when allow_sustained_oscillation=False",
        )

    # 8. Target frequency check (optional for periodic/clock/PWM signals)
    if expected_spec.get("target_freq_hz") is not None:
        tgt_f = float(expected_spec["target_freq_hz"])
        tol_f = float(expected_spec.get("freq_tolerance_hz", max(1e-3, 0.05 * abs(tgt_f))))
        act_f = spectral.get("dominant_freq_hz")
        if act_f is None:
            _record("target_freq_hz", False, None, tgt_f, "Could not measure dominant_freq_hz.")
        else:
            _record(
                "target_freq_hz",
                abs(act_f - tgt_f) <= tol_f + 1e-9,
                act_f,
                f"{tgt_f} +- {tol_f}",
                f"dominant_freq_hz ({act_f:.4f} Hz) outside target {tgt_f:.4f} +- {tol_f:.4f} Hz",
            )

    return {
        "passed": len(violations) == 0,
        "checked_rules": len(checks),
        "violations": violations,
        "checks": checks,
    }


def _synthesize_diagnostics(
    stats: Dict[str, Any],
    signal_health: Dict[str, Any],
    step_response: Dict[str, Any],
    spectral: Dict[str, Any],
) -> List[str]:
    notes: List[str] = []

    if stats.get("nan_count", 0) > 0:
        notes.append(
            f"{stats['nan_count']} missing/NaN sample(s) detected and interpolated across for timing/spectral math."
        )

    if signal_health.get("clipped_high_samples", 0) > 0 or signal_health.get("clipped_low_samples", 0) > 0:
        notes.append(
            f"Rail clipping/saturation detected ({signal_health['clipped_low_samples']} low, "
            f"{signal_health['clipped_high_samples']} high samples) — check actuator clamp or integrator windup."
        )

    if signal_health.get("spike_outliers", 0) > 0:
        notes.append(
            f"{signal_health['spike_outliers']} single-sample spike outlier(s) detected "
            "(check ADC glitching, non-atomic multi-word reads, or DMA cache coherency)."
        )

    if signal_health.get("sample_jitter_pct") is not None and signal_health["sample_jitter_pct"] > 20.0:
        notes.append(
            f"Sampling interval jitter is {signal_health['sample_jitter_pct']:.1f}% "
            "(consider in-RAM buffer capture via capture_memory_buffer for cycle-accurate timing)."
        )

    if step_response.get("detected_step"):
        regime = step_response.get("damping_regime")
        os_pct = step_response.get("overshoot_pct") or 0.0
        ss_err_pct = step_response.get("steady_state_error_pct")
        if regime == "unstable_divergent":
            notes.append("Unstable divergent response: oscillation envelope grows over time.")
        elif regime == "undamped_oscillatory":
            f_str = (
                f" at {spectral['dominant_freq_hz']:.3f} Hz"
                if spectral.get("dominant_freq_hz") is not None
                else ""
            )
            notes.append(f"Sustained limit-cycle oscillation{f_str} without settling.")
        elif regime == "underdamped":
            f_str = (
                f" (ringing ~{spectral['dominant_freq_hz']:.3f} Hz)"
                if spectral.get("dominant_freq_hz") is not None
                else ""
            )
            notes.append(f"Underdamped step response with {os_pct:.2f}% overshoot{f_str}.")
        elif regime in ("critically_damped", "overdamped"):
            notes.append(f"Well-damped ({regime}) step response ({os_pct:.2f}% overshoot).")

        if ss_err_pct is not None and ss_err_pct > 2.0 and step_response.get("settled"):
            notes.append(
                f"Non-zero steady-state tracking error ({ss_err_pct:.2f}%) — check integral action (Ki), "
                "deadband, or fixed-point quantization."
            )
    elif spectral.get("oscillation_sustained"):
        f_hz = spectral.get("dominant_freq_hz")
        if f_hz is not None and f_hz > 0.0:
            notes.append(f"Periodic/oscillatory waveform dominated by {f_hz:.4f} Hz (period {1.0 / f_hz:.4f} s).")
        else:
            notes.append(
                f"Periodic/oscillatory waveform (period ~{spectral['dominant_period_samples']} samples)."
            )

    return notes


# =========================================================================
# PUBLIC WAVEFORM ANALYSIS ENTRY POINTS
# =========================================================================

def analyze_waveform_series(
    values: Sequence[NumberOrNone],
    sample_rate_hz: Optional[float] = None,
    timestamps_s: Optional[Sequence[float]] = None,
    setpoint: Optional[Union[int, float, Sequence[NumberOrNone]]] = None,
    expected_spec: Optional[Dict[str, Any]] = None,
    channel_name: str = "signal",
    capture_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Runs full deterministic post-processing on a single waveform channel.
    """
    stats, finite_only = _compute_full_stats(values)
    if len(finite_only) < 2:
        return {
            "ok": False,
            "capture_id": capture_id,
            "channel": channel_name,
            "sample_rate_hz": _json_float(sample_rate_hz),
            "stats": stats,
            "signal_health": None,
            "step_response": None,
            "spectral": None,
            "spec_verdict": None,
            "diagnostics": [],
            "error": f"Channel '{channel_name}' contains fewer than 2 valid numeric samples.",
        }

    interp_series, rel_t, eff_fs, jitter_pct = _build_interpolated_series(
        values, sample_rate_hz=sample_rate_hz, timestamps_s=timestamps_s
    )

    valid_range = None
    settling_band_pct = 2.0
    if isinstance(expected_spec, dict):
        vr = expected_spec.get("valid_range")
        if isinstance(vr, (list, tuple)) and len(vr) == 2 and _is_finite(vr[0]) and _is_finite(vr[1]):
            valid_range = (float(vr[0]), float(vr[1]))
        if _is_finite(expected_spec.get("settling_band_pct")):
            settling_band_pct = max(0.1, float(expected_spec["settling_band_pct"]))

    signal_health = _compute_signal_health(
        interp_series, valid_range=valid_range, dt_jitter_pct=jitter_pct
    )

    sp_val, ref_step_idx = _resolve_setpoint_input(setpoint, len(interp_series))
    step_response, step_ctx = _compute_step_response(
        interp_series,
        rel_t=rel_t,
        eff_fs=eff_fs,
        setpoint_val=sp_val,
        ref_step_idx=ref_step_idx,
        settling_band_pct=settling_band_pct,
    )

    spectral = _compute_spectral_metrics(
        interp_series, eff_fs=eff_fs, step_ctx=step_ctx
    )

    # Refine step damping regime using spectral envelope results
    if step_response.get("detected_step"):
        if spectral.get("oscillation_growing"):
            step_response["damping_regime"] = "unstable_divergent"
        elif spectral.get("oscillation_sustained") and not step_response.get("settled"):
            step_response["damping_regime"] = "undamped_oscillatory"

    spec_verdict = _evaluate_expected_spec(
        expected_spec=expected_spec,
        stats=stats,
        signal_health=signal_health,
        step_response=step_response,
        spectral=spectral,
        has_sample_rate=bool(eff_fs and eff_fs > 0.0),
    )

    diagnostics = _synthesize_diagnostics(
        stats=stats,
        signal_health=signal_health,
        step_response=step_response,
        spectral=spectral,
    )

    return {
        "ok": True,
        "capture_id": capture_id,
        "channel": channel_name,
        "sample_rate_hz": _json_float(eff_fs, 4),
        "stats": stats,
        "signal_health": signal_health,
        "step_response": step_response,
        "spectral": spectral,
        "spec_verdict": spec_verdict,
        "diagnostics": diagnostics,
        "error": None,
    }


def analyze_capture(
    capture: Dict[str, Any],
    signal_channel: Optional[str] = None,
    sample_rate_hz: Optional[float] = None,
    setpoint: Optional[Union[int, float, str]] = None,
    expected_spec: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    MCP Tool #9 adapter: resolves channel & reference setpoint channel from a stored
    capture object (`{"capture_id", "channels": {name: [...]}, "sample_rate_hz", "timestamps_s"}`)
    and delegates to `analyze_waveform_series`.
    """
    if not capture or not isinstance(capture, dict):
        return {
            "ok": False,
            "capture_id": None,
            "channel": signal_channel,
            "stats": None,
            "signal_health": None,
            "step_response": None,
            "spectral": None,
            "spec_verdict": None,
            "diagnostics": [],
            "error": "Capture record is missing or invalid.",
        }

    cap_id = capture.get("capture_id")
    ch_map: Dict[str, Sequence[NumberOrNone]] = capture.get("data") or capture.get("channels_data") or {}
    if not ch_map and isinstance(capture.get("channels"), dict):
        ch_map = capture["channels"]

    if not ch_map:
        return {
            "ok": False,
            "capture_id": cap_id,
            "channel": signal_channel,
            "stats": None,
            "signal_health": None,
            "step_response": None,
            "spectral": None,
            "spec_verdict": None,
            "diagnostics": [],
            "error": f"Capture '{cap_id}' contains no channel sample arrays.",
        }

    avail_channels = list(ch_map.keys())
    chosen_ch = signal_channel or avail_channels[0]
    if chosen_ch not in ch_map:
        return {
            "ok": False,
            "capture_id": cap_id,
            "channel": chosen_ch,
            "stats": None,
            "signal_health": None,
            "step_response": None,
            "spectral": None,
            "spec_verdict": None,
            "diagnostics": [],
            "error": f"Channel '{chosen_ch}' not found in capture '{cap_id}'. Available: {avail_channels}",
        }

    # Resolve setpoint: numeric float/int, numeric string, or reference channel name in same capture
    resolved_sp: Optional[Union[float, Sequence[NumberOrNone]]] = None
    if setpoint is not None:
        if isinstance(setpoint, str):
            sp_str = setpoint.strip()
            if sp_str in ch_map:
                resolved_sp = ch_map[sp_str]
            else:
                try:
                    resolved_sp = float(sp_str)
                except ValueError:
                    return {
                        "ok": False,
                        "capture_id": cap_id,
                        "channel": chosen_ch,
                        "stats": None,
                        "signal_health": None,
                        "step_response": None,
                        "spectral": None,
                        "spec_verdict": None,
                        "diagnostics": [],
                        "error": (
                            f"Setpoint '{setpoint}' is neither a numeric value nor a channel in '{cap_id}' "
                            f"(available channels: {avail_channels})."
                        ),
                    }
        elif _is_finite(setpoint):
            resolved_sp = float(setpoint)

    eff_rate = (
        float(sample_rate_hz)
        if (_is_finite(sample_rate_hz) and float(sample_rate_hz) > 0.0)
        else capture.get("sample_rate_hz") or capture.get("effective_sample_rate_hz")
    )
    timestamps_s = capture.get("timestamps_s")

    return analyze_waveform_series(
        values=ch_map[chosen_ch],
        sample_rate_hz=eff_rate,
        timestamps_s=timestamps_s,
        setpoint=resolved_sp,
        expected_spec=expected_spec,
        channel_name=chosen_ch,
        capture_id=cap_id,
    )
