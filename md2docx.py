"""极简 Markdown -> DOCX，够用即可：标题/段落/列表/表格/代码块/引用/分隔线/粗体/行内代码。"""
import re
import sys
from pathlib import Path

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

BODY_FONT = "微软雅黑"
MONO_FONT = "Consolas"
ACCENT = RGBColor(0x2F, 0x6E, 0x5E)
DARK = RGBColor(0x22, 0x2A, 0x28)
GRAY = RGBColor(0x5A, 0x63, 0x60)


def set_east_asian(run_or_style, font_name):
    rpr = run_or_style._element.get_or_add_rPr()
    fonts = rpr.find(qn("w:rFonts"))
    if fonts is None:
        fonts = OxmlElement("w:rFonts")
        rpr.append(fonts)
    fonts.set(qn("w:eastAsia"), font_name)
    fonts.set(qn("w:ascii"), font_name)
    fonts.set(qn("w:hAnsi"), font_name)


def shade(paragraph_or_cell, hex_fill):
    pr = paragraph_or_cell._element.get_or_add_pPr() if hasattr(
        paragraph_or_cell._element, "get_or_add_pPr") else paragraph_or_cell._element.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), hex_fill)
    pr.append(shd)


def add_runs(par, text, size=10.5, color=DARK, base_font=BODY_FONT):
    """解析 **bold** 与 `code`。"""
    tokens = re.split(r"(\*\*.+?\*\*|`[^`]+`)", text)
    for tok in tokens:
        if not tok:
            continue
        if tok.startswith("**") and tok.endswith("**") and len(tok) > 4:
            inner = tok[2:-2]
            for sub in re.split(r"(`[^`]+`)", inner):
                if not sub:
                    continue
                if sub.startswith("`") and sub.endswith("`") and len(sub) > 2:
                    r = par.add_run(sub[1:-1])
                    r.font.name = MONO_FONT
                    r.font.size = Pt(size - 0.5)
                    r.font.color.rgb = RGBColor(0x9C, 0x3B, 0x2F)
                    set_east_asian(r, MONO_FONT)
                else:
                    r = par.add_run(sub)
                    r.font.name = base_font
                    r.font.size = Pt(size)
                    r.font.color.rgb = color
                    set_east_asian(r, base_font)
                r.bold = True
        elif tok.startswith("`") and tok.endswith("`") and len(tok) > 2:
            r = par.add_run(tok[1:-1])
            r.font.name = MONO_FONT
            r.font.size = Pt(size - 0.5)
            r.font.color.rgb = RGBColor(0x9C, 0x3B, 0x2F)
            set_east_asian(r, MONO_FONT)
        else:
            r = par.add_run(tok)
            r.font.name = base_font
            r.font.size = Pt(size)
            r.font.color.rgb = color
            set_east_asian(r, base_font)


def hr(doc):
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(6)
    p.paragraph_format.space_after = Pt(10)
    pPr = p._element.get_or_add_pPr()
    borders = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), "6")
    bottom.set(qn("w:space"), "1")
    bottom.set(qn("w:color"), "D8DEDB")
    borders.append(bottom)
    pPr.append(borders)


def add_code_block(doc, lines):
    p = doc.add_paragraph()
    pf = p.paragraph_format
    pf.left_indent = Cm(0.4)
    pf.space_before = Pt(4)
    pf.space_after = Pt(8)
    pf.line_spacing = 1.02
    shade(p, "F4F6F5")
    for i, line in enumerate(lines):
        r = p.add_run(line)
        r.font.name = MONO_FONT
        r.font.size = Pt(9)
        r.font.color.rgb = RGBColor(0x24, 0x2E, 0x2B)
        set_east_asian(r, MONO_FONT)
        if i != len(lines) - 1:
            r.add_break()


def add_table(doc, rows):
    header, body = rows[0], rows[1:]
    t = doc.add_table(rows=1, cols=len(header))
    t.style = "Table Grid"
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    t.autofit = True
    for i, cell_text in enumerate(header):
        cell = t.rows[0].cells[i]
        cell.text = ""
        p = cell.paragraphs[0]
        p.paragraph_format.space_before = Pt(2)
        p.paragraph_format.space_after = Pt(2)
        add_runs(p, cell_text, size=9.5, color=RGBColor(0xFF, 0xFF, 0xFF))
        for r in p.runs:
            r.bold = True
        shade(cell, "2F6E5E")
    for row in body:
        cells = t.add_row().cells
        for i, cell_text in enumerate(row[: len(header)]):
            cells[i].text = ""
            p = cells[i].paragraphs[0]
            p.paragraph_format.space_before = Pt(2)
            p.paragraph_format.space_after = Pt(2)
            add_runs(p, cell_text, size=9.5)
    # 表头重复
    trPr = t.rows[0]._tr.get_or_add_trPr()
    th = OxmlElement("w:tblHeader")
    trPr.append(th)
    doc.add_paragraph().paragraph_format.space_after = Pt(0)


def split_row(line):
    s = line.strip().strip("|")
    return [c.strip() for c in s.split("|")]


