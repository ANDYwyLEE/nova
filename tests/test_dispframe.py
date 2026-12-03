"""The picture a window without --opengl shows: converted to RGBA on the CPU, once for every picture."""
import os

import av
import numpy as np
import pytest

import dispframe
import util


def _picture(fmt="yuv420p", width=1920, height=1080):
    frame = av.VideoFrame(width, height, fmt)
    rng = np.random.default_rng(1)
    for plane in frame.planes:
        np.frombuffer(plane, np.uint8)[:] = rng.integers(0, 255, plane.buffer_size, dtype=np.uint8)
    return frame


def _threads():
    return len(os.listdir("/proc/self/task"))


@pytest.mark.skipif(not os.path.isdir("/proc/self/task"), reason="counts this process's threads in /proc")
def test_a_picture_is_converted_on_the_thread_that_asks():
    """FFmpeg's scaler takes a thread per core for every picture unless it is told a number.  On a Raspberry
    Pi 5 that made 8.0 ms of CPU out of the 2.2 ms a 1080p picture needs, and no picture came sooner for it:
    a third of what a camera's window cost there."""
    frame = _picture()
    before = _threads()
    rgba = dispframe.rgba_array(frame)              # the scaler lives as long as the picture it was made for
    assert rgba.shape == (1080, 1920, 4)
    assert _threads() == before, "the conversion started threads of its own"
    assert util.CONV_THREADS == 1


def test_the_one_thread_gives_the_same_picture():
    """Compared with four threads, not with as many as PyAV takes by itself (one more than the cores): the
    scaler cuts the picture into that many strips, and FFmpeg 9.0.2's arm64 converter for nv12 gives every
    second row of a strip that begins on an odd row the colours of the wrong line.  An Apple M6 has 12 cores:
    13 strips of 19 rows, and 55 of this picture's 240 rows came out wrong there.  Four strips of 60 rows
    begin on even rows; one thread has no strips at all.  (FFmpeg 9.0.3 has it right: its ticket 24266.)"""
    for fmt in ("yuv420p", "yuvj420p", "nv12"):
        frame = _picture(fmt, 320, 240)
        four = frame.reformat(format="yuv420p", threads=4) if dispframe.through_planar(frame) else frame
        assert np.array_equal(dispframe.rgba_array(frame), four.to_ndarray(format="rgba", threads=4)), fmt
    shown = dispframe.DisplayFrame.from_av_frame(_picture("yuv420p", 320, 240)).to_qimage()
    assert (shown.width(), shown.height()) == (320, 240)


def _as_a_gpu_decoder_hands_it_out(planar, fmt="nv12"):
    """The samples of a planar 4:2:0 picture in the layout of a GPU's decoder: nv12, or p010le with each sample
    in the upper bits of 16."""
    w, h = planar.width, planar.height
    cw, ch = (w + 1) // 2, (h + 1) // 2
    kind, shift = (np.uint16, 8) if fmt == "p010le" else (np.uint8, 0)
    y, u, v = (np.frombuffer(p, np.uint8).reshape(rows, -1)[:, :cols].astype(kind) << shift
               for p, rows, cols in zip(planar.planes, (h, ch, ch), (w, cw, cw)))
    frame = av.VideoFrame(w, h, fmt)
    np.frombuffer(frame.planes[0], kind).reshape(h, -1)[:, :w] = y
    both = np.frombuffer(frame.planes[1], kind).reshape(ch, -1)
    both[:, 0:2 * cw:2], both[:, 1:2 * cw:2] = u, v
    frame.colorspace, frame.color_range = planar.colorspace, planar.color_range
    return frame


