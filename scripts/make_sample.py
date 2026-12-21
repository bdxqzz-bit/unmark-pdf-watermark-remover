"""Build the bundled sample PDF for the demo button.

Run with:  python scripts/make_sample.py
Requires Pillow (only for this build script, not at runtime).
"""

from __future__ import annotations

from pathlib import Path

import pymupdf as fitz
from PIL import Image
import io

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "static" / "sample-watermarked.pdf"

W, H = 595, 842
INK = (0.09, 0.14, 0.12)
GREEN = (0.05, 0.36, 0.29)
LIGHT_GREEN = (0.90, 0.94, 0.90)
CREAM = (0.975, 0.965, 0.94)
GREY = (0.40, 0.44, 0.42)
LINE = (0.82, 0.82, 0.78)
RUST = (0.74, 0.32, 0.19)


def make_stamp_png() -> bytes:
    """A transparent red rubber-stamp image built from vector text."""
    doc = fitz.open()
    page = doc.new_page(width=540, height=250)
    page.draw_rect(fitz.Rect(10, 10, 530, 240), color=(0.72, 0.16, 0.14), width=5, radius=0.06)
    page.draw_rect(fitz.Rect(24, 24, 516, 226), color=(0.72, 0.16, 0.14), width=1.5, radius=0.04)
    page.insert_text((66, 122), "SAMPLE COPY", fontsize=56, fontname="hebo", color=(0.72, 0.16, 0.14))
    page.insert_text((84, 178), "NORTHWIND & CO.  ·  NOT FOR FILING", fontsize=15, fontname="hebo", color=(0.72, 0.16, 0.14))
    pix = page.get_pixmap(matrix=fitz.Matrix(1, 1), alpha=True)
    png = pix.tobytes("png")
    doc.close()
    # The renderer produces straight alpha; make sure the transparent areas
    # stay transparent after insertion into other PDFs.
    image = Image.open(io.BytesIO(png)).convert("RGBA")
    out = io.BytesIO()
    image.save(out, format="PNG", optimize=True)
    return out.getvalue()


def para(page: fitz.Page, rect, text, size=10.5, color=INK, font="helv", lineheight=1.48, align=0):
    page.insert_textbox(fitz.Rect(rect), text, fontsize=size, fontname=font, color=color,
                        lineheight=lineheight, align=align)


def text_watermark(page: fitz.Page, word: str = "CONFIDENTIAL", color=(0.72, 0.2, 0.16), opacity=0.16):
    for y in (455, 610):
        page.insert_text(
            (72, y),
            word,
            fontsize=64,
            fontname="hebo",
            color=color,
            fill_opacity=opacity,
            morph=(fitz.Point(W / 2, y - 22), fitz.Matrix(-32)),
            overlay=True,
        )


def image_watermark(page: fitz.Page, png: bytes):
    page.insert_image(fitz.Rect(352, 692, 548, 783), stream=png, overlay=True)


def header(page: fitz.Page, section: str, page_no: int):
    page.draw_rect(fitz.Rect(0, 0, W, 8), color=GREEN, fill=GREEN)
    page.insert_text((48, 46), "NORTHWIND & CO.", fontsize=8.5, fontname="hebo", color=GREEN)
    page.insert_text((W - 48 - fitz.get_text_length(f"FIELD REPORT  /  {section.upper()}", fontname="helv", fontsize=7.5), 46),
                     f"FIELD REPORT  /  {section.upper()}", fontsize=7.5, fontname="helv", color=GREY)
    page.draw_line(fitz.Point(48, 58), fitz.Point(W - 48, 58), color=LINE, width=0.7)
    page.draw_line(fitz.Point(48, 798), fitz.Point(W - 48, 798), color=LINE, width=0.7)
    page.insert_text((48, 816), "Internal working document · Q3 2026", fontsize=7.5, fontname="helv", color=GREY)
    page.insert_text((W - 66, 816), f"{page_no:02d}", fontsize=8, fontname="hebo", color=GREEN)


