"""Read the F002 segmented display when its screen frame is visible."""

import cv2
import numpy as np

SCREEN_WIDTH = 360
SCREEN_HEIGHT = 82
# Segment order: top, middle, bottom, upper left/right, lower left/right.
SEGMENTS = {
    "1011111": "0", "0000101": "1", "1110110": "2", "1110101": "3",
    "0101101": "4", "1111001": "5", "1111011": "6", "1000101": "7",
    "1111111": "8", "1111101": "9",
}


def dark_mask(gray, window, offset):
    return cv2.adaptiveThreshold(cv2.GaussianBlur(gray, (3, 3), 0), 255,
                                 cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, window, offset)


def _quad_corners(hull):
    area = cv2.contourArea(hull)
    arc = cv2.arcLength(hull, True)
    for eps in (0.02, 0.03, 0.015):
        approx = cv2.approxPolyDP(hull, eps * arc, True).reshape(-1, 2)
        if len(approx) == 4 and cv2.isContourConvex(approx):
            pts = approx
            break
    else:
        rect = cv2.minAreaRect(hull)
        rect_area = rect[1][0] * rect[1][1]
        if rect_area <= 0 or area / rect_area < 0.85:
            return None
        pts = cv2.boxPoints(rect)
    corners = pts[pts[:, 0].argsort()]
    left = sorted(corners[:2], key=lambda point: point[1])
    right = sorted(corners[2:], key=lambda point: point[1])
    return np.float32([left[0], right[0], right[1], left[1]])


def _warp_bezel(crop, out_size, black=False):
    if crop.size == 0:
        return None
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    scale = 480.0 / max(1, gray.shape[1])
    small = cv2.resize(gray, (480, max(48, round(gray.shape[0] * scale))))
    if black:
        _, mask = cv2.threshold(small, 100, 255, cv2.THRESH_BINARY_INV)
        min_w, min_h, min_ar, max_ar = 200, 45, 2.8, 5.6
    else:
        mask = dark_mask(small, 31, 10)
        min_w, min_h, min_ar, max_ar = 210, 40, 2.8, 6.2
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None
    for cnt in sorted(contours, key=cv2.contourArea, reverse=True)[:6]:
        hull = cv2.convexHull(cnt)
        _, _, width, height = cv2.boundingRect(hull)
        if width < min_w or height < min_h or not (min_ar <= width / height <= max_ar):
            continue
        source = _quad_corners(hull)
        if source is None:
            continue
        w_out, h_out = out_size
        target = np.float32([[0, 0], [w_out - 1, 0], [w_out - 1, h_out - 1], [0, h_out - 1]])
        flat = cv2.warpPerspective(small, cv2.getPerspectiveTransform(source, target), (w_out, h_out))
        med = float(np.median(flat))
        if black and med >= 95:
            continue
        if not black and med < 65:
            continue
        return flat
    return None


def screen_mask(crop):
    """Undo tilt using the four sides of the physical grey LCD frame."""
    flat = _warp_bezel(crop, (SCREEN_WIDTH, SCREEN_HEIGHT), black=False)
    if flat is None:
        return None
    return dark_mask(flat, 25, 9)


def coverage(mask, left, top, right, bottom):
    h, w = mask.shape[:2]
    l, r = max(0, min(w, left)), max(0, min(w, right))
    t, b = max(0, min(h, top)), max(0, min(h, bottom))
    if r <= l or b <= t:
        return 0.0
    region = mask[t:b, l:r]
    return cv2.countNonZero(region) / region.size


def read(crop):
    mask = screen_mask(crop)
    if mask is None:
        return False, None
    # The unit indicator goes blank while this balance is still settling.
    unit = ""
    if coverage(mask, 315, 31, 335, 55) >= .18:
        unit = "mg" if coverage(mask, 285, 32, 311, 49) >= .16 else "g"
    _, _, components, centers = cv2.connectedComponentsWithStats(mask)
    dot_positions = [int(center[0]) for (_, y, w, h, area), center in zip(components[1:], centers[1:])
                     if 35 <= y <= 52 and 2 <= w <= 8 and 2 <= h <= 8 and area >= 4]
    digits = []
    boxes = [
        (8, 6, 17, 12), (8, 24, 17, 31), (7, 43, 17, 49),
        (-1, 13, 7, 23), (17, 13, 25, 23), (-3, 33, 5, 42), (16, 33, 24, 42),
    ]
    slot_x = []
    for slot in range(8):
        x = round(23 + slot * 32.9)
        segments = "".join("1" if coverage(mask, x+a, b, x+c, d) >= .25 else "0" for a,b,c,d in boxes)
        if segments == "0000000":
            if digits and slot != 7:
                return True, None
            continue
        if segments not in SEGMENTS:
            return True, None
        digits.append(SEGMENTS[segments])
        slot_x.append(x)
    dot_slots = [i for i, x in enumerate(slot_x[:-1]) if any(x+20 <= dot <= x+31 for dot in dot_positions)]
    if len(dot_slots) != 1:
        if dot_slots:
            return True, None
        gaps = [(coverage(mask, x+24, 42, x+30, 49), i) for i, x in enumerate(slot_x[:-1])]
        best_cov, best_i = max(gaps, default=(0.0, -1))
        if best_cov < .09:
            return True, None
        dot_slots = [best_i]
    digits.insert(dot_slots[0] + 1, ".")
    sign = "-" if (coverage(mask, 8, 26, 20, 31) >= .3 and coverage(mask, 12, 22, 17, 26) < .25) else ""
    value = sign + "".join(digits)
    if not unit and any(digit not in "0.-" for digit in value):
        return True, None
    return True, (value, unit)


