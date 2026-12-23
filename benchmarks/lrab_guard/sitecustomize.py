"""Loaded by every Python process a benchmarked model starts. Refuses writes outside the task folder, network and other programs.

This stops accidents by a small model. It is not a sandbox against hostile code.
"""
import os
import sys

_ROOT = os.environ.get("LRAB_GUARD_ROOT")
if _ROOT:
    _OK = tuple(os.path.normcase(os.path.realpath(p)) for p in (_ROOT, os.environ["LRAB_GUARD_TEMP"]))
    _WRITE = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
    _PATHS = {"os.remove": 1, "os.rmdir": 1, "os.mkdir": 1, "os.rename": 2, "os.truncate": 1, "os.link": 2, "os.symlink": 2,
              "shutil.rmtree": 1, "shutil.move": 2, "os.startfile": 0}

    def _check(path):
        if isinstance(path, int):
            return
        full = os.path.normcase(os.path.realpath(os.fsdecode(path)))
        if full.endswith("nul") or any(full == ok or full.startswith(ok + os.sep) for ok in _OK):
            return
        raise PermissionError(f"This benchmark only allows changes inside the task folder: {path}")

    def _hook(event, args):
        if event == "open":
            path, mode, flags = args
            if (isinstance(mode, str) and any(c in mode for c in "wax+")) or (mode is None and flags & _WRITE):
                _check(path)
        elif event in _PATHS:
            if not _PATHS[event]:
                raise PermissionError("This benchmark does not open other programs.")
            for p in args[:_PATHS[event]]:
                _check(p)
        elif event in ("socket.connect", "socket.getaddrinfo", "socket.bind", "os.system", "os.exec", "os.spawn"):
            raise PermissionError("This benchmark does not allow network access or other programs from scripts.")
        elif event == "subprocess.Popen":
            exe, argv = args[0], args[1]
            name = os.path.basename(str(exe or (argv if isinstance(argv, str) else argv[0]))).lower()
            if not name.startswith("python"):
                raise PermissionError("Scripts in this benchmark may only start Python.")

    sys.addaudithook(_hook)
