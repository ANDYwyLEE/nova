"""The masking log filter and the excepthooks: no password reaches a log line or a traceback; FFmpeg's
log threshold follows -l and known noise is demoted or dropped."""
import logging
import os
import sys
import threading

import av.logging
import pytest

import logsync


def capture(fn):
    records = []
    h = logging.Handler()
    h.emit = lambda r: records.append(h.format(r))
    h.setFormatter(logging.Formatter("%(message)s"))
    h.addFilter(logsync.CredentialMaskFilter())
    log = logging.getLogger("test_logsync")
    log.addHandler(h); log.propagate = False
    try:
        fn(log)
    finally:
        log.removeHandler(h)
    return "\n".join(records)


def test_message_args_and_traceback_are_masked():
    def go(log):
        log.error("open %s", "rtsp://admin:S3cret@10.0.0.1/x")
        try:
            raise OSError("failed: 'rtsp://u:pw2@h/y'")
        except OSError:
            log.exception("boom")
    out = capture(go)
    assert "S3cret" not in out and "pw2" not in out
    assert "rtsp://admin:***@10.0.0.1/x" in out and "rtsp://u:***@h/y" in out


def test_uncaught_exceptions_go_through_logging(monkeypatch):
    seen = []
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    h = logging.Handler(); h.emit = lambda r: seen.append(r)
    h.addFilter(logsync.CredentialMaskFilter())
    root = logging.getLogger(); root.addHandler(h)
    try:
        logsync.install_excepthooks()
        t = threading.Thread(target=lambda: (_ for _ in ()).throw(OSError("rtsp://a:pw3@h/z")))
        t.start(); t.join()
    finally:
        root.removeHandler(h)
    assert seen and "pw3" not in seen[0].exc_text and "rtsp://a:***@h/z" in seen[0].exc_text
    # at CRITICAL: a wall runs at -l CRITICAL, and a camera that died of an exception at start left an
    # empty log ("exited with code 1 right after start")
    assert seen[0].levelno == logging.CRITICAL


# ---------------------------------------------------------------- FFmpeg's log through PyAV
@pytest.mark.parametrize("level, threshold", [
    (60, av.logging.FATAL), (logging.CRITICAL, av.logging.FATAL), (logging.ERROR, av.logging.ERROR),
    (35, av.logging.ERROR), (logging.WARNING, av.logging.WARNING), (25, av.logging.WARNING),
    (logging.INFO, av.logging.INFO), (logsync.VERBOSE_LEVEL, av.logging.INFO), (12, av.logging.INFO),
    (logging.DEBUG, av.logging.VERBOSE), (logsync.TRACE_LEVEL, av.logging.DEBUG), (1, av.logging.DEBUG),
])
def test_ffmpeg_threshold_follows_the_nova_level(level, threshold):
    assert logsync.av_threshold(level) == threshold


@pytest.fixture
def root_handler(monkeypatch):
    """A root handler of our own, the root level restored afterwards; records are returned formatted."""
    records = []
    h = logging.Handler()
    h.emit = lambda r: records.append(f"{r.levelno} {r.name} {r.getMessage()}")
    root = logging.getLogger()
    old_level, old_av, old_libav = root.level, av.logging.get_level(), logging.getLogger("libav").level
    root.addHandler(h)
    monkeypatch.delenv("NOVA_AV_LOG", raising=False)
    try:
        yield records, h
    finally:
        root.removeHandler(h)
        root.setLevel(old_level)
        av.logging.set_level(old_av)
        logging.getLogger("libav").setLevel(old_libav)


def test_setup_sets_threshold_logger_and_filters(root_handler, monkeypatch):
    records, h = root_handler
    logging.getLogger().setLevel(logging.INFO)
    logsync.setup_av_logging()
    assert av.logging.get_level() == av.logging.INFO and logging.getLogger("libav").level == logging.INFO
    assert [type(f).__name__ for f in h.filters] == ["AVNoiseFilter", "CredentialMaskFilter"]
    logsync.setup_av_logging()                                   # idempotent: filters are not stacked
    assert [type(f).__name__ for f in h.filters] == ["AVNoiseFilter", "CredentialMaskFilter"]
    # PyOpenGL's "Failed to load library ( 'libOpenGL.so.0' )" before it loads libGL: at -l DEBUG only
    loader = logging.getLogger(logsync.PYOPENGL_LOADER)
    assert not loader.isEnabledFor(logging.INFO) and loader.isEnabledFor(logging.WARNING)
    logging.getLogger().setLevel(logging.DEBUG)
    logsync.setup_av_logging()
    assert loader.isEnabledFor(logging.INFO)
    logging.getLogger().setLevel(logging.INFO)
    logsync.setup_av_logging()
    assert not loader.isEnabledFor(logging.INFO)
    monkeypatch.setenv("NOVA_AV_LOG", "trace")                   # raw: FFmpeg's threshold, no noise rules
    logsync.setup_av_logging()
    assert av.logging.get_level() == av.logging.TRACE and logging.getLogger("libav").level == 1
    assert [type(f).__name__ for f in h.filters] == ["CredentialMaskFilter"]
    monkeypatch.setenv("NOVA_AV_LOG", "loud")
    logsync.setup_av_logging()
    assert av.logging.get_level() == av.logging.INFO and any("NOVA_AV_LOG='loud'" in r for r in records)


