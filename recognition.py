"""Local video decoding, card identification and reading candidates."""
import logging
import re
from decimal import Decimal
from pathlib import Path

import cv2
import lcd

VERSION = "rapidocr-stable-3"
SCAN_RATE = 3
CARD_SECONDS = 35
_engine = None


def _get_engine():
    global _engine
    if _engine is None:
        from rapidocr_onnxruntime import RapidOCR
        _engine = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
    return _engine


def ocr_raw_digits(crop):
    result, _ = _get_engine()(crop, use_det=False, use_cls=False, use_rec=True)
    if not result:
        return ""
    line, confidence = result[0][-2:]
    return str(line).strip() if confidence >= 0.60 else ""


def _parse_reading_token(text, confidence):
    if confidence < 0.60:
        return None
    line = str(text).lower().replace(" ", "").replace(",", ".")
    match = re.fullmatch(r"([+-]?\d{1,9}(?:\.\d{1,8})?)(mg|g)?", line)
    if not match:
        return None
    number, unit = match[1], match[2] or ""
    if re.fullmatch(r"[+-]?0\d+(?:\.\d+)?", number):
        return None
    return number, unit


def open_video(path):
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened() or not cap.get(cv2.CAP_PROP_FPS):
        cap.release()
        raise ValueError("视频无法解码。请使用可以正常播放的 MP4 或 MOV。")
    return cap


def image_bytes(frame):
    ok, data = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 88])
    if not ok:
        raise ValueError("证据帧编码失败")
    return data.tobytes()


def seek(cap, seconds):
    cap.set(cv2.CAP_PROP_POS_MSEC, seconds * 1000)
    ok, frame = cap.read()
    return frame if ok else None


def evidence(path, seconds):
    cap = open_video(path)
    try:
        frame = seek(cap, seconds)
        if frame is None:
            raise ValueError("该秒数没有可用的视频画面")
        return image_bytes(frame)
    finally:
        cap.release()


def cards(cap, duration):
    detector = cv2.QRCodeDetector()
    found = set()
    has_p = has_t = False
    for k in range(min(CARD_SECONDS * SCAN_RATE, int(duration * SCAN_RATE))):
        frame = seek(cap, k / SCAN_RATE)
        if frame is None:
            continue
        h, w = frame.shape[:2]
        if w > 1280:
            frame = cv2.resize(frame, (1280, round(h * 1280 / w)))
        try:
            ok, values, _, _ = detector.detectAndDecodeMulti(frame)
            if not ok:
                code, _, _ = detector.detectAndDecode(frame)
                values = [code]
        except cv2.error:
            continue
        for v in values:
            token = v.strip().upper()
            if re.fullmatch(r"[PT]:[A-Za-z0-9_-]{1,24}", token):
                found.add(token)
                has_p = has_p or token.startswith("P:")
                has_t = has_t or token.startswith("T:")
        if has_p and has_t:
            break
    return found


