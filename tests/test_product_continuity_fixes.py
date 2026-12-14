from app.services.product_continuity import (
    build_product_definition_line,
    select_product_images_for_shot,
)
from app.services.resilience import filter_global_context_for_shot


def test_restoring_shot_without_video_has_no_dangling_video1_ref():
    state = {
        "state_before": "deformed",
        "state_after": "restoring",
        "shape_restoration_allowed": True,
        "packaging_stage": "bare",
    }
    line_no_vid = build_product_definition_line(
        1,
        {"product_id": "p1", "product_name": "capsule", "purpose": "front"},
        shot_state=state,
        has_video_reference=False,
    )
    assert "<Video 1>" not in line_no_vid
    assert "never spontaneously inflate" in line_no_vid

    line_with_vid = build_product_definition_line(
        1,
        {"product_id": "p1", "product_name": "capsule", "purpose": "front"},
        shot_state=state,
        has_video_reference=True,
    )
    assert "directly shown in <Video 1>" in line_with_vid
    assert "never spontaneously inflate" in line_with_vid


def test_action_only_video_allows_shell_cracking_mechanics():
    state = {
        "state_before": "intact",
        "state_after": "deformed",
        "shape_restoration_allowed": False,
        "packaging_stage": "bare",
    }
    line = build_product_definition_line(
        1,
        {"product_id": "p1", "product_name": "capsule", "purpose": "front"},
        shot_state=state,
        has_video_reference=True,
        action_only_video=True,
    )
    assert "shell-cracking/peeling behavior" in line
    assert "do not copy <Video 1>'s background" in line


def test_global_context_strips_box_sentence_on_bare_and_sponge_core_shots():
    gc = (
        "产品外观锚点：一组4枚装手指大小的小巧胶囊造型产品，表面印有三色斜向螺旋条纹。"
        "4枚产品并排直立收纳于透明硬质塑料卡扣方盒内，盒盖贴有CRACKLE FLUFF贴纸。"
    )
    bare_out = filter_global_context_for_shot(
        gc,
        shot_order=4,
        shot_text="完整光滑的粉蓝黄斜纹胶囊横放在欧美女性右手掌心",
    )
    assert "三色斜向螺旋条纹" in bare_out
    assert "方盒" not in bare_out
    assert "CRACKLE FLUFF" not in bare_out

    sponge_out = filter_global_context_for_shot(
        gc,
        shot_order=5,
        shot_text="已裂壳的胶囊水平静置于岛台上，露出的天蓝色细腻海绵状蓬松软芯自然回弹",
    )
    assert "三色斜向螺旋条纹" in sponge_out
    assert "方盒" not in sponge_out

    box_out = filter_global_context_for_shot(
        gc,
        shot_order=1,
        shot_text="透明硬质塑料方盒稳稳静立在纯白石英石岛台正中",
    )
    assert "方盒" in box_out
    assert "CRACKLE FLUFF" in box_out


def test_deformed_static_showcase_forbids_spontaneous_cracking_and_drops_transition_images():
    from app.services.product_scale import select_with_scale

    state = {
        "state_before": "deformed",
        "state_after": "deformed",
        "shape_restoration_allowed": False,
        "packaging_stage": "bare",
    }
    images = [
        {"id": "img_intact", "purpose": "front", "notes": "飞书参考图 #1 [用途=完好单品]"},
        {"id": "img_group", "purpose": "detail", "notes": "飞书参考图 #4 [用途=完好组合]"},
        {"id": "img_trans", "purpose": "detail", "notes": "飞书参考图 #5 [用途=裂纹初期]"},
        {"id": "img_result", "purpose": "detail", "notes": "飞书参考图 #6 [用途=开裂效果]"},
        {"id": "img_palm", "purpose": "dimensions", "notes": "飞书参考图 #1 [用途=掌心比例]"},
    ]
    selected = select_with_scale(
        images,
        state,
        "硬切至摊开的掌心，动作后的第二枚产品安放其中，其余三枚完整产品在背景柔焦中",
        4,
    )
    assert "img_result" in selected
    assert "img_palm" in selected
    assert "img_intact" not in selected
    assert "img_trans" not in selected

    line_detail = build_product_definition_line(
        2,
        {"product_id": "p1", "product_name": "marsh555", "purpose": "detail"},
        shot_state=state,
        has_video_reference=False,
    )
    assert "active or continuing" not in line_detail
    assert "zero new cracking" in line_detail
    assert "completely motionless" in line_detail

    line_palm = build_product_definition_line(
        1,
        {"product_id": "p1", "product_name": "marsh555", "purpose": "dimensions", "notes": "[用途=掌心比例]"},
        shot_state=state,
        has_video_reference=False,
    )
    assert "ALREADY in its final cracked/deformed state from frame 0" in line_palm


def test_global_context_isolates_multi_unit_layout_and_hand_camera_clauses():
    gc = (
        "产品外观锚点：四枚圆角长条产品严格采用参考图5的数量、排列和配色，画面从左至右依次为蓝粉黄、粉黄蓝粉；"
        "约6.5×2.5×2.5厘米；手部镜均为第一人称俯拍，前臂从同侧画面边缘自然连接手掌；场景为美式客厅实木茶几"
    )
    single_hand_shot = "第四枚完整产品横放于从画面下方伸入的掌心，拇指缓慢推进捏压"
    out_hand = filter_global_context_for_shot(gc, shot_order=3, shot_text=single_hand_shot)
    assert "从左至右依次为" not in out_hand
    assert "6.5×2.5×2.5厘米" in out_hand
    assert "手部镜均为第一人称俯拍" in out_hand

    tabletop_shot = "第四枚动作后产品横卧桌面，木纹与自然侧影衬出壳片边缘厚度"
    out_table = filter_global_context_for_shot(gc, shot_order=4, shot_text=tabletop_shot)
    assert "手部镜" not in out_table
    assert "前臂" not in out_table
    assert "从左至右依次为" not in out_table
    assert "美式客厅实木茶几" in out_table


def test_action_video_deform_decouples_even_if_script_mentions_rebound():
    state = {
        "state_before": "intact",
        "state_after": "deformed",
        "shape_restoration_allowed": True,  # e.g. stray "轻微回弹" in script
        "packaging_stage": "bare",
    }
    line = build_product_definition_line(
        1,
        {"product_id": "p1", "product_name": "marsh666", "purpose": "front"},
        shot_state=state,
        has_video_reference=True,
        action_only_video=True,
    )
    assert "shell-cracking/peeling behavior" in line
    assert "DO NOT restore its intact" in line



