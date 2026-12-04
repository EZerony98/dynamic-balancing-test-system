"""Local, atomic handoff of the latest completed measurement to indexing."""

from dataclasses import asdict
import json
from math import isfinite
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from services.rotor_indexing import RemovalJob, RemovalPlane


class RemovalResultStore:
    def __init__(self, path: Path):
        self.path = path

    def save(self, job: RemovalJob) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent,
                prefix=self.path.name + ".", delete=False,
            ) as handle:
                temporary = Path(handle.name)
                json.dump({"version": 1, **asdict(job)}, handle, ensure_ascii=False, allow_nan=False)
                handle.write("\n")
            os.replace(temporary, self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def load(self) -> RemovalJob:
        def number(value):
            if type(value) not in (int, float) or not isfinite(value):
                raise ValueError("字段不是有限数字")
            return float(value)

        def plane(values):
            mass = number(values["mass_mg"])
            angle = None if values["angle_cw"] is None else number(values["angle_cw"])
            multiple = values.get("extrapolation_multiple")
            if multiple is not None:
                multiple = number(multiple)
            if mass < 0 or (angle is not None and not (mass > 0 and 0 <= angle < 360)):
                raise ValueError("校正面质量或角度无效")
            if multiple is not None and multiple <= 0:
                raise ValueError("试重外推倍数无效")
            return RemovalPlane(mass, angle, multiple)

        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if type(data["version"]) is not int or data["version"] != 1:
                raise ValueError("记录格式不支持")
            sn, model, rpm, rotation = data["sn"], data["model"], number(data["rpm"]), data["rotation"]
            if not all(isinstance(s, str) and s.strip() for s in (sn, model)):
                raise ValueError("缺少产品 SN 或型号")
            if rpm <= 0 or rotation not in ("cw", "ccw"):
                raise ValueError("测量转速或转向无效")
            return RemovalJob(sn, model, rpm, rotation, plane(data["left"]), plane(data["right"]))
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError("已保存的去重结果无效：%s" % exc) from exc