def convert(md_path: Path, docx_path: Path, title: str):
    text = md_path.read_text(encoding="utf-8")
    lines = text.splitlines()

    doc = Document()
    sec = doc.sections[0]
    sec.left_margin = Cm(2.2)
    sec.right_margin = Cm(2.2)
    sec.top_margin = Cm(2.2)
    sec.bottom_margin = Cm(2.0)

    normal = doc.styles["Normal"]
    normal.font.name = BODY_FONT
    normal.font.size = Pt(10.5)
    normal.font.color.rgb = DARK
    set_east_asian(normal, BODY_FONT)
    normal.paragraph_format.line_spacing = 1.45
    normal.paragraph_format.space_after = Pt(6)

    for name, size in (("Heading 1", 20), ("Heading 2", 14.5), ("Heading 3", 12)):
        st = doc.styles[name]
        st.font.name = BODY_FONT
        st.font.size = Pt(size)
        st.font.bold = True
        st.font.color.rgb = ACCENT if name != "Heading 3" else DARK
        set_east_asian(st, BODY_FONT)
        st.paragraph_format.space_before = Pt(14)
        st.paragraph_format.space_after = Pt(6)
        st.paragraph_format.line_spacing = 1.2

    doc.core_properties.title = title

    i = 0
    first_h1 = True
    n = len(lines)
    while i < n:
        raw = lines[i]
        line = raw.rstrip()
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        # 代码块
        if stripped.startswith("```"):
            i += 1
            buf = []
            while i < n and not lines[i].strip().startswith("```"):
                buf.append(lines[i].rstrip("\n"))
                i += 1
            i += 1
            add_code_block(doc, buf or [""])
            continue

        # 分隔线
        if re.fullmatch(r"-{3,}|\*{3,}", stripped):
            hr(doc)
            i += 1
            continue

        # 表格
        if stripped.startswith("|") and i + 1 < n and re.match(r"^\s*\|[\s:\-|]+\|\s*$", lines[i + 1]):
            rows = [split_row(stripped)]
            i += 2
            while i < n and lines[i].strip().startswith("|"):
                rows.append(split_row(lines[i].strip()))
                i += 1
            add_table(doc, rows)
            continue

        # 标题
        m = re.match(r"^(#{1,4})\s+(.*)$", stripped)
        if m:
            level = min(len(m.group(1)), 3)
            htext = m.group(2).strip()
            if level == 1 and first_h1:
                p = doc.add_paragraph()
                p.paragraph_format.space_before = Pt(0)
                p.paragraph_format.space_after = Pt(4)
                add_runs(p, htext, size=24, color=ACCENT)
                for r in p.runs:
                    r.bold = True
                first_h1 = False
            else:
                p = doc.add_paragraph(style=f"Heading {level}")
                add_runs(p, htext, size={2: 14.5, 3: 12}.get(level, 20),
                         color=ACCENT if level == 2 else DARK)
                for r in p.runs:
                    r.bold = True
            i += 1
            continue

        # 引用
        if stripped.startswith(">"):
            buf = []
            while i < n and lines[i].strip().startswith(">"):
                buf.append(lines[i].strip().lstrip(">").strip())
                i += 1
            p = doc.add_paragraph()
            p.paragraph_format.left_indent = Cm(0.6)
            p.paragraph_format.space_before = Pt(4)
            p.paragraph_format.space_after = Pt(8)
            shade(p, "F1F4F2")
            add_runs(p, " ".join(buf), size=9.5, color=GRAY)
            continue

        # 任务列表 / 无序列表
        if re.match(r"^[-*+]\s+", stripped) or re.match(r"^-\s*\[[ xX]\]", stripped):
            item = re.sub(r"^[-*+]\s+(\[[ xX]\]\s*)?", "", stripped)
            if stripped.startswith("- ["):
                p = doc.add_paragraph()
                p.paragraph_format.left_indent = Cm(0.75)
                p.paragraph_format.space_after = Pt(3)
                p.paragraph_format.line_spacing = 1.35
                r = p.add_run("□  ")
                r.font.size = Pt(10.5)
                r.font.color.rgb = ACCENT
                set_east_asian(r, BODY_FONT)
            else:
                p = doc.add_paragraph(style="List Bullet")
                p.paragraph_format.space_after = Pt(3)
                p.paragraph_format.line_spacing = 1.35
            add_runs(p, item)
            i += 1
            continue

        # 有序列表
        m = re.match(r"^(\d+)\.\s+(.*)$", stripped)
        if m:
            p = doc.add_paragraph(style="List Number")
            p.paragraph_format.space_after = Pt(3)
            p.paragraph_format.line_spacing = 1.35
            add_runs(p, m.group(2))
            i += 1
            continue

        # 普通段落（合并连续行）
        buf = [stripped]
        i += 1
        while i < n and lines[i].strip() and not re.match(
                r"^(#{1,4}\s|[-*+]\s|\d+\.\s|>\s|\||```|-{3,}$)", lines[i].strip()):
            buf.append(lines[i].strip())
            i += 1
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.LEFT
        for idx, seg in enumerate(buf):
            if idx:
                p.add_run().add_break()
            add_runs(p, seg)

    doc.save(docx_path)
    print("saved", docx_path, round(docx_path.stat().st_size / 1024, 1), "KB")


if __name__ == "__main__":
    pairs = [
        ("网易存档转国际版_技术记录.md", "网易存档转国际版_技术记录.docx",
         "网易存档转国际版全记录"),
        ("视频解说脚本_网易存档转国际版.md", "视频解说脚本_网易存档转国际版.docx",
         "视频解说脚本：网易存档转国际版"),
    ]
    base = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent
    for src, dst, ttl in pairs:
        convert(base / src, base / dst, ttl)
