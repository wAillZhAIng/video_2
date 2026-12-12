"""End-to-end backend tests for Feishu Bitable config, sync, bridge protocol, serial batch generation & archiving."""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import models as m
from app.core.config import Settings
from app.core.db import Base, build_engine, build_session_factory
from app.main import create_app
from app.services.feishu_client import (
    DEFAULT_FEISHU_BITABLE_URL,
    extract_attachments,
    extract_cell_text,
    parse_feishu_bitable_url,
    resolve_column_names,
    script_column_names,
)
from app.services import feishu_orchestrator as svc


def test_parse_url_and_script_columns():
    parsed = parse_feishu_bitable_url(DEFAULT_FEISHU_BITABLE_URL)
    assert parsed["app_token"] == "Dakxb6f3aalMdssK4Tmc2WninNf"
    assert parsed["table_id"] == "tblVtjouz9F0855v"
    assert parsed["view_id"] == "vewT6bwcpf"

    assert script_column_names("脚本1", 5) == ["脚本1", "脚本2", "脚本3", "脚本4", "脚本5"]
    assert script_column_names("脚本", 3) == ["脚本1", "脚本2", "脚本3"]

    fields = [
        {"field_name": "产品名称"},
        {"field_name": "参考视频"},
        {"field_name": "参考图"},
        {"field_name": "任务名称"},
        {"field_name": "脚本1"},
    ]
    resolved = resolve_column_names(fields, {})
    assert resolved["col_product_name"] == "产品名称"
    assert resolved["col_reference_video"] == "参考视频"
    assert resolved["col_reference_image"] == "参考图"
    assert resolved["col_task_name"] == "任务名称"
    assert resolved["col_script_start"] == "脚本1"
    assert extract_cell_text([{"text": "脆皮咸蛋黄"}, {"text": "捏捏乐"}]) == "脆皮咸蛋黄捏捏乐"
    assert extract_attachments([{"file_token": "ft_1", "name": "demo.mp4", "size": 123}])[0]["file_token"] == "ft_1"


