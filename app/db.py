"""SQLite 持久层：薄片、图组（staging/active/retired）、图片、圈注。"""
from __future__ import annotations

import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import imaging
from .geometry import ImageFootprint, Rect, validate_rotation, validate_scale

SCHEMA = """
CREATE TABLE IF NOT EXISTS sections (
    section_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS groups (
    group_id   TEXT PRIMARY KEY,
    section_id TEXT NOT NULL REFERENCES sections(section_id),
    status     TEXT NOT NULL CHECK (status IN ('staging', 'active', 'retired')),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS images (
    image_id   TEXT PRIMARY KEY,
    group_id   TEXT NOT NULL REFERENCES groups(group_id),
    section_id TEXT NOT NULL,
    filename   TEXT NOT NULL,
    x0         REAL NOT NULL,
    y0         REAL NOT NULL,
    scale      REAL NOT NULL,
    rotation   INTEGER NOT NULL,
    width_px   INTEGER NOT NULL,
    height_px  INTEGER NOT NULL,
    seq        INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    state      TEXT NOT NULL DEFAULT 'pending',
    verified_at TEXT
);
CREATE TABLE IF NOT EXISTS annotations (
    section_id    TEXT NOT NULL REFERENCES sections(section_id),
    annotation_no TEXT NOT NULL,
    x_min         REAL NOT NULL,
    y_min         REAL NOT NULL,
    x_max         REAL NOT NULL,
    y_max         REAL NOT NULL,
    group_id      TEXT NOT NULL,
    image_id      TEXT,
    created_at    TEXT NOT NULL,
    PRIMARY KEY (section_id, annotation_no)
);
"""

# images.state 语义：
#   pending  正在写盘 / 遗留的未完成记录，永不参与业务
#   ready    PNG 已完整落盘、解码校验通过并已入库
#   broken   文件缺失、损坏或与登记尺寸不符，不再参与业务
#   legacy   旧版本数据卷里的记录，启动时逐个校验后转 ready / broken


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class CoverageError(Exception):
    """圈注无法由单张图盖全（登记 / 启用 / 取图共用）。"""

    default_detail = "存在无法由单张现用图盖全的圈注"

    def __init__(self, annotation_nos: list[str], detail: str | None = None):
        self.annotation_nos = annotation_nos
        self.detail = detail or self.default_detail
        super().__init__(f"{self.detail}: {annotation_nos}")


class StorageError(Exception):
    """图片写盘 / 落库失败（保留原始记录状态，不暴露半成品）。"""


