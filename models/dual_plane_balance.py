"""Model-specific calibration and per-rotor correction values."""

from dataclasses import dataclass
from typing import Optional


DEFAULT_PRODUCTION_SPEED_TOLERANCE = 0.05
DEFAULT_TRIAL_SPEED_TOLERANCE = 0.02
MIN_SPEED_TOLERANCE = 0.005
MAX_SPEED_TOLERANCE = 0.20
TRIAL_EXTRAPOLATION_MULTIPLE = 3.0


def validate_speed_tolerance(tolerance: float) -> None:
    if type(tolerance) not in (int, float) or not (
        MIN_SPEED_TOLERANCE <= tolerance <= MAX_SPEED_TOLERANCE
    ):
        raise ValueError("转速容差须在 %.1f%% 至 %.0f%% 之间" % (
            MIN_SPEED_TOLERANCE * 100, MAX_SPEED_TOLERANCE * 100,
        ))


@dataclass(frozen=True)
class BalanceLimits:
    production_speed_tolerance: float = DEFAULT_PRODUCTION_SPEED_TOLERANCE
    trial_speed_tolerance: float = DEFAULT_TRIAL_SPEED_TOLERANCE

    @classmethod
    def from_dict(cls, values: dict) -> "BalanceLimits":
        limits = cls(**{key: values[key] for key in cls.__dataclass_fields__ if key in values})
        limits.validate()
        return limits

    def validate(self) -> None:
        validate_speed_tolerance(self.production_speed_tolerance)
        validate_speed_tolerance(self.trial_speed_tolerance)


@dataclass(frozen=True)
class SynchronousResponse:
    rpm: float
    voltage: tuple[complex, complex]
    noise_v: tuple[float, float]
    weak_sides: tuple[str, ...] = ()
    weak_reason: str = ""


@dataclass(frozen=True)
class InfluenceCalibration:
    # Rows: left/right sensors. Columns: left/right correction planes.
    coefficients: tuple[tuple[complex, complex], tuple[complex, complex]]
    reference_rpm: float
    trial_gmm: tuple[float, float]
    radius_mm: tuple[float, float]
    rotation: str
    condition_number: float
    setup: dict
    trial_speed_tolerance: float = DEFAULT_TRIAL_SPEED_TOLERANCE
    speed_normalized: bool = False
    trial_warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class PlaneCorrection:
    magnitude_gmm: float
    mass_mg: float
    addition_angle_along_rotation: Optional[float]
    trial_multiple: float = 0.0
    # A nonzero vector can have a numerical angle even when it is not
    # usable for positioning. Keep the display angle separate.
    display_angle_along_rotation: Optional[float] = None

    @property
    def outside_trial_range(self) -> bool:
        return self.trial_multiple > TRIAL_EXTRAPOLATION_MULTIPLE * (1.0 + 1e-12)


@dataclass(frozen=True)
class DualPlaneCorrection:
    rpm: float
    left: PlaneCorrection
    right: PlaneCorrection
    weak_reason: str = ""
    speed_reason: str = ""

    @property
    def preview_only(self) -> bool:
        return bool(self.weak_reason or self.speed_reason)

    @property
    def preview_label(self) -> str:
        reasons = []
        if self.speed_reason:
            reasons.append("转速超差")
        if self.weak_reason:
            reasons.append("弱信号")
        return "／".join(reasons) + "估算" if reasons else ""

    @property
    def outside_trial_range(self) -> bool:
        return self.left.outside_trial_range or self.right.outside_trial_range