def _scan_text_cards(cap, duration, user_card, device_lookup, qr_p=None, qr_t=None):
    """Detect printed/handwritten text cards and device serial labels in the opening window."""
    engine = _get_engine()
    target_user = user_card.strip().upper()
    seen_users = set(qr_p or ())
    target_seen = target_user in seen_users
    serial_hits = {}
    card_hits = {}
    unregistered_cards = set()
    limit = min(CARD_SECONDS, int(duration))
    for sec in range(0, limit + 1):
        frame = seek(cap, sec)
        if frame is None:
            continue
        h, w = frame.shape[:2]
        scale = 540.0 / max(1, w)
        small = cv2.resize(frame, (min(w, 540), max(48, round(h * min(1.0, scale)))))
        res, _ = engine(small, use_det=True, use_cls=False, use_rec=True)
        for _, txt, conf in res or ():
            if conf < 0.55:
                continue
            clean = str(txt).strip().upper()
            parts = set(re.findall(r"(?:[PT]:)?[A-Z0-9_-]{2,20}", clean))
            for tok in list(parts):
                if tok.startswith(("P:", "T:")):
                    parts.add(tok[2:])
            for tok in parts:
                if tok == target_user or tok == f"P:{target_user}":
                    target_seen = True
                    seen_users.add(target_user)
                    continue
                bare = tok[2:] if tok.startswith("P:") else tok
                if re.fullmatch(r"JY[A-Z0-9_-]{1,12}", bare):
                    seen_users.add(bare)
                    continue
                if tok.startswith("P:"):
                    seen_users.add(bare)
                    continue
                dev_key = tok[2:] if tok.startswith("T:") else tok
                matched = device_lookup(dev_key)
                if matched:
                    did = matched["id"].upper()
                    if matched.get("serial", "").upper() == dev_key:
                        serial_hits[did] = serial_hits.get(did, 0) + 1
                    else:
                        card_hits[did] = card_hits.get(did, 0) + 1
                elif tok.startswith("T:") or re.fullmatch(r"F\d{2,4}", dev_key):
                    unregistered_cards.add(dev_key)
        best_serial = max(serial_hits.values(), default=0)
        if target_seen and len(seen_users) <= 1 and (best_serial >= 4 or (card_hits and sec >= min(limit, 28))):
            break
    if not target_seen or (seen_users and seen_users != {target_user}):
        raise ValueError("未通过人员卡核验。请在片头35秒内清晰展示与登录账号一致的本人识别卡。")
    if qr_t and len(qr_t) == 1:
        did = next(iter(qr_t))
        dev = device_lookup(did)
        if not dev:
            raise ValueError("识别到的天平尚未登记。")
        return dev
    strong_serials = {k: v for k, v in serial_hits.items() if v >= 2}
    if len(strong_serials) == 1:
        chosen_id = next(iter(strong_serials))
    elif len(strong_serials) > 1:
        chosen_id = max(strong_serials, key=strong_serials.get)
    elif len(card_hits) == 1:
        chosen_id = next(iter(card_hits))
    elif len(card_hits) > 1:
        chosen_id = max(card_hits, key=card_hits.get)
    elif unregistered_cards:
        raise ValueError("识别到的天平尚未登记。")
    else:
        raise ValueError("视频开头应清晰展示一张已登记的天平识别卡。")
    dev = device_lookup(chosen_id)
    if not dev:
        raise ValueError("识别到的天平尚未登记。")
    return dev


def ocr(crop):
    if crop.shape[0] < 100:
        scale = min(3, 100 / max(1, crop.shape[0]))
        crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    if crop.shape[1] > 600:
        crop = cv2.resize(crop, None, fx=600 / crop.shape[1], fy=600 / crop.shape[1])
    result, _ = _get_engine()(crop, use_det=False, use_cls=False, use_rec=True)
    if not result:
        return None
    line, confidence = result[0][-2:]
    return _parse_reading_token(line, confidence)


def _det_ocr(crop):
    h, w = crop.shape[:2]
    if w > 440:
        crop = cv2.resize(crop, (440, max(32, round(h * 440 / w))))
    result, _ = _get_engine()(crop, use_det=True, use_cls=False, use_rec=True)
    if not result:
        return None
    nums, units, g_like = [], [], []
    for box, txt, conf in result:
        cy = sum(pt[1] for pt in box) / 4.0
        cx = sum(pt[0] for pt in box) / 4.0
        bw = max(1.0, box[1][0] - box[0][0])
        bh = max(1.0, box[2][1] - box[0][1])
        u = str(txt).strip().lower()
        if conf >= 0.45 and u in ("g", "mg"):
            units.append((cy, cx, u, box))
            continue
        if conf >= 0.45 and u in ("9", "q"):
            g_like.append((cy, cx, bw, bh, box))
        if conf < 0.65:
            continue
        parsed = _parse_reading_token(txt, conf)
        if parsed:
            val, unit = parsed
            nums.append((bw * bh, cy, cx, val, unit, box))
    if not nums:
        return None
    _, cy, _, val, unit, nbox = max(nums, key=lambda item: item[0])
    nh = max(1.0, nbox[2][1] - nbox[0][1])
    for box, txt, conf in result:
        if box is nbox or conf < 0.50:
            continue
        if not any(ch.isdigit() for ch in str(txt)):
            continue
        ocy = sum(pt[1] for pt in box) / 4.0
        obh = max(1.0, box[2][1] - box[0][1])
        if abs(ocy - cy) <= nh * 0.5 and obh >= nh * 0.65:
            if box[0][0] <= nbox[1][0] + nh * 0.6 and box[1][0] >= nbox[0][0] - nh * 0.6:
                return None
    if not unit and units:
        same_line = [u for u in units if abs(u[0] - cy) <= nh * 0.9 and u[3][0][0] > nbox[1][0] - 12]
        if same_line:
            unit = min(same_line, key=lambda u: abs(u[1] - nbox[1][0]))[2]
    if not unit and "." in val and g_like:
        # Isolated lowercase 'g' in the unit slot is frequently misread by CRNN as '9' or 'q'.
        right_g = [g for g in g_like
                   if abs(g[0] - cy) <= nh * 0.9
                   and g[4][0][0] >= nbox[1][0] + 4
                   and g[3] <= nh * 0.75
                   and g[2] <= g[3] * 1.15]
        if right_g:
            unit = "g"
    return val, unit


