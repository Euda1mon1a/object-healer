"""3D and 2.5D interactive viewport renderers for Fettle's PlateStage."""
from __future__ import annotations

import math

from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QBrush, QColor, QFont, QFontMetricsF, QPainter, QPainterPath, QPen, QPolygonF

from . import assemble as asm
from . import mesh_preview as mp
from . import plate_fill as pf
from . import theme

ACCENT = theme.ACCENT
PLATE_BG = theme.BG_OBSIDIAN
PLATE_SIDE = "#0b0d10"
PLATE_BORDER = theme.BORDER_STRONG
GRID_MINOR = "#1a2028"
GRID_MAJOR = "#252e3a"
TEXT_MUTED = theme.TEXT_MUTED

BOX_TRIS = (
    (0, 2, 1), (1, 2, 3), (4, 5, 6), (5, 7, 6),
    (0, 1, 4), (1, 5, 4), (2, 6, 3), (3, 6, 7),
    (0, 4, 2), (2, 4, 6), (1, 3, 5), (3, 7, 5),
)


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


def _box_from_bounds(x0: float, x1: float, y0: float, y1: float, z0: float, z1: float):
    pts = [(x, y, z) for x in (x0, x1) for y in (y0, y1) for z in (z0, z1)]
    return pts, list(BOX_TRIS)


class Camera3D:
    """Axonometric / weak-perspective 3D projector centered on the build plate."""

    def __init__(self, width: float, height: float, bed_w: float, bed_d: float,
                 max_z: float, yaw_deg: float, pitch_deg: float, zoom: float):
        self.cx_bed = bed_w * 0.5
        self.cy_bed = bed_d * 0.5
        self.cz_bed = min(max_z, 90.0) * 0.25
        yaw = math.radians(yaw_deg)
        pitch = math.radians(pitch_deg)
        self.cy, self.sy = math.cos(yaw), math.sin(yaw)
        self.cp, self.sp = math.cos(pitch), math.sin(pitch)
        span = max(bed_w, bed_d, 180.0) * 1.18
        avail = min(max(160.0, width - 64.0), max(160.0, height - 84.0))
        self.scale = (avail / span) * max(0.35, min(3.5, zoom))
        self.ox = width * 0.5
        self.oy = height * 0.55

    def project(self, x: float, y: float, z: float) -> tuple[float, float, float]:
        dx = x - self.cx_bed
        dy = y - self.cy_bed
        dz = z - self.cz_bed
        rx = dx * self.cy - dy * self.sy
        ry = dx * self.sy + dy * self.cy
        sx = self.ox + rx * self.scale
        sy = self.oy - (ry * self.sp + dz * self.cp) * self.scale
        depth = ry * self.cp - dz * self.sp
        return (sx, sy, depth)

    def pt(self, x: float, y: float, z: float = 0.0) -> QPointF:
        sx, sy, _ = self.project(x, y, z)
        return QPointF(sx, sy)


