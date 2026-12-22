"""Single-speed, two-plane influence coefficient calibration and correction."""

import math
from typing import Mapping

import numpy as np

from models.dual_plane_balance import (
    DEFAULT_PRODUCTION_SPEED_TOLERANCE, DEFAULT_TRIAL_SPEED_TOLERANCE,
    DualPlaneCorrection, InfluenceCalibration, PlaneCorrection, SynchronousResponse,
    validate_speed_tolerance,
)
from models.piezo_balance import Piezo1XResult, PiezoSettings, SIDES
from models.sensors import SensorProfile


SCHEMA_VERSION = 3
METHOD = "dual_plane_influence_coefficients"
REQUIRED_STAGES = ("baseline", "left_trial", "right_trial")
MAX_CONDITION = 50.0
MIN_POSITIONABLE_MASS_MG = 0.0005
ADVISORY_TRIAL_CHANGE = 0.30


class WeakSynchronousResponse(ValueError):
    """Valid FIO3 reference, but a channel's response is below the signal gate."""


def capture_setup(
    device: dict, sensors: Mapping[str, SensorProfile], settings: PiezoSettings,
    serial: str, scan_rate: float,
) -> dict:
    if any(not sensors[side].enabled or sensors[side].uses_ni for side in SIDES):
        raise ValueError("双面校正要求左右振动（压电或外置 IEPE）与 FIO3 同时接入同一台 LabJack T7")
    if settings.analysis_mode != "search" or settings.ppr != 1:
        raise ValueError("请选择候选 1X 模式，并确认光电每转一次（PPR=1）")
    if str(device.get("optical_edge", "falling")).lower() != "falling":
        raise ValueError("标定及双面校正使用同一个 FIO3 光电下降沿")
    if not serial or not math.isfinite(scan_rate) or scan_rate <= 0:
        raise ValueError("无法确认当前采集卡及实际采样率")
    return {
        "serial": serial,
        "scan_rate": float(scan_rate),
        "channels": {
            key: device["channels"].get(key, default) for key, default in (
                ("piezo_left", "AIN0"), ("piezo_right", "AIN3"), ("piezo_reference", "DIO3"),
                ("motor_hall", "FIO3"),
            )
        },
        "ain_range": device.get("ain_range", 10.0),
        "resolution_index": device.get("resolution_index", 0),
        "optical_edge": "falling",
        "ppr": settings.ppr,
        # Retained for v3 setup compatibility; the synchronized optical
        # stream itself is never divided by the legacy EF correction.
        "optical_divisor": device.get("optical_frequency_divisor", 1.0),
        "channel_delay_us": settings.interchannel_delay_us,
        "reference_delay_us": settings.reference_channel_delay_us,
        # Display units/offsets do not change the underlying phasors.
        "sensors": {
            side: {
                "model": sensors[side].model,
                "polarity": sensors[side].polarity,
                # Keep the old piezo signature byte-for-byte compatible.
                **({
                    "input_source": sensors[side].input_source,
                    "sensitivity_mv_per_g": sensors[side].sensitivity_mv_per_g,
                } if sensors[side].uses_external_iepe else {}),
            }
            for side in SIDES
        },
    }


