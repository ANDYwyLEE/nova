"""AVWriter / EncoderManager behaviour that needs no camera: environment parsing, the probe lock."""
import logging
import os
import stat
import tempfile

import pytest
from filelock import Timeout          # by its own name: on Python 3.15 avwriter.Timeout can be a lazy import

import avwriter


@pytest.fixture
def fresh_manager(monkeypatch):
    """A new EncoderManager singleton for this test only."""
    monkeypatch.setattr(avwriter.EncoderManager, "_instance", None)
    yield avwriter.EncoderManager()


def test_bad_nova_timeout_falls_back_to_the_default_with_one_warning(monkeypatch, caplog):
    monkeypatch.setattr(avwriter, "_bad_timeout_warned", False)
    for good, us in (("5000000", 5_000_000), ("2.5e6", 2_500_000), ("", avwriter.NET_TIMEOUT_US)):
        monkeypatch.setenv("NOVA_TIMEOUT", good)
        assert avwriter._net_timeout_us() == us
    caplog.set_level(logging.WARNING)
    for bad in ("10s", "-1", "inf", "nan"):
        monkeypatch.setenv("NOVA_TIMEOUT", bad)
        assert avwriter._net_timeout_us() == avwriter.NET_TIMEOUT_US
        assert avwriter._net_timeouts("rtmp://host/live/key") == (30.0, 10.0)
    assert len([r for r in caplog.records if "NOVA_TIMEOUT" in r.getMessage()]) == 1


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX ownership checks")
def test_probe_lock_lives_in_a_private_place(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    os.mkdir(tmp_path / "run", 0o700)
    assert avwriter._encoder_lock_path() == str(tmp_path / "run" / "nova_encoder_init.lock")

    monkeypatch.delenv("XDG_RUNTIME_DIR")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    path = avwriter._encoder_lock_path()
    d = os.path.dirname(path)
    assert d == str(tmp_path / f"nova-{os.getuid()}")
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
    os.chmod(d, 0o777)                         # e.g. made by someone else for everyone: not used
    assert avwriter._encoder_lock_path() is None


def test_an_unusable_probe_lock_does_not_cost_the_hardware_encoder(monkeypatch, caplog, fresh_manager):
    attempts = []

    class BusyLock:
        def __init__(self, path, timeout):
            attempts.append(path)

        def acquire(self):
            raise Timeout(attempts[-1])

    monkeypatch.setattr(avwriter, "FileLock", BusyLock)
    monkeypatch.setattr(avwriter, "_encoder_lock_path", lambda: "/somewhere/nova_encoder_init.lock")
    monkeypatch.setattr(avwriter.EncoderManager, "_perform_hw_test", lambda self, *a: "h264_nvenc")
    caplog.set_level(logging.WARNING)
    assert fresh_manager.get_encoder("cuda", None, "h264", {}, ("h264",)) == "h264_nvenc"
    assert fresh_manager.get_encoder("cuda", None, "hevc", {}, ("hevc",)) == "h264_nvenc"
    assert len(attempts) == 1                                  # given up on after the first timeout
    assert len([r for r in caplog.records if "probe lock" in r.getMessage()]) == 1


@pytest.mark.parametrize("movflags", [None, "+faststart"])
def test_an_encoded_segment_is_on_disk_fragment_by_fragment(tmp_path, fresh_manager, movflags):
    """What a kill -9 leaves of an encoded segment: each fragment before the last key picture (FFmpeg handed
    a file to the system per 256 to 512 KiB).  A segment the user asked to be written whole (+faststart) has
    no fragments and is not flushed."""
    import shutil
    from fractions import Fraction

    import av
    import numpy as np
    out = tmp_path / "out.mp4"
    w = avwriter.AVWriter(None, path=str(out), width=320, height=180, fps=25, encoder="libx264", audio_enable=False,
                          enc_v_opts={"preset": "ultrafast", "tune": "zerolatency", "g": "10"},
                          mux_opts={"movflags": movflags} if movflags else None)
    assert ("flush_packets" in w._container_opts) == (movflags is None)
    for i in range(35):
        f = av.VideoFrame.from_ndarray(np.full((180, 320, 3), (i * 7) % 256, np.uint8), format="rgb24")
        f.pts, f.time_base = i, Fraction(1, 25)
        w.write_video(f)
    left = tmp_path / "left.mp4"
    shutil.copyfile(out, left)                      # the file as a crash would leave it now
    w.close()
    if movflags is None:
        with av.open(str(left)) as c:
            assert sum(1 for _ in c.decode(video=0)) == 30