class Database:
    def __init__(self, db_path: str | Path, data_dir: str | Path):
        self.db_path = Path(db_path)
        self.data_dir = Path(data_dir)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        # image_id -> (mtime_ns, size)：进程内已通过完整解码的文件指纹。
        # 文件一旦被替换 / 截断 / 删除，指纹变化会强制重新完整解码。
        self._verified: dict[str, tuple[int, int]] = {}
        self._init_schema()
        self.reconcile_report = self.reconcile_storage()

    def _file_fingerprint(self, path: Path) -> tuple[int, int] | None:
        try:
            st = path.stat()
        except OSError:
            return None
        return st.st_mtime_ns, st.st_size

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA)
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(images)")}
            # 旧数据卷没有 state：先全部视为待校验（legacy），由
            # reconcile_storage() 逐个校验后再决定可用性。
            if "state" not in cols:
                conn.execute(
                    "ALTER TABLE images ADD COLUMN state TEXT NOT NULL DEFAULT 'legacy'"
                )
            if "verified_at" not in cols:
                conn.execute("ALTER TABLE images ADD COLUMN verified_at TEXT")
            # 任何遗留 pending（上次写盘未完成 / 进程中途退出）都不可信。
            conn.execute(
                "UPDATE images SET state = 'pending' WHERE state IS NULL OR state = ''"
            )

    # ---------- 落盘一致性 ----------

    def _image_file_ok(self, row: sqlite3.Row | dict) -> bool:
        """文件存在、可完整解码，且尺寸与登记一致。

        同一进程内文件指纹（mtime_ns, size）未变时复用上次完整解码结果，
        避免每次列表 / 选图都重解整张 PNG；文件被替换或截断会自动重验。
        """
        path = self.image_path(row["section_id"], row["group_id"], row["image_id"])
        fingerprint = self._file_fingerprint(path)
        if fingerprint is None:
            self._verified.pop(row["image_id"], None)
            return False
        if self._verified.get(row["image_id"]) == fingerprint:
            return True
        try:
            width, height = imaging.inspect_png(path.read_bytes())
        except (OSError, ValueError):
            self._verified.pop(row["image_id"], None)
            return False
        if width != row["width_px"] or height != row["height_px"]:
            self._verified.pop(row["image_id"], None)
            return False
        self._verified[row["image_id"]] = fingerprint
        return True

    def reconcile_storage(self) -> dict:
        """启动时校验遗留记录，保证只有完整可解码的 PNG 才算已入库。

        - legacy（旧版本数据卷）：逐个完整解码校验，合格转 ready，否则 broken
        - pending（上次写到一半 / 未完成入库）：记录与文件一律作废删除
        - broken：再次校验，若已被人工修好则恢复 ready
        已 ready 的记录不重复整库解码（避免大卷启动缓慢），读取时会再探测。
        """
        ready = broken = discarded = 0
        with self._connect() as conn:
            pending_rows = conn.execute(
                "SELECT * FROM images WHERE state = 'pending'"
            ).fetchall()
            for row in pending_rows:
                path = self.image_path(
                    row["section_id"], row["group_id"], row["image_id"]
                )
                path.unlink(missing_ok=True)
                conn.execute("DELETE FROM images WHERE image_id = ?", (row["image_id"],))
                discarded += 1

            rows = conn.execute(
                "SELECT * FROM images WHERE state IN ('legacy', 'broken')"
            ).fetchall()
            for row in rows:
                if self._image_file_ok(row):
                    conn.execute(
                        "UPDATE images SET state = 'ready', verified_at = ? "
                        "WHERE image_id = ?",
                        (_now(), row["image_id"]),
                    )
                    ready += 1
                else:
                    conn.execute(
                        "UPDATE images SET state = 'broken' WHERE image_id = ?",
                        (row["image_id"],),
                    )
                    broken += 1
        with self._connect() as conn:
            self._cleanup_residual_files(conn)
        return {"ready": ready, "broken": broken, "discarded": discarded}

    # ---------- 薄片 ----------

    def create_section(self, section_id: str | None) -> dict:
        with self._connect() as conn:
            if section_id is None:
                section_id = new_id("sec")
            try:
                conn.execute(
                    "INSERT INTO sections(section_id, created_at) VALUES (?, ?)",
                    (section_id, _now()),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"薄片 {section_id} 已存在") from exc
        self.data_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / section_id).mkdir(exist_ok=True)
        return {"section_id": section_id}

    def list_sections(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT section_id, created_at FROM sections ORDER BY created_at").fetchall()
        return [dict(r) for r in rows]

    def get_section_detail(self, section_id: str) -> dict | None:
        with self._connect() as conn:
            sec = conn.execute(
                "SELECT section_id, created_at FROM sections WHERE section_id = ?",
                (section_id,),
            ).fetchone()
            if sec is None:
                return None
            groups = conn.execute(
                "SELECT group_id, status, created_at FROM groups WHERE section_id = ? ORDER BY created_at",
                (section_id,),
            ).fetchall()
            annos = conn.execute(
                "SELECT annotation_no, x_min, y_min, x_max, y_max, group_id, image_id "
                "FROM annotations WHERE section_id = ? ORDER BY annotation_no",
                (section_id,),
            ).fetchall()
        return {
            "section_id": sec["section_id"],
            "created_at": sec["created_at"],
            "groups": [dict(r) for r in groups],
            "active_group_id": next((r["group_id"] for r in groups if r["status"] == "active"), None),
            "annotations": [dict(r) for r in annos],
        }

    # ---------- 图组 ----------

    def create_group(self, section_id: str) -> dict:
        with self._connect() as conn:
            exists = conn.execute(
                "SELECT 1 FROM sections WHERE section_id = ?", (section_id,)
            ).fetchone()
            if exists is None:
                raise KeyError(f"薄片 {section_id} 不存在")
            group_id = new_id("grp")
            conn.execute(
                "INSERT INTO groups(group_id, section_id, status, created_at) VALUES (?, ?, 'staging', ?)",
                (group_id, section_id, _now()),
            )
        (self.data_dir / section_id / group_id).mkdir(parents=True, exist_ok=True)
        return {"group_id": group_id, "section_id": section_id, "status": "staging"}

    def get_group(self, group_id: str) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM groups WHERE group_id = ?", (group_id,)
            ).fetchone()

    def list_images(self, group_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = self._usable_image_rows(conn, group_id)
        return [
            {
                "image_id": r["image_id"], "group_id": r["group_id"],
                "section_id": r["section_id"], "x0": r["x0"], "y0": r["y0"],
                "scale": r["scale"], "rotation": r["rotation"],
                "width_px": r["width_px"], "height_px": r["height_px"],
                "seq": r["seq"], "filename": r["filename"],
            }
            for r in rows
        ]

    def image_path(self, section_id: str, group_id: str, image_id: str) -> Path:
        return self.data_dir / section_id / group_id / f"{image_id}.png"

    @staticmethod
    def _fsync_dir(path: Path) -> None:
        try:
            fd = os.open(path, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    def _cleanup_residual_files(self, conn: sqlite3.Connection) -> None:
        """清掉上次写盘遗留的临时文件与无记录孤儿 PNG。

        进程在 rename 之后、入库之前退出时，会留下完整但无记录的
        PNG；它不属于任何图组数据，启动时一并清理。损坏但有记录的
        文件保留原地，只标记 broken，便于排查。
        """
        rows = conn.execute(
            "SELECT section_id, group_id, filename FROM images"
        ).fetchall()
        referenced = {
            (
                self.data_dir / r["section_id"] / r["group_id"] / r["filename"]
            ).resolve()
            for r in rows
        }
        group_dirs = conn.execute(
            "SELECT section_id, group_id FROM groups"
        ).fetchall()
        for g in group_dirs:
            directory = self.data_dir / g["section_id"] / g["group_id"]
            if not directory.is_dir():
                continue
            for path in directory.iterdir():
                if not path.is_file():
                    continue
                if path.suffix == ".tmp" or path.name.startswith("."):
                    path.unlink(missing_ok=True)
                elif path.suffix == ".png" and path.resolve() not in referenced:
                    # rename 成功但尚未入库的孤儿文件
                    path.unlink(missing_ok=True)

    def _discard_partial(self, path: Path, tmp_path: Path, written: bool) -> None:
        for candidate in (tmp_path, path if written else None):
            if candidate is not None:
                try:
                    candidate.unlink(missing_ok=True)
                except OSError:
                    pass

    def add_image(
        self,
        group_id: str,
        png_bytes: bytes,
        x0: float,
        y0: float,
        scale: float,
        rotation: int,
    ) -> dict:
        """先完整落盘并回读解码，再写数据库；任一步失败都不留下可用记录。"""
        validate_scale(scale)
        validate_rotation(rotation)
        # 上传内容本身不是完整 PNG 时抛 PngDecodeError（调用方映射 422）
        width_px, height_px = imaging.inspect_png(png_bytes)

        image_id = new_id("img")
        filename = f"{image_id}.png"
        with self._connect() as conn:
            group = conn.execute(
                "SELECT * FROM groups WHERE group_id = ?", (group_id,)
            ).fetchone()
            if group is None:
                raise KeyError(f"图组 {group_id} 不存在")
            if group["status"] == "retired":
                raise ValueError("已退役图组不能再添加图片")

        path = self.image_path(group["section_id"], group_id, image_id)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StorageError(f"创建图片目录失败: {exc}") from exc
        tmp_path = path.with_name(f".{image_id}.{uuid.uuid4().hex}.tmp")
        written = False
        try:
            with open(tmp_path, "wb") as fh:
                fh.write(png_bytes)
                fh.flush()
                os.fsync(fh.fileno())
            # 回读临时文件，确认整张 PNG 可解码；不信任内存里的字节。
            actual = imaging.inspect_png(tmp_path.read_bytes())
            if actual != (width_px, height_px):
                raise StorageError("PNG 落盘后尺寸与上传内容不一致")
            os.replace(tmp_path, path)
            self._fsync_dir(path.parent)
            written = True
            # 再核对最终路径：rename 后仍须完整可解码
            final = {
                "section_id": group["section_id"],
                "group_id": group_id,
                "image_id": image_id,
                "width_px": width_px,
                "height_px": height_px,
            }
            if not self._image_file_ok(final):
                raise StorageError("PNG 落盘校验失败")
        except StorageError:
            self._discard_partial(path, tmp_path, written)
            raise
        except ValueError as exc:
            # 落盘回读解码失败（写坏 / 磁盘异常）
            self._discard_partial(path, tmp_path, written)
            raise StorageError(f"PNG 落盘后无法完整解码: {exc}") from exc
        except OSError as exc:
            self._discard_partial(path, tmp_path, written)
            raise StorageError(f"图片写盘失败: {exc}") from exc

        try:
            with self._connect() as conn:
                # 写盘期间图组可能被退役，入库前再检查一次
                group = conn.execute(
                    "SELECT * FROM groups WHERE group_id = ?", (group_id,)
                ).fetchone()
                if group is None:
                    raise KeyError(f"图组 {group_id} 不存在")
                if group["status"] == "retired":
                    raise ValueError("已退役图组不能再添加图片")
                seq_row = conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) AS m FROM images WHERE group_id = ?",
                    (group_id,),
                ).fetchone()
                conn.execute(
                    "INSERT INTO images(image_id, group_id, section_id, filename, x0, y0, "
                    "scale, rotation, width_px, height_px, seq, created_at, state, verified_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'ready',?)",
                    (
                        image_id, group_id, group["section_id"], filename,
                        float(x0), float(y0), float(scale), int(rotation),
                        int(width_px), int(height_px), seq_row["m"] + 1, _now(),
                        _now(),
                    ),
                )
        except BaseException:
            # 没有成功入库，文件不能残留成"可用图片"
            path.unlink(missing_ok=True)
            raise
        return {
            "image_id": image_id,
            "group_id": group_id,
            "filename": filename,
            "x0": float(x0), "y0": float(y0), "scale": float(scale),
            "rotation": int(rotation),
            "width_px": int(width_px), "height_px": int(height_px),
        }

    def mark_image_broken(self, image_id: str) -> None:
        self._verified.pop(image_id, None)
        with self._connect() as conn:
            conn.execute(
                "UPDATE images SET state = 'broken' WHERE image_id = ?", (image_id,)
            )

    def _usable_image_rows(
        self, conn: sqlite3.Connection, group_id: str,
    ) -> list[sqlite3.Row]:
        """返回该组中真正可用的图片行（state=ready 且当前文件完好）。

        读取时再次核对文件，可发现运行期间被删除 / 截断的图片；
        核验失败立即标记 broken，之后所有业务都不再看到它。
        """
        rows = conn.execute(
            "SELECT * FROM images WHERE group_id = ? AND state = 'ready' ORDER BY seq",
            (group_id,),
        ).fetchall()
        usable: list[sqlite3.Row] = []
        for row in rows:
            if self._image_file_ok(row):
                usable.append(row)
                continue
            conn.execute(
                "UPDATE images SET state = 'broken' WHERE image_id = ?",
                (row["image_id"],),
            )
        conn.commit()
        return usable

    @staticmethod
    def _row_footprint(row) -> ImageFootprint:
        return ImageFootprint(
            x0=row["x0"], y0=row["y0"], scale=row["scale"], rotation=row["rotation"],
            width_px=row["width_px"], height_px=row["height_px"],
        )

    def _footprints(self, conn: sqlite3.Connection, group_id: str) -> list[ImageFootprint]:
        return [fp for _, fp in self._usable_footprints(conn, group_id)]

    def _usable_footprints(
        self, conn: sqlite3.Connection, group_id: str,
    ) -> list[tuple[sqlite3.Row, ImageFootprint]]:
        """可用图片行及其覆盖矩形，一次校验、顺序一一对应。"""
        return [
            (row, self._row_footprint(row))
            for row in self._usable_image_rows(conn, group_id)
        ]

    def active_group_id(self, conn: sqlite3.Connection, section_id: str) -> str | None:
        row = conn.execute(
            "SELECT group_id FROM groups WHERE section_id = ? AND status = 'active'",
            (section_id,),
        ).fetchone()
        return row["group_id"] if row else None

    def activate_group(self, group_id: str) -> dict:
        """整组换图：核对全部圈注可由单张新图裁全后才切换，否则原样保留。"""
        with self._connect() as conn:
            group = conn.execute(
                "SELECT * FROM groups WHERE group_id = ?", (group_id,)
            ).fetchone()
            if group is None:
                raise KeyError(f"图组 {group_id} 不存在")
            section_id = group["section_id"]
            if group["status"] == "active":
                return {"group_id": group_id, "status": "active", "switched": False}
            if group["status"] == "retired":
                raise ValueError("已退役图组不能重新启用")

            footprints = self._footprints(conn, group_id)
            anno_rows = conn.execute(
                "SELECT annotation_no, x_min, y_min, x_max, y_max "
                "FROM annotations WHERE section_id = ?",
                (section_id,),
            ).fetchall()
            rects = [
                (r["annotation_no"], Rect(r["x_min"], r["y_min"], r["x_max"], r["y_max"]))
                for r in anno_rows
            ]
            if not footprints:
                # 该组一张可用图都没有（未上传 / 全部损坏）。若已有圈注，
                # 等价于每个圈注都无法由可用图盖全，按圈注号报出。
                if rects:
                    raise CoverageError([no for no, _ in rects])
                raise ValueError("该图组没有可用图片（未上传或全部损坏），不能启用")

            from .geometry import uncovered_annotations

            bad = uncovered_annotations(footprints, rects)
            if bad:
                # 不做任何写入，原 active 组保持不变
                raise CoverageError(bad)

            previous_active = self.active_group_id(conn, section_id)
            conn.execute(
                "UPDATE groups SET status = 'retired' WHERE section_id = ? AND status = 'active'",
                (section_id,),
            )
            conn.execute(
                "UPDATE groups SET status = 'active' WHERE group_id = ?", (group_id,)
            )
        return {
            "group_id": group_id,
            "status": "active",
            "switched": True,
            "previous_group_id": previous_active,
            "checked_annotations": len(rects),
        }

    # ---------- 圈注 ----------

    def add_annotation(
        self, section_id: str, annotation_no: str, rect: Rect,
    ) -> dict:
        with self._connect() as conn:
            sec = conn.execute(
                "SELECT 1 FROM sections WHERE section_id = ?", (section_id,)
            ).fetchone()
            if sec is None:
                raise KeyError(f"薄片 {section_id} 不存在")
            active_id = self.active_group_id(conn, section_id)
            if active_id is None:
                raise RuntimeError("该薄片还没有现用（active）图组，无法登记圈注")
            pairs = self._usable_footprints(conn, active_id)
            footprints = [fp for _, fp in pairs]
            from .geometry import choose_best_image

            best = choose_best_image(footprints, rect)
            if best is None:
                raise CoverageError([annotation_no])
            dup = conn.execute(
                "SELECT 1 FROM annotations WHERE section_id = ? AND annotation_no = ?",
                (section_id, annotation_no),
            ).fetchone()
            if dup is not None:
                raise ValueError(f"圈注号 {annotation_no} 在该薄片下已存在")
            image_id = next(
                row["image_id"] for row, fp in pairs if fp is best
            )
            conn.execute(
                "INSERT INTO annotations(section_id, annotation_no, x_min, y_min, x_max, y_max, "
                "group_id, image_id, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    section_id, annotation_no, rect.x_min, rect.y_min,
                    rect.x_max, rect.y_max, active_id, image_id, _now(),
                ),
            )
        return {
            "section_id": section_id,
            "annotation_no": annotation_no,
            "rect": rect.__dict__,
            "active_group_id": active_id,
            "covered_by_image_id": image_id,
        }

    def list_annotations(self, section_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT annotation_no, x_min, y_min, x_max, y_max, group_id, image_id "
                "FROM annotations WHERE section_id = ? ORDER BY annotation_no",
                (section_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_annotation(self, section_id: str, annotation_no: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM annotations WHERE section_id = ? AND annotation_no = ?",
                (section_id, annotation_no),
            ).fetchone()
            return dict(row) if row else None

    def resolve_crop(
        self, section_id: str, annotation_no: str,
    ) -> tuple[dict, ImageFootprint, dict, tuple[int, int, int, int]]:
        """返回 (圈注行, 命中图片行, 图片元数据 dict, 转正图上的裁剪窗口)。"""
        with self._connect() as conn:
            anno = conn.execute(
                "SELECT * FROM annotations WHERE section_id = ? AND annotation_no = ?",
                (section_id, annotation_no),
            ).fetchone()
            if anno is None:
                raise KeyError(f"圈注 {annotation_no} 不存在")
            active_id = self.active_group_id(conn, section_id)
            if active_id is None:
                raise RuntimeError("该薄片没有现用（active）图组")
            pairs = self._usable_footprints(conn, active_id)
            footprints = [fp for _, fp in pairs]
            target = Rect(anno["x_min"], anno["y_min"], anno["x_max"], anno["y_max"])
            from .geometry import choose_best_image

            best = choose_best_image(footprints, target)
            if best is None:
                raise CoverageError(
                    [annotation_no],
                    detail=f"现用图组没有能盖全圈注 {annotation_no} 的可用图片",
                )
            window = best.crop_pixel_window(target)
            best_row = next(row for row, fp in pairs if fp is best)
            return dict(anno), best, dict(best_row), window
