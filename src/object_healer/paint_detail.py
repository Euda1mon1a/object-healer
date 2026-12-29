"""One bounded CPU renderer for settled paint views. Qt owns all presentation."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import logging
from threading import Event

from PyQt6.QtCore import QTimer

from .paint_surface import render


_RENDER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="paint-surface")
LOG = logging.getLogger(__name__)


class PaintDetail:
    def __init__(self, canvas):
        self.canvas = canvas
        self.timer = QTimer(canvas)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._step)
        self.key = self.args = self.stop = self.future = self.layer = None
        self.state = ""

    def clear(self):
        self.timer.stop()
        if self.stop:
            self.stop.set()
        if self.future:
            self.future.cancel()
        self.key = self.args = self.stop = self.future = self.layer = None
        self.state = ""

    def request(self, scene, cam, w, h, mode, colors, np):
        # A stale result can never become a new slot-picking map. The camera
        # is a fresh numeric object owned by this draw, independent of Qt.
        key = (id(scene), w, h, mode, cam.scale, cam.cy, cam.sy, cam.cp, cam.sp,
               cam.ox, cam.oy, cam.cx_bed, cam.cy_bed, cam.cz_bed)
        if key != self.key:
            self.clear()
            self.key = key
            self.stop = Event()
            self.args = (scene, cam, w, h, mode, colors, np)
            self.state = "Drawing all faces…"
            self.timer.start(65)
        return self.layer

    def _step(self):
        if self.args is None:
            return
        if self.future is None:
            self.future = _RENDER.submit(render, *self.args, detail=True, stop=self.stop)
        if not self.future.done():
            self.timer.start(25)
            return
        try:
            self.layer = self.future.result()
        except Exception:
            LOG.exception("Full paint preview failed")
            self.layer = None
        self.args = self.future = None
        self.state = "All faces" if self.layer is not None else "Simplified view"
        self.canvas.update()
