import base64
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import deque
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import (Qt, QRect, QRectF, QPointF, QTimer, Signal, QSize, QSizeF, QEvent, QThread,
                            QObject, QMimeData, QUrl, QAbstractNativeEventFilter, QVariantAnimation,
                            QAbstractAnimation, QSettings, QBuffer, QIODevice)
from PySide6.QtGui import (QGuiApplication, QPixmap, QPainter, QColor, QPen,
                           QPainterPath, QPolygonF, QPolygon, QKeySequence,
                           QShortcut, QFont, QFontMetrics, QIcon, QImage, QLinearGradient, QTextCursor, QTextDocument, QTextCharFormat, QCursor)
from PySide6.QtWidgets import (QApplication, QWidget, QMainWindow, QVBoxLayout,
                               QHBoxLayout, QToolButton, QMenu, QScrollArea,
                               QLabel, QFileDialog, QColorDialog, QComboBox,
                               QButtonGroup, QFrame, QMessageBox, QLineEdit,
                               QPushButton, QGridLayout, QWidgetAction,
                               QSystemTrayIcon, QPlainTextEdit, QSizePolicy, QDialog, QInputDialog)

try:
    import imageio_ffmpeg
    HAVE_FFMPEG = True
except Exception:
    HAVE_FFMPEG = False

try:  # Windows' built-in OCR (offline)
    from winsdk.windows.media.ocr import OcrEngine as _OcrProbe  # noqa: F401
    HAVE_OCR = True
except Exception:
    HAVE_OCR = False

STYLE = """
QMainWindow, QWidget#root { background: #f3f3f3; font-family: 'Segoe UI'; }
QToolButton { border: 1px solid transparent; border-radius: 5px;
              padding: 6px 12px; font-size: 15px; background: transparent; }
QToolButton:hover { background: #e5e5e5; }
QToolButton:checked { background: #dbe9f7; border: 1px solid #2a76c6; }
QToolButton:disabled { color: #aaa; }
QToolButton::menu-indicator { width: 8px; }
QComboBox { font-size: 14px; padding: 3px 8px; border: 1px solid #ccc; border-radius: 4px; background: white; }
QFrame#sep { background: #d0d0d0; }
QWidget#header QToolButton:hover { background: #f1c9d1; }
QScrollArea { background: white; border: none; }
QWidget#header { background: #f9e2e6; border-bottom: 1px solid #ecc3cc; }
QStatusBar { background: #f3d1d8; color: #444; font-size: 12px; border-top: 1px solid #ecc3cc; }
"""


# ---------------------------------------------------------------- capture
def grab_screens():
    """Grab each monitor at its own real resolution. Returns [(geometry, pixmap)], one per monitor."""
    parts = []
    for s in QGuiApplication.screens():
        pm = s.grabWindow(0)
        pm.setDevicePixelRatio(1.0)  # plain pixels: 1 pixmap pixel = 1 screen pixel
        parts.append((s.geometry(), pm))
    return parts


def grab_all(parts=None):
    """Every monitor in one pixmap (full-screen mode, text extractor). Returns (pixmap, virtual_geometry).
    When monitors use different scaling (e.g. 150% laptop + 100% monitor) the lower one gets enlarged here,
    which is why normal snips use grab_screens() and one overlay per monitor instead."""
    parts = parts or grab_screens()
    vgeo = parts[0][0]
    for g, _ in parts[1:]:
        vgeo = vgeo.united(g)
    sc = max(pm.width() / max(1, g.width()) for g, pm in parts)
    pm = QPixmap(round(vgeo.width() * sc), round(vgeo.height() * sc))
    pm.fill(Qt.black)
    p = QPainter(pm)
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    for g, shot in parts:
        target = QRect(round((g.x() - vgeo.x()) * sc), round((g.y() - vgeo.y()) * sc),
                       round(g.width() * sc), round(g.height() * sc))
        p.drawPixmap(target, shot)
    p.end()
    return pm, vgeo


class SnipOverlay(QWidget):
    done = Signal(object)  # QPixmap or None
    region = Signal(object)  # QRect in screen coordinates (video mode)

    def __init__(self, shot, vgeo, mode, video=False):
        super().__init__()
        self.shot, self.mode, self.video = shot, mode, video
        self.start = self.end = None
        self.points = []
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setCursor(Qt.CrossCursor)
        self.setGeometry(vgeo)
        self.show()
        self.activateWindow()
        self.setFocus()

    def ratio(self):
        return self.shot.width() / self.width()

    def sel_rect(self):
        if self.start is None or self.end is None:
            return QRect()
        return QRect(self.start, self.end).normalized()

    def paintEvent(self, _):
        p = QPainter(self)
        p.drawPixmap(self.rect(), self.shot)
        dim = QColor(0, 0, 0, 110)
        if self.mode == "freeform" and len(self.points) > 1:
            path = QPainterPath()
            path.addPolygon(QPolygonF([QPointF(x) for x in self.points]))
            full = QPainterPath()
            full.addRect(QRectF(self.rect()))
            p.fillPath(full.subtracted(path), dim)
            p.setPen(QPen(QColor("#ffffff"), 2))
            p.drawPath(path)
        elif self.start is not None and self.end is not None:
            r = self.sel_rect()
            full = QPainterPath()
            full.addRect(QRectF(self.rect()))
            hole = QPainterPath()
            hole.addRect(QRectF(r))
            p.fillPath(full.subtracted(hole), dim)
            p.setPen(QPen(QColor("#ffffff"), 2))
            p.drawRect(r)
        else:
            p.fillRect(self.rect(), dim)

    def mousePressEvent(self, e):
        if e.button() == Qt.RightButton:  # right-click = cancel, like Esc
            self.finish(None)
        elif e.button() == Qt.LeftButton:
            self.start = self.end = e.position().toPoint()
            self.points = [self.start]

    def mouseMoveEvent(self, e):
        if self.start is not None:
            self.end = e.position().toPoint()
            if self.mode == "freeform":
                self.points.append(self.end)
            self.update()

    def mouseReleaseEvent(self, e):
        if e.button() != Qt.LeftButton or self.start is None:
            return
        k = self.ratio()
        if self.mode == "freeform" and len(self.points) > 2:
            poly = QPolygonF([QPointF(pt.x() * k, pt.y() * k) for pt in self.points])
            bounds = poly.boundingRect().toRect().intersected(self.shot.rect())
            out = QPixmap(bounds.size())
            out.fill(Qt.transparent)
            path = QPainterPath()
            path.addPolygon(poly.translated(-bounds.x(), -bounds.y()))
            p = QPainter(out)
            p.setRenderHint(QPainter.Antialiasing)
            p.setClipPath(path)
            p.drawPixmap(0, 0, self.shot, bounds.x(), bounds.y(), bounds.width(), bounds.height())
            p.end()
            self.finish(out)
        else:
            r = self.sel_rect()
            if r.width() < 3 or r.height() < 3:
                self.finish(None)
                return
            if self.video:
                g = r.translated(self.geometry().topLeft())
                self.hide()
                self.region.emit(g)
                self.close()
                return
            src = QRect(round(r.x() * k), round(r.y() * k), round(r.width() * k), round(r.height() * k))
            self.finish(self.shot.copy(src))

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.finish(None)

    def finish(self, pm):
        self.hide()
        self.done.emit(pm)
        self.close()


