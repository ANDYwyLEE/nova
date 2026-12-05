"""Shared fixtures. Tests run against the checkout directly (no package install)."""
import os
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
# Never a real display, on CI runners or in a desktop session: a session can export QT_QPA_PLATFORM itself
# (Xfce's Wayland session sets wayland), and setdefault then put the GUI tests' windows on the screen.
os.environ["QT_QPA_PLATFORM"] = "offscreen"
# A test that records or streams does not hold the machine it runs on awake (awake.py); the tests of that
# module take the variable out again.
os.environ["NOVA_KEEP_AWAKE"] = "0"

# Window settings (geometry/zoom per camera) must never reach the user's real Nova.conf: on Linux
# QSettings follows XDG_CONFIG_HOME, elsewhere the ini format below is pointed at a temp dir.
SETTINGS_DIR = tempfile.mkdtemp(prefix="nova-test-settings-")
os.environ["XDG_CONFIG_HOME"] = SETTINGS_DIR
try:
    from PySide6.QtCore import QSettings
    QSettings.setDefaultFormat(QSettings.IniFormat)
    for fmt in (QSettings.IniFormat, QSettings.NativeFormat):
        QSettings.setPath(fmt, QSettings.UserScope, SETTINGS_DIR)
except ImportError:                                       # pragma: no cover
    pass


@pytest.fixture(autouse=True)
def _no_gpus_of_this_machine(monkeypatch):
    """What sits on the PCI bus of the machine the tests run on is not theirs to go by: on a PC whose
    NVIDIA card had no kernel driver (a new mainboard that did not hold the module's key), every test
    that lets a stand-in cuda decoder fail was answered with that machine's trouble.  util.pci_gpus()
    finds nothing here, unless a test gives it a tree of its own or puts cards there itself; the same for
    a Windows PC's (util.windows_gpus.real is the function itself)."""
    import util
    real = util.pci_gpus
    monkeypatch.setattr(util, "pci_gpus", lambda root=None: real(root) if root else [])
    none = lambda: []                                      # noqa: E731
    none.real = util.windows_gpus
    monkeypatch.setattr(util, "windows_gpus", none)


@pytest.fixture(scope="session")
def test_clip(tmp_path_factory):
    """A 3 s, 320x180, 25 fps H.264 clip written with PyAV, so no ffmpeg binary is needed."""
    import av
    import numpy as np

    path = tmp_path_factory.mktemp("media") / "clip.mp4"
    with av.open(str(path), "w") as out:
        v = out.add_stream("libx264", rate=25)
        v.width, v.height, v.pix_fmt = 320, 180, "yuv420p"
        v.codec_context.options = {"preset": "ultrafast", "tune": "zerolatency"}
        for i in range(75):
            img = np.zeros((180, 320, 3), dtype=np.uint8)
            img[:, :, 0] = np.linspace(0, 255, 320, dtype=np.uint8)[None, :]
            img[:, :, 1] = (i * 3) % 256
            img[:, (i * 4) % 320:(i * 4) % 320 + 8, :] = 255          # a moving bar
            frame = av.VideoFrame.from_ndarray(img, format="rgb24")
            frame.pts = i
            for pkt in v.encode(frame):
                out.mux(pkt)
        for pkt in v.encode(None):
            out.mux(pkt)
    return path
