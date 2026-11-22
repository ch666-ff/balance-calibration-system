from datetime import datetime, timedelta
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

FONT = "STSong-Light"
pdfmetrics.registerFont(UnicodeCIDFont(FONT))


def pdf(records):
    stream = BytesIO()
    document = SimpleDocTemplate(stream, pagesize=A4, title="电子天平日常校验记录",
                                 leftMargin=32, rightMargin=32, topMargin=38, bottomMargin=36)
    title = ParagraphStyle("title",fontName=FONT,fontSize=20,leading=28,textColor=colors.HexColor("#123445"))
    body = ParagraphStyle("body",fontName=FONT,fontSize=10.5,leading=16,wordWrap="CJK")
    story = []
    for index, record in enumerate(records):
        if index:
            story.append(PageBreak())
        device = record["device"]
        dt = datetime.fromisoformat(record["started"])
        story.append(Paragraph(escape(record["template"]["title"]),title))
        story.append(Spacer(1,13))
        story.append(Paragraph(escape(f'天平编号 {device["id"]}　设备唯一号 {device["serial"]}　使用科室 {device["location"]}'),body))
        story.append(Paragraph(escape(f'砝码盒 {device["weight_box"]}　拍摄时间 {dt:%Y-%m-%d %H:%M}　允许误差 ±{device["tolerance"]}%'),body))
        ranges = "、".join(f'{r["max"]} g / {r["resolution_mg"]} mg' for r in device["ranges"])
        story.append(Paragraph(escape(f'量程与精度 {ranges}　内部校正方式 {device.get("internal_mode","手动触发")}'),body))
        c = record["checks"]
        story.append(Paragraph(f'清洁 {"是" if c["clean"] else "否"}　水平调节 {"是" if c["level"] else "否"}　内部校正 {"通过" if c["internal"] else "未通过"}',body))
        story.append(Spacer(1,12))
        rows = [["砝码(g)","次数","原始示值","允许范围(g)","量程(g)","读数时间","结果"]]
        for i, (reading, result) in enumerate(zip(record["readings"],record["results"])):
            captured = dt + timedelta(seconds=reading["seconds"])
            rows.append([device["weights"][i//3]["g"],str(i%3+1),reading["value"]+" "+reading["unit"],
                         result["lo"]+"～"+result["hi"],reading["range"],captured.strftime("%H:%M"),
                         "通过" if result["ok"] else "超限"])
        table = Table(rows,colWidths=[54,37,82,117,60,80,60],rowHeights=25)
        table.setStyle(TableStyle([("FONTNAME",(0,0),(-1,-1),FONT),
                                   ("FONTSIZE",(0,0),(-1,-1),9),
                                   ("BACKGROUND",(0,0),(-1,0),colors.HexColor("#123445")),
                                   ("TEXTCOLOR",(0,0),(-1,0),colors.white),
                                   ("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#f0f6f6")]),
                                   ("VALIGN",(0,0),(-1,-1),"MIDDLE"),("ALIGN",(0,0),(-1,-1),"CENTER")]))
        story.extend([table,Spacer(1,17)])
        decision = "通过" if record["decision"]=="pass" else "不通过"
        story.append(Paragraph(f'外部校验结论：{decision}',body))
        story.append(Paragraph(escape("备注："+record["remark"]),body))
        story.append(Paragraph(escape(f'检验确认 {record["submitter"]["name"]}（{record["submitter"]["id"]}）　复核确认 {record["reviewer"]["name"]}（{record["reviewer"]["id"]}）'),body))
        story.append(Paragraph(escape("记录编号："+record["id"]),body))
        if record["template"]["footer"]:
            story.append(Paragraph(escape(record["template"]["footer"]),body))
    document.build(story)
    return stream.getvalue()
