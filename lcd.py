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


def screen_mask(crop):
    """Undo tilt using the four sides of the physical LCD frame."""
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    gray = cv2.resize(gray, (436, 122))
    mask = dark_mask(gray, 31, 10)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None
    hull = max(map(cv2.convexHull, contours), key=cv2.contourArea)
    x, y, width, height = cv2.boundingRect(hull)
    if not (15 < x < 60 and y < 24 and 320 < width < 400 and 65 < height < 108):
        return None
    quad = cv2.approxPolyDP(hull, 6, True).reshape(-1, 2)
    if len(quad) != 4:
        return None
    corners = quad[quad[:, 0].argsort()]
    left = sorted(corners[:2], key=lambda point: point[1])
    right = sorted(corners[2:], key=lambda point: point[1])
    source = np.float32([left[0], right[0], right[1], left[1]])
    target = np.float32([[0, 0], [SCREEN_WIDTH-1, 0], [SCREEN_WIDTH-1, SCREEN_HEIGHT-1], [0, SCREEN_HEIGHT-1]])
    transform = cv2.getPerspectiveTransform(source, target)
    flat = cv2.warpPerspective(gray, transform, (SCREEN_WIDTH, SCREEN_HEIGHT))
    return dark_mask(flat, 25, 9)


def coverage(mask, left, top, right, bottom):
    region = mask[top:bottom, left:right]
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
                     if 39 <= y <= 48 and 2 <= w <= 7 and 2 <= h <= 7 and area >= 4]
    digits = []
    dots = 0
    for slot in range(8):
        x = round(23 + slot * 32.9)
        boxes = [
            (8, 6, 17, 12), (8, 24, 17, 31), (7, 43, 17, 49),
            (-1, 13, 7, 23), (17, 13, 25, 23), (-3, 33, 5, 42), (16, 33, 24, 42),
        ]
        segments = "".join("1" if coverage(mask, x+a, b, x+c, d) >= .25 else "0" for a,b,c,d in boxes)
        if segments == "0000000":
            if digits and slot != 7:
                return True, None
            continue
        if segments not in SEGMENTS:
            return True, None
        digits.append(SEGMENTS[segments])
        if any(x+20 <= dot <= x+31 for dot in dot_positions):
            digits.append(".")
            dots += 1
    if dots != 1 or not digits or digits[-1] == ".":
        return True, None
    sign = "-" if (coverage(mask, 8, 26, 20, 31) >= .3 and coverage(mask, 12, 22, 17, 26) < .25) else ""
    value = sign + "".join(digits)
    if not unit and any(digit not in "0.-" for digit in value):
        return True, None
    return True, (value, unit)
