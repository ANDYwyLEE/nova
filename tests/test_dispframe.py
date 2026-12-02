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
@pytest.mark.parametrize("size", [(320, 240), (1280, 720), (328, 242)])
def test_a_gpu_decoders_picture_becomes_what_the_software_decoders_does(fmt, size):
    """FFmpeg's scaler has a routine of its own from planar 4:2:0 to RGBA and, on x86, none from nv12 or p010le:
    1080p took it 6.0 ms where the planar picture takes 1.3 (an AMD Ryzen 5 3550H), and three windows without
    --opengl took 59, 52 and 27 % of a core with --accel vaapi where software decoding took 32, 29 and 13.
    Through planar 4:2:0 the picture takes 1.8 ms and is the software decoder's to the last bit, with its colour
    space and range; the direct way is a few levels off at edges between colours, which this picture of noise
    is full of."""
    from av.video.reformatter import Colorspace, ColorRange
    for space, levels in ((Colorspace.ITU709, ColorRange.MPEG), (Colorspace.ITU601, ColorRange.JPEG)):
        planar = _picture("yuv420p", *size)
        planar.colorspace, planar.color_range = space, levels
        handed_out = _as_a_gpu_decoder_hands_it_out(planar, fmt)
        rgba = dispframe.rgba_array(handed_out)
        assert rgba.shape == (size[1], size[0], 4)
        direct = handed_out.to_ndarray(format="rgba", threads=1)
        if util.X86:
            assert np.array_equal(rgba, planar.to_ndarray(format="rgba", threads=1)), (space, levels)
            assert not np.array_equal(rgba, direct), "this picture no longer tells the two ways apart"
        else:                           # arm64: FFmpeg's own routine for nv12, as before
            assert np.array_equal(rgba, direct)


@pytest.mark.skipif(not util.X86, reason="the way through planar 4:2:0 is x86's")
@pytest.mark.parametrize("width", [322, 642, 321, 854])
def test_a_width_that_is_no_multiple_of_eight_goes_the_direct_way(width):
    """The planar routine writes eight pixels at a time, and where the line's memory ends with the picture it
    leaves the last ones unwritten: a plain grey picture 642 wide came out with two columns of whatever the
    memory held (PyAV 19.0.2, FFmpeg 9.0.2; a software decoder's picture of such a width does so today).  The
    general scaler writes every pixel, so a GPU decoder's picture keeps going through it at such a width."""
    frame = av.VideoFrame(width, 240, "nv12")
    for plane, value in zip(frame.planes, (200, 128)):
        np.frombuffer(plane, np.uint8)[:] = value
    assert not dispframe.through_planar(frame)
    for _ in range(3):
        held = np.full((240, width + 64, 4), 77, np.uint8)        # what the memory may hold the next time
        del held
        rgba = dispframe.rgba_array(frame)
        assert (rgba == rgba[0, 0]).all(), f"columns {sorted(set(np.argwhere((rgba != rgba[0, 0]).any(axis=2))[:, 1].tolist()))} are not the picture's"
        assert rgba[0, 0, 3] == 255 and abs(int(rgba[0, 0, 0]) - 214) <= 2


def test_the_way_through_planar_is_for_x86():
    import platform
    assert util.X86 == (platform.machine().lower() in ("x86_64", "amd64", "i386", "i686", "x86"))
    assert dispframe.THROUGH_PLANAR == (("nv12", "p010le") if util.X86 else ())
    for fmt in ("yuv420p", "yuvj420p", "yuvj422p", "yuv444p"):          # these have their routines, or lose by it
        assert fmt not in dispframe.THROUGH_PLANAR
