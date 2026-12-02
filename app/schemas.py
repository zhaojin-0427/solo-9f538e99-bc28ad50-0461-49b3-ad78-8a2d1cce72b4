"""Pydantic 请求 / 响应模型。坐标单位均为 μm。"""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator, model_validator


class SectionCreate(BaseModel):
    section_id: str | None = Field(default=None, description="留空则自动生成")


class RectIn(BaseModel):
    annotation_no: str = Field(..., min_length=1, description="讲义圈注号，薄片内唯一")
    x_min: float
    y_min: float
    x_max: float
    y_max: float

    @field_validator("annotation_no")
    @classmethod
    def _strip_no(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("annotation_no 不能为空")
        return v

    @model_validator(mode="after")
    def _check_order(self) -> "RectIn":
        if self.x_max < self.x_min or self.y_max < self.y_min:
            raise ValueError("矩形要求 x_max >= x_min 且 y_max >= y_min")
        return self


class RectOut(BaseModel):
    x_min: float
    y_min: float
    x_max: float
    y_max: float


class AnnotationOut(BaseModel):
    section_id: str
    annotation_no: str
    rect: RectOut
    active_group_id: str
    covered_by_image_id: str | None


class GroupOut(BaseModel):
    group_id: str
    section_id: str
    status: str


class ImageOut(BaseModel):
    image_id: str
    group_id: str
    filename: str
    x0: float | None = None
    y0: float | None = None
    scale: float | None = None
    rotation: int | None = None
    width_px: int | None = None
    height_px: int | None = None
    footprint: RectOut | None = None
