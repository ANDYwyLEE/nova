"""VideoWorker decoding without a camera (and without a GPU unless NOVA_TEST_GPU is set): hardware
fallback, size across reconnects, corrupt packets, the no-picture watchdog, the frame-rate clamp,
open-error logging and re-resolution."""
import logging
import os
import time
from fractions import Fraction
from types import SimpleNamespace

import av
import numpy as np
import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication

import videoworker
from videoworker import VideoWorker, _VideoDecode, _Reconnect


@pytest.fixture(scope="module")
def qapp():
    return QGuiApplication.instance() or QGuiApplication([])


def _worker(url="file.mp4", accel=None, gpu=None, headless=True):
    w = VideoWorker(url, 30, False, accel, headless, None, gpu=gpu)
    w.clock.sleep = lambda ms: None          # no 10 s retry pauses in tests
    w._accel_never = lambda: None            # whatever GPUs the test machine has or lacks
    return w


def _write_clip(path, *, frames=75, audio_s=None, codec="libx264", pix_fmt="yuv420p", size=(320, 180), fmt=None,
                corrupt_video=(), corrupt_audio=(), gop=25, skip_video=0, cut_video=(), bframes=0, options=None):
    """H.264 (or another codec) + optional AAC, written with PyAV.  corrupt_*: 1-based packet numbers
    whose payload is replaced by garbage after encoding (a damaged packet as a camera might send).
    skip_video: the first video packets are left out (a stream joined between two key pictures).
    cut_video: 1-based numbers of video packets of which only the first half arrives (a hole in the
    stream begins or ends inside a picture).
    Use .nut: the mkv and mp4 muxers drop an H.264 packet they cannot parse."""
    w, h = size
    with av.open(str(path), "w", format=fmt) as out:
        v = out.add_stream(codec, rate=25)
        v.width, v.height, v.pix_fmt = w, h, pix_fmt
        if codec == "libx264":
            v.codec_context.options = {"preset": "ultrafast", "g": str(gop), **({"bf": str(bframes)} if bframes else {})}
        elif options:
            v.codec_context.options = dict(options)
        a = None
        if audio_s:
            a = out.add_stream("aac", rate=48000)
            a.layout = "mono"
        nv = na = 0
        rng = np.random.default_rng(1)

        def mux(p):
            nonlocal nv, na
            if p.stream.type == "video":
                nv += 1
                if nv <= skip_video:
                    return
                bad = nv in corrupt_video
            else:
                na += 1
                bad = na in corrupt_audio
            if bad:
                q = av.Packet(bytes(rng.integers(0, 256, 120, dtype=np.uint8)))
                q.pts, q.dts, q.time_base, q.stream = p.pts, p.dts, p.time_base, p.stream
                p = q
            elif p.stream.type == "video" and nv in cut_video:
                q = av.Packet(bytes(p)[:p.size // 2])
                q.pts, q.dts, q.time_base, q.stream = p.pts, p.dts, p.time_base, p.stream
                p = q
            out.mux(p)

        apts = 0
        a_total = int((audio_s or 0) * 48000)
        for i in range(max(frames, int((audio_s or 0) * 25))):
            if i < frames:
                img = np.zeros((h, w, 3), dtype=np.uint8)
                img[:, :, 0] = np.linspace(0, 255, w, dtype=np.uint8)[None, :]
                img[:, (i * 4) % w:(i * 4) % w + 8, :] = 255
                f = av.VideoFrame.from_ndarray(img, format="rgb24")
                f.pts = i
                for p in v.encode(f): mux(p)
            while a is not None and apts < min(a_total, (i + 1) * 48000 // 25):
                af = av.AudioFrame.from_ndarray(np.zeros((1, 1024), dtype=np.float32), format="fltp", layout="mono")
                af.sample_rate, af.pts = 48000, apts
                apts += 1024
                for p in a.encode(af): mux(p)
        for p in v.encode(None): mux(p)
        if a is not None:
            for p in a.encode(None): mux(p)
    return path


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    return _write_clip(tmp_path_factory.mktemp("dec") / "clip.nut", audio_s=3)


# ---------------------------------------------------------------- size across reconnects
def test_size_survives_reconnects_and_sz_sig_fires_once(qapp, clip):
    w = _worker(str(clip))
    sizes = []
    w.sz_sig.connect(lambda a, b: sizes.append((a, b)), Qt.DirectConnection)
    assert w.size() == (0, 0) and w.ratio() == 1.0
    for _ in range(3):                                   # three connections to the same camera
        with av.open(str(clip)) as c:
            w._stream_loop(c, "clip")
        # between connections (the reconnect gap) the last size is still there
        assert (w.width(), w.height()) == (320, 180)
        assert w.ratio() == pytest.approx(320 / 180)
    assert sizes == [(320, 180)]
    assert w.last_frame_time > 0


# ---------------------------------------------------------------- corrupt packets
def test_corrupt_packets_are_skipped_not_reconnected(qapp, tmp_path, caplog):
    bad = _write_clip(tmp_path / "bad.nut", audio_s=3, corrupt_video=(10, 11, 12), corrupt_audio=(20, 21))
    w = _worker(str(bad))
    caplog.set_level(5)
    with av.open(str(bad)) as c:
        w._stream_loop(c, "bad")                         # must not raise
    assert w._session_frames >= 70, w._session_frames    # 75 frames, 3 damaged
    msgs = [r.getMessage() for r in caplog.records]
    assert any("rejected a video packet" in m for m in msgs)
    assert any("audio packet rejected" in m for m in msgs)
    assert not any("; reconnecting." in m for m in msgs)     # the _Reconnect wording; the clip's end logs "stream ended"
    assert w.sample_rate == 48000


def test_old_behaviour_reference_decode_raises(tmp_path):
    """The damaged packet really makes decode() raise (what used to end the whole session)."""
    bad = _write_clip(tmp_path / "bad.nut", corrupt_video=(10,))
    raised = 0
    with av.open(str(bad)) as c:
        for p in c.demux(video=0):
            if p.dts is None: continue
            try:
                p.stream.codec_context.decode(p)
            except av.error.InvalidDataError:
                raised += 1
    assert raised == 1


# ---------------------------------------------------------------- decoder fakes
class FakeCtx:
    def __init__(self, name="h264", out=None, fail=False):
        self.codec = SimpleNamespace(name=name)
        self.out = out if out is not None else (lambda pkt: [_frame(pkt.pts)])
        self.fail = fail
        self.is_open = False
        self.options = {}
        self.fed = []
        self.flushed = 0

    def open(self):
        self.is_open = True

    def flush_buffers(self):
        self.flushed += 1

    def decode(self, pkt):
        self.fed.append(pkt.pts)
        if self.fail:
            raise av.error.InvalidDataError(22, "Invalid data found when processing input")
        return self.out(pkt)


def _frame(pts):
    return SimpleNamespace(pts=pts, width=320, height=180)


def _pkt(pts, key=False):
    return SimpleNamespace(pts=pts, is_keyframe=key)


def _decode(worker, sw, hw_results):
    """_VideoDecode over a fake stream; hw_results: successive results of _open_hw_decoder."""
    calls = []
    def open_hw(base, codec_name):
        r = hw_results.pop(0) if hw_results else (None, None, "no more")
        calls.append(r)
        return r
    worker._open_hw_decoder = open_hw
    dec = _VideoDecode(worker, SimpleNamespace(codec_context=sw))
    return dec, calls


def test_hw_open_failure_falls_back_to_software_at_once(qapp, caplog):
    w = _worker(accel="cuda")
    sw = FakeCtx()
    dec, _ = _decode(w, sw, [(None, None, "h264_cuvid: Generic error in an external library")])
    caplog.set_level(logging.DEBUG)
    t0 = time.monotonic()
    dec.open()
    assert dec.ctx is sw and not dec.is_hw and sw.is_open
    assert w._hw_fail and w._hw_retry_at >= t0 + videoworker.HW_RETRY_S - 1
    assert [f.pts for f in dec.decode(_pkt(0, key=True))] == [0]
    assert any("No working HW decoder for --accel=cuda" in r.getMessage() and r.levelno == logging.WARNING
               for r in caplog.records)


def test_an_nvidia_index_that_does_not_open_is_answered_with_gpu_0(qapp, caplog):
    """NOVA_GPU_DEVICES = 0,1 carried to a machine with one card: the cameras dealt GPU 1 got "invalid
    device ordinal", decoded in software and recorded with libx264, 30 % of a core each instead of 2."""
    w = _worker(accel="cuda", gpu="1")
    seen = []
    def on(base, codec_name):
        seen.append(w.gpu_idx)
        return ("CTX", "h264_cuvid", None) if w.gpu_idx == 0 else (None, None, "h264_cuvid: Generic error")
    w._open_hw_decoder_on = on
    with caplog.at_level(logging.WARNING):
        assert w._open_hw_decoder(None, "h264") == ("CTX", "h264_cuvid", None)
    assert seen == [1, 0] and w.get_gpu_idx() == 0 and "GPU 1" in caplog.text and "using GPU 0" in caplog.text
    w = _worker(accel="cuda", gpu="1")                      # GPU 0 does not open either: the index stays
    w._open_hw_decoder_on = lambda base, codec_name: (None, None, "h264_cuvid: Generic error")
    assert w._open_hw_decoder(None, "h264") == (None, None, "h264_cuvid: Generic error") and w.get_gpu_idx() == 1
    w = _worker(accel="vaapi", gpu="1")                     # other devices are not NVIDIA indexes
    calls = []
    w._open_hw_decoder_on = lambda base, codec_name: calls.append(1) or (None, None, "no")
    w._open_hw_decoder(None, "h264")
    assert calls == [1]


def test_a_windows_adapter_index_that_does_not_open_is_answered_with_gpu_0(qapp, caplog, monkeypatch):
    """The same cameras.ini on a Windows PC with one GPU and --accel d3d11va: index 1 is Windows' software
    adapter there ("Failed to create Direct3D device (887a0004)"), and the camera decoded in software.
    With dxva2 the index counts the monitors.  Without --gpu no index is handed over, so nothing is retried."""
    for accel, words in (("d3d11va", "counts Windows' GPUs"), ("d3d12va", "counts Windows' GPUs"), ("dxva2", "counts the monitors")):
        w = _worker(accel=accel, gpu="2")
        seen = []
        def on(base, codec_name, w=w, seen=seen):
            seen.append(w._hw_device(w.accel))
            return ("CTX", "h264 + hwaccel", None) if w.gpu_idx == 0 else (None, None, "Failed to create Direct3D device")
        w._open_hw_decoder_on = on
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            assert w._open_hw_decoder(None, "h264") == ("CTX", "h264 + hwaccel", None)
        assert seen == ["2", "0"] and w.get_gpu_idx() == 0
        assert "GPU 2 (--gpu / NOVA_GPU_DEVICES) does not open on this machine; using GPU 0" in caplog.text
        assert words in caplog.text
    monkeypatch.delenv("NOVA_GPU_DEVICES", raising=False)
    w = _worker(accel="d3d11va")                            # no index given: FFmpeg's own adapter, one try
    calls = []
    w._open_hw_decoder_on = lambda base, codec_name: calls.append(w._hw_device("d3d11va")) or (None, None, "no")
    assert w._open_hw_decoder(None, "h264") == (None, None, "no") and calls == [None]


def test_an_nvidia_card_without_its_kernel_driver_is_the_reason(qapp, monkeypatch):
    """A new mainboard did not hold the key NVIDIA's module is signed with, and Secure Boot refused the
    module: every camera said `No working HW decoder for --accel=cuda (h264_cuvid: Generic error in an external
    library; h264 + cuda: Generic error in an external library)`, and `nova status` the same."""
    import util
    monkeypatch.setattr(util, "LINUX", True)
    monkeypatch.setattr(util, "WSL", False)
    monkeypatch.setattr(util, "pci_gpus", lambda root=None: [("Intel", "8086:a780", "i915"), ("NVIDIA", "10de:2684", "no driver")])
    w = _worker(accel="cuda", gpu="1")
    tried = []
    w._open_hw_decoder_on = lambda base, codec_name: tried.append(w.gpu_idx) or (None, None, "h264_cuvid: Generic error")
    ctx, label, reason = w._open_hw_decoder(None, "h264")
    assert ctx is None and reason.startswith("the NVIDIA card has no kernel driver: NVIDIA's driver is not installed")
    # tried all the same (the try is what loads the module on a machine where nothing has needed it yet),
    # and not a second time on GPU 0
    assert tried == [1] and w.get_gpu_idx() == 1
    w._open_hw_decoder_on = lambda base, codec_name: ("CTX", "h264_cuvid", None)
    assert w._open_hw_decoder(None, "h264") == ("CTX", "h264_cuvid", None)       # a decoder that opens is one
    dec, _ = _decode(w, FakeCtx(), [(None, None, reason)])
    dec.open()
    assert w.accel_note() == f"--accel cuda is not in use ({reason}): decoded on the CPU"
    assert w._hw_retry_at != float("inf")                               # asked again: a module can be loaded
    w = _worker(accel="vaapi")                                          # another GPU's decoder: its own reason
    w._open_hw_decoder_on = lambda base, codec_name: (None, None, "h264 + vaapi: no")
    assert w._open_hw_decoder(None, "h264") == (None, None, "h264 + vaapi: no")


def test_vaapi_looks_for_its_node_unless_gpu_names_one(qapp, monkeypatch, tmp_path):
    import util
    for node, vendor in (("renderD128", "0x10de"), ("renderD129", "0x1002")):
        (tmp_path / node / "device").mkdir(parents=True)
        (tmp_path / node / "device" / "vendor").write_text(vendor)
    monkeypatch.setattr(util, "DRM_ROOT", str(tmp_path))
    monkeypatch.delenv("NOVA_GPU_DEVICES", raising=False)
    w = _worker(accel="vaapi")
    assert w._hw_device("vaapi") == "/dev/dri/renderD129" and not w.gpu_given()
    w = _worker(accel="vaapi", gpu="0")
    assert w._hw_device("vaapi") == "/dev/dri/renderD128" and w.gpu_given()
    monkeypatch.setenv("NOVA_GPU_DEVICES", "0")
    assert _worker(accel="vaapi")._hw_device("vaapi") == "/dev/dri/renderD128"


def test_hw_without_frames_switches_to_software_in_session(qapp):
    w = _worker(accel="cuda")
    hw, sw = FakeCtx("h264_cuvid", out=lambda p: []), FakeCtx()
    dec, _ = _decode(w, sw, [(hw, "h264_cuvid", None)])
    dec.open()
    assert dec.is_hw
    pts = 0
    for gop in range(3):                                  # three GOPs without a picture
        for i in range(5):
            assert dec.decode(_pkt(pts, key=(i == 0))) == []
            pts += 1
    out = dec.decode(_pkt(pts, key=True))                 # 4th keyframe: software takes it
    assert not dec.is_hw and dec.ctx is sw and [f.pts for f in out] == [pts]
    assert "produced no frames after 3 keyframes" in w._hw_fail


def test_a_device_without_a_decoder_for_the_stream_leaves_the_first_packet_to_software(qapp):
    """FFmpeg's av1 decoder with a device that has no AV1 decoder (VideoToolbox on an Intel iMac) opens and
    then answers every packet "Function not implemented": no picture is waited for, none is lost."""
    def none_here(pkt):
        raise av.error.NotImplementedError(78, "Function not implemented")

    w = _worker(accel="videotoolbox")
    hw, sw = FakeCtx("av1", out=none_here), FakeCtx()
    dec, _ = _decode(w, sw, [(hw, "av1 + videotoolbox hwaccel", None)])
    dec.open()
    assert dec.is_hw
    assert [f.pts for f in dec.decode(_pkt(0, key=True))] == [0]
    assert not dec.is_hw and dec.ctx is sw and len(hw.fed) == 1
    assert "the device does not decode this stream" in w._hw_fail
    # a decoder that was decoding the camera and says so once is not left for it
    w = _worker(accel="cuda")
    said = []

    def once(pkt):
        if pkt.pts == 3 and not said:
            said.append(1)
            raise av.error.NotImplementedError(38, "Function not implemented")
        return [_frame(pkt.pts)]
    hw, sw = FakeCtx("h264_cuvid", out=once), FakeCtx()
    dec, _ = _decode(w, sw, [(hw, "h264_cuvid", None)])
    dec.open()
    for i in range(6):
        dec.decode(_pkt(i, key=(i == 0)))
    assert dec.is_hw and w._hw_fail is None


def test_an_av1_camera_in_a_build_without_a_cpu_decoder_for_it_says_so(qapp, caplog):
    """A custom FFmpeg without libdav1d has FFmpeg's own av1 decoder alone, which decodes through a device only.
    On a GPU without AV1 (a Celeron's, through VA-API) the log said "Falling back to software (av1)" and then
    "no decodable frames after 3 keyframes (last error: Function not implemented); reconnecting", a new
    connection every six seconds for ever; without --accel only the second."""
    def none_here(pkt):
        raise av.error.NotImplementedError(38, "Function not implemented")

    caplog.set_level(logging.WARNING)
    w = _worker()                                        # no --accel: the stream's own decoder is all there is
    dec, _ = _decode(w, FakeCtx("av1", out=none_here), [])
    dec.open()
    with pytest.raises(videoworker._NoDecoder, match="decodes through a GPU only .* no --accel is given"):
        dec.decode(_pkt(0, key=True))
    w = _worker(accel="vaapi")                           # a device that has no AV1 decoder either
    hw, sw = FakeCtx("av1", out=none_here), FakeCtx("av1", out=none_here)
    dec, _ = _decode(w, sw, [(hw, "av1 + vaapi hwaccel", None)])
    dec.open()
    with pytest.raises(videoworker._NoDecoder, match="--accel=vaapi does not decode it here"):
        dec.decode(_pkt(0, key=True))
    assert len(hw.fed) == 1 and len(sw.fed) == 1         # one packet each: nothing is waited for
    assert _said(caplog, "This FFmpeg build has no AV1 decoder for the CPU; hardware is tried again in")
    assert not _said(caplog, "Falling back to software (av1)")
    # every other decoder that answers so on the CPU is given its three key pictures, as before
    dec, _ = _decode(_worker(), FakeCtx("h264", out=none_here), [])
    dec.open()
    assert dec.decode(_pkt(0, key=True)) == []


def test_hw_decode_errors_switch_to_software(qapp):
    w = _worker(accel="cuda")
    hw, sw = FakeCtx("h264_cuvid", fail=True), FakeCtx()
    dec, _ = _decode(w, sw, [(hw, "h264_cuvid", None)])
    dec.open()
    dec.got = True                                        # it worked for a while, then broke
    for i in range(videoworker.MAX_DECODE_ERRORS - 1):
        assert dec.decode(_pkt(i)) == []
    assert dec.is_hw
    dec.decode(_pkt(100))                                 # the last straw: software waits for a keyframe
    assert not dec.is_hw
    assert dec.decode(_pkt(101)) == [] and sw.fed == []
    assert [f.pts for f in dec.decode(_pkt(102, key=True))] == [102]


def test_videotoolbox_is_given_the_stream_from_its_first_key_picture_on(qapp):
    """A connection begins between two key pictures.  Apple Silicon's H.264 decoder refuses every packet
    that comes before the first one (MacBook Pro M6: 45 refusals for a stream joined 45 pictures early),
    and after MAX_DECODE_ERRORS of them the camera was taken to the CPU with a decoder that works."""
    had_key = []

    def m6(pkt):
        had_key.extend([pkt.pts] if pkt.is_keyframe else [])
        if not had_key:
            raise av.error.InvalidDataError(22, "hardware accelerator failed to decode picture")
        return [_frame(pkt.pts)]

    w = _worker(accel="videotoolbox")
    hw = FakeCtx("h264", out=m6)
    dec, _ = _decode(w, FakeCtx(), [(hw, "h264 + videotoolbox hwaccel", None)])
    dec.open()
    assert videoworker.MAX_DECODE_ERRORS < 45
    for i in range(45):
        assert dec.decode(_pkt(i)) == []
    assert hw.fed == [] and dec.is_hw                     # not shown to the decoder: nothing to refuse
    assert [f.pts for f in dec.decode(_pkt(45, key=True))] == [45]
    assert [f.pts for f in dec.decode(_pkt(46))] == [46]
    assert dec.is_hw and w._hw_fail is None and hw.fed == [45, 46]

    w = _worker(accel="cuda")                             # every other decoder: the stream as it comes
    hw = FakeCtx("h264_cuvid")
    dec, _ = _decode(w, FakeCtx(), [(hw, "h264_cuvid", None)])
    dec.open()
    assert [f.pts for f in dec.decode(_pkt(0))] == [0] and hw.fed == [0]


def test_a_stream_that_marks_no_key_picture_reaches_videotoolbox_after_the_wait(qapp):
    w = _worker(accel="videotoolbox")
    hw = FakeCtx("h264")
    dec, _ = _decode(w, FakeCtx(), [(hw, "h264 + videotoolbox hwaccel", None)])
    dec.open()
    assert time.time() + videoworker.GOP_UNKNOWN_S - 2 < dec.wait_until <= time.time() + videoworker.GOP_UNKNOWN_S
    assert dec.decode(_pkt(0)) == [] and hw.fed == []
    dec.wait_until = time.time() - 0.1                    # GOP_UNKNOWN_S later
    assert [f.pts for f in dec.decode(_pkt(1))] == [1]
    assert [f.pts for f in dec.decode(_pkt(2))] == [2] and hw.fed == [1, 2] and dec.is_hw


def test_videotoolbox_waits_for_a_key_picture_after_a_hole_in_the_stream(qapp, caplog):
    """A MacBook that had slept for two minutes found its connection alive and pictures missing in it.
    Apple Silicon's H.264 decoder refused the 30 that followed, one by one, and the camera was decoded on
    the CPU from there on.  The first refusal is the hole: the stream again from the next key picture."""
    state = {"whole": True}

    def m6(pkt):
        if pkt.is_keyframe:
            state["whole"] = True
        if not state["whole"]:
            raise av.error.InvalidDataError(22, "hardware accelerator failed to decode picture")
        return [_frame(pkt.pts)]

    w = _worker(accel="videotoolbox")
    hw = FakeCtx("h264", out=m6)
    dec, _ = _decode(w, FakeCtx(), [(hw, "h264 + videotoolbox hwaccel", None)])
    dec.open()
    assert [f.pts for f in dec.decode(_pkt(0, key=True))] == [0]
    assert [f.pts for f in dec.decode(_pkt(1))] == [1]
    state["whole"] = False                                # pictures 2 to 9 never arrived
    caplog.set_level(logging.INFO)
    assert videoworker.MAX_DECODE_ERRORS < 45
    for i in range(10, 55):                               # 45 more until the next key picture
        assert dec.decode(_pkt(i)) == []
    assert hw.fed == [0, 1, 10] and dec.is_hw and w._hw_fail is None       # one refusal, not 45
    assert time.time() + videoworker.GOP_UNKNOWN_S - 2 < dec.wait_until
    assert [f.pts for f in dec.decode(_pkt(55, key=True))] == [55]
    assert [f.pts for f in dec.decode(_pkt(56))] == [56]
    assert dec.is_hw and dec.key_waits == 0 and dec.errors == 0 and w._hw_fail is None
    assert sum("refused a picture" in r.getMessage() for r in caplog.records) == 1

    w = _worker(accel="cuda")                             # every other decoder: counted as before
    hw = FakeCtx("h264_cuvid")
    dec, _ = _decode(w, FakeCtx(), [(hw, "h264_cuvid", None)])
    dec.open()
    assert [f.pts for f in dec.decode(_pkt(0, key=True))] == [0]
    hw.fail = True
    for i in range(1, videoworker.MAX_DECODE_ERRORS):
        assert dec.decode(_pkt(i)) == [] and dec.is_hw and not dec.wait_kf
    assert len(hw.fed) == videoworker.MAX_DECODE_ERRORS


def test_a_videotoolbox_decoder_that_refuses_everything_from_then_on_is_given_up(qapp):
    """Not a hole: the decoder takes no picture any more, key pictures neither.  Three waits for a key
    picture without one picture after it, and its refusals are counted as any decoder's."""
    broken = []

    def vt(pkt):
        if broken:
            raise av.error.InvalidDataError(22, "hardware accelerator failed to decode picture")
        return [_frame(pkt.pts)]

    w = _worker(accel="videotoolbox")
    hw, sw = FakeCtx("h264", out=vt), FakeCtx()
    dec, _ = _decode(w, sw, [(hw, "h264 + videotoolbox hwaccel", None)])
    dec.open()
    assert [f.pts for f in dec.decode(_pkt(0, key=True))] == [0]
    broken.append(1)
    pts, gops = 1, 0
    while dec.is_hw and gops < 40:
        for i in range(10):
            dec.decode(_pkt(pts, key=(i == 9)))
            pts += 1
        gops += 1
    assert not dec.is_hw and gops <= 7 and "in a row failed to decode" in w._hw_fail
    assert dec.key_waits == videoworker.GIVE_UP_KEYFRAMES


def test_software_decode_errors_end_the_connection(qapp):
    w = _worker()
    dec, _ = _decode(w, FakeCtx(fail=True), [])
    dec.open()
    with pytest.raises(_Reconnect, match="in a row failed to decode"):
        for i in range(videoworker.MAX_DECODE_ERRORS):
            dec.decode(_pkt(i))


def test_hardware_retry_runs_alongside_software_and_takes_over(qapp):
    w = _worker(accel="cuda")
    sw = FakeCtx()
    hw = FakeCtx("h264_cuvid", out=lambda p: [] if p.pts < 12 else [_frame(p.pts - 2)])   # 2 frames of delay
    dec, calls = _decode(w, sw, [(None, None, "CUDA_ERROR_OUT_OF_MEMORY"), (hw, "h264_cuvid", None)])
    dec.open()
    assert not dec.is_hw
    shown = []
    for pts in range(10):
        shown += [f.pts for f in dec.decode(_pkt(pts, key=(pts % 10 == 0)))]
    assert dec.trial is None and len(calls) == 1          # not due yet
    w._hw_retry_at = 0                                    # the retry delay has passed
    for pts in range(10, 20):
        shown += [f.pts for f in dec.decode(_pkt(pts, key=(pts % 10 == 0)))]
    assert dec.is_hw and dec.ctx is hw and w._hw_fail is None
    assert shown == sorted(set(shown)) and shown == list(range(20 - 2)), shown   # no gap, no repeat
    assert sw.fed[-1] == 11 and hw.fed[0] == 10           # software stopped once hardware delivered


def test_failed_retry_backs_off(qapp):
    w = _worker(accel="cuda")
    dec, _ = _decode(w, FakeCtx(), [(None, None, "x"), (None, None, "x"), (None, None, "x")])
    dec.open()
    assert w._hw_backoff == videoworker.HW_RETRY_S
    w._hw_retry_at = 0
    dec.decode(_pkt(0, key=True))                         # trial cannot open
    assert w._hw_backoff == 2 * videoworker.HW_RETRY_S and not dec.is_hw


# ---------------------------------------------------------------- parameter sets for Quick Sync
SPS_PPS = b"\x00\x00\x00\x01\x67\x4d\x00\x28\x9a" + b"\x00\x00\x00\x01\x68\xee\x3c\x80"
IDR, PFRAME = b"\x00\x00\x00\x01\x65\x88\x84\x00\x33", b"\x00\x00\x00\x01\x41\x9a\x24\x6c"


def _real_pkt(data, pts, key=False):
    p = av.Packet(data)
    p.pts = p.dts = pts
    p.time_base, p.duration, p.is_keyframe = Fraction(1, 90000), 9000, key
    return p


def test_parameter_sets_are_found_before_the_first_slice():
    has = videoworker._has_param_sets
    assert has(SPS_PPS + IDR, False) and not has(IDR, False) and not has(PFRAME, False)
    assert has(b"\x00\x00\x01\x09\xf0" + SPS_PPS + IDR, False)              # after an access unit delimiter
    assert has(b"\x00\x00\x01\x06\x05\x01\x80" + SPS_PPS + IDR, False)        # after an SEI
    assert not has(b"\x00\x00\x01\x06\x05\x01\x80" + IDR, False)
    assert not has(IDR + SPS_PPS, False)                                      # behind the slice: too late
    assert not has(b"", False) and not has(b"\x00\x00\x01", False)
    vps, sps, idr_w_radl = b"\x00\x00\x00\x01\x40\x01\x0c", b"\x00\x00\x00\x01\x42\x01\x01", b"\x00\x00\x00\x01\x26\x01\xaf"
    assert has(vps + sps + idr_w_radl, True) and not has(idr_w_radl, True)
    assert has(b"\x00\x00\x00\x01\x4e\x01\x05" + vps + idr_w_radl, True)      # prefix SEI (39) first


def _qsv_feed(qapp, name, extradata, packets, codec="h264"):
    """What decoder `name` is fed when the stream's extradata is `extradata`."""
    fed = []
    hw = FakeCtx(name, out=lambda p: fed.append((bytes(p), p.pts, p.dts, p.is_keyframe)) or [_frame(p.pts)])
    sw = FakeCtx(codec)
    sw.extradata = extradata
    dec, _ = _decode(_worker(accel="qsv"), sw, [(hw, name, None)])
    dec.open()
    for p in packets:
        dec.decode(p)
    return fed


def test_quick_sync_keyframes_get_the_parameter_sets_the_camera_left_out(qapp, caplog):
    """A camera that sends SPS/PPS in the RTSP session description only: h264_qsv answered "More data is
    required to decode header" to every packet and software decoding took over (Intel UHD 620)."""
    caplog.set_level(logging.DEBUG)
    fed = _qsv_feed(qapp, "h264_qsv", SPS_PPS, [_real_pkt(IDR, 0, True), _real_pkt(PFRAME, 9000),
                                               _real_pkt(IDR, 18000, True), _real_pkt(SPS_PPS + IDR, 27000, True)])
    assert fed[0] == (SPS_PPS + IDR, 0, 0, True)
    assert fed[1][0] == PFRAME
    assert fed[2] == (SPS_PPS + IDR, 18000, 18000, True)      # every keyframe: a decoder reset finds them too
    assert fed[3][0] == SPS_PPS + IDR                         # the camera's own: left alone
    assert len([r for r in caplog.records if "no parameter sets inside the stream" in r.getMessage()]) == 1


def test_parameter_sets_are_added_for_quick_sync_and_annex_b_only(qapp):
    pkts = lambda: [_real_pkt(IDR, 0, True)]
    assert _qsv_feed(qapp, "h264_cuvid", SPS_PPS, pkts())[0][0] == IDR         # cuvid reads the extradata itself
    avcc = b"\x01\x4d\x00\x28\xff\xe1\x00\x05" + SPS_PPS[4:9]
    assert _qsv_feed(qapp, "h264_qsv", avcc, pkts())[0][0] == IDR              # MP4-style: the decoder's own filter
    assert _qsv_feed(qapp, "h264_qsv", None, pkts())[0][0] == IDR              # nothing to add
    assert _qsv_feed(qapp, "vp9_qsv", SPS_PPS, pkts(), codec="vp9")[0][0] == IDR


def test_a_v4l2_decoder_gets_the_parameter_sets_too(qapp):
    """A V4L2 decoder is handed the packets and nothing else: the wheel's h264_v4l2m2m took every packet of
    such a camera without a picture, an error or an event (Raspberry Pi 4, lounge camera)."""
    fed = _qsv_feed(qapp, "h264_v4l2m2m", SPS_PPS, [_real_pkt(IDR, 0, True), _real_pkt(SPS_PPS + IDR, 9000, True)])
    assert [f[0] for f in fed] == [SPS_PPS + IDR, SPS_PPS + IDR]


def test_pictures_in_device_memory_are_read_once(qapp):
    """A V4L2 decoder's pictures lie in the device's buffers, mapped without the CPU's cache (14 ms to copy a
    1080p picture out on a Raspberry Pi 4, 2 ms from ordinary memory): the OpenGL upload reads one as it
    is, everything else reads one copy."""
    w = _worker(accel="v4l2m2m")
    dec, _ = _decode(w, FakeCtx(), [(FakeCtx("h264_v4l2m2m"), "h264_v4l2m2m", None)])
    dec.open()
    assert dec.is_hw and dec.copies
    frame = av.VideoFrame.from_ndarray(np.full((36, 64, 3), 77, np.uint8), format="rgb24").reformat(format="yuv420p")
    frame.pts, frame.time_base, frame.key_frame = 1234, Fraction(1, 90000), True
    assert w._read_once(frame, direct=True) is frame            # an --opengl window and nothing else
    plain = w._read_once(frame, direct=False)                   # the scaler would read it more than once
    assert plain is not frame and (plain.pts, plain.time_base, plain.key_frame) == (1234, Fraction(1, 90000), True)
    assert np.array_equal(plain.to_ndarray(), frame.to_ndarray())
    for rec, strm in ((True, False), (False, True), (True, True)):
        w.rec_on, w.stream_on = rec, strm
        assert w._read_once(frame, direct=True) is not frame    # a queue would hold the device's buffer
    dec.fallback_sw("h264_v4l2m2m: gone", True)
    assert not dec.copies                                       # the software decoder's memory is ordinary
    other, _ = _decode(_worker(accel="cuda"), FakeCtx(), [(FakeCtx("h264_cuvid"), "h264_cuvid", None)])
    other.open()
    assert other.is_hw and not other.copies


def test_a_v4l2_decoder_is_given_fewer_buffers_than_ffmpeg_would_take():
    """20 pictures and 16 packets of a 1080p camera are 86 MB of the memory a board has for graphics (256 MB
    on a Raspberry Pi 3): with a full-screen OpenGL window beside the decoder the window lost its display."""
    buffers = videoworker._v4l2_buffers
    assert buffers("h264_v4l2m2m", {}) == {"num_capture_buffers": "12", "num_output_buffers": "4"}
    assert buffers("h264_v4l2m2m", {"num_capture_buffers": "20", "threads": "1"}) == {
        "num_capture_buffers": "20", "num_output_buffers": "4", "threads": "1"}          # the user's number stands
    assert buffers("h264_cuvid", {"gpu": "0"}) == {"gpu": "0"} and buffers("h264", {}) == {}


def test_a_decoder_that_never_answers_is_left_for_the_software_one(qapp, monkeypatch, caplog):
    """A Raspberry Pi 4 decodes two 1080p cameras; the third camera's h264_v4l2m2m took its packets and
    answered nothing, FFmpeg waited for the device without a limit, and the camera's thread with it: a
    window without a picture and a log without a line."""
    import threading
    monkeypatch.setattr(videoworker, "HW_ANSWER_S", 0.2)
    never = threading.Event()
    w = _worker(accel="v4l2m2m")
    hw = FakeCtx("h264_v4l2m2m", out=lambda p: never.wait(30) and [])        # the device stays silent
    sw = FakeCtx(out=lambda p: [_frame(p.pts)])
    dec, _ = _decode(w, sw, [(hw, "h264_v4l2m2m", None)])
    dec.open()
    left = len(videoworker._LEFT_BEHIND)
    with caplog.at_level(logging.WARNING):
        t0 = time.monotonic()
        frames = dec.decode(_real_pkt(SPS_PPS + IDR, 0, True))
    assert 0.15 <= time.monotonic() - t0 < 5         # (0.2 s on a clock that ticks every 16 ms: 0.199 on Windows)
    assert [f.pts for f in frames] == [0] and not dec.is_hw and dec.guard is None       # this very picture, in software
    assert "--accel=v4l2m2m cannot work here: h264_v4l2m2m has not answered for 0.2 s" in caplog.text
    assert "Decoding in software (h264)" in caplog.text
    assert len(videoworker._LEFT_BEHIND) == left + 1 and videoworker._LEFT_BEHIND[-1].ctx is hw      # not freed
    assert w._hw_retry_at == float("inf") and not w._hw_retry_due()                    # and not tried again
    assert [f.pts for f in dec.decode(_real_pkt(PFRAME, 9000))] == [9000]
    dec.release()
    never.set()


def test_a_decoder_that_worked_and_stops_answering_is_asked_again_not_replaced(qapp, monkeypatch, caplog):
    """What was asked for, attached and delivered pictures is not moved to the CPU by Nova: the connection
    ends with the reason, and the next one opens the board's decoder again."""
    import threading
    monkeypatch.setattr(videoworker, "HW_ANSWER_S", 0.2)
    never = threading.Event()
    w = _worker(accel="v4l2m2m")
    hw = FakeCtx("h264_v4l2m2m", out=lambda p: [_frame(p.pts)] if p.pts < 18000 else never.wait(30) and [])
    sw = FakeCtx(out=lambda p: [_frame(p.pts)])
    dec, _ = _decode(w, sw, [(hw, "h264_v4l2m2m", None)])
    dec.open()
    assert [f.pts for f in dec.decode(_real_pkt(SPS_PPS + IDR, 0, True))] == [0] and dec.got
    assert [f.pts for f in dec.decode(_real_pkt(PFRAME, 9000))] == [9000]
    with pytest.raises(_Reconnect, match="h264_v4l2m2m has not answered for 0.2 s.*is asked again"):
        dec.decode(_real_pkt(PFRAME, 18000))
    assert dec.is_hw and sw.fed == [] and w._hw_fail is None        # nothing was decoded in software, nothing given up
    assert w.accel == "v4l2m2m" and videoworker._LEFT_BEHIND[-1].ctx is hw
    dec.release()
    never.set()


def test_a_v4l2_decoder_that_answers_is_used_as_any_other(qapp, monkeypatch):
    monkeypatch.setattr(videoworker, "HW_ANSWER_S", 5)
    w = _worker(accel="v4l2m2m")
    calls = []

    def out(p):
        calls.append(__import__("threading").current_thread().name)
        if p.pts == 18000:
            raise av.error.InvalidDataError(22, "Invalid data found when processing input")
        return [_frame(p.pts)]

    dec, _ = _decode(w, FakeCtx(), [(FakeCtx("h264_v4l2m2m", out=out), "h264_v4l2m2m", None)])
    dec.open()
    assert [f.pts for f in dec.decode(_real_pkt(SPS_PPS + IDR, 0, True))] == [0] and dec.is_hw
    assert [f.pts for f in dec.decode(_real_pkt(PFRAME, 9000))] == [9000]
    assert dec.decode(_real_pkt(PFRAME, 18000)) == [] and dec.is_hw and dec.errors == 1      # an error is an error
    assert set(calls) == {"HWDecode"}                     # every call on the decoder's own thread
    guard = dec.guard
    dec.release()
    assert dec.guard is None and not guard.hung
    other, _ = _decode(_worker(accel="cuda"), FakeCtx(), [(FakeCtx("h264_cuvid"), "h264_cuvid", None)])
    other.open()
    assert other.guard is None                            # decoders that answer or fail are called directly


def test_a_retried_decoder_that_never_answers_ends_the_retries(qapp, monkeypatch, caplog):
    import threading
    monkeypatch.setattr(videoworker, "HW_ANSWER_S", 0.2)
    never = threading.Event()
    w = _worker(accel="v4l2m2m")
    hw = FakeCtx("h264_v4l2m2m", out=lambda p: never.wait(30) and [])
    sw = FakeCtx(out=lambda p: [_frame(p.pts)])
    dec, _ = _decode(w, sw, [(None, None, "h264_v4l2m2m: Device or resource busy"), (hw, "h264_v4l2m2m", None)])
    dec.open()
    dec.decode(_real_pkt(IDR, 0, True))
    w._hw_retry_at = 0
    with caplog.at_level(logging.WARNING):
        frames = dec.decode(_real_pkt(IDR, 9000, True))   # the trial starts on this keyframe, and stays silent
    assert [f.pts for f in frames] == [9000] and not dec.is_hw and dec.trial is None and dec.trial_guard is None
    assert "cannot work here: h264_v4l2m2m has not answered" in caplog.text and not w._hw_retry_due()
    dec.release()
    never.set()


def test_a_quick_sync_retry_gets_the_parameter_sets_too(qapp):
    w = _worker(accel="qsv")
    fed = []
    hw = FakeCtx("h264_qsv", out=lambda p: fed.append(bytes(p)) or [_frame(p.pts)])
    sw = FakeCtx(out=lambda p: [_frame(p.pts)])
    sw.extradata = SPS_PPS
    dec, _ = _decode(w, sw, [(None, None, "h264_qsv: device busy"), (hw, "h264_qsv", None)])
    dec.open()
    dec.decode(_real_pkt(IDR, 0, True))
    w._hw_retry_at = 0
    dec.decode(_real_pkt(IDR, 9000, True))                    # the trial starts on this keyframe
    assert dec.is_hw and fed == [SPS_PPS + IDR]


def test_rawvideo_with_accel_decodes_in_software(qapp, tmp_path):
    """--accel with a stream no hardware can decode (a webcam's rawvideo) used to fail av.open() every 10 s."""
    raw = _write_clip(tmp_path / "raw.nut", frames=10, codec="rawvideo")
    w = _worker(str(raw), accel="cuda")
    c = w._open_container(str(raw))
    assert c is not None
    with c:
        w._stream_loop(c, "raw")
    assert w._session_frames == 10 and w._hw_fail


class NoTimeYet:
    """demux() as FFmpeg's RTSP reader gives the first video packets of a connection: the very first without
    any time, the next ones (`first` in all, in a stream with B-frames) with a picture time and no decoding
    time."""
    def __init__(self, c, first):
        self.c, self.first, self.streams = c, first, c.streams

    def demux(self, *s):
        for n, p in enumerate(self.c.demux(*s)):
            if n < self.first and p.size:
                p.dts = None
                if n == 0:
                    p.pts = None
            yield p


def test_a_video_packet_without_a_decoding_time_is_decoded(qapp, tmp_path):
    """Every packet without a dts was left out, which was meant for the empty one at a file's end.  The first
    video packet of an RTSP connection has no time at all, and it is the key picture on cameras that begin
    their stream with one: the pictures up to the next key picture were lost at every connection.  A stream
    with B-frames has no dts for its first packets, a .nut file with B-frames neither."""
    plain = _write_clip(tmp_path / "plain.nut", frames=75, gop=75)           # one key picture, the first packet
    w = _worker(str(plain))
    with av.open(str(plain)) as c:
        w._stream_loop(NoTimeYet(c, 1), "clip")
    assert w._session_frames == 75 and w._hw_fail is None
    w = _worker(str(plain))
    with av.open(str(plain)) as c:
        w._stream_loop(NoTimeYet(c, 3), "clip")
    assert w._session_frames == 75 and w._hw_fail is None
    b = _write_clip(tmp_path / "b.nut", frames=75, gop=75, bframes=3)
    with av.open(str(b)) as c:
        times = [(p.pts, p.dts) for p in c.demux(video=0) if p.size]
    assert any(dts is None and pts is not None for pts, dts in times[:4])   # the container's own doing
    w = _worker(str(b))
    with av.open(str(b)) as c:
        w._stream_loop(c, "clip")
    assert w._session_frames >= 72                                           # the last ones wait in the decoder


AV1_ENCODER = "libsvtav1"


def _av1_clip(path, size=(640, 360)):
    if AV1_ENCODER not in av.codecs_available or "libdav1d" not in av.codecs_available:
        pytest.skip("this FFmpeg build has no libsvtav1 to make an AV1 clip with, or no libdav1d to read it")
    return _write_clip(path, frames=75, codec=AV1_ENCODER, size=size, options={"preset": "12", "g": "25"})


def test_a_gpu_decoder_is_looked_up_by_what_the_stream_is_not_by_the_library_that_decodes_it(qapp, tmp_path, monkeypatch):
    """FFmpeg hands an AV1 stream to libdav1d.  Nova asked for `libdav1d_cuvid`, which no build has, then gave
    libdav1d a device it cannot use: `--accel` with an AV1 camera ended in `cuda cannot decode libdav1d` and
    the CPU on every system (RTX 4090, Apple M6)."""
    dav1d = SimpleNamespace(name="libdav1d", canonical_name="av1")
    assert videoworker.codec_family(dav1d) == "av1"
    assert videoworker.codec_family(av.Codec("h264", "r")) == "h264"
    assert videoworker.codec_family(SimpleNamespace(name="h264")) == "h264"         # a codec object without the name
    monkeypatch.setattr(videoworker, "CODECS_AVAILABLE", {"av1", "libdav1d", "av1_cuvid", "h264", "h264_cuvid"})
    clip = _av1_clip(tmp_path / "av1.mkv")
    with av.open(str(clip)) as c:
        base = c.streams.video[0].codec_context
        assert base.codec.name == "libdav1d"                         # what PyAV 19 gives an AV1 stream
        w = _worker(str(clip), accel="cuda")
        asked = []
        w._open_named_decoder = lambda name, b: (asked.append(name), (None, "not here"))[1]
        w._open_hwaccel_decoder = lambda b, codec=None: (asked.append(f"{codec.name} + device"), (None, "nor this"))[1]
        ctx, name, err = w._open_hw_decoder_on(base, "libdav1d")
    assert asked[0] == "av1_cuvid" and ctx is None and "av1_cuvid: not here" in err


def test_a_device_goes_to_ffmpeg_s_own_decoder_where_the_stream_s_is_a_library_s(monkeypatch):
    """VideoToolbox, VA-API, D3D11: a device is attached to a decoder that lists it.  libdav1d lists none;
    FFmpeg's own `av1` decoder, which decodes through a device and not otherwise, does."""
    listed = {("av1", "videotoolbox"), ("h264", "videotoolbox")}
    monkeypatch.setattr(videoworker, "hwaccel_listed",
                        lambda codec, accel: (getattr(codec, "name", codec), accel) in listed)
    dav1d, h264 = av.Codec("libdav1d", "r") if "libdav1d" in av.codecs_available else None, av.Codec("h264", "r")
    assert videoworker.hwaccel_decoder(h264, "videotoolbox") is h264
    assert videoworker.hwaccel_decoder(h264, "vaapi") is h264               # nothing better to offer: as before
    if dav1d is not None and "av1" in av.codecs_available:
        assert videoworker.hwaccel_decoder(dav1d, "videotoolbox").name == "av1"
        assert videoworker.hwaccel_decoder(dav1d, "vaapi") is dav1d         # this build's av1 lists no VA-API


def test_ffmpeg_s_av1_decoder_has_the_pixel_format_when_it_is_opened(qapp, monkeypatch):
    """Without it the decoder opened with its device and then refused every packet ("Invalid argument"): seen
    with VideoToolbox on an Apple M6 and with VA-API on an Intel UHD 770.  Other decoders are opened as before."""
    opened = []

    class Ctx:
        is_hwaccel, pix_fmt, options = True, None, {}
        def open(self): opened.append((self.name, self.pix_fmt))

    def create(codec, mode, hwaccel=None):
        ctx = Ctx()
        ctx.name = codec.name
        return ctx
    monkeypatch.setattr(videoworker, "HWAccel", lambda **kw: object())
    # PyAV's own class takes no new attribute where PyAV was built from source (a custom FFmpeg: "cannot set
    # 'create' attribute of immutable type"): the module the worker sees is stood in for, not the class
    class Av:
        CodecContext = SimpleNamespace(create=create)
        def __getattr__(self, name): return getattr(av, name)
    monkeypatch.setattr(videoworker, "av", Av())
    monkeypatch.setattr(videoworker, "_dec_opts_for", lambda ctx, opts: {})
    monkeypatch.setattr(videoworker, "_report_unused_dec", lambda ctx, opts: None)
    w = _worker(accel="videotoolbox")
    base = SimpleNamespace(codec=SimpleNamespace(name="libdav1d"), width=640, height=360, extradata=None, pix_fmt="yuv420p")
    assert w._open_hwaccel_decoder(base, SimpleNamespace(name="av1"))[0] is not None
    base.codec = SimpleNamespace(name="av1")                    # a build without libdav1d: the stream's own decoder
    assert w._open_hwaccel_decoder(base)[0] is not None
    base.codec = SimpleNamespace(name="h264")
    assert w._open_hwaccel_decoder(base)[0] is not None
    assert opened == [("av1", "yuv420p"), ("av1", "yuv420p"), ("h264", None)]


def test_amd_s_runtime_is_held_before_an_amf_decoder_is_opened(monkeypatch):
    """FFmpeg's AMF decoder unloads AMD's runtime library when it is closed, and a picture of it that is let
    go afterwards calls into the library that is gone: `--accel amf -e copy` ended the process a second
    after the first picture on every H.264 camera (a Ryzen 5900HX's Radeon, Windows 11, 2026-12-11).  A handle
    of the process's own keeps the library loaded: taken once, before the first such decoder is opened,
    for no other decoder, and a library that is not there is FFmpeg's to report."""
    import ctypes
    order = []
    def load(name): order.append(name); return object()
    monkeypatch.setattr(ctypes, "CDLL", load)
    monkeypatch.setattr(ctypes, "WinDLL", load, raising=False)
    monkeypatch.setattr(videoworker, "_amf_runtime", None)

    class Ctx:
        thread_type = None
        def __init__(self, name): self.name, self.options = name, {}
        def open(self): order.append(f"open {self.name}")
    class Av:
        Codec = staticmethod(lambda name, mode: SimpleNamespace(name=name))
        CodecContext = SimpleNamespace(create=lambda codec: Ctx(codec.name))
        def __getattr__(self, name): return getattr(av, name)
    monkeypatch.setattr(videoworker, "av", Av())
    monkeypatch.setattr(videoworker, "_dec_opts_for", lambda ctx, opts: {})
    monkeypatch.setattr(videoworker, "_report_unused_dec", lambda ctx, opts: None)
    w = _worker(accel="amf")
    base = SimpleNamespace(width=1920, height=1080, extradata=None)
    for name in ("h264_qsv", "h264_amf", "hevc_amf"):
        assert w._open_named_decoder(name, base)[0] is not None
    assert len(order) == 4 and order[0] == "open h264_qsv" and "amfrt" in order[1]
    assert order[2:] == ["open h264_amf", "open hevc_amf"]

    def missing(name): raise OSError("no such library")
    monkeypatch.setattr(ctypes, "CDLL", missing)
    monkeypatch.setattr(ctypes, "WinDLL", missing, raising=False)
    monkeypatch.setattr(videoworker, "_amf_runtime", None)
    assert w._open_named_decoder("h264_amf", base)[0] is not None and videoworker._amf_runtime is False


def test_an_av1_stream_without_a_gpu_for_it_is_decoded_by_the_library(qapp, tmp_path, caplog):
    clip = _av1_clip(tmp_path / "av1.mkv")
    caplog.set_level(logging.INFO)
    w = _worker(str(clip))
    with av.open(str(clip)) as c:
        w._stream_loop(c, "clip")
    assert w._session_frames >= 70 and _said(caplog, "First frame (libdav1d, SW")


@pytest.mark.skipif(not os.getenv("NOVA_TEST_GPU"), reason="set NOVA_TEST_GPU=<index> to test NVDEC on that GPU")
def test_cuvid_on_a_real_gpu(qapp, clip, caplog):
    gpu = os.environ["NOVA_TEST_GPU"]
    caplog.set_level(logging.INFO)
    w = _worker(str(clip), accel="cuda", gpu=gpu)
    w.rec_on = True
    with av.open(str(clip)) as c:
        w._stream_loop(c, "clip")
    # cuvid keeps a few frames queued at the end of a file (a live stream has no end)
    assert w._hw_fail is None and w._session_frames >= 70
    said = [r.getMessage() for r in caplog.records]
    assert any("First frame (h264_cuvid, HW) pix_fmt=nv12" in m for m in said)
    rocket = [i for i, m in enumerate(said) if "🚀 HW decoder: h264_cuvid" in m]
    assert rocket and rocket[0] < next(i for i, m in enumerate(said) if "First frame" in m)   # per connection, at its first picture
    queued = [w.rec_q.get_nowait() for _ in range(w.rec_q.qsize())]
    assert {f.format.name for typ, f in queued if typ == 1} == {"nv12"}
    caplog.clear()
    bad = _worker(str(clip), accel="cuda", gpu="99")      # no such GPU: GPU 0 decodes, and the log says so
    with av.open(str(clip)) as c:
        bad._stream_loop(c, "clip")
    assert bad._hw_fail is None and bad.gpu_idx == 0 and bad._session_frames >= 70
    assert _said(caplog, "GPU 99 (--gpu / NOVA_GPU_DEVICES) does not open on this machine; using GPU 0")


@pytest.mark.skipif(not os.getenv("NOVA_TEST_GPU"), reason="set NOVA_TEST_GPU=<index> to test NVDEC on that GPU")
def test_an_av1_stream_on_a_real_nvidia_gpu(qapp, tmp_path, caplog):
    """An RTX 30 or later decodes AV1; an older card refuses and libdav1d decodes, with the reason in the log."""
    clip = _av1_clip(tmp_path / "av1.mkv")
    caplog.set_level(logging.INFO)
    w = _worker(str(clip), accel="cuda", gpu=os.environ["NOVA_TEST_GPU"])
    with av.open(str(clip)) as c:
        w._stream_loop(c, "clip")
    assert w._session_frames >= 65
    assert _said(caplog, "First frame (av1_cuvid, HW) pix_fmt=nv12") or \
        (_said(caplog, "No working HW decoder for --accel=cuda (av1_cuvid") and _said(caplog, "First frame (libdav1d, SW"))


@pytest.mark.skipif(not os.environ.get("NOVA_TEST_MAC"), reason="set NOVA_TEST_MAC=1 on a Mac to test its VideoToolbox")
def test_an_av1_stream_on_a_real_mac(qapp, tmp_path, caplog):
    """An Apple M3 or later decodes AV1 in hardware (seen on an M6); every other Mac has no AV1 decoder, and
    there VideoToolbox refuses the stream and libdav1d decodes it, with the reason in the log."""
    clip = _av1_clip(tmp_path / "av1.mkv")
    caplog.set_level(logging.INFO)
    w = _worker(str(clip), accel="videotoolbox")
    with av.open(str(clip)) as c:
        w._stream_loop(c, "clip")
    assert w._session_frames >= 65
    assert _said(caplog, "First frame (av1 + videotoolbox hwaccel, HW)") or \
        (_said(caplog, "av1 + videotoolbox") and _said(caplog, "First frame (libdav1d, SW"))


@pytest.mark.skipif(not os.environ.get("NOVA_TEST_MAC"), reason="set NOVA_TEST_MAC=1 on a Mac to test its VideoToolbox")
def test_videotoolbox_on_a_real_mac_joined_between_two_key_pictures(qapp, tmp_path, caplog):
    """45 pictures come before the stream's first key picture.  An Apple M6 refused each of them and the
    camera went to the software decoder; an Intel iMac took them in silence.  Both now begin at the key picture.
    640x360: a MacBook Air of 2013 (Intel HD 5000, macOS 11) refuses every picture of a 320x180 stream."""
    joined = _write_clip(tmp_path / "joined.nut", frames=150, gop=50, skip_video=5, size=(640, 360))
    with av.open(str(joined)) as c:
        keys = [p.is_keyframe for p in c.demux(video=0) if p.size]
    assert keys.index(True) == 45 and len(keys) == 145
    caplog.set_level(logging.DEBUG)
    w = _worker(str(joined), accel="videotoolbox")
    with av.open(str(joined)) as c:
        w._stream_loop(c, "clip")
    assert w._hw_fail is None and w._session_frames >= 95
    assert _said(caplog, "First frame (h264 + videotoolbox hwaccel, HW) pix_fmt=nv12")
    assert not _said(caplog, "rejected a video packet") and not _said(caplog, "failed to decode")


@pytest.mark.skipif(not os.environ.get("NOVA_TEST_MAC"), reason="set NOVA_TEST_MAC=1 on a Mac to test its VideoToolbox")
def test_videotoolbox_on_a_real_mac_with_a_hole_in_the_stream(qapp, tmp_path, caplog):
    """Half of one picture arrives, 40 pictures before the next key picture (where a hole in the stream
    begins or ends; whole pictures that are missing an Apple M6 decodes around in silence).  It refused that
    picture and each of the 40, and the camera went to the software decoder for the rest of the connection:
    a MacBook after two minutes of sleep.  Now the decoder stays, and has the stream from the key picture on."""
    holed = _write_clip(tmp_path / "holed.nut", frames=150, gop=50, cut_video=(60,), size=(640, 360))
    with av.open(str(holed)) as c:
        keys = [p.is_keyframe for p in c.demux(video=0) if p.size]
    assert len(keys) == 150 and [i for i, k in enumerate(keys) if k] == [0, 50, 100]
    caplog.set_level(logging.DEBUG)
    w = _worker(str(holed), accel="videotoolbox")
    with av.open(str(holed)) as c:
        w._stream_loop(c, "clip")
    assert w._hw_fail is None and w._session_frames >= 100
    assert _said(caplog, "First frame (h264 + videotoolbox hwaccel, HW) pix_fmt=nv12")
    assert not _said(caplog, "No working HW decoder") and not _said(caplog, "in a row failed to decode")


# ---------------------------------------------------------------- watchdog
class SlowContainer:
    """demux() paced like a live source."""
    def __init__(self, c, delay):
        self.c, self.delay, self.streams = c, delay, c.streams

    def demux(self, *s):
        for p in self.c.demux(*s):
            time.sleep(self.delay)
            yield p


def test_video_stall_with_audio_flowing_reconnects(qapp, tmp_path, monkeypatch, caplog):
    stalled = _write_clip(tmp_path / "stall.nut", frames=25, audio_s=4)     # 1 s of video, 4 s of audio
    monkeypatch.setattr(videoworker, "VIDEO_STALL_S", 0.3)
    w = _worker(str(stalled))
    caplog.set_level(logging.DEBUG)
    with av.open(str(stalled)) as c:
        w._stream_loop(SlowContainer(c, 0.01), "stall")
    assert any("no video for" in r.getMessage() and "reconnecting" in r.getMessage() for r in caplog.records)


class SilentContainer:
    """demux() whose read of packet `at` waits `wait` seconds, or is cut with FFmpeg's error for it."""
    def __init__(self, c, at, wait=0.0, cut=False):
        self.c, self.at, self.wait, self.cut, self.streams = c, at, wait, cut, c.streams

    def demux(self, *s):
        for n, p in enumerate(self.c.demux(*s)):
            if n == self.at:
                time.sleep(self.wait)
                if self.cut:
                    raise av.error.ExitError(1414092869, "Immediate exit requested")
            yield p


def test_a_read_that_took_the_whole_timeout_ends_the_connection(qapp, clip, caplog):
    """A camera drops its session without a word (a MacBook woken from sleep found one so).  The read is
    cut after NOVA_TIMEOUT, and FFmpeg's RTSP reader answers that cut with the part of a picture it had,
    as a packet: Nova went on, and gave the connection up only at the next cut, 20 s after the wake with
    a still picture.  The packet that took the whole time is the cut."""
    caplog.set_level(logging.DEBUG)
    w = _worker(str(clip))
    w._read_limit_s = 0.3
    with av.open(str(clip)) as c:
        w._stream_loop(SilentContainer(c, at=30, wait=0.35), "clip")
    assert 0 < w._session_frames < 30
    assert _said(caplog, "nothing came from the source for") and _said(caplog, "reconnecting")

    caplog.clear()                                          # in time: the stream as it comes
    w = _worker(str(clip))
    w._read_limit_s = 0.3
    with av.open(str(clip)) as c:
        w._stream_loop(SilentContainer(c, at=30, wait=0.1), "clip")
    assert w._session_frames >= 70 and not _said(caplog, "nothing came from the source")

    caplog.clear()                                          # the cut that comes as FFmpeg's error: the same words
    w = _worker(str(clip))
    with av.open(str(clip)) as c:
        w._stream_loop(SilentContainer(c, at=30, cut=True), "clip")
    assert 0 < w._session_frames < 30
    assert _said(caplog, "nothing came from the source for") and not _said(caplog, "Immediate exit requested")


# ---------------------------------------------------------------- frame rate
@pytest.mark.parametrize("avg, guessed, expect", [
    (Fraction(25), None, 25),
    (None, Fraction(90000), 30),          # RTP clock rate, not a frame rate -> -f value
    (Fraction(90000), Fraction(15), 15),
    (Fraction(1, 2), None, 1),            # time-lapse
    (None, None, 30),
])
def test_frame_rate_is_clamped(qapp, avg, guessed, expect):
    w = _worker()
    assert w._frame_rate(SimpleNamespace(average_rate=avg, guessed_rate=guessed)) == expect


# ---------------------------------------------------------------- open errors, re-resolution
def test_repeated_open_error_is_logged_once(qapp, tmp_path, caplog):
    w = _worker()
    caplog.set_level(logging.DEBUG)
    missing = str(tmp_path / "missing.mp4")
    for _ in range(3):
        assert w._open_container(missing) is None
    loud = [r for r in caplog.records if "open failed" in r.getMessage() and r.levelno >= logging.WARNING]
    quiet = [r for r in caplog.records if "open failed" in r.getMessage() and r.levelno == logging.DEBUG]
    assert len(loud) == 1 and len(quiet) == 2


def test_shortcut_is_resolved_again_after_failures(qapp, monkeypatch):
    import auth
    answers = ["rtsp://u:p@10.0.0.5:554/a", "rtsp://u:p@10.0.0.5:8554/a", None]
    seen = []
    def fake(uri, use_cache=True, should_stop=None, quiet=False):
        seen.append(use_cache)
        assert should_stop is not None and should_stop() is False
        return answers.pop(0)
    monkeypatch.setattr(auth, "resolve_input_uri", fake)
    w = _worker("onvif://u:p@10.0.0.5")
    assert w._resolve_source().endswith(":554/a")
    assert w._resolve_source().endswith(":554/a") and seen == [True]          # kept
    w._fail_streak = videoworker.RERESOLVE_AFTER
    w._resolve_t -= videoworker.RERESOLVE_MIN_S
    assert w._resolve_source().endswith(":8554/a") and seen == [True, False]  # asked the device again
    w._fail_streak = videoworker.RERESOLVE_AFTER
    w._resolve_t -= videoworker.RERESOLVE_MIN_S
    assert w._resolve_source().endswith(":8554/a")                            # failed: previous URL kept


def test_stop_reports_whether_the_thread_ended(qapp):
    w = _worker()
    assert w.stop() is True                                # never started


def test_accel_in_build_looks_at_the_decoders(monkeypatch):
    """The arm64 wheel has no NVIDIA and no Intel decoder: `nova doctor` answered "--accel cuda has a
    decoder in this FFmpeg build" from a table of names (seen on GitHub's ARM runner)."""
    monkeypatch.setattr(videoworker, "HWACCELS", ["drm"])
    monkeypatch.setattr(videoworker, "CODECS_AVAILABLE", {"h264", "h264_v4l2m2m", "hevc_v4l2m2m", "libx264"})
    assert not videoworker.accel_in_build("cuda") and not videoworker.accel_in_build("qsv")
    assert videoworker.accel_in_build("v4l2m2m") and videoworker.accel_in_build("drm") and videoworker.accel_in_build("")
    assert not videoworker.accel_in_build("vaapi") and not videoworker.accel_in_build("nonsense")
    assert videoworker.accel_supported("cuda")           # still a name Nova tries: software when it does not open
    monkeypatch.setattr(videoworker, "CODECS_AVAILABLE", {"h264_cuvid"})
    assert videoworker.accel_in_build("cuda") and videoworker.accel_in_build("nvdec")


def test_audio_that_stops_while_video_flows_reconnects_when_it_is_used(qapp, tmp_path, monkeypatch, caplog):
    """Two of five cameras in a 12-hour soak stopped sending audio on their RTSP connection after 10 and 23
    minutes (video alone on the wire, audio again for a new client): the recordings went on without sound
    until the wall was stopped, and the log said nothing."""
    clip = _write_clip(tmp_path / "quiet.nut", frames=100, audio_s=1)       # 4 s of video, 1 s of audio
    monkeypatch.setenv("NOVA_AUDIO_STALL", "0.5")
    caplog.set_level(logging.DEBUG)

    def play(**on):
        w = _worker(str(clip))
        for k, v in on.items():
            setattr(w, k, v)
        del caplog.records[:]
        with av.open(str(clip)) as c:
            w._stream_loop(SlowContainer(c, 0.01), "quiet")
        return w, any("no audio for" in r.getMessage() and "reconnecting" in r.getMessage() for r in caplog.records)

    w, said = play(rec_on=True)
    assert said and w._a_stall_wait == 1.0             # dropped early: the next wait is twice as long
    assert play(audio_on=True)[1] and play(stream_on=True)[1]
    assert not play()[1]                               # nobody listens and nothing records: no reconnect
    w = _worker(str(clip)); w.rec_on = True; w.ffopts.no_audio = True      # recording with -an
    with av.open(str(clip)) as c:
        del caplog.records[:]
        w._stream_loop(SlowContainer(c, 0.01), "quiet")
    assert not any("no audio for" in r.getMessage() for r in caplog.records)
    monkeypatch.setenv("NOVA_AUDIO_STALL", "0")        # switched off
    assert not play(rec_on=True)[1]
    monkeypatch.setenv("NOVA_AUDIO_STALL", "nonsense")
    assert videoworker._audio_stall_s() == videoworker.AUDIO_STALL_S


def test_a_stream_without_audio_never_waits_for_it(qapp, tmp_path, monkeypatch, caplog):
    silent = _write_clip(tmp_path / "silent.nut", frames=50)                # video alone
    monkeypatch.setenv("NOVA_AUDIO_STALL", "0.01")
    caplog.set_level(logging.DEBUG)
    w = _worker(str(silent)); w.rec_on = True
    with av.open(str(silent)) as c:
        assert not c.streams.audio
        w._stream_loop(SlowContainer(c, 0.005), "silent")
    assert not any("no audio for" in r.getMessage() for r in caplog.records)


class Pauses(SlowContainer):
    """A camera that sends nothing for `pause` seconds before its video packet number `at`, then goes on."""
    def __init__(self, c, delay, at, pause):
        super().__init__(c, delay)
        self.at, self.pause = at, pause

    def demux(self, *s):
        n = 0
        for p in super().demux(*s):
            if p.stream.type == "video":
                n += 1
                if n == self.at:
                    time.sleep(self.pause)
            yield p


def test_picture_and_sound_that_come_back_on_their_connection_are_in_the_log(qapp, tmp_path, monkeypatch, caplog):
    """A camera paused sound and picture for 8 s and went on by itself on the same connection. Nothing
    reconnected and no watchdog was due, so the recording had a hole and the log not a word about it."""
    clip = _write_clip(tmp_path / "pause.nut", frames=100, audio_s=4)
    monkeypatch.setattr(videoworker, "GAP_SAID_S", 0.3)
    caplog.set_level(logging.DEBUG)

    def play(pause):
        w = _worker(str(clip))
        del caplog.records[:]
        with av.open(str(clip)) as c:
            w._stream_loop(Pauses(c, 0.005, at=40, pause=pause), "pause")
        return [r.getMessage() for r in caplog.records if "on this connection and is back" in r.getMessage()]

    said = play(0.7)
    picture = [m for m in said if "the picture was gone for 1 s" in m]
    assert len(picture) == 1 and "the longest wait for one was 1 s" in picture[0], said
    assert any("the sound was gone for 1 s" in m for m in said), said
    assert play(0.0) == []


class ClockRestarts(SlowContainer):
    """A camera whose clock starts again: from the video packet number `at` on, the video timestamps
    are `back` seconds lower and no audio packet comes any more."""
    def __init__(self, c, delay, at, back, audio_goes=True):
        super().__init__(c, delay)
        self.at, self.back, self.audio_goes = at, back, audio_goes

    def demux(self, *s):
        n = 0
        for p in super().demux(*s):
            if p.stream.type == "video":
                n += 1
                if n >= self.at and p.pts is not None:
                    shift = int(self.back / p.time_base)
                    p.pts -= shift
                    p.dts -= shift
            elif n >= self.at and self.audio_goes:
                continue
            yield p


def test_audio_that_stops_when_the_camera_s_clock_starts_again_is_fetched_within_seconds(qapp, tmp_path, monkeypatch, caplog):
    """Four cameras of one make count time in 1/360000 s in 32 bits. Every 3 h 18 min 50 s the counter
    starts again: the video timestamps go back by 2^30 (11930 s) and the camera sends no more audio to
    the sessions that exist (captured on the wire). The watchdog waited its 30 s each time, seven times a
    day per camera; timestamps that go back this far say at once what has happened."""
    clip = _write_clip(tmp_path / "wrap.nut", frames=100, audio_s=4)        # 4 s of both
    monkeypatch.setenv("NOVA_AUDIO_STALL", "30")
    monkeypatch.setattr(videoworker, "AUDIO_AFTER_BACK_S", 0.4)
    caplog.set_level(logging.DEBUG)

    def play(**kw):
        w = _worker(str(clip)); w.rec_on = True
        del caplog.records[:]
        t = time.monotonic()
        with av.open(str(clip)) as c:
            w._stream_loop(ClockRestarts(c, 0.01, **kw), "wrap")
        said = [r.getMessage() for r in caplog.records if "no audio for" in r.getMessage()]
        return w, said, time.monotonic() - t

    w, said, took = play(at=30, back=2 ** 30 / 90000)
    assert said and "since the video timestamps went back 11930 s" in said[0]   # (30 s would outlast the clip)
    assert w._a_stall_wait == 60.0                     # it had its audio for a second only: asked less often
    assert any("the video timestamps went back 11930 s" in r.getMessage() for r in caplog.records)
    assert not play(at=30, back=2 ** 30 / 90000, audio_goes=False)[1]      # the audio goes on: nothing to fetch
    assert not play(at=30, back=1.0)[1]                                    # a second back is no new clock: the usual wait
    monkeypatch.setenv("NOVA_AUDIO_STALL", "0")                            # switched off stays switched off
    assert not play(at=30, back=2 ** 30 / 90000)[1]


# ---------------------------------------------------------------- a CPU that one thread is not enough for
def _feed(load, seconds, worked, every=None):
    """Video packets for `seconds`, each taking `worked` s, one every `every` s (None: as fast as they
    are done, which is what a thread that is behind sees).  The first verdict and when it came."""
    t = 0.0
    while t < seconds:
        verdict = load.add(t, worked, 1)
        if verdict is not None:
            return verdict, t + worked
        t += max(worked, every or 0.0)
    return None, t


def test_load_tells_a_thread_that_falls_behind_from_one_that_is_merely_busy():
    # an Atom D525 on a 1080p camera at 25 fps: 58 ms a picture, 17 a second come out
    verdict, when = _feed(videoworker._Load(25), 5, 0.058)
    assert verdict == pytest.approx(0.058, rel=0.02) and 4.0 <= when < 4.2    # the second stretch: see below
    # the same camera on a machine that decodes it in 5 ms: the thread waits most of the time
    assert _feed(videoworker._Load(25), 10, 0.005, every=0.04) == (None, pytest.approx(10, abs=0.1))
    # a file, or the burst a camera opens with: busy all the time, and far ahead of the frame rate
    assert _feed(videoworker._Load(25), 10, 0.004)[0] is None
    # a 10 fps camera whose pictures take 85 ms: it keeps up, with little to spare; at 95 ms it is at the limit
    assert _feed(videoworker._Load(10), 10, 0.085, every=0.1)[0] is None
    assert _feed(videoworker._Load(10), 10, 0.095, every=0.1)[0] == pytest.approx(0.095, rel=0.02)


def test_a_connections_first_stretch_is_no_verdict():
    """A Raspberry Pi 3 B+ showing and recording a 10 fps camera: 97 ms a picture for the two seconds in
    which the recorder and its encoder started, 40 ms after them.  The decoder got a second thread by a
    reconnection, which left a hole at the start of the file (and the camera, at its limit of sessions,
    kept the board out for 46 s)."""
    load, t = videoworker._Load(10), 0.0
    while t < 2.2:                                        # the start: at the limit
        assert load.add(t, 0.097, 1) is None
        t += 0.1
    while t < 12:                                         # and then as the camera is on this board
        assert load.add(t, 0.040, 1) is None
        t += 0.1
    slow, t = videoworker._Load(10), 0.0                  # a thread that stays behind is told one stretch later
    while t < 2.2:
        assert slow.add(t, 0.097, 1) is None
        t += 0.1
    said = None
    while said is None and t < 6:
        said = slow.add(t, 0.097, 1)
        t += 0.1
    assert said == pytest.approx(0.097, rel=0.02) and 4.0 <= t < 4.4


def test_load_judges_the_stretch_a_dropped_connection_cut_short():
    load = videoworker._Load(25)
    assert _feed(load, 1.5, 0.058)[0] is None            # the camera ended the connection after 1.5 s
    assert load.end(1.5) == pytest.approx(0.058, rel=0.05)
    assert load.end(1.6) is None                          # judged once
    brief = videoworker._Load(25)
    _feed(brief, 0.5, 0.058)
    assert brief.end(0.5) is None                         # too short to say anything
    assert videoworker._Load(25).end(3.0) is None         # no picture at all: not this question


def test_a_decoder_that_falls_behind_gets_frame_threads_and_says_so(qapp, monkeypatch, caplog):
    monkeypatch.setattr(videoworker.os, "cpu_count", lambda: 4)
    caplog.set_level(logging.WARNING)
    w = _worker()
    assert w._slow(None, 25) is None and w._sw_threads == 0
    said = w._slow(0.058, 25)        # 1.45 threads' worth of work, and half as much again
    assert w._sw_threads == 3 and "58 ms" in said and "every 40 ms" in said and "gets 3 threads" in said
    assert "gets 4 threads" in w._slow(0.045, 25) and w._sw_threads == 4       # then twice as many, up to the cores
    assert w._slow(0.045, 25) is None and w._slow(0.045, 25) is None          # nothing left to add: one line, once
    lines = [r.getMessage() for r in caplog.records if "does not keep up" in r.getMessage()]
    assert len(lines) == 1 and "45 ms" in lines[0] and "on 4 threads" in lines[0], lines
    assert "second (smaller) stream" in lines[0] and "--opengl" not in lines[0]     # headless: nothing is converted


def test_threads_named_with_ffmpeg_are_left_as_they_are(qapp, monkeypatch, caplog):
    monkeypatch.setattr(videoworker.os, "cpu_count", lambda: 8)
    caplog.set_level(logging.WARNING)
    w = _worker(headless=False)
    w.dec_opts = {"threads": "2"}
    assert w._slow(0.058, 25) is None and w._sw_threads == 0
    lines = [r.getMessage() for r in caplog.records if "does not keep up" in r.getMessage()]
    assert len(lines) == 1 and "--opengl" in lines[0] and " threads" not in lines[0].split("What needs less")[0]


class RealTime(SlowContainer):
    """demux() as a camera sends: packet k is there at k * delay, whether the reader was ready for it or not."""
    def demux(self, *s):
        t0 = time.monotonic()
        for k, p in enumerate(self.c.demux(*s)):
            wait = t0 + k * self.delay - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            yield p


def test_a_connection_that_falls_behind_comes_back_with_frame_threads(qapp, tmp_path, monkeypatch, caplog):
    """On an old CPU one thread could not decode a 1080p camera at 25 fps: the camera dropped packets and,
    every few seconds, the connection, while three of four cores had nothing to do."""
    clip = _write_clip(tmp_path / "busy.nut", frames=75)
    monkeypatch.setattr(videoworker, "LOAD_JUDGE_S", 0.4)
    monkeypatch.setattr(videoworker.os, "cpu_count", lambda: 4)
    monkeypatch.setattr(videoworker, "cpu_idle", lambda: None)      # whatever else the test machine is doing
    caplog.set_level(logging.INFO)
    real = _VideoDecode.decode

    def slow(self, packet):                  # 50 ms a picture, and the camera sends one every 40 ms
        time.sleep(0.05)
        return real(self, packet)

    w = _worker(str(clip))
    monkeypatch.setattr(_VideoDecode, "decode", slow)
    with av.open(str(clip)) as c:
        w._stream_loop(RealTime(c, 0.04), "busy")
    said = [r.getMessage() for r in caplog.records]
    n = w._sw_threads                        # 2 by the 50 ms; a slow test machine adds to them (a macOS runner: 145 ms)
    assert 2 <= n <= 4, said
    assert any(f"the decoder gets {n} threads from now on" in m and "reconnecting" in m for m in said), said
    assert w._session_frames < 40            # it did not stay to the end of the clip

    monkeypatch.setattr(_VideoDecode, "decode", real)
    monkeypatch.setattr(videoworker, "LOAD_JUDGE_S", 60)      # the next connection is not judged here
    del caplog.records[:]
    with av.open(str(clip)) as c:
        w._stream_loop(RealTime(c, 0.04), "busy")
    said = [r.getMessage() for r in caplog.records]
    assert any(f"First frame (h264, SW, {n} threads)" in m for m in said), said
    assert w._sw_threads == n and not any("threads from now on" in m for m in said), said


def test_behind_is_no_verdict_while_the_machine_has_no_core_to_spare():
    """Eight windows starting at once on a Raspberry Pi 5: a picture took 47 ms through the board's HEVC
    decoder, which needs 16, and the decoder was left for the software one (four times the CPU)."""
    idle = {"s": 0.0}
    load = videoworker._Load(25, lambda: idle["s"])
    t = 0.0
    for stretch in range(4):                         # 58 ms a picture, and 0.1 of a core idle: nobody's verdict
                                                     # (the first stretch of a connection is not counted)
        for _ in range(40):
            assert load.add(t, 0.058, 1) is None
            t += 0.058
            idle["s"] += 0.058 * 0.1
    assert load.late == 3 and load.free == pytest.approx(0.1, abs=0.02)
    verdict = None
    while verdict is None:                           # the same with two cores idle: the thread is too slow
        verdict = load.add(t, 0.058, 1)
        t += 0.058
        idle["s"] += 0.058 * 2.0
    assert verdict == pytest.approx(0.058, rel=0.02) and load.late == 0
    calm = videoworker._Load(25, lambda: 0.0, late=4)                # a new connection takes the count along ...
    assert _feed(calm, 5, 0.004, every=0.04)[0] is None and calm.late == 0      # ... until a stretch is in time
    assert _feed(videoworker._Load(25, lambda: None), 5, 0.058)[0] == pytest.approx(0.058, rel=0.02)   # not known: as before


def test_a_late_picture_on_a_busy_machine_changes_no_decoder_and_is_said_once(qapp, tmp_path, monkeypatch, caplog):
    clip = _write_clip(tmp_path / "starved.nut", frames=60)
    monkeypatch.setattr(videoworker, "LOAD_JUDGE_S", 0.2)
    monkeypatch.setattr(videoworker, "LOAD_LATE_S", 0.6)
    monkeypatch.setattr(videoworker.os, "cpu_count", lambda: 4)
    monkeypatch.setattr(videoworker, "cpu_idle", lambda: 0.0)       # every core busy, all the time
    caplog.set_level(logging.INFO)
    real = _VideoDecode.decode

    def slow(self, packet):                  # 50 ms a picture, and the camera sends one every 40 ms
        time.sleep(0.05)
        return real(self, packet)

    monkeypatch.setattr(_VideoDecode, "decode", slow)
    w = _worker(str(clip), headless=False)
    with av.open(str(clip)) as c:            # the cameras of a wall are still starting: nothing is said yet
        w._stream_loop(RealTime(c, 0.04), "starved")
    said = [r.getMessage() for r in caplog.records]
    assert w._sw_threads == 0 and w._session_frames == 60, said          # no threads, no reconnect: to the end
    assert w._late >= 3 and not any("CPU is busy" in m or "threads from now on" in m for m in said), said
    monkeypatch.setattr(videoworker, "LOAD_SETTLED_S", 0.0)
    for _ in range(2):
        with av.open(str(clip)) as c:
            w._stream_loop(RealTime(c, 0.04), "starved")
    line = _said(caplog, "this machine's CPU is busy")
    assert len(line) == 1, line
    assert "have come late with 0.0 of its 4 cores idle. No other decoder and no thread more would change that" in line[0]
    assert "fewer cameras at once on this machine" in line[0] and "--opengl (the GPU converts the pictures)" in line[0]


def test_a_frame_threaded_decoder_is_drained_before_it_is_let_go(qapp, tmp_path):
    """PyAV frees a decoder under the interpreter lock while FFmpeg waits for the frame threads: a thread
    that still decodes and logs then stops the process for good.  release() leaves them without work."""
    clip = _write_clip(tmp_path / "threads.nut", frames=50)
    w = _worker(str(clip))
    w._sw_threads = 4
    with av.open(str(clip)) as c:
        dec = _VideoDecode(w, c.streams.video[0])
        dec.open()
        assert dec.threads == 4 and dec.base.thread_type & videoworker.ThreadType.FRAME and dec.base.thread_count == 4
        got = 0
        for i, p in enumerate(c.demux(video=0)):
            if p.dts is None or i >= 20:
                break
            got += len(dec.decode(p))
        assert got < 20                                   # pictures are still inside the decoder's threads
        dec.release()
        with pytest.raises(av.error.EOFError):            # drained: it takes no more packets
            dec.base.decode(p)
        dec.release()                                     # and a second call is harmless


def test_a_single_core_has_no_threads_to_add(qapp, monkeypatch, caplog):
    monkeypatch.setattr(videoworker.os, "cpu_count", lambda: 1)
    caplog.set_level(logging.WARNING)
    w = _worker()
    assert w._slow(0.058, 25) is None and w._sw_threads == 0          # no reconnect for nothing
    assert sum("does not keep up" in r.getMessage() for r in caplog.records) == 1


# ---------------------------------------------------------------- an --accel that cannot work on this machine
def _said(caplog, words):
    return [r.getMessage() for r in caplog.records if words in r.getMessage()]


def test_an_accel_the_ffmpeg_build_lacks_is_said_once_and_decoded_in_software(qapp, clip, monkeypatch, caplog):
    """`--accel vaapi` with the wheel from PyPI (a cameras.ini carried over, an AMD or an old NVIDIA GPU):
    the camera ended with `--accel=vaapi is not supported by this FFmpeg/PyAV build`, a black window."""
    monkeypatch.setattr(videoworker, "HWACCELS", ["cuda", "qsv", "drm", "amf"])
    assert videoworker.accel_supported("vaapi") and videoworker.accel_supported("vdpau")       # known names
    assert not videoworker.accel_supported("nonsense")
    caplog.set_level(logging.INFO)
    w = _worker(str(clip), accel="vaapi")
    del w._accel_never                                   # the real one
    w._open_hw_decoder = lambda *a: pytest.fail("nothing is there to open")
    for _ in range(2):                                   # two connections
        with av.open(str(clip)) as c:
            w._stream_loop(c, "clip")
    said = _said(caplog, "cannot work here")
    assert len(said) == 1, said
    assert "--accel=vaapi cannot work here: this FFmpeg build was made without vaapi (it has: cuda, qsv, drm, amf; " \
           "docs/custom-ffmpeg.md builds one that has it). Decoding in software (h264)." in said[0]
    assert len(_said(caplog, "First frame (h264, SW)")) == 2 and not _said(caplog, "tried again")
    assert not w._hw_retry_due()                         # and never tried: the build does not change


def test_an_accel_this_machine_has_no_gpu_for_is_said_once(qapp, clip, monkeypatch, caplog):
    monkeypatch.setattr(videoworker, "accel_obstacle", lambda a: "the NVIDIA card runs on the nouveau driver, and "
                        "NVIDIA's decoder (NVDEC) comes with NVIDIA's own driver only" if a == "cuda" else None)
    monkeypatch.setattr(videoworker, "accel_in_build", lambda a: True)
    caplog.set_level(logging.INFO)
    w = _worker(str(clip), accel="cuda")
    del w._accel_never
    w._open_hw_decoder = lambda *a: pytest.fail("nothing is there to open")
    with av.open(str(clip)) as c:
        w._stream_loop(c, "clip")
    said = _said(caplog, "cannot work here")
    assert len(said) == 1 and "--accel=cuda cannot work here: the NVIDIA card runs on the nouveau driver" in said[0], said
    assert _said(caplog, "First frame (h264, SW)") and not w._hw_retry_due()


def test_a_gpu_decoder_that_does_not_keep_up_stays_and_is_named_once(qapp, caplog):
    """An NVIDIA ION of 2010 decoding a 15 Mbit/s camera through VA-API: 57 ms a picture, one every 40 ms.
    The camera ended the connection every six seconds and the log had nothing but `stream ended`.  For four
    days Nova moved such a camera to the software decoder by itself; on a Raspberry Pi 5 that took a 2160p
    stream off the board's decoder and filled the board.  A decoder that was asked for and delivers pictures
    stays, and the log says what would help."""
    caplog.set_level(logging.WARNING)
    w = _worker(accel="vaapi")
    dec = SimpleNamespace(is_hw=True, name="h264 + vaapi hwaccel", codec_name="h264")
    assert w._slow(0.057, 25, dec) is None
    line = _said(caplog, "the GPU's decoder does not keep up")
    assert len(line) == 1, line
    assert ("the GPU's decoder does not keep up with this camera: a picture takes 57 ms through h264 + vaapi hwaccel "
            "and the camera sends one every 40 ms. It stays in use (--accel=vaapi asked for it, and it delivers "
            "pictures). What helps: the camera's second (smaller) stream;") in line[0]
    assert "this camera without --accel, decoded on the CPU" in line[0]
    assert w._hw_fail is None and w._sw_threads == 0 and not w._hw_retry_due()     # nothing is changed
    assert w._slow(0.060, 25, dec) is None and w._slow(0.060, 25, dec) is None
    assert len(_said(caplog, "the GPU's decoder does not keep up")) == 1           # once
    assert not _said(caplog, "cannot work here") and not _said(caplog, "No working HW decoder")


def _lists(*types):
    """A decoder as PyAV describes it, with hardware configurations for these device types."""
    return SimpleNamespace(name="x", hardware_configs=[SimpleNamespace(device_type=SimpleNamespace(name=t)) for t in types])


def test_a_drm_device_is_for_the_decoders_that_list_it(qapp, monkeypatch):
    """A Raspberry Pi 5's HEVC decoder: FFmpeg with Raspberry Pi's patches lists a DRM device for `hevc`, and
    for nothing else; the wheels list it for no decoder at all."""
    assert videoworker.hwaccel_listed(_lists("drm"), "drm") and not videoworker.hwaccel_listed(_lists("cuda"), "drm")
    assert not videoworker.hwaccel_listed(_lists(), "drm") and not videoworker.hwaccel_listed(object(), "drm")
    assert not videoworker.hwaccel_listed("no such decoder", "drm")
    assert "drm" in videoworker.HWACCEL_WHERE_LISTED and "drm" not in videoworker.HWACCEL_DEDICATED_ONLY
    monkeypatch.setattr(videoworker, "accel_in_build", lambda a: True)
    monkeypatch.setattr(videoworker, "accel_obstacle", lambda a: None)
    w = _worker(accel="drm")
    del w._accel_never
    monkeypatch.setattr(videoworker, "listed_codecs", lambda a: [])                 # the wheel
    assert w._accel_never() == ("no decoder of this FFmpeg build works through a DRM device (docs/custom-ffmpeg.md "
                                "builds the one that decodes HEVC on a Raspberry Pi's decoder)")
    monkeypatch.setattr(videoworker, "listed_codecs", lambda a: ["hevc"])           # the build for the board
    assert w._accel_never() is None
    h264 = SimpleNamespace(name="h264", hardware_configs=[])
    assert w._accel_not_for(h264) == "this FFmpeg build decodes hevc through a DRM device, and the camera sends h264"
    assert w._accel_not_for(_lists("drm")) is None
    w.accel = "vaapi"                                                               # asked of every decoder
    assert w._accel_not_for(h264) is None
    # a Raspberry Pi 4's V4L2 decoder is for H.264: its HEVC camera is told so, not tried every five minutes
    w.accel = "v4l2m2m"
    hevc = SimpleNamespace(name="hevc", hardware_configs=[])
    monkeypatch.setattr(videoworker, "v4l2_decoders", lambda: ["h264"])
    assert w._accel_not_for(h264) is None
    assert w._accel_not_for(hevc) == "this machine's V4L2 decoder takes h264, and the camera sends hevc"
    monkeypatch.setattr(videoworker, "v4l2_decoders", lambda: None)                 # not known: worth a try
    assert w._accel_not_for(hevc) is None


def test_an_accel_that_is_not_for_the_camera_s_codec_is_said_once_and_asked_again_for_another(qapp, clip, monkeypatch, caplog):
    """--accel drm in [defaults] on a Raspberry Pi 5: its H.264 cameras are decoded in software, with one
    line and no new try every five minutes; a camera that is switched to HEVC gets the decoder."""
    monkeypatch.setattr(videoworker, "HWACCELS", ["drm"])
    monkeypatch.setattr(videoworker, "listed_codecs", lambda a: ["hevc"])
    monkeypatch.setattr(videoworker, "hwaccel_listed", lambda codec, a: getattr(codec, "name", codec) == "hevc")
    caplog.set_level(logging.INFO)
    w = _worker(str(clip), accel="drm")
    w._open_hw_decoder = lambda *a: pytest.fail("no decoder for H.264 is there to open")
    for _ in range(2):
        with av.open(str(clip)) as c:
            w._stream_loop(c, "clip")
    said = _said(caplog, "cannot work here")
    assert len(said) == 1, said
    assert ("--accel=drm cannot work here: this FFmpeg build decodes hevc through a DRM device, and the camera "
            "sends h264. Decoding in software (h264).") in said[0]
    assert w._hw_never_codec == "h264" and not w._hw_retry_due() and len(_said(caplog, "First frame (h264, SW)")) == 2

    asked = []
    w._open_hw_decoder = lambda base, name: (asked.append(name), (None, None, "no device in this test"))[1]
    dec = _VideoDecode(w, SimpleNamespace(codec_context=SimpleNamespace(codec=SimpleNamespace(name="hevc"), name="hevc")))
    dec._use_sw = lambda: None
    dec.open()                                             # the same camera, now sending HEVC
    assert asked == ["hevc"] and w._hw_never_codec is None


def test_a_gpu_decoder_is_not_named_for_one_late_stretch(qapp, caplog):
    """Three HEVC cameras starting together on a Raspberry Pi 5 share its one decoder for their first
    pictures: 55 ms for a 2160p picture that needs 16."""
    caplog.set_level(logging.WARNING)
    w = _worker(accel="drm")
    dec = SimpleNamespace(is_hw=True, name="hevc + drm hwaccel", codec_name="hevc")
    assert w._slow(0.055, 20, dec, 0.0, 1) is None and not caplog.records
    # Measured there with three HEVC streams on the decoder: a 2160p picture took 47 ms of its 50, nearly all
    # of it waiting for the decoder's turn, and all 20 pictures a second came out.  That is in time.
    assert w._slow(0.047, 20, dec, 0.0, 5, False) is None and not caplog.records
    assert w._slow(0.055, 20, dec, 0.0, 2) is None and len(_said(caplog, "the GPU's decoder does not keep up")) == 1
    assert w._hw_fail is None                              # said, and the decoder stays
    load = videoworker._Load(20)
    rows = []
    t = 0.0
    while len(rows) < 3:                                  # 65 ms a picture, three of four come out: 1, 2, 3 in a row
        if load.add(t, 0.065, 1) is not None:
            rows.append((load.row, load.short))
        t += 0.065
    assert rows == [(1, True), (2, True), (3, True)]
    for _ in range(100):                                  # in time again for five seconds: counted anew
        assert load.add(t, 0.004, 1) is None
        t += 0.05
    assert load.row == 0
    waiting, t, seen = videoworker._Load(20), 0.0, []     # 47 ms of every 50 at work, and every picture there
    for _ in range(200):
        if waiting.add(t, 0.047, 1) is not None:
            seen.append((waiting.short, waiting.row))
        t += 0.05
    assert seen and set(seen) == {(False, 0)}


def test_vdpau_without_an_x_display_is_said_once(qapp, monkeypatch):
    """`nova record --accel vdpau` over ssh: `Cannot open the X11 display`, and a new try every few minutes."""
    monkeypatch.setattr(videoworker, "accel_in_build", lambda a: True)
    monkeypatch.setattr(videoworker, "accel_obstacle", lambda a: None)
    w = _worker(accel="vdpau")
    del w._accel_never
    monkeypatch.delenv("DISPLAY", raising=False)
    assert "VDPAU decodes through an X display" in w._accel_never()
    monkeypatch.setenv("DISPLAY", ":0")
    assert w._accel_never() is None
    w.accel = "vaapi"
    monkeypatch.delenv("DISPLAY")
    assert w._accel_never() is None


# ---------------------------------------------------------------- whose time it is: the decoder's or the conversion's
def test_load_keeps_the_conversion_s_share_of_a_picture():
    load = videoworker._Load(25)
    t, verdict = 0.0, None
    while verdict is None:
        verdict = load.add(t, 0.070, 1, 0.020)
        t += 0.070
    assert verdict == pytest.approx(0.070, rel=0.02) and load.conv == pytest.approx(0.020, rel=0.02)
    assert load.converting == 0.0                          # the next stretch starts empty


def test_the_decoder_s_threads_are_counted_without_the_conversion(qapp, monkeypatch):
    """A plain window on an old CPU: 54 ms to decode a picture and 20 ms to convert it, one every 40 ms.
    The threads take the decoding off the connection's thread and share what the conversion leaves."""
    monkeypatch.setattr(videoworker.os, "cpu_count", lambda: 8)
    w = _worker(headless=False)
    said = w._slow(0.074, 25, None, 0.020)
    assert "a picture takes 74 ms here (54 ms to decode it, 20 ms to convert it for the window)" in said, said
    assert w._sw_threads == 5 and "gets 5 threads" in said          # 1.5 * 54 / (40 - 20) = 4.05
    w = _worker(headless=False)
    assert "(" not in w._slow(0.058, 25, None, 0.002).split(":")[0]   # 2 ms of 58: not worth a word


def test_a_conversion_that_is_the_slow_part_changes_no_decoder(qapp, monkeypatch, caplog):
    monkeypatch.setattr(videoworker.os, "cpu_count", lambda: 8)
    caplog.set_level(logging.WARNING)
    w = _worker(headless=False)
    assert w._slow(0.045, 25, None, 0.038) is None and w._sw_threads == 0     # 38 ms of the 40 between pictures
    line = _said(caplog, "does not keep up")
    assert len(line) == 1 and ("converting a picture for the window takes 38 ms of the 45 ms a picture takes here, "
                               "and the camera sends one every 40 ms") in line[0], line
    advice = line[0].split("What needs less: ")[1]
    assert advice.startswith("--opengl (the GPU converts the pictures); -f N (fewer pictures shown a second); "
                             "the camera's second (smaller) stream"), advice
    assert "--accel" not in advice and "skip_frame" not in advice
    assert w._slow(0.045, 25, None, 0.038) is None and len(_said(caplog, "does not keep up")) == 1     # once


def test_a_gpu_decoder_is_not_blamed_for_the_conversion(qapp, caplog):
    """Plain windows on the Atom through the GPU's decoder: the card decoded in time and the CPU's conversion of
    each picture took the rest.  The line named the GPU's decoder, and the camera was moved to the software
    decoder: more work for the same CPU."""
    caplog.set_level(logging.WARNING)
    w = _worker(accel="vdpau", headless=False)
    dec = SimpleNamespace(is_hw=True, name="h264 + vdpau hwaccel", codec_name="h264")
    assert w._slow(0.038, 25, dec, 0.024) is None            # 14 ms through the GPU, 24 ms converting
    assert w._hw_fail is None and not w._hw_slow_told
    line = _said(caplog, "does not keep up")
    assert len(line) == 1 and "converting a picture for the window takes 24 ms of the 38 ms" in line[0], line
    assert "GPU's decoder" not in line[0] and "--opengl (the GPU converts the pictures)" in line[0]


def test_a_slow_gpu_decoder_is_named_with_the_conversion_beside_it(qapp, caplog):
    caplog.set_level(logging.WARNING)
    w = _worker(accel="vaapi", headless=False)
    dec = SimpleNamespace(is_hw=True, name="h264 + vaapi hwaccel", codec_name="h264")
    assert w._slow(0.069, 25, dec, 0.012) is None
    said = [r.getMessage() for r in caplog.records][-1]
    assert ("a picture takes 57 ms through h264 + vaapi hwaccel, converting it for the window 12 ms more, and the "
            "camera sends one every 40 ms") in said, said


def test_the_conversion_is_measured_on_a_real_connection(qapp, clip, monkeypatch):
    """What _stream_loop hands to the verdict: the seconds a picture took and, of them, the conversion's."""
    w = _worker(str(clip), headless=False)
    seen = []
    w._slow = lambda per, fps, dec=None, conv=0.0, row=0, short=True: seen.append((per, conv)) and None
    # A clip is read hundreds of times faster than its frame rate.  When the wall clock's second changed
    # while it was read, the display rate's Skipper took that speed for the camera's and showed one picture
    # in a hundred: the others are not converted, and this test failed now and then (two of the install
    # guide's fifteen jobs in one run, one in another).
    monkeypatch.setattr(videoworker.Skipper, "is_skip", lambda self: False)
    real = videoworker._Load.add
    monkeypatch.setattr(videoworker._Load, "add", lambda self, now, worked, pictures, converting=0.0:
                        (seen.append(("add", worked, pictures, converting)), real(self, now, worked, pictures, converting))[1])
    with av.open(str(clip)) as c:
        w._stream_loop(c, "clip")
    adds = [a for a in seen if a[0] == "add" and a[2]]
    assert adds and all(0.0 < a[3] <= a[1] for a in adds), adds[:3]      # a plain window converts every picture shown


# ---------------------------------------------------------------- the HW decoder line
def test_a_hardware_decoder_is_announced_when_it_has_decoded(qapp, caplog):
    """`🚀 HW decoder: h264 + vaapi hwaccel` stood in the log from the moment the decoder opened: also above
    the line that gave it up half a minute later, without a picture (a GPU without its firmware)."""
    caplog.set_level(logging.INFO)
    w = _worker(accel="vaapi")
    dec, _ = _decode(w, FakeCtx(), [(FakeCtx("h264"), "h264 + vaapi hwaccel", None)])
    dec.open()
    assert dec.is_hw and not _said(caplog, "🚀")
    dec.decode(_pkt(0, key=True))
    dec.decode(_pkt(1))
    assert _said(caplog, "🚀") == ["[VideoWorker] 🚀 HW decoder: h264 + vaapi hwaccel"]          # once

    caplog.clear()
    w = _worker(accel="vaapi")
    dec, _ = _decode(w, FakeCtx(), [(FakeCtx("h264", out=lambda p: []), "h264 + vaapi hwaccel", None)])
    dec.open()
    pts = 0
    for gop in range(4):
        for i in range(5):
            dec.decode(_pkt(pts, key=(i == 0)))
            pts += 1
    assert not dec.is_hw and not _said(caplog, "🚀") and _said(caplog, "produced no frames after 3 keyframes")


# ---------------------------------------------------------------- what `nova status` is told
def test_a_camera_that_is_not_on_the_decoder_it_was_given_says_so_for_nova_status(qapp):
    """The line about a decoder that was left for the CPU is a warning, and the quiet presets (-l ERROR,
    -l CRITICAL) do not write warnings: whoever names a decoder could not see that it is not in use."""
    plain = _worker()
    dec, _ = _decode(plain, FakeCtx(), [])
    dec.open()
    assert plain.accel_note() is None                               # no --accel: nothing was asked for

    w = _worker(accel="cuda")
    assert w.accel_note() is None                                   # before the first connection
    hw = FakeCtx("h264_cuvid", out=lambda p: [_frame(p.pts)])
    dec, _ = _decode(w, FakeCtx(), [(None, None, "h264_cuvid: no free session for rtsp://admin:pw@10.0.0.9/1"),
                                    (hw, "h264_cuvid", None)])
    dec.open()
    note = w.accel_note()
    assert note.startswith("--accel cuda is not in use (h264_cuvid: no free session") and note.endswith("): decoded on the CPU")
    assert "admin:pw" not in note and (w.decoder, w.decoder_hw) == ("h264", False)
    dec.decode(_real_pkt(IDR, 0, True))
    w._hw_retry_at = 0
    dec.decode(_real_pkt(IDR, 9000, True))                          # the retry gives a picture: hardware again
    assert dec.is_hw and w.accel_note() is None and (w.decoder, w.decoder_hw) == ("h264_cuvid", True)
