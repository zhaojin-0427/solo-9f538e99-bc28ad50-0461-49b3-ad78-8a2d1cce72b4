"""薄片坐标 / 像素坐标 / 转正角度的几何换算。

薄片坐标系：X 向右、Y 向下，单位 μm，与讲义圈注、图片元数据共用。
每张 PNG 登记：
  x0, y0   原图（转正前、文件像素）左上角在薄片上的 μm 坐标
  scale    每像素微米数 μm/px
  rotation 顺时针转正角度，只允许 0/90/180/270

转正 = 把原图顺时针转 rotation 度。转正后图片的像素 (u, v) 对应的薄片坐标：
  X = x0' + u * scale
  Y = y0' + v * scale
其中 (x0', y0') 是转正后图片左上角的薄片坐标，由 rotate_corner 推导。
"""
from __future__ import annotations

import math
from dataclasses import dataclass

VALID_ROTATIONS = (0, 90, 180, 270)


class GeometryError(ValueError):
    """几何参数非法（角度非 90 倍数、scale 非正等）。"""


def validate_rotation(rotation: int) -> int:
    if rotation not in VALID_ROTATIONS:
        raise GeometryError(f"rotation 必须是 90 度的倍数，收到 {rotation}")
    return rotation


def validate_scale(scale: float) -> float:
    if not (isinstance(scale, (int, float)) and math.isfinite(scale)) or scale <= 0:
        raise GeometryError(f"scale 必须为正数，收到 {scale!r}")
    return float(scale)


@dataclass(frozen=True)
class Rect:
    """薄片坐标下的轴对齐矩形，μm。"""

    x_min: float
    y_min: float
    x_max: float
    y_max: float

    def __post_init__(self) -> None:
        if self.x_max < self.x_min or self.y_max < self.y_min:
            raise GeometryError(f"矩形范围非法: {self}")

    def contains(self, other: "Rect") -> bool:
        return (
            other.x_min >= self.x_min
            and other.y_min >= self.y_min
            and other.x_max <= self.x_max
            and other.y_max <= self.y_max
        )


@dataclass(frozen=True)
class ImageFootprint:
    """一张图转正后覆盖的薄片矩形。"""

    x0: float          # 原图左上角薄片坐标 μm
    y0: float
    scale: float       # μm/px
    rotation: int      # 顺时针转正角度
    width_px: int      # 原图宽（px，转正前）
    height_px: int     # 原图高

    @property
    def up_width(self) -> int:
        """转正后图片宽（px）。"""
        return self.height_px if self.rotation in (90, 270) else self.width_px

    @property
    def up_height(self) -> int:
        """转正后图片高（px）。"""
        return self.width_px if self.rotation in (90, 270) else self.height_px

    @property
    def rect(self) -> Rect:
        """转正后图片覆盖的薄片矩形。"""
        x0_up, y0_up = rotate_corner(
            self.x0, self.y0, self.rotation,
            self.width_px, self.height_px, self.scale,
        )
        return Rect(
            x0_up,
            y0_up,
            x0_up + self.up_width * self.scale,
            y0_up + self.up_height * self.scale,
        )

    def covers(self, target: Rect) -> bool:
        return self.rect.contains(target)

    def crop_pixel_window(self, target: Rect) -> tuple[int, int, int, int]:
        """目标矩形在转正后图片上的裁剪窗口 (left, top, right, bottom)，px。

        边界一律向外取整：left/top 向下取整，right/bottom 向上取整，
        保证整块圈注都在裁图内，并夹到图片像素范围内。
        """
        x0_up, y0_up = rotate_corner(
            self.x0, self.y0, self.rotation,
            self.width_px, self.height_px, self.scale,
        )
        left = math.floor((target.x_min - x0_up) / self.scale + 1e-12)
        top = math.floor((target.y_min - y0_up) / self.scale + 1e-12)
        right = math.ceil((target.x_max - x0_up) / self.scale - 1e-12)
        bottom = math.ceil((target.y_max - y0_up) / self.scale - 1e-12)
        left = max(0, min(left, self.up_width))
        right = max(0, min(right, self.up_width))
        top = max(0, min(top, self.up_height))
        bottom = max(0, min(bottom, self.up_height))
        if right <= left or bottom <= top:
            raise GeometryError("裁剪窗口为空")
        return left, top, right, bottom


def rotate_corner(
    x0: float, y0: float, rotation: int,
    width_px: int, height_px: int, scale: float,
) -> tuple[float, float]:
    """原图左上角 (x0, y0) 在顺时针转正 rotation 后，新图左上角的薄片坐标。"""
    validate_rotation(rotation)
    w = width_px * scale
    h = height_px * scale
    if rotation == 0:
        return x0, y0
    if rotation == 90:
        # 原图左下角成为新图左上角
        return x0, y0 - w
    if rotation == 180:
        # 原图右下角成为新图左上角
        return x0 - w, y0 - h
    # 270
    # 原图右上角成为新图左上角
    return x0 + h, y0


def choose_best_image(
    images: list[ImageFootprint], target: Rect,
) -> ImageFootprint | None:
    """从候选图中选能盖全 target 且 scale 最小（分辨率最高）的一张。"""
    candidates = [img for img in images if img.covers(target)]
    if not candidates:
        return None
    # min 为稳定取最小值：scale 相同时保留候选列表中的第一张
    return min(candidates, key=lambda img: img.scale)


def uncovered_annotations(
    images: list[ImageFootprint], rects: list[tuple[str, Rect]],
) -> list[str]:
    """返回无法被任何单张图盖全的圈注号列表（保持入参顺序、去重）。"""
    bad: list[str] = []
    for anno_no, rect in rects:
        if not any(img.covers(rect) for img in images):
            if anno_no not in bad:
                bad.append(anno_no)
    return bad