# ----------------------------------------------------------------- canvas
class BoxEdit(QPlainTextEdit):
    """Editor shown on top of a text box / callout.
    Enter = new line.  Click outside, Esc or Ctrl+Enter = done."""
    editingFinished = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.obj, self.snap, self.was_new, self.old_text, self.zoom = None, None, False, "", 1.0
        self.resized = False  # text size changed while typing: worth an undo step of its own
        self.setFrameShape(QFrame.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self.document().setDocumentMargin(0)

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape or (e.key() in (Qt.Key_Return, Qt.Key_Enter)
                                        and (e.modifiers() & Qt.ControlModifier)):
            self.clearFocus()  # finish (the text is kept)
        else:
            super().keyPressEvent(e)

    def focusOutEvent(self, e):
        super().focusOutEvent(e)
        # opening the text size or a colour list is not "clicking away"
        if e.reason() != Qt.PopupFocusReason and QApplication.activePopupWidget() is None:
            self.editingFinished.emit()


def copy_picture(pm):
    """Put a picture on the clipboard twice, both at full quality: as a plain bitmap, which every program
    can paste, and as a real PNG under the name "PNG", which browsers and Office look for.
    The bitmap goes first, so programs that take the first format they find behave as before."""
    img = pm.toImage()
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    ok = img.save(buf, "PNG", 70)  # PNG is always lossless; 70 = lighter packing, so Copy stays quick
    md = QMimeData()
    md.setImageData(img)
    if ok:
        md.setData('application/x-qt-windows-mime;value="PNG"', buf.data())
    QGuiApplication.clipboard().setMimeData(md)


class SizeList(QComboBox):
    """Drop-down list that tells when it closes, so typing can carry on."""
    closed = Signal()

    def hidePopup(self):
        super().hidePopup()
        QTimer.singleShot(0, self.closed.emit)


def cloud_path(r, target):
    """Scalloped 'revision cloud' outline around rectangle r."""
    pts = [r.topLeft(), r.topRight(), r.bottomRight(), r.bottomLeft()]
    path = QPainterPath()
    path.moveTo(pts[0])
    for i in range(4):
        a, b = pts[i], pts[(i + 1) % 4]
        dx, dy = b.x() - a.x(), b.y() - a.y()
        length = math.hypot(dx, dy)
        if length < 1:
            continue
        n = max(1, round(length / target))
        seg = length / n
        ux, uy = dx / length, dy / length
        nx, ny = uy, -ux  # outward normal (clockwise path, y down)
        h = seg * 0.5 * 4 / 3  # bezier handle that gives a ~semicircle bump
        for k in range(n):
            p0 = QPointF(a.x() + ux * seg * k, a.y() + uy * seg * k)
            p1 = QPointF(a.x() + ux * seg * (k + 1), a.y() + uy * seg * (k + 1))
            path.cubicTo(QPointF(p0.x() + nx * h, p0.y() + ny * h),
                         QPointF(p1.x() + nx * h, p1.y() + ny * h), p1)
    path.closeSubpath()
    return path


CALLOUT_FILL = QColor("#ffff00")  # default callout box colour (yellow, like a PDF callout)
CALLOUT_FONT = "Arial"
SHAPE_TOOLS = ("rect", "ellipse", "line", "arrow", "cloud")
BOX_SHAPES = ("rect", "ellipse", "cloud")   # shapes defined by a box: 8 resize handles
LINE_SHAPES = ("line", "arrow")             # shapes defined by two end points
TEXT_KINDS = ("text", "callout")
TEXT_SIZES = (10, 12, 14, 16, 18, 20, 24, 28, 32, 36, 42, 48, 60, 72, 96)
UNDO_LIMIT = 50  # undo steps kept


def straight(a, pt):
    """Shift + draw: the point nearest to pt that makes a line from a exactly horizontal, vertical or 45 degrees."""
    dx, dy = pt.x() - a.x(), pt.y() - a.y()
    k = round(math.atan2(dy, dx) / (math.pi / 4)) % 8
    ux, uy = ((1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1))[k]
    t = (dx * ux + dy * uy) / (ux * ux + uy * uy)
    return QPointF(a.x() + ux * t, a.y() + uy * t)


def _blend(dst, src, opacity=1.0, mode=QPainter.CompositionMode_Plus, x=0, y=0):
    q = QPainter(dst)
    q.setCompositionMode(mode)
    q.setOpacity(opacity)
    q.drawImage(x, y, src)
    q.end()


def _minus(a, b):
    """a - b for every colour channel, never below 0."""
    r = a.copy()
    r.invertPixels()
    _blend(r, b)
    r.invertPixels()
    return r


def sharpen(img, radius, amount=0.8):
    """Unsharp mask on an RGB32 image: gives back the crisp edges that scaling softens."""
    soft = img.copy()
    for i, (dx, dy) in enumerate(((-radius, 0), (radius, 0), (0, -radius), (0, radius))):
        _blend(soft, img, 1 / (i + 2), QPainter.CompositionMode_SourceOver, dx, dy)
    light, dark = _minus(img, soft), _minus(soft, img)
    out = img.copy()
    _blend(out, light, amount)
    out.invertPixels()
    _blend(out, dark, amount)
    out.invertPixels()
    return out


class Canvas(QWidget):
    changed = Signal()
    zoom_changed = Signal(float)
    text_size_changed = Signal(int)  # the size that the "text size" list should show
    tool_changed = Signal(str)  # "select" after Esc, so the window can un-press the tool buttons

    def __init__(self):
        super().__init__()
        self.pix = QPixmap()
        self.base = QPixmap()
        # Each step keeps a shared (copy-on-write) reference to the pictures, not a full copy,
        # and only the last UNDO_LIMIT steps are kept, so memory stays bounded on 4K snips.
        self.undo_stack, self.redo_stack = deque(maxlen=UNDO_LIMIT), deque(maxlen=UNDO_LIMIT)
        self.tool = "pen"
        self.color = QColor("#e81123")
        self.width = 4
        self.text_sizes = {"text": 28, "callout": 18}  # size for new text boxes / callouts
        self.a = self.b = None
        self._last_pt = None         # real mouse position while drawing (self.b may be straightened by Shift)
        self.path = None
        self.editor = None
        self.objs = []               # text boxes + callouts: stay editable until you save / copy / crop
        self.sel_obj, self.obj_drag, self.editing = None, None, None
        self.lock_press = None       # (object, point): mouse went down on a padlock, not released yet
        self.fill = None             # None = no fill
        self.live = None             # (tool, a, b): last shape, still editable until you click elsewhere
        # floating snip added with "Add": drag to place it, drag its corner to resize
        self.layers, self.sel, self.fl_drag = [], -1, None
        self.border_color, self.border_width = None, 4  # border for pictures in Add mode (None = no border)
        self.zoom = 1.0   # 1.0 = real pixels (1 image pixel = 1 screen pixel, sharp)
        self._view_cache = {}        # pictures already scaled for the current zoom (screen only)
        self._pan = None
        self.scroll = None
        self.setFocusPolicy(Qt.StrongFocus)
        self.origin, self.view_rect = QPointF(0, 0), QRectF()
        # callout drawing: 0 = idle, 1 = pressing on the arrow tip, 2 = tip set and the box follows the
        # mouse, 3 = pressing where the box goes (co_pos = mouse position)
        self.co_stage, self.co_tip, self.co_pos = 0, None, None
        self.setMouseTracking(True)

    def has_image(self):
        return not self.pix.isNull()

    def _scale(self):
        """Bigger screenshots (4K / HiDPI) get proportionally bigger text and line heads."""
        return max(1.0, self.pix.width() / 1200)

    # --- zoom (Ctrl + mouse wheel)
    def _z(self):
        """Image pixels -> widget (logical) pixels. zoom 1.0 = one image pixel per physical screen pixel."""
        return self.zoom / max(1.0, self.devicePixelRatioF())

    def _ip(self, e):
        """Mouse event position -> image coordinates."""
        return e.position() / self._z() + self.origin

    def set_zoom(self, z, anchor=None):
        z = min(8.0, max(0.1, z))
        if abs(z - self.zoom) < 1e-4:
            return
        if self.editor is not None:
            self._commit(self.editor)
        old_z, sa = self._z(), self.scroll
        vp = self.mapTo(sa.viewport(), anchor.toPoint()) if (sa is not None and anchor is not None) else None
        self.zoom = z
        self._view_cache.clear()
        self._relayout()
        self.update()
        self.zoom_changed.emit(self.zoom)
        if vp is not None:  # keep the point under the mouse where it was
            nz = self._z()
            sa.horizontalScrollBar().setValue(int(anchor.x() / old_z * nz - vp.x()))
            sa.verticalScrollBar().setValue(int(anchor.y() / old_z * nz - vp.y()))

    def step_zoom(self, factor, anchor=None):
        """Zoom in / out by a factor, always stopping at exactly 100% (the sharpest view) on the way past."""
        z = self.zoom * factor
        if abs(self.zoom - 1) > 1e-4 and (self.zoom - 1) * (z - 1) < 0 or abs(z - 1) < 1e-4:
            z = 1.0
        self.set_zoom(z, anchor)

    def _draw_zoomed(self, p, pm, rect, key, flatten=False):
        """Draw a picture for the current zoom, scaled smoothly straight to screen pixels and then sharpened.
        Only changes what is on screen: saving and copying use the original picture."""
        full = p.deviceTransform().mapRect(rect)
        x0, y0 = round(full.x()), round(full.y())
        w, h = max(1, round(full.width())), max(1, round(full.height()))
        zx, zy = w / pm.width(), h / pm.height()
        radius = max(1, round(max(zx, zy) * 0.8))
        if zx <= 1:  # smaller: scale the whole picture once
            part = QRect(0, 0, w, h)
        else:        # bigger: only the part you can see (plus a margin for the sharpening)
            vis = self.visibleRegion().boundingRect()
            if vis.isEmpty():
                vis = self.rect()
            base = p.deviceTransform().map(QPointF(self.origin))  # canvas corner in screen pixels
            k = self.devicePixelRatioF()
            seen = QRectF(base.x() + vis.x() * k, base.y() + vis.y() * k, vis.width() * k, vis.height() * k)
            m = radius * 2 + 2
            part = (seen.toAlignedRect().adjusted(-m, -m, m, m).translated(-x0, -y0)
                    .intersected(QRect(0, 0, w, h)))
            if part.isEmpty():
                return
        want = (pm.cacheKey(), w, h, part.getRect(), flatten)
        old = self._view_cache.get(key)
        if old is None or old[0] != want:
            alpha = pm.hasAlphaChannel() and not flatten
            if zx <= 1:
                img = pm.toImage().scaled(w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
            else:
                src = QRect(math.floor(part.x() / zx) - 2, math.floor(part.y() / zy) - 2,
                            math.ceil(part.width() / zx) + 5, math.ceil(part.height() / zy) + 5)
                src = src.intersected(pm.rect())
                img = QImage(part.size(), QImage.Format_ARGB32_Premultiplied)
                img.fill(Qt.transparent)
                q = QPainter(img)
                q.setRenderHint(QPainter.SmoothPixmapTransform)
                q.drawPixmap(QRectF(src.x() * zx - part.x(), src.y() * zy - part.y(),
                                    src.width() * zx, src.height() * zy), pm, QRectF(src))
                q.end()
            if not alpha:
                flat = QImage(img.size(), QImage.Format_RGB32)
                flat.fill(Qt.white)  # see-through parts (freeform snips) show the white page
                _blend(flat, img, 1.0, QPainter.CompositionMode_SourceOver)
                img = sharpen(flat, radius)
            old = self._view_cache[key] = (want, img)
        p.save()
        p.resetTransform()
        t = p.deviceTransform()  # what is left: screen scaling (e.g. 150%) and the widget's place in the window
        p.setRenderHint(QPainter.SmoothPixmapTransform, False)
        p.drawImage(QRectF((x0 + part.x() - t.dx()) / t.m11(), (y0 + part.y() - t.dy()) / t.m22(),
                           part.width() / t.m11(), part.height() / t.m22()), old[1], QRectF(old[1].rect()))
        p.restore()

    def fit_zoom(self):
        if self.scroll is None or self.view_rect.isEmpty():
            return
        vp = self.scroll.viewport()
        dpr = max(1.0, self.devicePixelRatioF())
        self.set_zoom(min(vp.width() * dpr / self.view_rect.width(),
                          vp.height() * dpr / self.view_rect.height()))

    # --- compose mode ("Add"): several pictures, each movable / resizable until you click outside
    def _lrect(self, L):
        return QRectF(L["pos"], QSizeF(L["pix"].width() * L["scale"], L["pix"].height() * L["scale"]))

    def _union(self):
        r = self._lrect(self.layers[0])
        for L in self.layers[1:]:
            r = r.united(self._lrect(L))
        return r

    def _relayout(self):
        if not self.layers:
            self.origin = QPointF(0, 0)
            self.view_rect = QRectF(0, 0, self.pix.width(), self.pix.height())
            self._apply_tool_cursor()
        else:
            u = self._union()
            self.origin = QPointF(math.floor(u.x()), math.floor(u.y()))
            self.view_rect = QRectF(self.origin, QSizeF(math.ceil(u.right() - self.origin.x()),
                                                        math.ceil(u.bottom() - self.origin.y())))
        z = self._z()
        self.setFixedSize(max(1, math.ceil(self.view_rect.width() * z)),
                          max(1, math.ceil(self.view_rect.height() * z)))

    def add_float(self, pm):
        if self.editor is not None:
            self._commit(self.editor)
        self.commit_live()
        self.flatten_objs()
        if not self.has_image():
            self.set_image(pm)
            return
        if not self.layers:  # the current picture becomes the first movable layer
            self.layers = [{"pix": self.pix.copy(), "base": self.base.copy(),
                            "pos": QPointF(0, 0), "scale": 1.0, "border": self._cur_border()}]
        u = self._union()
        self.layers.append({"pix": pm.copy(), "base": pm.copy(),
                            "pos": QPointF(round(u.right() + 12 * self._scale()), round(u.top())), "scale": 1.0,
                            "border": self._cur_border()})
        self.sel, self.fl_drag = len(self.layers) - 1, None
        self._relayout()
        self.setFocus()
        self.update()
        self.changed.emit()

    # --- picture borders (Add mode): the line is drawn just inside each picture's edge
    def _cur_border(self):
        return (QColor(self.border_color), self.border_width) if self.border_color is not None else None

    def _sel_layer(self):
        return self.layers[self.sel] if 0 <= self.sel < len(self.layers) else None

    def set_border_color(self, c):
        """Border colour for the selected picture (None = no border); new pictures get it too."""
        self.border_color = QColor(c) if c is not None else None
        L = self._sel_layer()
        if L is not None:
            L["border"] = self._cur_border()
        self.update()

    def set_border_width(self, w):
        self.border_width = w
        L = self._sel_layer()
        if L is not None and L.get("border") is not None:
            L["border"] = (QColor(L["border"][0]), w)
        self.update()

    def border_all(self):
        """Give every picture the current border (or remove it from all)."""
        for L in self.layers:
            L["border"] = self._cur_border()
        self.update()

    @staticmethod
    def _draw_border(p, rect, border):
        if not border:
            return
        color, w = border
        p.setPen(QPen(color, w, Qt.SolidLine, Qt.SquareCap, Qt.MiterJoin))
        p.setBrush(Qt.NoBrush)
        p.drawRect(QRectF(rect).adjusted(w / 2, w / 2, -w / 2, -w / 2))

    def commit_float(self):
        """Apply: flatten every layer into one picture."""
        if not self.layers:
            return
        ls, self.layers, self.fl_drag = self.layers, [], None
        imgs, bases, rects = [], [], []
        for L in ls:
            r = self._lrect(L)
            if abs(L["scale"] - 1) < 1e-3:
                img, bimg = L["pix"], L["base"]
            else:
                w, h = max(1, round(r.width())), max(1, round(r.height()))
                img = L["pix"].scaled(w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
                bimg = L["base"].scaled(w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
            imgs.append(img)
            bases.append(bimg)
            rects.append(QRectF(r.topLeft(), QSizeF(img.width(), img.height())))
        u = rects[0]
        for r in rects[1:]:
            u = u.united(r)
        u = u.toAlignedRect()
        self._push()  # undo returns to the picture as it was before "Add"

        def compose(items):
            out = QPixmap(u.size())
            out.fill(Qt.white)
            q = QPainter(out)
            for img, r, L in zip(items, rects, ls):
                x, y = round(r.x()) - u.x(), round(r.y()) - u.y()
                q.drawPixmap(x, y, img)
                self._draw_border(q, QRectF(x, y, img.width(), img.height()), L.get("border"))
            q.end()
            return out

        self.pix, self.base = compose(imgs), compose(bases)
        self._relayout()
        self.update()
        self.changed.emit()

    def remove_selected_layer(self):
        if len(self.layers) < 2 or not (0 <= self.sel < len(self.layers)):
            return
        self.layers.pop(self.sel)
        self.sel = len(self.layers) - 1
        if len(self.layers) == 1:
            self.commit_float()
            return
        self._relayout()
        self.update()
        self.changed.emit()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Shift:
            self._shift_changed(True)
        if e.key() == Qt.Key_Escape:
            self.escape()
            return
        if e.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            if self.layers:
                self.remove_selected_layer()
                return
            o = self._sel()
            if o is not None and self.editor is None:  # delete the selected text box / callout
                self._push()
                self.objs = [x for x in self.objs if x is not o]
                self.sel_obj = None
                self.update()
                return
        super().keyPressEvent(e)

    def _corner_pts(self, r):
        return {"tl": r.topLeft(), "tr": r.topRight(), "bl": r.bottomLeft(), "br": r.bottomRight()}

    def _corner_at(self, r, ip):
        hs = 15 * self._scale()
        for name, c in self._corner_pts(r).items():
            if QRectF(c.x() - hs, c.y() - hs, hs * 2, hs * 2).contains(ip):
                return name
        return None

    def _draw_handle(self, p, c, diag):
        """Round blue grip with a white two-headed diagonal arrow (diag +1 = \\ , -1 = /)."""
        sc = self._scale()
        p.setPen(QPen(QColor("white"), 2 * sc))
        p.setBrush(QColor("#2a76c6"))
        p.drawEllipse(c, 11 * sc, 11 * sc)
        d = 5.2 * sc
        a, b = QPointF(c.x() - d, c.y() - d * diag), QPointF(c.x() + d, c.y() + d * diag)
        p.setPen(QPen(QColor("white"), 1.8 * sc, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(a, b)
        for end, sg in ((b, 1), (a, -1)):
            ang = math.atan2(d * diag * sg, d * sg)
            for t in (-0.75, 0.75):
                p.drawLine(end, QPointF(end.x() - math.cos(ang + t) * 4.6 * sc,
                                        end.y() - math.sin(ang + t) * 4.6 * sc))

    def _paint_layers(self, p):
        p.fillRect(self.view_rect, Qt.white)
        for i, L in enumerate(self.layers):
            # pictures at 100% sit on whole pixels and are drawn 1:1, so they stay sharp while you arrange them;
            # resized ones, or any picture while zoomed out, need smoothing (without it thin strokes of text vanish)
            p.setRenderHint(QPainter.SmoothPixmapTransform, abs(L["scale"] - 1) >= 1e-3 or self._z() < 1)
            if abs(self.zoom - 1) < 1e-3:
                p.drawPixmap(self._lrect(L), L["pix"], QRectF(L["pix"].rect()))
            else:
                self._draw_zoomed(p, L["pix"], self._lrect(L), i)
            r = self._lrect(L)
            self._draw_border(p, QRectF(round(r.x()), round(r.y()), round(r.width()), round(r.height())),
                              L.get("border"))
        p.setRenderHint(QPainter.SmoothPixmapTransform, self._z() < 1)
        sc = self._scale()
        for i, L in enumerate(self.layers):
            r = self._lrect(L)
            if i == self.sel:  # just outside the picture, so its own border stays visible
                p.setPen(QPen(QColor("#2a76c6"), 2 * sc, Qt.DashLine))
                p.setBrush(Qt.NoBrush)
                p.drawRect(r.adjusted(-4 * sc, -4 * sc, 4 * sc, 4 * sc))
            else:
                p.setPen(QPen(QColor(150, 150, 150), 1, Qt.DotLine))
                p.setBrush(Qt.NoBrush)
                p.drawRect(r)
        if 0 <= self.sel < len(self.layers):
            r = self._lrect(self.layers[self.sel])
            pts = self._corner_pts(r)
            self._draw_handle(p, pts["tl"], 1)
            self._draw_handle(p, pts["br"], 1)
            self._draw_handle(p, pts["tr"], -1)
            self._draw_handle(p, pts["bl"], -1)
        if self.fl_drag and self.fl_drag[0] == "resize":  # live size badge
            L = self.fl_drag[4]
            r = self._lrect(L)
            text = f"{int(r.width())} x {int(r.height())}   ({int(L['scale'] * 100)}%)"
            f = QFont("Segoe UI")
            f.setPixelSize(int(13 * sc))
            f.setBold(True)
            p.setFont(f)
            w = QFontMetrics(f).horizontalAdvance(text) + 18 * sc
            h = QFontMetrics(f).height() + 8 * sc
            box = QRectF(r.left(), r.bottom() + 16 * sc, w, h)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(30, 30, 30, 220))
            p.drawRoundedRect(box, 6 * sc, 6 * sc)
            p.setPen(QColor("white"))
            p.drawText(box, int(Qt.AlignCenter), text)

    def _snap_pos(self, idx, pos):
        """Magnetic alignment against the other pictures (edges, centre, side-by-side gap)."""
        sc = self._scale()
        tol, gap = 10 * sc, 12 * sc
        r = self._lrect(self.layers[idx])
        w, h = r.width(), r.height()
        xs, ys = [], []
        for j, O in enumerate(self.layers):
            if j == idx:
                continue
            o = self._lrect(O)
            xs += [o.right() + gap, o.left() - w - gap, o.left(), o.right() - w]
            ys += [o.top(), o.bottom() - h, o.top() + (o.height() - h) / 2, o.bottom() + gap, o.top() - h - gap]
        x, y = pos.x(), pos.y()
        bx = min(xs, key=lambda t: abs(x - t), default=None)
        by = min(ys, key=lambda t: abs(y - t), default=None)
        if bx is not None and abs(x - bx) < tol:
            x = bx
        if by is not None and abs(y - by) < tol:
            y = by
        return QPointF(round(x), round(y))  # whole pixels: no half-pixel blur in the preview or the result

    def _float_mouse(self, e, kind):
        sc = self._scale()
        ip = self._ip(e)
        cur = self.layers[self.sel] if 0 <= self.sel < len(self.layers) else None
        corner = self._corner_at(self._lrect(cur), ip) if cur is not None else None
        hit = -1
        for i in range(len(self.layers) - 1, -1, -1):
            if self._lrect(self.layers[i]).contains(ip):
                hit = i
                break
        if kind == "press":
            if corner:
                r = self._lrect(cur)
                ax = r.left() if corner in ("tr", "br") else r.right()   # opposite corner stays fixed
                ay = r.top() if corner in ("bl", "br") else r.bottom()
                self.fl_drag = ("resize", e.globalPosition(), QPointF(ax, ay), cur["scale"], cur, corner)
            elif hit >= 0:
                L = self.layers.pop(hit)
                self.layers.append(L)  # bring to front
                self.sel = len(self.layers) - 1
                self.fl_drag = ("move", e.globalPosition(), QPointF(L["pos"]), L["scale"], L, None)
            else:
                self.commit_float()  # click outside = apply
                return
            self.setFocus()
            self.update()
        elif kind == "move":
            if self.fl_drag:
                mode, g0, ref, sc0, L, cn = self.fl_drag
                d = (e.globalPosition() - g0) / self._z()
                idx = self.layers.index(L)
                if mode == "move":
                    L["pos"] = self._snap_pos(idx, ref + d)
                else:
                    pw, ph = L["pix"].width(), L["pix"].height()
                    sx = 1 if cn in ("tr", "br") else -1
                    sy = 1 if cn in ("bl", "br") else -1
                    grow = (sx * d.x() / (pw * sc0) + sy * d.y() / (ph * sc0)) / 2
                    scale = max(0.1, sc0 * (1 + grow))
                    # 100% (the picture's real pixels, always sharp) wins over every other snap, so a small
                    # nudge of a corner never leaves the picture at 98% or 102%, which blurs text
                    at_100 = abs(pw * scale - pw) < 10 * sc and abs(ph * scale - ph) < 10 * sc
                    for j, O in enumerate(self.layers):  # match another picture's height / width
                        if at_100:
                            scale = 1.0
                            break
                        if j == idx:
                            continue
                        o = self._lrect(O)
                        if abs(ph * scale - o.height()) < 10 * sc:
                            scale = o.height() / ph
                            break
                        if abs(pw * scale - o.width()) < 10 * sc:
                            scale = o.width() / pw
                            break
                    L["scale"] = scale
                    w, h = pw * scale, ph * scale
                    L["pos"] = QPointF(round(ref.x() if sx == 1 else ref.x() - w),
                                       round(ref.y() if sy == 1 else ref.y() - h))
                self._relayout()
                self.update()
            else:
                if corner in ("tl", "br"):
                    self.setCursor(Qt.SizeFDiagCursor)
                elif corner in ("tr", "bl"):
                    self.setCursor(Qt.SizeBDiagCursor)
                else:
                    self.setCursor(Qt.SizeAllCursor if hit >= 0 else Qt.ArrowCursor)
        else:
            self.fl_drag = None
            self._relayout()
            self.update()

    # --- style setters: they also restyle the selected shape / text box / callout
    def _sel(self):
        o = self.sel_obj
        return o if (o is not None and self._is_obj(o)) else None

    def set_color(self, c):
        self.color = QColor(c)
        o = self._sel()
        if o is not None:
            o["color"] = QColor(c)
        if self.editor is not None:
            self._editor_style(self.editor)
        self.update()

    def set_width(self, w):
        self.width = w
        o = self._sel()
        if o is not None:
            o["width"] = w
        self.update()

    # --- text size (its own list in the toolbar, independent of the line thickness)
    def cur_text_size(self):
        o = self._sel()
        if o is not None and o["kind"] in TEXT_KINDS:
            return o["size"]
        return self.text_sizes["callout" if self.tool == "callout" else "text"]

    def _emit_text_size(self):
        self.text_size_changed.emit(self.cur_text_size())

    def set_text_size(self, size):
        """Resize the selected text box / callout, and use this size for the next ones."""
        o = self._sel()
        if o is not None and o["kind"] in TEXT_KINDS:
            self.text_sizes[o["kind"]] = size
            if o["size"] != size:
                ed = self.editor if self.editing is o else None
                if ed is None:
                    self._push()
                else:
                    ed.resized = True  # undo step is made when typing is finished
                o["size"], o["px"] = size, self._obj_px(size)
                if o.get("autoh"):  # height was never set by hand: let the box shrink with the text too
                    o["minh"] = self._line_h(o["kind"], o["px"])
                self._fit_obj(o)
                if ed is not None:
                    ed.setFont(self._font(max(6, int(o["px"] * ed.zoom)), o["kind"]))
                    self._place_editor(ed)
        elif self.tool in TEXT_KINDS:
            self.text_sizes[self.tool] = size
        else:  # picked before choosing a text tool: use it for both
            self.text_sizes = {k: size for k in TEXT_KINDS}
        self.focus_editor()
        self.update()

    def focus_editor(self):
        """Carry on typing after the size list was used."""
        if self.editor is not None:
            self.editor.setFocus()

    def set_fill(self, c):
        self.fill = QColor(c) if c is not None else None
        o = self._sel()
        if o is not None and o["kind"] not in LINE_SHAPES:
            o["fill"] = QColor(c) if c is not None else None
        self.update()

    def commit_live(self):
        if self.live:
            tool, a, b = self.live
            self.live = None
            self._push()
            p = QPainter(self.pix)
            p.setRenderHint(QPainter.Antialiasing)
            self._draw_shape(p, a, b, tool)
            p.end()
            self.update()

    def _editor_style(self, ed):
        ed.setStyleSheet(
            f"QPlainTextEdit {{ background: transparent; color: {ed.obj['color'].name()};"
            " border: none; padding: 0px; margin: 0px; }")

    def _apply_tool_cursor(self):
        if self.tool == "pan":
            self.setCursor(Qt.OpenHandCursor)
        else:
            self.unsetCursor()

    def escape(self):
        """Esc: finish the text being typed; otherwise cancel what is half drawn, deselect,
        and leave the current tool (back to the plain pointer, which only selects / moves things)."""
        if self.editor is not None:
            self._commit(self.editor)
            return
        if self.layers:  # arranging pictures: Esc changes nothing there
            return
        self.path = None
        self.obj_drag = self.lock_press = None
        self.set_tool("select")
        self.tool_changed.emit("select")

    def set_tool(self, tool):
        self.commit_pending()  # commit/discard unfinished text before switching
        self.sel_obj = None
        self.co_stage, self.co_tip, self.co_pos = 0, None, None
        self.a = self.b = None
        self.tool = tool
        self._emit_text_size()
        self._apply_tool_cursor()
        self.update()

    # --- text boxes + callouts: real objects, editable until you save / copy / crop
    def _obj_px(self, size):
        return int(size * self._scale())

    def _line_h(self, kind, px):
        """Height of a box with one line of text."""
        return self._text_doc("Ag", px, 100, kind=kind).size().height() + 8

    def _font(self, px, kind="text"):
        if kind == "callout":  # PDF-style callout: plain Arial
            f = QFont(CALLOUT_FONT)
            f.setPixelSize(px)
            return f
        f = QFont("Segoe UI")
        f.setPixelSize(px)
        f.setBold(True)
        return f

    def _text_doc(self, text, px, width, color=None, kind="text"):
        """Same layout engine for measuring (auto-grow) and for drawing, so they always agree."""
        doc = QTextDocument()
        doc.setDocumentMargin(0)
        doc.setDefaultFont(self._font(px, kind))
        doc.setPlainText(text)
        doc.setTextWidth(max(10.0, width))
        if color is not None:
            cur = QTextCursor(doc)
            cur.select(QTextCursor.Document)
            fmt = QTextCharFormat()
            fmt.setForeground(QColor(color))
            cur.mergeCharFormat(fmt)
        return doc

    def _fit_obj(self, o):
        """The box grows taller as you type (never smaller than the height you gave it).
        A callout also grows wider to fit its text on one line, like a PDF callout, until you
        resize its width by hand; the side the leader comes out of stays where it is."""
        if o["kind"] not in TEXT_KINDS:
            return
        box = o["box"]
        if o["kind"] == "callout" and o.get("autow"):
            ideal = self._text_doc(o["text"] or " ", o["px"], 100000, kind="callout").idealWidth()
            w = max(o.get("minw", 0), ideal + 16 + 4)
            if o["tip"] is not None and o["tip"].x() >= box.center().x():
                box.setLeft(box.right() - w)  # leader on the right: grow to the left
            else:
                box.setWidth(w)
        h = self._text_doc(o["text"] or " ", o["px"], box.width() - 16, kind=o["kind"]).size().height() + 8
        box.setHeight(max(o["minh"], h))

    def _is_obj(self, o):
        return any(x is o for x in self.objs)

    def _copy_objs(self, objs):
        return [{**o, "box": QRectF(o["box"]),
                 "tip": QPointF(o["tip"]) if o["tip"] is not None else None,
                 "a": QPointF(o["a"]) if o.get("a") is not None else None,
                 "b": QPointF(o["b"]) if o.get("b") is not None else None,
                 "color": QColor(o["color"]),
                 "fill": QColor(o["fill"]) if o["fill"] is not None else None} for o in objs]

    def _snapshot(self):
        # QPixmap(other) shares the pixel data; Qt only copies it when one of them is painted on.
        # `base` is almost never painted, so it is effectively free.
        return (QPixmap(self.pix), QPixmap(self.base), self._copy_objs(self.objs))

    def _new_obj(self, kind, box, tip=None):
        snap = self._snapshot()  # state before the new object exists (for undo)
        fill = self.fill
        if fill is None and kind == "callout":
            fill = CALLOUT_FILL
        o = {"kind": kind, "box": QRectF(box), "tip": QPointF(tip) if tip is not None else None,
             "text": "", "color": QColor(self.color), "width": self.width,
             "fill": QColor(fill) if fill is not None else None}
        o["size"] = self.text_sizes[kind]
        o["px"] = self._obj_px(o["size"])
        o["minh"] = box.height()
        o["autoh"] = kind == "callout" or box.height() < 2  # a dragged text box keeps the height you gave it
        if kind == "callout":
            # like a PDF callout the box fits its text: it starts small and widens as you type
            o["autow"], o["minw"] = True, 60 * self._scale()
            o["minh"] = max(4.0, min(box.height(),
                                     self._line_h("callout", o["px"])))
            self._fit_obj(o)
        if kind == "text":
            o["minh"] = max(box.height(), self._line_h("text", o["px"]))
            if box.height() < 2:  # plain click: centre the box on the click
                o["box"].moveTop(box.top() - o["minh"] / 2)
            o["box"].setHeight(max(o["minh"], box.height()))
        self.objs.append(o)
        self._edit_obj(o, snap, True)

    def _place_editor(self, ed):
        z, r = ed.zoom, ed.obj["box"].adjusted(8, 4, -8, -4)
        ed.setGeometry(QRectF(r.x() * z, r.y() * z, r.width() * z, r.height() * z).toRect())

    def _edit_obj(self, o, snap=None, is_new=False):
        self.commit_pending()
        if not self._is_obj(o):  # it was an empty box that just got removed
            return
        self.sel_obj, self.editing = o, o
        self._emit_text_size()
        ed = BoxEdit(self)
        ed.obj, ed.was_new, ed.old_text, ed.zoom = o, is_new, o["text"], self._z()
        ed.snap = snap if snap is not None else self._snapshot()
        ed.setFont(self._font(max(6, int(o["px"] * ed.zoom)), o["kind"]))
        if o.get("autow"):  # the box widens as you type, so never wrap inside the editor
            ed.setLineWrapMode(QPlainTextEdit.NoWrap)
        ed.setPlainText(o["text"])
        cur = ed.textCursor()
        cur.movePosition(QTextCursor.End)
        ed.setTextCursor(cur)
        self._editor_style(ed)
        self._place_editor(ed)
        ed.textChanged.connect(lambda e=ed: self._grow(e))
        ed.editingFinished.connect(lambda e=ed: self._commit(e))
        self.editor = ed
        ed.show()
        ed.setFocus()
        self.update()

    def _grow(self, ed):
        if ed is not self.editor:
            return
        o = ed.obj
        o["text"] = ed.toPlainText()
        self._fit_obj(o)
        self._place_editor(ed)
        self.update()

    def commit_pending(self):
        if self.editor is not None:
            self._commit(self.editor)
        self.commit_live()
        self.commit_float()

    def _commit(self, ed):
        if ed is not self.editor:  # stale signal from an old editor
            return
        self.editor = self.editing = None
        o = ed.obj
        text = ed.toPlainText().rstrip()
        ed.hide()
        ed.deleteLater()
        if o["kind"] == "text" and not text.strip():  # an empty text box simply disappears
            self.objs = [x for x in self.objs if x is not o]
            self.sel_obj = None
            self.update()
            return
        o["text"] = text
        self._fit_obj(o)
        if ed.was_new or ed.resized or text != ed.old_text:  # one undo step for "created / edited"
            self.undo_stack.append(ed.snap)
            self.redo_stack.clear()
            self.changed.emit()
        self.setFocus()
        self.update()

    def _style(self, o):
        return o["color"], o["width"], o["fill"]

    def _draw_obj(self, p, o, with_text=True):
        box = o["box"]
        if o["kind"] in BOX_SHAPES:
            self._draw_shape(p, box.topLeft(), box.bottomRight(), o["kind"], self._style(o))
            return
        if o["kind"] in LINE_SHAPES:
            self._draw_shape(p, o["a"], o["b"], o["kind"], self._style(o))
            return
        if o["kind"] == "callout":
            self._draw_callout(p, box, o["tip"], obj=o)
        elif o["fill"] is not None:
            p.setPen(Qt.NoPen)
            p.setBrush(o["fill"])
            p.drawRect(box)
        if with_text and o["text"]:
            w, h = box.width() - 16, box.height() - 8
            doc = self._text_doc(o["text"], o["px"], w, o["color"], o["kind"])
            p.save()
            p.translate(box.left() + 8, box.top() + 4)
            doc.drawContents(p, QRectF(0, 0, w, h))
            p.restore()

    def flatten_objs(self):
        """Burn all text boxes / callouts into the picture (before crop / adding pictures)."""
        self.commit_pending()
        if not self.objs:
            return
        p = QPainter(self.pix)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        for o in self.objs:
            self._draw_obj(p, o)
        p.end()
        self.objs, self.sel_obj, self.editing = [], None, None

    def export_pixmap(self):
        """The picture as it should be saved / copied (objects included, still editable afterwards)."""
        self.commit_pending()
        if not self.objs:
            return self.pix
        out = self.pix.copy()
        p = QPainter(out)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        for o in self.objs:
            self._draw_obj(p, o)
        p.end()
        return out

    def set_image(self, pm):
        if self.editor is not None:
            self.editor.hide()
            self.editor.deleteLater()
            self.editor = None
        self.live = None
        self.layers, self.fl_drag = [], None
        self.objs, self.sel_obj, self.obj_drag, self.editing, self._pan = [], None, None, None, None
        self.co_stage, self.co_tip, self.co_pos = 0, None, None
        self.lock_press = None
        self.pix, self.base = pm.copy(), pm.copy()
        self.zoom = 1.0
        self.undo_stack.clear()
        self.redo_stack.clear()
        self._relayout()
        self.zoom_changed.emit(self.zoom)
        self.update()
        self.changed.emit()

    # --- undo / redo
    def _push(self):
        self.undo_stack.append(self._snapshot())
        self.redo_stack.clear()
        self.changed.emit()

    def _restore(self, snap):
        self.pix, self.base, self.objs = snap
        self.sel_obj = self.editing = None
        self._relayout()
        self.update()
        self.changed.emit()

    def undo(self):
        if self.layers:  # composing: undo = remove the last added picture
            self.layers.pop()
            if len(self.layers) < 2:
                self.layers = []
            self.sel = len(self.layers) - 1
            self._relayout()
            self.update()
            self.changed.emit()
            return
        self.commit_pending()
        if self.undo_stack:
            self.redo_stack.append(self._snapshot())
            self._restore(self.undo_stack.pop())

    def redo(self):
        if self.redo_stack:
            self.undo_stack.append(self._snapshot())
            self._restore(self.redo_stack.pop())

    # --- drawing helpers
    def _pen(self):
        if self.tool == "highlighter":
            c = QColor(255, 235, 0, 110)
            return QPen(c, self.width * 3 + 6, Qt.SolidLine, Qt.FlatCap, Qt.RoundJoin)
        return QPen(self.color, self.width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)

    def _draw_shape(self, p, a, b, tool=None, style=None):
        """style = (color, width, fill) of a shape object; None = the current tool settings."""
        tool = tool or self.tool
        color, width, fill = style if style is not None else (self.color, self.width, self.fill)
        p.setPen(QPen(color, width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(fill if fill is not None else Qt.NoBrush)
        if tool == "rect":
            p.drawRect(QRectF(a, b).normalized())
        elif tool == "ellipse":
            p.drawEllipse(QRectF(a, b).normalized())
        elif tool == "cloud":
            r = QRectF(a, b).normalized()
            if r.width() > 6 and r.height() > 6:
                p.drawPath(cloud_path(r, (18 + width * 2) * self._scale()))
        elif tool == "line":
            p.setBrush(Qt.NoBrush)
            p.drawLine(a, b)
        elif tool == "arrow":
            p.setBrush(Qt.NoBrush)
            p.drawLine(a, b)
            ang = math.atan2(b.y() - a.y(), b.x() - a.x())
            size = 10 + width * 2
            pts = [b]
            for d in (-0.5, 0.5):
                pts.append(QPointF(b.x() - math.cos(ang + d) * size, b.y() - math.sin(ang + d) * size))
            p.setBrush(color)
            p.drawPolygon(QPolygonF(pts))

    def _draw_callout(self, p, box, tip, preview=False, obj=None):
        """PDF-style callout: thin outlined box, a short straight stub out of the left or right side,
        then a straight leader to an open arrowhead. preview=True = thin teal 'rubber band' look."""
        sc = self._scale()
        k = 18 * sc
        lw = max(1.0, 1.5 * sc)  # thin outline and leader, whatever the text size
        if preview:
            p.setPen(QPen(QColor("#5b8794"), lw, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.setBrush(QColor(110, 190, 200, 55))
        else:
            color, fill = obj["color"], obj["fill"]
            p.setPen(QPen(color, lw, Qt.SolidLine, Qt.SquareCap, Qt.MiterJoin))
            p.setBrush(fill if fill is not None else Qt.NoBrush)
        p.drawRect(box)
        p.setBrush(Qt.NoBrush)
        if not preview:
            p.setPen(QPen(obj["color"], lw, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        cy = box.center().y()
        if tip.x() < box.center().x():  # the leader always leaves horizontally, from the side facing the tip
            s0 = QPointF(box.left(), cy)
            knee = QPointF(s0.x() - k, cy)
        else:
            s0 = QPointF(box.right(), cy)
            knee = QPointF(s0.x() + k, cy)
        p.drawPolyline(QPolygonF([s0, knee, tip]))
        ang = math.atan2(tip.y() - knee.y(), tip.x() - knee.x())
        head = 12 * sc
        for d in (-0.5, 0.5):
            p.drawLine(tip, QPointF(tip.x() - math.cos(ang + d) * head, tip.y() - math.sin(ang + d) * head))

    def _co_new_box(self):
        """Box of the callout being drawn: the dragged rectangle, or a one-line box at the mouse
        whose near side (where the leader comes out) is on the mouse."""
        if self.co_stage == 3:
            box = QRectF(self.a, self.b).normalized()
            if box.width() > 12 and box.height() > 8:
                return box
        pos = self.a if self.co_stage == 3 else self.co_pos
        w, h = 60 * self._scale(), self._line_h("callout", self._obj_px(self.text_sizes["callout"]))
        x = pos.x() if pos.x() >= self.co_tip.x() else pos.x() - w
        # keep it on the picture
        x = max(0.0, min(x, self.pix.width() - w))
        y = max(0.0, min(pos.y() - h / 2, self.pix.height() - h))
        return QRectF(x, y, w, h)

    def _pan_begin(self, e):
        if self.scroll is None:
            return False
        self._pan = (e.globalPosition(), self.scroll.horizontalScrollBar().value(),
                     self.scroll.verticalScrollBar().value())
        self.setCursor(Qt.ClosedHandCursor)
        return True

    def _pan_move(self, e):
        g0, h0, v0 = self._pan
        d = e.globalPosition() - g0
        self.scroll.horizontalScrollBar().setValue(int(h0 - d.x()))
        self.scroll.verticalScrollBar().setValue(int(v0 - d.y()))

    def _pan_end(self):
        self._pan = None
        self._apply_tool_cursor()

    def _co_handles(self, box):
        cx, cy = box.center().x(), box.center().y()
        return {"tl": box.topLeft(), "tr": box.topRight(), "bl": box.bottomLeft(), "br": box.bottomRight(),
                "t": QPointF(cx, box.top()), "b": QPointF(cx, box.bottom()),
                "l": QPointF(box.left(), cy), "r": QPointF(box.right(), cy)}

    def _shape_hit(self, o, pt):
        """Is pt on this shape? Its outline (or inside, when it is filled), so you can still draw
        a new shape inside an empty rectangle."""
        sc = self._scale()
        tol = max(7 * sc, o["width"] / 2 + 4 * sc)
        if o["kind"] in LINE_SHAPES:
            a, b = o["a"], o["b"]
            dx, dy = b.x() - a.x(), b.y() - a.y()
            ln2 = dx * dx + dy * dy
            t = 0.0 if ln2 == 0 else max(0.0, min(1.0, ((pt.x() - a.x()) * dx + (pt.y() - a.y()) * dy) / ln2))
            return math.hypot(pt.x() - (a.x() + t * dx), pt.y() - (a.y() + t * dy)) <= tol
        box = o["box"]
        filled = o["fill"] is not None
        if o["kind"] == "cloud":
            tol += (18 + o["width"] * 2) * sc * 0.4  # the bumps stick out of the box
        if o["kind"] == "ellipse":
            rx, ry = box.width() / 2, box.height() / 2
            if rx < 1 or ry < 1:
                return False
            c = box.center()
            e = math.hypot((pt.x() - c.x()) / rx, (pt.y() - c.y()) / ry)
            return (filled and e <= 1) or abs(e - 1) * min(rx, ry) <= tol
        if not box.adjusted(-tol, -tol, tol, tol).contains(pt):
            return False
        return filled or not box.adjusted(tol, tol, -tol, -tol).contains(pt)

    def _obj_hit(self, o, pt):
        hs = 10 * self._scale()
        if o["kind"] in LINE_SHAPES:
            for name in ("a", "b"):
                if (pt - o[name]).manhattanLength() <= hs * 1.8:
                    return name
            return "move" if self._shape_hit(o, pt) else None
        if o["kind"] in BOX_SHAPES:
            for name, c in self._co_handles(o["box"]).items():
                if abs(pt.x() - c.x()) <= hs and abs(pt.y() - c.y()) <= hs:
                    return name
            return "move" if self._shape_hit(o, pt) else None
        if o["tip"] is not None and (pt - o["tip"]).manhattanLength() <= hs * 1.8:
            return "tip"
        for name, c in self._co_handles(o["box"]).items():
            if abs(pt.x() - c.x()) <= hs and abs(pt.y() - c.y()) <= hs:
                return name
        return "move" if o["box"].contains(pt) else None

    def _obj_at(self, pt, kinds=TEXT_KINDS):
        hs = 10 * self._scale()
        for o in reversed(self.objs):
            if o["kind"] not in kinds or o.get("locked"):  # locked = clicks go straight through it
                continue
            if o["kind"] in SHAPE_TOOLS:
                if self._shape_hit(o, pt):
                    return o
                continue
            if o["box"].contains(pt) or (o["tip"] is not None and (pt - o["tip"]).manhattanLength() <= hs * 1.8):
                return o
        return None

    # --- padlock: open on the selected object, closed on every locked one (screen only, never saved / copied)
    def _lock_r(self):
        return 11 / self._z()  # same size on screen at every zoom

    def _lock_pos(self, o):
        """Centre of the padlock: just outside the object, clear of its grips, and inside the picture."""
        r = self._lock_r()
        gap = 10 * self._scale() + r
        area = QRectF(self.pix.rect()).adjusted(r, r, -r, -r)
        if o["kind"] in LINE_SHAPES:  # beside the middle of the line
            a, b = o["a"], o["b"]
            dx, dy = b.x() - a.x(), b.y() - a.y()
            ln = math.hypot(dx, dy) or 1.0
            n = QPointF(dy / ln, -dx / ln) * (gap + o["width"] / 2)
            m = (a + b) / 2
            spots = [m + n, m - n]
        else:
            b = o["box"]
            spots = [QPointF(b.right() + gap, b.top() - gap), QPointF(b.left() - gap, b.top() - gap),
                     QPointF(b.right() + gap, b.bottom() + gap), QPointF(b.left() - gap, b.bottom() + gap),
                     QPointF(b.right() - 2 * gap, b.top() + 2 * gap)]  # fills the picture: inside
        for c in spots:
            if area.contains(c):
                return c
        c = spots[-1]
        return QPointF(max(area.left(), min(area.right(), c.x())), max(area.top(), min(area.bottom(), c.y())))

    def _lock_at(self, pt):
        """The object whose padlock is under pt."""
        sel, r = self._sel(), self._lock_r() * 1.15
        for o in ([sel] if sel is not None else []) + [x for x in reversed(self.objs) if x.get("locked")]:
            d = pt - self._lock_pos(o)
            if math.hypot(d.x(), d.y()) <= r:
                return o
        return None

    def _toggle_lock(self, o):
        self.commit_pending()
        if not self._is_obj(o):  # it was an empty text box that just disappeared
            return
        self._push()
        o["locked"] = not o.get("locked")
        self.sel_obj = None if o["locked"] else o  # unlocked: ready to adjust again
        self._emit_text_size()
        self.update()

    def _paint_lock(self, p, o):
        locked = bool(o.get("locked"))
        blue = QColor("#2a76c6")
        p.save()
        p.translate(self._lock_pos(o))
        k = self._lock_r() / 11
        p.scale(k, k)
        p.setPen(QPen(blue, 1.4))
        p.setBrush(blue if locked else QColor("white"))
        p.drawEllipse(QPointF(0, 0), 10, 10)
        ink = QColor("white") if locked else blue
        p.setPen(QPen(ink, 1.6, Qt.SolidLine, Qt.RoundCap))
        p.setBrush(Qt.NoBrush)
        x = 0 if locked else 3.2  # open: the shackle is swung out to the side
        path = QPainterPath(QPointF(x - 2.6, -0.5))
        path.lineTo(x - 2.6, -2.8)
        path.arcTo(QRectF(x - 2.6, -5.4, 5.2, 5.2), 180, -180)
        path.lineTo(x + 2.6, -0.5 if locked else -2.2)
        p.drawPath(path)
        p.setPen(Qt.NoPen)
        p.setBrush(ink)
        p.drawRoundedRect(QRectF(-4.2, -0.8, 8.4, 6.2), 1.2, 1.2)
        p.restore()

    def _co_cursor(self, part):
        if part in ("tl", "br"):
            self.setCursor(Qt.SizeFDiagCursor)
        elif part in ("tr", "bl"):
            self.setCursor(Qt.SizeBDiagCursor)
        elif part in ("t", "b"):
            self.setCursor(Qt.SizeVerCursor)
        elif part in ("l", "r"):
            self.setCursor(Qt.SizeHorCursor)
        elif part in ("tip", "a", "b"):
            self.setCursor(Qt.CrossCursor)
        elif part == "move":
            self.setCursor(Qt.SizeAllCursor)
        else:
            self._apply_tool_cursor()

    def _paint_obj_handles(self, p, o):
        sc, box = self._scale(), o["box"]
        if o["kind"] in LINE_SHAPES:  # a round grip on each end
            p.setBrush(QColor("white"))
            p.setPen(QPen(QColor("#2a76c6"), 1.5 * sc))
            for c in (o["a"], o["b"]):
                p.drawEllipse(c, 6 * sc, 6 * sc)
            return
        p.setPen(QPen(QColor("#2a76c6"), 1.5 * sc, Qt.DashLine))
        p.setBrush(Qt.NoBrush)
        p.drawRect(box.adjusted(-3 * sc, -3 * sc, 3 * sc, 3 * sc))
        hs = 5 * sc
        p.setPen(QPen(QColor("#2a76c6"), 1.5 * sc))
        p.setBrush(QColor("white"))
        for c in self._co_handles(box).values():
            p.drawRect(QRectF(c.x() - hs, c.y() - hs, hs * 2, hs * 2))
        if o["tip"] is not None:  # arrow-tip grip
            p.setBrush(QColor("#2a76c6"))
            p.setPen(QPen(QColor("white"), 1.5 * sc))
            p.drawEllipse(o["tip"], 7 * sc, 7 * sc)

    def paintEvent(self, _):
        p = QPainter(self)
        if self.pix.isNull():
            return
        z = self._z()
        p.scale(z, z)
        p.translate(-self.origin)
        if z < 1:
            p.setRenderHint(QPainter.SmoothPixmapTransform)
        if self.layers:
            self._paint_layers(p)
        elif abs(self.zoom - 1) < 1e-3:
            p.drawPixmap(0, 0, self.pix)
        else:
            self._draw_zoomed(p, self.pix, QRectF(self.pix.rect()), "main", flatten=True)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        for o in self.objs:
            self._draw_obj(p, o, with_text=(o is not self.editing))
        o = self._sel()
        if o is not None:
            self._paint_obj_handles(p, o)
        for x in self.objs:
            if x is o or x.get("locked"):
                self._paint_lock(p, x)
        if self.a is not None and self.b is not None:
            if self.tool in SHAPE_TOOLS:
                self._draw_shape(p, self.a, self.b)
            elif self.tool == "crop":
                p.setPen(QPen(Qt.white, 1, Qt.DashLine))
                p.setBrush(QColor(0, 120, 215, 50))
                p.drawRect(QRectF(self.a, self.b).normalized())
            elif self.tool == "text":
                p.setPen(QPen(QColor("#2a76c6"), 1.5 * self._scale(), Qt.DashLine))
                p.setBrush(Qt.NoBrush)
                p.drawRect(QRectF(self.a, self.b).normalized())
        if self.live:
            t, la, lb = self.live
            self._draw_shape(p, la, lb, t)
            sc = self._scale()
            r = QRectF(la, lb).normalized().adjusted(-4 * sc, -4 * sc, 4 * sc, 4 * sc)
            p.setPen(QPen(QColor("#2a76c6"), 1, Qt.DashLine))
            p.setBrush(Qt.NoBrush)
            p.drawRect(r)
            p.setPen(QPen(QColor("#2a76c6"), 1))
            p.setBrush(QColor("white"))
            hs = 3.5 * sc
            for c in (r.topLeft(), r.topRight(), r.bottomLeft(), r.bottomRight()):
                p.drawRect(QRectF(c.x() - hs, c.y() - hs, hs * 2, hs * 2))
        if self.tool == "callout" and self.co_stage:
            sc, d = self._scale(), self.co_pos - self.co_tip
            if self.co_stage < 3 and math.hypot(d.x(), d.y()) < 12 * sc:  # still on the tip: just mark it
                p.setPen(QPen(QColor("#5b8794"), 1.5 * sc))
                p.setBrush(QColor(110, 190, 200, 55))
                p.drawEllipse(self.co_tip, 5 * sc, 5 * sc)
            else:
                self._draw_callout(p, self._co_new_box(), self.co_tip, preview=True)
        if self.path and self.tool in ("pen", "highlighter"):
            p.setPen(self._pen())
            p.setBrush(Qt.NoBrush)
            p.drawPath(self.path)

    def _begin_obj_drag(self, o, part, pt):
        self.sel_obj = o
        self._emit_text_size()
        self.obj_drag = {"o": o, "part": part, "pt": pt, "moved": False, "box": QRectF(o["box"]),
                         "tip": QPointF(o["tip"]) if o["tip"] is not None else None,
                         "a": QPointF(o["a"]) if o.get("a") is not None else None,
                         "b": QPointF(o["b"]) if o.get("b") is not None else None}
        self.setFocus()
        self.update()

    def mousePressEvent(self, e):
        if not self.has_image():
            return
        if e.button() == Qt.MiddleButton or (self.tool == "pan" and e.button() == Qt.LeftButton):
            if self._pan_begin(e):  # hold the wheel button (or use the hand tool) and drag
                return
        if e.button() != Qt.LeftButton:
            return
        if self.layers:
            self._float_mouse(e, "press")
            return
        pt = self._ip(e)
        if self.tool == "callout" and self.co_stage == 2:  # arrow tip is set: now click or drag the box
            self.co_stage, self.co_pos = 3, pt
            self.a = self.b = self._last_pt = pt
            self.update()
            return
        o = self._lock_at(pt)
        if o is not None:  # a click toggles the lock; a drag from here draws as usual (see mouseMoveEvent)
            self.lock_press = (o, pt)
            return
        self._press_at(pt)

    def _press_at(self, pt):
        o = self._sel()
        if o is not None:  # grab a handle / the body of the selected text box or callout
            part = self._obj_hit(o, pt)
            if part:
                self.commit_pending()
                self._begin_obj_drag(o, part, pt)
                return
        if self.tool in ("text", "callout", "select") or self.tool in SHAPE_TOOLS:  # click one = select + move it
            kinds = {"select": TEXT_KINDS + SHAPE_TOOLS}.get(self.tool, TEXT_KINDS if self.tool in TEXT_KINDS
                                                            else SHAPE_TOOLS)
            o = self._obj_at(pt, kinds)
            if o is not None:
                self.commit_pending()
                self._begin_obj_drag(o, "move", pt)
                return
        self.sel_obj = None
        self.commit_pending()  # clicking elsewhere finishes (or removes, if empty) the open text box
        self._emit_text_size()
        if self.tool == "select":  # the plain pointer draws nothing
            self.update()
            return
        if self.tool == "callout":
            self.co_stage, self.co_tip, self.co_pos = 1, pt, pt  # first press = where the arrow points
        self.a = self.b = self._last_pt = pt
        if self.tool in ("pen", "highlighter"):
            self.path = QPainterPath(pt)
            self.path.lineTo(pt + QPointF(0.01, 0))
        elif self.tool == "eraser":
            self._push()
            self._erase(pt)
        self.update()

    def mouseMoveEvent(self, e):
        if self._pan:
            self._pan_move(e)
            return
        if self.layers:
            self._float_mouse(e, "move")
            return
        pt = self._ip(e)
        if self.lock_press:
            p0 = self.lock_press[1]
            if (pt - p0).manhattanLength() * self._z() <= 5:  # a slightly shaky click is still a click
                return
            self.lock_press = None
            self._press_at(p0)
        if self.obj_drag:
            d = self.obj_drag
            o, delta, part = d["o"], pt - d["pt"], d["part"]
            if not d["moved"]:
                d["moved"] = True
                self._push()  # one undo step for the whole drag
            mn = 24 * self._scale()
            if part == "move":
                o["box"] = d["box"].translated(delta)
                if o["tip"] is not None:
                    o["tip"] = d["tip"] + delta
                if d["a"] is not None:
                    o["a"], o["b"] = d["a"] + delta, d["b"] + delta
            elif part == "tip":
                o["tip"] = d["tip"] + delta
            elif part in ("a", "b"):  # drag one end of a line / arrow
                o[part] = d[part] + delta
                if e.modifiers() & Qt.ShiftModifier:  # keep it straight, seen from the other end
                    o[part] = straight(o["b" if part == "a" else "a"], o[part])
                o["box"] = QRectF(o["a"], o["b"]).normalized()
            else:
                box0, nb = d["box"], QRectF(d["box"])
                if "l" in part:
                    nb.setLeft(min(box0.left() + delta.x(), box0.right() - mn))
                if "r" in part:
                    nb.setRight(max(box0.right() + delta.x(), box0.left() + mn))
                if "t" in part:
                    nb.setTop(min(box0.top() + delta.y(), box0.bottom() - mn))
                if "b" in part:
                    nb.setBottom(max(box0.bottom() + delta.y(), box0.top() + mn))
                o["box"] = nb
                if o["kind"] in TEXT_KINDS:
                    if "t" in part or "b" in part:
                        o["minh"], o["autoh"] = max(mn, nb.height()), False
                    if ("l" in part or "r" in part) and o.get("autow"):
                        o["autow"] = False  # width set by hand: from now on the text wraps instead
                    self._fit_obj(o)  # narrower box = text wraps = box grows
            self.update()
            return
        if self.a is None and self.co_stage == 0:
            o, lk = self._sel(), self._lock_at(pt) if self.tool != "pan" else None
            if lk is not None:
                self.setCursor(Qt.PointingHandCursor)
                self.setToolTip("Locked - click to unlock" if lk.get("locked") else "Click to lock")
            else:
                self.setToolTip("")
                self._co_cursor(self._obj_hit(o, pt) if o is not None else None)
        if self.tool == "callout" and self.co_stage:
            self.co_pos = pt
            if self.co_stage == 3:
                self.b = pt
            self.update()
            return
        if self.a is None:
            return
        self._last_pt = pt
        self._set_end(bool(e.modifiers() & Qt.ShiftModifier))
        if self.tool in ("pen", "highlighter") and self.path:
            self.path.lineTo(pt)
        elif self.tool == "eraser":
            self._erase(pt)
        self.update()

    def _set_end(self, shift):
        """End point of what is being drawn; Shift keeps lines and arrows straight."""
        self.b = straight(self.a, self._last_pt) if (shift and self.tool in LINE_SHAPES) else self._last_pt

    def _shift_changed(self, down):
        """Shift pressed / released in the middle of drawing a line: straighten it (or let go) at once."""
        if self.a is not None and self._last_pt is not None and self.tool in LINE_SHAPES:
            self._set_end(down)
            self.update()

    def keyReleaseEvent(self, e):
        if e.key() == Qt.Key_Shift:
            self._shift_changed(False)
        super().keyReleaseEvent(e)

    def mouseDoubleClickEvent(self, e):
        """Double-click a text box / callout to edit its text again."""
        if e.button() == Qt.LeftButton and not self.layers:
            if self.co_stage:  # double-click on the arrow tip counts as one click
                return
            if self.tool != "pan" and self._lock_at(self._ip(e)) is not None:
                return  # double-click on a padlock counts as one click
            o = self._obj_at(self._ip(e), TEXT_KINDS)
            if o is not None and o is not self.editing:
                self.obj_drag = None
                self._edit_obj(o)
                return
        super().mouseDoubleClickEvent(e)

    def mouseReleaseEvent(self, e):
        if self._pan and e.button() in (Qt.MiddleButton, Qt.LeftButton):
            self._pan_end()
            return
        if e.button() != Qt.LeftButton:
            return
        if self.lock_press:
            o, self.lock_press = self.lock_press[0], None
            self._toggle_lock(o)
            return
        if self.obj_drag:
            self.obj_drag = None
            return
        if self.layers:
            self._float_mouse(e, "release")
            return
        if self.tool == "callout":
            if self.co_stage == 1:  # arrow tip done, the box comes next
                self.co_stage, self.co_pos = 2, self._ip(e)
            elif self.co_stage == 3:
                self.co_pos = self.b = self._ip(e)
                box, tip = self._co_new_box(), self.co_tip
                self.co_stage, self.co_tip, self.co_pos = 0, None, None
                self.a = self.b = None
                self._new_obj("callout", box, tip)
                return
            self.a = self.b = None
            self.update()
            return
        if self.tool == "text" and self.a is not None and self.b is not None:
            a, b, sc = self.a, self.b, self._scale()
            self.a = self.b = None
            if (b - a).manhattanLength() > 14 * sc:  # dragged: that is the box
                self._new_obj("text", QRectF(a, b).normalized())
            else:  # plain click: default width, centred on the click
                self._new_obj("text", QRectF(a.x(), a.y(), 260 * sc, 0))
            return
        if self.a is None:
            return
        if self.tool in ("pen", "highlighter") and self.path:
            self._push()
            p = QPainter(self.pix)
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(self._pen())
            p.drawPath(self.path)
            p.end()
        elif self.tool in SHAPE_TOOLS:
            if (self.b - self.a).manhattanLength() > 2:
                # a real object: stays selectable, movable and resizable (and its colour / fill / size
                # changeable) until the picture is cropped or another picture is added
                self._push()
                line = self.tool in LINE_SHAPES
                o = {"kind": self.tool, "box": QRectF(self.a, self.b).normalized(), "tip": None, "text": "",
                     "color": QColor(self.color), "width": self.width,
                     "fill": QColor(self.fill) if (self.fill is not None and not line) else None,
                     "px": 0, "minh": 0, "a": QPointF(self.a), "b": QPointF(self.b)}
                self.objs.append(o)
                self.sel_obj = o
        elif self.tool == "crop":
            r = QRectF(self.a, self.b).normalized().toRect().intersected(self.pix.rect())
            if r.width() > 5 and r.height() > 5:
                self._push()
                self.flatten_objs()
                self.pix, self.base = self.pix.copy(r), self.base.copy(r)
                self._relayout()
        self.a = self.b = self.path = None
        self.update()

    def _erase(self, pt):
        """Erase = paint the original screenshot back over annotations."""
        p = QPainter(self.pix)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(self.base)
        r = 8 + self.width * 2
        p.drawEllipse(pt, r, r)
        p.end()


# ------------------------------------------------------------------ icons
PINK_FRAME = QColor("#f9e2e6")   # title bar / toolbar band / status bar, like MetraLab Viewer
PINK_BORDER = QColor("#ecc3cc")
ACCENT = {"ocr": "#0f6cbd", "add_img": "#0f6cbd", "text": "#0f6cbd", "rec": "#d13438", "pen": "#d13438", "highlighter": "#f2b800", "new": "#0f6cbd", "save": "#0f6cbd"}


def make_icon(name):
    """Draw a crisp vector icon (24x24 grid) so no image files are needed."""

    def render(col, acc, name):
        S = 96
        pm = QPixmap(S, S)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        p.scale(S / 24, S / 24)
        if name == "redo":
            p.translate(24, 0)
            p.scale(-1, 1)
            name = "undo"
        pen = QPen(QColor(col), 1.7, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)

        def L(x1, y1, x2, y2):
            p.drawLine(QPointF(x1, y1), QPointF(x2, y2))

        def poly(*pts):
            path = QPainterPath(QPointF(*pts[0]))
            for pt in pts[1:]:
                path.lineTo(QPointF(*pt))
            path.closeSubpath()
            p.drawPath(path)

        def dashed():
            d = QPen(pen)
            d.setStyle(Qt.CustomDashLine)
            d.setDashPattern([1.5, 1.3])
            d.setCapStyle(Qt.FlatCap)
            p.setPen(d)

        if name == "new":
            p.setPen(QPen(QColor(acc), 2.2, Qt.SolidLine, Qt.RoundCap))
            L(12, 4.5, 12, 19.5)
            L(4.5, 12, 19.5, 12)
        elif name == "m_rect":
            dashed()
            p.drawRoundedRect(QRectF(3.5, 5, 17, 14), 1.5, 1.5)
        elif name == "m_free":
            dashed()
            path = QPainterPath(QPointF(4.5, 15.5))
            path.cubicTo(2.5, 7, 11, 3.5, 16, 6)
            path.cubicTo(22, 9, 18, 18, 12.5, 16.5)
            path.cubicTo(9.5, 15.5, 8, 18.5, 4.5, 15.5)
            p.drawPath(path)
        elif name == "m_full":
            p.drawRoundedRect(QRectF(3, 4.5, 18, 12), 1.5, 1.5)
            L(8, 20, 16, 20)
            L(12, 16.5, 12, 20)
        elif name == "clock":
            p.drawEllipse(QPointF(12, 12), 8.5, 8.5)
            L(12, 7, 12, 12)
            L(12, 12, 15.5, 14)
        elif name == "undo":
            L(4.5, 12, 9.5, 7)
            L(4.5, 12, 9.5, 17)
            path = QPainterPath(QPointF(5, 12))
            path.cubicTo(10, 6.5, 19.5, 7, 20, 17.5)
            p.drawPath(path)
        elif name == "save":
            p.drawRoundedRect(QRectF(4, 4, 16, 16), 2, 2)
            p.drawRect(QRectF(8, 4, 8, 5))
            p.setPen(QPen(QColor(acc), 1.7, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.drawRect(QRectF(7.5, 13, 9, 7))
        elif name == "copy":
            p.drawRoundedRect(QRectF(9, 9, 11, 11), 2, 2)
            path = QPainterPath(QPointF(5, 15))
            path.lineTo(5, 6.5)
            path.quadTo(5, 5, 6.5, 5)
            path.lineTo(14.5, 5)
            p.drawPath(path)
        elif name == "cam":
            p.drawRoundedRect(QRectF(3, 7, 18, 12), 2, 2)
            path = QPainterPath(QPointF(8, 7))
            path.lineTo(9.5, 4.5)
            path.lineTo(14.5, 4.5)
            path.lineTo(16, 7)
            p.drawPath(path)
            p.drawEllipse(QPointF(12, 13), 3.4, 3.4)
        elif name == "video":
            p.drawRoundedRect(QRectF(3, 6.5, 13, 11), 2, 2)
            poly((16, 11), (21, 8), (21, 16), (16, 13))
        elif name == "rec":
            p.setPen(QPen(QColor(acc), 1.7))
            p.setBrush(QColor(acc))
            p.drawEllipse(QPointF(12, 12), 6.5, 6.5)
        elif name == "stop":
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(col))
            p.drawRoundedRect(QRectF(6, 6, 12, 12), 2, 2)
        elif name == "pause":
            p.setPen(QPen(QColor(col), 3, Qt.SolidLine, Qt.RoundCap))
            L(9, 6.5, 9, 17.5)
            L(15, 6.5, 15, 17.5)
        elif name == "close":
            L(6, 6, 18, 18)
            L(18, 6, 6, 18)
        elif name == "more":
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(col))
            for x in (5, 12, 19):
                p.drawEllipse(QPointF(x, 12), 1.8, 1.8)
        elif name == "pen":
            poly((4, 20), (5.2, 15.2), (16, 4.5), (19.5, 8), (8.8, 18.8))
            L(13.5, 7, 17, 10.5)
            p.setBrush(QColor(acc))
            poly((4, 20), (5.2, 15.2), (8.8, 18.8))
        elif name == "highlighter":
            poly((8.5, 13.5), (15, 7), (19.5, 11.5), (13, 18))
            poly((8.5, 13.5), (13, 18), (9, 19), (6.5, 16.5))
            p.setPen(QPen(QColor(acc), 3, Qt.SolidLine, Qt.FlatCap))
            L(4, 21.5, 15, 21.5)
        elif name == "eraser":
            poly((3.5, 14.5), (12.5, 5.5), (19.5, 12.5), (12, 20), (8, 20))
            L(8, 10, 15, 17)
            L(12, 20, 21, 20)
        elif name == "t_rect":
            p.drawRoundedRect(QRectF(4, 6, 16, 12), 1.5, 1.5)
        elif name == "t_ellipse":
            p.drawEllipse(QRectF(4, 5, 16, 14))
        elif name == "t_line":
            L(5, 19, 19, 5)
        elif name == "t_arrow":
            L(5, 19, 18, 6)
            L(10, 6, 18, 6)
            L(18, 6, 18, 14)
        elif name == "text":
            p.setPen(QPen(QColor(acc), 3.2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            L(5, 5.5, 19, 5.5)
            L(12, 5.5, 12, 19.5)
            L(8.5, 19.5, 15.5, 19.5)
        elif name == "add_img":
            p.drawRoundedRect(QRectF(3.5, 5, 12, 10), 1.5, 1.5)
            p.setPen(QPen(QColor(acc), 2.2, Qt.SolidLine, Qt.RoundCap))
            L(15, 17.5, 21, 17.5)
            L(18, 14.5, 18, 20.5)
        elif name == "callout":
            p.drawRect(QRectF(3.5, 3.5, 13, 8))
            path = QPainterPath(QPointF(10, 11.5))
            path.lineTo(10, 15.5)
            path.lineTo(19.5, 20.5)
            p.drawPath(path)
            ang = math.atan2(5, 9.5)
            for d in (-0.5, 0.5):
                L(19.5, 20.5, 19.5 - math.cos(ang + d) * 4.5, 20.5 - math.sin(ang + d) * 4.5)
        elif name == "ocr":
            for x, y, sx, sy in ((3.5, 3.5, 1, 1), (20.5, 3.5, -1, 1), (3.5, 20.5, 1, -1), (20.5, 20.5, -1, -1)):
                path = QPainterPath(QPointF(x, y + sy * 5.5))
                path.lineTo(x, y)
                path.lineTo(x + sx * 5.5, y)
                p.drawPath(path)
            p.setPen(QPen(QColor(acc), 2.4, Qt.SolidLine, Qt.RoundCap))
            L(8.5, 8.5, 15.5, 8.5)
            L(12, 8.5, 12, 16)
        elif name == "hand":
            for x, top in ((8.5, 6.5), (11.5, 4.5), (14.5, 5), (17.5, 7.5)):
                L(x, top, x, 13)
            path = QPainterPath(QPointF(6.5, 13.5))
            path.lineTo(6.5, 15)
            path.cubicTo(6.5, 19.5, 9.5, 21, 12.5, 21)
            path.cubicTo(16, 21, 19, 19, 19, 15)
            path.lineTo(19, 11)
            p.drawPath(path)
            L(6.5, 13.5, 4.2, 10.5)
        elif name == "t_cloud":
            p.drawPath(cloud_path(QRectF(3.5, 6.5, 17, 11), 4.4))
        elif name == "crop":
            path = QPainterPath(QPointF(7, 3))
            path.lineTo(7, 17)
            path.lineTo(21, 17)
            p.drawPath(path)
            path = QPainterPath(QPointF(3, 7))
            path.lineTo(17, 7)
            path.lineTo(17, 21)
            p.drawPath(path)
        p.end()
        return pm

    ic = QIcon()
    dark = "#2b2b2b"
    ic.addPixmap(render(dark, ACCENT.get(name, dark), name), QIcon.Normal)
    ic.addPixmap(render("#b8b8b8", "#b8b8b8", name), QIcon.Disabled)
    return ic


MODE_ICON = {"rect": "m_rect", "freeform": "m_free", "full": "m_full"}


# -------------------------------------------------------------- recording
VIDEO_DIR = Path.home() / "Videos" / "SNP Editor"


def exclude_from_capture(w):
    """Hide a window from screen capture (Windows 10 2004+), so the record bar never shows in videos."""
    try:
        import ctypes
        ctypes.windll.user32.SetWindowDisplayAffinity(int(w.winId()), 0x11)
    except Exception:
        pass


class FfmpegWriter:
    """Pipes raw BGRA frames (QImage Format_RGB32 memory layout) into ffmpeg -> H.264 MP4."""

    def __init__(self, path, size, fps):
        w, h = size
        cmd = [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error",
               "-f", "rawvideo", "-pix_fmt", "bgra", "-s", f"{w}x{h}", "-r", str(fps), "-i", "-",
               "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
               "-pix_fmt", "yuv420p", "-movflags", "+faststart", path]
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, creationflags=0x08000000)

    def isOpened(self):
        return self.p.poll() is None

    def write(self, data):
        try:
            self.p.stdin.write(data)
        except (BrokenPipeError, OSError):
            pass

    def release(self):
        try:
            self.p.stdin.close()
            self.p.wait(timeout=30)
        except Exception:
            self.p.kill()


class Recorder(QObject):
    tick = Signal(float)
    failed = Signal(str)

    def __init__(self, region, path, fps=15):
        super().__init__()
        self.path, self.fps = path, fps
        self.screen = QGuiApplication.screenAt(region.center()) or QGuiApplication.primaryScreen()
        sg = self.screen.geometry()
        self.local = region.intersected(sg).translated(-sg.topLeft())
        self.writer, self.size, self.frames = None, None, 0
        self.t0, self.paused, self.pause_t = 0.0, 0.0, None
        self.timer = QTimer(self)
        self.timer.setInterval(int(1000 / fps))
        self.timer.timeout.connect(self._grab)

    def start(self):
        self.t0 = time.perf_counter()
        self.timer.start()
        self._grab()

    def elapsed(self):
        now = self.pause_t if self.pause_t is not None else time.perf_counter()
        return now - self.t0 - self.paused

    def pause(self):
        self.timer.stop()
        self.pause_t = time.perf_counter()

    def resume(self):
        if self.pause_t is not None:
            self.paused += time.perf_counter() - self.pause_t
            self.pause_t = None
        self.timer.start()

    def _grab(self):
        r = self.local
        pm = self.screen.grabWindow(0, r.x(), r.y(), r.width(), r.height())
        if pm.isNull():
            return
        img = pm.toImage()
        w, h = img.width(), img.height()
        if self.writer is None:
            s = min(1.0, 1920 / w, 1080 / h)
            self.size = (max(2, int(w * s) // 2 * 2), max(2, int(h * s) // 2 * 2))  # H.264 needs even sizes
            try:
                self.writer = FfmpegWriter(self.path, self.size, self.fps)
            except Exception:
                self.writer = None
            if self.writer is None or not self.writer.isOpened():
                self.writer = None
                self.timer.stop()
                self.failed.emit("Could not start the video encoder.")
                return
        if (w, h) != self.size:
            img = img.scaled(self.size[0], self.size[1], Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        # Format_RGB32 is stored as B G R X bytes, 4 bytes per pixel, so each row is exactly w * 4 bytes
        img = img.convertToFormat(QImage.Format_RGB32)
        frame = img.constBits().tobytes()
        t = self.elapsed()
        n = min(int(t * self.fps) + 1 - self.frames, self.fps * 2)  # keep real-time speed
        for _ in range(max(n, 0)):
            self.writer.write(frame)
            self.frames += 1
        self.tick.emit(t)

    def stop(self):
        self.timer.stop()
        if self.writer is not None:
            self.writer.release()
        return self.path, self.frames / self.fps


class RegionFrame(QWidget):
    """Red border drawn just outside the recorded area."""

    def __init__(self, rect):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                         | Qt.WindowTransparentForInput)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setGeometry(rect.adjusted(-3, -3, 3, 3))

    def paintEvent(self, _):
        p = QPainter(self)
        p.setPen(QPen(QColor("#e81123"), 3))
        p.drawRect(QRectF(1.5, 1.5, self.width() - 3, self.height() - 3))


class RecorderBar(QWidget):
    started = Signal()
    stop_req = Signal()
    pause_req = Signal(bool)
    cancel_req = Signal()

    def __init__(self):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setObjectName("bar")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet(
            "QWidget#bar { background: #ffffff; border: 1px solid #9a9a9a; border-radius: 8px; }"
            "QLabel { font-size: 15px; font-weight: 600; color: #222; background: transparent; }")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 6, 10, 6)
        lay.setSpacing(6)
        self.btn_start = self._tb("rec", "Start", self._countdown)
        self.btn_pause = self._tb("pause", "", lambda: None)
        self.btn_pause.setCheckable(True)
        self.btn_pause.setToolTip("Pause / resume")
        self.btn_pause.toggled.connect(self.pause_req)
        self.btn_stop = self._tb("stop", "Stop", self.stop_req.emit)
        self.lbl = QLabel("Ready")
        self.lbl.setMinimumWidth(70)
        self.lbl.setAlignment(Qt.AlignCenter)
        self.btn_cancel = self._tb("close", "", self.cancel_req.emit)
        self.btn_cancel.setToolTip("Cancel (Esc)")
        for w in (self.btn_start, self.btn_pause, self.btn_stop, self.lbl, self.btn_cancel):
            lay.addWidget(w)
        self.btn_pause.hide()
        self.btn_stop.hide()
        self.count = 0
        self._cd = QTimer(self)
        self._cd.timeout.connect(self._cd_tick)

    def _tb(self, icon, text, fn):
        b = QToolButton()
        b.setIcon(make_icon(icon))
        b.setIconSize(QSize(22, 22))
        b.setMinimumHeight(38)
        if text:
            b.setText(text)
            b.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        else:
            b.setFixedSize(40, 38)
        b.clicked.connect(lambda _=False: fn())
        return b

    def _countdown(self):
        self.btn_start.hide()
        self.count = 3
        self.lbl.setText("Starting in 3")
        self._cd.start(1000)
        self.adjustSize()

    def _cd_tick(self):
        self.count -= 1
        if self.count <= 0:
            self._cd.stop()
            self.btn_pause.show()
            self.btn_stop.show()
            self.lbl.setText("0:00")
            self.adjustSize()
            self.started.emit()
        else:
            self.lbl.setText(f"Starting in {self.count}")

    def set_time(self, t):
        m, s = divmod(int(t), 60)
        self.lbl.setText(f"{m}:{s:02d}")

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.cancel_req.emit()


APP_CREDIT = "Developed by Min Hein"


def logo_pixmap(size):
    """The app logo: a white M inside snip corners on an orange square, drawn fresh at every size."""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.scale(size / 256, size / 256)
    small = size <= 24  # tray / title bar: fewer, thicker strokes
    g = QLinearGradient(0, 0, 256, 256)
    g.setColorAt(0, QColor("#ff9a2e"))
    g.setColorAt(1, QColor("#e35205"))
    p.setPen(Qt.NoPen)
    p.setBrush(g)
    p.drawRoundedRect(QRectF(8, 8, 240, 240), 54, 54)
    p.setBrush(Qt.NoBrush)
    if not small:
        p.setPen(QPen(QColor("#ffe6cc"), 13, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        a, b, n = 50, 206, 34
        for x, dx in ((a, n), (b, -n)):
            for y, dy in ((a, n), (b, -n)):
                p.drawPolyline([QPointF(x + dx, y), QPointF(x, y), QPointF(x, y + dy)])
    x, y = (62, 70) if small else (86, 92)
    p.setPen(QPen(QColor("white"), 34 if small else 22, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.drawPolyline([QPointF(x, 256 - y), QPointF(x, y), QPointF(128, 146 if small else 138),
                    QPointF(256 - x, y), QPointF(256 - x, 256 - y)])
    p.end()
    return pm


def app_icon():
    """Window / taskbar / tray icon."""
    ic = QIcon()
    for s in (16, 20, 24, 32, 40, 48, 64, 128, 256):
        ic.addPixmap(logo_pixmap(s))
    return ic


SNIP_VK = 0x13  # VK_PAUSE, the Pause/Break key: snip; with Shift: copy text


class HotkeyFilter(QAbstractNativeEventFilter):
    """Receives WM_HOTKEY messages (global shortcuts such as Pause/Break)."""

    def __init__(self, on_hotkey):
        super().__init__()
        self.on_hotkey = on_hotkey

    def nativeEventFilter(self, event_type, message):
        try:
            try:
                et = bytes(event_type)
            except Exception:
                et = str(event_type).encode()
            if et == b"windows_generic_MSG":
                import ctypes.wintypes as wt
                msg = wt.MSG.from_address(int(message))
                if msg.message == 0x0312:  # WM_HOTKEY
                    self.on_hotkey(int(msg.wParam))
                    return True, 0
        except Exception:
            pass
        return False, 0


# --------------------------------------------- Windows-style "copied" check animation
def check_icon(progress, alpha):
    """A check mark that is drawn stroke by stroke (progress 0..1) and can fade (alpha 1..0)."""
    S = 96
    pm = QPixmap(S, S)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.scale(S / 24, S / 24)
    col = QColor("#2b2b2b")
    col.setAlphaF(max(0.0, min(1.0, alpha)))
    p.setPen(QPen(col, 1.9, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    pts = [QPointF(6.5, 12.8), QPointF(10.6, 16.9), QPointF(18.0, 8.0)]
    segs = [math.hypot(b.x() - a.x(), b.y() - a.y()) for a, b in zip(pts, pts[1:])]
    remain = progress * sum(segs)
    path = QPainterPath(pts[0])
    for (a, b), length in zip(zip(pts, pts[1:]), segs):
        if remain <= 0:
            break
        f = min(1.0, remain / length)
        path.lineTo(QPointF(a.x() + (b.x() - a.x()) * f, a.y() + (b.y() - a.y()) * f))
        remain -= length
    p.drawPath(path)
    p.end()
    return QIcon(pm)


def animate_check(btn, text=None):
    """Like the Snipping Tool: the Copy icon turns into a check mark that draws itself, stays a moment,
    fades out, and the Copy icon comes back (about one second)."""
    anim = getattr(btn, "_check_anim", None)
    if anim is not None and anim.state() == QAbstractAnimation.Running:
        anim.setCurrentTime(0)  # clicked again: just replay
        return
    base = (btn.icon(), btn.text())
    anim = QVariantAnimation(btn)
    anim.setDuration(1000)
    anim.setStartValue(0.0)
    anim.setEndValue(1000.0)

    def tick(v):
        ms = float(v)
        prog = min(1.0, ms / 250.0)
        prog = 1 - (1 - prog) ** 3  # ease-out draw-on
        alpha = 1.0 if ms < 700 else max(0.0, 1.0 - (ms - 700) / 250.0)
        btn.setIcon(check_icon(prog, alpha))

    def done():
        btn.setIcon(base[0])
        btn.setText(base[1])

    anim.valueChanged.connect(tick)
    anim.finished.connect(done)
    if text is not None:
        btn.setText(text)
    btn._check_anim = anim
    anim.start()


# ------------------------------------------------------- text extractor (OCR)
def ocr_prepare(pm):
    """QPixmap -> (BGRA bytes, w, h, scale) sized for the Windows OCR engine (max 2600 px)."""
    w0, h0 = pm.width(), pm.height()
    m = max(w0, h0)
    scale = 1.0
    if m < 1200:  # small snips read better when enlarged
        scale = min(2.0, 2600 / m)
    elif m > 2600:
        scale = 2600 / m
    w, h = max(1, int(w0 * scale)), max(1, int(h0 * scale))
    img = QImage(w, h, QImage.Format_ARGB32)
    img.fill(Qt.white)  # transparent areas (freeform snips) become white
    p = QPainter(img)
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    p.drawPixmap(QRectF(0, 0, w, h), pm, QRectF(pm.rect()))
    p.end()
    return bytes(img.constBits()), w, h, scale


class OcrWorker(QThread):
    """Runs Windows' built-in OCR (offline) off the UI thread."""
    result = Signal(object)

    def __init__(self, data, w, h, scale):
        super().__init__()
        self.data, self.w, self.h, self.scale = data, w, h, scale

    def run(self):
        try:
            import asyncio
            res = asyncio.run(self._recognize())
            res["scale"] = self.scale
            self.result.emit(res)
        except Exception as ex:  # show the reason instead of crashing
            self.result.emit({"error": str(ex) or ex.__class__.__name__})

    async def _recognize(self):
        from winsdk.windows.media.ocr import OcrEngine
        from winsdk.windows.graphics.imaging import SoftwareBitmap, BitmapPixelFormat
        from winsdk.windows.storage.streams import DataWriter
        engine = OcrEngine.try_create_from_user_profile_languages()
        if engine is None:
            raise RuntimeError("Windows has no OCR language installed "
                               "(Settings > Time & language > Language & region).")
        writer = DataWriter()
        writer.write_bytes(self.data)
        bmp = SoftwareBitmap.create_copy_from_buffer(writer.detach_buffer(), BitmapPixelFormat.BGRA8,
                                                     self.w, self.h)
        res = await engine.recognize_async(bmp)
        lines = []
        for ln in res.lines:
            words = [(wd.text, wd.bounding_rect.x, wd.bounding_rect.y, wd.bounding_rect.width,
                      wd.bounding_rect.height) for wd in ln.words]
            lines.append((ln.text, words))
        return {"text": "\n".join(t for t, _ in lines), "lines": lines}


# ------------------------------------------------------------ AI text scan (Claude API)
AI_MODEL = "claude-sonnet-5-5"  # change here if you prefer a cheaper / different model
AI_PROMPT = ("Transcribe all text visible in this image exactly as written, in natural reading order. "
             "Keep the line breaks. For tables, put each row on one line with the columns separated by a tab. "
             "Do not translate, do not explain, do not add any commentary. "
             "If there is no text, reply exactly: [no text]")


def ai_prepare(pm):
    """QPixmap -> (base64 text, mime type) small enough for the API."""
    if max(pm.width(), pm.height()) > 1800:
        pm = pm.scaled(1800, 1800, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    data, mime = b"", "image/png"
    for fmt, mime, quality in (("PNG", "image/png", -1), ("JPEG", "image/jpeg", 88)):
        buf = QBuffer()
        buf.open(QIODevice.WriteOnly)
        pm.save(buf, fmt, quality)
        data = bytes(buf.data())
        if len(data) < 4_500_000:
            break
    return base64.b64encode(data).decode("ascii"), mime


class AiWorker(QThread):
    """Sends the picture to Claude and returns the transcribed text (needs internet + an API key)."""
    result = Signal(object)

    def __init__(self, b64, mime, key):
        super().__init__()
        self.b64, self.mime, self.key = b64, mime, key

    def run(self):
        try:
            body = json.dumps({
                "model": AI_MODEL, "max_tokens": 4096,
                "messages": [{"role": "user", "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": self.mime, "data": self.b64}},
                    {"type": "text", "text": AI_PROMPT}]}]}).encode("utf-8")
            req = urllib.request.Request(
                "https://api.anthropic.com/v1/messages", data=body, method="POST",
                headers={"x-api-key": self.key, "anthropic-version": "2023-06-01",
                         "content-type": "application/json"})
            with urllib.request.urlopen(req, timeout=120) as r:
                data = json.loads(r.read().decode("utf-8"))
            text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text").strip()
            self.result.emit({"text": "" if text == "[no text]" else text})
        except urllib.error.HTTPError as ex:
            try:
                msg = json.loads(ex.read().decode("utf-8"))["error"]["message"]
            except Exception:
                msg = f"HTTP error {ex.code}"
            self.result.emit({"error": msg})
        except Exception as ex:
            self.result.emit({"error": str(ex) or ex.__class__.__name__})


class TextResultDialog(QDialog):
    """Shows the snip with the detected words outlined, and the text with a 'Copy all text' button."""

    def __init__(self, pm):
        super().__init__(None)
        self.pm = pm
        self.setWindowTitle("Text extractor")
        self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        self.resize(860, 500)
        lay = QVBoxLayout(self)
        self.status = QLabel("Reading text...")
        self.status.setStyleSheet("font-size: 15px; font-weight: 600; color: #0f4c81;")
        lay.addWidget(self.status)
        body = QHBoxLayout()
        self.preview = QLabel()
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setMinimumSize(340, 300)
        self.preview.setStyleSheet("background: #f6f6f6; border: 1px solid #ddd;")
        self.edit = QPlainTextEdit()
        self.edit.setStyleSheet("font-size: 15px;")
        body.addWidget(self.preview, 1)
        body.addWidget(self.edit, 1)
        lay.addLayout(body, 1)
        row = QHBoxLayout()
        row.addStretch()
        self.ai_handler = None
        self.btn_ai = QPushButton("AI scan")
        self.btn_ai.setMinimumHeight(38)
        self.btn_ai.setToolTip("Re-read this snip with AI (needs internet and an Anthropic API key)")
        self.btn_ai.clicked.connect(lambda: self.ai_handler and self.ai_handler(self))
        self.btn_copy = QPushButton("Copy all text")
        self.btn_copy.setMinimumHeight(38)
        self.btn_copy.setIconSize(QSize(20, 20))
        self.btn_copy.setMinimumWidth(140)
        self.btn_copy.setEnabled(False)
        self.btn_copy.clicked.connect(self.copy_all)
        close = QPushButton("Close")
        close.setMinimumHeight(38)
        close.clicked.connect(self.close)
        row.addWidget(self.btn_ai)
        row.addWidget(self.btn_copy)
        row.addWidget(close)
        lay.addLayout(row)
        self._show_preview()

    def _show_preview(self, lines=None, scale=1.0):
        img = self.pm.scaled(QSize(400, 340), Qt.KeepAspectRatio, Qt.SmoothTransformation)
        if lines:
            k = img.width() / self.pm.width() / scale
            p = QPainter(img)
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(QPen(QColor("#2a76c6"), 1.5))
            p.setBrush(QColor(42, 118, 198, 70))
            for _t, words in lines:
                for _w, x, y, w, h in words:
                    p.drawRect(QRectF(x * k, y * k, w * k, h * k))
            p.end()
        self.preview.setPixmap(img)

    def set_result(self, res):
        if "error" in res:
            self.status.setText("Could not read the text: " + res["error"])
            self.status.setStyleSheet("font-size: 14px; font-weight: 600; color: #b00020;")
            return
        self._show_preview(res["lines"], res["scale"])
        text = res["text"].strip()
        if not text:
            self.status.setText("No text found in this snip.")
            return
        self.edit.setPlainText(text)
        self.btn_copy.setEnabled(True)
        self.status.setText(f"Found {len(text.split())} words  -  click 'Copy all text', then paste anywhere")

    def begin_ai(self):
        self.status.setText("AI is reading the picture...")
        self.status.setStyleSheet("font-size: 15px; font-weight: 600; color: #0f4c81;")
        self.btn_ai.setEnabled(False)

    def set_ai_result(self, res):
        self.btn_ai.setEnabled(True)
        if "error" in res:
            self.status.setText("AI scan failed: " + res["error"])
            self.status.setStyleSheet("font-size: 14px; font-weight: 600; color: #b00020;")
            return
        text = res["text"].strip()
        if not text:
            self.status.setText("AI found no text in this picture.")
            return
        self.edit.setPlainText(text)
        self.btn_copy.setEnabled(True)
        self.status.setText(f"AI scan done ({len(text.split())} words)  -  check it, then 'Copy all text'")

    def copy_all(self):
        QGuiApplication.clipboard().setText(self.edit.toPlainText())
        animate_check(self.btn_copy)


class TextExtractOverlay(QWidget):
    """Like the Snipping Tool's Text extractor: drag over text on the dimmed screen, the words are
    outlined in place, and 'Copy all text' (or Ctrl+C) copies them. Drag over words to copy only those."""
    ocr_request = Signal(object)  # cropped QPixmap, to be read by the window's OCR worker
    ai_request = Signal(object)   # cropped QPixmap, to be read by AI instead
    closed = Signal()

    def __init__(self, shot, vgeo):
        super().__init__()
        self.shot = shot
        self.phase = "select"  # select -> reading -> result
        self.start = self.end = None
        self.region = QRectF()
        self.words = []  # {"t": text, "r": QRectF (widget coords), "line": int, "sel": bool}
        self.band = self.band_start = None
        self.crop, self._closing = None, False
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setCursor(Qt.CrossCursor)
        self.setGeometry(vgeo)
        self._vgeo = vgeo
        self._build_bar()
        self.show()
        self.activateWindow()
        self.setFocus()

    # ---- top bar:  <  |  Copy all text  |  X
    def _build_bar(self):
        self.bar = QFrame(self)
        self.bar.setCursor(Qt.ArrowCursor)
        self.bar.setStyleSheet(
            "QFrame { background: white; border: 1px solid #c8c8c8; border-radius: 9px; }"
            "QPushButton, QToolButton { border: none; border-radius: 6px; padding: 7px 14px; font-size: 14px;"
            " color: #222; background: transparent; }"
            "QPushButton:hover, QToolButton:hover { background: #e9e9e9; }"
            "QPushButton:disabled { color: #8a8a8a; }")
        lay = QHBoxLayout(self.bar)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(2)
        self.btn_back = QToolButton()
        self.btn_back.setText("<")
        self.btn_back.setToolTip("Select another area")
        self.btn_back.clicked.connect(self.restart)
        self.btn_copy = QPushButton()
        self.btn_copy.setIconSize(QSize(20, 20))
        self.btn_copy.clicked.connect(self.copy_and_close)
        self.btn_ai = QPushButton("AI scan")
        self.btn_ai.setToolTip("Read this area with AI (needs internet and an Anthropic API key)")
        self.btn_ai.clicked.connect(self.ai_and_close)
        self.btn_close = QToolButton()
        self.btn_close.setText("X")
        self.btn_close.setToolTip("Close (Esc)")
        self.btn_close.clicked.connect(self.close_overlay)
        for b in (self.btn_back, self.btn_copy, self.btn_ai, self.btn_close):
            b.setFocusPolicy(Qt.NoFocus)
            lay.addWidget(b)
        self.btn_back.hide()
        self.btn_ai.hide()
        self._set_bar("Drag over the text you want to copy", False)

    def _set_bar(self, text, enabled):
        self.btn_copy.setText(text)
        self.btn_copy.setEnabled(enabled)
        self.btn_back.setVisible(self.phase != "select")
        self.btn_ai.setVisible(self.phase != "select")
        self.bar.adjustSize()
        scr = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        g = scr.geometry()
        self.bar.move(g.center().x() - self._vgeo.x() - self.bar.width() // 2, g.top() - self._vgeo.y() + 16)

    # ---- state
    def restart(self):
        self.phase = "select"
        self.words, self.region, self.start, self.end, self.band = [], QRectF(), None, None, None
        self._closing = False
        self._set_bar("Drag over the text you want to copy", False)
        self.update()

    def set_result(self, res):
        if not self.isVisible() or self.phase != "reading":
            return
        self.phase = "result"
        if "error" in res:
            self._set_bar("Could not read text: " + res["error"][:80], False)
            return
        ratio = self.shot.width() / self.width()
        sc, r = res["scale"], self.region
        self.words = []
        for li, (_t, words) in enumerate(res["lines"]):
            for wt, x, y, w, h in words:
                self.words.append({"t": wt, "line": li, "sel": False,
                                   "r": QRectF(r.x() + x / sc / ratio, r.y() + y / sc / ratio,
                                               w / sc / ratio, h / sc / ratio)})
        if self.words:
            self._update_copy_label()
        else:
            self._set_bar("No text found", False)
        self.update()

    def _update_copy_label(self):
        any_sel = any(w["sel"] for w in self.words)
        self._set_bar("Copy selected text" if any_sel else "Copy all text", True)

    def _text(self):
        chosen = [w for w in self.words if w["sel"]] or self.words
        lines = {}
        for w in chosen:
            lines.setdefault(w["line"], []).append(w["t"])
        return "\n".join(" ".join(ws) for _, ws in sorted(lines.items()))

    def copy_and_close(self):
        text = self._text()
        if not text or self._closing:
            return
        QGuiApplication.clipboard().setText(text)
        self._closing = True
        animate_check(self.btn_copy, text="Copied")  # the check mark draws itself, like the Snipping Tool
        QTimer.singleShot(800, self.close_overlay)

    def ai_and_close(self):
        if self.crop is not None and not self._closing:
            self._closing = True
            pm = self.crop
            self.close_overlay()  # close first so the key / result windows are not hidden behind it
            QTimer.singleShot(0, lambda: self.ai_request.emit(pm))

    def close_overlay(self):
        self.close()
        self.closed.emit()

    # ---- painting
    def paintEvent(self, _):
        p = QPainter(self)
        p.drawPixmap(self.rect(), self.shot)
        dim = QColor(0, 0, 0, 125)
        r = self.region
        if self.phase == "select" and self.start is not None and self.end is not None:
            r = QRectF(self.start, self.end).normalized()
        if r.isValid() and not r.isEmpty():
            full, hole = QPainterPath(), QPainterPath()
            full.addRect(QRectF(self.rect()))
            hole.addRect(r)
            p.fillPath(full.subtracted(hole), dim)
            p.setPen(QPen(QColor("white"), 3))  # white corner marks around the area
            n = min(22.0, r.width() / 3, r.height() / 3)
            for cx, cy, sx, sy in ((r.left(), r.top(), 1, 1), (r.right(), r.top(), -1, 1),
                                   (r.left(), r.bottom(), 1, -1), (r.right(), r.bottom(), -1, -1)):
                p.drawLine(QPointF(cx, cy), QPointF(cx + sx * n, cy))
                p.drawLine(QPointF(cx, cy), QPointF(cx, cy + sy * n))
        else:
            p.fillRect(self.rect(), dim)
        p.setRenderHint(QPainter.Antialiasing)
        for w in self.words:
            if w["sel"]:
                p.setPen(QPen(QColor(0, 120, 215), 1))
                p.setBrush(QColor(0, 120, 215, 120))
            else:
                p.setPen(QPen(QColor(255, 255, 255, 210), 1))
                p.setBrush(QColor(255, 255, 255, 80))
            p.drawRoundedRect(w["r"], 2, 2)
        if self.band is not None:
            p.setPen(QPen(QColor(0, 120, 215), 1, Qt.DashLine))
            p.setBrush(QColor(0, 120, 215, 40))
            p.drawRect(self.band)

    # ---- mouse / keys
    def mousePressEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        pt = e.position()
        if self.phase == "result" and self.words and self.region.contains(pt):
            self.band_start, self.band = pt, QRectF(pt, pt)  # drag over words to pick some of them
            return
        self.restart()
        self.phase = "select"
        self.start = self.end = pt
        self.update()

    def mouseMoveEvent(self, e):
        pt = e.position()
        if self.band is not None:
            self.band = QRectF(self.band_start, pt).normalized()
            for w in self.words:
                w["sel"] = self.band.intersects(w["r"])
            self.update()
        elif self.phase == "select" and self.start is not None:
            self.end = pt
            self.update()

    def mouseReleaseEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        if self.band is not None:
            if self.band.width() < 4 and self.band.height() < 4:  # a plain click clears the selection
                for w in self.words:
                    w["sel"] = False
            self.band = None
            self._update_copy_label()
            self.update()
            return
        if self.phase == "select" and self.start is not None:
            r = QRectF(self.start, e.position()).normalized()
            self.start = self.end = None
            if r.width() < 12 or r.height() < 12:  # too small: try again
                self.update()
                return
            self.region, self.phase = r, "reading"
            self._set_bar("Reading text...", False)
            k = self.shot.width() / self.width()
            self.crop = self.shot.copy(QRect(int(r.x() * k), int(r.y() * k),
                                             int(r.width() * k), int(r.height() * k)))
            self.ocr_request.emit(self.crop)
            self.update()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.close_overlay()
        elif e.key() == Qt.Key_C and (e.modifiers() & Qt.ControlModifier) and self.phase == "result":
            self.copy_and_close()


PALETTE = ["#e81123", "#ff8c00", "#ffb900", "#107c10", "#00b7c3", "#0078d4",
           "#744da9", "#e3008c", "#000000", "#ffffff", "#767676", "#8e562e"]


def make_color_menu(parent, on_pick, allow_none=False, none_text="No fill"):
    """Pop-up palette like Windows: swatches + (No fill) + More colors."""
    menu = QMenu(parent)
    if allow_none:
        act = menu.addAction(none_text)
        act.triggered.connect(lambda _=False: on_pick(None))
    w = QWidget()
    g = QGridLayout(w)
    g.setContentsMargins(8, 6, 8, 6)
    g.setSpacing(6)
    for i, c in enumerate(PALETTE):
        b = QToolButton()
        b.setFixedSize(28, 28)
        b.setStyleSheet(
            f"QToolButton {{ background: {c}; border: 1px solid #999; border-radius: 14px; padding: 0; }}"
            "QToolButton:hover { border: 2px solid #2a76c6; }")
        b.clicked.connect(lambda _=False, c=c: (on_pick(QColor(c)), menu.close()))
        g.addWidget(b, i // 6, i % 6)
    wa = QWidgetAction(menu)
    wa.setDefaultWidget(w)
    menu.addAction(wa)

    def custom():
        col = QColorDialog.getColor(QColor("#e81123"), parent, "Choose a color")
        if col.isValid():
            on_pick(col)

    menu.addAction("More colors…").triggered.connect(lambda _=False: custom())
    return menu


# ------------------------------------------------------------ main window
class SnipWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("SNP Editor   -   Pause/Break = snip   |   Shift+Pause = copy text")
        self.resize(1000, 640)
        self.mode, self.delay = "rect", 0
        self.capture, self.view = "photo", "none"
        self.overlay = self.rec = self.bar = self.frame = None
        self.adding = False
        self.text_pending, self._was_visible, self._text_dialog, self._workers = False, True, None, []
        self._quitting = self._tray_hint = False
        self.video_path = ""

        root = QWidget(objectName="root")
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.header = QWidget(objectName="header")  # pink band behind both tool rows
        self.header.setAttribute(Qt.WA_StyledBackground, True)
        hv = QVBoxLayout(self.header)
        hv.setContentsMargins(8, 6, 8, 6)
        outer.addWidget(self.header)
        body = QWidget()
        v = QVBoxLayout(body)
        v.setContentsMargins(8, 6, 8, 0)
        outer.addWidget(body, 1)

        # ---- row 1: New / mode / delay ... undo redo save copy
        r1 = QHBoxLayout()
        r1.setSpacing(4)
        self.btn_new = self._btn("new", self.new_snip, "Ctrl+N", "New", "New snip")
        r1.addWidget(self.btn_new)
        self.btn_add = self._btn("add_img", self.add_snip, "Ctrl+Shift+N", "Add",
                                 "Add another snip next to this image")
        r1.addWidget(self.btn_add)
        self.btn_ocr = self._btn("ocr", self.text_snip, "Ctrl+Shift+T", "Text",
                                 "Text extractor: snip an area and copy its text  (Shift+Pause)")
        r1.addWidget(self.btn_ocr)

        self.cap_group = QButtonGroup(self)
        self.cap_group.setExclusive(True)
        for kind, icon, tip in (("photo", "cam", "Screenshot"), ("video", "video", "Screen recording")):
            cb = QToolButton()
            cb.setIcon(make_icon(icon))
            cb.setIconSize(QSize(24, 24))
            cb.setFixedSize(46, 42)
            cb.setCheckable(True)
            cb.setToolTip(tip)
            cb.clicked.connect(lambda _=False, k=kind: self._set_capture(k))
            self.cap_group.addButton(cb)
            r1.addWidget(cb)
            if kind == "photo":
                cb.setChecked(True)

        self.btn_mode = QToolButton()
        self.btn_mode.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.btn_mode.setPopupMode(QToolButton.InstantPopup)
        self.btn_mode.setToolTip("Snipping mode")
        m = QMenu(self)
        for label, key in (("Rectangle", "rect"), ("Freeform", "freeform"), ("Full screen", "full")):
            act = m.addAction(label)
            act.setIcon(make_icon(MODE_ICON[key]))
            act.triggered.connect(lambda _=False, k=key, l=label: self._set_mode(k, l))
        self.btn_mode.setMenu(m)
        r1.addWidget(self.btn_mode)

        self.btn_delay = QToolButton()
        self.btn_delay.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.btn_delay.setPopupMode(QToolButton.InstantPopup)
        self.btn_delay.setToolTip("Delay")
        self.btn_delay.setIcon(make_icon("clock"))
        dm = QMenu(self)
        for s in (0, 3, 5, 10):
            act = dm.addAction("No delay" if s == 0 else f"{s} seconds")
            act.triggered.connect(lambda _=False, s=s: self._set_delay(s))
        self.btn_delay.setMenu(dm)
        r1.addWidget(self.btn_delay)
        self.key_hint = QLabel("Pause/Break = snip      Shift+Pause = copy text")
        self.key_hint.setStyleSheet("color:#0f4c81; background:#e8f1fb; border-radius:5px; padding:4px 10px;"
                                    " font-size:13px; font-weight:600;")
        self.key_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        r1.addSpacing(10)
        r1.addWidget(self.key_hint, 1)
        r1.addStretch()

        self.btn_undo = self._btn("undo", lambda: self.canvas.undo(), "Ctrl+Z", tip="Undo")
        self.btn_redo = self._btn("redo", lambda: self.canvas.redo(), "Ctrl+Y", tip="Redo")
        self.btn_save = self._btn("save", self.save, "Ctrl+S", tip="Save")
        self.btn_copy = self._btn("copy", self.copy, "Ctrl+C", tip="Copy")
        self.btn_more = QToolButton()
        self.btn_more.setIcon(make_icon("more"))
        self.btn_more.setIconSize(QSize(24, 24))
        self.btn_more.setToolTip("See more")
        self.btn_more.setPopupMode(QToolButton.InstantPopup)
        self.btn_more.setStyleSheet("QToolButton::menu-indicator { image: none; }")
        mm = QMenu(self)
        mm.addAction("Extract text from this image", self.extract_text_from_image)
        mm.addAction("AI scan this image", self.ai_scan_image)
        mm.addAction("AI scan: set API key...", lambda: self._ai_key(force_ask=True))
        mm.addAction("About", self._about)
        mm.addAction("Exit", self.quit_app)
        self.btn_more.setMenu(mm)
        for b in (self.btn_undo, self.btn_redo, self.btn_save, self.btn_copy, self.btn_more):
            r1.addWidget(b)
        hv.addLayout(r1)

        # ---- row 2: drawing tools
        r2 = QHBoxLayout()
        r2.setSpacing(4)
        r2.addStretch()
        self.canvas = Canvas()
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        tools = [("pen", "pen", "Ballpoint pen"), ("highlighter", "highlighter", "Highlighter"),
                 ("eraser", "eraser", "Eraser"), ("t_rect", "rect", "Rectangle"),
                 ("t_ellipse", "ellipse", "Ellipse"), ("t_line", "line", "Line  (hold Shift = straight)"),
                 ("t_arrow", "arrow", "Arrow  (hold Shift = straight)"), ("callout", "callout", "Callout  (click the arrow point first, then click where the box goes)"),
                 ("t_cloud", "cloud", "Cloud"), ("text", "text", "Text"), ("crop", "crop", "Crop"),
                 ("hand", "pan", "Pan - or hold the mouse wheel button and drag")]
        for icon, key, tip in tools:
            b = QToolButton()
            b.setIcon(make_icon(icon))
            b.setIconSize(QSize(26, 26))
            b.setFixedSize(46, 42)
            b.setToolTip(tip)
            b.setCheckable(True)
            b.clicked.connect(lambda _=False, k=key: self.canvas.set_tool(k))
            self.group.addButton(b)
            r2.addWidget(b)
            if key == "pen":
                b.setChecked(True)
        sep = QFrame(objectName="sep")
        sep.setFixedSize(1, 28)
        r2.addWidget(sep)
        self.btn_fill = QToolButton()
        self.btn_fill.setText("Fill")
        self.btn_fill.setToolTip("Fill color (rectangle, ellipse, cloud, callout)")
        self.btn_fill.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.btn_fill.setPopupMode(QToolButton.InstantPopup)
        self.btn_fill.setIconSize(QSize(22, 22))
        self.btn_fill.setMinimumHeight(42)
        self.btn_fill.setMenu(make_color_menu(self, self._pick_fill, allow_none=True))
        self._paint_fill_btn()
        r2.addWidget(self.btn_fill)

        self.btn_color = QToolButton()
        self.btn_color.setText("Outline")
        self.btn_color.setToolTip("Outline / pen color")
        self.btn_color.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.btn_color.setPopupMode(QToolButton.InstantPopup)
        self.btn_color.setIconSize(QSize(22, 22))
        self.btn_color.setMinimumHeight(42)
        self.btn_color.setMenu(make_color_menu(self, self._pick_outline))
        self._paint_color_btn()
        r2.addWidget(self.btn_color)
        self.size_box = QComboBox()
        self.size_box.setMinimumHeight(34)
        for s in (2, 4, 6, 10, 16):
            self.size_box.addItem(f"{s} px", s)
        self.size_box.setCurrentIndex(1)
        self.size_box.currentIndexChanged.connect(lambda: self.canvas.set_width(self.size_box.currentData()))
        self.size_box.setToolTip("Line thickness")
        r2.addWidget(self.size_box)
        self.text_box = SizeList()
        self.text_box.setMinimumHeight(34)
        self.text_box.setFocusPolicy(Qt.NoFocus)  # so you can change the size while typing
        self.text_box.setToolTip("Text size (text boxes and callouts)")
        for s in TEXT_SIZES:
            self.text_box.addItem(f"Text {s}", s)
        self.text_box.setMaxVisibleItems(len(TEXT_SIZES))
        self._show_text_size(self.canvas.cur_text_size())
        self.text_box.activated.connect(lambda: self.canvas.set_text_size(self.text_box.currentData()))
        self.text_box.closed.connect(self.canvas.focus_editor)
        self.canvas.text_size_changed.connect(self._show_text_size)
        r2.addWidget(self.text_box)
        r2.addStretch()
        r2.setContentsMargins(0, 0, 0, 0)
        self.tools_bar = QWidget()
        self.tools_bar.setLayout(r2)
        hv.addWidget(self.tools_bar)

        self._set_mode("rect", "Rectangle")
        self._set_delay(0)

        # ---- canvas area
        self.scroll = QScrollArea()
        self.scroll.setAlignment(Qt.AlignCenter)
        self.scroll.setWidget(self.canvas)
        self.canvas.scroll = self.scroll
        self.scroll.viewport().installEventFilter(self)
        self.hint = QLabel("Press  New  (Ctrl+N)  or  Pause/Break  to take a snip")
        self.hint.setAlignment(Qt.AlignCenter)
        self.hint.setStyleSheet("color:#777; font-size:14px; background:white;")
        # Add mode bar: hint + border for the pictures
        self.float_hint = QWidget(objectName="composebar")
        self.float_hint.setAttribute(Qt.WA_StyledBackground, True)
        self.float_hint.setStyleSheet(
            "QWidget#composebar { background:#e8f1fb; } QLabel { color:#0f4c81; font-size:13px; }"
            "QToolButton, QPushButton { font-size:13px; padding:3px 8px; }")
        fh = QHBoxLayout(self.float_hint)
        fh.setContentsMargins(8, 3, 8, 3)
        hint_lbl = QLabel("Drag a picture to move it  -  drag the blue corner grips to resize  -  "
                          "Delete removes the selected one  -  click outside to apply")
        hint_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        fh.addWidget(hint_lbl, 1)
        fh.addSpacing(12)
        fh.addWidget(QLabel("Border:"))
        self.btn_border = QToolButton()
        self.btn_border.setToolTip("Border colour of the selected picture")
        self.btn_border.setPopupMode(QToolButton.InstantPopup)
        self.btn_border.setIconSize(QSize(20, 20))
        self.btn_border.setMenu(make_color_menu(self, self._pick_border, allow_none=True, none_text="No border"))
        fh.addWidget(self.btn_border)
        self.border_box = QComboBox()
        for s in (1, 2, 3, 4, 6, 8, 12):
            self.border_box.addItem(f"{s} px", s)
        self.border_box.setCurrentIndex(3)
        self.border_box.setToolTip("Border thickness")
        self.border_box.currentIndexChanged.connect(lambda: self.canvas.set_border_width(self.border_box.currentData()))
        fh.addWidget(self.border_box)
        btn_all = QPushButton("Apply to all pictures")
        btn_all.clicked.connect(lambda: self.canvas.border_all())
        fh.addWidget(btn_all)
        self._paint_border_btn()
        self.float_hint.hide()
        v.addWidget(self.float_hint)
        v.addWidget(self.hint, 1)
        v.addWidget(self.scroll, 1)
        self.vpanel = QWidget(objectName="vpanel")
        self.vpanel.setStyleSheet("QWidget#vpanel { background: white; }")
        vp = QVBoxLayout(self.vpanel)
        vp.addStretch()
        self.vinfo = QLabel()
        self.vinfo.setAlignment(Qt.AlignCenter)
        self.vinfo.setTextInteractionFlags(Qt.TextSelectableByMouse)
        vp.addWidget(self.vinfo)
        vb = QHBoxLayout()
        vb.addStretch()
        for text, fn in (("▶  Play", self.play_video), ("Show in folder", self.show_in_folder),
                         ("Save as…", self.save), ("Delete", self.delete_video)):
            pb = QPushButton(text)
            pb.setMinimumHeight(36)
            pb.setMinimumWidth(110)
            pb.clicked.connect(lambda _=False, f=fn: f())
            vb.addWidget(pb)
        vb.addStretch()
        vp.addLayout(vb)
        vp.addStretch()
        v.addWidget(self.vpanel, 1)
        self.vpanel.hide()
        self.scroll.hide()
        self.status_lbl = QLabel("")
        self.credit_lbl = QLabel(APP_CREDIT)
        self.credit_lbl.setStyleSheet("color:#cc4a00; font-weight:700; padding-left:6px;")
        self.statusBar().addWidget(self.credit_lbl)
        self.statusBar().addPermanentWidget(self.status_lbl)
        self.canvas.zoom_changed.connect(lambda _z: self._update_status())
        for keys, fn in (("Ctrl+0", lambda: self.canvas.set_zoom(1.0)),
                         ("Ctrl+=", lambda: self.canvas.step_zoom(1.25)),
                         ("Ctrl++", lambda: self.canvas.step_zoom(1.25)),
                         ("Ctrl+-", lambda: self.canvas.step_zoom(1 / 1.25)),
                         ("Ctrl+9", lambda: self.canvas.fit_zoom())):
            QShortcut(QKeySequence(keys), self, activated=fn)
        QShortcut(QKeySequence(Qt.Key_Escape), self, activated=self._escape)
        self.canvas.tool_changed.connect(self._on_tool_changed)
        self.canvas.changed.connect(self._refresh)
        self._refresh()
        self._init_tray()
        self._init_hotkeys()

    def _about(self):
        box = QMessageBox(self)
        box.setWindowTitle("About SNP Editor")
        pm = logo_pixmap(round(96 * self.devicePixelRatioF()))
        pm.setDevicePixelRatio(self.devicePixelRatioF())
        box.setIconPixmap(pm)
        box.setText(f"<h3>SNP Editor</h3><p><b style='color:#cc4a00'>{APP_CREDIT}</b></p><p>Built with PySide6</p>")
        box.exec()

    def showEvent(self, e):
        super().showEvent(e)
        self._tint_title_bar()

    def _tint_title_bar(self):
        """Pink title bar and window border like MetraLab Viewer (Windows 11 22000+; older Windows ignores it)."""
        if sys.platform != "win32" or getattr(self, "_tinted", False):
            return
        try:
            import ctypes
            from ctypes import wintypes
            hwnd = wintypes.HWND(int(self.winId()))
            dwm = ctypes.windll.dwmapi
            for attr, col in ((35, PINK_FRAME), (34, PINK_BORDER), (36, QColor("#333333"))):
                # DWMWA_CAPTION_COLOR = 35, DWMWA_BORDER_COLOR = 34, DWMWA_TEXT_COLOR = 36; COLORREF is 0x00BBGGRR
                ref = wintypes.DWORD(col.red() | (col.green() << 8) | (col.blue() << 16))
                dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(ref), ctypes.sizeof(ref))
            self._tinted = True
        except Exception:
            pass

    def _escape(self):
        if self.view == "image":
            self.canvas.escape()

    def _on_tool_changed(self, tool):
        if tool == "select":  # no drawing tool pressed any more
            self.group.setExclusive(False)
            for b in self.group.buttons():
                b.setChecked(False)
            self.group.setExclusive(True)

    def _btn(self, icon, fn, shortcut=None, text="", tip=""):
        b = QToolButton()
        b.setIcon(make_icon(icon))
        b.setIconSize(QSize(24, 24))
        b.setMinimumHeight(42)
        if text:
            b.setText(text)
            b.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        else:
            b.setFixedSize(46, 42)
        b.setToolTip(f"{tip or text}  ({shortcut})" if shortcut else (tip or text))
        b.clicked.connect(lambda _=False: fn())
        if shortcut:
            QShortcut(QKeySequence(shortcut), self, activated=fn)
        return b

    def _paint_color_btn(self):
        pm = QPixmap(44, 44)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(self.canvas.color, 7))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(7, 7, 30, 30)
        p.end()
        self.btn_color.setIcon(QIcon(pm))

    def _paint_fill_btn(self):
        pm = QPixmap(44, 44)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        if self.canvas.fill is None:
            p.setPen(QPen(QColor("#555"), 3))
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(5, 5, 34, 34)
            p.drawLine(11, 33, 33, 11)
        else:
            p.setPen(QPen(QColor("#888"), 2))
            p.setBrush(self.canvas.fill)
            p.drawEllipse(5, 5, 34, 34)
        p.end()
        self.btn_fill.setIcon(QIcon(pm))

    def _show_text_size(self, size):
        self.text_box.setCurrentIndex(self.text_box.findData(size))

    def _pick_outline(self, c):
        self.canvas.set_color(c)
        self._paint_color_btn()

    def _pick_border(self, c):
        self.canvas.set_border_color(c)
        self._paint_border_btn()

    def _paint_border_btn(self):
        pm = QPixmap(40, 40)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        c = self.canvas.border_color
        if c is None:  # no border: crossed-out square
            p.setPen(QPen(QColor("#555"), 3))
            p.drawRect(6, 6, 28, 28)
            p.drawLine(8, 32, 32, 8)
        else:
            p.setPen(QPen(c, 6))
            p.drawRect(7, 7, 26, 26)
        p.end()
        self.btn_border.setIcon(QIcon(pm))

    def _pick_fill(self, c):
        self.canvas.set_fill(c)
        self._paint_fill_btn()

    def _refresh(self):
        img = self.view == "image"
        self.scroll.setVisible(img)
        self.hint.setVisible(self.view == "none")
        self.vpanel.setVisible(self.view == "video")
        self.btn_undo.setEnabled(img and bool(self.canvas.undo_stack))
        self.btn_redo.setEnabled(img and bool(self.canvas.redo_stack))
        self.btn_save.setEnabled(self.view != "none")
        self.btn_copy.setEnabled(img or self.view == "video")
        self.btn_add.setEnabled(img)
        self.float_hint.setVisible(img and bool(self.canvas.layers))
        self._update_status()

    def _update_status(self):
        if self.view == "image":
            vr = self.canvas.view_rect
            self.status_lbl.setText(
                f"{int(vr.width())} x {int(vr.height())} px      Zoom {round(self.canvas.zoom * 100)}%      "
                "Ctrl + wheel = zoom   |   hold wheel button and drag = pan   |   Ctrl+0 = 100%   |   Ctrl+9 = fit")
        else:
            self.status_lbl.setText("")

    def eventFilter(self, obj, ev):
        """Ctrl + mouse wheel over the picture area = zoom in / out."""
        if (obj is self.scroll.viewport() and ev.type() == QEvent.Wheel and self.view == "image"
                and (ev.modifiers() & Qt.ControlModifier)):
            steps = ev.angleDelta().y() / 120
            anchor = QPointF(self.canvas.mapFromGlobal(ev.globalPosition().toPoint()))
            self.canvas.step_zoom(1.1 ** steps, anchor)
            return True
        return super().eventFilter(obj, ev)

    def _set_mode(self, key, label):
        self.mode = key
        self.btn_mode.setText(label)
        self.btn_mode.setIcon(make_icon(MODE_ICON[key]))
        self.btn_mode.setIconSize(QSize(24, 24))

    def _set_delay(self, s):
        self.delay = s
        self.btn_delay.setText("No delay" if s == 0 else f"{s} seconds")
        self.btn_delay.setIconSize(QSize(24, 24))

    # ---- capture flow
    def _set_capture(self, kind):
        self.capture = kind
        photo = kind == "photo"
        self.btn_mode.setVisible(photo)
        self.btn_add.setVisible(photo)
        self.btn_ocr.setVisible(photo)
        self.btn_delay.setVisible(photo)
        self.tools_bar.setVisible(photo)

    def add_snip(self):
        """Take another snip and place it next to the current image."""
        self.new_snip(add=self.view == "image")

    def text_snip(self):
        """Snip an area, read its text (Windows OCR) and offer 'Copy all text'."""
        if self.rec_active():
            return
        if not HAVE_OCR:
            self._ocr_missing()
            return
        self.text_pending = True
        self.new_snip()

    def extract_text_from_image(self):
        if self.view == "image":
            self._start_ocr(self.canvas.export_pixmap())
        else:
            QMessageBox.information(self, "Text extractor", "Take a snip first, or use the Text button.")

    def _text_overlay_ocr(self, pm):
        """The overlay asked for the selected area to be read."""
        data, w, h, scale = ocr_prepare(pm)
        worker = OcrWorker(data, w, h, scale)
        worker.result.connect(self.overlay.set_result)
        worker.finished.connect(lambda wk=worker: self._workers.remove(wk) if wk in self._workers else None)
        self._workers.append(worker)  # keep a reference until it is done
        worker.start()

    def _text_overlay_closed(self):
        if self._was_visible:
            self._show_window()

    def _ai_key(self, force_ask=False):
        st = QSettings("SNPEditor", "SNPEditor")
        key = "" if force_ask else str(st.value("anthropic_key", "") or "")
        if not key:
            key, ok = QInputDialog.getText(
                self, "AI text scan",
                "Paste your Anthropic API key.\nIt is saved on this PC only. "
                "AI scan uploads the picture to Anthropic.", QLineEdit.Password)
            key = key.strip() if ok else ""
            if key:
                st.setValue("anthropic_key", key)
        return key

    def _start_ai(self, pm, dlg=None):
        """Read a picture with AI. Opens the text window if it isn't open yet."""
        key = self._ai_key()
        if not key:
            return
        if dlg is None:
            if self._text_dialog is not None:
                self._text_dialog.close()
            dlg = TextResultDialog(pm)
            dlg.ai_handler = lambda d: self._start_ai(d.pm, d)
            self._text_dialog = dlg
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
        dlg.begin_ai()
        b64, mime = ai_prepare(pm)
        worker = AiWorker(b64, mime, key)
        worker.result.connect(dlg.set_ai_result)
        worker.finished.connect(lambda wk=worker: self._workers.remove(wk) if wk in self._workers else None)
        self._workers.append(worker)
        worker.start()

    def ai_scan_image(self):
        if self.view == "image":
            self._start_ai(self.canvas.export_pixmap())
        else:
            QMessageBox.information(self, "AI text scan", "Take a snip first.")

    def _ocr_missing(self):
        QMessageBox.warning(self, "Text extractor unavailable",
                            "Windows text recognition (package 'winsdk') is not available in this build.")

    def _start_ocr(self, pm):
        if not HAVE_OCR:
            self._ocr_missing()
            return
        if self._text_dialog is not None:
            self._text_dialog.close()
        dlg = TextResultDialog(pm)
        dlg.ai_handler = lambda d: self._start_ai(d.pm, d)
        data, w, h, scale = ocr_prepare(pm)
        worker = OcrWorker(data, w, h, scale)
        worker.result.connect(dlg.set_result)
        worker.finished.connect(lambda wk=worker: self._workers.remove(wk) if wk in self._workers else None)
        self._workers.append(worker)  # keep a reference until it is done
        self._text_dialog = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        worker.start()

    def new_snip(self, add=False):
        if self.rec_active():
            return
        self.adding = add
        if self.capture == "video" and not HAVE_FFMPEG and not self.text_pending:
            QMessageBox.warning(self, "Recording unavailable",
                                "The video encoder (imageio-ffmpeg) is missing, so screen recording can't be used.")
            return
        delay = self.delay if self.capture == "photo" else 0
        self._was_visible = self.isVisible()
        self.hide()
        QTimer.singleShot(delay * 1000 + 300, self._capture)

    def _capture(self):
        parts = grab_screens()
        if self.capture == "video" and not self.text_pending:
            self._open_snip_overlays(parts, "rect", video=True)
            return
        if self.text_pending:  # text extractor: in-place overlay like the Snipping Tool
            self.text_pending = False
            shot, vgeo = grab_all(parts)
            self.overlay = TextExtractOverlay(shot, vgeo)
            self.overlay.ocr_request.connect(self._text_overlay_ocr)
            self.overlay.ai_request.connect(lambda pm: self._start_ai(pm))
            self.overlay.closed.connect(self._text_overlay_closed)
            return
        mode = self.mode
        if mode == "full":
            self._on_done(parts[0][1] if len(parts) == 1 else grab_all(parts)[0])
            return
        self._open_snip_overlays(parts, mode)

    def _open_snip_overlays(self, parts, mode, video=False):
        """One overlay per monitor, each showing that monitor's own pixels, so a snip keeps the
        monitor's real resolution (one big overlay enlarged the lower-scaled monitor = blurry)."""
        self._snip_overlays = []
        for geo, pm in parts:
            ov = SnipOverlay(pm, geo, mode, video)
            ov.done.connect(self._snip_overlay_done)
            if video:
                ov.region.connect(self._snip_overlay_region)
            self._snip_overlays.append(ov)
        scr = QGuiApplication.screenAt(QCursor.pos())
        under = [ov for ov, (g, _) in zip(self._snip_overlays, parts) if scr is not None and g == scr.geometry()]
        self.overlay = under[0] if under else self._snip_overlays[0]
        self.overlay.raise_()
        self.overlay.activateWindow()  # Esc works on the monitor the mouse is on
        self.overlay.setFocus()

    def _close_snip_overlays(self):
        ovs, self._snip_overlays = getattr(self, "_snip_overlays", []), []
        if any(ov is self.overlay for ov in ovs):
            self.overlay = None  # they are deleted below; nothing may touch them afterwards
        for ov in ovs:
            ov.hide()
            ov.close()
            ov.deleteLater()
        return bool(ovs)

    def _snip_overlay_done(self, pm):
        if self._close_snip_overlays():  # the first monitor to answer wins; the others just close
            self._on_done(pm)

    def _snip_overlay_region(self, rect):
        if self._close_snip_overlays():
            self._region_selected(rect)

    def _show_window(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _on_done(self, pm):
        adding, self.adding = self.adding, False
        text, self.text_pending = self.text_pending, False
        if text:  # text extractor: read the snip, leave the picture alone
            if pm is not None:
                self._start_ocr(pm)
            if self._was_visible:
                self._show_window()
            return
        self._show_window()
        if pm is not None:
            if adding and self.view == "image":
                self.canvas.add_float(pm)
            else:
                self.view = "image"
                self.canvas.set_image(pm)
                copy_picture(pm)
            vr = self.canvas.view_rect
            self.resize(max(self.width(), min(int(vr.width()) + 40, 1400)),
                        max(self.height(), min(int(vr.height()) + 190, 900)))
        self._refresh()

    # ---- tray + global hotkeys (Pause/Break)
    def _init_tray(self):
        self.tray = QSystemTrayIcon(app_icon(), self)
        self.tray.setToolTip("SNP Editor - press Pause/Break to take a snip")
        tm = QMenu(self)
        tm.addAction("New snip", lambda: self.new_snip())
        tm.addAction("Text extractor (Shift+Pause)", lambda: self.text_snip())
        tm.addAction("Open SNP Editor", self._show_window)
        self.act_hotkey = tm.addAction("Pause/Break quick snip (on / off)")
        self.act_hotkey.setCheckable(True)
        self.act_hotkey.setChecked(True)
        self.act_hotkey.toggled.connect(self._set_hotkey_enabled)
        tm.addSeparator()
        tm.addAction("Exit", self.quit_app)
        self.tray.setContextMenu(tm)
        self.tray.activated.connect(self._tray_clicked)
        self.tray.show()

    def _tray_clicked(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self._show_window()

    def _init_hotkeys(self):
        self._hk_ids, self._hook, self._hook_proc = [], None, None
        self._hotkey_enabled, self._f12_down, self._f12_registered = True, False, False
        self._reg = {"snip": False, "text": False}
        if sys.platform != "win32":
            return
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        NOREPEAT = 0x4000
        if user32.RegisterHotKey(None, 1, NOREPEAT, 0x2C):  # PrtSc: bonus, only if Windows isn't using it
            self._hk_ids.append(1)
        self._register_f12()
        self._hk_filter = HotkeyFilter(self._on_hotkey)
        QApplication.instance().installNativeEventFilter(self._hk_filter)
        QApplication.instance().aboutToQuit.connect(self._unregister_hotkeys)

    def _register_f12(self):
        """Pause and Shift+Pause. If Windows refuses RegisterHotKey for a key, a keyboard hook handles it instead."""
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        self._reg["snip"] = bool(user32.RegisterHotKey(None, 2, 0x4000, SNIP_VK))
        self._reg["text"] = bool(user32.RegisterHotKey(None, 3, 0x4000 | 0x4, SNIP_VK))  # Shift+Pause
        self._f12_registered = self._reg["snip"]
        if all(self._reg.values()):
            return
        kernel32 = ctypes.windll.kernel32
        LRESULT = ctypes.c_ssize_t
        HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

        class KBD(ctypes.Structure):
            _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HMODULE, wintypes.DWORD]
        user32.SetWindowsHookExW.restype = ctypes.c_void_p
        user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        user32.CallNextHookEx.restype = LRESULT
        user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
        user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        user32.GetAsyncKeyState.restype = ctypes.c_short
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE

        def proc(n_code, w_param, l_param):
            try:
                if n_code == 0 and self._hotkey_enabled:
                    kb = KBD.from_address(l_param)
                    # not injected, and Win+Pause stays with Windows
                    if (kb.vkCode == SNIP_VK and not (kb.flags & 0x10)
                            and not (user32.GetAsyncKeyState(0x5B) | user32.GetAsyncKeyState(0x5C)) & 0x8000):
                        shift = bool(user32.GetAsyncKeyState(0x10) & 0x8000)
                        kind = "text" if shift else "snip"
                        if not self._reg[kind]:  # only what RegisterHotKey could not take
                            if w_param in (0x100, 0x104):  # key down
                                if not self._f12_down:  # ignore auto-repeat
                                    self._f12_down = True
                                    QTimer.singleShot(0, self._hotkey_text if shift else self._hotkey_snip)
                            else:
                                self._f12_down = False
                            return 1  # swallow it so other programs don't react
            except Exception:
                pass
            return user32.CallNextHookEx(None, n_code, w_param, l_param)

        self._hook_proc = HOOKPROC(proc)  # keep a reference or it gets garbage collected
        self._hook = user32.SetWindowsHookExW(13, self._hook_proc, kernel32.GetModuleHandleW(None), 0)

    def _set_hotkey_enabled(self, on):
        """Tray switch: Pause/Break back to normal for other programs."""
        self._hotkey_enabled = bool(on)
        if sys.platform == "win32":
            import ctypes
            for hid, mods, kind in ((2, 0x4000, "snip"), (3, 0x4004, "text")):
                if self._reg[kind]:
                    if on:
                        ctypes.windll.user32.RegisterHotKey(None, hid, mods, SNIP_VK)
                    else:
                        ctypes.windll.user32.UnregisterHotKey(None, hid)

    def _unregister_hotkeys(self):
        if sys.platform != "win32":
            return
        import ctypes
        ids = self._hk_ids + [h for h, k in ((2, "snip"), (3, "text")) if self._reg[k]]
        for hid in ids:
            ctypes.windll.user32.UnregisterHotKey(None, hid)
        if self._hook:
            ctypes.windll.user32.UnhookWindowsHookEx(self._hook)
            self._hook = None

    def _on_hotkey(self, hid):
        # leave the native message handler first, then act
        QTimer.singleShot(0, self._hotkey_text if hid == 3 else self._hotkey_snip)

    def _hotkey_snip(self):
        if self.rec_active() or (self.overlay is not None and self.overlay.isVisible()):
            return
        self.new_snip()

    def _hotkey_text(self):
        if self.rec_active() or (self.overlay is not None and self.overlay.isVisible()):
            return
        self.text_snip()

    def closeEvent(self, e):
        if self._quitting or not self.tray.isVisible():
            e.accept()
            return
        e.ignore()  # keep running in the tray so Pause/Break still works
        self.hide()
        if not self._tray_hint:
            self._tray_hint = True
            self.tray.showMessage("SNP Editor is still running",
                                  "Press Pause/Break to take a snip. Right-click the tray icon to exit.",
                                  QSystemTrayIcon.Information, 4000)

    def quit_app(self):
        self._quitting = True
        QApplication.quit()

    # ---- video recording
    def rec_active(self):
        return self.bar is not None

    def _region_selected(self, rect):
        self.rec_rect = rect
        self.frame = RegionFrame(rect)
        self.bar = RecorderBar()
        self.bar.started.connect(self._begin_recording)
        self.bar.stop_req.connect(self._stop_recording)
        self.bar.pause_req.connect(self._pause_recording)
        self.bar.cancel_req.connect(self._cancel_recording)
        self.frame.show()
        self.bar.show()
        screen = QGuiApplication.screenAt(rect.center()) or QGuiApplication.primaryScreen()
        sg = screen.geometry()
        self.bar.adjustSize()
        bw, bh = self.bar.width(), self.bar.height()
        x = min(max(rect.center().x() - bw // 2, sg.left() + 4), sg.right() - bw - 4)
        if rect.bottom() + 12 + bh < sg.bottom():
            y = rect.bottom() + 12
        elif rect.top() - 12 - bh > sg.top():
            y = rect.top() - 12 - bh
        else:
            y = rect.top() + 12
        self.bar.move(x, y)
        exclude_from_capture(self.frame)
        exclude_from_capture(self.bar)
        self.bar.activateWindow()
        self.bar.setFocus()

    def _begin_recording(self):
        try:
            VIDEO_DIR.mkdir(parents=True, exist_ok=True)
            folder = VIDEO_DIR
        except OSError:
            folder = Path(tempfile.gettempdir())
        path = folder / f"Recording {datetime.now():%Y-%m-%d %H%M%S}.mp4"
        self.rec = Recorder(self.rec_rect, str(path))
        self.rec.tick.connect(self.bar.set_time)
        self.rec.failed.connect(self._rec_failed)
        self.rec.start()

    def _pause_recording(self, paused):
        if self.rec:
            self.rec.pause() if paused else self.rec.resume()

    def _close_rec_ui(self):
        for w in (self.bar, self.frame):
            if w is not None:
                w.close()
                w.deleteLater()
        self.bar = self.frame = None

    def _stop_recording(self):
        if not self.rec:
            return
        path, dur = self.rec.stop()
        self.rec = None
        self._close_rec_ui()
        self._show_window()
        if dur < 0.3 or not os.path.exists(path):
            QMessageBox.information(self, "Recording", "The recording was too short to save.")
            return
        self._show_video(path, dur)

    def _cancel_recording(self):
        if self.rec:
            path, _ = self.rec.stop()
            self.rec = None
            try:
                os.remove(path)
            except OSError:
                pass
        if self.bar is not None:
            self.bar._cd.stop()
        self._close_rec_ui()
        self._show_window()

    def _rec_failed(self, msg):
        self._cancel_recording()
        QMessageBox.warning(self, "Recording failed", msg)

    def _show_video(self, path, dur):
        self.video_path = path
        self.view = "video"
        m, s = divmod(int(dur), 60)
        mb = os.path.getsize(path) / 1048576
        self.vinfo.setText(
            "<div style='font-size:22px'><b>Recording saved</b></div>"
            f"<div style='color:#555;font-size:15px'>{m}:{s:02d} &nbsp;•&nbsp; {mb:.1f} MB</div>"
            f"<div style='color:#888;font-size:12px'>{path}</div>"
            "<div style='color:#0f6cbd;font-size:14px;margin-top:10px'>Copied to clipboard - press Ctrl+V in your chat to send it</div>")
        self._copy_video()
        self._refresh()

    def _copy_video(self):
        """Put the video FILE on the clipboard (like copying it in Explorer)."""
        md = QMimeData()
        md.setUrls([QUrl.fromLocalFile(self.video_path)])
        QGuiApplication.clipboard().setMimeData(md)

    def play_video(self):
        if hasattr(os, "startfile"):
            os.startfile(self.video_path)

    def show_in_folder(self):
        subprocess.Popen(["explorer", "/select,", os.path.normpath(self.video_path)])

    def delete_video(self):
        try:
            os.remove(self.video_path)
        except OSError:
            pass
        self.view = "none"
        self._refresh()

    def save(self):
        if self.view == "video":
            name = os.path.basename(self.video_path)
            path, _ = QFileDialog.getSaveFileName(self, "Save recording as", name, "MP4 video (*.mp4)")
            if path:
                shutil.copy(self.video_path, path)
            return
        if self.view != "image":
            return
        self.canvas.commit_pending()
        path, flt = QFileDialog.getSaveFileName(
            self, "Save as", "Screenshot.png", "PNG (*.png);;JPEG (*.jpg);;Bitmap (*.bmp)")
        if not path:
            return
        ext = Path(path).suffix.lower()
        if not ext:  # no extension typed: take it from the chosen file type
            ext = ".jpg" if flt.startswith("JPEG") else ".bmp" if flt.startswith("Bitmap") else ".png"
            path += ext
        pm = self.canvas.export_pixmap()
        if ext in (".jpg", ".jpeg", ".bmp"):
            # these formats have no transparency: put freeform snips on white instead of black
            flat = QPixmap(pm.size())
            flat.fill(Qt.white)
            p = QPainter(flat)
            p.drawPixmap(0, 0, pm)
            p.end()
            pm = flat
        # quality only means something for JPEG; for PNG, Qt turns a high "quality" into no compression
        quality = 95 if ext in (".jpg", ".jpeg") else -1
        if not pm.save(path, None, quality):
            QMessageBox.warning(self, "Save", f"Could not save the picture to:\n{path}")

    def copy(self):
        if self.view == "video":
            self._copy_video()
        elif self.canvas.has_image():
            copy_picture(self.canvas.export_pixmap())
        else:
            return
        animate_check(self.btn_copy)  # copy icon -> animated check mark -> back (like the Snipping Tool)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setStyleSheet(STYLE)
    app.setQuitOnLastWindowClosed(False)
    app.setWindowIcon(app_icon())
    w = SnipWindow()
    w.show()
    sys.exit(app.exec())