@pytest.mark.parametrize("fmt", ["nv12", "p010le"])
@pytest.mark.parametrize("size", [(320, 240), (1280, 720), (328, 242), (322, 242)])
def test_a_gpu_decoders_picture_becomes_what_the_software_decoders_does(fmt, size):
    """FFmpeg's scaler has a routine of its own from planar 4:2:0 to RGBA and, on x86, none from nv12 or p010le:
    1080p took it 6.0 ms where the planar picture takes 1.3 (an AMD Ryzen 5 3550H), and three windows without
    --opengl took 59, 52 and 27 % of a core with --accel vaapi where software decoding took 32, 29 and 13.
    Through planar 4:2:0 the picture takes 1.8 ms and is the software decoder's to the last bit, with its colour
    space and range; the direct way is a few levels off at edges between colours, which this picture of noise
    is full of.
    arm64 has a routine for nv12 too and takes it, like the planar one, only at a width that is a multiple of 16;
    for p010le it has none (GitHub's ARM runners, 1080p: nv12 0.97 ms directly; 1928 wide 5.9 ms directly and
    1.6 through planar; p010le 7.1 against 4.6).  There the picture is the software decoder's at every width as
    well: by the routine for nv12 where that is taken, through planar everywhere else."""
    from av.video.reformatter import Colorspace, ColorRange
    general_scaler = util.X86 or fmt == "p010le" or size[0] % 16 != 0       # what the direct way would be
    for space, levels in ((Colorspace.ITU709, ColorRange.MPEG), (Colorspace.ITU601, ColorRange.JPEG)):
        planar = _picture("yuv420p", *size)
        planar.colorspace, planar.color_range = space, levels
        handed_out = _as_a_gpu_decoder_hands_it_out(planar, fmt)
        assert dispframe.through_planar(handed_out) == general_scaler
        rgba = dispframe.rgba_array(handed_out)
        assert rgba.shape == (size[1], size[0], 4)
        assert np.array_equal(rgba, dispframe.rgba_array(planar)), (space, levels)
        direct = handed_out.to_ndarray(format="rgba", threads=1)
        if general_scaler:
            assert not np.array_equal(rgba, direct), "this picture no longer tells the two ways apart"
        else:
            assert np.array_equal(rgba, direct)


def _grey(fmt, width, height, level):
    frame = av.VideoFrame(width, height, fmt)
    for i, plane in enumerate(frame.planes):
        value = level if i == 0 else 128
        if fmt == "p010le":
            np.frombuffer(plane, np.uint16)[:] = value << 8
        else:
            np.frombuffer(plane, np.uint8)[:] = value
    return frame


@pytest.mark.parametrize("fmt", ["yuv420p", "yuvj420p", "yuvj422p", "nv12", "p010le"])
def test_every_pixel_of_a_line_is_written_at_any_width(fmt):
    """FFmpeg's planar routine on x86 writes a line eight pixels at a time (sixteen with AVX2), and rounds the
    width DOWN where the RGBA line has no room for the width rounded up (libswscale/x86/yuv2rgb.c).  PyAV 19.0.2
    gives that picture lines that end with the width rounded up to four pixels: on a CPU with AVX2 a width 1 to
    4 more than a multiple of 16 came out with that many columns of whatever the memory held (a plain grey
    picture 642 wide: two columns of the picture before it; found 2026-12-02).  The grey changes from one
    picture to the next here, so a pixel that is not written shows: against the conversion as it was, 20 of
    these widths fail on such a CPU."""
    wrong = {}
    for n, width in enumerate(list(range(2, 67)) + [322, 426, 641, 642, 643, 644, 645, 854, 1281, 1916]):
        if fmt in ("nv12", "p010le") and width % 2:
            continue                                    # a GPU's decoder hands out even widths
        for height in (16, 18):
            level = 40 + (n * 37 + height) % 180        # never the grey of a picture shortly before
            rgba = dispframe.rgba_array(_grey(fmt, width, height, level))
            assert rgba.shape == (height, width, 4)
            columns = np.flatnonzero((rgba != rgba[0, 0]).any(axis=(0, 2)))
            if len(columns) or rgba[0, 0, 3] != 255 or abs(int(rgba[0, 0, 0]) - level) > 40:
                wrong[(width, height)] = (columns.tolist()[:8], rgba[0, 0].tolist())
    assert not wrong


