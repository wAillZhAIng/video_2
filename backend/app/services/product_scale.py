"""Scale evidence is separate from geometry, layout and action evidence."""
import re

DIMENSIONS = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?)\s*[×xX*]\s*(\d+(?:\.\d+)?)"
    r"(?:\s*[×xX*]\s*(\d+(?:\.\d+)?))?\s*(厘米|毫米|cm|mm)", re.I
)
HAND = re.compile(r"掌心|手掌|指尖|手指|拇指|手持|托举|拿起|手中|捏压|指腹|手握|握持|手部|\b(?:hands?|palm|fingers?|holding|grip)\b", re.I)
SOURCE_INDEX = re.compile(r"参考图\s*#?\s*(\d+)")


def role(image):
    if image.get("scale_role") in {"palm", "dimensions", "sheet"}:
        return image["scale_role"]
    purpose = image.get("purpose")
    notes = str(image.get("notes") or image.get("image_notes") or "")
    if purpose == "packaging":
        return "packaging"
    if purpose in {"dimensions", "size"} or re.search("掌心比例|尺寸参考|尺寸标注|尺寸拼图", notes):
        if "掌心比例" in notes:
            return "palm"
        return "sheet" if "尺寸拼图" in notes else "dimensions"
    if "开裂效果" in notes or "已形变" in notes:
        return "result"
    if "裂纹初期" in notes or "形变中" in notes:
        return "transition"
    if "完好组合" in notes:
        return "group"
    return "identity"


def hand_shot(text):
    local = re.split(r"全局一致设定\s*[:：]", text)[0]
    return bool(HAND.search(re.sub(r"无手部|无人手|没有手部|no hands?", "", local, flags=re.I)))


def tabletop(text):
    local = re.split(r"全局一致设定\s*[:：]", text)[0]
    return (not hand_shot(local) and not re.search(r"人物|演员|出镜|人像|双手|手臂|拿|捏住|按压|抓|推开|打开|递给|穿戴|模特", local)
            and bool(re.search(r"并排|稳立|平躺|陈列|静置|平放|横放|摆放|直立", local))
            and bool(re.search(r"桌|台面|岛台|茶几|柜面|tabletop|countertop", local, re.I)))


def tabletop_text(text):
    local, sep, tail = text.partition("全局一致设定：")
    if not sep:
        return local
    keep = [clause for clause in tail.split("；")
            if not re.search(r"手部|手掌|手臂|指尖|人物[：:]|衣袖|前臂|掌心", clause)]
    return local + sep + "；".join(keep)


def attachment_role(filename):
    """Read only explicit role hints. A generic detail photo is not a ruler."""
    for pattern, purpose, label in (
        (r"掌心比例|手掌对比|掌心尺寸|palm[_ -]?scale", "dimensions", "掌心比例"),
        (r"尺寸|大小对比|比例图|dimension|size[_ -]?chart", "dimensions", "尺寸标注"),
        (r"开裂效果|已形变", "detail", "开裂效果"),
        (r"裂纹初期|形变中", "detail", "裂纹初期"),
        (r"完好组合|全家福|组合图", "detail", "完好组合"),
    ):
        if re.search(pattern, filename, re.I):
            return purpose, label
    return None


NAMED_DIM = re.compile(
    r"(?:长|高|宽|直径|厚|边长)\s*(?:约|大约|约为|为)?\s*(\d+(?:\.\d+)?)\s*(厘米|毫米|cm|mm)", re.I
)


def scale_line(text, *, handling):
    lengths = []
    matches = {m.groups() for m in DIMENSIONS.finditer(text)}
    if len(matches) == 1:
        *sides, unit = matches.pop()
        lengths = sorted((float(x) / (10 if unit.lower() in ("mm", "毫米") else 1)
                          for x in sides if x), reverse=True)
    else:
        named = NAMED_DIM.findall(text)
        if len(named) >= 2:
            vals = []
            for num, unit in named[:3]:
                v = float(num) / (10 if unit.lower() in ("mm", "毫米") else 1)
                if v > 0:
                    vals.append(v)
            if len(vals) >= 2:
                lengths = sorted(vals, reverse=True)
    if not lengths or min(lengths) <= 0:
        return ""
    line = "单件实物尺寸约 " + " × ".join(f"{x:g}" for x in lengths) + " 厘米。全程保持相同实物尺度。"
    if handling and lengths[0] <= 18 and lengths[1] <= 8:
        # Approximate visual guide for an adult hand, never a calibrated measurement.
        line += (f"以同一景深的成人手为参照，完好时长边约为腕横纹到中指尖全长的{lengths[0]/18:.0%}，"
                 f"短边约为不含拇指掌宽的{lengths[1]/8:.0%}。手和产品同步靠近镜头，保留可见的掌缘。")
    if lengths[0] <= 8.5:
        if handling:
            line += (
                f"【强制小尺寸物理锁】该产品是掌心小物件（总长仅约{lengths[0]:g}cm，短于成人中指长度，仅占单掌心约一半）。"
                f"全程保持这个小巧实物比例（总长不超过{lengths[0]+1.5:g}cm），单手手指轻松持握。"
            )
        else:
            line += (
                f"【强制小尺寸物理锁】该产品是小巧精致的微型单件（总长仅约{lengths[0]:g}cm），"
                "安静平放于宽阔干净的台面上，周围留出充足桌面空间，全程保持小巧真实实物比例。"
            )
    return line