def test_feishu_service_sync_generate_and_download_flow(tmp_path: Path, monkeypatch):
    key_file = tmp_path / "secret.key"
    key_file.write_text(Fernet.generate_key().decode(), encoding="utf-8")
    os.chmod(key_file, 0o600)
    monkeypatch.setenv("VIDEO_FACTORY_SECRET_KEY_FILE", str(key_file))

    db_url = f"sqlite:///{tmp_path / 'feishu_test.db'}"
    media_root = tmp_path / "media"
    media_root.mkdir(parents=True, exist_ok=True)
    settings = Settings(app_env="test", database_url=db_url, media_root=media_root, h3_demo_mode=True)
    engine = build_engine(db_url)
    Base.metadata.create_all(engine)
    Session = build_session_factory(engine)

    app = create_app(settings)
    try:
        with TestClient(app) as client:
            # 1. Create Feishu service profile via Settings API
            resp = client.post("/api/settings/ai-services", json={
                "module": "feishu_sync",
                "provider": "feishu_bitable",
                "name": "主飞书多维表格",
                "base_url": "https://open.feishu.cn",
                "enabled": True,
                "api_key": "cli_secret_test_value_123",
                "settings": {
                    "app_id": "cli_a1234567890",
                    "bitable_url": DEFAULT_FEISHU_BITABLE_URL,
                    "col_product_name": "产品名称",
                    "col_reference_video": "参考视频",
                    "col_reference_image": "参考图",
                    "col_task_name": "任务名称",
                    "col_script_start": "脚本1",
                    "analysis_engine": "antigravity",
                    "analysis_prompt": "保留产品一致性，生成5个不同室内光影与肤色手部场景的16-20秒脚本",
                    "script_count": 2,
                    "local_sync_dir": r"E:\feishu_sync",
                    "local_archive_dir": r"E:\vast视频",
                },
            })
            assert resp.status_code == 201, resp.text
            svc_data = resp.json()
            assert svc_data["has_api_key"] is True
            assert svc_data["settings"]["app_token"] == "Dakxb6f3aalMdssK4Tmc2WninNf"
            assert svc_data["settings"]["analysis_engine"] == "antigravity"
            assert svc_data["settings"]["script_count"] == 2

            # 2. Local bridge heartbeat
            hb = client.post("/api/feishu/bridge/heartbeat", json={
                "hostname": "MSI-WIN11",
                "sync_dir": r"E:\feishu_sync",
                "archive_dir": r"E:\vast视频",
                "available_engines": ["antigravity", "codex"],
                "rea_video_ready": True,
            })
            assert hb.status_code == 200 and hb.json()["online"] is True

            # 3. User clicks "一键同步飞书"
            r_sync = client.post("/api/feishu/sync", json={"force_rerun": False})
            assert r_sync.status_code == 201, r_sync.text
            job_id = r_sync.json()["id"]
            assert r_sync.json()["engine"] == "antigravity"

            # 4. Bridge claims sync job (mocking Feishu tenant token)
            with patch("app.services.feishu_client.FeishuClient.get_tenant_access_token", return_value="t-mock-token"):
                claimed = client.post("/api/feishu/bridge/claim-sync")
            assert claimed.status_code == 200, claimed.text
            assert claimed.json()["claimed"]["job"]["id"] == job_id
            assert claimed.json()["claimed"]["tenant_access_token"] == "t-mock-token"

            # 5. Bridge uploads synced record metadata & scripts
            rec_done = client.post(f"/api/feishu/bridge/sync/{job_id}/record-complete", json={
                "feishu_record_id": "rec_001",
                "product_name": "咸蛋黄捏捏乐",
                "task_name": "春季爆浆测试",
                "engine_used": "antigravity",
                "analysis_summary": "4镜头俯拍ASMR拆解",
                "scripts": [
                    {"index": 1, "column": "脚本1", "text": "镜头1：0-5秒，木托盘特写，拍扁咸蛋黄捏捏乐。\n镜头2：5-10秒，双手揉捏爆浆。"},
                    {"index": 2, "column": "脚本2", "text": "镜头1：0-5秒，大理石台面特写，切开捏捏乐。\n镜头2：5-10秒，展示流心质感。"},
                ],
            })
            assert rec_done.status_code == 200, rec_done.text
            sync_rec_id = rec_done.json()["id"]

            job_done = client.post(f"/api/feishu/bridge/sync/{job_id}/complete", json={"ok": True, "processed_records": 1, "total_records": 1})
            assert job_done.status_code == 200 and job_done.json()["status"] == "completed"

            # 6. User clicks "一键生成视频" preview & start batch
            prev = client.post("/api/feishu/generate/preview", json={"refresh_from_feishu": False})
            assert prev.status_code == 200 and prev.json()["total"] == 2

            batch_resp = client.post("/api/feishu/generate", json={"refresh_from_feishu": False})
            assert batch_resp.status_code == 201, batch_resp.text
            batch_id = batch_resp.json()["id"]
            assert batch_resp.json()["total_items"] == 2
            assert len(batch_resp.json()["items"]) == 2

            # 7. Simulate completed videos & batch auto-download manifest for E:\vast视频\{产品名称}\
            out1 = media_root / "assemblies/a1/final1.mp4"
            out2 = media_root / "assemblies/a2/final2.mp4"
            out1.parent.mkdir(parents=True, exist_ok=True)
            out2.parent.mkdir(parents=True, exist_ok=True)
            out1.write_bytes(b"mp4-content-1")
            out2.write_bytes(b"mp4-content-2")

            with Session() as s:
                items = list(s.query(m.FeishuGenerationQueueItem).filter_by(batch_id=batch_id).order_by(m.FeishuGenerationQueueItem.order_index))
                items[0].status = "completed"
                items[0].output_relative_path = "assemblies/a1/final1.mp4"
                items[1].status = "completed"
                items[1].output_relative_path = "assemblies/a2/final2.mp4"
                b = s.get(m.FeishuGenerationBatch, batch_id)
                b.status = "running"
                s.commit()
                svc.advance_feishu_queue_once(s, settings)
                b = s.get(m.FeishuGenerationBatch, batch_id)
                assert b.status == "ready_for_download"

            dl_claim = client.post("/api/feishu/bridge/claim-download")
            assert dl_claim.status_code == 200
            manifest = dl_claim.json()["claimed"]
            assert manifest["batch_id"] == batch_id
            assert manifest["archive_dir"] == r"E:\vast视频"
            assert len(manifest["items"]) == 2
            assert manifest["items"][0]["product_folder"] == "咸蛋黄捏捏乐"

            # Stream download file 1
            f1 = client.get(manifest["items"][0]["download_url"])
            assert f1.status_code == 200 and f1.content == b"mp4-content-1"

            # Bridge confirms archived paths
            arch = client.post(f"/api/feishu/bridge/download/{batch_id}/complete", json={
                "ok": True,
                "archived_paths": {
                    manifest["items"][0]["item_id"]: r"E:\vast视频\咸蛋黄捏捏乐\春季爆浆测试_脚本1.mp4",
                    manifest["items"][1]["item_id"]: r"E:\vast视频\咸蛋黄捏捏乐\春季爆浆测试_脚本2.mp4",
                },
            })
            assert arch.status_code == 200 and arch.json()["status"] == "archived"
    finally:
        engine.dispose()