def build():
    png = make_stamp_png()
    doc = fitz.open()

    # ---- Cover -----------------------------------------------------------
    p1 = doc.new_page(width=W, height=H)
    p1.draw_rect(fitz.Rect(0, 0, W, H), color=INK, fill=INK)
    p1.draw_rect(fitz.Rect(48, 64, 92, 70), color=(0.93, 0.64, 0.35), fill=(0.93, 0.64, 0.35))
    p1.insert_text((48, 102), "NORTHWIND & CO.", fontsize=10, fontname="hebo", color=(0.85, 0.9, 0.86))
    p1.insert_text((W - 160, 102), "FIELD REPORT  ·  03", fontsize=8.5, fontname="helv", color=(0.68, 0.76, 0.71))
    p1.insert_textbox(fitz.Rect(48, 180, 500, 360), "Quarterly\nfield report", fontsize=58, fontname="hebo",
                      color=CREAM, lineheight=1.02)
    p1.insert_textbox(fitz.Rect(48, 390, 430, 470),
                      "Water systems, community partnerships and the road to a resilient dry season.",
                      fontsize=15, fontname="helv", color=(0.79, 0.85, 0.81), lineheight=1.35)
    p1.draw_line(fitz.Point(48, 536), fitz.Point(300, 536), color=(0.3, 0.45, 0.39), width=0.8)
    p1.insert_text((48, 568), "PREPARED FOR", fontsize=7.5, fontname="hebo", color=(0.55, 0.66, 0.6))
    p1.insert_text((48, 588), "Board of Directors & Regional Partners", fontsize=11, fontname="helv", color=CREAM)
    p1.insert_text((330, 568), "PREPARED BY", fontsize=7.5, fontname="hebo", color=(0.55, 0.66, 0.6))
    p1.insert_text((330, 588), "Field Operations, North District", fontsize=11, fontname="helv", color=CREAM)
    p1.insert_text((48, 790), "21 SEPTEMBER 2026", fontsize=8, fontname="hebo", color=(0.55, 0.66, 0.6))
    p1.insert_text((W - 140, 790), "NORTHWIND & CO. · 2026", fontsize=8, fontname="hebo", color=(0.93, 0.64, 0.35))
    text_watermark(p1, color=(0.95, 0.93, 0.88), opacity=0.13)
    image_watermark(p1, png)

    # ---- Page 2: summary -------------------------------------------------
    p2 = doc.new_page(width=W, height=H)
    header(p2, "Executive summary", 2)
    p2.insert_text((48, 112), "01", fontsize=10, fontname="hebo", color=RUST)
    p2.insert_text((78, 112), "Executive summary", fontsize=25, fontname="hebo", color=INK)
    para(p2, (48, 136, 528, 236),
         "Between July and September, field teams completed 42 of 44 scheduled site visits across the north district. "
         "The programme delivered reliable water access to 3,180 additional households and reduced average pump downtime "
         "by 27 percent against the same period last year.")
    p2.draw_rect(fitz.Rect(48, 252, 548, 354), color=LINE, fill=LIGHT_GREEN)
    p2.draw_rect(fitz.Rect(48, 252, 54, 354), color=GREEN, fill=GREEN)
    p2.insert_text((74, 282), "THE HEADLINE", fontsize=8, fontname="hebo", color=GREEN)
    para(p2, (74, 292, 516, 346),
         "All twelve priority boreholes now have solar backup, and every community water committee has met at least "
         "twice since the start of the quarter.", size=12, lineheight=1.4)

    stats = [("3,180", "new households\nwith reliable access"), ("42 / 44", "site visits\ncompleted"),
             ("-27%", "average pump\ndowntime")]
    for i, (big, small) in enumerate(stats):
        x = 48 + i * 168
        p2.draw_line(fitz.Point(x, 386), fitz.Point(x + 148, 386), color=INK, width=1.2)
        p2.insert_text((x, 430), big, fontsize=30, fontname="hebo", color=GREEN)
        p2.insert_textbox(fitz.Rect(x, 444, x + 148, 490), small, fontsize=9, fontname="helv", color=GREY, lineheight=1.3)

    p2.insert_text((48, 530), "What changed this quarter", fontsize=13, fontname="hebo", color=INK)
    para(p2, (48, 548, 528, 660),
         "Three new solar arrays came online in Kora, Bela and West Mere. Each site now has remote monitoring, so "
         "technicians can spot falling pressure before a pump fails. The spare-parts store in Mere was reorganised "
         "after the August audit, cutting the average wait for a replacement valve from eleven days to four.\n\n"
         "Two visits were postponed because of flooding on the eastern road. Both have been rescheduled for the first "
         "week of October. No safety incidents were reported during the quarter.")
    p2.draw_rect(fitz.Rect(48, 684, 548, 766), color=LINE, fill=(0.985, 0.98, 0.965))
    p2.insert_text((66, 708), "A note on the numbers", fontsize=8, fontname="hebo", color=RUST)
    para(p2, (66, 716, 530, 760),
         "Household figures are based on committee registers collected during site visits and may be revised once "
         "the district census is published in November.", size=9.5, color=GREY, lineheight=1.35)
    text_watermark(p2)
    image_watermark(p2, png)

    # ---- Page 3: programme table ----------------------------------------
    p3 = doc.new_page(width=W, height=H)
    header(p3, "Programme status", 3)
    p3.insert_text((48, 112), "02", fontsize=10, fontname="hebo", color=RUST)
    p3.insert_text((78, 112), "Programme status", fontsize=25, fontname="hebo", color=INK)
    para(p3, (48, 136, 528, 176),
         "The table below lists every active site in the north district. Status is shown as at 20 September 2026.",
         size=10.5, color=GREY)
    cols = [48, 150, 292, 398, 474, 548]
    headers = ["SITE", "SYSTEM", "STATUS", "VISITS", "DOWNTIME"]
    y = 196
    p3.draw_rect(fitz.Rect(48, y, 548, y + 28), color=INK, fill=INK)
    for i, h in enumerate(headers):
        p3.insert_text((cols[i] + 9, y + 18), h, fontsize=7.5, fontname="hebo", color=CREAM)
    rows = [
        ("Kora", "Solar borehole", "Online", "6 / 6", "0.5 days"),
        ("Bela", "Solar borehole", "Online", "6 / 6", "0.8 days"),
        ("West Mere", "Hybrid pump", "Online", "5 / 6", "1.2 days"),
        ("East Mere", "Diesel backup", "Monitoring", "5 / 6", "2.4 days"),
        ("Tula", "Gravity feed", "Online", "6 / 6", "0.3 days"),
        ("Sena", "Solar borehole", "Online", "5 / 6", "0.9 days"),
        ("Oru", "Hand pump", "Review", "4 / 6", "3.1 days"),
        ("Vale", "Hybrid pump", "Online", "5 / 6", "1.0 days"),
        ("Pelu", "Solar borehole", "Online", "6 / 6", "0.4 days"),
        ("Ika", "Gravity feed", "Online", "5 / 6", "0.6 days"),
        ("Nara", "Diesel backup", "Upgrade due", "5 / 6", "2.8 days"),
        ("Umi", "Solar borehole", "Online", "6 / 6", "0.5 days"),
    ]
    y += 28
    for idx, row in enumerate(rows):
        rh = 29
        if idx % 2 == 1:
            p3.draw_rect(fitz.Rect(48, y, 548, y + rh), color=CREAM, fill=CREAM)
        p3.draw_rect(fitz.Rect(48, y, 548, y + rh), color=LINE, width=0.5)
        status_color = RUST if row[2] in ("Review", "Upgrade due", "Monitoring") else GREEN
        for i, val in enumerate(row):
            p3.insert_text((cols[i] + 9, y + 19), val, fontsize=8.4, fontname="helv",
                           color=status_color if i == 2 else INK)
        y += rh
    para(p3, (48, 580, 528, 640),
         "Sites marked for review will receive a follow-up visit before the end of October. Upgrades at Nara are "
         "funded through the existing district maintenance budget.", size=9.5, color=GREY, lineheight=1.45)
    p3.insert_text((48, 672), "Notes from the field", fontsize=13, fontname="hebo", color=INK)
    para(p3, (48, 690, 312, 788),
         "Technicians in Oru found that the hand pump handle had worn unevenly. A replacement was fitted on site, "
         "and the committee will track usage daily until the next visit.")
    p3.draw_rect(fitz.Rect(336, 676, 548, 776), color=LINE, fill=(0.985, 0.98, 0.965))
    p3.insert_text((352, 700), "NEXT MILESTONE", fontsize=7.5, fontname="hebo", color=RUST)
    p3.insert_text((352, 728), "15 October", fontsize=22, fontname="hebo", color=GREEN)
    p3.insert_text((352, 748), "All upgrade works complete", fontsize=9, fontname="helv", color=INK)
    text_watermark(p3)
    image_watermark(p3, png)

    # ---- Page 4: community impact ----------------------------------------
    p4 = doc.new_page(width=W, height=H)
    header(p4, "Community impact", 4)
    p4.insert_text((48, 112), "03", fontsize=10, fontname="hebo", color=RUST)
    p4.insert_text((78, 112), "Community impact", fontsize=25, fontname="hebo", color=INK)
    para(p4, (48, 136, 528, 214),
         "Water committees are the backbone of the programme. This quarter, 38 committees submitted complete "
         "maintenance logs, up from 29 in the previous quarter. The rise follows a short training refresh and a "
         "simpler log sheet designed with committee secretaries.")
    p4.draw_line(fitz.Point(298, 232), fitz.Point(298, 420), color=LINE, width=0.7)
    p4.insert_text((48, 258), "Training completed", fontsize=12, fontname="hebo", color=INK)
    para(p4, (48, 274, 280, 350),
         "Nine refresher sessions took place across seven communities. In total, 164 committee members took part, "
         "including 71 women. Each session covered pump safety, basic record keeping and how to report a fault.")
    p4.insert_text((48, 376), "What committees told us", fontsize=12, fontname="hebo", color=INK)
    para(p4, (48, 392, 280, 474),
         "Members asked for clearer spare-parts pricing and a single phone number for fault reports. Both requests "
         "are included in the October work plan.")
    p4.insert_text((322, 258), "A cleaner record", fontsize=12, fontname="hebo", color=INK)
    para(p4, (322, 274, 548, 350),
         "Log sheets are now checked during every site visit. Missing entries fell from 18 percent to 6 percent "
         "in three months. The data is entered into the district register each Friday afternoon.")
    p4.insert_text((322, 376), "Looking ahead", fontsize=12, fontname="hebo", color=INK)
    para(p4, (322, 392, 548, 474),
         "The next training round will focus on fault diagnosis. A pilot session in Tula will be reviewed before "
         "the module is offered across the district.")
    p4.draw_rect(fitz.Rect(48, 500, 548, 604), color=LINE, fill=LIGHT_GREEN)
    p4.insert_text((68, 530), "IN THEIR OWN WORDS", fontsize=8, fontname="hebo", color=GREEN)
    para(p4, (68, 542, 528, 598),
         "“Before, we waited for someone from the town to check the pump. Now two people here know what to look for, "
         "and we can fix small problems the same day.”", size=12.5, font="hebo", color=INK, lineheight=1.35)
    para(p4, (68, 588, 528, 602), "— Committee secretary, Kora", size=8.5, font="helv", color=GREY)
    p4.insert_text((48, 642), "Priorities for the next quarter", fontsize=13, fontname="hebo", color=INK)
    goals = [
        ("01", "Finish the three remaining site upgrades before 15 October."),
        ("02", "Publish the revised spare-parts price list in every community office."),
        ("03", "Hold a joint review with the district water office in November."),
    ]
    gy = 668
    for num, goal in goals:
        p4.insert_text((48, gy), num, fontsize=10, fontname="hebo", color=RUST)
        para(p4, (82, gy - 12, 528, gy + 18), goal, size=10.2, color=INK)
        p4.draw_line(fitz.Point(48, gy + 18), fitz.Point(548, gy + 18), color=LINE, width=0.5)
        gy += 38
    text_watermark(p4)
    image_watermark(p4, png)

    # ---- Page 5: closing -------------------------------------------------
    p5 = doc.new_page(width=W, height=H)
    header(p5, "Recommendations", 5)
    p5.insert_text((48, 112), "04", fontsize=10, fontname="hebo", color=RUST)
    p5.insert_text((78, 112), "Recommendations", fontsize=25, fontname="hebo", color=INK)
    para(p5, (48, 136, 528, 210),
         "The programme is on track for the year. The four recommendations below protect that progress and prepare "
         "the district for the next dry season.")
    recs = [
        ("01", "Fund the Nara upgrade in the 2027 budget.",
         "The diesel backup at Nara is the least reliable system in the district. Upgrading to a hybrid pump would remove a recurring fuel cost and bring downtime in line with the network average."),
        ("02", "Keep the remote monitoring contract for at least two more years.",
         "Early warning of falling pressure has prevented at least four outages this quarter. The current contract covers all twelve priority sites at a fixed monthly rate."),
        ("03", "Make the committee training refresh annual.",
         "Log quality improves when committees meet regularly and know what is expected. A yearly refresh is a small cost with a clear return."),
        ("04", "Publish quarterly performance data at district level.",
         "Open reporting builds trust with partners and helps the district target maintenance where it is needed most."),
    ]
    ry = 232
    for num, title, body in recs:
        p5.insert_text((48, ry), num, fontsize=11, fontname="hebo", color=GREEN)
        p5.insert_text((82, ry), title, fontsize=12, fontname="hebo", color=INK)
        para(p5, (82, ry + 14, 528, ry + 68), body, size=10, color=GREY, lineheight=1.45)
        p5.draw_line(fitz.Point(48, ry + 76), fitz.Point(548, ry + 76), color=LINE, width=0.6)
        ry += 96
    p5.draw_rect(fitz.Rect(48, 622, 548, 746), color=INK, fill=INK)
    p5.insert_text((68, 652), "THE BOTTOM LINE", fontsize=8, fontname="hebo", color=(0.93, 0.64, 0.35))
    para(p5, (68, 664, 528, 736),
         "A steady quarter, a stronger network and a clear list of next steps. With timely funding for Nara and a "
         "continued focus on committee training, the district is well placed for 2027.", size=12, font="helv",
         color=CREAM, lineheight=1.4)
    text_watermark(p5)
    image_watermark(p5, png)

    doc.set_metadata({
        "title": "Quarterly Field Report — Sample",
        "author": "Northwind & Co.",
        "subject": "Demo document for the Unmark PDF watermark remover",
        "creator": "Unmark sample builder",
    })
    OUT.parent.mkdir(parents=True, exist_ok=True)
    doc.save(OUT, garbage=3, deflate=True)
    doc.close()
    print(f"Wrote {OUT} ({OUT.stat().st_size / 1024:.0f} KB)")

    # Landing-page images: page 2 before cleanup and after default cleanup.
    import sys

    sys.path.insert(0, str(ROOT))
    from watermark_remover.detector import analyze_document
    from watermark_remover.remover import apply_removal

    sample = fitz.open(OUT)
    analysis = analyze_document(sample)
    selected = [c["id"] for c in analysis["candidates"] if c.get("default_selected")]
    apply_removal(sample, analysis, selected, [], set(range(len(sample))), False)
    zoom = 1.32
    before = fitz.open(OUT)[1]
    before.get_pixmap(matrix=fitz.Matrix(zoom, zoom)).save(str(ROOT / "static" / "demo-before.jpg"), jpg_quality=86)
    sample[1].get_pixmap(matrix=fitz.Matrix(zoom, zoom)).save(str(ROOT / "static" / "demo-clean.jpg"), jpg_quality=86)
    sample.close()
    print("Wrote static/demo-before.jpg and static/demo-clean.jpg")


if __name__ == "__main__":
    build()
