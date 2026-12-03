"""A decoded frame handed from VideoWorker to the GUI thread: the planes the OpenGL renderer uploads as
they are, or an RGBA image for QPainter."""
import av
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
# arm64 has a routine of its own for nv12 as it has for planar 4:2:0, and takes either only for a picture whose
# width is a multiple of 16 and whose height is even (libswscale/aarch64/swscale_unscaled.c); for p010le it has
# none.  On GitHub's ARM runners (a Neoverse N2, and an Apple M1 with the same picture of it; December 2026),
# milliseconds for 1080p: nv12 0.97 directly, where planar takes 0.93, so that stays direct; nv12 1928 wide 5.9
# through the general scaler and 1.6 through planar; p010le 7.1 against 4.6.
THROUGH_PLANAR = ("nv12", "p010le")

# The planar routine writes a line eight pixels at a time (sixteen with AVX2): the width rounded up to eight
# where the line of the RGBA picture has room for that, and rounded DOWN where it has not
# (libswscale/x86/yuv2rgb.c, YUV2RGB_LOOP).  PyAV gives the RGBA picture lines that end with the width rounded up
# to four pixels, so a width that is no multiple of 8 has no such room: on the machines here, all with AVX2, a
# width 1 to 4 more than a multiple of 16 lost that many columns at its right edge (322, 642, 1281 wide; not
# 426 or 1916, whose last pixels the sixteen-at-a-time loop writes past the count it was given).  Whatever the
# memory held was shown there, and saved in a snapshot.  Every camera here is a multiple of 8 wide.
# A picture of such a width is copied into one of the next multiple of 16 first: 0.1 ms more for 1080p on the
# development machine, and the pixels are the ones the routine gives the same samples anyway.  The columns
# added stay at the ends of its lines and are not shown (rgba_lines).
# PyAV's master allocates that picture with FFmpeg's own alignment since its commit afa8b88c (2026-10-22, for its
# issue 2431; built and tried: every width comes out whole): with a release that has it, 19.0.2 has not, this copy
# is no longer needed on x86.
# On arm64 the copy is made for every width that is no multiple of 16, the only widths the routine is taken for
# there.  What converts the others takes 3.9 ms for a picture 1928 wide on a Raspberry Pi 5 (the routine, with
# the copy, 2.7) and 0.93 on an Apple M6 (0.28), is up to 3 levels of 255 off the routine's picture, and leaves
# the last column of an odd width unwritten.
EIGHT_AT_A_TIME = ("yuv420p", "yuvj420p", "yuv422p", "yuvj422p", "yuva420p")
WIDTH_STEP = 8 if X86 else 16


def through_planar(frame):
    """Is this picture taken apart into planes before it becomes RGBA?  Where FFmpeg has no routine of its own
    for it: nv12 and p010le on x86; on arm64 p010le, and nv12 at a width its routine is not taken for."""
    name = frame.format.name
    return name in THROUGH_PLANAR and (X86 or name != "nv12" or frame.width % WIDTH_STEP != 0)


def _widened(frame, width):
    """The picture in a frame `width` wide.  What lies right of the picture there is whatever lay beside it in
    its own memory, or nothing that was written: those columns never reach a window."""
    wide = av.VideoFrame(width, frame.height, frame.format.name)
    for src, dst in zip(frame.planes, wide.planes):
        n = min(src.line_size, dst.line_size)
        np.frombuffer(dst, np.uint8).reshape(dst.height, dst.line_size)[:, :n] = \
            np.frombuffer(src, np.uint8).reshape(src.height, src.line_size)[:, :n]
    wide.colorspace, wide.color_range = frame.colorspace, frame.color_range
    return wide


def rgba_lines(frame):
    """The decoded picture as lines of RGBA, converted on the thread that asks (util.CONV_THREADS): an array
    (height, W, 4) and the picture's width.  W is that width, or the next multiple of 16 for a picture that was
    converted inside one that wide: its lines are handed on as they are, the added columns at their ends, to
    what can take lines longer than the picture (a QImage, an upload to a texture).
    Cutting them off is a copy of the whole picture, and on a small board it cost as much as the conversion: of
    the 4.8 ms a 1928x1080 picture took on a Raspberry Pi 5, 2.1 were the routine and 1.9 that copy, which made
    the way inside a wider picture slower there than the one it had replaced (3.9 ms; December 2026)."""
    if through_planar(frame):
        frame = frame.reformat(format="yuv420p", threads=CONV_THREADS)
    w = frame.width
    if w % WIDTH_STEP and frame.format.name in EIGHT_AT_A_TIME:
        frame = _widened(frame, (w + 15) & ~15)
    return frame.to_ndarray(format="rgba", threads=CONV_THREADS), w


def rgba_array(frame):
    """The decoded picture as an RGBA array of its own size (height, width, 4)."""
    lines, w = rgba_lines(frame)
    if lines.shape[1] == w:
        return lines
    h = lines.shape[0]
    rgba = np.empty((h, w, 4), np.uint8)
    rgba.reshape(h, w * 4)[:] = lines.reshape(h, -1)[:, :w * 4]         # line by line: a copy of [:, :w] goes pixel by pixel
    return rgba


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
            lines, w = rgba_lines(self.frame)
            lines = np.ascontiguousarray(lines)
            h, line = lines.shape[:2]
            self._cached_qimg = QImage(lines.data, w, h, line * 4, QImage.Format_RGBA8888).copy()
        return self._cached_qimg

    @staticmethod
    def from_rgba_array(rgba: np.ndarray, width=None) -> "DisplayFrame":
        """`width`: the picture's, where the array's lines are longer than the picture (rgba_lines)."""
        rgba = np.ascontiguousarray(rgba)
        h, line = rgba.shape[:2]
        w = line if width is None else width
        qimg = QImage(rgba.data, w, h, line * 4, QImage.Format_RGBA8888)
        # No .copy(): the ndarray is kept alive in `buf` for as long as the QImage lives.
        return DisplayFrame("rgba", w, h, qimg=qimg, buf=rgba)

    @staticmethod
    def from_av_frame(frame) -> "DisplayFrame":
        return DisplayFrame("yuv", frame.width, frame.height, frame=frame)