def select_with_scale(images, state, text, cap):
    """Reserve scale slots before the generic photo filters and gallery sort."""
    groups = {}
    for im in images:
        if im.get("id"):
            groups.setdefault(role(im), []).append(im)
    if not any(k in groups for k in ("palm", "sheet", "dimensions")):
        return None
    if state.get("packaging_stage") in {"sealed", "unboxing"}:
        return None
    handling = hand_shot(text)
    changing = state.get("state_after") in {"deforming", "deformed", "consumed"}
    prior = state.get("state_before") in {"deforming", "deformed", "consumed"}
    already_deformed_static = (
        state.get("state_before") in {"deformed", "consumed"}
        and state.get("state_after") in {"deformed", "consumed"}
    )
    mixed = bool(re.search(r"完好|完整产品|完好的|完整的|仍完整", text)) and prior
    order = []
    if handling:
        order += ["palm", "dimensions", "sheet"]
    else:
        order += ["dimensions", "sheet", "palm"]
    scale = next(k for k in order if k in groups)
    appearance = ["group", "identity"] if not handling else ["identity", "group"]
    if already_deformed_static and groups.get("result"):
        # Already cracked/deformed static showcase: NEVER pass intact single-item or intermediate crack-stage photos,
        # which cause the video model to spontaneously animate cracking from intact -> cracked without hand force.
        priority = ["result", scale, "group"] if mixed else ["result", scale]
    elif prior and not mixed:
        priority = ["result", "transition", scale]
        if not any(groups.get(k) for k in priority[:2]):
            priority = ["identity", scale, "group"]
    elif changing or prior:
        priority = [appearance[0], scale, "result", "transition", appearance[1]]
    elif handling and scale == "palm" and "identity" in groups:
        # A lineup photo can duplicate the unit lifted out of the group.
        priority = [scale, "identity"]
    else:
        priority = [appearance[0], scale, appearance[1]]
    result = []
    for key in priority:
        if groups.get(key):
            result.append(groups[key][0]["id"])
    # On intact no-hand tabletop shots, if identity[0] is a hand-in-palm photo, prefer a clean intact
    # studio product cutout (lowest edge complexity, no hand, no annotations) so 3D silhouette is accurate.
    if (not handling) and (not changing) and (not prior) and len(groups.get("identity") or []) >= 2:
        from app.services.product_continuity import inspect_product_image_visual_traits
        first_im = groups["identity"][0]
        first_tr = inspect_product_image_visual_traits(first_im.get("absolute_path") or first_im.get("thumbnail_path"))
        if float(first_tr.get("skin_ratio") or 0.0) >= 0.12:
            clean_intact = []
            for idx_im, im in enumerate(groups["identity"][1:], 1):
                if im["id"] in result:
                    continue
                tr = inspect_product_image_visual_traits(im.get("absolute_path") or im.get("thumbnail_path"))
                if (tr.get("is_clean_studio")
                        and float(tr.get("skin_ratio") or 0.0) < 0.05
                        and not tr.get("has_outer_box_or_annotations")):
                    clean_intact.append((float(tr.get("fg_edge_complexity") or 999.0), idx_im, im["id"]))
            clean_intact.sort(key=lambda t: (t[0], t[1]))
            if clean_intact and len(result) < max(1, cap):
                result.insert(0, clean_intact[0][2])
    # Fallback for untagged product galleries: when no image carries an explicit "开裂效果/裂纹初期" filename tag
    # on a deforming/deformed shot, rank remaining clean identity images by foreground edge complexity so cracked/detail
    # photos (e.g. ref_img_05 / ref_img_06) are still included instead of truncating to only intact [ord1, ord2].
    if (changing or prior) and not groups.get("result") and len(groups.get("identity") or []) >= 2:
        from app.services.product_continuity import inspect_product_image_visual_traits

        scored_extra = []
        for idx_im, im in enumerate(groups["identity"]):
            if im["id"] in result:
                continue
            tr = inspect_product_image_visual_traits(im.get("absolute_path") or im.get("thumbnail_path"))
            if tr.get("is_hand_or_video_screenshot") or tr.get("has_outer_box_or_annotations"):
                continue
            edge = float(tr.get("fg_edge_complexity") or 0.0)
            scored_extra.append((edge, idx_im, im["id"]))
        scored_extra.sort(key=lambda t: (-t[0], -t[1]))
        if scored_extra:
            if already_deformed_static and not mixed:
                # Keep real hand-in-frame scale anchor if identity[0] has skin/hand, and append at most 1 cracked detail photo
                # so the model preserves true palm-to-product scale while rendering the cracked shell texture.
                first_im = groups["identity"][0]
                first_tr = inspect_product_image_visual_traits(first_im.get("absolute_path") or first_im.get("thumbnail_path"))
                first_has_hand = float(first_tr.get("skin_ratio") or 0.0) >= 0.12
                if first_has_hand and handling:
                    if scored_extra[0][2] not in result and len(result) < max(1, cap):
                        result.append(scored_extra[0][2])
                else:
                    first_id = first_im["id"]
                    if first_id in result and scored_extra[0][2] != first_id:
                        result = [scored_extra[0][2] if x == first_id else x for x in result]
                # On no-hand deformed static showcase shots, drop hand-containing dimension/palm charts
                # so cloud H3 never hallucinates hands or inflates the object to fill a reference palm.
                if not handling and len(result) > 1:
                    by_id = {im["id"]: im for im in images if im.get("id")}
                    filtered_no_hand = [
                        rid for rid in result
                        if float(inspect_product_image_visual_traits(
                            by_id[rid].get("absolute_path") or by_id[rid].get("thumbnail_path")
                        ).get("skin_ratio") or 0.0) < 0.08
                    ]
                    if filtered_no_hand:
                        result = filtered_no_hand
            else:
                for _, _, extra_id in scored_extra[:1]:
                    if extra_id not in result:
                        if len(result) < max(1, cap):
                            result.append(extra_id)
                        elif cap >= 2 and len(result) >= 2:
                            # Replace redundant secondary intact cutout with the highest-edge cracked/result photo
                            # so action shots get [clean hand/intact scale anchor, cracked shell target].
                            result[-1] = extra_id
    if "palm" in groups and handling and cap > 1 and groups["palm"][0]["id"] in result:
        # Give the clean, real hand precedence over close-up catalog photographs.
        result.remove(groups["palm"][0]["id"])
        result.insert(0, groups["palm"][0]["id"])
    # If result already contains a clean real hand-in-palm photo (no text/arrows), drop any annotated
    # infographic dimension chart so cloud models never hallucinate dimension stickers as packaging cards.
    if len(result) > 1:
        from app.services.product_continuity import inspect_product_image_visual_traits
        by_id = {im["id"]: im for im in images if im.get("id")}
        has_clean_hand_anchor = any(
            float(inspect_product_image_visual_traits(by_id[rid].get("absolute_path") or by_id[rid].get("thumbnail_path")).get("skin_ratio") or 0.0) >= 0.12
            and not inspect_product_image_visual_traits(by_id[rid].get("absolute_path") or by_id[rid].get("thumbnail_path")).get("has_outer_box_or_annotations")
            and role(by_id[rid]) != "dimensions"
            for rid in result if rid in by_id
        )
        if has_clean_hand_anchor:
            pruned = [rid for rid in result if rid in by_id and role(by_id[rid]) != "dimensions"]
            if pruned:
                result = pruned
    if not result:
        return None
    return result[:max(1, cap)]


def remap_source_numbers(text, mapping, references):
    if not mapping:
        return text
    slots = {r["asset_id"]: r["picture_index"] for r in references if r.get("role") == "product"}
    def replace(match):
        source_id = mapping.get(match.group(1))
        if not source_id:
            return match.group(0)
        if source_id in slots:
            return f"<Picture {slots[source_id]}>"
        return "脚本指定"
    return SOURCE_INDEX.sub(replace, text)