def synchronous_response(
    result: Piezo1XResult, settings: PiezoSettings, *, for_trial: bool = False, for_display: bool = False,
) -> SynchronousResponse:
    """Allow a weak display reading, but never relax the FIO3 reference checks."""
    if (
        not math.isfinite(result.synchronous_reference_hz)
        or result.synchronous_reference_hz <= 0
        or result.reference_edge_count < 3
    ):
        raise ValueError("当前窗缺少有效 FIO3 同步边沿：%s" % result.status)
    for label, variation, limit in (
        ("窗内转频", result.rpm_variation, settings.rpm_variation_limit),
        ("FIO3 同步周期", result.synchronous_period_variation,
         settings.synchronous_period_variation_limit),
    ):
        if not 0.0 <= variation <= limit:
            raise ValueError("%s波动 %.2f%%，上限 %.2f%%" % (label, variation * 100, limit * 100))
    if not 0 <= result.reference_held_fraction <= settings.max_reference_held_fraction:
        raise ValueError("FIO3 异常读数占比过高：%s" % result.status)
    if not (result.synchronous_fit_valid or result.shaft_angle_synchronous):
        raise ValueError("当前窗未通过 FIO3 同步质量检查：%s" % result.status)

    values, noises, weak_sides, weak_details = [], [], [], []
    minimum_snr = max(3.0, settings.minimum_snr) if for_trial else settings.effective_correction_minimum_snr
    for side, name in (("left", "左"), ("right", "右")):
        channel = getattr(result, side)
        if channel.shaft_vector_v is None:
            raise ValueError("%s路缺少同步 1X 矢量：%s" % (name, result.status))
        value = complex(*channel.shaft_vector_v)
        noise = channel.noise_floor_v
        if noise is None:
            noise = (
                channel.amplitude_v / channel.snr
                if math.isfinite(channel.snr) and channel.snr > 0 else float("nan")
            )
        if not math.isfinite(abs(value)) or not math.isfinite(noise) or noise <= 0:
            raise ValueError("%s路同步 1X 矢量或噪声估计无效" % name)
        snr = abs(value) / noise
        if not channel.valid or snr < minimum_snr:
            weak_sides.append(side)
            weak_details.append("%s路 1X 信噪比不足（实测/门限：频谱 %.2f/%.2f，同步 %.2f/%.2f）" % (
                name, channel.snr, settings.minimum_snr, snr, minimum_snr,
            ))
        values.append(value)
        noises.append(noise)
    weak_reason = "；".join(weak_details)
    if not for_trial:
        if weak_reason and not for_display:
            raise WeakSynchronousResponse(weak_reason)
        if not weak_reason and (result.preview_only or not result.shaft_angle_synchronous):
            raise ValueError("未建立双路同步 1X：%s" % result.status)
    return SynchronousResponse(
        result.synchronous_reference_hz * 60.0, tuple(values), tuple(noises), tuple(weak_sides), weak_reason,
    )


def _positive(value: float) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError("试重质量、半径、转速及噪声必须是正的有限数")
    return number


def speed_in_range(measured: float, reference: float, tolerance: float) -> bool:
    return abs(measured / reference - 1.0) <= tolerance + 1e-12


def speed_range_message(measured: float, reference: float, tolerance: float, label: str) -> str:
    return "当前 %.0f RPM 不在%s转速 %.0f RPM ±%g%% 内（偏差 %+.1f%%；允许 %.0f–%.0f RPM）" % (
        measured, label, reference, 100 * tolerance, 100 * (measured / reference - 1.0),
        reference * (1 - tolerance), reference * (1 + tolerance),
    )


