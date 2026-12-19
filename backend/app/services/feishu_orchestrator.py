"""Orchestrator for Feishu Bitable sync, local bridge coordination, and serial batch video generation."""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import models as m
from app.core.errors import AppError
from app.core.secrets import reveal
from app.models.entities import utcnow
from app.models.feishu import (
    FeishuBridgeHeartbeat,
    FeishuGenerationBatch,
    FeishuGenerationQueueItem,
    FeishuRepairItem,
    FeishuSyncJob,
    FeishuSyncRecord,
)
from app.services.feishu_client import (
    DEFAULT_COLUMN_MAPPING,
    DEFAULT_FEISHU_API_BASE,
    DEFAULT_FEISHU_BITABLE_URL,
    FeishuClient,
    extract_cell_text,
    parse_feishu_bitable_url,
    resolve_column_names,
    script_column_names,
)

logger = logging.getLogger(__name__)

BRIDGE_ONLINE_TTL_SECONDS = 60
TERMINAL_SYNC_STATUSES = {"completed", "failed", "cancelled"}
TERMINAL_BATCH_STATUSES = {"archived", "failed", "cancelled"}
_WRR_NORMAL_STREAK = 0
TERMINAL_ITEM_STATUSES = {"completed", "failed", "cancelled"}


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalized_feishu_config(service: m.AIService) -> dict[str, Any]:
    opts = dict(service.settings_json or {})
    bitable_url = str(opts.get("bitable_url") or DEFAULT_FEISHU_BITABLE_URL).strip()
    parsed = parse_feishu_bitable_url(bitable_url)
    app_token = str(opts.get("app_token") or parsed["app_token"]).strip()
    table_id = str(opts.get("table_id") or parsed["table_id"]).strip()
    view_id = str(opts.get("view_id") or parsed["view_id"]).strip()
    engine = str(opts.get("analysis_engine") or "codex").strip().lower()
    if engine not in {"antigravity", "codex", "gemini_web"}:
        engine = "codex"
    try:
        script_count = max(1, min(20, int(opts.get("script_count") or 5)))
    except (TypeError, ValueError):
        script_count = 5
    return {
        "service_id": service.id,
        "service_name": service.name,
        "api_base_url": (service.base_url or DEFAULT_FEISHU_API_BASE).rstrip("/"),
        "app_id": str(opts.get("app_id") or "").strip(),
        "bitable_url": bitable_url,
        "app_token": app_token,
        "table_id": table_id,
        "view_id": view_id,
        "col_product_name": str(opts.get("col_product_name") or DEFAULT_COLUMN_MAPPING["col_product_name"]).strip(),
        "col_reference_video": str(opts.get("col_reference_video") or DEFAULT_COLUMN_MAPPING["col_reference_video"]).strip(),
        "col_reference_image": str(opts.get("col_reference_image") or DEFAULT_COLUMN_MAPPING["col_reference_image"]).strip(),
        "col_task_name": str(opts.get("col_task_name") or DEFAULT_COLUMN_MAPPING["col_task_name"]).strip(),
        "col_script_start": str(opts.get("col_script_start") or DEFAULT_COLUMN_MAPPING["col_script_start"]).strip(),
        "analysis_engine": engine,
        "gemini_web_url": str(opts.get("gemini_web_url") or "").strip(),
        "analysis_prompt": str(opts.get("analysis_prompt") or "").strip(),
        "replicate_prompt": str(opts.get("replicate_prompt") or "").strip(),
        "script_count": script_count,
        "local_sync_dir": str(opts.get("local_sync_dir") or r"E:\feishu_sync").strip(),
        "local_archive_dir": str(opts.get("local_archive_dir") or r"E:\vast视频").strip(),
    }


def get_active_feishu_service(session: Session) -> tuple[m.AIService, dict[str, Any], str]:
    rows = list(
        session.scalars(
            select(m.AIService)
            .where(m.AIService.module == "feishu_sync", m.AIService.enabled.is_(True))
            .order_by(m.AIService.is_default.desc(), m.AIService.created_at.desc())
        )
    )
    if not rows:
        raise AppError(404, "feishu_service_not_configured", "请先在「系统设置 → 服务档案」中添加并启用飞书多维表格同步配置")
    service = rows[0]
    cfg = normalized_feishu_config(service)
    secret = reveal(service.encrypted_secret) if service.encrypted_secret else ""
    if not cfg["app_id"] or not secret:
        raise AppError(422, "feishu_credentials_missing", "飞书配置缺少 App ID 或 App Secret，请在系统设置补全后重试")
    if not cfg["app_token"] or not cfg["table_id"]:
        raise AppError(422, "feishu_table_missing", "飞书多维表格链接无效，请填写包含 base/{app_token}?table={table_id} 的完整地址")
    return service, cfg, secret


def bridge_status(session: Session) -> dict[str, Any]:
    hb = session.get(FeishuBridgeHeartbeat, "default")
    if not hb:
        return {
            "online": False,
            "hostname": "",
            "sync_dir": r"E:\feishu_sync",
            "archive_dir": r"E:\vast视频",
            "available_engines": [],
            "rea_video_ready": False,
            "last_seen_at": None,
            "meta": {},
        }
    seen = _as_utc(hb.last_seen_at)
    online = bool(seen and (utcnow() - seen) <= timedelta(seconds=BRIDGE_ONLINE_TTL_SECONDS))
    return {
        "online": online,
        "hostname": hb.hostname,
        "sync_dir": hb.sync_dir,
        "archive_dir": hb.archive_dir,
        "available_engines": list(hb.available_engines_json or []),
        "rea_video_ready": bool(hb.rea_video_ready),
        "last_seen_at": seen.isoformat() if seen else None,
        "meta": dict(hb.meta_json or {}),
    }


def record_bridge_heartbeat(session: Session, payload: dict[str, Any]) -> dict[str, Any]:
    hb = session.get(FeishuBridgeHeartbeat, "default")
    if not hb:
        hb = FeishuBridgeHeartbeat(id="default")
        session.add(hb)
    hb.hostname = str(payload.get("hostname") or "")[:160]
    hb.sync_dir = str(payload.get("sync_dir") or r"E:\feishu_sync")[:500]
    hb.archive_dir = str(payload.get("archive_dir") or r"E:\vast视频")[:500]
    hb.available_engines_json = [str(x) for x in (payload.get("available_engines") or [])][:10]
    hb.rea_video_ready = bool(payload.get("rea_video_ready"))
    hb.meta_json = dict(payload.get("meta") or {})
    hb.last_seen_at = utcnow()
    session.commit()
    return bridge_status(session)


def sync_job_dto(job: FeishuSyncJob) -> dict[str, Any]:
    return {
        "id": job.id,
        "service_id": job.service_id,
        "status": job.status,
        "engine": job.engine,
        "force_rerun": bool(job.force_rerun),
        "config": dict(job.config_snapshot_json or {}),
        "progress": dict(job.progress_json or {}),
        "error_message": job.error_message,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
    }


def sync_record_dto(rec: FeishuSyncRecord) -> dict[str, Any]:
    return {
        "id": rec.id,
        "feishu_app_token": rec.feishu_app_token,
        "feishu_table_id": rec.feishu_table_id,
        "feishu_record_id": rec.feishu_record_id,
        "product_name": rec.product_name,
        "task_name": rec.task_name,
        "reference_video_id": rec.reference_video_id,
        "reference_video_local_path": rec.reference_video_local_path,
        "product_id": rec.product_id,
        "product_image_ids": list(rec.product_image_ids_json or []),
        "reference_image_local_paths": list(rec.reference_image_local_paths_json or []),
        "scripts": list(rec.scripts_json or []),
        "analysis_summary": rec.analysis_summary,
        "engine_used": rec.engine_used,
        "sync_status": rec.sync_status,
        "error_message": rec.error_message,
        "updated_at": rec.updated_at.isoformat() if rec.updated_at else None,
    }


def queue_item_dto(item: FeishuGenerationQueueItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "batch_id": item.batch_id,
        "sync_record_id": item.sync_record_id,
        "feishu_record_id": item.feishu_record_id,
        "product_name": item.product_name,
        "task_name": item.task_name,
        "script_index": item.script_index,
        "script_column": item.script_column,
        "script_preview": (item.script_text or "")[:160],
        "project_id": item.project_id,
        "studio_run_id": item.studio_run_id,
        "status": item.status,
        "output_relative_path": item.output_relative_path,
        "archived_local_path": item.archived_local_path,
        "error_message": item.error_message,
        "order_index": item.order_index,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }


def batch_dto(session: Session, batch: FeishuGenerationBatch) -> dict[str, Any]:
    items = list(
        session.scalars(
            select(FeishuGenerationQueueItem)
            .where(FeishuGenerationQueueItem.batch_id == batch.id)
            .order_by(FeishuGenerationQueueItem.order_index, FeishuGenerationQueueItem.created_at)
        )
    )
    archived_items = sum(1 for x in items if x.archived_local_path)
    return {
        "id": batch.id,
        "status": batch.status,
        "archive_dir": batch.archive_dir,
        "total_items": batch.total_items,
        "completed_items": batch.completed_items,
        "archived_items": archived_items,
        "failed_items": batch.failed_items,
        "options": dict(batch.options_json or {}),
        "download_report": dict(batch.download_report_json or {}),
        "error_message": batch.error_message,
        "items": [queue_item_dto(x) for x in items],
        "created_at": batch.created_at.isoformat() if batch.created_at else None,
        "updated_at": batch.updated_at.isoformat() if batch.updated_at else None,
        "finished_at": batch.finished_at.isoformat() if batch.finished_at else None,
    }


