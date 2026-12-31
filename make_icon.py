#!/usr/bin/env python3
"""Android Auto launcher icon: a stylized navigation chevron inside an 'A' frame above a dashboard arc,
white line art on a transparent 140x140 PNG (matches the G80 Apps tile style; not Google's logo).

    python3 make_icon.py <out.png>
"""
import sys
from PIL import Image, ImageDraw

SIZE = 140
SS = 4
S = SIZE * SS
LINE = 5 * SS
WHITE = (255, 255, 255, 255)


def main(out):
    im = Image.new('RGBA', (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    # Dashboard arc
    d.arc([10 * SS, 24 * SS, 130 * SS, 144 * SS], 200, 340, fill=WHITE, width=LINE)
    # Outer 'A' pointer (clean geometric triangle with rounded join)
    d.line([(70 * SS, 26 * SS), (34 * SS, 108 * SS)], fill=WHITE, width=LINE, joint='curve')
    d.line([(70 * SS, 26 * SS), (106 * SS, 108 * SS)], fill=WHITE, width=LINE, joint='curve')
    # Inner chevron crossbar (like a road arrow)
    d.line([(46 * SS, 86 * SS), (70 * SS, 66 * SS), (94 * SS, 86 * SS)], fill=WHITE, width=LINE, joint='curve')
    # Rounded apex and base tips
    r = LINE // 2
    for (x, y) in [(70 * SS, 26 * SS), (34 * SS, 108 * SS), (106 * SS, 108 * SS)]:
        d.ellipse([x - r, y - r, x + r, y + r], fill=WHITE)
    im.resize((SIZE, SIZE), Image.LANCZOS).save(out, optimize=False)


if __name__ == '__main__':
    if len(sys.argv) != 2:
        sys.exit('usage: make_icon.py <out.png>')
    main(sys.argv[1])
