"""
QDD - Excel exporter
Uses openpyxl (no pandas dependency, lighter).
"""
import io
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment


HEADERS = ["序号", "文件名", "相对路径", "扩展名", "类型分类", "关键词分类",
           "大小(字节)", "大小(可读)", "修改时间"]


def export_to_excel(files: list[dict]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "筛选结果"

    # header style
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="409EFF")
    for col, h in enumerate(HEADERS, start=1):
        c = ws.cell(row=1, column=col, value=h)
        c.font = header_font
        c.fill = header_fill
        c.alignment = Alignment(horizontal="center")

    for i, f in enumerate(files, start=2):
        ws.cell(row=i, column=1, value=i - 1)
        ws.cell(row=i, column=2, value=f["name"])
        ws.cell(row=i, column=3, value=f["rel_path"])
        ws.cell(row=i, column=4, value=f["ext"])
        ws.cell(row=i, column=5, value=f["category"])
        ws.cell(row=i, column=6, value=f["keyword_category"] or "")
        ws.cell(row=i, column=7, value=f["size"])
        ws.cell(row=i, column=8, value=f["size_human"])
        ws.cell(row=i, column=9, value=f["mtime_str"])

    # auto width (rough)
    widths = [6, 30, 40, 10, 12, 12, 14, 12, 20]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[chr(64 + i)].width = w

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
