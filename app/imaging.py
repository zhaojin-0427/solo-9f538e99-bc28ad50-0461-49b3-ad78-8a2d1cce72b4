"""PNG 转正与裁图（Pillow）。

转正角度语义与 app/geometry.py 保持一致：rotation 为顺时针 90/180/270。
PIL 的 transpose 常量按逆时针定义，故顺时针 90 对应 ROTATE_270。
"""
from __future__ import annotations

import io

from PIL import Image

from .geometry import VALID_ROTATIONS

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

_CW_TO_PIL = {
    0: None,
    90: Image.Transpose.ROTATE_270,   # 顺时针 90 = 逆时针 270
    180: Image.Transpose.ROTATE_180,
    270: Image.Transpose.ROTATE_90,   # 顺时针 270 = 逆时针 90
}


def inspect_png(png_bytes: bytes) -> tuple[int, int]:
    """校验是否为合法 PNG，返回 (width, height)。"""
    if not png_bytes.startswith(_PNG_MAGIC):
        raise ValueError("上传文件不是 PNG（魔数不匹配）")
    try:
        with Image.open(io.BytesIO(png_bytes)) as im:
            im.verify()
        with Image.open(io.BytesIO(png_bytes)) as im:
            return im.width, im.height
    except Exception as exc:  # PIL 的各类解码错误统一转成 ValueError
        raise ValueError(f"PNG 无法解析: {exc}") from exc


def upright_image(png_bytes: bytes, rotation: int) -> Image.Image:
    """读入 PNG 并顺时针转正，返回转正后的 PIL 图像。"""
    if rotation not in VALID_ROTATIONS:
        raise ValueError(f"rotation 必须是 90 度的倍数，收到 {rotation}")
    im = Image.open(io.BytesIO(png_bytes))
    im.load()
    transpose = _CW_TO_PIL[rotation]
    if transpose is not None:
        im = im.transpose(transpose)
    return im


def crop_png(
    png_bytes: bytes, rotation: int, window: tuple[int, int, int, int],
) -> bytes:
    """转正后按 (left, top, right, bottom) 裁剪，返回 PNG 字节。"""
    im = upright_image(png_bytes, rotation)
    cropped = im.crop(window)
    buf = io.BytesIO()
    cropped.save(buf, format="PNG")
    return buf.getvalue()
