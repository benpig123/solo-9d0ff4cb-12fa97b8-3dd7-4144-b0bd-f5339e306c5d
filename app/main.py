"""FastAPI 应用：GPT 灾备副本生成、编号化分段读取、整盘下载与校验。

运行（本地）::

    python -m uvicorn app.main:app --host 0.0.0.0 --port 8000

容器内由 Dockerfile / docker-compose 启动。
"""

from __future__ import annotations

import hashlib
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from . import copies as copies_mod
from . import gpt
from .config import Settings, settings as default_settings
from .sample import build_sample_master
from .store import CopyStore

STATIC_DIR = Path(__file__).resolve().parent / "static"


class CreateCopiesRequest(BaseModel):
    count: int = Field(default=2, ge=1, description="本次批量生成的副本数量（1..MAX_BATCH，默认 2）")
    note: str | None = Field(default=None, max_length=200, description="可选备注，仅记录在本次批次响应中")


def create_app(cfg: Settings | None = None) -> FastAPI:
    cfg = cfg or default_settings

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # 未显式指定母盘路径且默认样盘缺失时，自动生成演示样盘（Docker 构建时也会预生成）
        if not cfg.master_raw_path.exists() and not cfg.master_explicit:
            build_sample_master(cfg.master_raw_path)
        yield

    app = FastAPI(
        title="GPT 灾备数据盘副本服务",
        version="1.0.0",
        description=(
            "从本地只读 RAW 母盘生成多份 GPT 副本。\n\n"
            "固定约束：512 字节扇区、128 个分区项、每项 128 字节。\n"
            "裁决规则：主备表仅一份有效时用有效份重建；两份都坏、或都有效但不一致时返回 409 并说明原因。\n"
            "每份副本分配独立新磁盘 GUID 与分区 PARTUUID，主备 GPT 均重算 CRC32 且逐字节一致；"
            "分区类型/位置/名称/内容保留。\n\n"
            "读取方式：`/api/v1/copies/{n}/range` 按字节范围分段读取（用于按副本号核对 PARTUUID）；"
            "`/api/v1/copies/{n}/download` 下载整盘 RAW（支持 HTTP Range）。"
            "两种方式的重叠字节一致。"
        ),
        lifespan=lifespan,
        docs_url=None,  # 使用本地 Swagger 资源自定义 /docs
        redoc_url="/redoc",
        openapi_tags=[
            {"name": "meta", "description": "健康检查与服务信息"},
            {"name": "master", "description": "本地 RAW 母盘体检与主备表裁决"},
            {"name": "copies", "description": "副本生成、列表、元数据与 GPT 自检"},
            {"name": "reads", "description": "按副本号分段读取与整盘下载"},
        ],
    )

    store = CopyStore(cfg.copy_store_dir)
    app.state.settings = cfg
    app.state.store = store

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # ------------------------------------------------------------------ utils

    def require_master() -> gpt.DiskInspection:
        if not cfg.master_raw_path.is_file():
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "MASTER_MISSING",
                    "message": f"母盘 RAW 文件不存在或不是常规文件：{cfg.master_raw_path}",
                },
            )
        return gpt.inspect_path(cfg.master_raw_path)

    def require_copy(copy_no: int):
        rec = store.get(copy_no)
        if rec is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "COPY_NOT_FOUND",
                    "message": f"不存在编号为 {copy_no} 的副本；当前共有 {store.count()} 份副本",
                },
            )
        return rec

    # ------------------------------------------------------------------ meta

    @app.get("/healthz", tags=["meta"], summary="健康检查")
    async def healthz():
        master_exists = cfg.master_raw_path.is_file()
        payload = {
            "status": "ok",
            "service": "gpt-dr-copy",
            "version": app.version,
            "master_path": str(cfg.master_raw_path),
            "master_exists": master_exists,
            "copy_store_dir": str(cfg.copy_store_dir),
            "copy_count": store.count(),
            "constraints": {
                "sector_size": gpt.SECTOR_SIZE,
                "max_partition_entries": gpt.MAX_PARTITION_ENTRIES,
                "partition_entry_size": gpt.PARTITION_ENTRY_SIZE,
            },
        }
        if master_exists:
            try:
                insp = await run_in_threadpool(gpt.inspect_path, cfg.master_raw_path)
                payload["master_size_bytes"] = insp.size_bytes
                payload["primary_valid"] = insp.primary.valid
                payload["backup_valid"] = insp.backup.valid
            except Exception as exc:  # noqa: BLE001
                payload["master_inspect_error"] = f"{type(exc).__name__}: {exc}"
        return payload

    @app.get("/", include_in_schema=False)
    async def root():
        return RedirectResponse(url="/docs")

    @app.get("/demo", include_in_schema=False)
    async def demo_page():
        page = STATIC_DIR / "demo.html"
        if page.is_file():
            return HTMLResponse(page.read_text(encoding="utf-8"))
        return RedirectResponse(url="/docs")

    @app.get("/docs", include_in_schema=False)
    async def custom_docs():
        from fastapi.openapi.docs import get_swagger_ui_html

        return get_swagger_ui_html(
            openapi_url=app.openapi_url,
            title=f"{app.title} · /docs",
            swagger_js_url="/static/swagger/swagger-ui-bundle.js",
            swagger_css_url="/static/swagger/swagger-ui.css",
            swagger_favicon_url="/static/swagger/favicon-32x32.png",
            swagger_ui_parameters={"docExpansion": "list", "defaultModelsExpandDepth": 1},
        )

    # ---------------------------------------------------------------- master

    @app.get("/api/v1/master", tags=["master"], summary="体检母盘并给出主备裁决")
    async def get_master():
        insp = await run_in_threadpool(require_master)
        try:
            adjudication = gpt.adjudicate(insp).to_dict()
        except gpt.MasterRejected as exc:
            adjudication = {
                "decision": "refuse",
                "code": exc.code,
                "message": exc.message,
                "primary_reason": insp.primary.reason,
                "backup_reason": insp.backup.reason,
            }
        return {
            "master": {
                "path": str(cfg.master_raw_path),
                "size_bytes": insp.size_bytes,
                "sector_size": gpt.SECTOR_SIZE,
                "constraints": {
                    "sector_size": gpt.SECTOR_SIZE,
                    "max_partition_entries": gpt.MAX_PARTITION_ENTRIES,
                    "partition_entry_size": gpt.PARTITION_ENTRY_SIZE,
                    "entry_array_bytes": gpt.ENTRY_ARRAY_BYTES,
                },
                "primary": insp.primary.summary(),
                "backup": insp.backup.summary(),
                "warnings": insp.warnings,
            },
            "adjudication": adjudication,
            "partitions": [e.to_meta() for e in insp.all_partitions()],
        }

    # ---------------------------------------------------------------- copies

    @app.post(
        "/api/v1/copies",
        status_code=201,
        tags=["copies"],
        summary="从母盘生成一批副本（每份独立磁盘/分区 GUID）",
    )
    async def create_copies(body: CreateCopiesRequest):
        if body.count > cfg.max_batch:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "COUNT_TOO_LARGE",
                    "message": f"单次最多生成 {cfg.max_batch} 份，请求 {body.count} 份",
                },
            )
        insp = await run_in_threadpool(require_master)
        try:
            decision = gpt.adjudicate(insp)
        except gpt.MasterRejected as exc:
            # 题目要求：两份都坏 / 都有效却不一致时说明原因并拒绝生成
            raise HTTPException(
                status_code=409,
                detail={
                    "code": exc.code,
                    "message": exc.message,
                    "primary_reason": insp.primary.reason,
                    "backup_reason": insp.backup.reason,
                },
            ) from exc

        try:
            batch_id, records = await run_in_threadpool(
                store.create_batch,
                cfg.master_raw_path,
                insp,
                decision,
                body.count,
                max_total=cfg.max_total_copies,
            )
        except gpt.GptError as exc:
            raise HTTPException(status_code=400, detail=exc.to_dict()) from exc

        return {
            "batch_id": batch_id,
            "count": len(records),
            "note": body.note,
            "source_adjudication": decision.to_dict(),
            "copies": [r.to_dict() for r in records],
        }

    @app.get("/api/v1/copies", tags=["copies"], summary="列出全部副本")
    async def list_copies():
        records = await run_in_threadpool(store.list_records)
        return {"count": len(records), "copies": [r.to_dict() for r in records]}

    @app.get("/api/v1/copies/{copy_no}", tags=["copies"], summary="查看单个副本元数据（含新 GUID 与偏移）")
    async def get_copy(copy_no: int):
        rec = require_copy(copy_no)
        return rec.to_dict()

    @app.get(
        "/api/v1/copies/{copy_no}/partitions",
        tags=["copies"],
        summary="查看副本的分区表（新 PARTUUID、LBA、字段字节偏移）",
    )
    async def get_copy_partitions(copy_no: int):
        rec = require_copy(copy_no)
        return {
            "copy_no": copy_no,
            "disk_guid": rec.disk_guid,
            "source_table": rec.source_table,
            "partitions": rec.partitions,
        }

    @app.get(
        "/api/v1/copies/{copy_no}/verify",
        tags=["copies"],
        summary="重新解析副本，核验主备 CRC32 与主备一致性",
    )
    async def verify_copy(copy_no: int):
        rec = require_copy(copy_no)
        report = await run_in_threadpool(copies_mod.verify_copy_file, store.path_for(rec))
        return {"copy_no": copy_no, "registry_sha256": rec.sha256, **report}

    # ---------------------------------------------------------------- reads

    @app.get(
        "/api/v1/copies/{copy_no}/range",
        tags=["reads"],
        summary="按字节范围分段读取副本（用于按副本号核对 GUID/编号）",
        response_class=Response,
    )
    async def read_range(
        copy_no: int,
        offset: int = Query(0, ge=0, description="起始字节偏移（从 0 开始）"),
        length: int = Query(512, ge=1, description="读取字节数，默认 512，上限由 MAX_RANGE_BYTES 限定"),
    ):
        rec = require_copy(copy_no)
        if length > cfg.max_range_bytes:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "RANGE_TOO_LARGE",
                    "message": f"单次分段读取上限 {cfg.max_range_bytes} 字节，请求 {length}",
                },
            )
        size = rec.size_bytes
        if offset >= size:
            raise HTTPException(
                status_code=400,
                detail={"code": "OFFSET_OUT_OF_RANGE", "message": f"offset={offset} 超出磁盘大小 {size}"},
            )
        if offset + length > size:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "RANGE_OUT_OF_RANGE",
                    "message": f"范围 [{offset}, {offset + length}) 超出磁盘大小 {size}",
                },
            )

        path = store.path_for(rec)

        def _read() -> bytes:
            with open(path, "rb") as fh:
                fh.seek(offset)
                chunk = fh.read(length)
            if len(chunk) != length:
                raise HTTPException(status_code=500, detail={"code": "READ_SHORT", "message": "读取字节数不足"})
            return chunk

        chunk = await run_in_threadpool(_read)
        return Response(
            content=chunk,
            media_type="application/octet-stream",
            headers={
                "Content-Range": f"bytes {offset}-{offset + len(chunk) - 1}/{size}",
                "Accept-Ranges": "bytes",
                "X-Copy-No": str(copy_no),
                "X-Offset": str(offset),
                "X-Length": str(len(chunk)),
                "X-SHA256": hashlib.sha256(chunk).hexdigest(),
                "Cache-Control": "no-store",
            },
        )

    @app.get(
        "/api/v1/copies/{copy_no}/download",
        tags=["reads"],
        summary="下载整盘 RAW 镜像（原生支持 Range/206 断点续读）",
    )
    async def download_copy(copy_no: int):
        rec = require_copy(copy_no)
        path = store.path_for(rec)
        if not path.is_file():
            raise HTTPException(status_code=404, detail={"code": "FILE_MISSING", "message": f"副本文件缺失：{path}"})
        return FileResponse(
            path=str(path),
            media_type="application/octet-stream",
            filename=f"gpt-dr-copy-{copy_no:03d}.raw",
            headers={
                "X-Copy-No": str(copy_no),
                "X-SHA256": rec.sha256 or "",
                "Cache-Control": "no-store",
            },
        )

    return app


app = create_app()