def get_overview_status(session: Session) -> dict[str, Any]:
    service_info = None
    try:
        service, cfg, _ = get_active_feishu_service(session)
        service_info = {
            "configured": True,
            "service_id": service.id,
            "name": service.name,
            "bitable_url": cfg["bitable_url"],
            "app_token": cfg["app_token"],
            "table_id": cfg["table_id"],
            "view_id": cfg["view_id"],
            "analysis_engine": cfg["analysis_engine"],
            "gemini_web_url": cfg["gemini_web_url"],
            "script_count": cfg["script_count"],
            "analysis_prompt": cfg["analysis_prompt"],
            "replicate_prompt": cfg["replicate_prompt"],
            "local_sync_dir": cfg["local_sync_dir"],
            "local_archive_dir": cfg["local_archive_dir"],
            "columns": {
                "col_product_name": cfg["col_product_name"],
                "col_reference_video": cfg["col_reference_video"],
                "col_reference_image": cfg["col_reference_image"],
                "col_task_name": cfg["col_task_name"],
                "col_script_start": cfg["col_script_start"],
            },
        }
    except AppError as exc:
        service_info = {"configured": False, "error": exc.message}

    latest_sync = session.scalar(select(FeishuSyncJob).order_by(FeishuSyncJob.created_at.desc()).limit(1))
    records = list(session.scalars(select(FeishuSyncRecord).order_by(FeishuSyncRecord.updated_at.desc()).limit(50)))
    batches = list(session.scalars(select(FeishuGenerationBatch).order_by(FeishuGenerationBatch.created_at.desc()).limit(10)))
    return {
        "service": service_info,
        "bridge": bridge_status(session),
        "latest_sync_job": sync_job_dto(latest_sync) if latest_sync else None,
        "records": [sync_record_dto(r) for r in records],
        "batches": [batch_dto(session, b) for b in batches],
    }


def create_sync_job(
    session: Session,
    *,
    force_rerun: bool = False,
    engine_override: str | None = None,
    script_source: str = "product_images",
) -> dict[str, Any]:
    service, cfg, _ = get_active_feishu_service(session)
    active = session.scalar(
        select(FeishuSyncJob)
        .where(FeishuSyncJob.status.in_(["queued", "claimed", "downloading", "analyzing", "writing_feishu"]))
        .order_by(FeishuSyncJob.created_at.desc())
        .limit(1)
    )
    if active:
        return sync_job_dto(active)
    engine = (engine_override or cfg["analysis_engine"] or "codex").strip().lower()
    if engine not in {"antigravity", "codex", "gemini_web"}:
        engine = cfg["analysis_engine"]
    if engine == "gemini_web" and not str(cfg.get("gemini_web_url") or "").strip():
        raise AppError(422, "gemini_web_url_required", "请先在「系统设置 → 飞书多维表格同步」中填写 Gemini 网页对话链接")
    source = script_source if script_source in {"product_images", "reference_video"} else "product_images"
    # The bridge reads `analysis_prompt`; pick the prompt that matches the chosen script source.
    prompt = cfg.get("replicate_prompt", "") if source == "reference_video" else cfg["analysis_prompt"]
    snapshot = {**cfg, "analysis_engine": engine, "script_source": source, "analysis_prompt": prompt}
    job = FeishuSyncJob(
        service_id=service.id,
        status="queued",
        engine=engine,
        force_rerun=bool(force_rerun),
        config_snapshot_json=snapshot,
        progress_json={
            "total_records": 0,
            "processed_records": 0,
            "current_stage": "等待本机桥接守护程序认领任务…",
            "logs": [f"[{utcnow().strftime('%H:%M:%S')}] 已创建飞书同步任务（引擎：{engine}），等待本机桥接执行"],
        },
    )
    session.add(job)
    session.commit()
    return sync_job_dto(job)


def cancel_sync_job(session: Session, job_id: str) -> dict[str, Any]:
    job = session.get(FeishuSyncJob, job_id)
    if not job:
        raise AppError(404, "feishu_sync_job_missing", "飞书同步任务不存在")
    if job.status not in TERMINAL_SYNC_STATUSES:
        job.status = "cancelled"
        job.finished_at = utcnow()
        job.error_message = "用户手动取消"
        session.commit()
    return sync_job_dto(job)


def mint_bridge_token(session: Session) -> dict[str, Any]:
    _, cfg, secret = get_active_feishu_service(session)
    client = FeishuClient(cfg["app_id"], secret, base_url=cfg["api_base_url"])
    token = client.get_tenant_access_token(force_refresh=True)
    return {
        "tenant_access_token": token,
        "api_base_url": cfg["api_base_url"],
        "app_token": cfg["app_token"],
        "table_id": cfg["table_id"],
        "view_id": cfg["view_id"],
    }


SYNC_HEARTBEAT_STALE_SECONDS = 180


def claim_next_sync_job(session: Session) -> dict[str, Any] | None:
    from datetime import timedelta
    stale_cutoff = utcnow() - timedelta(seconds=SYNC_HEARTBEAT_STALE_SECONDS)
    stale_jobs = list(
        session.scalars(
            select(FeishuSyncJob)
            .where(
                FeishuSyncJob.status.in_(["claimed", "downloading", "analyzing", "writing_feishu"]),
                FeishuSyncJob.updated_at < stale_cutoff,
            )
        )
    )
    for sj in stale_jobs:
        sj.status = "queued"
        prog = dict(sj.progress_json or {})
        logs = list(prog.get("logs") or [])
        logs.append(f"[{utcnow().strftime('%H:%M:%S')}] 检测到本机桥接心跳超时（>{SYNC_HEARTBEAT_STALE_SECONDS}s），已自动释放任务等待断点续领")
        prog["logs"] = logs[-120:]
        prog["current_stage"] = "桥接断线超时，等待重新认领续传…"
        sj.progress_json = prog
    if stale_jobs:
        session.commit()

    job = session.scalar(
        select(FeishuSyncJob)
        .where(FeishuSyncJob.status == "queued")
        .order_by(FeishuSyncJob.created_at.asc())
        .limit(1)
    )
    if not job:
        return None
    _, cfg, secret = get_active_feishu_service(session)
    client = FeishuClient(cfg["app_id"], secret, base_url=cfg["api_base_url"])
    token = client.get_tenant_access_token(force_refresh=True)
    job.status = "claimed"
    prog = dict(job.progress_json or {})
    logs = list(prog.get("logs") or [])
    logs.append(f"[{utcnow().strftime('%H:%M:%S')}] 本机桥接已认领任务，开始拉取飞书表格并落盘至 {cfg['local_sync_dir']}")
    prog["current_stage"] = "本机桥接已认领，正在连接飞书…"
    prog["logs"] = logs[-80:]
    job.progress_json = prog
    session.commit()
    return {
        "job": sync_job_dto(job),
        "tenant_access_token": token,
        "api_base_url": cfg["api_base_url"],
    }


