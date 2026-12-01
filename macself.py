"""macOS: turn into the command given, as a process that answers for itself.

    python macself.py [--venv PYTHON] COMMAND [ARGS ...]

A process started from Terminal or over ssh has that program as its "responsible process": macOS asks it,
not the process, whether the user has allowed something.  For the local network, macOS 15 and later then keep
the process off it once that program has ended: a wall of cameras lost its pictures ten seconds after Terminal
was quit, for good (MacBook Pro M6, macOS 27.0, 2026-12-01; an ssh session that closes does the same).

The launcher therefore starts a camera through this file.  It replaces itself with the camera's process (the
same pid, session, files and environment, as exec does) and has the system make that process responsible for
itself.  macOS then asks the user about Python once, as about any application (System Settings, Privacy &
Security, Local Network), and the cameras play on when Terminal is gone.

--venv PYTHON: COMMAND is Python's application binary itself (the launcher's signed copy, cams.mac_python_app)
and is to run as PYTHON, a virtual environment's interpreter, would: the name goes into __PYVENV_LAUNCHER__,
which is how the framework's own bin/python tells that binary where it was started from.

The call that hands the responsibility over, responsibility_spawnattrs_setdisclaim, is one Apple does not
document.  Where it is missing or refuses, the command is run the plain way, as before.
"""
import ctypes
import os
import sys

POSIX_SPAWN_SETEXEC = 0x0040        # <spawn.h>, Apple's own: posix_spawn replaces this process instead of making one


def become(argv, environ=None, libc=None):
    """Replace this process with argv, responsible for itself.  Returns only when that could not be done:
    the reason, with this process as it was."""
    environ = os.environ if environ is None else environ
    try:
        libc = ctypes.CDLL(None, use_errno=True) if libc is None else libc
        disclaim = libc.responsibility_spawnattrs_setdisclaim
        attr = ctypes.c_void_p()
        rc = libc.posix_spawnattr_init(ctypes.byref(attr))
        if rc:
            return f"posix_spawnattr_init: {os.strerror(rc)}"
        try:
            rc = libc.posix_spawnattr_setflags(ctypes.byref(attr), ctypes.c_short(POSIX_SPAWN_SETEXEC))
            if rc:
                return f"posix_spawnattr_setflags: {os.strerror(rc)}"
            disclaim.argtypes = [ctypes.c_void_p, ctypes.c_int]
            rc = disclaim(ctypes.byref(attr), 1)
            if rc:
                return f"responsibility_spawnattrs_setdisclaim: {os.strerror(rc)}"
            args = (ctypes.c_char_p * (len(argv) + 1))(*[os.fsencode(a) for a in argv], None)
            env = [os.fsencode(f"{k}={v}") for k, v in environ.items()]
            envp = (ctypes.c_char_p * (len(env) + 1))(*env, None)
            libc.posix_spawnp.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p,
                                          ctypes.c_void_p, ctypes.c_void_p]
            rc = libc.posix_spawnp(None, os.fsencode(argv[0]), None, ctypes.byref(attr), args, envp)
            return f"posix_spawn: {os.strerror(rc)}"            # with SETEXEC a return is a failure
        finally:
            libc.posix_spawnattr_destroy(ctypes.byref(attr))
    except (AttributeError, OSError, ValueError, TypeError) as e:
        return f"{type(e).__name__}: {e}"


def main(argv):
    environ = dict(os.environ)
    if len(argv) > 2 and argv[0] == "--venv":
        environ["__PYVENV_LAUNCHER__"] = argv[1]
        argv = argv[2:]
    if not argv or argv[0].startswith("--"):
        sys.exit(__doc__.split("\n\n")[1].strip())
    if sys.platform == "darwin":
        why = become(argv, environ)
        print(f"macself: {argv[0]} runs for the program that started it, not for itself ({why}); "
              f"it will lose the local network when that program ends", file=sys.stderr, flush=True)
    try:
        os.execvpe(argv[0], argv, environ)
    except OSError as e:
        sys.exit(f"macself: {argv[0]}: {e.strerror or e}")


if __name__ == "__main__":
    main(sys.argv[1:])
