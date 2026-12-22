"""Translate a held correction into a low-speed fixture indexing target."""

from dataclasses import dataclass
from math import isfinite
from typing import Optional, Tuple

from models.dual_plane_balance import DualPlaneCorrection
from services.dual_plane_balance import correction_angle


@dataclass(frozen=True)
class RemovalPlane:
    mass_mg: float
    angle_cw: Optional[float]
    extrapolation_multiple: Optional[float] = None


@dataclass(frozen=True)
class RemovalJob:
    sn: str
    model: str
    rpm: float
    rotation: str
    left: RemovalPlane
    right: RemovalPlane


def removal_job(sn: str, model: str, rotation: str, result: DualPlaneCorrection) -> RemovalJob:
    if result.preview_only:
        raise ValueError("%s仅供查看，不能用于去重定位" % result.preview_label)
    sn, model = sn.strip(), model.strip()
    if not sn or not model or not isfinite(result.rpm) or result.rpm <= 0 or rotation not in ("cw", "ccw"):
        raise ValueError("定位需要当前工件 SN、已标定型号及转向")

    def plane_target(plane) -> RemovalPlane:
        angle = correction_angle(plane, rotation, "cw", remove=True)
        if not isfinite(plane.mass_mg) or plane.mass_mg < 0:
            raise ValueError("去重质量无效")
        if angle is not None and not isfinite(angle):
            raise ValueError("去重角无效")
        return RemovalPlane(
            plane.mass_mg, angle if plane.mass_mg > 0 else None,
            plane.trial_multiple if plane.outside_trial_range else None,
        )

    return RemovalJob(sn, model, result.rpm, rotation, plane_target(result.left), plane_target(result.right))


def travel_from_home(angle_cw: float, tool_cw: float, rotation: str) -> float:
    """Both angles are CW from the physical reference mark, viewed from A."""
    if rotation not in ("cw", "ccw") or not all(
        isfinite(angle) and 0 <= angle < 360 for angle in (angle_cw, tool_cw)
    ):
        raise ValueError("先核对去重角、该面的刀位角及标定转向")
    return ((tool_cw - angle_cw) * (1 if rotation == "cw" else -1)) % 360.0


def shortest_travel_from_zero(angle_cw: float, tool_cw: float) -> Tuple[float, str]:
    """Move the marked material point to the tool, from a fresh manual zero."""
    clockwise = travel_from_home(angle_cw, tool_cw, "cw")
    if clockwise <= 180:
        return clockwise, "cw"
    return 360 - clockwise, "ccw"
