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
