"""入库一致性与旧数据卷迁移测试。

覆盖：写盘失败不留记录 / 残图、落盘后校验失败、截断 PNG、
进程中断后的 pending / 孤儿文件清理、旧卷坏图不参与列表 / 登记 /
覆盖检查，以及取图明确报出缺图圈注号。
"""
from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import db as db_module
from app.main import create_app

from tests.test_api import (
    add_anno, decode_png, make_png, new_group, new_section, upload,
)


@pytest.fixture()
def client(tmp_path):
    app = create_app(data_dir=str(tmp_path / "data"))
    with TestClient(app) as c:
        yield c


# ---------------- 写盘失败 ----------------

def test_write_failure_leaves_no_record_or_file(client, monkeypatch):
    sid = new_section(client, "sec-wf")
    g = new_group(client, sid)

    def failing_replace(src, dst):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(db_module.os, "replace", failing_replace)
    resp = client.post(
        f"/api/groups/{g}/images",
        data={"x0": 0, "y0": 0, "scale": 1, "rotation": 0},
        files={"file": ("x.png", make_png(20, 20, 7), "image/png")},
    )

    assert resp.status_code == 503, resp.text
    assert "未入库" in resp.json()["detail"]
    # 列表里没有这张照片
    assert client.get(f"/api/groups/{g}/images").json() == []
    # 磁盘上没有残留临时文件 / png
    group_dir = client.app.state.db.data_dir / sid / g
    assert list(group_dir.glob("*")) == []


def test_postrename_validation_failure_cleans_file(client, monkeypatch):
    """rename 之后回读校验失败（模拟坏盘）也不入库、不残留图片。"""
    sid = new_section(client, "sec-pv")
    g = new_group(client, sid)
    real_inspect = db_module.imaging.inspect_png
    calls = {"n": 0}

    def flaky_inspect(data):
        calls["n"] += 1
        if calls["n"] >= 2:  # 第 1 次查上传内容，第 2 次起查落盘文件
            raise ValueError("模拟落盘后解码失败")
        return real_inspect(data)

    monkeypatch.setattr(db_module.imaging, "inspect_png", flaky_inspect)
    resp = client.post(
        f"/api/groups/{g}/images",
        data={"x0": 0, "y0": 0, "scale": 1, "rotation": 0},
        files={"file": ("x.png", make_png(8, 8, 1), "image/png")},
    )
    assert resp.status_code == 503, resp.text
    assert client.get(f"/api/groups/{g}/images").json() == []
    group_dir = client.app.state.db.data_dir / sid / g
    assert list(group_dir.glob("*")) == []