def _crop_roi(frame, roi):
    h, w = frame.shape[:2]
    x, y, rw, rh = roi
    return frame[round(y * h):round((y + rh) * h), round(x * w):round((x + rw) * w)]


def _find_strip_roi(cap, duration, start_seconds=0):
    """Locate main reading row horizontally and vertically to tolerate mount shifts."""
    engine = _get_engine()
    for offset in (2, 8, 15, 22, 30, 38):
        t = start_seconds + offset
        if t >= duration:
            continue
        frame = seek(cap, t)
        if frame is None:
            continue
        fh, fw = frame.shape[:2]
        by0, by1 = round(0.50 * fh), round(0.84 * fh)
        bx0, bx1 = round(0.04 * fw), round(0.96 * fw)
        band = frame[by0:by1, bx0:bx1]
        if not band.size:
            continue
        sm_w = min(540, band.shape[1])
        sm = cv2.resize(band, (sm_w, max(48, round(band.shape[0] * sm_w / band.shape[1]))))
        res, _ = engine(sm, use_det=True, use_cls=False, use_rec=True)
        if not res:
            continue
        sx = band.shape[1] / sm.shape[1]
        sy = band.shape[0] / sm.shape[0]
        for box, txt, conf in res:
            bh = box[2][1] - box[0][1]
            if bh < 22 or conf < 0.7 or not _parse_reading_token(txt, conf):
                continue
            cy = sum(pt[1] for pt in box) / 4.0
            row_boxes = [b for b, _, _ in res if abs(sum(pt[1] for pt in b) / 4.0 - cy) <= bh * 0.9]
            ry0 = min(min(pt[1] for pt in b) for b in row_boxes)
            ry1 = max(max(pt[1] for pt in b) for b in row_boxes)
            rx0 = min(min(pt[0] for pt in b) for b in row_boxes)
            rx1 = max(max(pt[0] for pt in b) for b in row_boxes)
            fy0 = max(0.0, (by0 + (ry0 - bh * 0.25) * sy) / fh)
            fy1 = min(1.0, (by0 + (ry1 + bh * 0.25) * sy) / fh)
            fx0 = max(0.04, (bx0 + rx0 * sx) / fw - 0.38)
            fx1 = min(0.98, (bx0 + rx1 * sx) / fw + 0.08)
            if fy1 > fy0 + 0.03 and fx1 > fx0 + 0.20:
                return [fx0, fy0, fx1 - fx0, fy1 - fy0]
    return None


def classify(value, unit, weights):
    grams = Decimal(value) / (1000 if unit == "mg" else 1)
    if grams <= 0:
        return None
    index = min(range(len(weights)), key=lambda i: abs(grams - Decimal(weights[i]["g"])))
    nominal = Decimal(weights[index]["g"])
    return index if abs(grams - nominal) <= nominal * Decimal("0.25") else None


def infer_range(value, unit, device, weight):
    """Use displayed precision when it uniquely identifies a compatible range."""
    places = len(value.partition(".")[2])
    display_mg = Decimal(10) ** (-places) * (1000 if unit == "g" else 1)
    grams = Decimal(value) / (1000 if unit == "mg" else 1)
    matches = [r["max"] for r in device["ranges"]
               if Decimal(r["resolution_mg"]) == display_mg and
               max(grams, Decimal(weight["g"])) <= Decimal(r["max"])]
    return matches[0] if len(matches) == 1 else weight["range"]


def _weight_res_g(device, weight):
    ranges = device.get("ranges") or []
    matched = next((r for r in ranges if r.get("max") == weight.get("range")), ranges[0] if ranges else None)
    return Decimal(matched["resolution_mg"]) / 1000 if matched and matched.get("resolution_mg") else Decimal("0.0001")


