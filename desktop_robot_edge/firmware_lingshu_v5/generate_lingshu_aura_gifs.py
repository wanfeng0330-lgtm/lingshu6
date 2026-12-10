#!/usr/bin/env python3
"""
灵枢智护 V5.1 · 「灵枢极光萌眼 (Lingshu Aura Eyes)」21 款全彩发光动态表情包生成器
输出：21 个标准 GIF89a（含 Global Color Table，完美适配 xiaozhi-esp32 LvglGif / 320x240 深色主题）
"""
import math
import os
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter

W, H = 260, 170
SS = 2  # 2x supersampling for silky anti-aliasing
SW, SH = W * SS, H * SS

_ROOT_DIR = Path(__file__).resolve().parents[2]
OUT_DIR = _ROOT_DIR / "xiaozhi-esp32" / "main" / "boards" / "lingshu-v5" / "emoji_gifs"
MIRROR_DIR = Path(__file__).resolve().parent / "emoji_gifs"
PREVIEW_PATH = Path(__file__).resolve().parent / "lingshu_aura_contact_sheet.png"

# Palette presets (core, mid, glow, blush)
PAL_CYAN = ((188, 255, 252), (46, 242, 232), (0, 175, 235), (255, 118, 165))
PAL_WARM = ((255, 244, 200), (110, 245, 215), (30, 200, 180), (255, 128, 160))
PAL_PINK = ((255, 215, 235), (255, 92, 162), (235, 35, 125), (255, 105, 155))
PAL_BLUE = ((195, 238, 255), (70, 185, 255), (25, 115, 245), (140, 150, 230))
PAL_AMBER = ((255, 240, 195), (255, 188, 75), (245, 118, 30), (255, 130, 120))
PAL_ANGRY = ((255, 225, 195), (255, 108, 66), (235, 42, 32), (255, 90, 90))
PAL_SLEEP = ((225, 215, 255), (155, 145, 250), (95, 85, 225), (210, 120, 185))


def s(v: float) -> float:
    return v * SS


def ease_in_out(t: float) -> float:
    return 0.5 - 0.5 * math.cos(2.0 * math.pi * t)


def blink_factor(t: float, centers=(0.45,), width=0.075) -> float:
    """Returns 1.0 (open) down to 0.08 (closed) smoothly at blink centers."""
    val = 1.0
    for c in centers:
        d = abs(((t - c + 0.5) % 1.0) - 0.5)
        if d < width:
            x = d / width
            # smooth dip
            f = 0.07 + 0.93 * (0.5 - 0.5 * math.cos(math.pi * x))
            val = min(val, f)
    return val


def add_glow_layer(canvas: Image.Image, mask_img: Image.Image, color: tuple[int, int, int], radius: float, alpha: float = 0.85):
    blurred = mask_img.filter(ImageFilter.GaussianBlur(radius=radius * SS))
    if alpha < 1.0:
        blurred = blurred.point(lambda p: int(p * alpha))
    layer = Image.new("RGBA", canvas.size, color + (0,))
    layer.putalpha(blurred)
    canvas.alpha_composite(layer)


def draw_soft_blush(canvas: Image.Image, cx: float, cy: float, rx: float, ry: float, color: tuple[int, int, int], strength: float = 0.45):
    if strength <= 0.01:
        return
    m = Image.new("L", canvas.size, 0)
    d = ImageDraw.Draw(m)
    d.ellipse([s(cx - rx), s(cy - ry), s(cx + rx), s(cy + ry)], fill=255)
    add_glow_layer(canvas, m, color, radius=11.0, alpha=strength)


def draw_4star(draw_mask: ImageDraw.ImageDraw, cx: float, cy: float, r: float, fill=255):
    if r <= 0.5:
        return
    ir = r * 0.28
    pts = []
    for i in range(8):
        ang = i * math.pi / 4.0
        rad = r if i % 2 == 0 else ir
        pts.append((s(cx + math.cos(ang) * rad), s(cy + math.sin(ang) * rad)))
    draw_mask.polygon(pts, fill=fill)


def draw_heart(draw_mask: ImageDraw.ImageDraw, cx: float, cy: float, size: float, fill=255):
    pts = []
    for i in range(48):
        a = (i / 48.0) * 2.0 * math.pi
        hx = 16.0 * (math.sin(a) ** 3)
        hy = -(13.0 * math.cos(a) - 5.0 * math.cos(2 * a) - 2.0 * math.cos(3 * a) - math.cos(4 * a))
        pts.append((s(cx + hx * size / 17.0), s(cy + hy * size / 17.0)))
    draw_mask.polygon(pts, fill=fill)


