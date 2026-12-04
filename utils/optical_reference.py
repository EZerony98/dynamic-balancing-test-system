"""Validation and timing for sampled optical logic states."""

import numpy as np


def invalid_logic_states(values: np.ndarray) -> np.ndarray:
    """Reject acquisition placeholders (including 0xFFFF) before edge detection."""
    return ~np.isfinite(values) | (values < -0.5) | (values > 1.5)


def period_inliers(periods: np.ndarray, tolerance: float) -> np.ndarray:
    valid = np.isfinite(periods) & (periods > 0)
    if valid.any():
        center = np.median(periods[valid])
        valid &= np.abs(periods - center) <= center * tolerance
    return valid


def pulse_rate_hz(periods: np.ndarray, scan_rate: float) -> float:
    """Use accumulated periods, not the median of integer-quantized speeds."""
    return float(len(periods) * scan_rate / periods.sum()) if len(periods) else 0.0