def scan_readings(cap, fps, duration, device, progress, start_seconds=0):
    """Find stable values on the display. Unknown units stay unset for review."""
    portrait = cap.get(cv2.CAP_PROP_FRAME_HEIGHT) > cap.get(cv2.CAP_PROP_FRAME_WIDTH)
    mode = device.get("display_mode") or ("lcd_f002" if device.get("serial") == "SJS2605002" else "auto")
    wide_roi = [0.01, 0.56, 0.98, 0.26]
    roi = (device.get("portrait_roi") if portrait else None) or device["roi"]
    decoder = "ocr"
    locked = False
    if portrait:
        if mode == "lcd_f002":
            decoder = "lcd_f002"
            for offset in (2, 8, 15, 22):
                if start_seconds + offset >= duration:
                    continue
                probe = seek(cap, start_seconds + offset)
                if probe is None:
                    continue
                framed_w, val_w = lcd.read(_crop_roi(probe, wide_roi))
                if framed_w and val_w is not None:
                    roi, locked = wide_roi, True
                    break
                framed_r, val_r = lcd.read(_crop_roi(probe, roi))
                if framed_r and val_r is not None:
                    locked = True
                    break
        elif mode == "lcd_black":
            decoder = "lcd_black"
            for offset in (2, 8, 15, 22):
                if start_seconds + offset >= duration:
                    continue
                probe = seek(cap, start_seconds + offset)
                if probe is None:
                    continue
                framed_w, val_w = lcd.read_black(_crop_roi(probe, wide_roi), ocr_raw_digits)
                if framed_w and val_w is not None:
                    roi, locked = wide_roi, True
                    break
                framed_r, val_r = lcd.read_black(_crop_roi(probe, roi), ocr_raw_digits)
                if framed_r and val_r is not None:
                    locked = True
                    break
        elif mode == "ocr":
            sroi = _find_strip_roi(cap, duration, start_seconds)
            if sroi:
                roi, decoder, locked = sroi, "det_ocr", True
        else:
            for offset in (2, 8, 15, 22):
                if start_seconds + offset >= duration:
                    continue
                probe = seek(cap, start_seconds + offset)
                if probe is None:
                    continue
                framed_blk, val_blk = lcd.read_black(_crop_roi(probe, wide_roi), ocr_raw_digits)
                if framed_blk and val_blk is not None:
                    roi, decoder, locked = wide_roi, "lcd_black", True
                    break
                framed_grey, val_grey = lcd.read(_crop_roi(probe, wide_roi))
                if framed_grey and val_grey is not None:
                    roi, decoder, locked = wide_roi, "lcd_f002", True
                    break
            else:
                sroi = _find_strip_roi(cap, duration, start_seconds)
                if sroi:
                    roi, decoder, locked = sroi, "det_ocr", True
    stable_seconds = float(device.get("stable_seconds", 2))
    weights = device["weights"]
    group_res_g = [_weight_res_g(device, w) for w in weights]
    min_nominal = min(Decimal(w["g"]) for w in weights)
    zero_limit = min(Decimal("0.005"), min_nominal * Decimal("0.002"))
    allow_int_guess = any(Decimal(r["resolution_mg"]) >= 1000 for r in device.get("ranges", []))
    readings = [[] for _ in weights]
    candidate = None
    cand_grams = None
    stable_start = None
    last_group = None
    cleared = True
    zero_streak = 0
    prev_patch = None
    det_patch = None
    det_cached = None
    det_time = -999.0
    interval = max(1, round(fps / SCAN_RATE))
    frame_no = int(start_seconds * fps)
    cap.set(cv2.CAP_PROP_POS_FRAMES, frame_no)
    while cap.grab():
        if frame_no % interval == 0:
            ok, frame = cap.retrieve()
            if not ok:
                break
            seconds = frame_no / fps
            crop = _crop_roi(frame, roi)
            value = None
            if crop.size and crop.std() > 8:
                if decoder == "lcd_f002":
                    framed, value = lcd.read(crop)
                    if not framed and not locked:
                        wide_crop = _crop_roi(frame, wide_roi)
                        framed, value = lcd.read(wide_crop)
                        if framed:
                            roi, locked = wide_roi, True
                    if not framed and not locked:
                        value = ocr(crop)
                elif decoder == "lcd_black":
                    framed, value = lcd.read_black(crop, ocr_raw_digits)
                    if not framed and not locked:
                        wide_crop = _crop_roi(frame, wide_roi)
                        framed, value = lcd.read_black(wide_crop, ocr_raw_digits)
                        if framed:
                            roi, locked = wide_roi, True
                    if not framed and not locked:
                        value = ocr(crop)
                elif decoder == "det_ocr":
                    patch = cv2.resize(cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY), (200, 40))
                    moving = prev_patch is not None and cv2.absdiff(patch, prev_patch).mean() > 5.0
                    prev_patch = patch
                    if not moving:
                        if det_patch is not None and det_cached and det_cached[1] and seconds - det_time < 3.0:
                            diff = cv2.absdiff(patch, det_patch)
                            if diff.mean() <= 2.2 and (diff > 18).mean() <= 0.008:
                                value = det_cached
                            else:
                                det_cached = _det_ocr(crop)
                                det_patch, det_time = patch, seconds
                                value = det_cached
                        else:
                            det_cached = _det_ocr(crop)
                            det_patch, det_time = patch, seconds
                            value = det_cached
                else:
                    value = ocr(crop)
            group = None
            grams = None
            if value:
                number, unit = value
                num_dec = Decimal(number)
                grams = (num_dec / 1000 if unit == "mg" else num_dec) if unit else None
                if num_dec == 0 or (grams is not None and abs(grams) <= zero_limit):
                    zero_streak += 1
                    if zero_streak >= 2:
                        cleared = True
                else:
                    zero_streak = 0
                    if unit:
                        group = classify(number, unit, weights)
                    elif "." in number or allow_int_guess:
                        possible = {classify(number, u, weights) for u in ("g", "mg")} - {None}
                        if len(possible) == 1:
                            group = possible.pop()
            else:
                zero_streak = 0
            key = (group, value) if group is not None else None
            if key != candidate:
                same_settled = (
                    key is not None and candidate is not None and group == candidate[0]
                    and unit and unit == candidate[1][1]
                    and grams is not None and cand_grams is not None
                    and abs(grams - cand_grams) <= group_res_g[group] * 2
                )
                candidate, cand_grams = key, grams
                if not same_settled:
                    stable_start = seconds
            if (key is not None and seconds - stable_start >= stable_seconds - 0.02
                    and len(readings[group]) < 3 and (group != last_group or cleared)):
                reading = {"value": number, "unit": unit, "seconds": round(seconds, 3),
                           "source": "OCR" if unit else "OCR · 单位待核对",
                           "range": infer_range(number, unit, device, weights[group]) if unit else weights[group]["range"]}
                readings[group].append(reading)
                last_group, cleared = group, False
            elif (key is not None and group == last_group and not cleared and unit
                  and readings[group] and not readings[group][-1]["unit"]
                  and number == readings[group][-1]["value"]
                  and seconds - stable_start >= stable_seconds - 0.02):
                # A readable unit later in the same weighing can complete its candidate.
                readings[group][-1].update(unit=unit, seconds=round(seconds, 3), source="OCR",
                                           range=infer_range(number, unit, device, weights[group]))
            if frame_no % (interval * 18) == 0:
                progress(min(96, 10 + int(86 * seconds / duration)))
            if all(len(group_readings) == 3 and all(r["unit"] for r in group_readings)
                   for group_readings in readings):
                break
        frame_no += 1
    return readings