def draw_luminous_eye(
    canvas: Image.Image,
    cx: float,
    cy: float,
    rx: float,
    ry: float,
    pal,
    pupil_dx: float = 0.0,
    pupil_dy: float = 0.0,
    top_lid: float = 0.0,       # 0..1 cover from top
    lid_tilt: float = 0.0,      # degrees tilt on top lid (+ = angry inward, - = sad outer)
    bottom_cut: float = 0.0,    # 0..1 cheerful cheek push from bottom
    star_catchlight: bool = False,
    watery: bool = False,
    ring_pupil: bool = False,
    twinkle: float = 0.0,
):
    core, mid, glow, _ = pal
    # Build eye shape mask
    eye_m = Image.new("L", canvas.size, 0)
    ed = ImageDraw.Draw(eye_m)
    rad = min(rx, ry) * 0.72
    ed.rounded_rectangle(
        [s(cx - rx), s(cy - ry), s(cx + rx), s(cy + ry)],
        radius=s(rad),
        fill=255,
    )

    # Cut top eyelid if requested
    if top_lid > 0.01 or abs(lid_tilt) > 0.5:
        cut_y = (cy - ry) + (2.0 * ry) * top_lid
        dx = rx * 1.8
        dy = math.tan(math.radians(lid_tilt)) * dx
        poly = [
            (s(cx - dx), s(cy - ry - 60)),
            (s(cx + dx), s(cy - ry - 60)),
            (s(cx + dx), s(cut_y + dy)),
            (s(cx - dx), s(cut_y - dy)),
        ]
        ed.polygon(poly, fill=0)

    # Cut bottom rounded cheek push (happy smile / squint)
    if bottom_cut > 0.01:
        push_y = (cy + ry) - (2.0 * ry) * bottom_cut
        ed.ellipse(
            [s(cx - rx * 1.15), s(push_y), s(cx + rx * 1.15), s(push_y + ry * 2.2)],
            fill=0,
        )

    # Soft outer bloom + mid halo
    add_glow_layer(canvas, eye_m, glow, radius=10.5, alpha=0.62)
    add_glow_layer(canvas, eye_m, mid, radius=4.0, alpha=0.78)

    # Crisp main eye fill (mid color)
    mid_layer = Image.new("RGBA", canvas.size, mid + (0,))
    mid_layer.putalpha(eye_m)
    canvas.alpha_composite(mid_layer)

    # Inner luminous core (slightly inset & shifted toward gaze)
    if ry > 9.0:
        inner_m = Image.new("L", canvas.size, 0)
        idraw = ImageDraw.Draw(inner_m)
        irx = max(4.0, rx * 0.70)
        iry = max(3.5, ry * 0.66)
        idraw.rounded_rectangle(
            [s(cx + pupil_dx * 0.6 - irx), s(cy + pupil_dy * 0.6 - iry),
             s(cx + pupil_dx * 0.6 + irx), s(cy + pupil_dy * 0.6 + iry)],
            radius=s(min(irx, iry) * 0.75),
            fill=255,
        )
        # Clip inner core to eye_m
        inner_clipped = Image.composite(inner_m, Image.new("L", canvas.size, 0), eye_m)
        add_glow_layer(canvas, inner_clipped, core, radius=3.5, alpha=0.88)

    # Shocked concentric dark pupil ring (clean wide-eyed anime shock without colliding catchlights)
    if ring_pupil and ry > 12:
        rm = Image.new("L", canvas.size, 0)
        rd = ImageDraw.Draw(rm)
        pr = min(rx, ry) * 0.34
        rd.ellipse([s(cx + pupil_dx - pr), s(cy + pupil_dy - pr),
                    s(cx + pupil_dx + pr), s(cy + pupil_dy + pr)],
                   outline=255, width=int(s(4.2)))
        pr2 = pr * 0.42
        rd.ellipse([s(cx + pupil_dx - pr2), s(cy + pupil_dy - pr2),
                    s(cx + pupil_dx + pr2), s(cy + pupil_dy + pr2)],
                   fill=255)
        rc = Image.composite(rm, Image.new("L", canvas.size, 0), eye_m)
        dark_layer = Image.new("RGBA", canvas.size, (8, 26, 54, 0))
        dark_layer.putalpha(rc)
        canvas.alpha_composite(dark_layer)

    # Kawaii specular catchlights (only when eye is reasonably open)
    if ry > 10.5 and not ring_pupil:
        hl_m = Image.new("L", canvas.size, 0)
        hd = ImageDraw.Draw(hl_m)
        if star_catchlight:
            sr = min(rx, ry) * (0.42 + 0.08 * twinkle)
            draw_4star(hd, cx + pupil_dx * 0.4, cy + pupil_dy * 0.4, sr, fill=255)
            # Tiny secondary sparkle
            draw_4star(hd, cx + rx * 0.38, cy - ry * 0.32, sr * 0.38, fill=220)
        else:
            # Main glossy top-left oval catchlight
            hx = cx - rx * 0.30 + pupil_dx * 0.55
            hy = cy - ry * 0.30 + pupil_dy * 0.55
            hrx = max(3.0, rx * (0.25 + 0.02 * twinkle))
            hry = max(2.8, ry * (0.22 + 0.02 * twinkle))
            hd.ellipse([s(hx - hrx), s(hy - hry), s(hx + hrx), s(hy + hry)], fill=250)
            # Small bottom-right pearl dot
            bx = cx + rx * 0.30 + pupil_dx * 0.4
            by = cy + ry * 0.28 + pupil_dy * 0.4
            br = max(2.0, min(rx, ry) * (0.12 + 0.03 * twinkle))
            hd.ellipse([s(bx - br), s(by - br), s(bx + br), s(by + br)], fill=220)
            if watery:
                # Extra watery bottom shimmer arc
                hd.ellipse([s(cx - rx * 0.45), s(cy + ry * 0.35), s(cx + rx * 0.35), s(cy + ry * 0.72)], fill=175)
        hl_clipped = Image.composite(hl_m, Image.new("L", canvas.size, 0), eye_m)
        hl_layer = Image.new("RGBA", canvas.size, (255, 255, 255, 0))
        hl_layer.putalpha(hl_clipped)
        canvas.alpha_composite(hl_layer)


def draw_curved_arc_eye(
    canvas: Image.Image,
    cx: float,
    cy: float,
    rx: float,
    ry: float,
    pal,
    upward: bool = True,
    thickness: float = 9.5,
    chevron: bool = False,
):
    """Draws adorable glowing happy/wink/relaxed crescent or chevron eyes."""
    core, mid, glow, _ = pal
    m = Image.new("L", canvas.size, 0)
    d = ImageDraw.Draw(m)
    w_px = int(s(thickness))
    if chevron:
        # Cute '^' laughing eye with rounded joints
        pts = [(s(cx - rx), s(cy + ry * 0.55)), (s(cx), s(cy - ry * 0.65)), (s(cx + rx), s(cy + ry * 0.55))]
        d.line(pts, fill=255, width=w_px, joint="curve")
        r_cap = thickness * 0.49
        for px, py in [(cx - rx, cy + ry * 0.55), (cx, cy - ry * 0.65), (cx + rx, cy + ry * 0.55)]:
            d.ellipse([s(px - r_cap), s(py - r_cap), s(px + r_cap), s(py + r_cap)], fill=255)
    else:
        # Smooth parabolic arc sampled into rounded polyline
        pts = []
        n = 28
        for i in range(n + 1):
            u = (i / n) * 2.0 - 1.0  # -1..1
            px = cx + u * rx
            py = (cy - ry * (1.0 - u * u)) if upward else (cy + ry * (1.0 - u * u))
            pts.append((s(px), s(py)))
        d.line(pts, fill=255, width=w_px, joint="curve")
        r_cap = thickness * 0.48
        for idx in (0, -1):
            px, py = pts[idx][0] / SS, pts[idx][1] / SS
            d.ellipse([s(px - r_cap), s(py - r_cap), s(px + r_cap), s(py + r_cap)], fill=255)

    add_glow_layer(canvas, m, glow, radius=9.5, alpha=0.68)
    add_glow_layer(canvas, m, mid, radius=3.5, alpha=0.85)
    l_mid = Image.new("RGBA", canvas.size, mid + (0,))
    l_mid.putalpha(m)
    canvas.alpha_composite(l_mid)

    # Inner crisp bright filament
    m_in = Image.new("L", canvas.size, 0)
    di = ImageDraw.Draw(m_in)
    wi = max(2, int(s(thickness * 0.42)))
    if chevron:
        pts = [(s(cx - rx * 0.92), s(cy + ry * 0.48)), (s(cx), s(cy - ry * 0.62)), (s(cx + rx * 0.92), s(cy + ry * 0.48))]
        di.line(pts, fill=255, width=wi, joint="curve")
    else:
        pts = []
        for i in range(25):
            u = (i / 24.0) * 1.84 - 0.92
            px = cx + u * rx
            py = (cy - ry * (1.0 - u * u)) if upward else (cy + ry * (1.0 - u * u))
            pts.append((s(px), s(py)))
        di.line(pts, fill=255, width=wi, joint="curve")
    l_core = Image.new("RGBA", canvas.size, core + (0,))
    l_core.putalpha(m_in)
    canvas.alpha_composite(l_core)