def test_approval_request_and_final_video_path_resolution(client):
    from app import models as m
    from app.schemas import ApprovalRequest
    from app.services.feishu_orchestrator import _resolve_project_final_video_path

    # Regression: ApprovalRequest forbids extra fields like reviewer/comment
    req = ApprovalRequest(operator="feishu_batch", reason="飞书一键生成自动审核")
    assert req.operator == "feishu_batch"

    with client.app.state.session_factory() as session:
        proj = m.Project(name="feishu_final_resolve_test", source_type="text", source_text="test", status="draft")
        session.add(proj)
        session.flush()
        asm = m.Assembly(project_id=proj.id, name="自动成片", timeline_json={})
        session.add(asm)
        session.flush()
        render = m.AssemblyRender(
            assembly_id=asm.id,
            version=1,
            kind="render",
            status="generated",
            relative_path="assemblies/test_final.mp4",
            snapshot_json={},
        )
        session.add(render)
        session.commit()
        assert _resolve_project_final_video_path(session, proj.id) == "assemblies/test_final.mp4"



def test_incremental_per_video_download_while_batch_running(client):
    """Completed items must be claimed and archived immediately without waiting for the full batch."""
    settings = client.app.state.settings
    media_root = settings.media_root
    Session = client.app.state.session_factory

    out1 = media_root / "assemblies/inc/v1.mp4"
    out2 = media_root / "assemblies/inc/v2.mp4"
    out1.parent.mkdir(parents=True, exist_ok=True)
    out1.write_bytes(b"video-1-bytes")
    out2.write_bytes(b"video-2-bytes")

    with Session() as s:
        rec1 = m.FeishuSyncRecord(
            feishu_app_token="app_inc",
            feishu_table_id="tbl_inc",
            feishu_record_id="rec_inc_1",
            product_name="转向灯",
            task_name="转向灯",
        )
        rec2 = m.FeishuSyncRecord(
            feishu_app_token="app_inc",
            feishu_table_id="tbl_inc",
            feishu_record_id="rec_inc_2",
            product_name="转向灯",
            task_name="转向灯",
        )
        s.add_all([rec1, rec2])
        s.flush()

        batch = m.FeishuGenerationBatch(
            status="running",
            archive_dir=r"E:\vast视频",
            total_items=2,
            completed_items=1,
            failed_items=0,
        )
        s.add(batch)
        s.flush()
        # Two records with same product/task/script_column -> must get deduplicated 01_/02_ filenames
        it1 = m.FeishuGenerationQueueItem(
            batch_id=batch.id,
            sync_record_id=rec1.id,
            feishu_record_id=rec1.feishu_record_id,
            product_name="转向灯",
            task_name="转向灯",
            script_index=1,
            script_column="脚本1",
            script_text="script1",
            status="completed",
            output_relative_path="assemblies/inc/v1.mp4",
            order_index=1,
        )
        it2 = m.FeishuGenerationQueueItem(
            batch_id=batch.id,
            sync_record_id=rec2.id,
            feishu_record_id=rec2.feishu_record_id,
            product_name="转向灯",
            task_name="转向灯",
            script_index=1,
            script_column="脚本1",
            script_text="script2",
            status="running",
            order_index=2,
        )
        s.add_all([it1, it2])
        s.commit()

        # 1. While batch is STILL running, item 1 is immediately claimable for download
        m1 = svc.claim_next_download_batch(s)
        assert m1 is not None
        assert m1["batch_id"] == batch.id
        assert len(m1["items"]) == 1
        assert m1["items"][0]["item_id"] == it1.id
        assert m1["items"][0]["filename"] == "01_转向灯_脚本1.mp4"
        assert s.get(m.FeishuGenerationBatch, batch.id).status == "running"

        # 2. Reporting item 1 archived keeps batch status == "running"
        dto1 = svc.complete_download_batch(s, batch.id, {
            "ok": True,
            "partial": True,
            "archived_paths": {it1.id: r"E:\vast视频\转向灯\01_转向灯_脚本1.mp4"},
        })
        assert dto1["status"] == "running"
        assert dto1["archived_items"] == 1

        # 3. Calling claim again right now yields None (item 1 already archived, item 2 still running)
        assert svc.claim_next_download_batch(s) is None

        # 4. Now item 2 finishes -> advance marks ready_for_download, claim yields ONLY item 2
        it2_db = s.get(m.FeishuGenerationQueueItem, it2.id)
        it2_db.status = "completed"
        it2_db.output_relative_path = "assemblies/inc/v2.mp4"
        s.commit()
        svc.advance_feishu_queue_once(s, settings)
        assert s.get(m.FeishuGenerationBatch, batch.id).status == "ready_for_download"

        m2 = svc.claim_next_download_batch(s)
        assert m2 is not None and len(m2["items"]) == 1
        assert m2["items"][0]["item_id"] == it2.id
        assert m2["items"][0]["filename"] == "02_转向灯_脚本1.mp4"

        dto2 = svc.complete_download_batch(s, batch.id, {
            "ok": True,
            "partial": False,
            "archived_paths": {it2.id: r"E:\vast视频\转向灯\02_转向灯_脚本1.mp4"},
        })
        assert dto2["status"] == "archived"
        assert dto2["archived_items"] == 2


