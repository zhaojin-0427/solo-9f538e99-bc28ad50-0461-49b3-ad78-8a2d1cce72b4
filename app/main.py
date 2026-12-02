"""FastAPI 入口：单张薄片的登记、整组换图与按圈注号取图。"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, File, Form, HTTPException, Path as PathParam, UploadFile
from fastapi.responses import JSONResponse, Response

from . import imaging
from .db import CoverageError, Database
from .geometry import GeometryError, ImageFootprint, Rect
from .schemas import AnnotationOut, GroupOut, RectIn, RectOut, SectionCreate

DB_FILENAME = "petro.db"


def _default_data_dir() -> str:
    # 容器通过 PETRO_DATA_DIR=/data 覆盖；本地默认用工作目录下的 data/
    return os.environ.get("PETRO_DATA_DIR", os.path.join(os.getcwd(), "data"))


def create_app(data_dir: str | None = None) -> FastAPI:
    data_dir = data_dir or _default_data_dir()
    db = Database(db_path=os.path.join(data_dir, DB_FILENAME), data_dir=data_dir)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.db = db
        yield

    app = FastAPI(
        title="薄片圈注取图服务",
        version="1.0.0",
        description=(
            "岩样薄片复拍后，学生凭讲义圈注号取同一矿物近照。"
            "图片元数据单位：坐标 μm，scale = μm/px，rotation 为顺时针 90 度倍数。"
        ),
        lifespan=lifespan,
    )
    app.state.db = db

    # ---------- 异常映射 ----------

    @app.exception_handler(CoverageError)
    async def _coverage_handler(request, exc: CoverageError):
        return JSONResponse(
            status_code=422,
            content={
                "detail": "存在无法由单张现用图盖全的圈注",
                "annotation_nos": exc.annotation_nos,
            },
        )

    @app.exception_handler(GeometryError)
    async def _geometry_handler(request, exc: GeometryError):
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    # ---------- 健康检查 ----------

    @app.get("/health", tags=["meta"])
    def health():
        return {"status": "ok", "data_dir": str(db.data_dir)}

    # ---------- 薄片 ----------

    @app.post("/api/sections", tags=["sections"], status_code=201)
    def create_section(body: SectionCreate):
        try:
            return db.create_section(body.section_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/sections", tags=["sections"])
    def list_sections():
        return db.list_sections()

    @app.get("/api/sections/{section_id}", tags=["sections"])
    def section_detail(section_id: str = PathParam(..., description="薄片 ID")):
        detail = db.get_section_detail(section_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="薄片不存在")
        return detail

    # ---------- 图组与图片 ----------

    @app.post(
        "/api/sections/{section_id}/groups",
        tags=["groups"], response_model=GroupOut, status_code=201,
    )
    def create_group(section_id: str):
        try:
            return db.create_group(section_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/groups/{group_id}", tags=["groups"])
    def get_group(group_id: str):
        group = db.get_group(group_id)
        if group is None:
            raise HTTPException(status_code=404, detail="图组不存在")
        return dict(group)

    @app.get("/api/groups/{group_id}/images", tags=["groups"])
    def list_group_images(group_id: str):
        if db.get_group(group_id) is None:
            raise HTTPException(status_code=404, detail="图组不存在")
        images = db.list_images(group_id)
        for item in images:
            fp = ImageFootprint(
                x0=item["x0"], y0=item["y0"], scale=item["scale"],
                rotation=item["rotation"], width_px=item["width_px"],
                height_px=item["height_px"],
            ).rect
            item["footprint"] = fp.__dict__
        return images

    @app.post("/api/groups/{group_id}/images", tags=["groups"], status_code=201)
    async def upload_image(
        group_id: str,
        x0: float = Form(..., description="原图左上角薄片 X 坐标（μm）"),
        y0: float = Form(..., description="原图左上角薄片 Y 坐标（μm）"),
        scale: float = Form(..., gt=0, description="每像素微米数 μm/px"),
        rotation: int = Form(..., description="顺时针转正角度，仅 0/90/180/270"),
        file: UploadFile = File(..., description="PNG 图片"),
    ):
        group = db.get_group(group_id)
        if group is None:
            raise HTTPException(status_code=404, detail="图组不存在")
        try:
            from .geometry import validate_rotation, validate_scale

            validate_rotation(rotation)
            validate_scale(scale)
        except GeometryError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        png_bytes = await file.read()
        try:
            width, height = imaging.inspect_png(png_bytes)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        try:
            result = db.add_image(
                group_id, png_bytes, x0=x0, y0=y0, scale=scale,
                rotation=rotation, width_px=width, height_px=height,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        footprint = ImageFootprint(
            x0=x0, y0=y0, scale=scale, rotation=rotation,
            width_px=width, height_px=height,
        ).rect
        result.update(
            x0=x0, y0=y0, scale=scale, rotation=rotation,
            width_px=width, height_px=height, footprint=footprint.__dict__,
        )
        return result

    @app.post("/api/groups/{group_id}/activate", tags=["groups"])
    def activate_group(group_id: str):
        """整组换图：核对全部圈注；有盖不全的圈注则报圈注号并照用原组。"""
        try:
            return db.activate_group(group_id)
        except CoverageError:
            raise  # 交给 exception_handler，返回 422 + annotation_nos
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    # ---------- 圈注 ----------

    @app.post(
        "/api/sections/{section_id}/annotations",
        tags=["annotations"], response_model=AnnotationOut, status_code=201,
    )
    def add_annotation(section_id: str, body: RectIn):
        try:
            rect = Rect(body.x_min, body.y_min, body.x_max, body.y_max)
            row = db.add_annotation(section_id, body.annotation_no, rect)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except CoverageError:
            raise
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return AnnotationOut(
            section_id=row["section_id"],
            annotation_no=row["annotation_no"],
            rect=RectOut(**row["rect"]),
            active_group_id=row["active_group_id"],
            covered_by_image_id=row["covered_by_image_id"],
        )

    @app.get("/api/sections/{section_id}/annotations", tags=["annotations"])
    def list_annotations(section_id: str):
        if db.get_section_detail(section_id) is None:
            raise HTTPException(status_code=404, detail="薄片不存在")
        return db.list_annotations(section_id)

    @app.get(
        "/api/sections/{section_id}/annotations/{annotation_no}/image",
        tags=["annotations"],
        responses={200: {"content": {"image/png": {}}}},
    )
    def get_annotation_image(
        section_id: str = PathParam(...),
        annotation_no: str = PathParam(..., description="讲义圈注号"),
    ):
        try:
            anno, footprint, image_row, window = db.resolve_crop(section_id, annotation_no)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        png_path = db.image_path(section_id, image_row["group_id"], image_row["image_id"])
        if not png_path.exists():
            raise HTTPException(status_code=500, detail=f"图片文件丢失: {png_path.name}")
        png_bytes = png_path.read_bytes()
        crop_bytes = imaging.crop_png(png_bytes, image_row["rotation"], window)

        rect = footprint.rect
        headers = {
            "X-Annotation-No": annotation_no,
            "X-Image-Id": image_row["image_id"],
            "X-Group-Id": image_row["group_id"],
            "X-Scale-Um-Per-Px": str(image_row["scale"]),
            "X-Rotation": str(image_row["rotation"]),
            "X-Crop-Window-Px": ",".join(str(v) for v in window),
            "X-Image-Footprint-Um": (
                f"{rect.x_min},{rect.y_min},{rect.x_max},{rect.y_max}"
            ),
            "X-Annotation-Rect-Um": (
                f"{anno['x_min']},{anno['y_min']},{anno['x_max']},{anno['y_max']}"
            ),
        }
        filename = f"{section_id}_{annotation_no}.png"
        headers["Content-Disposition"] = f'inline; filename="{filename}"'
        return Response(content=crop_bytes, media_type="image/png", headers=headers)

    return app


app = create_app()
