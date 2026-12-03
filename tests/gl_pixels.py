"""Run by test_opengl_version.py in an environment whose OpenGL is held at a version: a NovaGL window is
given pictures of one colour, as yuv420p and as nv12, and says what colour its framebuffer holds.

    python tests/gl_pixels.py  ->  lines "FORMAT R G B",
                                   "buffer same" (a picture with a pattern, uploaded through a pixel buffer, is
                                   drawn as the one uploaded from memory; "buffer skipped" on OpenGL 2.x),
                                   "lines same" (an RGBA picture in lines longer than itself is drawn as the
                                   one in lines of its own length) and
                                   "GL VERSION legacy=BOOL vaos=BOOL mipmaps=BOOL alpha=BITS swap=INTERVAL unpack=BOOL"

GL_PIXELS_NO_VAO=1: as on a driver whose OpenGL 2.x has no vertex array objects.
"""
import faulthandler
import os
import sys
import time

# a run that hangs says where, and ends (one did for 120 s without a line: an X server that was starting anew)
faulthandler.dump_traceback_later(60, exit=True)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import av                                                    # noqa: E402
import numpy as np                                           # noqa: E402
from PySide6.QtGui import QGuiApplication                    # noqa: E402

app = QGuiApplication(sys.argv[:1])
# as nova.py: PyOpenGL has to use the context API of the window Qt makes (it guesses EGL in a Wayland login,
# also for an XWayland window, whose context is GLX)
if app.platformName().startswith("wayland"):
    os.environ.setdefault("PYOPENGL_PLATFORM", "egl")
elif app.platformName() == "xcb":
    os.environ.setdefault("PYOPENGL_PLATFORM", "egl" if os.environ.get("QT_XCB_GL_INTEGRATION", "") == "xcb_egl" else "glx")

import novagl                                                # noqa: E402
from dispframe import DisplayFrame                           # noqa: E402
from test_gui_window import FakeCore                         # noqa: E402

if os.environ.get("GL_PIXELS_NO_VAO"):                      # a 2.x driver without vertex array objects
    _extensions = novagl.glGetString
    novagl.glGetString = lambda name: _extensions(name).replace(b"GL_ARB_vertex_array_object", b"GL_x") \
        if name == novagl.GL_EXTENSIONS else _extensions(name)

have = novagl.opengl_offered()
if have is not None:
    sys.exit(f"no context for --opengl here: {have}")
class Probe(novagl.NovaGL):
    """The window, with the colour in the middle of what it has just drawn (the framebuffer can only be
    read inside paintGL: after the buffers are swapped the back buffer holds nothing in particular)."""
    seen = None

    img = None

    def paintGL(self):
        super().paintGL()
        img = self.img = self.grabFramebuffer()
        c = img.pixelColor(img.width() // 2, img.height() // 2)
        self.seen = (c.red(), c.green(), c.blue())


core = FakeCore("gl_pixels")
core.w, core.h = 320, 180
w = Probe(core, geometry="0,0,320,180")
w.show()
for _ in range(20):
    app.processEvents()
RGB = (200, 60, 30)
for fmt in ("yuv420p", "nv12"):
    rgb = av.VideoFrame.from_ndarray(np.full((180, 320, 3), RGB, np.uint8), format="rgb24")
    frame = rgb.reformat(format=fmt, dst_colorspace="ITU601", dst_color_range="MPEG")
    w.frame_q.append(DisplayFrame.from_av_frame(frame))
    w.update_img()                                           # as the worker's signal does
    w.seen = None
    deadline = time.monotonic() + 5
    while w.seen is None and time.monotonic() < deadline:    # the paint comes with the next frame of the screen
        app.processEvents()
        time.sleep(0.01)
    if w.seen is None or w._gl_failures:
        sys.exit(f"{fmt}: nothing was drawn (exposed {w.isExposed()}, failures {w._gl_failures})")
    print(fmt, *w.seen, flush=True)


def drawn(df):
    """The framebuffer after the window was given `df`."""
    w.frame_q.append(df)
    w.update_img()
    w.seen = None
    deadline = time.monotonic() + 5
    while w.seen is None and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    if w.seen is None or w._gl_failures:
        sys.exit(f"pattern: nothing was drawn (failures {w._gl_failures})")
    return w.img.convertToFormat(w.img.Format.Format_RGBA8888)


def pattern(kind, seed):
    """A picture no row of which is like another, 300 wide: its lines are longer in memory than the picture."""
    rng = np.random.default_rng(seed)
    img = rng.integers(0, 255, (180, 300, 3), dtype=np.uint8)
    img[:, :, 0] = np.linspace(0, 255, 300, dtype=np.uint8)[None, :]
    img[:, :, 1] = np.linspace(0, 255, 180, dtype=np.uint8)[:, None]
    if kind in ("rgba", "rgba lines"):
        rgba = np.dstack([img, np.full((180, 300), 255, np.uint8)])
        if kind == "rgba":
            return DisplayFrame.from_rgba_array(rgba)
        lines = rng.integers(0, 255, (180, 320, 4), dtype=np.uint8)     # what lies past the picture is not the picture's
        lines[:, :300] = rgba
        return DisplayFrame.from_rgba_array(lines, 300)
    frame = av.VideoFrame.from_ndarray(img, format="rgb24").reformat(format=kind, dst_colorspace="ITU601", dst_color_range="MPEG")
    return DisplayFrame.from_av_frame(frame)


if w.legacy:
    print("buffer skipped", flush=True)
else:
    was, differ = w.unpack, []
    for kind in ("yuv420p", "nv12", "rgba"):
        shots = {}
        for through_buffer in (False, True):
            w.unpack = through_buffer
            drawn(pattern(kind, 1))                          # gives the textures their size
            shots[through_buffer] = drawn(pattern(kind, 2))  # ... and this one fills them
        a, b = shots[False], shots[True]
        plain = len({a.pixel(x, y) for x in range(0, a.width(), 16) for y in range(0, a.height(), 16)}) < 8
        if a != b or plain:
            differ.append(kind + (" (nothing but one colour)" if plain else ""))
    w.unpack = was
    print("buffer", "same" if not differ else "differs: " + ", ".join(differ), flush=True)
# a picture converted inside a wider one comes in the lines it was converted in (dispframe.rgba_lines): what
# lies past its width in them is not drawn, whether the texture is allocated with such a picture or filled with it
was, differ = w.unpack, []
for through_buffer in ((False,) if w.legacy else (False, True)):
    w.unpack = through_buffer
    drawn(pattern("rgba", 1))
    exact = drawn(pattern("rgba", 2))
    for allocated_with_it in (True, False):
        if allocated_with_it:
            w.texture_cache.pop(w.video_texture, None)
        else:
            drawn(pattern("rgba lines", 1))
        if drawn(pattern("rgba lines", 2)) != exact:
            differ.append(("through a buffer" if through_buffer else "from memory") + (", a new texture" if allocated_with_it else ""))
w.unpack = was
print("lines", "same" if not differ else "differ: " + "; ".join(differ), flush=True)
print("GL", ".".join(map(str, w.format().version())), f"legacy={w.legacy} vaos={w.vaos} mipmaps={w.mipmaps} "
      f"alpha={w.requestedFormat().alphaBufferSize()} swap={w.requestedFormat().swapInterval()} unpack={w.unpack}", flush=True)
w.is_running = False
os._exit(0)
