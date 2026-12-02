#!/usr/bin/env python3
"""存储一致性实测：写盘中进程被杀、旧数据卷取图。

用独立子进程真实执行 add_image，并在关键点 os._exit(9) 模拟断电/被杀：
  1. 临时文件已写、尚未 rename  -> 只能留下 .tmp，重启后清除
  2. rename 已完成、尚未写数据库 -> 留下无记录孤儿 PNG，重启后清除
  3. 写盘报 ENOSPC              -> StorageError，无记录、无文件
然后构造旧版 schema 的数据卷（无 state 列），含完好 / 截断 / 缺文件
三种记录，重启 Database 后验证只有完好照片参与取图。

用法:
    python scripts/verify_storage.py [--keep]
"""
from __future__ import annotations

import io
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

from app.db import Database  # noqa: E402
from app.geometry import Rect  # noqa: E402


def make_png(w: int, h: int, seed: int) -> bytes:
    im = Image.new("RGB", (w, h))
    px = im.load()
    for y in range(h):
        for x in range(w):
            px[x, y] = (x % 256, y % 256, seed % 256)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


# 子进程动作：在指定阶段 os._exit(9)
CHILD = r"""
import os, sys
sys.path.insert(0, {root!r})
from app import db as dbmod
from app.db import Database

data_dir = {data_dir!r}
group_id = {group_id!r}
png = bytes.fromhex({hex!r})
stage = {stage!r}

if stage == "kill_before_rename":
    real_replace = os.replace
    def dying_replace(src, dst):
        os._exit(9)
    dbmod.os.replace = dying_replace
elif stage == "kill_after_rename":
    def dying_fsync(path):
        os._exit(9)
    Database._fsync_dir = staticmethod(dying_fsync)
elif stage == "enospc":
    def failing_open(path, mode="r", *a, **kw):
        if "w" in mode:
            raise OSError(28, "No space left on device")
        return open(path, mode, *a, **kw)
    dbmod.open = failing_open

db = Database(os.path.join(data_dir, "petro.db"), data_dir)
db.add_image(group_id, png, x0=0, y0=0, scale=1.0, rotation=0)
print("CHILD_COMPLETED")
"""


def run_child(data_dir: Path, group_id: str, png: bytes, stage: str) -> int:
    code = CHILD.format(
        root=str(ROOT), data_dir=str(data_dir), group_id=group_id,
        hex=png.hex(), stage=stage,
    )
    proc = subprocess.run([sys.executable, "-c", code])
    return proc.returncode


def setup(tmp: Path) -> tuple[Database, str, str]:
    db = Database(tmp / "petro.db", tmp)
    db.create_section("verify")
    group_id = db.create_group("verify")["group_id"]
    return db, "verify", group_id


def report(name: str, ok: bool, detail: str) -> bool:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}")
    return ok