def test_feishu_batch_audio_mode_ambient_and_mute_strip_music_and_pause_running(client):
    from app import models as m
    from app.services import feishu_orchestrator as svc

    Session = client.app.state.session_factory
    script_with_bgm = """【全局设定】
原视频整体节奏：快节奏演示（随126 BPM复古合成器流行配乐切镜）
产品锚点：黑色转向灯。

镜头1（0.0-4.0秒）
- 场景：美式郊区街道。
- 画面内容：男孩骑车转弯。
- 同步音效：126 BPM合成器流行配乐起奏，伴随童车轮胎沙沙声与夜风声。
"""
    with Session() as s:
        rec = m.FeishuSyncRecord(
            feishu_app_token="app_audio",
            feishu_table_id="tbl_audio",
            feishu_record_id="rec_audio_1",
            product_name="转向灯1",
            task_name="转向灯1",
            scripts_json=[{"index": 1, "column": "脚本1", "text": script_with_bgm}],
        )
        s.add(rec)
        s.commit()

        # Verify ambient_only default
        batch_amb = svc.start_generation_batch(
            s,
            selections=[{"sync_record_id": rec.id, "script_index": 1}],
            include_already_generated=True,
            refresh_from_feishu=False,
        )
        assert batch_amb["options"]["audio_mode"] == "ambient_only"

        # Verify mute mode stored and cancel pauses active studio run
        proj = m.Project(name="p_dummy", source_type="text", source_text="t", status="draft")
        s.add(proj)
        s.flush()
        run = m.StudioRun(project_id=proj.id, status="running", snapshot_json={}, nodes_json=[], result_json={})
        s.add(run)
        s.flush()
        batch_mute = svc.start_generation_batch(
            s,
            selections=[{"sync_record_id": rec.id, "script_index": 1}],
            include_already_generated=True,
            refresh_from_feishu=False,
            audio_mode="mute",
        )
        assert batch_mute["options"]["audio_mode"] == "mute"
        q_item = s.query(m.FeishuGenerationQueueItem).filter_by(batch_id=batch_mute["id"]).one()
        q_item.status = "running"
        q_item.studio_run_id = run.id
        s.commit()

        cancelled = svc.cancel_generation_batch(s, batch_mute["id"])
        assert cancelled["status"] == "cancelled"
        s.refresh(run)
        assert run.status == "paused"