def _draw_plate_3d(stage, p: QPainter, cam: Camera3D, bed_w: float, bed_d: float):
    # Plate thickness skirt (-3.5 mm to 0 mm)
    c00 = cam.pt(0, 0, 0)
    c10 = cam.pt(bed_w, 0, 0)
    c11 = cam.pt(bed_w, bed_d, 0)
    c01 = cam.pt(0, bed_d, 0)
    b00 = cam.pt(0, 0, -4.0)
    b10 = cam.pt(bed_w, 0, -4.0)
    b11 = cam.pt(bed_w, bed_d, -4.0)
    b01 = cam.pt(0, bed_d, -4.0)

    p.setPen(QPen(QColor("#2c3038"), 1.0))
    p.setBrush(QColor(PLATE_SIDE))
    for a, b, c, d in ((c00, c10, b10, b00), (c10, c11, b11, b10),
                       (c01, c00, b00, b01), (c11, c01, b01, b11)):
        p.drawPolygon(QPolygonF([a, b, c, d]))

    top_poly = QPolygonF([c00, c10, c11, c01])
    p.setPen(QPen(QColor(PLATE_BORDER), 1.5))
    p.setBrush(QColor(PLATE_BG))
    p.drawPolygon(top_poly)

    # Grid lines on Z = 0
    for step, col in ((10, GRID_MINOR), (50, GRID_MAJOR)):
        p.setPen(QPen(QColor(col), 1.0))
        x_mm = step
        while x_mm < bed_w:
            p.drawLine(cam.pt(x_mm, 0, 0), cam.pt(x_mm, bed_d, 0))
            x_mm += step
        y_mm = step
        while y_mm < bed_d:
            p.drawLine(cam.pt(0, y_mm, 0), cam.pt(bed_w, y_mm, 0))
            y_mm += step

    lay = stage._layout
    is_h2c = (
        stage._printer_kind() == "h2c"
        if hasattr(stage, "_printer_kind")
        else bool(getattr(lay, "h2c", False))
    )
    if is_h2c and bed_w >= 325.0:
        lz = QPolygonF([cam.pt(0, 0, 0.1), cam.pt(25, 0, 0.1),
                        cam.pt(25, bed_d, 0.1), cam.pt(0, bed_d, 0.1)])
        p.setPen(QPen(QColor("#e06c75"), 1.1, Qt.PenStyle.DashLine))
        p.setBrush(QColor(224, 108, 117, 38))
        p.drawPolygon(lz)

    # Front PLATE 01 tab
    tw = bed_w * 0.24
    tx0, tx1 = (bed_w - tw) * 0.5, (bed_w + tw) * 0.5
    tab_poly = QPolygonF([cam.pt(tx0, 0, 0), cam.pt(tx1, 0, 0),
                          cam.pt(tx1, -14, 0), cam.pt(tx0, -14, 0)])
    p.setPen(QPen(QColor(PLATE_BORDER), 1.2))
    p.setBrush(QColor("#262a32"))
    p.drawPolygon(tab_poly)
    tc = cam.pt(bed_w * 0.5, -7, 0)
    p.setFont(QFont(".AppleSystemUIFont", 9, QFont.Weight.Bold))
    p.setPen(QColor(theme.GOOD))
    p.drawText(QRectF(tc.x() - 42, tc.y() - 8, 84, 16), Qt.AlignmentFlag.AlignCenter, "PLATE 01")

    # Coordinate triad at (0, 0, 0)
    o = cam.pt(0, 0, 0.5)
    for pt_end, col, lbl in (
        (cam.pt(28, 0, 0.5), theme.BAD, "X"),
        (cam.pt(0, 28, 0.5), theme.GOOD, "Y"),
        (cam.pt(0, 0, 28.0), theme.INFO, "Z"),
    ):
        p.setPen(QPen(QColor(col), 2.0))
        p.drawLine(o, pt_end)
        p.setFont(QFont(".AppleSystemUIFont", 8, QFont.Weight.Bold))
        p.drawText(QRectF(pt_end.x() - 7, pt_end.y() - 7, 14, 14), Qt.AlignmentFlag.AlignCenter, lbl)


def _decimated_subpart(sp, max_tris: int = 3200):
    cached = getattr(sp, "_preview_decimated", None)
    if cached is not None:
        return cached
    if sp.tris is not None and len(sp.tris) > max_tris:
        res = mp.decimate_preview(sp.verts, sp.tris, max_tris=max_tris)
    else:
        res = (sp.verts, [] if sp.tris is None else sp.tris)
    try:
        sp._preview_decimated = res
    except Exception:
        pass
    return res


def _transform_preview_verts(verts, xf):
    np = mp._try_numpy()
    if np is not None and len(verts) > 0:
        V = np.asarray(verts, dtype=np.float32)
        return mp._apply_xf_np(V, xf, np)
    return asm._transform_pts(verts, xf)


