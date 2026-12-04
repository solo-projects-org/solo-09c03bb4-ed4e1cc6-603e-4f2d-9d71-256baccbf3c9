"""请求/响应 Pydantic 模型与输入校验。"""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator

MOD_MIN = 0
MOD_MAX = 359


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")


class ReadingIn(StrictModel):
    """中间读数：整数秒时刻 + 0~359° 模角。"""

    t: int
    mod_angle: int = Field(ge=MOD_MIN, le=MOD_MAX)

    @field_validator("t")
    @classmethod
    def t_is_real_int(cls, v: int) -> int:
        if isinstance(v, bool):  # strict 模式已拦截，双保险
            raise ValueError("时刻必须是整数秒，不能为布尔值")
        return v


class SegmentIn(StrictModel):
    segment_id: str = Field(min_length=1, max_length=128)
    t_start: int
    t_end: int
    angle_start: int
    angle_end: int
    speed_limit: int = Field(ge=1)
    readings: list[ReadingIn] = Field(default_factory=list)

    @field_validator("segment_id")
    @classmethod
    def id_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("segment_id 不能为空串")
        return v

    @field_validator("t_end")
    @classmethod
    def ordered_window(cls, v: int, info) -> int:
        start = info.data.get("t_start")
        if start is not None and v <= start:
            raise ValueError("t_end 必须严格大于 t_start")
        return v

    @field_validator("readings")
    @classmethod
    def readings_inside_and_unique(cls, v: list[ReadingIn],
                                   info) -> list[ReadingIn]:
        # 端点范围校验依赖 t_start/t_end，字段顺序由声明顺序保证已先通过校验。
        start = info.data.get("t_start")
        end = info.data.get("t_end")
        if start is None or end is None:
            return v
        seen: dict[int, int] = {}
        for item in v:
            if not (start < item.t < end):
                raise ValueError(
                    f"中间时刻 {item.t} 必须严格位于 ({start}, {end}) 之间")
            if item.t in seen:
                raise ValueError(
                    f"同一时刻 {item.t} 在请求中重复出现，批内同刻异值/重复退回")
            seen[item.t] = item.mod_angle
        return v


class BatchIn(StrictModel):
    """成批补报/更正中间读数。"""

    readings: list[ReadingIn] = Field(min_length=1)

    @field_validator("readings")
    @classmethod
    def unique_timestamps(cls, v: list[ReadingIn]) -> list[ReadingIn]:
        seen: dict[int, int] = {}
        for item in v:
            if item.t in seen and seen[item.t] != item.mod_angle:
                raise ValueError(
                    f"批内同一时刻 {item.t} 出现不同角度，整批退回")
            if item.t in seen:
                raise ValueError(
                    f"批内同一时刻 {item.t} 重复出现，整批退回")
            seen[item.t] = item.mod_angle
        return v
