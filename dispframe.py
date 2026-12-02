"""A decoded frame handed from VideoWorker to the GUI thread: the planes the OpenGL renderer uploads as
they are, or an RGBA image for QPainter."""
import numpy as np
from PySide6.QtGui import QImage

from util import CONV_THREADS, X86

# What a GPU's decoder hands out (brightness in one plane, both colours in another: nv12, and p010le for 10 bits)
# has no routine of its own to RGBA in FFmpeg's scaler on x86, as planar 4:2:0 has: such a picture went through
# the general scaler, 2.1 to 8.0 ms for 1080p where a software decoder's takes 0.4 to 1.5 (three x86 machines of
# 2019 to 2022, December 2026), and a window without --opengl cost more with --accel than without it.  Taken
# apart into planes first, a plain copy, it takes 0.5 to 1.9 ms and gives the very RGBA the software decoder's
# picture of the same samples gives.  The general scaler spreads the colours over the pixels between two
# samples and the planar routine repeats each sample, so edges between two colours differ by a few levels of
# 255 from before (under 1 % of the pixels by more than 8 in the most colourful picture tried).
# Not on arm64: FFmpeg has a routine of its own for nv12 there (util.CONV_THREADS), and nothing was measured.
# Not at a width that is no multiple of 8: the planar routine writes eight pixels at a time and leaves the
# last ones of such a line unwritten where the line's memory ends with them (642 wide: two columns).
THROUGH_PLANAR = ("nv12", "p010le") if X86 else ()


def through_planar(frame):
    return frame.format.name in THROUGH_PLANAR and frame.width % 8 == 0


def rgba_array(frame):
    """The decoded picture as an RGBA array, converted on the thread that asks (util.CONV_THREADS)."""
    if through_planar(frame):
        frame = frame.reformat(format="yuv420p", threads=CONV_THREADS)
    return frame.to_ndarray(format="rgba", threads=CONV_THREADS)


# Formats the OpenGL renderer can upload directly (no CPU colour conversion).
GL_DIRECT_FORMATS = ("nv12", "yuv420p", "yuvj420p")


class DisplayFrame:
    """kind == 'rgba': qimg is a QImage (RGBA8888) backed by `buf`.
       kind == 'yuv' : frame is an av.VideoFrame in one of GL_DIRECT_FORMATS."""
    __slots__ = ("kind", "qimg", "frame", "width", "height", "buf", "_cached_qimg")

    def __init__(self, kind, width, height, qimg=None, frame=None, buf=None):
        self.kind = kind
        self.width = width
        self.height = height
        self.qimg = qimg
        self.frame = frame
        self.buf = buf
        self._cached_qimg = None

    @property
    def pix_fmt(self):
        return self.frame.format.name if self.frame is not None else "rgba"

    def to_qimage(self) -> QImage:
        """RGBA QImage of the whole frame (used by snapshots and the QPainter fallback)."""
        if self.kind == "rgba":
            return self.qimg
        if self._cached_qimg is None:
            rgba = np.ascontiguousarray(rgba_array(self.frame))
            h, w = rgba.shape[:2]
            self._cached_qimg = QImage(rgba.data, w, h, w * 4, QImage.Format_RGBA8888).copy()
        return self._cached_qimg

    @staticmethod
    def from_rgba_array(rgba: np.ndarray) -> "DisplayFrame":
        rgba = np.ascontiguousarray(rgba)
        h, w = rgba.shape[:2]
        qimg = QImage(rgba.data, w, h, w * 4, QImage.Format_RGBA8888)
        # No .copy(): the ndarray is kept alive in `buf` for as long as the QImage lives.
        return DisplayFrame("rgba", w, h, qimg=qimg, buf=rgba)

    @staticmethod
    def from_av_frame(frame) -> "DisplayFrame":
        return DisplayFrame("yuv", frame.width, frame.height, frame=frame)
