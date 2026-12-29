"""Interactive 2D build-plate schematic canvas for ObjectHealer's Fill Plate workbench."""
from __future__ import annotations

from PyQt6.QtCore import QPointF, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QFont, QFontMetricsF, QLinearGradient, QPainter, QPainterPath, QPen, QPolygonF
from PyQt6.QtWidgets import QWidget

from . import assemble as asm
from . import plate_fill as pf
from . import stage_3d
from . import theme

ACCENT = theme.ACCENT
STAGE_BG = theme.BG_SURFACE
STAGE_CHECK = "#14191f"
PLATE_BG = theme.BG_OBSIDIAN
PLATE_BORDER = theme.BORDER_STRONG
GRID_MINOR = "#1a2028"
GRID_MAJOR = "#252e3a"
TEXT_MAIN = theme.TEXT_PRIMARY
TEXT_MUTED = theme.TEXT_MUTED
GOOD_HEX = theme.GOOD
BAD_HEX = theme.BAD


def _slot_hex(colours: list[str], slot_1based: str | int) -> str:
    try:
        idx = max(0, int(slot_1based) - 1)
    except (TypeError, ValueError):
        idx = 0
    if colours and idx < len(colours):
        c = str(colours[idx]).strip()
        if c.startswith("#") and len(c) >= 7:
            return c[:7].upper()
    return "#ED1C24" if str(slot_1based) == "3" else "#D8DEE9"