@pytest.mark.parametrize("fmt", ["yuv420p", "yuvj420p", "yuvj422p"])
@pytest.mark.parametrize("width", [321, 322, 323, 324, 325, 326, 327, 328])
def test_the_columns_added_for_the_planar_routine_change_nothing(fmt, width):
    """A width that is no multiple of 8 is converted as part of a picture of the next multiple of 16.  The
    pixels are the ones the same samples give at the left of a picture that wide.
    On arm64 that goes for every width that is no multiple of 16, 328 here: FFmpeg's routine is taken for no
    other width there, and what converts the picture in its place gave 93 % of these pixels a value up to 3
    levels off, in twice the time."""
    wide = _picture(fmt, 336, 240)
    narrow = av.VideoFrame(width, 240, fmt)
    for src, dst in zip(wide.planes, narrow.planes):
        n = min(src.line_size, dst.line_size)
        np.frombuffer(dst, np.uint8).reshape(dst.height, -1)[:, :n] = np.frombuffer(src, np.uint8).reshape(src.height, -1)[:, :n]
    assert np.array_equal(dispframe.rgba_array(narrow), wide.to_ndarray(format="rgba", threads=1)[:, :width])


def _pixels(qimg):
    """The RGBA bytes of a QImage, whatever the length of its lines."""
    w, h = qimg.width(), qimg.height()
    return np.frombuffer(qimg.constBits(), np.uint8).reshape(h, qimg.bytesPerLine())[:, :w * 4].reshape(h, w, 4)


@pytest.mark.parametrize("fmt", ["yuv420p", "yuvj420p", "nv12", "p010le"])
@pytest.mark.parametrize("width", [320, 322, 328, 642])
def test_a_window_gets_the_lines_as_they_were_converted(fmt, width):
    """A picture converted inside a wider one was cut to its own width before it went to the window: a copy of
    the whole picture, 1.9 ms of the 4.8 a 1928x1080 picture took on a Raspberry Pi 5, where the conversion
    itself took 2.1.  The window's image and a texture take lines longer than the picture, so they get the
    lines as they are; what is shown, and what a snapshot saves, are the pixels of the picture cut to its
    width."""
    frame = _picture(fmt, width, 240)
    exact = dispframe.rgba_array(frame)
    assert exact.shape == (240, width, 4)
    lines, w = dispframe.rgba_lines(frame)
    longer = width % dispframe.WIDTH_STEP != 0
    assert w == width and lines.shape == (240, (width + 15) & ~15 if longer else width, 4)
    shown = dispframe.DisplayFrame.from_rgba_array(lines, w)             # as the camera's thread hands it over
    assert (shown.width, shown.height, shown.qimg.width(), shown.qimg.height()) == (width, 240, width, 240)
    assert shown.qimg.bytesPerLine() == lines.shape[1] * 4
    assert np.array_equal(_pixels(shown.qimg), exact)
    saved = shown.to_qimage().copy()                                     # as a snapshot takes it
    assert saved.bytesPerLine() == width * 4 and np.array_equal(_pixels(saved), exact)
    kept = dispframe.DisplayFrame.from_av_frame(frame).to_qimage()       # a snapshot in a window with --opengl
    assert kept.bytesPerLine() == width * 4 and np.array_equal(_pixels(kept), exact)


def test_which_pictures_go_through_planar():
    """Those FFmpeg has no routine of its own for on this machine: nv12 and p010le on x86; on arm64 p010le, and
    nv12 at a width its routine is not taken for."""
    import platform
    assert util.X86 == (platform.machine().lower() in ("x86_64", "amd64", "i386", "i686", "x86"))
    assert dispframe.WIDTH_STEP == (8 if util.X86 else 16)
    for fmt, width, through in (("nv12", 1920, util.X86), ("nv12", 1928, True), ("nv12", 642, True),
                                ("p010le", 1920, True), ("p010le", 1928, True)):
        assert dispframe.through_planar(av.VideoFrame(width, 16, fmt)) == through, (fmt, width)
    for fmt in ("yuv420p", "yuvj420p", "yuvj422p", "yuv444p"):          # these have their routines, or lose by it
        assert not dispframe.through_planar(av.VideoFrame(1928, 16, fmt)), fmt