def main(keep: bool = False) -> int:
    tmp = Path(tempfile.mkdtemp(prefix="petro-verify-"))
    passed = True
    png = make_png(20, 20, 7)
    _, sid, gid = setup(tmp)
    group_dir = tmp / sid / gid

    # 1) 写到一半（rename 前）进程被杀
    rc = run_child(tmp, gid, png, "kill_before_rename")
    files = sorted(p.name for p in group_dir.glob("*"))
    conn = sqlite3.connect(tmp / "petro.db")
    rows = conn.execute("SELECT COUNT(*) FROM images").fetchone()[0]
    conn.close()
    passed &= report(
        "写盘中断(rename 前)",
        bool(rc == 9 and rows == 0
             and files and all(f.endswith(".tmp") for f in files)),
        f"退出码={rc} 数据库记录={rows} 磁盘={files}",
    )
    # 重启：清理 .tmp，且没有图片可用
    db = Database(tmp / "petro.db", tmp)
    files_after = sorted(p.name for p in group_dir.glob("*"))
    passed &= report(
        "重启清理残留临时文件", files_after == [],
        f"磁盘={files_after} 报告={db.reconcile_report}",
    )

    # 2) rename 完成、入库前进程被杀（孤儿完整 PNG）
    rc = run_child(tmp, gid, png, "kill_after_rename")
    files = sorted(p.name for p in group_dir.glob("*"))
    conn = sqlite3.connect(tmp / "petro.db")
    rows = conn.execute("SELECT COUNT(*) FROM images").fetchone()[0]
    conn.close()
    passed &= report(
        "写盘中断(rename 后)", rc == 9 and rows == 0
        and len(files) == 1 and files[0].endswith(".png"),
        f"退出码={rc} 数据库记录={rows} 磁盘={files}",
    )
    db = Database(tmp / "petro.db", tmp)
    files_after = sorted(p.name for p in group_dir.glob("*"))
    listed = db.list_images(gid)
    passed &= report(
        "重启清理孤儿 PNG", files_after == [] and listed == [],
        f"磁盘={files_after} 列表={listed} 报告={db.reconcile_report}",
    )

    # 3) 写盘 ENOSPC
    rc = run_child(tmp, gid, png, "enospc")
    files = sorted(p.name for p in group_dir.glob("*"))
    passed &= report(
        "写盘 ENOSPC", rc != 0 and files == [],
        f"退出码={rc} 磁盘={files}（非 9 表示子进程以异常退出）",
    )

    # 4) 旧数据卷：构造旧 schema，完好 / 截断 / 缺文件
    good_png = make_png(100, 100, 11)
    trunc_png = make_png(100, 100, 22)
    (group_dir / "img_good.png").write_bytes(good_png)
    (group_dir / "img_trunc.png").write_bytes(trunc_png[: len(trunc_png) // 2])
    # img_missing 不写文件
    old_schema = """
    CREATE TABLE images (
        image_id TEXT PRIMARY KEY, group_id TEXT NOT NULL, section_id TEXT NOT NULL,
        filename TEXT NOT NULL, x0 REAL NOT NULL, y0 REAL NOT NULL, scale REAL NOT NULL,
        rotation INTEGER NOT NULL, width_px INTEGER NOT NULL, height_px INTEGER NOT NULL,
        seq INTEGER NOT NULL, created_at TEXT NOT NULL
    );
    """
    # 先删掉本次 verify 里可能残留的 images 表（新 schema）
    conn = sqlite3.connect(tmp / "petro.db")
    conn.execute("DROP TABLE IF EXISTS images")
    conn.executescript(old_schema)
    rows = [
        ("img_good", gid, sid, "img_good.png", 0, 0, 5.0, 0, 100, 100, 1),
        ("img_trunc", gid, sid, "img_trunc.png", 0, 0, 1.0, 0, 100, 100, 2),
        ("img_missing", gid, sid, "img_missing.png", 600, 600, 0.5, 0, 200, 200, 3),
    ]
    conn.executemany(
        "INSERT INTO images VALUES (?,?,?,?,?,?,?,?,?,?,?, '2020-01-01T00:00:00+00:00')",
        rows,
    )
    conn.execute(
        "INSERT INTO groups(group_id, section_id, status, created_at) "
        "VALUES (?,?,?,?) ON CONFLICT(group_id) DO NOTHING",
        (gid, sid, "staging", "2020-01-01T00:00:00+00:00"),
    )
    conn.commit()
    conn.close()

    db = Database(tmp / "petro.db", tmp)
    conn = sqlite3.connect(tmp / "petro.db")
    states = dict(conn.execute("SELECT image_id, state FROM images").fetchall())
    conn.close()
    passed &= report(
        "旧卷迁移只保留完好照片",
        states == {"img_good": "ready", "img_trunc": "broken", "img_missing": "broken"},
        f"状态={states}",
    )
    db.activate_group(gid)
    db.add_annotation(sid, "M-01", Rect(10, 10, 40, 40))
    anno, fp, image_row, window = db.resolve_crop(sid, "M-01")
    passed &= report(
        "旧卷取图命中完好照片",
        image_row["image_id"] == "img_good",
        f"命中={image_row['image_id']} scale={image_row['scale']} 窗口={window}",
    )

    # 旧卷坏图不能参与覆盖检查：img_missing 记录覆盖 (600,600)..(700,700)，
    # 完好图 img_good 只覆盖 (0,0)..(500,500)。(620..680) 只有坏图记录能盖，
    # 登记必须被拒并报出圈注号，不能靠坏图"凑数"。
    try:
        db.add_annotation(sid, "M-BIG", Rect(620, 620, 680, 680))
        big_ok = False
    except Exception as exc:  # CoverageError
        big_ok = getattr(exc, "annotation_nos", None) == ["M-BIG"]
    passed &= report(
        "旧卷坏图不参与覆盖检查", big_ok,
        "坏图记录 img_missing 是唯一覆盖者，登记被拒并报 M-BIG"
        if big_ok else "坏图记录被误用",
    )

    print()
    print(f"数据目录: {tmp}")
    if not keep:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
    print("PASS" if passed else "FAIL")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main("--keep" in sys.argv[1:]))