def build_calibration(
    records: Mapping[str, dict], radius_mm: tuple[float, float], rotation: str,
    *, trial_speed_tolerance: float = DEFAULT_TRIAL_SPEED_TOLERANCE,
    speed_normalized: bool = False,
) -> InfluenceCalibration:
    validate_speed_tolerance(trial_speed_tolerance)
    if type(speed_normalized) is not bool:
        raise ValueError("转速平方补偿标志无效")
    if rotation not in ("cw", "ccw"):
        raise ValueError("请选择从 A 端朝 B 端看的实际转向")
    if len(radius_mm) != 2:
        raise ValueError("需要左右两个校正半径")
    if any(stage not in records for stage in REQUIRED_STAGES):
        raise ValueError("请先录齐无试重基线、左面试重、右面试重")
    runs = [records[stage] for stage in REQUIRED_STAGES]
    run_ids = [run.get("run_id") for run in runs]
    if not all(isinstance(key, str) and key for key in run_ids) or len(set(run_ids)) != 3:
        raise ValueError("三个工况必须来自三次独立、有效的采集")
    setup = runs[0].get("setup")
    if not isinstance(setup, dict) or not setup or any(run.get("setup") != setup for run in runs):
        raise ValueError("三次试重的采样、传感器或光电参数不同，请重新标定")
    speed = _positive(runs[0]["rpm"])
    responses = []
    noises = []
    for run in runs:
        trial_rpm = _positive(run["rpm"])
        if not speed_in_range(trial_rpm, speed, trial_speed_tolerance):
            raise ValueError(speed_range_message(trial_rpm, speed, trial_speed_tolerance, "试重基线"))
        response = np.asarray(run["synchronous_vector_v"], dtype=float)
        noise = np.asarray(run["noise_v"], dtype=float)
        if (
            response.shape != (2, 2) or not np.isfinite(response).all()
            or noise.shape != (2,) or not np.isfinite(noise).all() or np.any(noise <= 0)
        ):
            raise ValueError("试重记录中的同步矢量或噪声无效")
        scale = (speed / trial_rpm) ** 2 if speed_normalized else 1.0
        responses.append((response[:, 0] + 1j * response[:, 1]) * scale)
        noises.append(noise * scale)

    columns, trials, radii = [], [], []
    trial_warnings = []
    for index, name in enumerate(("左", "右")):
        trial = runs[index + 1]
        trial_radius = _positive(trial["trial_radius_mm"])
        trial_gmm = _positive(_positive(trial["trial_mass_g"]) * trial_radius)
        increment = responses[index + 1] - responses[0]
        noise = np.hypot(noises[0], noises[index + 1])
        amplitude = np.abs(increment)
        if not np.any(amplitude > 3.0 * noise):
            raise ValueError("%s面试重引起的变化未明显超过噪声，请检查试重、装夹和有效信号" % name)
        baseline_amplitude = abs(responses[0][index])
        if baseline_amplitude > 1e-9 and amplitude[index] < ADVISORY_TRIAL_CHANGE * baseline_amplitude:
            trial_warnings.append(
                "%s面试重：同侧矢量变化仅为基线的 %.1f%%（建议 ≥%.0f%%）。" % (
                    name, 100 * amplitude[index] / baseline_amplitude, 100 * ADVISORY_TRIAL_CHANGE,
                )
            )
        other = 1 - index
        if amplitude[other] <= 3.0 * noise[other]:
            trial_warnings.append(
                "%s面试重：异侧响应变化仅为合成噪声的 %.1f 倍，交叉项需复核。" % (
                    name, amplitude[other] / noise[other],
                )
            )
        columns.append(increment / trial_gmm)
        trials.append(trial_gmm)
        radii.append(trial_radius if radius_mm[index] == 0 else _positive(radius_mm[index]))
    matrix = np.column_stack(columns)
    if not np.isfinite(matrix).all():
        raise ValueError("影响系数不是有限值")
    try:
        condition = float(np.linalg.cond(matrix))
    except np.linalg.LinAlgError as exc:
        raise ValueError("无法检查双面影响系数") from exc
    if not math.isfinite(condition) or condition > MAX_CONDITION:
        raise ValueError("左右试重响应难以区分（条件数 %.2g），不能可靠解算" % condition)
    return InfluenceCalibration(
        tuple(tuple(complex(value) for value in row) for row in matrix),
        speed, tuple(trials), tuple(radii), rotation, condition, setup, trial_speed_tolerance,
        speed_normalized=speed_normalized, trial_warnings=tuple(trial_warnings),
    )


def calibration_metadata(calibration: InfluenceCalibration) -> dict:
    return {
        "coefficients_v_per_gmm": [
            [[value.real, value.imag] for value in row] for row in calibration.coefficients
        ],
        "reference_rpm": calibration.reference_rpm,
        "trial_unbalance_gmm": list(calibration.trial_gmm),
        "correction_radius_mm": list(calibration.radius_mm),
        "rotation_from_a": calibration.rotation,
        "condition_number": calibration.condition_number,
        "trial_speed_tolerance": calibration.trial_speed_tolerance,
        "speed_normalized": calibration.speed_normalized,
        "trial_warnings": list(calibration.trial_warnings),
    }