_ACTION_SHOT_SCRIPT_TAGGED = """【全局设定】
风格：美式居家自然光产品广告。

镜头1（0-4秒）
- 场景：阳光洒在浅色木桌上。
- 画面内容：欧美年轻女性双手展示盒装产品。
- 产品状态：盒装
- 动作参考：无

镜头2（4-8秒）
- 场景：厨房岛台。
- 画面内容：双手把完好的产品托在掌心旋转展示。
- 产品状态：完好
- 动作参考：无

镜头3（8-12秒）
- 场景：特写桌面。
- 画面内容：手指缓慢按压揉捏产品展示弹性形变。
- 产品状态：完好 -> 形变中
- 动作参考：启用
"""

_ACTION_SHOT_SCRIPT_UNTAGGED = _ACTION_SHOT_SCRIPT_TAGGED.replace("- 动作参考：无\n", "").replace("- 动作参考：启用\n", "")


def _make_action_record(client, suffix: str, script: str):
    import hashlib

    settings = client.app.state.settings
    Session = client.app.state.session_factory
    rv_rel = f"reference_videos/test_action_{suffix}.mp4"
    rv_file = settings.media_root / rv_rel
    rv_file.parent.mkdir(parents=True, exist_ok=True)
    rv_bytes = f"fake-mp4-{suffix}".encode()
    rv_file.write_bytes(rv_bytes)
    with Session() as s:
        rv = m.ReferenceVideo(
            name=f"action_{suffix}.mp4",
            filename=f"action_{suffix}.mp4",
            relative_path=rv_rel,
            sha256=hashlib.sha256(rv_bytes).hexdigest(),
            state="active",
            metadata_json={"duration_seconds": 5.0, "width": 576, "height": 1024},
        )
        s.add(rv)
        s.flush()
        rec = m.FeishuSyncRecord(
            feishu_app_token=f"app_{suffix}",
            feishu_table_id=f"tbl_{suffix}",
            feishu_record_id=f"rec_{suffix}",
            product_name="圣诞树捏捏乐",
            task_name=f"单动作测试{suffix}",
            reference_video_id=rv.id,
            scripts_json=[{"index": 1, "column": "脚本1", "text": script}],
        )
        s.add(rec)
        s.commit()
        return rec.id, rv.id