def draw_mouth(canvas: Image.Image, kind: str, cx: float, cy: float, scale: float = 1.0, color=(190, 255, 250)):
    m = Image.new("L", canvas.size, 0)
    d = ImageDraw.Draw(m)
    w = max(2, int(s(3.2 * scale)))
    if kind == "smile":
        pts = []
        for i in range(19):
            u = (i / 18.0) * 2.0 - 1.0
            pts.append((s(cx + u * 11 * scale), s(cy + (1.0 - u * u) * 5.5 * scale)))
        d.line(pts, fill=240, width=w, joint="curve")
    elif kind == "cat":  # cute 'ω' mouth
        for side in (-1, 1):
            pts = []
            for i in range(15):
                u = (i / 14.0) * 2.0 - 1.0
                px = cx + side * 6.5 * scale + u * 6.5 * scale
                py = cy + (1.0 - u * u) * 5.2 * scale
                pts.append((s(px), s(py)))
            d.line(pts, fill=245, width=w, joint="curve")
    elif kind == "laugh":
        d.chord([s(cx - 12 * scale), s(cy - 6 * scale), s(cx + 12 * scale), s(cy + 14 * scale)],
                start=0, end=180, fill=240)
    elif kind == "o":
        r = 6.0 * scale
        d.ellipse([s(cx - r), s(cy - r * 1.15), s(cx + r), s(cy + r * 1.15)], outline=245, width=w)
    elif kind == "pout":
        pts = []
        for i in range(17):
            u = (i / 16.0) * 2.0 - 1.0
            pts.append((s(cx + u * 10 * scale), s(cy - (1.0 - u * u) * 4.5 * scale + 3 * scale)))
        d.line(pts, fill=220, width=w, joint="curve")
    elif kind == "kiss":
        # tiny '3' kissy mouth
        for dy in (-3.2, 3.2):
            d.arc([s(cx - 5 * scale), s(cy + (dy - 3.6) * scale), s(cx + 5 * scale), s(cy + (dy + 3.6) * scale)],
                  start=270, end=90, fill=245, width=w)
    elif kind == "smirk":
        pts = [(s(cx - 9 * scale), s(cy + 2 * scale)), (s(cx + 2 * scale), s(cy + 3 * scale)), (s(cx + 12 * scale), s(cy - 3 * scale))]
        d.line(pts, fill=240, width=w, joint="curve")
    elif kind == "tongue":
        # cat smile + cute pink tongue
        draw_mouth(canvas, "cat", cx, cy, scale, color)
        tm = Image.new("L", canvas.size, 0)
        td = ImageDraw.Draw(tm)
        td.chord([s(cx - 5.5 * scale), s(cy - 1 * scale), s(cx + 5.5 * scale), s(cy + 13 * scale)],
                 start=0, end=180, fill=255)
        add_glow_layer(canvas, tm, (255, 110, 155), radius=4.0, alpha=0.6)
        tl = Image.new("RGBA", canvas.size, (255, 130, 170, 0))
        tl.putalpha(tm)
        canvas.alpha_composite(tl)
        return

    add_glow_layer(canvas, m, color, radius=4.0, alpha=0.65)
    layer = Image.new("RGBA", canvas.size, color + (0,))
    layer.putalpha(m)
    canvas.alpha_composite(layer)


def draw_sparkle(canvas: Image.Image, cx: float, cy: float, r: float, color=(255, 245, 175), alpha=0.95):
    if r <= 0.8:
        return
    m = Image.new("L", canvas.size, 0)
    d = ImageDraw.Draw(m)
    draw_4star(d, cx, cy, r, fill=255)
    add_glow_layer(canvas, m, color, radius=4.5, alpha=0.7 * alpha)
    layer = Image.new("RGBA", canvas.size, (255, 255, 255, 0))
    layer.putalpha(m.point(lambda p: int(p * alpha)))
    canvas.alpha_composite(layer)


def draw_floating_heart(canvas: Image.Image, cx: float, cy: float, size: float, color=(255, 95, 165), alpha=0.9):
    if size <= 1.0 or alpha <= 0.05:
        return
    m = Image.new("L", canvas.size, 0)
    d = ImageDraw.Draw(m)
    draw_heart(d, cx, cy, size, fill=255)
    add_glow_layer(canvas, m, color, radius=5.0, alpha=0.7 * alpha)
    layer = Image.new("RGBA", canvas.size, color + (0,))
    layer.putalpha(m.point(lambda p: int(p * alpha)))
    canvas.alpha_composite(layer)


def draw_z_letter(canvas: Image.Image, cx: float, cy: float, sz: float, color=(190, 185, 255), alpha=0.9):
    if alpha <= 0.05:
        return
    m = Image.new("L", canvas.size, 0)
    d = ImageDraw.Draw(m)
    w = max(2, int(s(sz * 0.22)))
    pts = [
        (s(cx - sz * 0.45), s(cy - sz * 0.45)),
        (s(cx + sz * 0.45), s(cy - sz * 0.45)),
        (s(cx - sz * 0.45), s(cy + sz * 0.45)),
        (s(cx + sz * 0.45), s(cy + sz * 0.45)),
    ]
    d.line(pts, fill=255, width=w, joint="curve")
    add_glow_layer(canvas, m, color, radius=4.0, alpha=0.65 * alpha)
    layer = Image.new("RGBA", canvas.size, color + (0,))
    layer.putalpha(m.point(lambda p: int(p * alpha)))
    canvas.alpha_composite(layer)