def load_calibration(payload: dict) -> InfluenceCalibration:
    if (
        payload.get("schema_version") != SCHEMA_VERSION or payload.get("method") != METHOD
        or payload.get("state") != "calibrated"
    ):
        raise ValueError("旧版试重档案没有完整同步矢量和工况，请重新试重标定")
    try:
        metadata = payload["calibration"]
        calibration = build_calibration(
            payload["records"], tuple(metadata["correction_radius_mm"]), metadata["rotation_from_a"],
            trial_speed_tolerance=metadata.get("trial_speed_tolerance", DEFAULT_TRIAL_SPEED_TOLERANCE),
            speed_normalized=metadata.get("speed_normalized", False),
        )
        saved = np.asarray(metadata["coefficients_v_per_gmm"], dtype=float)
        calculated = np.asarray(calibration_metadata(calibration)["coefficients_v_per_gmm"])
        if saved.shape != (2, 2, 2) or not np.allclose(saved, calculated, atol=0, rtol=1e-10):
            raise ValueError("保存的系数与试重矢量不一致")
        return calibration
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError("型号标定档案不可用：%s" % exc) from exc


def solve_correction(
    calibration: InfluenceCalibration, reading: SynchronousResponse, setup: dict,
    *, speed_tolerance: float = DEFAULT_PRODUCTION_SPEED_TOLERANCE, for_display: bool = False,
) -> DualPlaneCorrection:
    """Allow out-of-band estimates on screen, without issuing positioning angles."""
    validate_speed_tolerance(speed_tolerance)
    if calibration.setup != setup:
        raise ValueError("当前采集卡、传感器或光电参数与标定不一致")
    measured_rpm = _positive(reading.rpm)
    speed_reason = ""
    if not speed_in_range(measured_rpm, calibration.reference_rpm, speed_tolerance):
        speed_reason = speed_range_message(measured_rpm, calibration.reference_rpm, speed_tolerance, "标定")
        if not for_display:
            raise ValueError(speed_reason)
    weak_reason = (reading.weak_reason or "当前窗信噪比不足") if reading.weak_sides else ""
    if weak_reason and not for_display:
        raise WeakSynchronousResponse(weak_reason)
    preview_only = bool(weak_reason or speed_reason)
    # Use the current rotor's complete 1X response. The calibration rotor's
    # baseline is only subtracted when building each influence column.
    ratio = calibration.reference_rpm / measured_rpm if calibration.speed_normalized else 1.0
    scale = ratio * ratio
    if not math.isfinite(scale) or scale <= 0:
        raise ValueError("转速平方折算超出数值范围")
    try:
        correction = np.linalg.solve(calibration.coefficients, -np.asarray(reading.voltage) * scale)
    except np.linalg.LinAlgError as exc:
        raise ValueError("影响系数矩阵不可解") from exc
    planes = []
    for index, vector in enumerate(correction):
        magnitude = abs(vector)
        mass_mg = magnitude / calibration.radius_mm[index] * 1000.0
        if not math.isfinite(mass_mg):
            raise ValueError("解算的质量不是有限值")
        estimate = math.degrees(math.atan2(vector.imag, vector.real)) % 360.0 if magnitude > 0 else None
        angle = estimate if not preview_only and mass_mg >= MIN_POSITIONABLE_MASS_MG else None
        planes.append(PlaneCorrection(
            float(magnitude), float(mass_mg), angle, float(magnitude / calibration.trial_gmm[index]),
            display_angle_along_rotation=estimate,
        ))
    return DualPlaneCorrection(measured_rpm, *planes, weak_reason=weak_reason, speed_reason=speed_reason)


def correction_angle(
    plane: PlaneCorrection, rotation: str, readout_direction: str, remove: bool,
    *, for_display: bool = False,
):
    """Display the same physical location using the selected angular convention."""
    angle = plane.addition_angle_along_rotation
    if for_display and plane.display_angle_along_rotation is not None:
        angle = plane.display_angle_along_rotation
    if angle is None:
        return None
    if remove:
        angle += 180.0
    return (angle if rotation == readout_direction else -angle) % 360.0
