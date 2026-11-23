from collections import defaultdict
from datetime import datetime, timedelta
from io import BytesIO
import os
from pathlib import Path
from threading import Lock
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfbase.ttfonts import TTFont, TTFError
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

def register_report_font():
    font_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    for name in ("msyh.ttc", "simsun.ttc", "NotoSansSC-VF.ttf"):
        path = font_dir / name
        if path.is_file():
            try:
                font = TTFont("BalanceReport", str(path))
            except (OSError, TTFError):
                continue
            pdfmetrics.registerFont(font)
            return font.fontName
    fallback = UnicodeCIDFont("STSong-Light")
    pdfmetrics.registerFont(fallback)
    return fallback.fontName


FONT = register_report_font()
BUILD_LOCK = Lock()


def reading_time(started, reading):
    if reading.get("measured_at"):
        return reading["measured_at"]
    captured = started + timedelta(seconds=reading["seconds"])
    return captured.strftime("%Y-%m-%d %H:%M")


def form_entries(record, weekly):
    device = record["device"]
    started = datetime.fromisoformat(record["started"])
    checks = record["checks"]
    checked = {True: "是", False: "否", "na": "不适用"}
    rows = [
        ("校验日期", started.strftime("%Y-%m-%d" if weekly else "%Y-%m-%d %H:%M")),
        ("科室", device["location"]),
        ("天平唯一号", device["serial"]),
        ("量程／精度", "；".join(f'{r["max"]} g / {r["resolution_mg"]} mg' for r in device["ranges"])),
        ("内部校正方式", device.get("internal_mode", "手动触发")),
        ("清洁", checked.get(checks["clean"], "—")),
        ("水平调节", checked.get(checks["level"], "—")),
        ("内部校正是否通过", checked.get(checks["internal"], "—")),
        ("砝码盒唯一号", device["weight_box"]),
    ]
    for group, weight in enumerate(device["weights"], start=1):
        base = 3 * (group - 1)
        result = record["results"][base]
        rows.extend([
            (f"砝码标称质量 (L{group})", f'{weight["g"]} g'),
            (f'限度 (1 ± {device["tolerance"]}%) L{group}', f'{result["lo"]}～{result["hi"]} g'),
        ])
        for repeat in range(1, 4):
            reading = record["readings"][base + repeat - 1]
            result = record["results"][base + repeat - 1]
            raw = f'{reading["value"]} {reading["unit"]}'
            if not result["ok"]:
                raw += "（超限）"
            if len(device["ranges"]) > 1:
                raw += f' / 量程 {reading["range"]} g'
            rows.extend([
                (f"测量示值 (I{group}-{repeat})", raw),
                (f"测量时间 (I{group}-{repeat})", reading_time(started, reading)),
            ])
    rows.extend([
        ("外部校验结论", "通过" if record["decision"] == "pass" else "不通过"),
        ("备注", record["remark"]),
        ("检验人员签名", f'{record["submitter"]["name"]}（{record["submitter"]["id"]}）'),
        ("复核确认人签名", f'{record["reviewer"]["name"]}（{record["reviewer"]["id"]}）'),
        ("记录编号", record["id"]),
    ])
    if weekly:
        rows.append(("模板页尾说明", record["template"].get("footer") or "—"))
    return rows


def report_pages(records, layout):
    if layout == "daily":
        for record in records:
            yield record["template"]["title"], f'天平编号 {record["device"]["id"]}', [record]
        return
    weeks = defaultdict(list)
    for record in sorted(records, key=lambda r: (r["started"], r["id"])):
        date = datetime.fromisoformat(record["started"]).isocalendar()
        weeks[(record["device"]["id"], date.year, date.week)].append(record)
    for (device, year, week), entries in sorted(weeks.items()):
        for offset in range(0, len(entries), 5):
            yield "每周天平校验统计记录", f"天平编号 {device}　{year} 年第 {week} 周", entries[offset:offset+5]


def pdf(records, layout="daily"):
    weekly = layout == "weekly"
    stream = BytesIO()
    document = SimpleDocTemplate(stream, pagesize=landscape(A4) if weekly else A4,
                                 title="电子天平校验记录", leftMargin=31, rightMargin=31,
                                 topMargin=24, bottomMargin=24)
    title = ParagraphStyle("title", fontName=FONT, fontSize=17, leading=21, alignment=1)
    subtitle = ParagraphStyle("subtitle", fontName=FONT, fontSize=10, leading=13, alignment=1)
    cell = ParagraphStyle("cell", fontName=FONT, fontSize=8.5 if weekly else 9,
                          leading=10 if weekly else 11, wordWrap="CJK")
    story = []
    for page_title, subtitle_text, entries in report_pages(records, layout):
        if story:
            story.append(PageBreak())
        story.extend([Paragraph(escape(page_title), title), Paragraph(escape(subtitle_text), subtitle), Spacer(1, 8)])
        entry_columns = [form_entries(r, weekly) for r in entries]
        rows = []
        for columns in zip(*entry_columns):
            label = columns[0][0]
            if label.startswith("限度") and any(other != label for other, _ in columns):
                label = "判定限度 (g，按各次档案)"
            rows.append([label, *(value for _, value in columns)])
        values = [[Paragraph(escape(value).replace("\n", "<br/>"), cell) for value in row] for row in rows]
        label_width = 115 if weekly else 160
        col_width = (document.width - 12 - label_width) / len(entries)
        grid = Table(values, colWidths=[label_width, *([col_width] * len(entries))], repeatRows=1)
        grid.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e4edf0")),
            ("BACKGROUND", (0, 1), (0, -1), colors.HexColor("#f4f7f8")),
            ("GRID", (0, 0), (-1, -1), .35, colors.HexColor("#94a7ae")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 1 if weekly else 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 1 if weekly else 3),
        ]))
        story.append(grid)
        if not weekly and entries[0]["template"].get("footer"):
            story.extend([Spacer(1, 5), Paragraph(escape(entries[0]["template"]["footer"]), cell)])
    with BUILD_LOCK:
        document.build(story)
    return stream.getvalue()
