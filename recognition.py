"""Local video decoding, card identification and reading candidates."""
import logging
import re
from decimal import Decimal
from pathlib import Path

import cv2
import lcd

VERSION = "rapidocr-stable-2"
SCAN_RATE = 3
CARD_SECONDS = 20
_engine = None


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
        found.update(v.strip().upper() for v in values
                     if re.fullmatch(r"[PT]:[A-Za-z0-9_-]{1,24}", v.strip()))
    return found


def ocr(crop):
    global _engine
    if _engine is None:
        from rapidocr_onnxruntime import RapidOCR
        _engine = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
    if crop.shape[0] < 100:
        scale = min(3, 100 / max(1, crop.shape[0]))
        crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    if crop.shape[1] > 600:
        crop = cv2.resize(crop, None, fx=600 / crop.shape[1], fy=600 / crop.shape[1])
    result, _ = _engine(crop, use_det=False, use_cls=False, use_rec=True)
    if not result:
        return None
    line, confidence = result[0][-2:]
    line = str(line).lower().replace(" ", "").replace(",", ".")
    match = re.fullmatch(r"([+-]?\d{1,9}(?:\.\d{1,8})?)(mg|g)?", line)
    if not match or confidence < 0.60:
        return None
    return match[1], match[2] or ""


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


def scan_readings(cap, fps, duration, device, progress, start_seconds=0):
    """Find stable values on the display. Unknown units stay unset for review."""
    portrait = cap.get(cv2.CAP_PROP_FRAME_HEIGHT) > cap.get(cv2.CAP_PROP_FRAME_WIDTH)
    mode = device.get("display_mode") or ("lcd_f002" if device.get("serial") == "SJS2605002" else "auto")
    segmented = portrait and mode == "lcd_f002"
    x, y, rw, rh = (device.get("portrait_roi") if portrait else None) or device["roi"]
    stable_seconds = float(device.get("stable_seconds", 2))
    weights = device["weights"]
    readings = [[] for _ in weights]
    candidate = None
    stable_start = None
    last_group = None
    cleared = True
    zero_streak = 0
    interval = max(1, round(fps / SCAN_RATE))
    frame_no = int(start_seconds * fps)
    cap.set(cv2.CAP_PROP_POS_FRAMES, frame_no)
    while cap.grab():
        if frame_no % interval == 0:
            ok, frame = cap.retrieve()
            if not ok:
                break
            seconds = frame_no / fps
            h, w = frame.shape[:2]
            crop = frame[round(y*h):round((y+rh)*h), round(x*w):round((x+rw)*w)]
            value = None
            if crop.size and crop.std() > 8:
                framed, value = lcd.read(crop) if segmented else (False, None)
                if not framed:
                    value = ocr(crop)
            group = None
            if value:
                number, unit = value
                if Decimal(number) == 0:
                    zero_streak += 1
                    if zero_streak >= 2:
                        cleared = True
                else:
                    zero_streak = 0
                    if unit:
                        group = classify(number, unit, weights)
                    else:
                        possible = {classify(number, u, weights) for u in ("g", "mg")} - {None}
                        if len(possible) == 1:
                            group = possible.pop()
            else:
                zero_streak = 0
            key = (group, value) if group is not None else None
            if key != candidate:
                candidate, stable_start = key, seconds
            if (key is not None and seconds - stable_start >= stable_seconds - 1e-9
                    and len(readings[group]) < 3 and (group != last_group or cleared)):
                reading = {"value": number, "unit": unit, "seconds": round(seconds, 3),
                           "source": "OCR" if unit else "OCR · 单位待核对",
                           "range": infer_range(number, unit, device, weights[group]) if unit else weights[group]["range"]}
                readings[group].append(reading)
                last_group, cleared = group, False
            elif (key is not None and group == last_group and not cleared and unit
                  and readings[group] and not readings[group][-1]["unit"]
                  and number == readings[group][-1]["value"]
                  and seconds - stable_start >= stable_seconds - 1e-9):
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
        personnel = {c for c in codes if c.startswith("P:")}
        if personnel != {"P:" + user_card}:
            raise ValueError("未通过人员卡核验。请在片头20秒内清晰展示与登录账号一致的本人识别卡。")
        devices = {c[2:] for c in codes if c.startswith("T:")}
        if len(devices) != 1:
            raise ValueError("视频开头应清晰展示一张已登记的天平二维码。")
        device = device_lookup(next(iter(devices)))
        if not device:
            raise ValueError("识别到的天平尚未登记。")
        if not device.get("active", True):
            raise ValueError("识别到的天平已停用，请由复核人员确认档案状态。")
        readings = scan_readings(cap, fps, duration, device, progress)
        return device, readings, duration
    finally:
        cap.release()
