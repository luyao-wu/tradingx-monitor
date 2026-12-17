"""Paginate authorized sharing blocks without fetching anything from their text."""
import re

from .config import SOURCE
from .images import image_format


def wrap(font, text, size, width):
    for paragraph in text.splitlines():
        line = ""
        for word in re.findall(r"[a-zA-Z0-9]+|.", paragraph):
            for piece in ([word] if font.text_length(word, fontsize=size) <= width else word):
                if line and font.text_length(line + piece, fontsize=size) > width:
                    yield line.rstrip()
                    line = ""
                line += piece
        if line.strip():
            yield line.rstrip()


def render(report, blocks, read_chart, path):
    import pymupdf as pdf

    ink, accent, muted = (0.08, 0.14, 0.21), (0.01, 0.4, 0.39), (0.31, 0.39, 0.46)
    font = pdf.Font("cjk")
    title = f"Glassnode 链上周报   /   第 {report['week']} 周"
    link = SOURCE + "/sharing/" + report["id"]
    width, left, bottom = 519, 38, 792
    page = None
    y = 0

    def write(x, baseline, text, size, color):
        writer = pdf.TextWriter(page.rect)
        writer.append((x, baseline), text, font=font, fontsize=size)
        writer.write_text(page, color=color)

    def new_page():
        nonlocal page, y
        page = doc.new_page(width=595, height=842)
        page.draw_rect((38, 28, 43, 42), color=None, fill=accent)
        write(50, 39, title, 11, accent)
        write(489, 39, report["date"], 11, muted)
        page.draw_line((38, 804), (557, 804), color=(0.78, 0.84, 0.87), width=0.6)
        write(38, 822, "华尔街没有名字    /    查看原文", 10, muted)
        page.insert_link({"kind": pdf.LINK_URI, "from": pdf.Rect(38, 805, 208, 834), "uri": link})
        write(531, 822, f"{len(doc):02d}", 10, muted)
        y = 60

    def paragraph(text, size, leading, color, keep=0):
        nonlocal y
        lines = list(wrap(font, text, size, width))
        if not lines:
            return
        if y + len(lines) * leading + keep > bottom and y > 60:
            new_page()
        for line in lines:
            if y + leading > bottom:
                new_page()
            write(left, y + size, line, size, color)
            y += leading
        y += 10

    with pdf.open() as doc:
        doc.set_metadata({"title": report["title"], "subject": link})
        new_page()
        for index, block in enumerate(blocks):
            kind = block["type"]
            if kind == "image":
                data = read_chart(block["id"])
                with pdf.open(stream=data, filetype=image_format(data)[0]) as image:
                    rect = image[0].rect
                caption = block.get("caption", "")
                reserve = min(120, len(list(wrap(font, caption, 10, width))) * 16)
                height = min(635 - reserve, width * rect.height / rect.width)
                if y + height + reserve + 6 > bottom:
                    new_page()
                page.insert_image((left, y, left + width, y + height), stream=data)
                y += height + 6
                paragraph(caption, 10, 16, muted)
                y += 8
            elif kind == "heading":
                following = blocks[index + 1:index + 2]
                keep = 345 if following and following[0]["type"] == "image" else 88
                paragraph(block["text"], 16, 24, accent, keep)
            else:
                paragraph(block["text"], 12, 19, ink)
        doc.save(str(path), garbage=3, deflate=True)
    with pdf.open(path) as check:
        charts = sum(len(p.get_image_info()) for p in check)
        if charts != sum(b["type"] == "image" for b in blocks):
            raise ValueError("incomplete charts")
        return len(check), charts
