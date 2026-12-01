"""macself.py: a camera started by the launcher on macOS 15 and later answers for itself, so that the wall does
not lose the local network when Terminal quits or the ssh session closes."""
import os
import subprocess
import sys

import pytest

import macself
import util

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Libc:
    """What become() asks of libSystem, on record."""
    def __init__(self, spawn_rc=2, disclaim_rc=0, has_call=True):
        self.calls = []
        self.spawn_rc = spawn_rc
        if has_call:
            def disclaim(attr, on):
                self.calls.append(("disclaim", on))
                return disclaim_rc
            self.responsibility_spawnattrs_setdisclaim = disclaim

        def spawnp(pid, path, actions, attr, argv, envp):
            self.calls.append(("spawn", path, [a for a in argv if a is not None], [e for e in envp if e is not None]))
            return self.spawn_rc
        self.posix_spawnp = spawnp

    def posix_spawnattr_init(self, attr):
        self.calls.append(("init",))
        return 0

    def posix_spawnattr_setflags(self, attr, flags):
        self.calls.append(("flags", flags.value))
        return 0

    def posix_spawnattr_destroy(self, attr):
        self.calls.append(("destroy",))
        return 0


def test_become_replaces_the_process_and_hands_the_responsibility_over():
    libc = Libc(spawn_rc=2)
    why = macself.become(["/v/python", "-u", "nova.py", "--camera", "yard cam"], {"A": "1", "PYTHONPATH": "/n"}, libc)
    assert libc.calls == [("init",), ("flags", macself.POSIX_SPAWN_SETEXEC), ("disclaim", 1),
                          ("spawn", b"/v/python", [b"/v/python", b"-u", b"nova.py", b"--camera", b"yard cam"],
                           [b"A=1", b"PYTHONPATH=/n"]),
                          ("destroy",)]
    assert why == f"posix_spawn: {os.strerror(2)}"          # it came back: the command was not started


def test_become_says_why_it_could_not_and_leaves_the_plain_way_open():
    libc = Libc(has_call=False)                             # a macOS without the call
    why = macself.become(["/v/python"], {}, libc)
    assert "responsibility_spawnattrs_setdisclaim" in why and not any(c[0] == "spawn" for c in libc.calls)
    libc = Libc(disclaim_rc=1)
    why = macself.become(["/v/python"], {}, libc)
    assert why.startswith("responsibility_spawnattrs_setdisclaim: ") and not any(c[0] == "spawn" for c in libc.calls)
    assert libc.calls[-1] == ("destroy",)


@pytest.mark.skipif(sys.platform == "win32", reason="exec on Windows starts a second process; the launcher uses macself on macOS only")
def test_the_command_runs_with_its_arguments_and_environment():
    env = dict(os.environ, NOVA_MACSELF_TEST="kept")
    p = subprocess.run([sys.executable, os.path.join(HERE, "macself.py"), sys.executable, "-c",
                        "import os, sys; print(os.environ['NOVA_MACSELF_TEST'], sys.argv[1:])", "a", "b c"],
                       capture_output=True, text=True, env=env, timeout=60)
    assert p.returncode == 0 and p.stdout.strip() == "kept ['a', 'b c']"
    if sys.platform != "darwin":
        assert p.stderr == ""                               # nothing to say where nothing is handed over
    p = subprocess.run([sys.executable, os.path.join(HERE, "macself.py"), "/nonexistent/nova-python"],
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 1 and "macself: /nonexistent/nova-python: " in p.stderr and "Traceback" not in p.stderr
    for bad in ([], ["--venv", "/v/python"], ["--frobnicate", "x"]):
        p = subprocess.run([sys.executable, os.path.join(HERE, "macself.py"), *bad], capture_output=True, text=True, timeout=60)
        assert p.returncode == 1 and "python macself.py [--venv PYTHON] COMMAND" in p.stderr, bad
    # --venv PYTHON: the name the command is to run as, the way the framework's bin/python passes it on
    p = subprocess.run([sys.executable, os.path.join(HERE, "macself.py"), "--venv", "/v/bin/python", "/usr/bin/env"],
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0 and "__PYVENV_LAUNCHER__=/v/bin/python" in p.stdout.splitlines()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS' responsible process")
def test_on_a_mac_the_command_answers_for_itself_under_the_same_pid():
    code = "import os, util; print(os.getpid(), util.answers_for())"
    env = dict(os.environ, PYTHONPATH=HERE)
    plain = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=60)
    if "None" in plain.stdout:
        pytest.skip("this macOS does not say who answers for a process")
    p = subprocess.Popen([sys.executable, os.path.join(HERE, "macself.py"), sys.executable, "-c", code],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    out, err = p.communicate(timeout=60)
    assert p.returncode == 0 and err == "", err
    pid, who = out.strip().split(" ", 1)
    assert int(pid) == p.pid                                # the launcher's pid file and `nova stop` hold
    assert who.startswith(f"({p.pid}, ")                    # and macOS asks this process, not the one that started it
    assert util.answers_for() is None or util.answers_for()[0] != p.pid


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS' responsible process and its codesign")
def test_on_a_mac_a_camera_command_runs_in_this_environment_as_a_python_macos_can_match(tmp_path):
    """The launcher's whole way on a real Mac: a Python.app whose signature names its bundle (a signed copy
    where the installed one does not), started through macself.py: this environment's packages, the launcher's
    pid, answering for itself."""
    import plistlib
    import cams
    binary, why = cams.mac_python_app(sys.executable, str(tmp_path / "cache"))
    if binary is None:
        pytest.skip(f"no Python.app to run as: {why}")
    run, why = cams.answering_for_itself([sys.executable, "-c", "pass"], {}, macos=15,
                                         app=lambda python: (binary, None))
    assert why is None
    if binary:                                              # a copy was needed: signed under the bundle's own name
        app = os.path.dirname(os.path.dirname(os.path.dirname(binary)))
        with open(os.path.join(app, "Contents", "Info.plist"), "rb") as f:
            ident = plistlib.load(f)["CFBundleIdentifier"]
        out = subprocess.run(["codesign", "-dv", app], capture_output=True, text=True)
        assert f"Identifier={ident}\n" in out.stderr and "Info.plist=not bound" not in out.stderr, out.stderr
        assert subprocess.run(["codesign", "--verify", "--strict", app]).returncode == 0
    code = ("import os, sys, util; import av; "
            "print(os.getpid(), sys.prefix == os.environ['WANT_PREFIX'], util.answers_for(), os.environ.get('__PYVENV_LAUNCHER__'))")
    env = dict(os.environ, PYTHONPATH=HERE, WANT_PREFIX=sys.prefix)
    p = subprocess.Popen(run[:-2] + ["-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    out, err = p.communicate(timeout=120)
    assert p.returncode == 0 and err == "", err
    pid, same_prefix, rest = out.strip().split(" ", 2)
    assert int(pid) == p.pid and same_prefix == "True", out
    assert rest.endswith(" None"), out                      # Python took the launcher's name and left no trace of it
    if "None None" not in out:                              # a macOS that says who answers for a process
        assert rest.startswith(f"({p.pid}, "), out

