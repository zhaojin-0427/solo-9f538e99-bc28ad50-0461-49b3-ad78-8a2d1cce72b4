#!/usr/bin/env python3
"""生成 /docs 演示用 PNG（三套图组）。

每张 PNG 的像素颜色由其在原图中的像素坐标确定性生成，
颜色可反解回像素坐标，便于肉眼/程序核对转正与裁图是否正确。

用法:
    python scripts/gen_demo_images.py [输出目录]   # 默认 demo-images/
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from PIL import Image

# ---- 演示场景（薄片坐标 0..1000 μm，X 右、Y 下）----
# A 组（先启用）：
#   wide   覆盖全片 0..1000，scale 5，转正 0
#   detail 覆盖 (200,150)..(600,450)，scale 1，转正 0（高分辨率）
# B 组（复拍，整组替换，应成功；均顺时针转正 90 度）：
#   wide   转正后覆盖全片 (0,0)..(1000,1000)，scale 4
#   detail 转正后覆盖 (100,100)..(700,500)，scale 0.5
# C 组（故意盖不全，启用应失败并报圈注号，原组继续在用）：
#   partial 只覆盖 (0,0)..(500,500)，scale 2
#
# 圈注：
#   M-01 (250,200)..(350,300)  A 组两张都能盖，取 scale 更小的 detail
#   M-02 (700,700)..(850,850)  只有 wide 能盖（C 组盖不全）
#
# 旋转 90 度时转正后左上角会移动（见 app/geometry.py:rotate_corner），
# 故 b_wide / b_detail 的 y0 分别为 1000 / 500。

SPECS = [
    # group, name, x0, y0, scale, rotation, width_px, height_px
    ("A", "a_wide",     0.0,    0.0, 5.0,   0, 200, 200),
    ("A", "a_detail", 200.0,  150.0, 1.0,   0, 400, 300),
    ("B", "b_wide",     0.0, 1000.0, 4.0,  90, 250, 250),
    ("B", "b_detail", 100.0,  500.0, 0.5,  90, 800, 1200),
    ("C", "c_partial",  0.0,    0.0, 2.0,   0, 250, 250),
]

ANNOTATIONS = [
    {"annotation_no": "M-01", "x_min": 250, "y_min": 200, "x_max": 350, "y_max": 300},
    {"annotation_no": "M-02", "x_min": 700, "y_min": 700, "x_max": 850, "y_max": 850},
]


def make_png(width: int, height: int, seed: int) -> bytes:
    """像素颜色 = (x%256, y%256, seed)，可反解像素坐标。"""
    import io

    im = Image.new("RGB", (width, height))
    pixels = im.load()
    for y in range(height):
        for x in range(width):
            pixels[x, y] = (x % 256, y % 256, seed % 256)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def main(out_dir: str = "demo-images") -> None:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    manifest = {"groups": {}, "annotations": ANNOTATIONS}
    for i, (group, name, x0, y0, scale, rotation, w, h) in enumerate(SPECS, start=1):
        path = out / f"{name}.png"
        path.write_bytes(make_png(w, h, seed=20 * i))
        manifest["groups"].setdefault(group, []).append(
            {
                "file": path.name,
                "x0": x0, "y0": y0, "scale": scale,
                "rotation": rotation, "width_px": w, "height_px": h,
            }
        )
    (out / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"已生成演示图片到 {out.resolve()}")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "demo-images")