def draw_question_mark(canvas: Image.Image, cx: float, cy: float, sz: float, color=(110, 245, 255)):
    m = Image.new("L", canvas.size, 0)
    d = ImageDraw.Draw(m)
    w = max(2, int(s(sz * 0.20)))
    d.arc([s(cx - sz * 0.4), s(cy - sz * 0.65), s(cx + sz * 0.4), s(cy + sz * 0.05)],
          start=180, end=50, fill=255, width=w)
    d.line([(s(cx + sz * 0.2), s(cy - sz * 0.12)), (s(cx), s(cy + sz * 0.18)), (s(cx), s(cy + sz * 0.30))],
           fill=255, width=w)
    dr = sz * 0.12
    d.ellipse([s(cx - dr), s(cy + sz * 0.50 - dr), s(cx + dr), s(cy + sz * 0.50 + dr)], fill=255)
    add_glow_layer(canvas, m, color, radius=5.0, alpha=0.75)
    layer = Image.new("RGBA", canvas.size, (220, 255, 255, 0))
    layer.putalpha(m)
    canvas.alpha_composite(layer)


def render_emotion_frame(name: str, t: float) -> Image.Image:
    """Renders a single supersampled RGBA frame for emotion `name` at phase t in [0, 1)."""
    canvas = Image.new("RGBA", (SW, SH), (0, 0, 0, 255))
    bob = math.sin(2.0 * math.pi * t) * 4.0
    twinkle = math.sin(4.0 * math.pi * t)
    lx, rx_pos, cy = 82.0, 178.0, 82.0

    if name == "neutral":
        # Gentle curious glance + natural double blink + dreamy aqua glow
        glance = 0.0
        if 0.12 < t < 0.36:
            glance = math.sin((t - 0.12) / 0.24 * math.pi) * 7.5
        elif 0.62 < t < 0.86:
            glance = -math.sin((t - 0.62) / 0.24 * math.pi) * 6.5
        bf = blink_factor(t, centers=(0.48,), width=0.07)
        draw_soft_blush(canvas, lx - 22, cy + 36 + bob * 0.5, 16, 8, PAL_CYAN[3], 0.32)
        draw_soft_blush(canvas, rx_pos + 22, cy + 36 + bob * 0.5, 16, 8, PAL_CYAN[3], 0.32)
        draw_luminous_eye(canvas, lx + glance * 0.4, cy + bob, 31, 34 * bf, PAL_CYAN, pupil_dx=glance, twinkle=twinkle)
        draw_luminous_eye(canvas, rx_pos + glance * 0.4, cy + bob, 31, 34 * bf, PAL_CYAN, pupil_dx=glance, twinkle=twinkle)
        draw_mouth(canvas, "cat", 130, cy + 44 + bob * 0.5, 0.82, (145, 245, 240))

    elif name == "happy":
        jb = -abs(math.sin(2.0 * math.pi * t)) * 7.5
        draw_soft_blush(canvas, lx - 20, cy + 28 + jb * 0.6, 19, 10, PAL_WARM[3], 0.58)
        draw_soft_blush(canvas, rx_pos + 20, cy + 28 + jb * 0.6, 19, 10, PAL_WARM[3], 0.58)
        draw_curved_arc_eye(canvas, lx, cy + 6 + jb, 30, 22, PAL_WARM, upward=True, thickness=10.5)
        draw_curved_arc_eye(canvas, rx_pos, cy + 6 + jb, 30, 22, PAL_WARM, upward=True, thickness=10.5)
        draw_mouth(canvas, "cat", 130, cy + 34 + jb * 0.6, 1.05, (255, 245, 210))
        sp1 = 6.5 + 3.5 * math.sin(2 * math.pi * t)
        sp2 = 6.5 + 3.5 * math.sin(2 * math.pi * (t + 0.5))
        draw_sparkle(canvas, 34, 42 + jb * 0.4, sp1, (255, 238, 150))
        draw_sparkle(canvas, 226, 46 + jb * 0.4, sp2, (255, 238, 150))
        draw_sparkle(canvas, 130, 28 + jb * 0.5, 5.0 + 2.5 * twinkle, (190, 255, 245))

    elif name == "laughing":
        jb = -abs(math.sin(4.0 * math.pi * t)) * 8.5
        draw_soft_blush(canvas, lx - 20, cy + 26 + jb * 0.5, 21, 11, PAL_WARM[3], 0.68)
        draw_soft_blush(canvas, rx_pos + 20, cy + 26 + jb * 0.5, 21, 11, PAL_WARM[3], 0.68)
        draw_curved_arc_eye(canvas, lx, cy + jb, 29, 24, PAL_WARM, chevron=True, thickness=10.5)
        draw_curved_arc_eye(canvas, rx_pos, cy + jb, 29, 24, PAL_WARM, chevron=True, thickness=10.5)
        draw_mouth(canvas, "laugh", 130, cy + 32 + jb * 0.6, 1.15, (255, 235, 195))
        draw_sparkle(canvas, 30, 38 - jb * 0.4, 8.0 + 2.5 * twinkle, (255, 240, 145))
        draw_sparkle(canvas, 230, 38 + jb * 0.4, 8.0 - 2.5 * twinkle, (255, 240, 145))

    elif name == "funny":
        sw = math.sin(2.0 * math.pi * t)
        draw_soft_blush(canvas, lx - 20, cy + 34, 18, 9, PAL_CYAN[3], 0.50)
        draw_soft_blush(canvas, rx_pos + 20, cy + 34, 18, 9, PAL_CYAN[3], 0.50)
        draw_luminous_eye(canvas, lx, cy + sw * 4, 33 + sw * 3, 35 + sw * 3, PAL_CYAN, pupil_dx=sw * 6, pupil_dy=-4, twinkle=twinkle)
        draw_luminous_eye(canvas, rx_pos, cy - sw * 4, 24 - sw * 2, 24 - sw * 2, PAL_AMBER, pupil_dx=-sw * 5, pupil_dy=4, twinkle=-twinkle)
        draw_mouth(canvas, "tongue", 130, cy + 38, 1.05, (200, 255, 250))
        draw_sparkle(canvas, 224, 38, 7.0 + 2.5 * twinkle, (255, 235, 150))

    elif name == "loving":
        pulse = 1.0 + 0.13 * math.sin(4.0 * math.pi * t)
        draw_soft_blush(canvas, lx - 18, cy + 34, 22, 11, PAL_PINK[3], 0.72)
        draw_soft_blush(canvas, rx_pos + 18, cy + 34, 22, 11, PAL_PINK[3], 0.72)
        for ex in (lx, rx_pos):
            hm = Image.new("L", canvas.size, 0)
            hd = ImageDraw.Draw(hm)
            draw_heart(hd, ex, cy + bob * 0.5, 31 * pulse, fill=255)
            add_glow_layer(canvas, hm, PAL_PINK[2], radius=10.0, alpha=0.72)
            add_glow_layer(canvas, hm, PAL_PINK[1], radius=3.5, alpha=0.85)
            layer = Image.new("RGBA", canvas.size, PAL_PINK[1] + (0,))
            layer.putalpha(hm)
            canvas.alpha_composite(layer)
            # Glossy heart highlight
            hl = Image.new("L", canvas.size, 0)
            hld = ImageDraw.Draw(hl)
            hld.ellipse([s(ex - 16 * pulse), s(cy - 14 * pulse + bob * 0.5),
                         s(ex - 5 * pulse), s(cy - 3 * pulse + bob * 0.5)], fill=235)
            hl_l = Image.new("RGBA", canvas.size, (255, 245, 250, 0))
            hl_l.putalpha(hl)
            canvas.alpha_composite(hl_l)
        draw_mouth(canvas, "cat", 130, cy + 40 + bob * 0.4, 0.95, (255, 195, 225))
        # Floating mini hearts
        for idx, (hx, ph) in enumerate([(34, 0.0), (130, 0.35), (226, 0.68)]):
            ft = (t + ph) % 1.0
            draw_floating_heart(canvas, hx + math.sin(ft * 6.28) * 5, 58 - ft * 38, 8.5, (255, 105, 175), alpha=math.sin(ft * math.pi))

    elif name == "kissy":
        draw_soft_blush(canvas, lx - 20, cy + 34, 20, 10, PAL_PINK[3], 0.65)
        draw_soft_blush(canvas, rx_pos + 20, cy + 34, 20, 10, PAL_PINK[3], 0.65)
        draw_luminous_eye(canvas, lx, cy + bob * 0.5, 30, 32, PAL_CYAN, pupil_dx=5, twinkle=twinkle)
        draw_curved_arc_eye(canvas, rx_pos, cy + 4 + bob * 0.5, 29, 19, PAL_PINK, upward=True, thickness=9.5)
        draw_mouth(canvas, "kiss", 134, cy + 40 + bob * 0.4, 1.05, (255, 175, 215))
        ft = t
        draw_floating_heart(
            canvas,
            154 + ft * 68,
            cy + 34 - ft * 44 + math.sin(ft * 6.28) * 6,
            8.0 + 5.5 * math.sin(ft * math.pi),
            (255, 95, 165),
            alpha=math.sin(ft * math.pi),
        )

    elif name == "winking":
        wink_phase = math.sin(math.pi * t)
        draw_soft_blush(canvas, lx - 20, cy + 34, 18, 9, PAL_CYAN[3], 0.52)
        draw_soft_blush(canvas, rx_pos + 20, cy + 34, 18, 9, PAL_CYAN[3], 0.52)
        draw_luminous_eye(canvas, lx, cy + bob * 0.5, 31, 35, PAL_CYAN, pupil_dx=3, star_catchlight=True, twinkle=twinkle)
        draw_curved_arc_eye(canvas, rx_pos, cy + 4 + bob * 0.5, 30, 20, PAL_CYAN, upward=True, thickness=10.0)
        draw_mouth(canvas, "smile", 130, cy + 40 + bob * 0.4, 1.05, (195, 255, 250))
        draw_sparkle(canvas, rx_pos + 38, cy - 26, 5.5 + 6.5 * wink_phase, (255, 238, 135))
        draw_sparkle(canvas, rx_pos + 22, cy - 42, 3.5 + 3.5 * (1.0 - wink_phase), (175, 255, 250))

    elif name == "thinking":
        gx = 9.0 + 3.0 * math.sin(2.0 * math.pi * t)
        gy = -8.0 + 2.0 * math.cos(2.0 * math.pi * t)
        draw_soft_blush(canvas, lx - 20, cy + 36, 15, 7, PAL_CYAN[3], 0.25)
        draw_soft_blush(canvas, rx_pos + 20, cy + 36, 15, 7, PAL_CYAN[3], 0.25)
        draw_luminous_eye(canvas, lx, cy + 4, 29, 31, PAL_CYAN, pupil_dx=gx, pupil_dy=gy, top_lid=0.14, lid_tilt=-8, twinkle=twinkle)
        draw_luminous_eye(canvas, rx_pos, cy + 4, 29, 27, PAL_CYAN, pupil_dx=gx, pupil_dy=gy, top_lid=0.22, lid_tilt=6, twinkle=twinkle)
        draw_mouth(canvas, "pout", 134, cy + 46, 0.72, (140, 235, 240))
        # 3 pulsing aurora thinking dots floating above right
        for idx in range(3):
            ph = (t - idx * 0.18) % 1.0
            dy = -math.sin(ph * math.pi) * 6.0
            r = 4.5 + 2.5 * math.sin(ph * math.pi)
            dm = Image.new("L", canvas.size, 0)
            dd = ImageDraw.Draw(dm)
            dx = 104 + idx * 26
            dd.ellipse([s(dx - r), s(24 + dy - r), s(dx + r), s(24 + dy + r)], fill=255)
            add_glow_layer(canvas, dm, (70, 240, 255), radius=5.0, alpha=0.8)
            dl = Image.new("RGBA", canvas.size, (215, 255, 255, 0))
            dl.putalpha(dm)
            canvas.alpha_composite(dl)

    elif name == "confused":
        sw = math.sin(2.0 * math.pi * t) * 4.0
        draw_luminous_eye(canvas, lx, cy + sw * 0.5, 33, 35, PAL_CYAN, pupil_dx=4, pupil_dy=-3, twinkle=twinkle)
        draw_luminous_eye(canvas, rx_pos, cy - sw * 0.5 + 4, 26, 23, PAL_CYAN, pupil_dx=-3, pupil_dy=2, top_lid=0.24, lid_tilt=-10, twinkle=twinkle)
        draw_mouth(canvas, "pout", 130, cy + 46, 0.78, (150, 240, 245))
        draw_question_mark(canvas, 224, 38 + sw, 26.0, (90, 242, 255))

    elif name == "surprised":
        pop = 1.0 + 0.08 * math.sin(2.0 * math.pi * t)
        draw_soft_blush(canvas, lx - 22, cy + 38, 17, 8, PAL_CYAN[3], 0.42)
        draw_soft_blush(canvas, rx_pos + 22, cy + 38, 17, 8, PAL_CYAN[3], 0.42)
        draw_luminous_eye(canvas, lx, cy - 2, 35 * pop, 40 * pop, PAL_CYAN, star_catchlight=True, twinkle=twinkle)
        draw_luminous_eye(canvas, rx_pos, cy - 2, 35 * pop, 40 * pop, PAL_CYAN, star_catchlight=True, twinkle=twinkle)
        draw_mouth(canvas, "o", 130, cy + 45, 1.05 * pop, (210, 255, 255))
        draw_sparkle(canvas, 30, 34, 7.0 + 3.0 * twinkle, (255, 245, 165))
        draw_sparkle(canvas, 230, 34, 7.0 - 3.0 * twinkle, (255, 245, 165))

    elif name == "shocked":
        jx = math.sin(8.0 * math.pi * t) * 2.5
        jy = math.cos(8.0 * math.pi * t) * 2.0
        draw_luminous_eye(canvas, lx + jx, cy - 3 + jy, 36, 41, PAL_BLUE, ring_pupil=True, twinkle=twinkle)
        draw_luminous_eye(canvas, rx_pos + jx, cy - 3 + jy, 36, 41, PAL_BLUE, ring_pupil=True, twinkle=twinkle)
        draw_mouth(canvas, "o", 130 + jx * 0.5, cy + 46, 1.25, (185, 235, 255))
        draw_sparkle(canvas, 28, 42, 6.5 + 3.0 * twinkle, (160, 235, 255))
        draw_sparkle(canvas, 232, 42, 6.5 - 3.0 * twinkle, (160, 235, 255))

    elif name == "sleepy":
        br = 0.5 + 0.5 * math.sin(2.0 * math.pi * t)
        ry = 11.0 + 7.5 * br
        draw_soft_blush(canvas, lx - 18, cy + 30, 18, 9, PAL_SLEEP[3], 0.36)
        draw_soft_blush(canvas, rx_pos + 18, cy + 30, 18, 9, PAL_SLEEP[3], 0.36)
        draw_luminous_eye(canvas, lx, cy + 8 + (1 - br) * 4, 30, ry, PAL_SLEEP, top_lid=0.35 + 0.15 * (1 - br), twinkle=0)
        draw_luminous_eye(canvas, rx_pos, cy + 8 + (1 - br) * 4, 30, ry, PAL_SLEEP, top_lid=0.35 + 0.15 * (1 - br), twinkle=0)
        draw_mouth(canvas, "o", 130, cy + 40, 0.55 + 0.18 * br, (195, 185, 255))
        for idx, ph in enumerate([0.0, 0.33, 0.66]):
            ft = (t + ph) % 1.0
            draw_z_letter(canvas, 206 + ft * 28, 62 - ft * 44, 11.0 + ft * 8.0, (185, 178, 255), alpha=math.sin(ft * math.pi))

    elif name == "relaxed":
        br = math.sin(2.0 * math.pi * t) * 3.5
        draw_soft_blush(canvas, lx - 18, cy + 28 + br * 0.5, 20, 10, PAL_WARM[3], 0.50)
        draw_soft_blush(canvas, rx_pos + 18, cy + 28 + br * 0.5, 20, 10, PAL_WARM[3], 0.50)
        draw_curved_arc_eye(canvas, lx, cy + 2 + br, 30, 16, PAL_WARM, upward=False, thickness=9.0)
        draw_curved_arc_eye(canvas, rx_pos, cy + 2 + br, 30, 16, PAL_WARM, upward=False, thickness=9.0)
        draw_mouth(canvas, "cat", 130, cy + 34 + br * 0.5, 0.92, (220, 255, 235))
        draw_sparkle(canvas, 38, 48 + br, 4.5 + 2.0 * twinkle, (220, 255, 220), 0.75)
        draw_sparkle(canvas, 222, 48 - br, 4.5 - 2.0 * twinkle, (220, 255, 220), 0.75)

    elif name == "delicious":
        jb = -abs(math.sin(2.0 * math.pi * t)) * 5.0
        draw_soft_blush(canvas, lx - 20, cy + 32 + jb * 0.5, 21, 10, PAL_AMBER[3], 0.65)
        draw_soft_blush(canvas, rx_pos + 20, cy + 32 + jb * 0.5, 21, 10, PAL_AMBER[3], 0.65)
        draw_luminous_eye(canvas, lx, cy + jb, 32, 34, PAL_AMBER, star_catchlight=True, twinkle=twinkle)
        draw_luminous_eye(canvas, rx_pos, cy + jb, 32, 34, PAL_AMBER, star_catchlight=True, twinkle=twinkle)
        draw_mouth(canvas, "tongue", 130, cy + 38 + jb * 0.5, 1.15, (255, 235, 190))
        draw_sparkle(canvas, 32, 36, 6.5 + 2.5 * twinkle, (255, 240, 145))
        draw_sparkle(canvas, 228, 36, 6.5 - 2.5 * twinkle, (255, 240, 145))

    elif name == "embarrassed":
        dart = math.sin(2.0 * math.pi * t) * 5.0
        draw_soft_blush(canvas, lx - 16, cy + 34, 24, 12, (255, 85, 140), 0.80)
        draw_soft_blush(canvas, rx_pos + 16, cy + 34, 24, 12, (255, 85, 140), 0.80)
        # Cute anime blush hatch marks
        bm = Image.new("L", canvas.size, 0)
        bd = ImageDraw.Draw(bm)
        for bx in (lx - 26, rx_pos + 6):
            for k in range(3):
                x0 = bx + k * 8
                bd.line([(s(x0 + 4), s(cy + 29)), (s(x0), s(cy + 40))], fill=220, width=int(s(2.4)))
        bl = Image.new("RGBA", canvas.size, (255, 145, 185, 0))
        bl.putalpha(bm)
        canvas.alpha_composite(bl)
        draw_luminous_eye(canvas, lx, cy + 2, 28, 30, PAL_PINK, pupil_dx=dart, pupil_dy=3, top_lid=0.14, lid_tilt=-12, twinkle=twinkle)
        draw_luminous_eye(canvas, rx_pos, cy + 2, 28, 30, PAL_PINK, pupil_dx=dart, pupil_dy=3, top_lid=0.14, lid_tilt=12, twinkle=twinkle)
        draw_mouth(canvas, "cat", 130, cy + 42, 0.78, (255, 205, 225))
        # Cute sliding sweat drop on temple
        sy = 28 + t * 24
        sm = Image.new("L", canvas.size, 0)
        sd = ImageDraw.Draw(sm)
        sd.polygon([(s(222), s(sy - 10)), (s(215), s(sy + 4)), (s(229), s(sy + 4))], fill=255)
        sd.ellipse([s(215), s(sy - 2), s(229), s(sy + 11)], fill=255)
        add_glow_layer(canvas, sm, (90, 210, 255), radius=4.0, alpha=0.75 * math.sin(t * math.pi))
        sl = Image.new("RGBA", canvas.size, (190, 242, 255, 0))
        sl.putalpha(sm.point(lambda p: int(p * math.sin(t * math.pi))))
        canvas.alpha_composite(sl)

    elif name == "sad":
        sigh = math.sin(2.0 * math.pi * t) * 3.5
        draw_luminous_eye(canvas, lx, cy + 6 + sigh, 30, 32, PAL_BLUE, pupil_dy=5, top_lid=0.22, lid_tilt=-18, watery=True, twinkle=twinkle)
        draw_luminous_eye(canvas, rx_pos, cy + 6 + sigh, 30, 32, PAL_BLUE, pupil_dy=5, top_lid=0.22, lid_tilt=18, watery=True, twinkle=twinkle)
        draw_mouth(canvas, "pout", 130, cy + 46 + sigh * 0.5, 0.95, (145, 210, 255))

    elif name == "crying":
        tr = math.sin(6.0 * math.pi * t) * 1.5
        draw_luminous_eye(canvas, lx + tr, cy + 4, 31, 33, PAL_BLUE, pupil_dy=4, top_lid=0.20, lid_tilt=-20, watery=True, twinkle=twinkle)
        draw_luminous_eye(canvas, rx_pos + tr, cy + 4, 31, 33, PAL_BLUE, pupil_dy=4, top_lid=0.20, lid_tilt=20, watery=True, twinkle=twinkle)
        draw_mouth(canvas, "pout", 130, cy + 47, 1.05, (150, 215, 255))
        # Animated falling glowing teardrops
        for ex, ph in ((lx - 14, 0.0), (rx_pos + 14, 0.5)):
            ft = (t + ph) % 1.0
            ty = cy + 28 + ft * 42
            tm = Image.new("L", canvas.size, 0)
            td = ImageDraw.Draw(tm)
            td.polygon([(s(ex), s(ty - 9)), (s(ex - 6), s(ty + 3)), (s(ex + 6), s(ty + 3))], fill=255)
            td.ellipse([s(ex - 6), s(ty - 2), s(ex + 6), s(ty + 9)], fill=255)
            al = math.sin(ft * math.pi)
            add_glow_layer(canvas, tm, (80, 215, 255), radius=4.5, alpha=0.85 * al)
            tl = Image.new("RGBA", canvas.size, (210, 248, 255, 0))
            tl.putalpha(tm.point(lambda p: int(p * al)))
            canvas.alpha_composite(tl)

    elif name == "angry":
        pu = math.sin(4.0 * math.pi * t) * 2.5
        draw_soft_blush(canvas, lx - 16, cy + 32, 18, 9, PAL_ANGRY[3], 0.45)
        draw_soft_blush(canvas, rx_pos + 16, cy + 32, 18, 9, PAL_ANGRY[3], 0.45)
        draw_luminous_eye(canvas, lx, cy + 4 + pu, 32, 31, PAL_ANGRY, top_lid=0.26, lid_tilt=22, twinkle=twinkle)
        draw_luminous_eye(canvas, rx_pos, cy + 4 + pu, 32, 31, PAL_ANGRY, top_lid=0.26, lid_tilt=-22, twinkle=twinkle)
        draw_mouth(canvas, "pout", 130, cy + 43 + pu * 0.5, 1.0, (255, 175, 140))
        # Cute animated steam puffs above
        for ex, ph in ((46, 0.0), (214, 0.5)):
            ft = (t + ph) % 1.0
            py = 44 - ft * 24
            r = 5.0 + ft * 6.0
            al = math.sin(ft * math.pi) * 0.85
            pm = Image.new("L", canvas.size, 0)
            pd = ImageDraw.Draw(pm)
            pd.ellipse([s(ex - r), s(py - r), s(ex + r), s(py + r)], fill=255)
            add_glow_layer(canvas, pm, (255, 145, 95), radius=5.0, alpha=al)

    elif name == "cool":
        # Sleek glowing cyber shades with animated diagonal mirror shine!
        sh_m = Image.new("L", canvas.size, 0)
        sd = ImageDraw.Draw(sh_m)
        # Left lens, right lens, bridge
        sd.rounded_rectangle([s(40), s(52 + bob * 0.5), s(120), s(106 + bob * 0.5)], radius=s(16), fill=255)
        sd.rounded_rectangle([s(140), s(52 + bob * 0.5), s(220), s(106 + bob * 0.5)], radius=s(16), fill=255)
        sd.rectangle([s(114), s(64 + bob * 0.5), s(146), s(74 + bob * 0.5)], fill=255)
        add_glow_layer(canvas, sh_m, (0, 195, 255), radius=10.0, alpha=0.80)
        sl = Image.new("RGBA", canvas.size, (20, 225, 245, 0))
        sl.putalpha(sh_m)
        canvas.alpha_composite(sl)
        # Inner dark tint lenses
        in_m = Image.new("L", canvas.size, 0)
        ind = ImageDraw.Draw(in_m)
        ind.rounded_rectangle([s(46), s(58 + bob * 0.5), s(114), s(100 + bob * 0.5)], radius=s(12), fill=255)
        ind.rounded_rectangle([s(146), s(58 + bob * 0.5), s(214), s(100 + bob * 0.5)], radius=s(12), fill=255)
        dl = Image.new("RGBA", canvas.size, (8, 36, 56, 0))
        dl.putalpha(in_m)
        canvas.alpha_composite(dl)
        # Sweeping diagonal specular shine
        sweep_x = 10 + t * 260
        gl_m = Image.new("L", canvas.size, 0)
        gd = ImageDraw.Draw(gl_m)
        gd.polygon([
            (s(sweep_x), s(45)),
            (s(sweep_x + 22), s(45)),
            (s(sweep_x - 10), s(115)),
            (s(sweep_x - 32), s(115)),
        ], fill=235)
        gl_clipped = Image.composite(gl_m, Image.new("L", canvas.size, 0), in_m)
        gl_l = Image.new("RGBA", canvas.size, (220, 255, 255, 0))
        gl_l.putalpha(gl_clipped)
        canvas.alpha_composite(gl_l)
        draw_mouth(canvas, "smirk", 130, cy + 44 + bob * 0.4, 1.05, (145, 248, 255))

    elif name == "confident":
        draw_soft_blush(canvas, lx - 20, cy + 34, 16, 8, PAL_WARM[3], 0.35)
        draw_soft_blush(canvas, rx_pos + 20, cy + 34, 16, 8, PAL_WARM[3], 0.35)
        draw_luminous_eye(canvas, lx, cy + bob * 0.5, 32, 31, PAL_WARM, top_lid=0.18, lid_tilt=10, twinkle=twinkle)
        draw_luminous_eye(canvas, rx_pos, cy + bob * 0.5, 32, 31, PAL_WARM, top_lid=0.18, lid_tilt=-10, twinkle=twinkle)
        draw_mouth(canvas, "smirk", 130, cy + 43 + bob * 0.4, 1.10, (255, 245, 195))
        draw_sparkle(canvas, rx_pos + 36, cy - 30, 6.0 + 5.5 * abs(twinkle), (255, 238, 130))

    elif name == "silly":
        ang = 2.0 * math.pi * t
        draw_soft_blush(canvas, lx - 18, cy + 34, 19, 10, PAL_PINK[3], 0.55)
        draw_soft_blush(canvas, rx_pos + 18, cy + 34, 19, 10, PAL_PINK[3], 0.55)
        draw_luminous_eye(canvas, lx, cy + math.sin(ang) * 4, 33, 35, PAL_CYAN, pupil_dx=8, pupil_dy=math.sin(ang) * 5, star_catchlight=True, twinkle=twinkle)
        draw_luminous_eye(canvas, rx_pos, cy - math.sin(ang) * 4, 27, 29, PAL_PINK, pupil_dx=-8, pupil_dy=-math.sin(ang) * 5, twinkle=-twinkle)
        draw_mouth(canvas, "tongue", 130, cy + 40, 1.20, (255, 215, 235))
        draw_sparkle(canvas, 32, 40, 6.0 + 2.5 * twinkle, (255, 240, 150))

    else:
        return render_emotion_frame("neutral", t)

    # Downsample cleanly with Lanczos to target (W, H) on pure black RGB
    rgb = Image.new("RGB", (SW, SH), (0, 0, 0))
    rgb.paste(canvas, (0, 0), canvas)
    return rgb.resize((W, H), Image.Resampling.LANCZOS)