def read_black(crop, text_fn=None):
    """Read high-contrast white-on-black 7-segment display (e.g. Sartorius DZTP131209A)."""
    flat = _warp_bezel(crop, (400, 100), black=True)
    if flat is None:
        return False, None
    bg = int(np.median(flat))
    _, mask = cv2.threshold(flat, max(130, bg + 65), 255, cv2.THRESH_BINARY)
    cs_upper = (mask[25:53, :] > 0).sum(axis=0)
    upper_cols = [x for x in range(40, 336) if cs_upper[x] >= 3]
    if not upper_cols:
        return False, None
    first_x, last_x = min(upper_cols), max(upper_cols)
    has_g = coverage(mask, last_x + 32, 52, min(399, last_x + 70), 92) >= .08
    unit = ""
    if has_g:
        unit = "mg" if coverage(mask, last_x + 14, 52, last_x + 32, 92) >= .14 else "g"
    rs = (mask[65:86, first_x:last_x + 1] > 0).sum(axis=1)
    active_y = [65 + i for i, v in enumerate(rs) if v >= 15]
    y_bot = max(active_y) if active_y else 77
    cs_lo = (mask[max(25, y_bot - 20):max(26, y_bot - 5), :] > 0).sum(axis=0)
    cs_mid = (mask[27:max(28, y_bot - 6), :] > 0).sum(axis=0)
    spans, in_sp, s0 = [], False, 0
    for x in range(max(36, first_x - 4), min(338, last_x + 2)):
        if cs_mid[x] >= 3 and not in_sp:
            s0, in_sp = x, True
        elif cs_mid[x] < 3 and in_sp:
            spans.append((s0, x - 1))
            in_sp = False
    if in_sp:
        spans.append((s0, min(337, last_x + 1)))
    digit_spans = [(a, b) for a, b in spans if (b - a + 1) >= 4]
    if not digit_spans:
        return True, None
    if text_fn is None:
        from recognition import ocr_raw_digits
        text_fn = ocr_raw_digits
    strip = flat[20:min(100, y_bot + 6), max(36, digit_spans[0][0] - 8):min(399, last_x + 10)]
    raw = text_fn(strip)
    if not raw or not raw.isdigit() or len(raw) < 2:
        return True, None
    if not unit and any(ch != "0" for ch in raw):
        return True, None
    best_cov, dot_cx = 0.0, None
    for i in range(len(digit_spans) - 1):
        sub = cs_lo[digit_spans[i][0]:digit_spans[i][1] + 1]
        r_idx = [k for k, v in enumerate(sub) if v >= 3]
        rx_lo = digit_spans[i][0] + max(r_idx) if r_idx else digit_spans[i][1]
        rx = max(rx_lo, digit_spans[i][1] - 4)
        if coverage(mask, rx + 1, max(25, y_bot - 16), min(399, rx + 6), max(26, y_bot - 6)) >= .20:
            continue
        cov = coverage(mask, rx + 1, max(0, y_bot - 4), min(399, rx + 6), min(99, y_bot + 1))
        if cov > best_cov:
            best_cov, dot_cx = cov, rx + 3.5
    if dot_cx is None or best_cov < .25:
        return True, None
    right_digits = round((last_x - dot_cx - 4) / 35.6)
    dot_pos = len(raw) - right_digits
    if not 1 <= dot_pos < len(raw):
        return True, None
    sign_x1 = max(2, digit_spans[0][0] - 8)
    sign = "-" if (coverage(mask, max(2, sign_x1 - 24), 46, sign_x1, 56) >= .22
                   and coverage(mask, max(2, sign_x1 - 18), 38, sign_x1 - 4, 46) < .15) else ""
    value = f"{sign}{raw[:dot_pos]}.{raw[dot_pos:]}"
    return True, (value, unit)
