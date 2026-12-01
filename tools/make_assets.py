# -*- coding: utf-8 -*-
"""Velvet 자산 생성 — 아이콘 (velvet 자수 V) · 화면 배경 무늬 · favicon
tools/make_assets.py  →  icon.ico · icon.png · web/icon.png · web/bg.png

빌드 때마다 다시 만들 필요는 없고, 바뀔 때 한 번만 돌리면 됨 (Pillow 필요).
"""
import os
import math
import random

from PIL import Image, ImageDraw, ImageFilter, ImageFont

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------- 아이콘
def _velvet_base(size: int) -> Image.Image:
    """짧은 털 결이 느껴지는 진한 자주 배경 + 비스듬한 광택 띠"""
    s = size
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    r = int(s * 0.215)
    d.rounded_rectangle([0, 0, s - 1, s - 1], radius=r, fill=(34, 20, 44, 255))
    # 결 무늬 (가는 세로 결 · 비스듬히 흐르는 광택)
    rnd = random.Random(7)
    ov = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    od = ImageDraw.Draw(ov)
    for x in range(0, s, max(2, s // 64)):
        a = rnd.randint(6, 20)
        od.line([(x, 0), (x, s)], fill=(120, 70, 150, a), width=max(1, s // 256))
    ov = ov.filter(ImageFilter.GaussianBlur(s / 512))
    img.alpha_composite(ov)
    ov2 = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    od2 = ImageDraw.Draw(ov2)
    for c in (0.32, 0.52, 0.74):
        cx = s * c
        od2.polygon([(cx - s * 0.10, 0), (cx + s * 0.06, 0), (cx - s * 0.22, s), (cx - s * 0.38, s)],
                    fill=(200, 150, 235, 16))
    ov2 = ov2.filter(ImageFilter.GaussianBlur(s / 90))
    img.alpha_composite(ov2)
    return img


def _v_glyph(size: int) -> Image.Image:
    """금사 V 자수 — 올바른 V 자형 육각 폴리곤 (그림자 + 본체) + 안쪽 하이라이트"""
    s = size
    lay = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(lay)
    lw = int(s * 0.135)                     # 획 두께
    x1, y1 = s * 0.275, s * 0.235           # 왼쪽 팔 위 바깥 모서리
    x2 = s * 0.725 - lw                     # 오른쪽 팔 위 안쪽 모서리 (x2+lw = 바깥)
    xm, ym = s * 0.50, s * 0.76             # 아래 바깥 꼭짓점

    def isect(p, v, q, w):
        """p+v·t 와 q+w·u 의 교점"""
        det = v[0] * (-w[1]) - (-w[0]) * v[1]
        if abs(det) < 1e-9:
            return (xm, ym)
        dx, dy = q[0] - p[0], q[1] - p[1]
        t = (dx * (-w[1]) - (-w[0]) * dy) / det
        return (p[0] + v[0] * t, p[1] + v[1] * t)

    # 안쪽 꼭짓점: 왼팔 안쪽 변 (x1+lw 에서 시작, 왼팔 방향)과 오른팔 안쪽 변 (x2 에서 시작)의 교차점
    lv, rv = (xm - x1, ym - y1), (xm - (x2 + lw), ym - y1)
    inner = isect((x1 + lw, y1), lv, (x2, y1), rv)
    poly = [(x1, y1), (x1 + lw, y1), inner, (x2, y1), (x2 + lw, y1), (xm, ym)]

    # 그림자
    off = max(2, s // 42)
    d.polygon([(x + off, y + off) for x, y in poly], fill=(70, 38, 92, 220))
    # 본체 — 골드
    d.polygon(poly, fill=(222, 176, 100, 255))
    # 하이라이트 — 각 팔의 안쪽 변을 따라가는 가는 금줄 (안쪽 꼭짓점 근처에서 멈춤)
    hl = max(2, lw // 6)
    for sx in (x1 + lw, x2):
        ex, ey = inner[0] - sx, inner[1] - y1
        p0 = (sx + ex * 0.12, y1 + ey * 0.12)
        p1 = (sx + ex * 0.78, y1 + ey * 0.78)
        d.line([p0, p1], fill=(248, 226, 170, 215), width=hl)
    # 마감 자수 점 (아래 꼭짓점 위쪽)
    d.ellipse([xm + lw * 0.18 - lw * 0.10, ym - lw * 0.78 - lw * 0.10,
               xm + lw * 0.18 + lw * 0.10, ym - lw * 0.78 + lw * 0.10],
              fill=(248, 224, 168, 235))
    return lay


def make_icon(size: int = 512) -> Image.Image:
    img = _velvet_base(size)
    img.alpha_composite(_v_glyph(size))
    # 가는 금테
    d = ImageDraw.Draw(img)
    r = int(size * 0.215)
    d.rounded_rectangle([1, 1, size - 2, size - 2], radius=r,
                        outline=(216, 184, 120, 235), width=max(1, size // 128))
    return img


def make_bg(size: int = 640) -> Image.Image:
    """화면 배경 무늬 — 큰 자수 문양 (가운데 V · 대각 결) · 희미하게 깔리는 용도라 회색조 아님"""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    rnd = random.Random(3)
    for _ in range(700):
        x, y = rnd.uniform(0, size), rnd.uniform(0, size)
        ln = rnd.uniform(4, 26)
        ang = rnd.choice([45, -45]) + rnd.uniform(-4, 4)
        a = rnd.randint(4, 13)
        d.line([(x, y), (x + ln * math.cos(math.radians(ang)), y + ln * math.sin(math.radians(ang)))],
               fill=(190, 150, 230, a), width=1)
    img = img.filter(ImageFilter.GaussianBlur(1.2))
    v = _v_glyph(size).resize((int(size * 0.62), int(size * 0.62)), Image.LANCZOS)
    a = v.split()[3].point(lambda p: p * 0.16)
    v.putalpha(a)
    img.alpha_composite(v, (int(size * 0.19), int(size * 0.20)))
    ring = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    rd = ImageDraw.Draw(ring)
    rd.ellipse([size * 0.06, size * 0.06, size * 0.94, size * 0.94],
               outline=(216, 184, 120, 46), width=max(2, size // 200))
    img.alpha_composite(ring)
    return img


def main():
    icon = make_icon(512)
    icon_path = os.path.join(HERE, "icon.png")
    icon.save(icon_path)
    icon.save(os.path.join(HERE, "src", "web", "icon.png"))
    # ico (여러 크기)
    ico_path = os.path.join(HERE, "src", "icon.ico")
    icon.save(ico_path, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    make_bg(640).save(os.path.join(HERE, "src", "web", "bg.png"))
    print("assets written:", icon_path, ico_path)


if __name__ == "__main__":
    main()