class PlateStage(QWidget):
    """Maker Suite 2D build-plate preview stage showing bed zones, prime tower, and part footprints."""

    files_dropped = pyqtSignal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(420, 380)
        self.setAcceptDrops(True)
        self.setAccessibleName("Build plate preview stage")
        self._drop_active = False
        self._mode = "assemble"  # "assemble", "one-plate", or "fill"
        self._view_mode = "3d"   # "3d", "2.5d", or "2d"
        self._yaw = -34.0
        self._pitch = 30.0
        self._zoom = 1.0
        self._drag_pos = None
        self._plan: pf.Plan | None = None
        self._multi: asm.MultiPlan | None = None
        self._layout = None
        self._rotate = 0.0

    def set_view_mode(self, mode: str):
        if mode in ("3d", "2.5d", "2d"):
            self._view_mode = mode
            self.update()

    def reset_camera(self):
        self._yaw = -34.0
        self._pitch = 30.0
        self._zoom = 1.0
        self.update()

    def set_state(self, *, plan=None, multi=None, layout=None, mode="assemble", rotate=0.0):
        self._plan = plan
        self._multi = multi
        self._layout = layout
        self._mode = mode
        self._rotate = rotate
        self.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._view_mode in ("3d", "2.5d"):
            self._drag_pos = event.position()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_pos is not None and self._view_mode in ("3d", "2.5d"):
            pos = event.position()
            dx = pos.x() - self._drag_pos.x()
            dy = pos.y() - self._drag_pos.y()
            self._drag_pos = pos
            self._yaw = (self._yaw + dx * 0.45) % 360.0
            self._pitch = max(8.0, min(82.0, self._pitch + dy * 0.35))
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._drag_pos is not None:
            self._drag_pos = None
            self.unsetCursor()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if self._view_mode in ("3d", "2.5d"):
            self.reset_camera()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event):
        if self._view_mode in ("3d", "2.5d"):
            delta = event.angleDelta().y()
            factor = 1.12 if delta > 0 else (0.89 if delta < 0 else 1.0)
            self._zoom = max(0.45, min(3.2, self._zoom * factor))
            self.update()
            event.accept()
            return
        super().wheelEvent(event)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            self._drop_active = True
            self.update()
            event.acceptProposedAction()

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dragLeaveEvent(self, event):
        self._drop_active = False
        self.update()

    def dropEvent(self, event):
        self._drop_active = False
        self.update()
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            self.files_dropped.emit(paths)
        event.acceptProposedAction()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing)
        self._draw_background(p)

        if self._layout is None or (self._plan is None and self._multi is None):
            self._draw_empty(p)
            return

        bed_w, bed_d = self._bed_size()
        if self._view_mode == "3d":
            stage_3d.draw_stage_3d(self, p, bed_w, bed_d)
            self._draw_hud_badges(p, bed_w, bed_d)
            return
        if self._view_mode == "2.5d":
            stage_3d.draw_stage_25d(self, p, bed_w, bed_d)
            self._draw_hud_badges(p, bed_w, bed_d)
            return

        margin_l, margin_t, margin_r, margin_b = 54.0, 56.0, 34.0, 50.0
        avail_w = max(120.0, self.width() - margin_l - margin_r)
        avail_h = max(120.0, self.height() - margin_t - margin_b)
        scale = min(avail_w / max(1.0, bed_w), avail_h / max(1.0, bed_d))
        pw, ph = bed_w * scale, bed_d * scale
        ox = margin_l + (avail_w - pw) * 0.5
        oy = margin_t + (avail_h - ph) * 0.5

        def to_screen(bx: float, by: float) -> QPointF:
            return QPointF(ox + bx * scale, oy + (bed_d - by) * scale)

        def rect_screen(x0: float, y0: float, x1: float, y1: float) -> QRectF:
            tl = to_screen(x0, y1)
            br = to_screen(x1, y0)
            return QRectF(tl, br).normalized()

        self._draw_plate_surface(p, ox, oy, pw, ph, bed_w, bed_d, scale, to_screen, rect_screen)
        if self._multi is not None:
            self._draw_multi_parts(p, rect_screen, to_screen, scale)
        elif self._plan is not None:
            self._draw_fill_parts(p, rect_screen, to_screen, scale)
        self._draw_hud_badges(p, bed_w, bed_d)

    def _active_cfg(self) -> dict:
        lay = self._layout
        printer = getattr(lay, "printer", None)
        if self._multi is not None:
            return self._multi._active_cfg(getattr(lay, "h2c", False), printer=printer)
        if self._plan is not None:
            if hasattr(self._plan, "_active_cfg"):
                return self._plan._active_cfg(printer)
            return getattr(self._plan, "cfg", None) or {}
        return {}

    def _printer_kind(self) -> str:
        cfg = self._active_cfg()
        kind = asm.detect_printer_kind(cfg)
        if kind != "other":
            return kind
        lay = self._layout
        if getattr(lay, "printer", None) == "a1":
            return "a1"
        if getattr(lay, "h2c", False) or getattr(lay, "printer", None) == "h2c":
            return "h2c"
        return "other"

    def hud_printer_badge_text(self) -> str:
        """Top-right printer HUD badge text for the current stage state (empty if generic)."""
        lay = self._layout
        if lay is None or (self._multi is None and self._plan is None):
            return ""
        kind = self._printer_kind()
        cfg = self._active_cfg()
        if kind == "a1":
            n_slots = getattr(lay, "ams_slots", 0) or len(cfg.get("filament_colour") or [])
            if n_slots > asm.A1_AMS_LITE_SLOTS:
                return f"Bambu Lab A1 · Single Nozzle · {n_slots}/{asm.A1_AMS_LITE_SLOTS} AMS Lite"
            return "Bambu Lab A1 · Single Nozzle"
        if kind == "h2c":
            if self._multi is not None:
                slots = asm.find_color_slots(cfg.get("filament_colour") or [])
                red_s = slots.get("red", "3")
                blk_s = slots.get("black", "2")
                gld_s = slots.get("gold", "4")
                l_txt = f"L: Slot {red_s} Red" if getattr(lay, "base_extruder", None) else "L: Slot 1"
                return f"H2C Dual Nozzle · {l_txt} · R: Slots {blk_s}/{gld_s}"
            return "Bambu Lab H2C · Dual Nozzle"
        return ""

    def _bed_size(self) -> tuple[float, float]:
        lay = self._layout
        printer = getattr(lay, "printer", None)
        if self._multi is not None:
            cfg = self._multi._active_cfg(getattr(lay, "h2c", False), printer=printer)
            box = pf.poly_box(cfg.get("printable_area") or ["0x0", "256x0", "256x256", "0x256"])
            return (box[2] - box[0], box[3] - box[1])
        if self._plan is not None:
            if printer in ("a1", "h2c") and hasattr(self._plan, "bed_for"):
                box = self._plan.bed_for(printer)
            else:
                box = getattr(self._plan, "bed", None)
                if box is None:
                    cfg = getattr(self._plan, "cfg", None) or {}
                    box = pf.poly_box(cfg.get("printable_area") or ["0x0", "256x0", "256x256", "0x256"])
            return (box[2] - box[0], box[3] - box[1])
        return (256.0, 256.0)

    def _draw_background(self, p: QPainter):
        p.fillRect(self.rect(), QColor(STAGE_BG))
        cell = 18
        check = QColor(STAGE_CHECK)
        for y in range(0, self.height(), cell):
            for x in range(0, self.width(), cell):
                if (x // cell + y // cell) % 2:
                    p.fillRect(x, y, cell, cell, check)
        if self._drop_active:
            p.setPen(QPen(QColor(ACCENT), 2.0))
            p.drawRect(self.rect().adjusted(2, 2, -3, -3))

    def _draw_empty(self, p: QPainter):
        p.setPen(QColor(TEXT_MUTED))
        f = QFont(".AppleSystemUIFont", 13)
        p.setFont(f)
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter,
                   "Drop a Bambu Studio .3mf project here or click 'Latest from Bambu'")

    def _draw_plate_surface(self, p: QPainter, ox: float, oy: float, pw: float, ph: float,
                            bed_w: float, bed_d: float, scale: float, to_screen, rect_screen):
        plate_rect = QRectF(ox, oy, pw, ph)
        path = QPainterPath()
        path.addRoundedRect(plate_rect, 8.0, 8.0)
        grad = QLinearGradient(plate_rect.topLeft(), plate_rect.bottomRight())
        grad.setColorAt(0.0, QColor(theme.BG_INSET))
        grad.setColorAt(1.0, QColor(PLATE_BG))
        p.fillPath(path, QBrush(grad))

        p.save()
        p.setClipPath(path)
        # Minor 10 mm and major 50 mm grid lines
        for step, col in ((10, GRID_MINOR), (50, GRID_MAJOR)):
            p.setPen(QPen(QColor(col), 1.0))
            x_mm = step
            while x_mm < bed_w:
                sx = ox + x_mm * scale
                p.drawLine(QPointF(sx, oy), QPointF(sx, oy + ph))
                x_mm += step
            y_mm = step
            while y_mm < bed_d:
                sy = oy + (bed_d - y_mm) * scale
                p.drawLine(QPointF(ox, sy), QPointF(ox + pw, sy))
                y_mm += step

        # H2C Left-nozzle-only zone (x = 0..25 mm) and Right-nozzle limit (x = 325..330 mm)
        if self._printer_kind() == "h2c" and bed_w >= 325.0:
            left_zone = rect_screen(0.0, 0.0, 25.0, bed_d)
            p.fillRect(left_zone, QColor(224, 108, 117, 36))
            p.setPen(QPen(QColor("#e06c75"), 1.2, Qt.PenStyle.DashLine))
            p.drawLine(left_zone.topRight(), left_zone.bottomRight())

            right_zone = rect_screen(325.0, 0.0, bed_w, bed_d)
            p.fillRect(right_zone, QColor(214, 185, 133, 28))
            p.setPen(QPen(QColor(ACCENT), 1.0, Qt.PenStyle.DotLine))
            p.drawLine(right_zone.topLeft(), right_zone.bottomLeft())

            p.save()
            p.translate(left_zone.center().x() + 3, left_zone.center().y())
            p.rotate(-90)
            p.setFont(QFont(".AppleSystemUIFont", 9, QFont.Weight.DemiBold))
            p.setPen(QColor("#f2a6ac"))
            p.drawText(QRectF(-110, -10, 220, 18), Qt.AlignmentFlag.AlignCenter,
                       "LEFT NOZZLE ONLY (0–25 mm)")
            p.restore()

        # Usable dual-nozzle safe area boundary
        area = getattr(self._layout, "area", None)
        if area:
            arect = rect_screen(*area)
            p.setPen(QPen(QColor("#4c525d"), 1.0, Qt.PenStyle.DashLine))
            p.drawRect(arect)

        # Prime tower
        trect = getattr(self._layout, "tower", None)
        if trect:
            tr = rect_screen(*trect)
            p.fillRect(tr, QColor(233, 182, 93, 38))
            p.setPen(QPen(QColor(ACCENT), 1.4, Qt.PenStyle.DashLine))
            p.drawRect(tr)
            p.setFont(QFont(".AppleSystemUIFont", 9, QFont.Weight.Bold))
            p.setPen(QColor(theme.ACCENT_HI))
            p.drawText(tr.adjusted(3, 3, -3, -3), Qt.AlignmentFlag.AlignCenter,
                       f"PRIME\nTOWER\n({int(trect[0])},{int(trect[1])})")
        p.restore()

        # Plate outer border + front tab
        p.setPen(QPen(QColor(PLATE_BORDER), 1.5))
        p.drawRoundedRect(plate_rect, 8.0, 8.0)
        tab_w = min(110.0, pw * 0.28)
        tab_rect = QRectF(ox + (pw - tab_w) * 0.5, oy + ph - 1.0, tab_w, 16.0)
        p.fillRect(tab_rect, QColor("#2a2e36"))
        p.setPen(QPen(QColor(PLATE_BORDER), 1.2))
        p.drawRect(tab_rect)
        p.setFont(QFont(".AppleSystemUIFont", 9, QFont.Weight.Bold))
        p.setPen(QColor(theme.GOOD))
        p.drawText(tab_rect, Qt.AlignmentFlag.AlignCenter, "PLATE 01")

        # Ruler ticks & bed dimensions
        p.setFont(QFont(".AppleSystemUIFont", 9))
        p.setPen(QColor(TEXT_MUTED))
        for x_mm in range(0, int(bed_w) + 1, 50):
            sx = ox + x_mm * scale
            p.drawText(QRectF(sx - 18, oy + ph + 16, 36, 14), Qt.AlignmentFlag.AlignCenter, f"{x_mm}")
        for y_mm in range(0, int(bed_d) + 1, 50):
            sy = oy + (bed_d - y_mm) * scale
            p.drawText(QRectF(ox - 40, sy - 7, 34, 14),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, f"{y_mm}")
        p.setFont(QFont(".AppleSystemUIFont", 10, QFont.Weight.DemiBold))
        p.setPen(QColor("#c6c8cd"))
        p.drawText(QRectF(ox, oy - 24, pw, 18), Qt.AlignmentFlag.AlignCenter,
                   f"{int(bed_w)} × {int(bed_d)} mm build plate")

    def _paint_part_box(self, p: QPainter, r: QRectF, colours: list[str], ext: str,
                        core_ext: str | None, veneer_mm: float, scale: float) -> QColor:
        col = QColor(_slot_hex(colours, ext))
        fill = QColor(col)
        fill.setAlpha(215)
        p.fillRect(r, fill)
        border = QColor("#ffffff") if col.lightness() < 90 else QColor("#181a1f")
        p.setPen(QPen(border, 1.2))
        p.drawRect(r)
        if core_ext and str(ext) != str(core_ext) and r.width() >= 12.0 and r.height() >= 10.0:
            inset_px = max(3.5, min(r.width() * 0.22, r.height() * 0.22, max(4.5, veneer_mm * scale * 2.4)))
            core_r = r.adjusted(inset_px, inset_px, -inset_px, -inset_px)
            if core_r.width() >= 4.0 and core_r.height() >= 4.0:
                ccol = QColor(_slot_hex(colours, core_ext))
                cfill = QColor(ccol)
                cfill.setAlpha(230)
                p.fillRect(core_r, cfill)
                p.setPen(QPen(QColor(ACCENT), 1.0, Qt.PenStyle.DotLine))
                p.drawRect(core_r)
                return QColor("#ffffff") if ccol.lightness() < 140 else QColor("#181a1f")
        return QColor("#181a1f") if col.lightness() > 145 else QColor("#ffffff")

    def _draw_multi_parts(self, p: QPainter, rect_screen, to_screen, scale: float):
        lay = self._layout
        cfg = self._active_cfg()
        colours = list(cfg.get("filament_colour") or ["#FFFFFF"])
        comp_xfs = self._multi._comp_xfs
        core_ext = getattr(lay, "core_extruder", None)
        veneer_mm = float(getattr(lay, "veneer_mm", 0.8))

        if lay.mode == "assemble":
            for idx, bxf in enumerate(lay.xfs):
                comps_world = []
                for sp, cxf in lay.comp_xfs:
                    wxf = pf.compose(cxf, bxf)
                    pts = asm._transform_pts(sp.verts, wxf)
                    xs = [pt[0] for pt in pts]
                    ys = [pt[1] for pt in pts]
                    zs = [pt[2] for pt in pts]
                    ext = asm.resolve_part_extruder(sp, comp_xfs, lay.base_extruder, colours)
                    comps_world.append((min(zs), min(xs), max(xs), min(ys), max(ys), sp, ext))
                comps_world.sort(key=lambda item: item[0])
                if not comps_world:
                    continue
                bx0 = min(c[1] for c in comps_world)
                bx1 = max(c[2] for c in comps_world)
                by0 = min(c[3] for c in comps_world)
                by1 = max(c[4] for c in comps_world)

                for _z0, x0, x1, y0, y1, sp, ext in comps_world:
                    r = rect_screen(x0, y0, x1, y1)
                    self._paint_part_box(p, r, colours, ext, core_ext, veneer_mm, scale)

                outer = rect_screen(bx0, by0, bx1, by1)
                p.setPen(QPen(QColor("#f3cf92"), 1.6))
                p.drawRect(outer)
                w, d = lay.part
                label_txt = f"Assembled #{idx + 1}\n{w:.0f} × {d:.0f} × {lay.height:.0f} mm"
                p.setFont(QFont(".AppleSystemUIFont", 10, QFont.Weight.Bold))
                p.setPen(QColor("#ffffff"))
                p.drawText(outer.adjusted(6, 6, -6, -6),
                           Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom, label_txt)

                if idx == 0 and self._printer_kind() == "h2c" and bx0 > 25.0:
                    y_mid = (by0 + by1) * 0.5
                    p1 = to_screen(25.0, y_mid)
                    p2 = to_screen(bx0, y_mid)
                    p.setPen(QPen(QColor(GOOD_HEX), 1.5))
                    p.drawLine(p1, p2)
                    mx = (p1.x() + p2.x()) * 0.5
                    pill = QRectF(mx - 28.0, p1.y() - 20.0, 56.0, 16.0)
                    p.fillRect(pill, QColor("#181a1f"))
                    p.setFont(QFont(".AppleSystemUIFont", 9, QFont.Weight.Bold))
                    p.drawText(pill, Qt.AlignmentFlag.AlignCenter, f"+{bx0 - 25.0:.1f}mm")
            return

        # Packed 1-plate mode ("one-plate")
        subparts_by_oid: dict[str, list[asm.SubPart]] = {}
        for sp in self._multi.subparts:
            subparts_by_oid.setdefault(sp.parent_oid, []).append(sp)

        for oid, name, xf in lay.packed:
            sps = subparts_by_oid.get(oid, [])
            if not sps:
                continue
            sp_boxes = []
            for sp in sps:
                wxf = pf.compose(sp.comp_xf, xf)
                pts = asm._transform_pts(sp.verts, wxf)
                xs = [pt[0] for pt in pts]
                ys = [pt[1] for pt in pts]
                zs = [pt[2] for pt in pts]
                sp_boxes.append((min(zs), min(xs), max(xs), min(ys), max(ys), sp))
            sp_boxes.sort(key=lambda item: item[0])
            for idx_sp, (_z0, x0, x1, y0, y1, sp) in enumerate(sp_boxes):
                r = rect_screen(x0, y0, x1, y1)
                ext = asm.resolve_part_extruder(sp, comp_xfs, lay.base_extruder, colours)
                ink = self._paint_part_box(p, r, colours, ext, core_ext, veneer_mm, scale)
                if idx_sp == len(sp_boxes) - 1 and r.width() >= 34 and r.height() >= 18:
                    short = (name if len(sp_boxes) > 1 else sp.name).split("-")[-1].strip()[:18]
                    p.setFont(QFont(".AppleSystemUIFont", 8, QFont.Weight.DemiBold))
                    p.setPen(ink)
                    p.drawText(r.adjusted(4, 2, -4, -2), Qt.AlignmentFlag.AlignCenter,
                               f"{short}\n{x1 - x0:.0f}×{y1 - y0:.0f}")

    def _draw_fill_parts(self, p: QPainter, rect_screen, to_screen, scale: float = 1.0):
        lay = self._layout
        cfg = self._active_cfg()
        colours = list(cfg.get("filament_colour") or ["#e9b65d"])
        core_ext = getattr(lay, "core_extruder", None)
        veneer_mm = float(getattr(lay, "veneer_mm", 0.8))
        b = (
            self._plan.box(self._rotate)
            if hasattr(self._plan, "box")
            else (-lay.part[0] * 0.5, lay.part[0] * 0.5, -lay.part[1] * 0.5, lay.part[1] * 0.5, 0.0)
        )
        hull = self._plan.preview_hull_2d(self._rotate) if hasattr(self._plan, "preview_hull_2d") else []
        base_col = QColor(_slot_hex(colours, "1"))
        hull_fill = QColor(base_col)
        hull_fill.setAlpha(210)
        hull_border = QColor("#ffffff") if base_col.lightness() < 90 else QColor("#181a1f")

        for idx, xf in enumerate(getattr(lay, "xfs", [])):
            tx, ty = float(xf[9]), float(xf[10])
            x0, x1, y0, y1 = tx + b[0], tx + b[1], ty + b[2], ty + b[3]
            r = rect_screen(x0, y0, x1, y1)
            if hull and len(hull) >= 3 and not core_ext:
                # Subtle bounding-cell guide + exact 2D mesh footprint silhouette
                p.setPen(QPen(QColor("#4c525d"), 0.8, Qt.PenStyle.DotLine))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRect(r)
                poly = QPolygonF([to_screen(hx + tx, hy + ty) for hx, hy in hull])
                p.setBrush(hull_fill)
                p.setPen(QPen(hull_border, 1.2))
                p.drawPolygon(poly)
                p.setBrush(Qt.BrushStyle.NoBrush)
                ink = QColor("#181a1f") if base_col.lightness() > 145 else QColor("#ffffff")
            else:
                ink = self._paint_part_box(p, r, colours, "1", core_ext, veneer_mm, scale)
            if r.width() >= 22 and r.height() >= 14:
                p.setFont(QFont(".AppleSystemUIFont", 8, QFont.Weight.Bold))
                p.setPen(ink)
                p.drawText(r, Qt.AlignmentFlag.AlignCenter, f"#{idx + 1}")

    def _draw_hud_badges(self, p: QPainter, bed_w: float, bed_d: float):
        lay = self._layout
        fits = bool(getattr(lay, "fits", False))
        badge_col = QColor(GOOD_HEX if fits else BAD_HEX)
        status_txt = "FITS PLATE 1 · READY" if fits else "EXCEEDS PLATE 1"
        p.save()
        badge_bg = QColor("#181a1f")

        badge_rect = QRectF(14, 10, 148, 22)
        p.setBrush(badge_bg)
        p.setPen(QPen(badge_col, 1.2))
        p.drawRoundedRect(badge_rect, 4.0, 4.0)
        p.setFont(QFont(".AppleSystemUIFont", 9, QFont.Weight.Bold))
        p.setPen(badge_col)
        p.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, status_txt)

        core_ext = getattr(lay, "core_extruder", None)
        if core_ext:
            v_mm = float(getattr(lay, "veneer_mm", 0.8))
            core_rect = QRectF(168, 10, 196, 22)
            p.setBrush(badge_bg)
            p.setPen(QPen(QColor(ACCENT), 1.1))
            p.drawRoundedRect(core_rect, 4.0, 4.0)
            p.setFont(QFont(".AppleSystemUIFont", 9, QFont.Weight.Bold))
            p.setPen(QColor(theme.ACCENT_HI))
            p.drawText(core_rect, Qt.AlignmentFlag.AlignCenter,
                       f"CORE SLOT {core_ext} · {v_mm:g}mm VENEER")

        badge_txt = self.hud_printer_badge_text()
        if badge_txt:
            badge_font = QFont(".AppleSystemUIFont", 9, QFont.Weight.DemiBold)
            fm = QFontMetricsF(badge_font)
            bw = max(196.0, fm.horizontalAdvance(badge_txt) + 22.0)
            bx = max(14.0, self.width() - bw - 14.0)
            nozzle_rect = QRectF(bx, 10, bw, 22)
            p.setBrush(badge_bg)
            is_ams_warn = "AMS Lite" in badge_txt
            border_col = QColor(ACCENT) if is_ams_warn else QColor(theme.BORDER_HAIRLINE)
            p.setPen(QPen(border_col, 1.0))
            p.drawRoundedRect(nozzle_rect, 4.0, 4.0)
            p.setFont(badge_font)
            p.setPen(QColor(theme.ACCENT_HI))
            p.drawText(nozzle_rect, Qt.AlignmentFlag.AlignCenter, badge_txt)
        p.restore()