def _run_action_batch(client, rec_id: str, mode: str):
    from types import SimpleNamespace
    from unittest.mock import patch

    settings = client.app.state.settings
    Session = client.app.state.session_factory
    with Session() as s:
        dto = svc.start_generation_batch(
            s,
            selections=[{"sync_record_id": rec_id, "script_index": 1}],
            include_already_generated=True,
            refresh_from_feishu=False,
            reference_video_mode=mode,
        )
        assert dto["options"]["reference_video_mode"] == mode
        batch_obj = s.get(m.FeishuGenerationBatch, dto["id"])
        item_obj = s.query(m.FeishuGenerationQueueItem).filter_by(batch_id=batch_obj.id).one()
        with patch("app.services.studio_pipeline.create_pipeline", return_value=SimpleNamespace(id=f"run_{mode}")):
            svc._prepare_and_start_queue_item(s, settings, batch_obj, item_obj)
        s.commit()
        return item_obj.project_id


def _shot_overrides(client, project_id: str):
    from app.services import project_reference_videos as prv_service

    with client.app.state.session_factory() as s:
        cfg = prv_service.project_config(s, project_id)
        shots = list(s.query(m.StoryboardShot).filter_by(project_id=project_id).order_by(m.StoryboardShot.order))
        return cfg, shots


def test_action_shot_mode_binds_clip_only_to_tagged_shot(client):
    from app.services.motion_references import resolve_motion_references

    rec_id, rv_id = _make_action_record(client, "tagged", _ACTION_SHOT_SCRIPT_TAGGED)
    pid = _run_action_batch(client, rec_id, "action_shot")
    cfg, shots = _shot_overrides(client, pid)
    assert len(shots) == 3
    assert cfg.get("reference_video_defaults") == []
    ov = cfg["shot_reference_video_overrides"]
    assert ov[shots[0].id] == [] and ov[shots[1].id] == []
    assert len(ov[shots[2].id]) == 1
    ref = ov[shots[2].id][0]
    assert ref["reference_role"] == "action" and ref["video_id"] == rv_id
    assert ref["trim_start_seconds"] == 0.0 and ref["trim_end_seconds"] == 5.0
    with client.app.state.session_factory() as s:
        resolved = resolve_motion_references(s, client.app.state.settings, s.get(m.StoryboardShot, shots[2].id))
    assert len(resolved) == 1
    assert resolved[0]["trim_start_seconds"] == 0.0 and resolved[0]["trim_end_seconds"] == 5.0


def test_action_shot_mode_infers_single_core_action_shot_when_untagged(client):
    rec_id, rv_id = _make_action_record(client, "untagged", _ACTION_SHOT_SCRIPT_UNTAGGED)
    pid = _run_action_batch(client, rec_id, "action_shot")
    cfg, shots = _shot_overrides(client, pid)
    ov = cfg["shot_reference_video_overrides"]
    bound = [s.id for s in shots if ov.get(s.id)]
    assert bound == [shots[2].id]


def test_none_mode_binds_no_reference_video(client):
    rec_id, _ = _make_action_record(client, "none", _ACTION_SHOT_SCRIPT_TAGGED)
    pid = _run_action_batch(client, rec_id, "none")
    cfg, shots = _shot_overrides(client, pid)
    assert cfg.get("reference_video_defaults") == []
    assert not any(cfg["shot_reference_video_overrides"].get(s.id) for s in shots)


def test_generate_api_rejects_removed_modes(client):
    for legacy in ("action",):
        r = client.post("/api/feishu/generate", json={"refresh_from_feishu": False, "reference_video_mode": legacy})
        assert r.status_code == 422, (legacy, r.text)