def test_noise_is_demoted_or_dropped(root_handler):
    records, h = root_handler
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    logsync.setup_av_logging()
    h264 = logging.getLogger("libav.h264")
    h264.error("non-existing PPS 0 referenced")                  # joining between keyframes: DEBUG, hidden at INFO
    h264.error("Could not find ref with POC 12")
    h264.warning("SEI type 5 overread by 8 bits")
    logging.getLogger("libav.flv").warning("Failed to update header with correct duration.")
    logging.getLogger("libav.h264_videotoolbox").warning("Color range not set for nv12. Using MPEG range.")
    logging.getLogger("libav.swscaler").warning("deprecated pixel format used, make sure you did set range correctly")
    h264.error("a real error")
    logging.getLogger("other").error("non-existing PPS 0 referenced")   # not FFmpeg's: untouched
    assert records == ["40 libav.h264 a real error", "40 other non-existing PPS 0 referenced"]
    root.setLevel(logsync.TRACE_LEVEL)
    logsync.setup_av_logging()
    records.clear()
    h264.error("non-existing PPS 0 referenced")
    h264.log(5, "nal_unit_type: 5(IDR), nal_ref_idc: 3")        # one per NAL unit: dropped even at TRACE
    h264.log(5, "Reinit context to 1920x1088, pix_fmt: yuv420p")
    assert records == ["10 libav.h264 non-existing PPS 0 referenced",
                       "5 libav.h264 Reinit context to 1920x1088, pix_fmt: yuv420p"]


def test_the_scaler_s_line_about_a_full_range_picture_is_debug(root_handler):
    """The line as the scaler itself says it: a full-range picture (yuvj420p) converted for a window without
    --opengl left `deprecated pixel format used, make sure you did set range correctly` in the log of every
    start, as a warning (a 25 fps HEVC camera on the MacBook Pro, December 2026)."""
    import av
    import dispframe
    records, h = root_handler
    root = logging.getLogger()
    skip = av.logging.get_skip_repeated()
    av.logging.set_skip_repeated(False)                          # PyAV keeps the second of two equal lines to itself
    try:
        root.setLevel(logging.DEBUG)
        logsync.setup_av_logging()
        dispframe.rgba_array(av.VideoFrame(64, 48, "yuvj420p"))
        assert [r for r in records if "deprecated pixel format used" in r and r.startswith("10 libav.")], records
        root.setLevel(logging.INFO)
        logsync.setup_av_logging()
        records.clear()
        dispframe.rgba_array(av.VideoFrame(64, 48, "yuvj420p"))
        assert records == []
    finally:
        av.logging.set_skip_repeated(skip)


def test_pyavs_unused_option_report_for_nova_s_protocol_options_is_debug(root_handler):
    records, h = root_handler
    logging.getLogger().setLevel(logging.INFO)
    logsync.setup_av_logging()
    out = logging.getLogger("av.container.output")
    out.warning("Some options were not used: {'rtmp_flush_interval': '1'}")        # PyAV before 19.0.2: expected
    out.warning("Some options were not used: {'flvflags': 'nope', 'rtmp_flush_interval': '1'}")   # a real one
    assert records == ["30 av.container.output Some options were not used: {'flvflags': 'nope', 'rtmp_flush_interval': '1'}"]


def test_av_quiet_restores_the_threshold(root_handler):
    av.logging.set_level(av.logging.INFO)
    with logsync.av_quiet():
        assert av.logging.get_level() == av.logging.FATAL
    assert av.logging.get_level() == av.logging.INFO
    av.logging.set_level(None)
    with logsync.av_quiet():
        pass
    assert av.logging.get_level() is None


def test_libva_s_own_messages_follow_the_level(monkeypatch):
    """Quick Sync on Linux runs on libva, which prints four "libva info:" lines to stderr at every device
    open: 36 raw lines in the log of one recording camera, whatever -l said."""
    monkeypatch.delenv("LIBVA_MESSAGING_LEVEL", raising=False)
    monkeypatch.setattr(logsync, "_libva_level_ours", False)
    for level, want in ((logsync.TRACE_LEVEL, "2"), (logging.DEBUG, "2"), (logsync.VERBOSE_LEVEL, "1"),
                        (logging.INFO, "1"), (logging.ERROR, "1"), (logging.CRITICAL, "0")):
        logsync.libva_level(level)
        assert os.environ["LIBVA_MESSAGING_LEVEL"] == want, level
    logsync.libva_level(logging.CRITICAL, raw=True)              # NOVA_AV_LOG: everything
    assert os.environ["LIBVA_MESSAGING_LEVEL"] == "2"
    monkeypatch.setattr(logsync, "_libva_level_ours", False)     # set by the user before Nova started
    monkeypatch.setenv("LIBVA_MESSAGING_LEVEL", "2")
    logsync.libva_level(logging.CRITICAL)
    assert os.environ["LIBVA_MESSAGING_LEVEL"] == "2"


def test_the_first_error_line_survives_the_ones_that_repeat():
    """A decoder was given up after thirty packets: FFmpeg had said why at the first ("Unsupported sw
    format: yuvj420p") and then `get_buffer() failed` twice a packet, which was all that was left."""
    import time
    logsync.setup_av_logging()
    t0 = time.time()
    lib = logging.getLogger("libav.h264")
    lib.error("Unsupported sw format: yuvj420p")
    lib.error("Failed setup for format vdpau: hwaccel initialisation returned error.")
    for _ in range(200):
        lib.error("get_buffer() failed")
        lib.error("no frame!")
    lib.warning("a warning is not an error")
    assert logsync.recent_av_errors(t0) == ["Unsupported sw format: yuvj420p",
                                            "Failed setup for format vdpau: hwaccel initialisation returned error",
                                            "get_buffer() failed"]
    assert logsync.recent_av_errors(t0, limit=10)[-1] == "no frame!"
    assert logsync.recent_av_errors(time.time() + 5) == []