def test_truncated_png_rejected_without_record(client):
    sid = new_section(client, "sec-tr")
    g = new_group(client, sid)
    data = make_png(50, 50, 3)
    resp = client.post(
        f"/api/groups/{g}/images",
        data={"x0": 0, "y0": 0, "scale": 1, "rotation": 0},
        files={"file": ("trunc.png", data[: len(data) // 2], "image/png")},
    )
    assert resp.status_code == 422
    assert client.get(f"/api/groups/{g}/images").json() == []


# ---------------- 重启 / 旧卷迁移 ----------------

def test_ready_images_survive_restart(client):
    sid = new_section(client, "sec-restart")
    g = new_group(client, sid)
    img = upload(client, g, "w.png", 0, 0, 5.0, 0, 100, 100, 9)
    client.post(f"/api/groups/{g}/activate")
    add_anno(client, sid, "M-01",
             {"x_min": 10, "y_min": 10, "x_max": 50, "y_max": 50})

    data_dir = str(client.app.state.db.data_dir)
    # 重新构造 app（等价重启），同一数据目录
    app2 = create_app(data_dir=data_dir)
    with TestClient(app2) as c2:
        images = c2.get(f"/api/groups/{g}/images").json()
        assert [i["image_id"] for i in images] == [img["image_id"]]
        r = c2.get(f"/api/sections/{sid}/annotations/M-01/image")
        assert r.status_code == 200
        assert r.headers["X-Image-Id"] == img["image_id"]
        assert decode_png(r.content).size == (8, 8)


def _downgrade_images_table(db_path):
    """把 images 表还原成旧版（无 state / verified_at），模拟旧数据卷。"""
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE images_old (
            image_id TEXT PRIMARY KEY, group_id TEXT NOT NULL, section_id TEXT NOT NULL,
            filename TEXT NOT NULL, x0 REAL NOT NULL, y0 REAL NOT NULL, scale REAL NOT NULL,
            rotation INTEGER NOT NULL, width_px INTEGER NOT NULL, height_px INTEGER NOT NULL,
            seq INTEGER NOT NULL, created_at TEXT NOT NULL
        );
        INSERT INTO images_old SELECT image_id, group_id, section_id, filename, x0, y0,
            scale, rotation, width_px, height_px, seq, created_at FROM images;
        DROP TABLE images;
        ALTER TABLE images_old RENAME TO images;
        """
    )
    conn.commit()
    conn.close()


def test_legacy_volume_keeps_only_decodable_images(client):
    """旧卷：完好图仍可用；截断图 / 缺文件记录不参与列表与取图。"""
    sid = new_section(client, "sec-legacy")
    g = new_group(client, sid)
    keep = upload(client, g, "keep.png", 0, 0, 5.0, 0, 100, 100, 11)
    trunc = upload(client, g, "trunc.png", 0, 0, 10.0, 0, 10, 10, 22)
    gone = upload(client, g, "gone.png", 0, 0, 1.0, 0, 1000, 1000, 33)
    legacy_ok = upload(client, g, "legacy-ok.png", 100, 100, 1.0, 0, 50, 50, 44)
    client.post(f"/api/groups/{g}/activate")
    add_anno(client, sid, "M-01",
             {"x_min": 110, "y_min": 110, "x_max": 140, "y_max": 140})
    assert client.get(
        f"/api/sections/{sid}/annotations/M-01/image"
    ).headers["X-Image-Id"] is not None

    data_dir = client.app.state.db.data_dir
    group_dir = data_dir / sid / g
    # keep 完好；trunc 截断；gone 缺文件；legacy-ok 完好。
    raw = (group_dir / f"{keep['image_id']}.png").read_bytes()
    (group_dir / f"{keep['image_id']}.png").write_bytes(raw)
    raw_t = (group_dir / f"{trunc['image_id']}.png").read_bytes()
    (group_dir / f"{trunc['image_id']}.png").write_bytes(raw_t[: len(raw_t) // 2])
    (group_dir / f"{gone['image_id']}.png").unlink()

    # 再补一条旧格式记录，但文件其实不存在（旧卷中的"幽灵记录"）
    db_path = data_dir / "petro.db"
    _downgrade_images_table(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO images(image_id, group_id, section_id, filename, x0, y0, scale, "
        "rotation, width_px, height_px, seq, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("img_ghost", g, sid, "img_ghost.png", 0, 0, 1.0, 0, 100, 100, 99,
         "2020-01-01T00:00:00+00:00"),
    )
    conn.commit()
    conn.close()

    app2 = create_app(data_dir=str(data_dir))
    with TestClient(app2) as c2:
        listed = {i["image_id"] for i in c2.get(f"/api/groups/{g}/images").json()}
        assert listed == {keep["image_id"], legacy_ok["image_id"]}
        assert trunc["image_id"] not in listed
        assert gone["image_id"] not in listed
        assert "img_ghost" not in listed

        # 既有圈注仍取到完好的照片（legacy-ok 的 scale 1 优于 keep 的 5）
        r = c2.get(f"/api/sections/{sid}/annotations/M-01/image")
        assert r.status_code == 200
        assert r.headers["X-Image-Id"] == legacy_ok["image_id"]
        assert decode_png(r.content).size == (30, 30)

        # 旧卷 bad 图（1000μm 覆盖）已被判 broken，不能参与覆盖检查：
        # (900..1100) 只有它盖得住，登记必须拒绝并报圈注号。
        r = add_anno(c2, sid, "M-BAD",
                     {"x_min": 900, "y_min": 900, "x_max": 1100, "y_max": 1100},
                     expect=422)
        assert r.json()["annotation_nos"] == ["M-BAD"]


def test_legacy_broken_image_does_not_satisfy_candidate_group(client):
    """候选组若只能靠坏图盖全某个圈注，启用报该圈注号并留用原组。"""
    sid = new_section(client, "sec-legacy2")
    g1 = new_group(client, sid)
    upload(client, g1, "wide.png", 0, 0, 5.0, 0, 200, 200, 11)
    client.post(f"/api/groups/{g1}/activate")
    add_anno(client, sid, "M-01",
             {"x_min": 250, "y_min": 200, "x_max": 350, "y_max": 300})

    g2 = new_group(client, sid)
    upload(client, g2, "small.png", 0, 0, 2.0, 0, 100, 100, 77)  # 盖 (0,0)..200
    cover = upload(client, g2, "cover.png", 0, 0, 5.0, 0, 200, 200, 88)  # 盖全片
    # 把唯一能盖全 M-01 的那张图弄坏
    data_dir = client.app.state.db.data_dir
    p = data_dir / sid / g2 / f"{cover['image_id']}.png"
    p.write_bytes(b"\x89PNG\r\n\x1a\nbroken")

    r = client.post(f"/api/groups/{g2}/activate")
    assert r.status_code == 422
    assert r.json()["annotation_nos"] == ["M-01"]
    assert r.json()["missing_annotation_nos"] == ["M-01"]
    statuses = {
        g["group_id"]: g["status"]
        for g in client.get(f"/api/sections/{sid}").json()["groups"]
    }
    assert statuses[g1] == "active" and statuses[g2] == "staging"

    # 原组取图不受影响
    assert client.get(
        f"/api/sections/{sid}/annotations/M-01/image"
    ).headers["X-Group-Id"] == g1


# ---------------- 进程写到一半 ----------------

def test_pending_and_orphan_files_discarded_on_restart(client):
    """模拟上次写盘中断：留下 pending 记录 + 残图 + 孤儿 png。"""
    sid = new_section(client, "sec-crash")
    g = new_group(client, sid)
    client.post(f"/api/groups/{g}/activate")

    data_dir = client.app.state.db.data_dir
    db_path = data_dir / "petro.db"
    group_dir = data_dir / sid / g

    # pending 记录（上传已插入 DB 但文件只写了一半）
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO images(image_id, group_id, section_id, filename, x0, y0, scale, "
        "rotation, width_px, height_px, seq, created_at, state) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'pending')",
        ("img_pending", g, sid, "img_pending.png", 0, 0, 1.0, 0, 100, 100, 1,
         "2020-01-01T00:00:00+00:00"),
    )
    conn.commit()
    conn.close()
    full = make_png(100, 100, 5)
    (group_dir / "img_pending.png").write_bytes(full[: len(full) // 3])

    # rename 后、入库前退出留下的孤儿 png（无记录，文件完整）
    (group_dir / "img_orphan.png").write_bytes(make_png(30, 30, 6))
    # 写盘中途崩溃留下的临时文件
    (group_dir / ".img_x.deadbeef.tmp").write_bytes(full[:10])

    app2 = create_app(data_dir=str(data_dir))
    with TestClient(app2) as c2:
        assert c2.get(f"/api/groups/{g}/images").json() == []
        # 图组没有可用图片，不能启用
        r = c2.post(f"/api/groups/{g}/activate")
        assert r.status_code == 409
        assert c2.get(f"/api/sections/{sid}/annotations/M-01/image").status_code == 404

    # pending 记录被删除，残图 / 孤儿 / tmp 全部清掉
    conn = sqlite3.connect(db_path)
    ids = {r[0] for r in conn.execute("SELECT image_id FROM images")}
    conn.close()
    assert "img_pending" not in ids
    assert list(group_dir.glob("*")) == []


def test_runtime_missing_file_reports_annotation_no(client):
    """取图时命中的文件在运行中丢失：不返回 500，而是 422 + 圈注号。"""
    sid = new_section(client, "sec-live")
    g = new_group(client, sid)
    img = upload(client, g, "only.png", 0, 0, 5.0, 0, 100, 100, 12)
    client.post(f"/api/groups/{g}/activate")
    add_anno(client, sid, "M-01",
             {"x_min": 10, "y_min": 10, "x_max": 50, "y_max": 50})

    (client.app.state.db.data_dir / sid / g / f"{img['image_id']}.png").unlink()

    r = client.get(f"/api/sections/{sid}/annotations/M-01/image")
    assert r.status_code == 422
    assert r.json()["annotation_nos"] == ["M-01"]
    assert r.json()["missing_annotation_nos"] == ["M-01"]

    # 图片列表随即不再展示它
    assert client.get(f"/api/groups/{g}/images").json() == []


def test_file_lost_between_selection_and_read(client, monkeypatch):
    """选图后、读文件瞬间丢失：不 500，返回 422 并报圈注号。"""
    sid = new_section(client, "sec-race")
    g = new_group(client, sid)
    img = upload(client, g, "only.png", 0, 0, 5.0, 0, 100, 100, 12)
    client.post(f"/api/groups/{g}/activate")
    add_anno(client, sid, "M-01",
             {"x_min": 10, "y_min": 10, "x_max": 50, "y_max": 50})

    path = client.app.state.db.data_dir / sid / g / f"{img['image_id']}.png"
    real_crop = db_module.imaging.crop_png

    def crop_then_vanish(png_bytes, rotation, window):
        path.unlink(missing_ok=True)
        raise ValueError("模拟读取瞬间文件损坏")

    monkeypatch.setattr(db_module.imaging, "crop_png", crop_then_vanish)
    r = client.get(f"/api/sections/{sid}/annotations/M-01/image")
    monkeypatch.setattr(db_module.imaging, "crop_png", real_crop)

    assert r.status_code == 422
    assert r.json()["annotation_nos"] == ["M-01"]
    assert r.headers["X-Annotation-No"] == "M-01"
