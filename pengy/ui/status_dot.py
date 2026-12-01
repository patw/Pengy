"""Drawing for the sidebar status dot.

The indicator is *drawn*, not a "●" glyph: a hardcoded font-size glyph renders
as a few pixels of ink and ignores both ui_scale and the device pixel ratio.
Sized from scaled_size(13), sized by devicePixelRatioF(), rendered into a 4x
supersampled buffer and scaled back down smoothly, transparent in the
blink-off state. Mirrors PengyCPP/PengyR's chathistory.cpp drawing logic.
"""
from __future__ import annotations

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import (
    QColor, QImage, QLinearGradient, QPainter, QPainterPath,
    QRadialGradient, QPixmap,
)


def _blend_with_white(c, amount):
    def mix(ch):
        return round(ch + (255 - ch) * amount)
    return QColor(mix(c.red()), mix(c.green()), mix(c.blue()), c.alpha())


def _blend_with_black(c, amount):
    def mix(ch):
        return round(ch * (1.0 - amount))
    return QColor(mix(c.red()), mix(c.green()), mix(c.blue()), c.alpha())


def _boost_saturation(c, factor):
    h, s, v, a = c.getHsv()
    return QColor.fromHsv(h, min(255, round(s * factor)), v, a)


def _gate_and_boost(base, boost):
    """Chroma gate: only boost saturation when the tint has enough chroma to
    read as a color at all. A neutral tint (e.g. the grey `muted` indicator)
    stays neutral -- an ungated boost pushed it into a false blue."""
    mx = max(base.red(), base.green(), base.blue())
    mn = min(base.red(), base.green(), base.blue())
    if mx - mn <= 40:
        return base
    return _boost_saturation(base, boost)


def _with_alpha(c, alpha):
    x = QColor(c)
    x.setAlpha(alpha)
    return x


def paint_gel_bead(painter, big, base, theme_mode):
    """Paint the dot as a translucent gel bead: a vertical gradient (light cap
    up top, darker bottom edge), a specular glint at the top-left, and a
    faint bounce highlight along the bottom edge. Parameters are per theme
    mode: the bead reads systematically paler on a light panel than on dark,
    so a single set is not honest. Constants are the author's own choices --
    the issue described the design but never included its patch."""
    is_dark = theme_mode != "light"
    sat_boost = 1.6 if is_dark else 1.3
    cap_boost = 0.30 if is_dark else 0.18
    bounce_boost = 0.22 if is_dark else 0.15
    bead_alpha = 238 if is_dark else 226
    glint_alpha = 130 if is_dark else 160
    bounce_alpha = 26 if is_dark else 36

    tint = _gate_and_boost(base, sat_boost)

    m = big * 0.02  # outer AA margin
    bead = QRectF(m, m, big - 2 * m, big - 2 * m)

    grad = QLinearGradient(0, bead.top(), 0, bead.bottom())
    grad.setColorAt(0.0, _with_alpha(_blend_with_white(tint, cap_boost), bead_alpha))
    grad.setColorAt(0.55, _with_alpha(tint, bead_alpha))
    grad.setColorAt(1.0, _with_alpha(_blend_with_black(tint, bounce_boost), bead_alpha))
    painter.setBrush(grad)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawEllipse(bead)

    # Highlights clip to the bead outline so they never bleed past the edge.
    painter.setClipping(True)
    path = QPainterPath()
    path.addEllipse(bead)
    painter.setClipPath(path)

    # Specular glint at the top-left: a soft radial fade, not a box.
    glint = QRadialGradient(big * 0.38, big * 0.24, big * 0.30)
    glint.setColorAt(0.0, QColor(255, 255, 255, glint_alpha))
    glint.setColorAt(1.0, QColor(255, 255, 255, 0))
    painter.setBrush(glint)
    painter.drawRect(QRectF(0, 0, big, big))

    # Faint bounce along the bottom edge: same idea, very low alpha.
    bounce = QRadialGradient(big * 0.5, big * 0.84, big * 0.32)
    bounce.setColorAt(0.0, QColor(255, 255, 255, bounce_alpha))
    bounce.setColorAt(1.0, QColor(255, 255, 255, 0))
    painter.setBrush(bounce)
    painter.drawRect(QRectF(0, 0, big, big))


def render_dot(diameter: int, dpr: float, base_color, theme_mode: str,
               style: str = "circle"):
    """Render the dot into a QPixmap of *diameter* x *diameter* logical pixels.

    *base_color* may be "transparent" (the blink-off state): the pixmap is
    still created at the right size but paints nothing.
    """
    px = max(1, round(diameter * dpr))
    pm = QPixmap(px, px)
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.GlobalColor.transparent)

    base = QColor(base_color)
    if base.isValid() and base.alpha() > 0:
        big = max(px, round(px * 4.0))  # 4x supersampling
        buf = QImage(big, big, QImage.Format.Format_ARGB32_Premultiplied)
        buf.fill(Qt.GlobalColor.transparent)
        painter = QPainter(buf)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        if style == "gel":
            paint_gel_bead(painter, big, base, theme_mode)
        else:
            painter.setBrush(base)
            m = big * 0.02  # outer AA margin
            painter.drawEllipse(QRectF(m, m, big - 2 * m, big - 2 * m))
        painter.end()

        pm = QPixmap.fromImage(buf.scaled(
            px, px, Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation))
        pm.setDevicePixelRatio(dpr)
    return pm