def update_sync_progress(session: Session, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    job = session.get(FeishuSyncJob, job_id)
    if not job:
        raise AppError(404, "feishu_sync_job_missing", "飞书同步任务不存在")
    fresh_token: str | None = None
    if payload.get("refresh_token"):
        _, cfg, secret = get_active_feishu_service(session)
        client = FeishuClient(cfg["app_id"], secret, base_url=cfg["api_base_url"])
        fresh_token = client.get_tenant_access_token(force_refresh=True)
    if job.status in ("cancelled", "paused"):
        dto = sync_job_dto(job)
        if fresh_token:
            dto["tenant_access_token"] = fresh_token
        return dto
    if payload.get("status"):
        job.status = str(payload["status"])
    prog = dict(job.progress_json or {})
    for key in ("total_records", "processed_records", "current_record_id", "current_stage"):
        if key in payload and payload[key] is not None:
            prog[key] = payload[key]
    if payload.get("log"):
        logs = list(prog.get("logs") or [])
        logs.append(f"[{utcnow().strftime('%H:%M:%S')}] {payload['log']}")
        prog["logs"] = logs[-120:]
    job.progress_json = prog
    job.updated_at = utcnow()
    session.commit()
    dto = sync_job_dto(job)
    if fresh_token:
        dto["tenant_access_token"] = fresh_token
    return dto


def ingest_record_media(
    session: Session,
    settings,
    job_id: str,
    *,
    feishu_record_id: str,
    product_name: str,
    task_name: str,
    video_filename: str | None,
    video_bytes: bytes | None,
    image_uploads: list[tuple[str, bytes]],
    local_video_path: str = "",
    local_image_paths: list[str] | None = None,
) -> dict[str, Any]:
    from app.schemas_product_library import ProductCreate
    from app.services import product_library as pl_service
    from app.services import reference_video_analysis as rv_service

    job = session.get(FeishuSyncJob, job_id)
    if not job:
        raise AppError(404, "feishu_sync_job_missing", "飞书同步任务不存在")
    cfg = dict(job.config_snapshot_json or {})
    app_token = str(cfg.get("app_token") or "")
    table_id = str(cfg.get("table_id") or "")

    rec = session.scalar(
        select(FeishuSyncRecord).where(
            FeishuSyncRecord.feishu_app_token == app_token,
            FeishuSyncRecord.feishu_table_id == table_id,
            FeishuSyncRecord.feishu_record_id == feishu_record_id,
        )
    )
    if not rec:
        rec = FeishuSyncRecord(
            feishu_app_token=app_token,
            feishu_table_id=table_id,
            feishu_record_id=feishu_record_id,
        )
        session.add(rec)
        session.flush()

    rec.product_name = (product_name or rec.product_name or "未命名产品").strip()[:240]
    rec.task_name = (task_name or rec.task_name or rec.product_name).strip()[:240]
    rec.last_sync_job_id = job.id
    if local_video_path:
        rec.reference_video_local_path = local_video_path
    if local_image_paths is not None:
        rec.reference_image_local_paths_json = list(local_image_paths)

    if video_bytes and video_filename:
        rv, _reused = rv_service.import_video(
            session,
            settings,
            video_filename,
            video_bytes,
            name=f"{rec.product_name}-{rec.task_name}"[:120],
            category="feishu_sync",
            source_note=f"Feishu record {feishu_record_id}",
            usage_scope="motion_reference",
            commit=False,
        )
        rec.reference_video_id = rv.id
        rec.reference_video_sha256 = rv.sha256

    if image_uploads:
        product = session.get(m.Product, rec.product_id) if rec.product_id else None
        if not product:
            product = session.scalar(
                select(m.Product).where(m.Product.name == rec.product_name, m.Product.state == "active").limit(1)
            )
        if not product:
            product_dto = pl_service.create_product(
                session,
                ProductCreate(name=rec.product_name[:120], category="feishu_sync", notes=f"飞书同步自动建档 ({feishu_record_id})"),
            )
            product = session.get(m.Product, product_dto["id"])
        rec_id = rec.id
        product_id = product.id
        rec.product_id = product_id
        session.commit()
        existing_imgs = list(session.scalars(select(m.ProductImage).where(m.ProductImage.product_id == product_id)))
        by_sha = {}
        for img in existing_imgs:
            asset = session.get(m.ScreenplayInputAsset, img.asset_id) if img.asset_id else None
            if asset and asset.sha256:
                by_sha[asset.sha256] = img.id
        image_ids: list[str] = []
        import hashlib
        for idx, (fname, data) in enumerate(image_uploads):
            if not data:
                continue
            sha = hashlib.sha256(data).hexdigest()
            if sha in by_sha:
                image_ids.append(by_sha[sha])
            else:
                purpose = "front" if idx == 0 else "detail"
                from app.services.product_scale import attachment_role
                hint = attachment_role(fname)
                notes = f"飞书参考图 #{idx+1}"
                if hint:
                    purpose, label = hint
                    notes += f" [用途={label}]"
                created = pl_service.add_image(session, settings, product_id, fname, data, purpose=purpose, notes=notes)
                created_obj = created[0] if isinstance(created, tuple) else created
                img_id = created_obj["id"] if isinstance(created_obj, dict) else created_obj.id
                by_sha[sha] = img_id
                image_ids.append(img_id)
        rec = session.get(FeishuSyncRecord, rec_id)
        if image_ids and rec is not None:
            rec.product_image_ids_json = list(dict.fromkeys(image_ids))

    rec.sync_status = "media_synced"
    session.commit()
    return sync_record_dto(rec)


def complete_record_sync(session: Session, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    job = session.get(FeishuSyncJob, job_id)
    if not job:
        raise AppError(404, "feishu_sync_job_missing", "飞书同步任务不存在")
    cfg = dict(job.config_snapshot_json or {})
    app_token = str(cfg.get("app_token") or "")
    table_id = str(cfg.get("table_id") or "")
    feishu_record_id = str(payload.get("feishu_record_id") or "").strip()
    if not feishu_record_id:
        raise AppError(422, "feishu_record_id_required", "缺少 feishu_record_id")

    rec = session.scalar(
        select(FeishuSyncRecord).where(
            FeishuSyncRecord.feishu_app_token == app_token,
            FeishuSyncRecord.feishu_table_id == table_id,
            FeishuSyncRecord.feishu_record_id == feishu_record_id,
        )
    )
    if not rec:
        rec = FeishuSyncRecord(
            feishu_app_token=app_token,
            feishu_table_id=table_id,
            feishu_record_id=feishu_record_id,
            product_name=str(payload.get("product_name") or "未命名产品")[:240],
            task_name=str(payload.get("task_name") or "")[:240],
            last_sync_job_id=job.id,
        )
        session.add(rec)

    if payload.get("product_name"):
        rec.product_name = str(payload["product_name"])[:240]
    if payload.get("task_name"):
        rec.task_name = str(payload["task_name"])[:240]
    if payload.get("scripts") is not None:
        rec.scripts_json = list(payload["scripts"])
    if payload.get("analysis_summary") is not None:
        rec.analysis_summary = str(payload["analysis_summary"])
    if payload.get("engine_used"):
        rec.engine_used = str(payload["engine_used"])[:32]
    rec.sync_status = str(payload.get("sync_status") or "written_back")
    rec.error_message = payload.get("error_message")
    rec.last_sync_job_id = job.id
    session.flush()

    # If a scoped 75-video `起号视频` batch is actively running with `qihao75_auto_append_synced=True`,
    # automatically append newly synced `起号视频1..75` rows so all 75 stream into the batch seamlessly.
    from app.services.qihao_full_audio import is_scoped_qihao75_record
    if is_scoped_qihao75_record(rec) and rec.scripts_json:
        active_qihao_batches = [
            b
            for b in session.scalars(
                select(FeishuGenerationBatch)
                .where(FeishuGenerationBatch.status.in_(["queued", "running"]))
                .order_by(FeishuGenerationBatch.created_at.desc())
            )
            if bool((b.options_json or {}).get("qihao75_auto_append_synced"))
        ]
        if active_qihao_batches:
            target_b = active_qihao_batches[0]
            existing_items = list(
                session.scalars(
                    select(FeishuGenerationQueueItem).where(FeishuGenerationQueueItem.batch_id == target_b.id)
                )
            )
            existing_pairs = {(it.sync_record_id, it.script_index) for it in existing_items}
            next_order = max((int(it.order_index or 0) for it in existing_items), default=0)
            added = 0
            for entry in rec.scripts_json or []:
                s_idx = int(entry.get("index") or 1)
                s_text = str(entry.get("text") or "").strip()
                if not s_text or (rec.id, s_idx) in existing_pairs:
                    continue
                next_order += 1
                s_col = str(entry.get("column") or f"脚本{s_idx}")
                session.add(
                    FeishuGenerationQueueItem(
                        batch_id=target_b.id,
                        sync_record_id=rec.id,
                        feishu_record_id=rec.feishu_record_id,
                        product_name=rec.product_name or "未命名产品",
                        task_name=rec.task_name or rec.product_name or rec.feishu_record_id,
                        script_index=s_idx,
                        script_column=s_col,
                        script_text=s_text,
                        status="queued",
                        order_index=next_order,
                    )
                )
                existing_pairs.add((rec.id, s_idx))
                added += 1
            if added:
                target_b.total_items = int(target_b.total_items or 0) + added

    session.commit()
    return sync_record_dto(rec)


def complete_sync_job(session: Session, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    job = session.get(FeishuSyncJob, job_id)
    if not job:
        raise AppError(404, "feishu_sync_job_missing", "飞书同步任务不存在")
    ok = bool(payload.get("ok", True))
    job.status = "completed" if ok else "failed"
    job.error_message = None if ok else str(payload.get("error_message") or "飞书同步失败")
    job.finished_at = utcnow()
    prog = dict(job.progress_json or {})
    prog["current_stage"] = "同步完成，脚本已回写飞书" if ok else f"同步失败：{job.error_message}"
    if payload.get("processed_records") is not None:
        prog["processed_records"] = payload["processed_records"]
    if payload.get("total_records") is not None:
        prog["total_records"] = payload["total_records"]
    if payload.get("log"):
        logs = list(prog.get("logs") or [])
        logs.append(f"[{utcnow().strftime('%H:%M:%S')}] {payload['log']}")
        prog["logs"] = logs[-120:]
    job.progress_json = prog
    session.commit()
    return sync_job_dto(job)


def refresh_scripts_from_feishu(session: Session) -> list[dict[str, Any]]:
    """Pull latest script columns from Feishu so manual edits in Bitable are respected before generating."""
    _, cfg, secret = get_active_feishu_service(session)
    client = FeishuClient(cfg["app_id"], secret, base_url=cfg["api_base_url"])
    fields = client.list_fields(cfg["app_token"], cfg["table_id"], cfg["view_id"] or None)
    cols = resolve_column_names(fields, cfg)
    script_cols = script_column_names(cols["col_script_start"], cfg["script_count"])
    feishu_rows = client.list_records(cfg["app_token"], cfg["table_id"], cfg["view_id"] or None)

    by_rid = {
        rec.feishu_record_id: rec
        for rec in session.scalars(
            select(FeishuSyncRecord).where(
                FeishuSyncRecord.feishu_app_token == cfg["app_token"],
                FeishuSyncRecord.feishu_table_id == cfg["table_id"],
            )
        )
    }

    for row in feishu_rows:
        rid = str(row.get("record_id") or "")
        rec = by_rid.get(rid)
        if not rec:
            continue
        fdict = row.get("fields") or {}
        prod = extract_cell_text(fdict.get(cols["col_product_name"]))
        tname = extract_cell_text(fdict.get(cols["col_task_name"]))
        if prod:
            rec.product_name = prod[:240]
        if tname:
            rec.task_name = tname[:240]
        updated_scripts: list[dict[str, Any]] = []
        for idx, col_name in enumerate(script_cols, start=1):
            text = extract_cell_text(fdict.get(col_name))
            if text:
                updated_scripts.append({"index": idx, "column": col_name, "text": text})
        if updated_scripts:
            rec.scripts_json = updated_scripts
    session.commit()
    return preview_generation_candidates(session, refresh_from_feishu=False)


def preview_generation_candidates(session: Session, *, refresh_from_feishu: bool = True) -> list[dict[str, Any]]:
    if refresh_from_feishu:
        try:
            return refresh_scripts_from_feishu(session)
        except Exception as exc:
            logger.warning("Could not refresh scripts from Feishu live, falling back to cached DB records: %s", exc)

    records = list(session.scalars(select(FeishuSyncRecord).order_by(FeishuSyncRecord.updated_at.desc())))
    done_pairs: dict[tuple[str, int], str] = {}
    for item in session.scalars(
        select(FeishuGenerationQueueItem).where(FeishuGenerationQueueItem.status.in_(["queued", "preparing", "running", "completed"]))
    ):
        if item.project_id:
            done_pairs[(item.sync_record_id, item.script_index)] = item.project_id

    candidates: list[dict[str, Any]] = []
    for rec in records:
        for script_entry in rec.scripts_json or []:
            text = str(script_entry.get("text") or "").strip()
            if not text:
                continue
            s_idx = int(script_entry.get("index") or 1)
            s_col = str(script_entry.get("column") or f"脚本{s_idx}")
            existing_pid = done_pairs.get((rec.id, s_idx))
            from app.services.script_normalizer import inspect_script_preview
            parse_info = inspect_script_preview(session, text)
            candidates.append({
                "sync_record_id": rec.id,
                "feishu_record_id": rec.feishu_record_id,
                "product_name": rec.product_name or "未命名产品",
                "task_name": rec.task_name or rec.product_name or rec.feishu_record_id,
                "script_index": s_idx,
                "script_column": s_col,
                "script_preview": text[:160],
                "script_length": len(text),
                "has_reference_video": bool(rec.reference_video_id),
                "reference_image_count": len(rec.product_image_ids_json or []),
                "already_generated": bool(existing_pid),
                "existing_project_id": existing_pid,
                **parse_info,
            })
    return candidates


def start_generation_batch(
    session: Session,
    *,
    selections: list[dict[str, Any]] | None = None,
    include_already_generated: bool = False,
    refresh_from_feishu: bool = True,
    quality: dict[str, Any] | None = None,
    width: int = 576,
    height: int = 1024,
    audio_mode: str = "ambient_only",
    reference_video_mode: str = "action_shot",
    auto_tier_routing: bool = True,
    color_grade_to_reference: bool = False,
) -> dict[str, Any]:
    archive_dir = r"E:\vast视频"
    try:
        _, cfg, _ = get_active_feishu_service(session)
        archive_dir = cfg["local_archive_dir"] or archive_dir
    except AppError:
        pass

    if refresh_from_feishu:
        try:
            refresh_scripts_from_feishu(session)
        except Exception as exc:
            logger.warning("Pre-generate Feishu refresh skipped: %s", exc)

    records_by_id = {r.id: r for r in session.scalars(select(FeishuSyncRecord))}
    already_done = {
        (item.sync_record_id, item.script_index)
        for item in session.scalars(
            select(FeishuGenerationQueueItem).where(FeishuGenerationQueueItem.status.in_(["queued", "preparing", "running", "completed"]))
        )
    }

    chosen: list[tuple[FeishuSyncRecord, dict[str, Any]]] = []
    if selections:
        for sel in selections:
            rec = records_by_id.get(str(sel.get("sync_record_id") or ""))
            s_idx = int(sel.get("script_index") or 0)
            if not rec:
                continue
            for entry in rec.scripts_json or []:
                if int(entry.get("index") or 0) == s_idx and str(entry.get("text") or "").strip():
                    chosen.append((rec, entry))
                    break
    else:
        for rec in sorted(records_by_id.values(), key=lambda x: x.created_at):
            for entry in rec.scripts_json or []:
                s_idx = int(entry.get("index") or 0)
                if not str(entry.get("text") or "").strip():
                    continue
                if not include_already_generated and (rec.id, s_idx) in already_done:
                    continue
                chosen.append((rec, entry))

    if not chosen:
        raise AppError(409, "feishu_nothing_to_generate", "没有可入队生成的飞书脚本，请先点击「一键同步飞书」或勾选需要重生成的脚本")

    q_opts = dict(quality) if quality else {
        "resolution": "720p",
        "mode": "fast",
        "aspect_ratio": "9:16",
        "processing": "lanczos",
    }
    if q_opts.get("processing") == "native":
        q_opts["processing"] = "lanczos"
    batch = FeishuGenerationBatch(
        status="queued",
        archive_dir=archive_dir,
        total_items=len(chosen),
        completed_items=0,
        failed_items=0,
        options_json={
            "quality": q_opts,
            "width": width,
            "height": height,
            "audio_mode": audio_mode if audio_mode in {"ambient_only", "mute", "auto", "reference_audio"} else "ambient_only",
            "reference_video_mode": reference_video_mode if reference_video_mode in {"action_shot", "none", "combined"} else "action_shot",
            "auto_tier_routing": bool(auto_tier_routing),
            "color_grade_to_reference": bool(color_grade_to_reference),
        },
        download_report_json={},
    )
    session.add(batch)
    session.flush()

    for order_idx, (rec, entry) in enumerate(chosen, start=1):
        s_idx = int(entry.get("index") or order_idx)
        s_col = str(entry.get("column") or f"脚本{s_idx}")
        session.add(
            FeishuGenerationQueueItem(
                batch_id=batch.id,
                sync_record_id=rec.id,
                feishu_record_id=rec.feishu_record_id,
                product_name=rec.product_name or "未命名产品",
                task_name=rec.task_name or rec.product_name or rec.feishu_record_id,
                script_index=s_idx,
                script_column=s_col,
                script_text=str(entry.get("text") or "").strip(),
                status="queued",
                order_index=order_idx,
            )
        )
    session.commit()
    return batch_dto(session, batch)


def cancel_generation_batch(session: Session, batch_id: str) -> dict[str, Any]:
    batch = session.get(FeishuGenerationBatch, batch_id)
    if not batch:
        raise AppError(404, "feishu_batch_missing", "批量生成任务不存在")
    for item in session.scalars(select(FeishuGenerationQueueItem).where(FeishuGenerationQueueItem.batch_id == batch.id)):
        if item.status in ("queued", "preparing", "running"):
            item.status = "cancelled"
            item.finished_at = utcnow()
            if item.studio_run_id:
                run = session.get(m.StudioRun, item.studio_run_id)
                if run and run.status in ("queued", "running"):
                    run.status = "paused"
    if batch.status not in TERMINAL_BATCH_STATUSES:
        batch.status = "cancelled"
        batch.finished_at = utcnow()
    session.commit()
    return batch_dto(session, batch)


def trigger_batch_redownload(session: Session, batch_id: str) -> dict[str, Any]:
    batch = session.get(FeishuGenerationBatch, batch_id)
    if not batch:
        raise AppError(404, "feishu_batch_missing", "批量生成任务不存在")
    completed = list(
        session.scalars(
            select(FeishuGenerationQueueItem).where(
                FeishuGenerationQueueItem.batch_id == batch.id,
                FeishuGenerationQueueItem.status == "completed",
                FeishuGenerationQueueItem.output_relative_path.is_not(None),
            )
        )
    )
    if not completed:
        raise AppError(409, "feishu_batch_no_outputs", "该批次尚无已完成的成片可下载")
    for item in completed:
        item.archived_local_path = None
    if batch.status not in ("queued", "running"):
        batch.status = "ready_for_download"
    batch.error_message = None
    session.commit()
    return batch_dto(session, batch)


def _select_single_action_target_shot_ids(shots, action_flags, shot_states_by_id, is_no_product_fn) -> set[str]:
    """Pick the shot(s) that receive the single-action reference video.

    Explicit `动作参考：启用` tags win. If every eligible shot says `无`, none is chosen.
    With no tags at all, exactly one core-action shot is inferred.
    """
    import re as _re

    eligible = [
        (idx, s) for idx, s in enumerate(shots)
        if not is_no_product_fn(s.visual_prompt)
    ]
    flag_of = lambda idx: action_flags[idx] if idx < len(action_flags) else None  # noqa: E731
    enabled = {s.id for idx, s in eligible if flag_of(idx) is True}
    if enabled:
        return enabled
    candidates = [(idx, s) for idx, s in eligible if flag_of(idx) is not False]
    if not candidates:
        return set()
    cue = _re.compile(r"按压|挤压|揉捏|捏|拉扯|拉伸|回弹|弹跳|旋转|操作|演示|挤出|撕开|squeeze|press|knead|squish|stretch|rebound", _re.IGNORECASE)
    best_id, best_score = None, None
    for idx, s in candidates:
        st = shot_states_by_id.get(s.id) or {}
        states = {str(st.get("state_before") or ""), str(st.get("state_after") or ""), str(st.get("state") or "")}
        score = 0
        if states & {"deforming", "deformed", "rebounding"}:
            score += 4
        if cue.search(f"{s.visual_prompt or ''} {s.action or ''}"):
            score += 3
        if states & {"boxed", "unboxing"}:
            score -= 3
        if 0 < idx < len(shots) - 1:
            score += 1
        if best_score is None or score > best_score:
            best_id, best_score = s.id, score
    if best_id is None:
        return set()
    return {best_id}


def _prepare_and_start_queue_item(session: Session, settings, batch: FeishuGenerationBatch, item: FeishuGenerationQueueItem) -> None:
    from app.api.routes import approve_record
    from app.schemas import ApprovalRequest
    from app.schemas_cinematic import MotionReferenceInput
    from app.schemas_product_library import ExistingProjectProductBind, ExistingProjectShotProduct
    from app.schemas_studio import PipelineStart, ProjectReferenceVideoConfig
    from app.services.script_normalizer import (
        ScriptParseGuardError,
        apply_effective_render_rules,
        resolve_script_parse,
    )
    from app.services.resilience import is_no_product_or_blackout_shot as _is_no_product_shot
    from app.services import product_library as pl_service
    from app.services import project_reference_videos as prv_service
    from app.services.studio_pipeline import create_pipeline

    from app.services.qihao_full_audio import is_scoped_qihao75_record

    rec = session.get(FeishuSyncRecord, item.sync_record_id)
    if not rec:
        raise AppError(404, "feishu_record_missing", "对应的飞书同步记录不存在")

    scoped_qihao75 = is_scoped_qihao75_record(rec)
    opts = dict(batch.options_json or {})
    raw_audio_mode = str(opts.get("audio_mode") or "ambient_only")
    use_reference_audio = (not scoped_qihao75) and raw_audio_mode == "reference_audio" and bool(rec.reference_video_id)
    if scoped_qihao75 or use_reference_audio:
        audio_mode = "mute"
    elif raw_audio_mode == "reference_audio":
        audio_mode = "ambient_only"
    elif raw_audio_mode in {"ambient_only", "mute", "auto"}:
        audio_mode = raw_audio_mode
    else:
        audio_mode = "ambient_only"
    _raw_mode = str(opts.get("reference_video_mode") or "")
    ref_video_mode = _raw_mode if _raw_mode in {"none", "combined"} else "action_shot"
    try:
        from app.services.ai_services import resolve_service as _resolve_vid_svc
        _, _active_vid_snap = _resolve_vid_svc(session, "video_generation")
        _is_vectron_api = (
            _active_vid_snap.get("provider") == "video_api"
            and "api.vectron.meta-stone.com" in str(_active_vid_snap.get("base_url") or "")
        )
        if _active_vid_snap.get("provider") == "video_api" and not _is_vectron_api:
            ref_video_mode = "none"
    except AppError:
        pass

    # Offline parse resolution: deterministic fast-path or persisted verified cache (never calls cloud API in GPU loop)
    try:
        normalized = resolve_script_parse(
            session,
            item.script_text,
            max_shot_seconds=8.0,
            target_subshot_seconds=5.0,
            allow_llm_fallback=False,
            strict_multishot_guard=True,
        )
    except ScriptParseGuardError as exc:
        raise AppError(422, exc.code, f"{item.script_column}: {exc.message}", exc.details) from exc
    if not normalized.get("shots"):
        raise AppError(422, "feishu_script_no_shots", f"{item.script_column} 无法解析出分镜，请检查脚本格式")

    parsed, cleaning_audit = apply_effective_render_rules(normalized, audio_mode=audio_mode)
    if use_reference_audio:
        parsed["reference_full_audio"] = {
            "enabled": True,
            "reference_video_id": rec.reference_video_id,
            "sync_record_id": rec.id,
        }
    # An explicit per-shot action plan takes precedence over a stale batch default.
    # Full replication without action tags still follows the reference timeline.
    flags = parsed.get("shot_action_reference_flags") or []
    if ref_video_mode == "combined" and any(v is not None for v in flags) and not scoped_qihao75:
        ref_video_mode = "action_shot"
    if (scoped_qihao75 or (bool(opts.get("color_grade_to_reference")) and ref_video_mode != "none")) and rec.reference_video_id:
        from app.core.paths import safe_media_path as _safe_media_path
        from app.services.qihao_color_grade import analyze_reference_color_profile

        ref_color_profile: dict[str, Any] = {}
        rv_grade = session.get(m.ReferenceVideo, rec.reference_video_id)
        if rv_grade and rv_grade.relative_path:
            try:
                rv_grade_abs = _safe_media_path(settings.media_root, rv_grade.relative_path, must_exist=True)
                ref_color_profile = analyze_reference_color_profile(rv_grade_abs)
            except Exception as exc:
                logger.warning("Reference color profile analysis skipped for %s: %s", rec.id, exc)
        parsed["qihao75_visual_grade"] = {
            "enabled": True,
            "sync_record_id": rec.id,
            "feishu_record_id": rec.feishu_record_id,
            "feishu_table_id": rec.feishu_table_id,
            "product_name": rec.product_name,
            "reference_video_id": rec.reference_video_id,
            "profile": ref_color_profile,
        }
    if scoped_qihao75:
        parsed["qihao75_full_audio"] = {
            "enabled": True,
            "sync_record_id": rec.id,
            "feishu_record_id": rec.feishu_record_id,
            "feishu_table_id": rec.feishu_table_id,
            "product_name": rec.product_name,
            "reference_video_id": rec.reference_video_id,
        }
        from app.services.qihao_color_grade import sanitize_qihao_transition_spoilers
        from app.services.resilience import refilter_embedded_global_context
        for idx_clean, s_dict in enumerate(parsed.get("shots") or [], start=1):
            s_order = int(s_dict.get("order") or idx_clean)
            if isinstance(s_dict.get("visual_prompt"), str):
                vp = sanitize_qihao_transition_spoilers(s_dict["visual_prompt"])
                s_dict["visual_prompt"] = refilter_embedded_global_context(vp, shot_order=s_order)
            if isinstance(s_dict.get("action"), str):
                s_dict["action"] = sanitize_qihao_transition_spoilers(s_dict["action"])
            if isinstance(s_dict.get("narration"), str):
                s_dict["narration"] = sanitize_qihao_transition_spoilers(s_dict["narration"])
    parsed["normalized_snapshot"] = {
        "parse_mode": normalized.get("parse_mode"),
        "cache_key": normalized.get("cache_key"),
        "raw_script_sha256": normalized.get("raw_script_sha256"),
        "shot_count": len(normalized.get("shots") or []),
        "warnings": list(normalized.get("warnings") or []),
    }

    base_label = item.task_name or item.product_name or item.feishu_record_id
    project_name = f"{item.product_name}_{base_label}_{item.script_column}" if item.product_name and item.product_name not in base_label else f"{base_label}_{item.script_column}"
    project = m.Project(
        name=project_name[:180],
        source_type="text",
        source_text=item.script_text,
        status="draft",
    )
    session.add(project)
    session.flush()
    session.add(
        m.AuditEvent(
            object_type="feishu_queue_item",
            object_id=item.id,
            action="script_normalized",
            details_json={
                "project_id": project.id,
                "parse_mode": normalized.get("parse_mode"),
                "cache_key": normalized.get("cache_key"),
                "raw_script_sha256": normalized.get("raw_script_sha256"),
                "shot_count": len(parsed.get("shots") or []),
                "audio_mode": audio_mode,
                "reference_video_mode": ref_video_mode,
                "cleaning_audit_count": len(cleaning_audit),
            },
        )
    )

    script = m.ScriptRevision(
        project_id=project.id,
        revision=1,
        parsed_json=parsed,
        raw_text=item.script_text,
        status="draft",
    )
    session.add(script)
    session.flush()

    from app.services.product_continuity import infer_sequence_product_states, select_product_images_for_shot

    parsed_ranges = list(parsed.get("shot_time_ranges") or [])
    parsed_source_ranges = list(parsed.get("source_time_ranges") or [])
    parsed_output_ranges = list(parsed.get("output_time_ranges") or [])
    parsed_range_sources = list(parsed.get("shot_time_range_sources") or [])
    parsed_continuity = list(parsed.get("shot_continuity") or [])
    parsed_action_flags = list(parsed.get("shot_action_reference_flags") or [])
    if len(parsed_continuity) != len(parsed["shots"]):
        parsed_continuity = infer_sequence_product_states(parsed["shots"], time_ranges=parsed_ranges)

    shots: list[m.StoryboardShot] = []
    shot_states_by_id: dict[str, dict[str, Any]] = {}
    for idx_s, s_item in enumerate(parsed["shots"]):
        shot = m.StoryboardShot(project_id=project.id, **s_item)
        session.add(shot)
        session.flush()
        scene = m.Scene(
            project_id=project.id,
            script_revision_id=script.id,
            order=shot.order,
            name=shot.location or shot.scene_title,
            environment_json={"location": shot.location, "lighting": shot.lighting},
            source_json={"parser": parsed["parser"], "suggested": ["feishu_sync"]},
        )
        session.add(scene)
        session.flush()
        detail_src: dict[str, Any] = {"script_revision_id": script.id}
        prod_meta: dict[str, Any] = {}
        if rec.product_image_ids_json:
            prod_meta["feishu_image_map"] = {
                str(n): iid for n, iid in enumerate(rec.product_image_ids_json, 1)
            }
        explicit_src_tr = parsed_source_ranges[idx_s] if idx_s < len(parsed_source_ranges) else None
        out_tr = parsed_output_ranges[idx_s] if idx_s < len(parsed_output_ranges) else None
        tr = explicit_src_tr if (explicit_src_tr and len(explicit_src_tr) == 2 and explicit_src_tr[1] > explicit_src_tr[0]) else (
            parsed_ranges[idx_s] if idx_s < len(parsed_ranges) else None
        )
        tr_kind = (
            "explicit_source"
            if (explicit_src_tr and len(explicit_src_tr) == 2 and explicit_src_tr[1] > explicit_src_tr[0])
            else (
                str(parsed_range_sources[idx_s])
                if idx_s < len(parsed_range_sources) and parsed_range_sources[idx_s]
                else "output_header"
            )
        )
        has_explicit_src = bool(explicit_src_tr and len(explicit_src_tr) == 2 and explicit_src_tr[1] > explicit_src_tr[0])
        if tr and len(tr) == 2 and tr[1] > tr[0] and (has_explicit_src or ref_video_mode != "action_shot"):
            prod_meta["source_time_range"] = [float(tr[0]), float(tr[1])]
            prod_meta["source_time_range_kind"] = tr_kind
        if out_tr and len(out_tr) == 2 and out_tr[1] > out_tr[0]:
            prod_meta["output_time_range"] = [float(out_tr[0]), float(out_tr[1])]
        if idx_s < len(parsed_action_flags) and parsed_action_flags[idx_s] is not None:
            prod_meta["action_reference_enabled"] = bool(parsed_action_flags[idx_s])
        st = parsed_continuity[idx_s] if idx_s < len(parsed_continuity) else None
        if isinstance(st, dict):
            prod_meta["product_state"] = st
            shot_states_by_id[shot.id] = st
        if prod_meta:
            detail_src["production"] = prod_meta
        photo_meta = (
            {"transition": {"type": "dissolve", "duration": 0.167}}
            if scoped_qihao75 and idx_s < len(parsed["shots"]) - 1
            else {}
        )
        session.add(m.ShotDetail(shot_id=shot.id, scene_id=scene.id, photography_json=photo_meta, source_json=detail_src))
        shots.append(shot)
    session.flush()

    # Full replication (`combined`): the synced reference video is the project default for every shot,
    # sliced per shot using the explicit SOURCE timeline (`对应原片参考`), never the output timeline.
    if ref_video_mode == "combined" and rec.reference_video_id:
        rv_full = session.get(m.ReferenceVideo, rec.reference_video_id)
        if rv_full and rv_full.sha256:
            prv_service.link_uploaded_video(session, project.id, rv_full.id)
            full_dur = float((rv_full.metadata_json or {}).get("duration_seconds") or 5.0)
            if full_dur <= 0.1:
                full_dur = 5.0
            cfg_full = prv_service.project_config(session, project.id)
            prv_service.save_project_config(
                session,
                project.id,
                ProjectReferenceVideoConfig(
                    expected_revision=int(cfg_full.get("revision") or 0),
                    reference_video_defaults=[
                        MotionReferenceInput(
                            video_id=rv_full.id,
                            expected_revision=int(rv_full.revision or 1),
                            source_sha256=rv_full.sha256,
                            trim_start_seconds=0.0,
                            trim_end_seconds=full_dur,
                            authorized_for_motion=True,
                            authorized_for_reference=True,
                            reference_role="combined",
                        )
                    ],
                    shot_reference_video_overrides={},
                ),
            )

    # Single-action reference video: bound ONLY to the designated core-action shot(s);
    # every other shot is explicitly pure product-image (empty override).  Never a project-wide default.
    rv_obj = (
        session.get(m.ReferenceVideo, rec.reference_video_id)
        if (ref_video_mode == "action_shot" and rec.reference_video_id)
        else None
    )
    action_ref_shot_ids: set[str] = set()
    if rv_obj and rv_obj.sha256:
        action_ref_shot_ids = _select_single_action_target_shot_ids(
            shots, parsed_action_flags, shot_states_by_id, _is_no_product_shot
        )
    if rv_obj and rv_obj.sha256 and action_ref_shot_ids:
        import copy as _copy

        prv_service.link_uploaded_video(session, project.id, rv_obj.id)
        meta = rv_obj.metadata_json or {}
        dur = float(meta.get("duration_seconds") or 5.0)
        if dur <= 0.1:
            dur = 5.0
        from app.core.paths import safe_media_path as _safe_media_path
        from app.services.reference_video_slicer import select_best_single_action_window
        rv_abs_path = None
        if rv_obj.relative_path:
            try:
                rv_abs_path = _safe_media_path(settings.media_root, rv_obj.relative_path, must_exist=True)
            except Exception:
                rv_abs_path = None
        clip_start, clip_end = select_best_single_action_window(
            rv_abs_path,
            dur,
            sha256=str(rv_obj.sha256 or ""),
            max_clip_seconds=5.5,
        )
        per_shot_overrides: dict[str, list] = {}
        for s in shots:
            if s.id in action_ref_shot_ids:
                per_shot_overrides[s.id] = [
                    MotionReferenceInput(
                        video_id=rv_obj.id,
                        expected_revision=int(rv_obj.revision or 1),
                        source_sha256=rv_obj.sha256,
                        trim_start_seconds=clip_start,
                        trim_end_seconds=clip_end,
                        authorized_for_motion=True,
                        authorized_for_reference=True,
                        reference_role="action",
                    )
                ]
                d_row = session.scalar(select(m.ShotDetail).where(m.ShotDetail.shot_id == s.id))
                if d_row is not None:
                    src_json = _copy.deepcopy(d_row.source_json or {})
                    prod_json = _copy.deepcopy(src_json.get("production") or {})
                    prod_json["single_action_reference"] = True
                    d_row.source_json = {**src_json, "production": prod_json}
            else:
                per_shot_overrides[s.id] = []
        session.flush()
        cur_cfg = prv_service.project_config(session, project.id)
        prv_service.save_project_config(
            session,
            project.id,
            ProjectReferenceVideoConfig(
                expected_revision=int(cur_cfg.get("revision") or 0),
                reference_video_defaults=[],
                shot_reference_video_overrides=per_shot_overrides,
            ),
        )
    session.add(
        m.AuditEvent(
            object_type="feishu_queue_item",
            object_id=item.id,
            action="action_reference_bound",
            details_json={
                "reference_video_mode": ref_video_mode,
                "action_reference_shot_ids": sorted(action_ref_shot_ids),
            },
        )
    )

    # Bind synced product reference images to all draft shots BEFORE approving
    img_rows = [
        img for iid in (rec.product_image_ids_json or [])
        if (img := session.get(m.ProductImage, iid)) is not None
    ]
    img_ids = [img.id for img in img_rows]
    if rec.product_id and img_ids and session.get(m.Product, rec.product_id):
        from app.core.paths import safe_media_path as _safe_media_path
        img_meta_pool = []
        from app.services.product_scale import role
        # Reserve a place for scale evidence even when the library exceeds the H3 input budget.
        img_rows.sort(key=lambda img: {"palm": 0, "dimensions": 1, "sheet": 2}.get(
            role({"purpose": img.purpose, "notes": img.notes}), 3))
        img_ids = [img.id for img in img_rows]
        for idx_i, img in enumerate(img_rows[:9]):
            thumb_abs = None
            if img.thumbnail_relative_path:
                try:
                    tp = _safe_media_path(settings.media_root, img.thumbnail_relative_path)
                    if tp.is_file():
                        thumb_abs = str(tp)
                except Exception:
                    thumb_abs = None
            img_meta_pool.append({
                "id": img.id,
                "purpose": img.purpose or "other",
                "notes": img.notes or "",
                "order": idx_i,
                **({"thumbnail_path": thumb_abs} if thumb_abs else {}),
            })
        shot_product_bindings = []
        for s in shots:
            if _is_no_product_shot(s.visual_prompt):
                continue
            chosen_ids = select_product_images_for_shot(
                img_meta_pool,
                shot_state=shot_states_by_id.get(s.id),
                visual_prompt=s.visual_prompt or "",
                action=s.action or "",
                max_images=4,
            ) or img_ids[:4]
            shot_product_bindings.append(ExistingProjectShotProduct(shot_id=s.id, image_ids=chosen_ids))
        pl_service.bind_existing_project(
            session,
            settings,
            project.id,
            ExistingProjectProductBind(
                product_id=rec.product_id,
                image_ids=img_ids[:9],
                shots=shot_product_bindings,
            ),
        )

    # Approve script & all shots
    now = utcnow()
    approval_payload = ApprovalRequest(operator="feishu_batch", reason="飞书一键生成自动审核")
    script.status = "approved"
    script.approved_at = now
    approve_record(session, "script", script.id, script.revision, "approved", approval_payload)
    for shot in shots:
        shot.status = "approved"
        shot.approved_at = now
        shot.rejection_reason = None
        approve_record(session, "shot", shot.id, shot.revision, "approved", approval_payload)
    project.status = "script_approved"
    session.flush()

    from app.services.ai_services import resolve_service as _resolve_service
    from app.services.super_resolution import status as _sr_status
    from app.services.video_quality import plan as _quality_plan, seedvr_capabilities as _seedvr_caps
    from app.schemas_quality import QualitySettings as _QualitySettings

    def _safe_verified_quality(raw_q: dict[str, Any] | None, fallback_ratio: str) -> dict[str, Any]:
        q = dict(raw_q) if isinstance(raw_q, dict) else {"resolution": "720p", "mode": "fast", "aspect_ratio": fallback_ratio, "processing": "lanczos"}
        q.setdefault("aspect_ratio", fallback_ratio)
        q.setdefault("mode", "fast")
        if q.get("processing") == "native":
            q["processing"] = "lanczos"
        try:
            cfg = _QualitySettings.model_validate(q).model_dump()
            prop = _quality_plan(cfg, None, _seedvr_caps(session, settings)) if cfg["processing"] == "seedvr2" else _quality_plan(cfg, _sr_status(settings))
            if prop.get("supported"):
                return cfg
        except Exception:
            pass
        # Fallback to verified lanczos at requested resolution (or 720p if 4k/lanczos is unsupported)
        for res_try in (q.get("resolution") or "720p", "1080p", "720p"):
            try:
                cand = _QualitySettings.model_validate({**q, "resolution": res_try, "processing": "lanczos"}).model_dump()
                if _quality_plan(cand, _sr_status(settings)).get("supported"):
                    return cand
            except Exception:
                continue
        return {"resolution": "720p", "mode": "fast", "aspect_ratio": fallback_ratio, "processing": "lanczos"}

    _allow_cloud = bool(opts.get("allow_cloud_costs", False))
    _is_vectron_cloud = False
    try:
        _, _vid_snap = _resolve_service(session, "video_generation", project_id=project.id)
        if _vid_snap.get("provider") == "video_api":
            _allow_cloud = True
            _is_vectron_cloud = "api.vectron.meta-stone.com" in str(_vid_snap.get("base_url") or "")
    except AppError:
        pass
    _fallback_ar = shots[0].aspect_ratio if shots else "9:16"
    _verified_quality = _safe_verified_quality(opts.get("quality"), _fallback_ar)
    import re as _re_shield
    # Whitelist-based competitor shield: only allow reference video <Video 1> on shots depicting
    # lit projection/shadow reveals, wide ambient scenes, or physical squeezing/crushing actions;
    # ANY unlit hardware-handling / mounting / unboxing / close-up shot (regardless of verb like 贴靠/挂上/拿起)
    # automatically uses pure product photos so competitor hardware never overwrites our product appearance.
    _ALLOW_REF_VIDEO_RE = _re_shield.compile(
        r"点亮|亮起|发光|投影|投射|剪影|光晕|绽放|开启试光|推开|门缝|远景|按压|捏碎|压碎|脆裂|挤压|揉捏"
    )

    def _shield_competitor_closeup(vp: str | None) -> bool:
        t = str(vp or "")
        return not bool(_ALLOW_REF_VIDEO_RE.search(t))

    start_payload = PipelineStart(
        dialogue_audio_policy="skip" if audio_mode == "mute" else "auto",
        assembly_audio_policy="mute" if audio_mode == "mute" else "preserve",
        automatic_draft_assembly=False,
        automatic_final_assembly=True,
        quality=_verified_quality,
        allow_cloud_costs=_allow_cloud,
        allow_paid_fallback=False,
        width=int(opts.get("width") or 576),
        height=int(opts.get("height") or 1024),
        max_retries=2,
        shot_reference_video_overrides=(
            {s.id: [] for s in shots}
            if (_allow_cloud and not _is_vectron_cloud)
            else {
                s.id: []
                for s in shots
                if _is_no_product_shot(s.visual_prompt) or _shield_competitor_closeup(s.visual_prompt)
            }
        ),
        auto_tier_routing=bool(opts.get("auto_tier_routing", True)),
        auto_carryover_frame=bool(opts.get("auto_carryover_frame", True)),
    )
    run = create_pipeline(session, settings, project.id, start_payload)
    item.project_id = project.id
    item.studio_run_id = run.id
    item.status = "running"
    batch.status = "running"
    session.commit()


def _resolve_project_final_video_path(session: Session, project_id: str, studio_run_id: str | None = None) -> str | None:
    if studio_run_id:
        run = session.get(m.StudioRun, studio_run_id)
        rel = (run.result_json or {}).get("relative_path") if run else None
        if rel:
            return str(rel)
    render = session.scalar(
        select(m.AssemblyRender)
        .join(m.Assembly, m.Assembly.id == m.AssemblyRender.assembly_id)
        .where(m.Assembly.project_id == project_id, m.AssemblyRender.status.in_(["generated", "succeeded"]))
        .order_by(m.AssemblyRender.created_at.desc())
        .limit(1)
    )
    if render and render.relative_path:
        return render.relative_path
    rev = session.scalar(
        select(m.VideoRevision)
        .where(m.VideoRevision.project_id == project_id)
        .order_by(m.VideoRevision.created_at.desc())
        .limit(1)
    )
    return rev.relative_path if rev and rev.relative_path else None


def advance_feishu_queue_once(session: Session, settings) -> bool:
    """One deterministic tick of the Feishu serial batch video scheduler. Returns True if state changed."""
    from app.services.studio_pipeline import RUN_TERMINAL

    changed = False
    # 1. Reconcile any currently running queue items
    running_items = list(
        session.scalars(
            select(FeishuGenerationQueueItem).where(FeishuGenerationQueueItem.status == "running")
        )
    )
    for item in running_items:
        run = session.get(m.StudioRun, item.studio_run_id) if item.studio_run_id else None
        if not run:
            item.status = "failed"
            item.error_message = "关联的自动制作任务丢失"
            item.finished_at = utcnow()
            changed = True
            continue
        if run.status == "completed":
            item.output_relative_path = _resolve_project_final_video_path(session, item.project_id, item.studio_run_id) if item.project_id else None
            item.status = "completed"
            item.finished_at = utcnow()
            changed = True
        elif run.status in (RUN_TERMINAL | {"exceptions"}):
            item.status = "failed"
            item.error_message = f"制作任务结束状态：{run.status}"
            item.finished_at = utcnow()
            changed = True

    if changed:
        session.commit()

    # 2. Update batch counters & promote finished batches to ready_for_download
    active_batches = list(
        session.scalars(
            select(FeishuGenerationBatch)
            .where(FeishuGenerationBatch.status.in_(["queued", "running"]))
            .order_by(FeishuGenerationBatch.created_at.asc())
        )
    )
    for batch in active_batches:
        items = list(
            session.scalars(
                select(FeishuGenerationQueueItem)
                .where(FeishuGenerationQueueItem.batch_id == batch.id)
                .order_by(FeishuGenerationQueueItem.order_index, FeishuGenerationQueueItem.created_at)
            )
        )
        completed_n = sum(1 for x in items if x.status == "completed")
        failed_n = sum(1 for x in items if x.status == "failed")
        terminal_n = sum(1 for x in items if x.status in TERMINAL_ITEM_STATUSES)
        if batch.completed_items != completed_n or batch.failed_items != failed_n:
            batch.completed_items = completed_n
            batch.failed_items = failed_n
            changed = True
        if items and terminal_n == len(items):
            completed_with_output = [x for x in items if x.status == "completed" and x.output_relative_path]
            if not completed_with_output:
                batch.status = "failed"
                batch.error_message = "本批次没有成功生成的视频成片"
            elif all(x.archived_local_path for x in completed_with_output):
                batch.status = "archived"
                batch.error_message = None
            else:
                batch.status = "ready_for_download"
            batch.finished_at = utcnow()
            changed = True
    if changed:
        session.commit()

    # 2b. Reconcile any currently running repair item
    running_repairs = list(
        session.scalars(select(FeishuRepairItem).where(FeishuRepairItem.status == "running"))
    )
    for rep in running_repairs:
        run = session.get(m.StudioRun, rep.studio_run_id) if rep.studio_run_id else None
        if not run:
            rep.status = "failed"
            rep.error_message = "关联的重修制作任务丢失"
            rep.finished_at = utcnow()
            changed = True
            continue
        if run.status == "completed":
            out_rel = _resolve_project_final_video_path(session, rep.project_id, rep.studio_run_id)
            rep.output_relative_path = out_rel
            rep.status = "completed"
            rep.finished_at = utcnow()
            q_item = session.get(FeishuGenerationQueueItem, rep.queue_item_id)
            if q_item and out_rel:
                q_item.output_relative_path = out_rel
                q_item.archived_local_path = None  # trigger automatic re-download of repaired video
            changed = True
        elif run.status in (RUN_TERMINAL | {"exceptions"}):
            rep.status = "failed"
            rep.error_message = f"单镜重修任务以状态 {run.status} 结束"
            rep.finished_at = utcnow()
            changed = True
    if changed:
        session.commit()

    # 3. Start next slot using WRR (Normal 4 : Repair 1) + 60m Max-Age Aging
    still_running = session.scalar(
        select(FeishuGenerationQueueItem.id).where(FeishuGenerationQueueItem.status == "running").limit(1)
    ) or session.scalar(
        select(FeishuRepairItem.id).where(FeishuRepairItem.status == "running").limit(1)
    )
    if still_running:
        return changed

    queued_normals: list[tuple[FeishuGenerationBatch, FeishuGenerationQueueItem]] = []
    for batch in active_batches:
        if batch.status not in ("queued", "running"):
            continue
        next_item = session.scalar(
            select(FeishuGenerationQueueItem)
            .where(FeishuGenerationQueueItem.batch_id == batch.id, FeishuGenerationQueueItem.status == "queued")
            .order_by(FeishuGenerationQueueItem.order_index, FeishuGenerationQueueItem.created_at)
            .limit(1)
        )
        if next_item:
            queued_normals.append((batch, next_item))
            break

    queued_repairs = list(
        session.scalars(
            select(FeishuRepairItem)
            .where(FeishuRepairItem.status == "queued")
            .order_by(FeishuRepairItem.created_at.asc())
            .limit(5)
        )
    )

    from app.services.resilience import pick_next_weighted_slot
    global _WRR_NORMAL_STREAK
    lane, chosen, new_streak = pick_next_weighted_slot(
        normal_items=queued_normals,
        repair_items=queued_repairs,
        normal_streak=_WRR_NORMAL_STREAK,
        normal_weight=4,
        max_repair_wait_seconds=3600.0,
    )
    _WRR_NORMAL_STREAK = new_streak

    if lane == "repair" and chosen is not None:
        try:
            _start_repair_item(session, settings, chosen)
        except Exception as exc:
            logger.exception("Feishu repair item %s failed to start", chosen.id)
            session.rollback()
            fresh = session.get(FeishuRepairItem, chosen.id)
            if fresh:
                fresh.status = "failed"
                fresh.error_message = str(exc)[:500]
                fresh.finished_at = utcnow()
                session.commit()
        return True

    if lane == "normal" and chosen is not None:
        batch, next_item = chosen
        try:
            _prepare_and_start_queue_item(session, settings, batch, next_item)
        except Exception as exc:
            logger.exception("Feishu queue item %s failed to start", next_item.id)
            session.rollback()
            fresh = session.get(FeishuGenerationQueueItem, next_item.id)
            if fresh:
                fresh.status = "failed"
                fresh.error_message = str(exc)[:500]
                fresh.finished_at = utcnow()
                session.commit()
        return True
    return changed


async def feishu_queue_worker(settings, session_factory) -> None:
    from app.services.global_task_control import is_globally_paused
    while True:
        try:
            if is_globally_paused(settings):
                await asyncio.sleep(2)
                continue
            def _tick():
                with session_factory() as session:
                    return advance_feishu_queue_once(session, settings)
            await asyncio.to_thread(_tick)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Feishu queue worker tick error")
        await asyncio.sleep(4)


def _safe_filename(name: str, fallback: str = "video") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", (name or "").strip()).strip(". ")
    return (cleaned[:120] or fallback)


def claim_next_download_batch(session: Session) -> dict[str, Any] | None:
    """Claim any completed, not-yet-archived videos immediately — even while the batch is still running."""
    candidate_batches = list(
        session.scalars(
            select(FeishuGenerationBatch)
            .where(FeishuGenerationBatch.status.in_(["running", "ready_for_download", "queued", "downloading", "archived"]))
            .order_by(FeishuGenerationBatch.created_at.asc())
        )
    )
    target_batch: FeishuGenerationBatch | None = None
    pending_items: list[FeishuGenerationQueueItem] = []
    for batch in candidate_batches:
        unarchived = list(
            session.scalars(
                select(FeishuGenerationQueueItem)
                .where(
                    FeishuGenerationQueueItem.batch_id == batch.id,
                    FeishuGenerationQueueItem.status == "completed",
                    FeishuGenerationQueueItem.output_relative_path.is_not(None),
                    FeishuGenerationQueueItem.archived_local_path.is_(None),
                )
                .order_by(FeishuGenerationQueueItem.order_index, FeishuGenerationQueueItem.created_at)
            )
        )
        if unarchived:
            target_batch = batch
            pending_items = unarchived
            break

    if not target_batch:
        return None

    # Only mark batch status as "downloading" if generation has already reached ready_for_download;
    # keep "running" intact so serial generation continues uninterrupted alongside live downloads.
    if target_batch.status == "ready_for_download":
        target_batch.status = "downloading"
        session.commit()

    # Check whether multiple items in this batch share the same (product_folder, base_file)
    all_batch_items = list(
        session.scalars(
            select(FeishuGenerationQueueItem)
            .where(FeishuGenerationQueueItem.batch_id == target_batch.id)
        )
    )
    name_counts: dict[tuple[str, str], int] = {}
    for x in all_batch_items:
        pf = _safe_filename(x.product_name, "未命名产品")
        bf = _safe_filename(f"{x.task_name or x.product_name}_{x.script_column}", f"video_{x.script_index}")
        name_counts[(pf, bf)] = name_counts.get((pf, bf), 0) + 1

    manifest = []
    for item in pending_items:
        ext = Path(item.output_relative_path or "video.mp4").suffix or ".mp4"
        product_folder = _safe_filename(item.product_name, "未命名产品")
        base_file = _safe_filename(f"{item.task_name or item.product_name}_{item.script_column}", f"video_{item.script_index}")
        if name_counts.get((product_folder, base_file), 1) > 1:
            filename = f"{int(item.order_index or item.script_index):02d}_{base_file}{ext}"
        else:
            filename = f"{base_file}{ext}"
        manifest.append({
            "item_id": item.id,
            "order_index": item.order_index,
            "product_name": item.product_name,
            "product_folder": product_folder,
            "task_name": item.task_name,
            "script_index": item.script_index,
            "script_column": item.script_column,
            "filename": filename,
            "output_relative_path": item.output_relative_path,
            "download_url": f"/api/feishu/bridge/download/{item.id}",
        })
    return {
        "batch_id": target_batch.id,
        "archive_dir": target_batch.archive_dir or r"E:\vast视频",
        "items": manifest,
    }


def complete_download_batch(session: Session, batch_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    batch = session.get(FeishuGenerationBatch, batch_id)
    if not batch:
        raise AppError(404, "feishu_batch_missing", "批量生成任务不存在")
    ok = bool(payload.get("ok", True))
    is_partial = bool(payload.get("partial", False))
    archived_map = payload.get("archived_paths") or {}
    for item_id, local_path in archived_map.items():
        item = session.get(FeishuGenerationQueueItem, item_id)
        if item and item.batch_id == batch.id and local_path:
            item.archived_local_path = str(local_path)[:1000]

    all_items = list(
        session.scalars(
            select(FeishuGenerationQueueItem).where(FeishuGenerationQueueItem.batch_id == batch.id)
        )
    )
    archived_total = sum(1 for x in all_items if x.archived_local_path)
    has_active_generation = any(x.status not in TERMINAL_ITEM_STATUSES for x in all_items)
    has_unarchived_outputs = any(
        x.status == "completed" and x.output_relative_path and not x.archived_local_path
        for x in all_items
    )

    prev_report = dict(batch.download_report_json or {})
    merged_paths = dict(prev_report.get("archived_paths") or {})
    merged_paths.update({k: str(v) for k, v in archived_map.items() if v})
    batch.download_report_json = {
        **prev_report,
        **dict(payload),
        "archived_count": archived_total,
        "archived_paths": merged_paths,
    }

    if batch.status == "cancelled":
        session.commit()
        return batch_dto(session, batch)

    if has_active_generation:
        # Batch is still generating remaining items — keep it running!
        if batch.status in ("ready_for_download", "downloading"):
            batch.status = "running"
        if not ok and not is_partial and payload.get("error_message"):
            batch.error_message = str(payload["error_message"])[:500]
        elif ok:
            batch.error_message = None
    else:
        if not has_unarchived_outputs and (ok or archived_total > 0):
            batch.status = "archived"
            batch.error_message = None
        else:
            batch.status = "ready_for_download"
            if not ok and not is_partial:
                batch.error_message = str(payload.get("error_message") or "本地下载归档失败")
    session.commit()
    return batch_dto(session, batch)


def _start_repair_item(session: Session, settings, rep: FeishuRepairItem) -> None:
    """Execute a targeted single-shot repair (strip conflicting ref_video + re-assemble) without rerunning clean shots."""
    from app.schemas_studio import PipelineStart
    from app.services.studio_pipeline import create_pipeline

    batch = session.get(FeishuGenerationBatch, rep.batch_id)
    opts = dict((batch.options_json if batch else None) or {})
    latest_script = session.scalar(
        select(m.ScriptRevision)
        .where(m.ScriptRevision.project_id == rep.project_id)
        .order_by(m.ScriptRevision.revision.desc())
        .limit(1)
    )
    scoped_qihao75_rep = bool(((latest_script.parsed_json if latest_script else None) or {}).get("qihao75_full_audio", {}).get("enabled"))
    has_ref_audio_rep = bool(((latest_script.parsed_json if latest_script else None) or {}).get("reference_full_audio", {}).get("enabled"))
    audio_mode = "mute" if (scoped_qihao75_rep or has_ref_audio_rep) else str(opts.get("audio_mode") or "ambient_only")
    shot_ids = list(rep.shot_ids_json or [])
    if not shot_ids:
        shot_ids = [
            s.id
            for s in session.scalars(
                select(m.StoryboardShot)
                .where(m.StoryboardShot.project_id == rep.project_id)
                .order_by(m.StoryboardShot.order.asc())
            )
        ]

    # Preserve <Video 1> motion guidance during repair (re-rolling seed via force_shot_ids);
    # only strip motion ref on explicit blackout / no-product outro shots.
    from app.services.resilience import (
        is_no_product_or_blackout_shot as _is_no_product_shot,
        refilter_embedded_global_context,
    )
    proj_shots = list(
        session.scalars(
            select(m.StoryboardShot)
            .where(m.StoryboardShot.project_id == rep.project_id)
            .order_by(m.StoryboardShot.order.asc())
        )
    )
    repair_id_set = set(shot_ids)
    for s_obj in proj_shots:
        if s_obj.id not in repair_id_set:
            continue
        vp_clean = s_obj.visual_prompt or ""
        act_clean = s_obj.action or ""
        nar_clean = s_obj.narration or ""
        if scoped_qihao75_rep:
            from app.services.qihao_color_grade import sanitize_qihao_transition_spoilers
            vp_clean = sanitize_qihao_transition_spoilers(vp_clean)
            act_clean = sanitize_qihao_transition_spoilers(act_clean)
            nar_clean = sanitize_qihao_transition_spoilers(nar_clean)
        vp_clean = refilter_embedded_global_context(vp_clean, shot_order=int(s_obj.order or 1))
        s_obj.visual_prompt = vp_clean
        s_obj.action = act_clean
        s_obj.narration = nar_clean
    session.flush()
    overrides = (
        {s.id: [] for s in proj_shots}
        if _allow_cloud_rep
        else {s.id: [] for s in proj_shots if _is_no_product_shot(s.visual_prompt)}
    )
    from app.services.ai_services import resolve_service as _resolve_service
    from app.services.super_resolution import status as _sr_status
    from app.services.video_quality import plan as _quality_plan, seedvr_capabilities as _seedvr_caps
    from app.schemas_quality import QualitySettings as _QualitySettings
    _allow_cloud_rep = bool(opts.get("allow_cloud_costs", False))
    try:
        _, _vid_snap_rep = _resolve_service(session, "video_generation", project_id=rep.project_id)
        if _vid_snap_rep.get("provider") == "video_api":
            _allow_cloud_rep = True
    except AppError:
        pass
    _rep_ar = proj_shots[0].aspect_ratio if proj_shots else "9:16"
    _rep_q = dict(opts.get("quality") or {"resolution": "720p", "mode": "fast", "aspect_ratio": _rep_ar, "processing": "lanczos"})
    _rep_q.setdefault("aspect_ratio", _rep_ar)
    if _rep_q.get("processing") == "native":
        _rep_q["processing"] = "lanczos"
    try:
        _rep_cfg = _QualitySettings.model_validate(_rep_q).model_dump()
        _rep_prop = _quality_plan(_rep_cfg, None, _seedvr_caps(session, settings)) if _rep_cfg["processing"] == "seedvr2" else _quality_plan(_rep_cfg, _sr_status(settings))
        if not _rep_prop.get("supported"):
            _rep_q = {"resolution": "720p", "mode": "fast", "aspect_ratio": _rep_ar, "processing": "lanczos"}
        else:
            _rep_q = _rep_cfg
    except Exception:
        _rep_q = {"resolution": "720p", "mode": "fast", "aspect_ratio": _rep_ar, "processing": "lanczos"}
    start_payload = PipelineStart(
        dialogue_audio_policy="skip" if audio_mode == "mute" else "auto",
        assembly_audio_policy="mute" if audio_mode == "mute" else "preserve",
        automatic_draft_assembly=False,
        automatic_final_assembly=True,
        quality=_rep_q,
        allow_cloud_costs=_allow_cloud_rep,
        allow_paid_fallback=False,
        width=int(opts.get("width") or 576),
        height=int(opts.get("height") or 1024),
        max_retries=2,
        force_shot_ids=shot_ids,
        shot_reference_video_overrides=overrides,
        auto_tier_routing=False if scoped_qihao75_rep else bool(opts.get("auto_tier_routing", True)),
        auto_carryover_frame=bool(opts.get("auto_carryover_frame", True)),
    )
    run = create_pipeline(session, settings, rep.project_id, start_payload)
    rep.studio_run_id = run.id
    rep.attempt_count = int(rep.attempt_count or 0) + 1
    rep.status = "running"
    session.commit()


def report_bridge_qa_result(session: Session, payload: dict[str, Any]) -> dict[str, Any]:
    """Record asynchronous Windows-side VLM QA result and enqueue <=1 targeted repair on FAIL."""
    queue_item_id = str(payload.get("queue_item_id") or "").strip()
    qa_status = str(payload.get("status") or "qa_skipped").strip().lower()
    reason = str(payload.get("reason") or "")[:500]
    failed_orders = [int(x) for x in (payload.get("failed_shot_orders") or []) if str(x).isdigit()]

    item = session.get(FeishuGenerationQueueItem, queue_item_id)
    if not item:
        raise AppError(404, "feishu_queue_item_missing", "对应的飞书生成队列条目不存在")

    existing_repairs = list(
        session.scalars(
            select(FeishuRepairItem).where(FeishuRepairItem.queue_item_id == item.id)
        )
    )
    session.add(
        m.AuditEvent(
            object_type="feishu_queue_item",
            object_id=item.id,
            action=f"vlm_qa_{qa_status}",
            details_json={"status": qa_status, "reason": reason, "failed_shot_orders": failed_orders},
        )
    )

    if qa_status != "failed" or not item.project_id:
        session.commit()
        return {"ok": True, "action": qa_status, "repair_enqueued": False, "isolate_needs_review": False}

    # Hard cap: at most 1 automatic repair attempt per queue item
    if len(existing_repairs) >= 1:
        session.commit()
        return {"ok": True, "action": "max_repairs_reached", "repair_enqueued": False, "isolate_needs_review": True}

    project_shots = list(
        session.scalars(
            select(m.StoryboardShot)
            .where(m.StoryboardShot.project_id == item.project_id)
            .order_by(m.StoryboardShot.order.asc())
        )
    )
    if failed_orders:
        target_shot_ids = [s.id for s in project_shots if s.order in failed_orders]
    else:
        # Default to tail shots (>15s region) or last 2 shots if specific order unspecified
        target_shot_ids = [s.id for s in project_shots[-2:]] if project_shots else []

    if not target_shot_ids:
        session.commit()
        return {"ok": True, "action": "no_shots_to_repair", "repair_enqueued": False, "isolate_needs_review": True}

    rep = FeishuRepairItem(
        batch_id=item.batch_id,
        queue_item_id=item.id,
        project_id=item.project_id,
        shot_ids_json=target_shot_ids,
        strategy="keep_ref_video_new_seed_targeted",
        reason=reason or "VLM 视觉质检发现产品畸变或穿模",
        status="queued",
    )
    session.add(rep)
    session.commit()
    return {
        "ok": True,
        "action": "repair_enqueued",
        "repair_enqueued": True,
        "repair_item_id": rep.id,
        "target_shot_ids": target_shot_ids,
        "isolate_needs_review": False,
    }