def _bounds_of_verts(verts):
    if hasattr(verts, "shape") and len(verts) > 0:
        lo = verts.min(axis=0)
        hi = verts.max(axis=0)
        return (float(lo[0]), float(hi[0]), float(lo[1]), float(hi[1]), float(lo[2]), float(hi[2]))
    xs = [v[0] for v in verts]
    ys = [v[1] for v in verts]
    zs = [v[2] for v in verts]
    return (min(xs), max(xs), min(ys), max(ys), min(zs), max(zs))


def _collect_world_parts(stage) -> tuple[list[dict], list[str], float]:
    lay = stage._layout
    parts: list[dict] = []
    max_z = 24.0
    if stage._multi is not None:
        cfg = (
            stage._active_cfg()
            if hasattr(stage, "_active_cfg")
            else stage._multi._active_cfg(getattr(lay, "h2c", False))
        )
        colours = list(cfg.get("filament_colour") or ["#D8DEE9"])
        comp_xfs = stage._multi._comp_xfs
        core_ext = getattr(lay, "core_extruder", None)
        veneer_mm = float(getattr(lay, "veneer_mm", 0.8))

        if lay.mode == "assemble":
            for idx, bxf in enumerate(lay.xfs):
                for sp, cxf in lay.comp_xfs:
                    wxf = pf.compose(cxf, bxf)
                    src_v, tris = _decimated_subpart(sp)
                    verts = _transform_preview_verts(src_v, wxf)
                    if len(verts) == 0:
                        continue
                    bounds = _bounds_of_verts(verts)
                    max_z = max(max_z, bounds[5])
                    if len(tris) == 0:
                        verts, tris = _box_from_bounds(*bounds)
                    ext = asm.resolve_part_extruder(sp, comp_xfs, lay.base_extruder, colours)
                    c_hex = _slot_hex(colours, core_ext) if (core_ext and str(core_ext) != str(ext)) else None
                    parts.append({
                        "verts": verts, "tris": tris, "bounds": bounds,
                        "hex": _slot_hex(colours, ext), "core_hex": c_hex,
                        "veneer_mm": veneer_mm, "label": f"Assembled #{idx + 1}" if sp == lay.comp_xfs[-1][0] else "",
                        "slices_25d": None,
                    })
        else:
            by_oid: dict[str, list[asm.SubPart]] = {}
            for sp in stage._multi.subparts:
                by_oid.setdefault(sp.parent_oid, []).append(sp)
            for oid, name, xf in lay.packed:
                sps = by_oid.get(oid, [])
                for i_sp, sp in enumerate(sps):
                    wxf = pf.compose(sp.comp_xf, xf)
                    src_v, tris = _decimated_subpart(sp)
                    verts = _transform_preview_verts(src_v, wxf)
                    if len(verts) == 0:
                        continue
                    bounds = _bounds_of_verts(verts)
                    max_z = max(max_z, bounds[5])
                    if len(tris) == 0:
                        verts, tris = _box_from_bounds(*bounds)
                    ext = asm.resolve_part_extruder(sp, comp_xfs, lay.base_extruder, colours)
                    c_hex = _slot_hex(colours, core_ext) if (core_ext and str(core_ext) != str(ext)) else None
                    short = (name if len(sps) > 1 else sp.name).split("-")[-1].strip()[:16]
                    parts.append({
                        "verts": verts, "tris": tris, "bounds": bounds,
                        "hex": _slot_hex(colours, ext), "core_hex": c_hex,
                        "veneer_mm": veneer_mm, "label": short if i_sp == len(sps) - 1 else "",
                        "slices_25d": None,
                    })
        return parts, colours, max_z

    if stage._plan is not None:
        plan = stage._plan
        cfg = stage._active_cfg() if hasattr(stage, "_active_cfg") else plan.cfg
        colours = list(cfg.get("filament_colour") or [ACCENT])
        core_ext = getattr(lay, "core_extruder", None)
        veneer_mm = float(getattr(lay, "veneer_mm", 0.8))
        rotate = float(getattr(stage, "_rotate", 0.0))
        xfs = list(getattr(lay, "xfs", []))
        # Budget preview triangles per copy so multi-copy grids stay 60 FPS
        max_tris_copy = max(900, min(3200, 12000 // max(1, len(xfs))))
        if hasattr(plan, "preview_mesh"):
            pv, ptris = plan.preview_mesh(max_tris=3200)
            if len(ptris) > max_tris_copy:
                pv, ptris = mp.decimate_preview(pv, ptris, max_tris=max_tris_copy)
        else:
            pv, ptris = mp.decimate_preview(plan.points, getattr(plan, "tris", []), max_tris=max_tris_copy)

        # IMPORTANT: plan.points / pv are ALREADY in plan.lin space!
        # Apply ONLY rot_z(rotate) here, then add each copy's translation (xf[9], xf[10], xf[11]).
        rot_xf = pf.rot_z(rotate) if rotate else pf.IDENT
        pv_rot = _transform_preview_verts(pv, rot_xf) if len(pv) > 0 else pv
        b = plan.box(rotate) if hasattr(plan, "box") else (0.0, lay.part[0], 0.0, lay.part[1], 0.0)
        h_part = plan.z_height() if hasattr(plan, "z_height") else 12.0
        base_slices = plan.preview_slices_25d(rotate, n_layers=10) if hasattr(plan, "preview_slices_25d") else None
        np = mp._try_numpy()

        for idx, xf in enumerate(xfs):
            tx, ty, tz = float(xf[9]), float(xf[10]), float(xf[11])
            bounds = (tx + b[0], tx + b[1], ty + b[2], ty + b[3], 0.0, h_part)
            max_z = max(max_z, h_part)
            if len(ptris) > 0 and len(pv_rot) >= 3:
                if np is not None and hasattr(pv_rot, "shape"):
                    verts = pv_rot + np.array([tx, ty, tz], dtype=np.float32)
                else:
                    verts = [(v[0] + tx, v[1] + ty, v[2] + tz) for v in pv_rot]
                tris = ptris
            else:
                verts, tris = _box_from_bounds(*bounds)
            c_hex = _slot_hex(colours, core_ext) if (core_ext and str(core_ext) != "1") else None
            parts.append({
                "verts": verts, "tris": tris, "bounds": bounds,
                "hex": _slot_hex(colours, "1"), "core_hex": c_hex,
                "veneer_mm": veneer_mm, "label": f"#{idx + 1}",
                "slices_25d": base_slices,
                "slice_offset": (tx, ty),
            })
        return parts, colours, max_z
    return [], [], max_z


def _shade(base_hex: str, nx: float, ny: float, nz: float, alpha: int = 255) -> QColor:
    c = QColor(base_hex)
    dot = abs(nx * -0.42 + ny * -0.56 + nz * 0.71)
    k = 0.54 + 0.52 * dot
    return QColor(
        min(255, int(c.red() * k)),
        min(255, int(c.green() * k)),
        min(255, int(c.blue() * k)),
        alpha,
    )


def draw_stage_3d(stage, p: QPainter, bed_w: float, bed_d: float):
    parts, _colours, max_z = _collect_world_parts(stage)
    cam = Camera3D(stage.width(), stage.height(), bed_w, bed_d, max_z,
                   stage._yaw, stage._pitch, stage._zoom)
    _draw_plate_3d(stage, p, cam, bed_w, bed_d)

    # 3D Prime tower prism
    trect = getattr(stage._layout, "tower", None)
    if trect:
        tx0, ty0, tx1, ty1 = trect
        tz1 = min(max_z, 45.0)
        t_verts, t_tris = _box_from_bounds(tx0, tx1, ty0, ty1, 0.0, tz1)
        p.setPen(QPen(QColor(ACCENT), 1.0, Qt.PenStyle.DashLine))
        p.setBrush(QColor(233, 182, 93, 46))
        for i0, i1, i2 in t_tris[:6]:
            p.drawPolygon(QPolygonF([cam.pt(*t_verts[i0]), cam.pt(*t_verts[i1]), cam.pt(*t_verts[i2])]))

    draw_list: list[tuple[float, QPolygonF, QColor, QColor | None]] = []
    for item in parts:
        draw_list.extend(mp.render_mesh_tris_3d(
            p, cam, item["verts"], item["tris"], item["hex"],
            core_hex=item["core_hex"], veneer_mm=item["veneer_mm"], bounds=item["bounds"],
        ))

    draw_list.sort(key=lambda t: t[0], reverse=True)
    p.setPen(Qt.PenStyle.NoPen)
    for _depth, poly, fill_col, edge_col in draw_list:
        if edge_col is not None:
            edge = QColor(edge_col)
            edge.setAlpha(65)
            p.setPen(QPen(edge, 0.5))
        else:
            p.setPen(QPen(fill_col, 0.35))
        p.setBrush(fill_col)
        p.drawPolygon(poly)
    p.setBrush(Qt.BrushStyle.NoBrush)

    # Floating labels & 3D orbit hint
    lbl_font = QFont(".AppleSystemUIFont", 8, QFont.Weight.Bold)
    lbl_fm = QFontMetricsF(lbl_font)
    p.setFont(lbl_font)
    for item in parts:
        lbl = item["label"]
        if not lbl:
            continue
        x0, x1, y0, y1, _z0, z1 = item["bounds"]
        top_pt = cam.pt((x0 + x1) * 0.5, (y0 + y1) * 0.5, z1 + 5.0)
        pw_lbl = max(34.0, lbl_fm.horizontalAdvance(lbl) + 14.0)
        pill = QRectF(top_pt.x() - pw_lbl * 0.5, top_pt.y() - 9, pw_lbl, 17)
        p.setBrush(QColor(24, 26, 31, 210))
        p.setPen(QPen(QColor(theme.ACCENT_HI), 1.0))
        p.drawRoundedRect(pill, 4.0, 4.0)
        p.setPen(QColor("#ffffff"))
        p.drawText(pill, Qt.AlignmentFlag.AlignCenter, lbl)
    p.setBrush(Qt.BrushStyle.NoBrush)

    _draw_footer_pill(stage, p, "3D View · Drag to orbit · Scroll to zoom · Double-click to reset")


def draw_stage_25d(stage, p: QPainter, bed_w: float, bed_d: float):
    """Oblique 2.5D real horizontal mesh slice contours + core/veneer cutaway."""
    parts, _colours, max_z = _collect_world_parts(stage)
    cam = Camera3D(stage.width(), stage.height(), bed_w, bed_d, max_z,
                   stage._yaw * 0.35 - 12.0, 52.0, stage._zoom)
    _draw_plate_3d(stage, p, cam, bed_w, bed_d)

    parts_sorted = sorted(parts, key=lambda it: (it["bounds"][4], -(it["bounds"][2] + it["bounds"][3])))
    for item in parts_sorted:
        x0, x1, y0, y1, z0, z1 = item["bounds"]
        dz = max(1.5, z1 - z0)
        veneer = item["veneer_mm"]
        base_col = QColor(item["hex"])
        has_core = bool(item["core_hex"]) and min(x1 - x0, y1 - y0) >= max(3.2, veneer * 3.5)

        slices = item.get("slices_25d")
        ox, oy = item.get("slice_offset", (0.0, 0.0))
        if slices is None and len(item["tris"]) > 0 and len(item["verts"]) >= 3:
            slices = mp.compute_25d_slices(item["verts"], item["tris"], n_layers=10)
            ox, oy = (0.0, 0.0)

        if slices:
            # Ground footprint tint so each part's base sits visibly on Z=0
            base_poly = QPolygonF([cam.pt(x0, y0, z0), cam.pt(x1, y0, z0),
                                   cam.pt(x1, y1, z0), cam.pt(x0, y1, z0)])
            p.setPen(QPen(QColor("#383c44"), 0.8, Qt.PenStyle.DashLine))
            p.setBrush(QColor(base_col.red(), base_col.green(), base_col.blue(), 26))
            p.drawPolygon(base_poly)
            p.setBrush(Qt.BrushStyle.NoBrush)

            total = len(slices)
            for idx, (zk, segs) in enumerate(slices):
                alpha = 135 + int(120 * (idx + 1) / max(1, total))
                c = QColor(base_col.lighter(115) if idx == total - 1 else base_col)
                c.setAlpha(alpha)
                p.setPen(QPen(c, 1.45 if idx == total - 1 else 1.1))
                for seg in segs.tolist():
                    p.drawLine(
                        cam.pt(seg[0][0] + ox, seg[0][1] + oy, zk),
                        cam.pt(seg[1][0] + ox, seg[1][1] + oy, zk),
                    )
            if has_core:
                cx, cy = (x0 + x1) * 0.5, (y0 + y1) * 0.5
                inset = min((x1 - x0) * 0.24, (y1 - y0) * 0.24, max(2.2, veneer * 2.8))
                ix0, ix1, iy0, iy1 = x0 + inset, x1 - inset, y0 + inset, y1 - inset
                z_mid = (z0 + z1) * 0.55
                inner_poly = QPolygonF([cam.pt(ix0, iy0, z_mid), cam.pt(ix1, iy0, z_mid),
                                        cam.pt(ix1, iy1, z_mid), cam.pt(ix0, iy1, z_mid)])
                p.setPen(QPen(QColor(ACCENT), 1.1, Qt.PenStyle.DashLine))
                p.setBrush(QColor(21, 23, 28, 130))
                p.drawPolygon(inner_poly)
                p.setBrush(Qt.BrushStyle.NoBrush)
        else:
            n_layers = 8
            for k in range(n_layers):
                zk = z0 + dz * (k / max(1, n_layers - 1))
                poly = QPolygonF([cam.pt(x0, y0, zk), cam.pt(x1, y0, zk),
                                  cam.pt(x1, y1, zk), cam.pt(x0, y1, zk)])
                layer_col = QColor(base_col)
                layer_col.setAlpha(155 if k < n_layers - 1 else 235)
                p.setPen(QPen(QColor("#181a1f"), 1.0))
                p.setBrush(layer_col)
                p.drawPolygon(poly)

        lbl = item["label"]
        if lbl:
            top_pt = cam.pt((x0 + x1) * 0.5, (y0 + y1) * 0.5, z1 + 4.0)
            pill = QRectF(top_pt.x() - 28, top_pt.y() - 9, 56, 16)
            p.setBrush(QColor(24, 26, 31, 200))
            p.setPen(QPen(QColor(theme.ACCENT_HI), 0.9))
            p.drawRoundedRect(pill, 3.0, 3.0)
            p.setFont(QFont(".AppleSystemUIFont", 8, QFont.Weight.Bold))
            p.setPen(QColor("#ffffff"))
            p.drawText(pill, Qt.AlignmentFlag.AlignCenter, lbl)
            p.setBrush(Qt.BrushStyle.NoBrush)

    p.setBrush(Qt.BrushStyle.NoBrush)
    _draw_footer_pill(stage, p, "2.5D Slice Contours · Real Z-plane cross-sections · Drag to orbit")


def _draw_footer_pill(stage, p: QPainter, text: str):
    rect = QRectF(stage.width() - 418, stage.height() - 30, 404, 22)
    p.save()
    p.setBrush(QColor(24, 26, 31, 215))
    p.setPen(QPen(QColor("#3e424a"), 1.0))
    p.drawRoundedRect(rect, 4.0, 4.0)
    p.setFont(QFont(".AppleSystemUIFont", 9))
    p.setPen(QColor(TEXT_MUTED))
    p.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
    p.restore()
