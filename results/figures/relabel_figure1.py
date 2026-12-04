#!/usr/bin/env python3
"""Figure 1 relabel (pixel-preserving): rename the three 'Agent' pills to workflow stages and the
'LLM-powered agents' box to 'LLM-planned workflow stages'. Only the label text regions are repainted
with each pill's own fill colour; every other pixel of the submitted Figure_1.tif is unchanged.
Wording: the three roles are stages of one checkpointed workflow coordinated by the controller."""
from PIL import Image, ImageDraw, ImageFont

from pathlib import Path
HERE = Path(__file__).resolve().parent
SRC = str(HERE / "Figure_1_submitted.tif")   # figure as originally submitted
OUT = str(HERE / "Figure_1_relabeled_20261203")
BOLD = "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"
REG = "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"

im = Image.open(SRC)
dpi = im.info.get("dpi", (300, 300))
im = im.convert("RGB")
d = ImageDraw.Draw(im)

# (erase box in original px, fill rgb, new lines, font, size)
edits = [
    # LLM-powered agents (white box)
    ((990, 666, 1340, 710), (255, 255, 255), ["LLM-planned workflow stages"], REG, 31),
    # Search & Analyst Agent (yellow pill)
    ((246, 812, 670, 857), (242, 244, 193), ["Search & Analysis Stage"], BOLD, 35),
    # Oligo Design Agent (green pill)
    ((992, 820, 1341, 865), (204, 231, 207), ["Oligo Design Stage"], BOLD, 36),
    # Protocol Execution Agent (blue pill, two lines)
    ((1636, 784, 1990, 890), (194, 232, 247), ["Protocol Execution", "Stage"], BOLD, 36),
]

for (x0, y0, x1, y1), fill, lines, fontp, size in edits:
    d.rectangle([x0, y0, x1, y1], fill=fill)
    f = ImageFont.truetype(fontp, size)
    cx = (x0 + x1) / 2
    lh = size * 1.18
    total = lh * len(lines)
    top = (y0 + y1) / 2 - total / 2
    for i, line in enumerate(lines):
        d.text((cx, top + i * lh + lh / 2), line, font=f, fill=(0, 0, 0), anchor="mm")

im.save(OUT + ".tif", dpi=dpi, compression="tiff_lzw")
prev = im.copy(); prev.thumbnail((2000, 2000)); prev.save(OUT + "_preview.png")
print("saved", OUT + ".tif", "+ preview")
