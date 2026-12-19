"""FastAPI endpoints for Feishu Bitable sync, one-click batch generation, and local Windows bridge."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.errors import AppError
from app.models.feishu import FeishuGenerationQueueItem
from app.services import feishu_orchestrator as svc
from app.services.content_manager import safe_file

router = APIRouter(prefix="/api/feishu", tags=["feishu-sync"])


class SyncTriggerRequest(BaseModel):
    force_rerun: bool = False
    engine: str | None = Field(default=None, max_length=32)
    script_source: Literal["product_images", "reference_video"] = "product_images"


class GeneratePreviewRequest(BaseModel):
    refresh_from_feishu: bool = True


class GenerateSelectionItem(BaseModel):
    sync_record_id: str
    script_index: int = Field(ge=1, le=20)


class GenerateBatchRequest(BaseModel):
    selections: list[GenerateSelectionItem] | None = None
    include_already_generated: bool = False
    refresh_from_feishu: bool = True
    quality: dict[str, Any] | None = None
    width: int = Field(default=576, ge=256, le=3840)
    height: int = Field(default=1024, ge=256, le=3840)
    audio_mode: Literal["ambient_only", "mute", "auto", "reference_audio"] = "ambient_only"
    reference_video_mode: Literal["action_shot", "none", "combined"] = "action_shot"
    auto_tier_routing: bool = True
    color_grade_to_reference: bool = False


@router.get("/status")
def feishu_status(session: Session = Depends(get_db)):
    return svc.get_overview_status(session)


@router.post("/sync", status_code=201)
def trigger_sync(payload: SyncTriggerRequest, session: Session = Depends(get_db)):
    return svc.create_sync_job(
        session,
        force_rerun=payload.force_rerun,
        engine_override=payload.engine,
        script_source=payload.script_source,
    )


@router.post("/sync/{job_id}/cancel")
def cancel_sync(job_id: str, session: Session = Depends(get_db)):
    return svc.cancel_sync_job(session, job_id)


@router.post("/generate/preview")
def generate_preview(payload: GeneratePreviewRequest, session: Session = Depends(get_db)):
    items = svc.preview_generation_candidates(session, refresh_from_feishu=payload.refresh_from_feishu)
    return {"items": items, "total": len(items)}


@router.post("/generate", status_code=201)
def trigger_generate(payload: GenerateBatchRequest, request: Request, session: Session = Depends(get_db)):
    from app.services.global_task_control import release_global_pause_gate_only
    sels = [s.model_dump() for s in payload.selections] if payload.selections else None
    batch = svc.start_generation_batch(
        session,
        selections=sels,
        include_already_generated=payload.include_already_generated,
        refresh_from_feishu=payload.refresh_from_feishu,
        quality=payload.quality,
        width=payload.width,
        height=payload.height,
        audio_mode=payload.audio_mode,
        reference_video_mode=payload.reference_video_mode,
        auto_tier_routing=payload.auto_tier_routing,
        color_grade_to_reference=payload.color_grade_to_reference,
    )
    # Explicitly enqueueing new tasks lifts the global worker gate without resuming previously paused batches.
    release_global_pause_gate_only(request.app.state.settings, reason="feishu_batch_enqueued")
    return batch


@router.post("/batches/{batch_id}/cancel")
def cancel_batch(batch_id: str, session: Session = Depends(get_db)):
    return svc.cancel_generation_batch(session, batch_id)


@router.post("/batches/{batch_id}/redownload")
def redownload_batch(batch_id: str, session: Session = Depends(get_db)):
    return svc.trigger_batch_redownload(session, batch_id)


# --- Local Windows Bridge Endpoints ---

@router.post("/bridge/heartbeat")
def bridge_heartbeat(payload: dict[str, Any], session: Session = Depends(get_db)):
    return svc.record_bridge_heartbeat(session, payload)


@router.post("/bridge/token")
def bridge_token(session: Session = Depends(get_db)):
    return svc.mint_bridge_token(session)


@router.post("/bridge/claim-sync")
def bridge_claim_sync(session: Session = Depends(get_db)):
    claimed = svc.claim_next_sync_job(session)
    return {"claimed": claimed}


@router.post("/bridge/sync/{job_id}/progress")
def bridge_sync_progress(job_id: str, payload: dict[str, Any], session: Session = Depends(get_db)):
    return svc.update_sync_progress(session, job_id, payload)


@router.post("/bridge/sync/{job_id}/upload-media")
async def bridge_upload_media(
    job_id: str,
    request: Request,
    feishu_record_id: str = Form(...),
    product_name: str = Form(""),
    task_name: str = Form(""),
    local_video_path: str = Form(""),
    local_image_paths_json: str = Form("[]"),
    video: UploadFile | None = File(default=None),
    images: list[UploadFile] | None = File(default=None),
    session: Session = Depends(get_db),
):
    video_name = Path(video.filename or "reference.mp4").name if video else None
    video_bytes = await video.read() if video else None
    image_uploads: list[tuple[str, bytes]] = []
    for img in images or []:
        data = await img.read()
        if data:
            image_uploads.append((Path(img.filename or "image.png").name, data))
    try:
        local_img_paths = json.loads(local_image_paths_json) if local_image_paths_json else []
    except ValueError:
        local_img_paths = []
    return svc.ingest_record_media(
        session,
        request.app.state.settings,
        job_id,
        feishu_record_id=feishu_record_id,
        product_name=product_name,
        task_name=task_name,
        video_filename=video_name,
        video_bytes=video_bytes,
        image_uploads=image_uploads,
        local_video_path=local_video_path,
        local_image_paths=local_img_paths,
    )


@router.post("/bridge/sync/{job_id}/record-complete")
def bridge_record_complete(job_id: str, payload: dict[str, Any], session: Session = Depends(get_db)):
    return svc.complete_record_sync(session, job_id, payload)


@router.post("/bridge/sync/{job_id}/complete")
def bridge_sync_complete(job_id: str, payload: dict[str, Any], session: Session = Depends(get_db)):
    return svc.complete_sync_job(session, job_id, payload)


@router.post("/bridge/claim-download")
def bridge_claim_download(session: Session = Depends(get_db)):
    claimed = svc.claim_next_download_batch(session)
    return {"claimed": claimed}


@router.get("/bridge/download/{item_id}")
def bridge_download_item(item_id: str, request: Request, session: Session = Depends(get_db)):
    import hashlib
    item = session.get(FeishuGenerationQueueItem, item_id)
    if not item or not item.output_relative_path:
        raise AppError(404, "feishu_output_missing", "找不到该任务对应的成片文件")
    path = safe_file(request.app.state.settings.media_root, item.output_relative_path)
    if not path.is_file():
        raise AppError(404, "feishu_output_file_missing", "磁盘上未找到对应成片文件")
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1048576), b""):
            h.update(chunk)
    return FileResponse(
        path,
        media_type="video/mp4",
        filename=path.name,
        headers={"X-Content-SHA256": h.hexdigest()},
    )


@router.post("/bridge/download/{batch_id}/complete")
def bridge_download_complete(batch_id: str, payload: dict[str, Any], session: Session = Depends(get_db)):
    return svc.complete_download_batch(session, batch_id, payload)


@router.post("/bridge/qa/report")
def bridge_qa_report(payload: dict[str, Any], session: Session = Depends(get_db)):
    return svc.report_bridge_qa_result(session, payload)


@router.get("/bridge/item/{item_id}/product-ref-sheet")
def bridge_item_product_ref_sheet(item_id: str, request: Request, session: Session = Depends(get_db)):
    from io import BytesIO
    from fastapi.responses import Response
    from PIL import Image
    from app import models as m

    item = session.get(FeishuGenerationQueueItem, item_id)
    if not item or not item.sync_record_id:
        raise AppError(404, "feishu_item_not_found", "找不到对应的飞书任务")
    rec = session.get(m.FeishuSyncRecord, item.sync_record_id)
    if not rec:
        raise AppError(404, "feishu_record_not_found", "找不到对应的飞书同步记录")

    media_root = request.app.state.settings.media_root
    imgs: list[Image.Image] = []
    from app.services.product_scale import role
    frozen = session.scalar(select(m.ProjectProductBinding).where(
        m.ProjectProductBinding.project_id == item.project_id,
        m.ProjectProductBinding.product_id == rec.product_id)) if item.project_id else None
    photos = (frozen.snapshot_json or {}).get("images", []) if frozen else []
    priority = {"palm": 0, "dimensions": 1, "identity": 2, "group": 3}
    ordered = sorted(photos, key=lambda im: priority.get(role(im), 4))
    for pid in ([i["id"] for i in ordered] or rec.product_image_ids_json or [])[:3]:
        pimg = session.get(m.ProductImage, pid)
        if not pimg:
            continue
        asset = session.get(m.ScreenplayInputAsset, pimg.asset_id) if pimg.asset_id else None
        rel = (asset.relative_path if asset else None) or pimg.thumbnail_relative_path
        if not rel:
            continue
        fpath = safe_file(media_root, rel)
        if not fpath.is_file():
            continue
        try:
            im = Image.open(fpath).convert("RGB")
            im.thumbnail((360, 360))
            imgs.append(im)
        except Exception:
            continue
    if not imgs:
        raise AppError(404, "feishu_product_images_missing", "未找到产品参考图")

    pad = 8
    total_w = sum(im.width for im in imgs) + pad * (len(imgs) + 1)
    max_h = max(im.height for im in imgs) + pad * 2
    canvas = Image.new("RGB", (total_w, max_h), (255, 255, 255))
    x = pad
    for im in imgs:
        y = (max_h - im.height) // 2
        canvas.paste(im, (x, y))
        x += im.width + pad
    buf = BytesIO()
    canvas.save(buf, format="JPEG", quality=85)
    return Response(content=buf.getvalue(), media_type="image/jpeg")
@router.post("/bridge/script-parse-prepare")
def bridge_script_parse_prepare(payload: dict[str, Any], session: Session = Depends(get_db)):
    from dataclasses import asdict
    from app.services.script_normalizer import (
        build_atomic_classification_messages,
        compute_raw_script_sha256,
        detect_unparsed_multishot_risk,
        get_cached_parse,
        inspect_script_preview,
        normalize_raw_text,
        segment_script_atoms,
    )
    from app.services.parser import DeterministicScriptParser

    raw_text = normalize_raw_text(str(payload.get("raw_text") or ""))
    if not raw_text:
        return {"needs_llm": False, "cached": False, "preview": {"parse_status": "empty", "parsed_shot_count": 0}}

    raw_hash = compute_raw_script_sha256(raw_text)
    det = DeterministicScriptParser().parse(raw_text, max_shot_seconds=8.0, target_subshot_seconds=5.0)
    is_risky, reasons = detect_unparsed_multishot_risk(raw_text, det)
    if not is_risky:
        return {
            "needs_llm": False,
            "cached": False,
            "raw_script_sha256": raw_hash,
            "preview": inspect_script_preview(session, raw_text),
        }

    cached = get_cached_parse(session, raw_text)
    if cached:
        return {
            "needs_llm": False,
            "cached": True,
            "cache_key": cached.cache_key,
            "raw_script_sha256": raw_hash,
            "preview": inspect_script_preview(session, raw_text),
        }

    segments = segment_script_atoms(raw_text)
    messages = build_atomic_classification_messages(segments)
    return {
        "needs_llm": True,
        "cached": False,
        "raw_script_sha256": raw_hash,
        "reasons": reasons,
        "segment_count": len(segments),
        "segments": [asdict(s) for s in segments],
        "messages": messages,
    }


@router.get("/bridge/script-parse-cache/{raw_sha256}")
def bridge_get_script_parse_cache(raw_sha256: str, session: Session = Depends(get_db)):
    from sqlalchemy import select
    from app.models.script_cache import ScriptParseCache
    from app.services.script_normalizer import SCHEMA_VERSION, SEGMENTER_VERSION

    row = session.scalar(
        select(ScriptParseCache)
        .where(
            ScriptParseCache.raw_script_sha256 == raw_sha256,
            ScriptParseCache.status == "ready",
            ScriptParseCache.segmenter_version == SEGMENTER_VERSION,
            ScriptParseCache.schema_version == SCHEMA_VERSION,
        )
        .order_by(ScriptParseCache.updated_at.desc())
        .limit(1)
    )
    if not row:
        return {"found": False}
    return {
        "found": True,
        "cache_key": row.cache_key,
        "parse_mode": row.parse_mode,
        "shot_count": row.shot_count,
        "total_duration_seconds": row.total_duration_seconds,
        "warnings": list(row.warnings_json or []),
    }


@router.post("/bridge/script-parse-cache")
def bridge_upsert_script_parse_cache(payload: dict[str, Any], session: Session = Depends(get_db)):
    from app.services.script_normalizer import (
        ScriptParseGuardError,
        compute_parse_cache_key,
        normalize_raw_text,
        segment_script_atoms,
        upsert_cached_parse,
        validate_and_reconstruct_from_plan,
    )

    raw_text = normalize_raw_text(str(payload.get("raw_text") or ""))
    if not raw_text:
        raise AppError(422, "empty_script", "脚本文本为空")
    model_id = str(payload.get("model_id") or "qwen-plus").strip()
    plan = payload.get("plan")
    if not isinstance(plan, dict):
        raise AppError(422, "invalid_plan", "缺少合法的原子块分类 plan JSON")

    segments = segment_script_atoms(raw_text)
    try:
        reconstructed = validate_and_reconstruct_from_plan(
            raw_text,
            segments,
            plan,
            max_shot_seconds=8.0,
            target_subshot_seconds=5.0,
            model_id=model_id,
        )
    except ScriptParseGuardError as exc:
        raise AppError(422, exc.code, exc.message, exc.details) from exc

    ck = compute_parse_cache_key(raw_text, model_id=model_id)
    row = upsert_cached_parse(
        session,
        raw_text=raw_text,
        normalized_parsed=reconstructed,
        model_id=model_id,
        parse_mode="llm_atomic",
        status="ready",
        cache_key=ck,
    )
    session.commit()
    return {
        "ok": True,
        "cache_key": row.cache_key,
        "raw_script_sha256": row.raw_script_sha256,
        "shot_count": row.shot_count,
        "total_duration_seconds": row.total_duration_seconds,
        "warnings": list(row.warnings_json or []),
    }