def analyze(path, user_card, device_lookup, progress):
    cap = open_video(path)
    try:
        fps = cap.get(cv2.CAP_PROP_FPS)
        duration = cap.get(cv2.CAP_PROP_FRAME_COUNT) / fps
        if not 0 < duration <= 3600:
            raise ValueError("无法读取视频时长，或视频超过60分钟")
        codes = cards(cap, duration)
        qr_p = {c[2:] for c in codes if c.startswith("P:")}
        qr_t = {c[2:] for c in codes if c.startswith("T:")}
        target = user_card.strip().upper()
        if qr_p and qr_p != {target}:
            raise ValueError("未通过人员卡核验。请在片头35秒内清晰展示与登录账号一致的本人识别卡。")
        if qr_p == {target} and len(qr_t) == 1:
            device = device_lookup(next(iter(qr_t)))
            if not device:
                raise ValueError("识别到的天平尚未登记。")
        else:
            if len(qr_t) > 1:
                raise ValueError("视频开头应清晰展示一张已登记的天平二维码。")
            device = _scan_text_cards(cap, duration, user_card, device_lookup, qr_p, qr_t)
        if not device.get("active", True):
            raise ValueError("识别到的天平已停用，请由复核人员确认档案状态。")
        readings = scan_readings(cap, fps, duration, device, progress)
        return device, readings, duration
    finally:
        cap.release()
