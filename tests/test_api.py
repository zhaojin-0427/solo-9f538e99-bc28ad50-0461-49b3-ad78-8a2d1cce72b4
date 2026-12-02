"""端到端自测：登记 / 整组换图 / 按圈注号取图。

用 TestClient 跑真实 FastAPI 栈，并通过确定性像素颜色验证
转正、选图（scale 最小）与向外取整裁剪的几何正确性。
"""
from __future__ import annotations

import io

import pytest
from PIL import Image
from fastapi.testclient import TestClient

from app.geometry import Rect
from app.main import create_app


# ---------------- 辅助 ----------------

def make_png(width: int, height: int, seed: int) -> bytes:
    """像素颜色 (x%256, y%256, seed)，可反解原图像素坐标。"""
    im = Image.new("RGB", (width, height))
    px = im.load()
    for y in range(height):
        for x in range(width):
            px[x, y] = (x % 256, y % 256, seed % 256)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def decode_png(data: bytes) -> Image.Image:
    return Image.open(io.BytesIO(data))


@pytest.fixture()
def client(tmp_path):
    app = create_app(data_dir=str(tmp_path / "data"))
    with TestClient(app) as c:
        yield c


def upload(client, group_id, name, x0, y0, scale, rotation, w, h, seed):
    resp = client.post(
        f"/api/groups/{group_id}/images",
        data={"x0": x0, "y0": y0, "scale": scale, "rotation": rotation},
        files={"file": (name, make_png(w, h, seed), "image/png")},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def new_section(client, section_id="sec1"):
    resp = client.post("/api/sections", json={"section_id": section_id})
    assert resp.status_code == 201, resp.text
    return section_id


def new_group(client, section_id):
    resp = client.post(f"/api/sections/{section_id}/groups")
    assert resp.status_code == 201, resp.text
    return resp.json()["group_id"]


def add_anno(client, section_id, no, rect, expect=201):
    payload = {"annotation_no": no, **rect}
    resp = client.post(f"/api/sections/{section_id}/annotations", json=payload)
    assert resp.status_code == expect, resp.text
    return resp


# ---------------- 几何单元 ----------------

def test_rotate_corner_all_quadrants():
    from app.geometry import rotate_corner

    w, h, s = 100, 60, 2.0
    # 0 度：左上角不动
    assert rotate_corner(10, 20, 0, w, h, s) == (10, 20)
    # 顺时针 90：原图左下角 -> 新左上角，下移 w*scale
    assert rotate_corner(10, 20, 90, w, h, s) == (10, 20 - w * s)
    # 180：原图右下角 -> 新左上角
    assert rotate_corner(10, 20, 180, w, h, s) == (10 - w * s, 20 - h * s)
    # 270：原图右上角 -> 新左上角，右移 h*scale
    assert rotate_corner(10, 20, 270, w, h, s) == (10 + h * s, 20)


def test_crop_window_rounds_outward():
    from app.geometry import ImageFootprint

    # scale=3, 转正后左上角 (0,0)，100x100 像素覆盖 300μm
    fp = ImageFootprint(0, 0, 3.0, 0, 100, 100)
    rect_window = fp.crop_pixel_window(Rect(10.0, 11.0, 19.0, 20.0))
    # 10/3=3.33 -> floor 3; 19/3=6.33 -> ceil 7
    assert rect_window == (3, 3, 7, 7)


# ---------------- 主流程 ----------------

def test_full_flow_register_choose_best_and_fetch(client):
    sid = new_section(client)
    g1 = new_group(client, sid)
    wide = upload(client, g1, "wide.png", 0, 0, 5.0, 0, 200, 200, 11)      # 全片
    detail = upload(client, g1, "detail.png", 200, 150, 1.0, 0, 400, 300, 22)

    # 空组不能启用
    g_empty = new_group(client, sid)
    r = client.post(f"/api/groups/{g_empty}/activate")
    assert r.status_code == 409

    r = client.post(f"/api/groups/{g1}/activate")
    assert r.status_code == 200 and r.json()["switched"] is True

    rect_m1 = {"x_min": 250, "y_min": 200, "x_max": 350, "y_max": 300}
    r = add_anno(client, sid, "M-01", rect_m1)
    # 两张都盖得住 -> 选 scale 最小的 detail
    assert r.json()["covered_by_image_id"] == detail["image_id"]

    # 盖不全的圈注必须被拒（422 带圈注号）
    r = add_anno(client, sid, "M-BAD",
                 {"x_min": 900, "y_min": 900, "x_max": 1100, "y_max": 1100}, expect=422)
    assert r.json()["annotation_nos"] == ["M-BAD"]

    # M-02 仅 wide 盖得住
    r = add_anno(client, sid, "M-02",
                 {"x_min": 700, "y_min": 700, "x_max": 850, "y_max": 850})
    assert r.json()["covered_by_image_id"] == wide["image_id"]

    # 重复圈注号
    r = add_anno(client, sid, "M-01", rect_m1, expect=409)
    assert r.status_code == 409

    # 取 M-01：detail(scale 1, rotation 0)，窗口 = 矩形相对 detail 左上角
    r = client.get(f"/api/sections/{sid}/annotations/M-01/image")
    assert r.status_code == 200
    assert r.headers["X-Image-Id"] == detail["image_id"]
    assert r.headers["X-Scale-Um-Per-Px"] == "1.0"
    im = decode_png(r.content)
    # (250-200)/1=50 .. (350-200)/1=150，无取整误差
    assert im.size == (100, 100)
    assert tuple(im.getpixel((0, 0))) == (50 % 256, 50 % 256, 22)
    assert tuple(im.getpixel((99, 99))) == (149 % 256, 149 % 256, 22)


def test_fetch_uses_outward_rounding(client):
    sid = new_section(client, "sec2")
    g = new_group(client, sid)
    upload(client, g, "wide.png", 0, 0, 3.0, 0, 100, 100, 33)
    client.post(f"/api/groups/{g}/activate")
    add_anno(client, sid, "R1",
             {"x_min": 10, "y_min": 11, "x_max": 19, "y_max": 20})
    r = client.get(f"/api/sections/{sid}/annotations/R1/image")
    im = decode_png(r.content)
    # floor(10/3)=3, floor(11/3)=3, ceil(19/3)=7, ceil(20/3)=7 -> 4x4
    assert im.size == (4, 4)
    assert r.headers["X-Crop-Window-Px"] == "3,3,7,7"
    assert tuple(im.getpixel((0, 0))) == (3, 3, 33)


def test_group_switch_success_and_rotation_geometry(client):
    sid = new_section(client, "sec3")
    g1 = new_group(client, sid)
    upload(client, g1, "wide.png", 0, 0, 5.0, 0, 200, 200, 11)
    upload(client, g1, "detail.png", 200, 150, 1.0, 0, 400, 300, 22)
    client.post(f"/api/groups/{g1}/activate")
    add_anno(client, sid, "M-01",
             {"x_min": 250, "y_min": 200, "x_max": 350, "y_max": 300})

    # B 组：两张均顺时针转正 90 度，几何经过 rotate_corner 校准
    g2 = new_group(client, sid)
    b_wide = upload(client, g2, "b_wide.png", 0, 1000, 4.0, 90, 250, 250, 44)
    b_detail = upload(client, g2, "b_detail.png", 100, 500, 0.5, 90, 800, 1200, 55)

    # staging 期间登记/取图仍走原 active 组
    r = client.get(f"/api/sections/{sid}/annotations/M-01/image")
    assert r.headers["X-Group-Id"] == g1

    r = client.post(f"/api/groups/{g2}/activate")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["switched"] is True and body["checked_annotations"] == 1
    assert body["previous_group_id"] == g1

    # 旧组已退役，不能再往里面加图
    r = client.post(
        f"/api/groups/{g1}/images",
        data={"x0": 0, "y0": 0, "scale": 1, "rotation": 0},
        files={"file": ("x.png", make_png(8, 8, 1), "image/png")},
    )
    assert r.status_code == 409

    # 取 M-01：b_detail(scale 0.5) 胜出，且裁图来自转正后的像素
    r = client.get(f"/api/sections/{sid}/annotations/M-01/image")
    assert r.status_code == 200
    assert r.headers["X-Image-Id"] == b_detail["image_id"]
    im = decode_png(r.content)
    # b_detail 转正后左上角 (100,100)，scale 0.5 -> 窗口
    # left=floor(150/0.5)=300, top=floor(100/0.5)=200,
    # right=ceil(250/0.5)=500, bottom=ceil(200/0.5)=400
    assert r.headers["X-Crop-Window-Px"] == "300,200,500,400"
    assert im.size == (200, 200)

    # 像素探针：顺时针 90 转正（PIL ROTATE_270）后，
    # 转正图 (u,v) 对应原图 (v, H-1-u)，H=1200
    u, v = 300, 200  # 裁图左上角在转正图上的位置
    ox, oy = v, 1200 - 1 - u
    expected = (ox % 256, oy % 256, 55)
    assert tuple(im.getpixel((0, 0))) == expected
    # 裁图右下角对应转正图 (499,399)
    u2, v2 = 499, 399
    ox2, oy2 = v2, 1200 - 1 - u2
    assert tuple(im.getpixel((199, 199))) == (ox2 % 256, oy2 % 256, 55)
    # b_wide 也是 90 度图，确认服务端记录的覆盖矩形为全片
    r = client.get(f"/api/groups/{g2}/images")
    fp = next(x for x in r.json() if x["image_id"] == b_wide["image_id"])["footprint"]
    assert fp == {"x_min": 0, "y_min": 0, "x_max": 1000, "y_max": 1000}


def test_group_switch_rejected_keeps_original_active(client):
    sid = new_section(client, "sec4")
    g1 = new_group(client, sid)
    upload(client, g1, "wide.png", 0, 0, 5.0, 0, 200, 200, 11)
    client.post(f"/api/groups/{g1}/activate")
    add_anno(client, sid, "M-01",
             {"x_min": 250, "y_min": 200, "x_max": 350, "y_max": 300})
    add_anno(client, sid, "M-02",
             {"x_min": 700, "y_min": 700, "x_max": 850, "y_max": 850})

    # C 组只覆盖 (0,0)..(500,500)：M-02 盖不全
    g3 = new_group(client, sid)
    upload(client, g3, "partial.png", 0, 0, 2.0, 0, 250, 250, 66)
    r = client.post(f"/api/groups/{g3}/activate")
    assert r.status_code == 422
    assert r.json()["annotation_nos"] == ["M-02"]

    # 原组保持 active：取图仍命中 g1，g3 仍是 staging
    r = client.get(f"/api/sections/{sid}/annotations/M-02/image")
    assert r.status_code == 200 and r.headers["X-Group-Id"] == g1
    detail = client.get(f"/api/sections/{sid}").json()
    statuses = {g["group_id"]: g["status"] for g in detail["groups"]}
    assert statuses[g1] == "active" and statuses[g3] == "staging"

    # 登记新圈注依然走原组且可正常取图
    add_anno(client, sid, "M-03",
             {"x_min": 100, "y_min": 100, "x_max": 120, "y_max": 120})
    assert client.get(f"/api/sections/{sid}/annotations/M-03/image").status_code == 200


def test_upload_validation(client):
    sid = new_section(client, "sec5")
    g = new_group(client, sid)

    # 非 PNG
    r = client.post(
        f"/api/groups/{g}/images",
        data={"x0": 0, "y0": 0, "scale": 1, "rotation": 0},
        files={"file": ("j.txt", b"not a png", "text/plain")},
    )
    assert r.status_code == 422

    # 非法角度
    r = client.post(
        f"/api/groups/{g}/images",
        data={"x0": 0, "y0": 0, "scale": 1, "rotation": 45},
        files={"file": ("x.png", make_png(8, 8, 1), "image/png")},
    )
    assert r.status_code == 422

    # scale 非正
    r = client.post(
        f"/api/groups/{g}/images",
        data={"x0": 0, "y0": 0, "scale": 0, "rotation": 0},
        files={"file": ("x.png", make_png(8, 8, 1), "image/png")},
    )
    assert r.status_code == 422


def test_annotation_requires_active_group(client):
    sid = new_section(client, "sec6")
    r = add_anno(client, sid, "M-01",
                 {"x_min": 10, "y_min": 10, "x_max": 20, "y_max": 20}, expect=409)
    assert "active" in r.json()["detail"]


def test_404_paths(client):
    assert client.get("/api/sections/nope").status_code == 404
    assert client.post("/api/sections/nope/groups").status_code == 404
    assert client.get("/api/sections/nope/annotations").status_code == 404
    assert client.get("/api/sections/nope/annotations/X/image").status_code == 404
    assert client.post("/api/groups/grp_nope/activate").status_code == 404
