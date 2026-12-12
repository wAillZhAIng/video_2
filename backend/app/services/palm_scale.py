"""Conservative image-space checks for an intact item on an open palm.

Compare the short axis of a chromatic item with the hand chord at the
same location. Skip ambiguous, clipped, occluded or unmeasurable frames.
"""
from pathlib import Path


def palm_ratio(bgr, palette=None):
    import cv2
    import numpy as np

    h, w = bgr.shape[:2]
    frame = cv2.resize(bgr, (round(480*w/h), 480))
    h, w = frame.shape[:2]
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    hue, sat, val = cv2.split(hsv)
    chroma = (sat >= 43) & (val >= 68)
    skin = (hue <= 22) & (sat >= 28) & (val >= 48)
    color = chroma & (hue > 23) & (hue < 177)
    if palette is not None:
        color &= palette[hue]
    mask = cv2.morphologyEx(color.astype('uint8'), cv2.MORPH_CLOSE, np.ones((9,9), 'uint8'))
    candidates = []
    for contour in cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]:
        (x, y), (a, b), angle = cv2.minAreaRect(contour)
        width, length = sorted([a, b])
        if width < 14 or length < 45 or not 1.25 < length/width < 5:
            continue
        if cv2.contourArea(contour) < 0.52 * a * b:
            continue
        if not (0.18*w < x < 0.82*w and 0.14*h < y < 0.86*h):
            continue
        theta = np.deg2rad(angle if a < b else angle+90)
        dx, dy = np.cos(theta), np.sin(theta)
        chords = []
        for offset in (-0.18, -0.08, 0, 0.08, 0.18):
            sides = []
            for sign in (-1, 1):
                t = np.arange(round(width*0.5), max(w,h))
                xx = np.rint(x - offset*length*dy + sign*t*dx).astype(int)
                yy = np.rint(y + offset*length*dx + sign*t*dy).astype(int)
                inside = (xx>=0) & (xx<w) & (yy>=0) & (yy<h)
                line = skin[yy[inside],xx[inside]]
                if len(line) < 12:
                    break
                gaps = np.flatnonzero(np.convolve((~line).astype(int), np.ones(7), 'valid') == 7)
                if not len(gaps) or gaps[0] < 5:
                    break
                sides.append(gaps[0])
            if len(sides)==2:
                chords.append(width+sum(sides))
        if len(chords) < 3 or np.std(chords) > 0.19*np.mean(chords):
            continue
        region = np.zeros_like(mask)
        cv2.drawContours(region, [contour], -1, 1, -1)
        peaks = np.bincount(hue[color & (region > 0)], minlength=180)
        hues = np.flatnonzero(peaks > peaks.sum()*0.01)
        lookup = np.zeros(180, dtype=bool)
        for v in hues:
            lookup[max(0,v-10):v+11] = True
        candidates.append((float(width / np.median(chords)), lookup))
    return candidates[0] if len(candidates)==1 else None


def inspect_palm_scale(video_path, palm_path):
    import cv2
    import numpy as np

    ref = cv2.imdecode(np.fromfile(Path(palm_path), dtype=np.uint8), cv2.IMREAD_COLOR)
    measured = palm_ratio(ref) if ref is not None else None
    if not measured:
        return {"checked": False, "reason": "no_clear_palm_reference"}
    base, palette = measured
    if not 0.12 <= base <= 0.8:
        return {"checked": False, "reason": "reference_out_of_range"}
    cap = cv2.VideoCapture(str(video_path))
    values = []
    try:
        frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        for i in range(1, 10):
            cap.set(cv2.CAP_PROP_POS_FRAMES, round(frames*i/10))
            ok, frame = cap.read()
            sample = palm_ratio(frame, palette) if ok else None
            if sample:
                values.append(round(sample[0], 3))
    finally:
        cap.release()
    report = {"reference":round(base, 3), "samples":values, "checked":False}
    if len(values) < 4 or np.std(values) > 0.16*np.mean(values):
        return {**report, "reason":"insufficient_stable_views"}
    factor = float(np.median(values)/base)
    return {**report, "checked":True, "relative_width":round(factor, 3),
            "passed":0.68 <= factor <= 1.32}
