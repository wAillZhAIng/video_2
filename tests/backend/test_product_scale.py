import pytest

from app.services.product_continuity import select_product_images_for_shot
from app.services.product_scale import remap_source_numbers, scale_line, hand_shot


def test_new_palm_preempts_old_library_order_and_separates_damage():
    pool = [
        {"id":"front", "purpose":"front", "order":1},
        {"id":"chart", "purpose":"dimensions", "order":2},
        {"id":"multi", "notes":"完好组合", "order":4},
        {"id":"crack", "notes":"裂纹初期", "order":5},
        {"id":"broken", "notes":"开裂效果", "order":6},
        {"id":"hand", "purpose":"dimensions", "notes":"掌心比例", "order":7},
    ]
    def pick(text, before, after):
        state = {"state_before":before, "state_after":after, "packaging_stage":"bare"}
        return select_product_images_for_shot(pool, visual_prompt=text, shot_state=state)
    assert pick("掌心托举", "intact", "intact") == ["hand","front"]
    assert pick("桌面\n全局一致设定：手掌", "intact", "intact") == ["multi","chart","front"]
    assert pick("掌心按压", "intact", "deformed") == ["hand","front","broken","crack"]
    assert pick("摊开掌心", "deformed", "deformed") == ["hand","broken","crack"]


def test_measurements_require_unambiguous_units_and_a_hand():
    assert "36%" in scale_line("65x25x25mm", handling=True)
    assert "31%" in scale_line("6.5×2.5×2.5厘米", handling=True)
    assert "掌宽" not in scale_line("6.5×2.5厘米", handling=False)
    assert not scale_line("9:16 1080x1920", handling=True)
    assert not scale_line("3x4cm 5x6cm", handling=True)
    assert not hand_shot("无手部入画\n全局一致设定：手掌")


def test_reference_slot_numbers_follow_real_upload_order():
    refs = [{"role":"product","asset_id":"third","picture_index":2}]
    assert remap_source_numbers("参考图3，参考图5", {"3":"third","5":"other"},refs) == "<Picture 2>，脚本指定"


def test_tabletop_scope_and_explicit_attachment_labels():
    from app.services.product_scale import tabletop, tabletop_text, attachment_role
    shot = "产品在岛台并排稳立。\n全局一致设定：尺寸6.5×2.5cm；手部镜拍手掌；侧光"
    assert tabletop(shot) and "手掌" not in tabletop_text(shot)
    assert "侧光" in tabletop_text(shot)
    assert not tabletop("手指拿起桌上并排的产品")
    assert attachment_role("01_掌心尺寸.png") == ("dimensions", "掌心比例")
    assert attachment_role("02_尺寸图.png") == ("dimensions", "尺寸标注")
    assert attachment_role("ordinary.jpg") is None


def test_palm_measurement_ignores_empty_frames_and_detects_oversize():
    cv2 = pytest.importorskip("cv2")
    np = pytest.importorskip("numpy")
    from app.services.palm_scale import palm_ratio

    def frame(width):
        img = np.full((480, 480, 3), 255, np.uint8)
        cv2.rectangle(img, (100, 40), (380,440), (110,145,190), -1)
        cv2.rectangle(img, (240-width//2,120), (240+width//2,350), (220,165,85), -1)
        return img
    assert palm_ratio(np.zeros((480,480,3),np.uint8)) is None
    base, colors = palm_ratio(frame(70))
    assert palm_ratio(frame(120), colors)[0] > 1.32*base