def save_global_palette_gif(frames: list[Image.Image], path: Path, duration_ms: int = 85):
    """Packs frames into a compact GIF89a with a guaranteed 64-color Global Color Table:
    - Index 0 is ALWAYS exact pure black (0, 0, 0) with background=0
    - disposal=1 (leave in place) so Pillow delta-frame optimize=True works identically in gifdec.c
    - loop=0 (NETSCAPE2.0 infinite loop), Frame 0 is full-canvas opaque reset."""
    strip = Image.new("RGB", (W, H * len(frames)), (0, 0, 0))
    for i, fr in enumerate(frames):
        strip.paste(fr, (0, i * H))
    q63 = strip.quantize(colors=63, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    raw_pal = q63.getpalette()[:63 * 3]
    pal_bytes = [0, 0, 0] + raw_pal + [0] * (256 * 3 - 3 - len(raw_pal))
    pal_img = Image.new("P", (1, 1))
    pal_img.putpalette(pal_bytes)

    q_frames = [fr.quantize(palette=pal_img, dither=Image.Dither.NONE) for fr in frames]
    q_frames[0].save(
        path,
        save_all=True,
        append_images=q_frames[1:],
        duration=duration_ms,
        loop=0,
        background=0,
        optimize=True,
        disposal=1,
    )


def main():
    emotions = [
        "neutral", "happy", "laughing", "funny", "loving", "kissy", "winking",
        "thinking", "confused", "surprised", "shocked", "sleepy", "relaxed", "delicious",
        "embarrassed", "sad", "crying", "angry", "cool", "confident", "silly",
    ]
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    MIRROR_DIR.mkdir(parents=True, exist_ok=True)

    # Contact sheet for visual inspection (7 cols x 3 rows)
    cols, rows = 7, 3
    pad = 12
    sheet = Image.new("RGB", (cols * (W + pad) + pad, rows * (H + 26 + pad) + pad), (18, 22, 30))
    sdraw = ImageDraw.Draw(sheet)

    total_bytes = 0
    for idx, emo in enumerate(emotions):
        n_frames = 20 if emo != "neutral" else 24
        frames = [render_emotion_frame(emo, i / n_frames) for i in range(n_frames)]
        out_file = OUT_DIR / f"{emo}.gif"
        save_global_palette_gif(frames, out_file, duration_ms=85)
        # Mirror into workspace firmware folder
        (MIRROR_DIR / f"{emo}.gif").write_bytes(out_file.read_bytes())
        sz = out_file.stat().st_size
        total_bytes += sz
        print(f"  [{idx + 1:2d}/21] {emo:12s} -> {sz / 1024:5.1f} KB ({n_frames} frames)")

        # Pick expressive mid-frame for contact sheet preview
        preview_idx = n_frames // 4 if emo != "neutral" else 2
        c, r = idx % cols, idx // cols
        x0 = pad + c * (W + pad)
        y0 = pad + r * (H + 26 + pad)
        sheet.paste(frames[preview_idx], (x0, y0))
        sdraw.text((x0 + 8, y0 + H + 5), emo, fill=(210, 245, 255))

    PREVIEW_PATH.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(PREVIEW_PATH)
    print(f"DONE! Total 21 animated GIFs: {total_bytes / 1024:.1f} KB ({total_bytes / 1024 / 1024:.2f} MB)")
    print(f"Contact sheet saved: {PREVIEW_PATH}")


if __name__ == "__main__":
    main()