def test_bridge_prompts_are_product_image_only_with_action_tags(tmp_path: Path):
    import importlib.util

    bridge_path = Path(__file__).resolve().parents[2] / "scripts" / "feishu_local_bridge.py"
    spec = importlib.util.spec_from_file_location("feishu_local_bridge_testmod", bridge_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert hasattr(mod, "run_rea_video_decompose")  # replicate mode keeps rea-video

    img1 = tmp_path / "ref_img_01.png"
    img1.write_bytes(b"png1")
    for engine in ("codex", "antigravity"):
        p = mod.build_agent_prompt(
            image_paths=[img1],
            output_json_path=tmp_path / "scripts_out.json",
            product_name="圣诞树捏捏乐",
            task_name="t",
            analysis_prompt="欧美居家自然光",
            script_count=3,
            script_cols=["脚本1", "脚本2", "脚本3"],
            engine=engine,
            has_action_video=True,
        )
        assert "rea-video" not in p and "rea_out" not in p
        assert "动作参考：启用" in p and "动作参考：无" in p
        assert "{script_count}" not in p and str(img1) in p

    pb = mod.build_antigravity_batch_prompt(
        pending_rows=[{
            "rid": "rec1", "product_name": "圣诞树捏捏乐", "task_name": "t",
            "video_local": tmp_path / "v.mp4", "image_locals": [img1], "scripts_out_path": tmp_path / "o.json",
        }],
        analysis_prompt="x", script_count=3, script_cols=["脚本1", "脚本2", "脚本3"], job_id="job1",
    )
    assert "rea-video" not in pb and "rea_out" not in pb
    assert "动作参考：启用" in pb and "{script_count}" not in pb


def test_parser_extracts_action_reference_flags():
    from app.services.parser import DeterministicScriptParser

    parsed = DeterministicScriptParser().parse(_ACTION_SHOT_SCRIPT_TAGGED)
    assert parsed["shot_action_reference_flags"] == [False, False, True]
    assert all("动作参考" not in s["visual_prompt"] for s in parsed["shots"])


def test_combined_mode_respects_explicit_action_tags(client):
    rec_id, _ = _make_action_record(client, "combined_tagged", _ACTION_SHOT_SCRIPT_TAGGED)
    pid = _run_action_batch(client, rec_id, "combined")
    cfg, shots = _shot_overrides(client, pid)
    assert not cfg["reference_video_defaults"]
    assert [len(cfg["shot_reference_video_overrides"][s.id]) for s in shots] == [0, 0, 1]


def test_combined_mode_binds_full_reference_video_as_project_default(client):
    from app.services.motion_references import resolve_motion_references  # noqa: F401

    rec_id, rv_id = _make_action_record(client, "combined", _ACTION_SHOT_SCRIPT_UNTAGGED)
    pid = _run_action_batch(client, rec_id, "combined")
    cfg, shots = _shot_overrides(client, pid)
    defaults = cfg.get("reference_video_defaults") or []
    assert len(defaults) == 1
    assert defaults[0]["video_id"] == rv_id and defaults[0]["reference_role"] == "combined"
    assert not any(cfg["shot_reference_video_overrides"].get(s.id) for s in shots)


def test_sync_job_script_source_selects_matching_prompt(client, monkeypatch):
    monkeypatch.setattr(svc, "reveal", lambda value: "secret")
    with client.app.state.session_factory() as s:
        svc_row = m.AIService(
            module="feishu_sync", provider="feishu_bitable", name="t", base_url="https://open.feishu.cn",
            enabled=True, is_default=True,
            settings_json={
                "app_id": "cli_x", "bitable_url": DEFAULT_FEISHU_BITABLE_URL, "analysis_engine": "codex",
                "analysis_prompt": "DESIGN_PROMPT", "replicate_prompt": "REPLICATE_PROMPT", "script_count": 2,
            },
        )
        svc_row.encrypted_secret = b"x"
        s.add(svc_row)
        s.commit()
    r1 = client.post("/api/feishu/sync", json={"script_source": "reference_video"})
    assert r1.status_code == 201, r1.text
    cfg1 = r1.json()["config"]
    assert cfg1["script_source"] == "reference_video" and cfg1["analysis_prompt"] == "REPLICATE_PROMPT"
    client.post(f"/api/feishu/sync/{r1.json()['id']}/cancel")
    r2 = client.post("/api/feishu/sync", json={})
    assert r2.status_code == 201, r2.text
    cfg2 = r2.json()["config"]
    assert cfg2["script_source"] == "product_images" and cfg2["analysis_prompt"] == "DESIGN_PROMPT"
