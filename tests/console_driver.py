"""Run by tests/test_review_console.py, never imported by the suite. Windows only.

`attach PID OUT WHAT`  joins another process's console: WHAT is `screen` (writes the text of its
                       screen buffer to OUT) or `ctrlc` (a Ctrl+C event to every process on it).
`uv CONFIG DIR ...`    what uv is in the launcher's pipe: a parent process of the page.
`pros CONFIG DIR`      the real `pros review`, with one change: its list page takes SLOW seconds,
                       and DIR/started and DIR/finished mark it.
`get URL OUT`          opens a page with a cookie jar and writes its status, or the error's name.
"""

import ctypes
import http.cookiejar
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path


def attach(pid: int, out: Path, what: str) -> None:
    import ctypes.wintypes as w

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = w.HANDLE
    kernel.CreateFileW.argtypes = [
        w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p, w.DWORD, w.DWORD, w.HANDLE,
    ]  # fmt: skip
    kernel.FreeConsole()
    if not kernel.AttachConsole(pid):
        out.write_text(f"ATTACH_FAILED {ctypes.get_last_error()}", "utf-8")
        return
    if what == "ctrlc":
        kernel.SetConsoleCtrlHandler(None, True)  # not this process
        sent = kernel.GenerateConsoleCtrlEvent(0, 0)
        time.sleep(0.3)
        out.write_text("sent" if sent else "NOT_SENT", "utf-8")
        return

    class Info(ctypes.Structure):
        _fields_ = [
            ("size", w._COORD),
            ("cursor", w._COORD),
            ("attributes", w.WORD),
            ("window", w.SMALL_RECT),
            ("maximum", w._COORD),
        ]

    handle = w.HANDLE(kernel.CreateFileW("CONOUT$", 0xC0000000, 3, None, 3, 0, None))
    info, count = Info(), w.DWORD()
    kernel.GetConsoleScreenBufferInfo(handle, ctypes.byref(info))
    text = ctypes.create_unicode_buffer(info.size.X + 1)
    rows = []
    for y in range(info.cursor.Y + 1):
        kernel.ReadConsoleOutputCharacterW(
            handle, text, info.size.X, w._COORD(0, y), ctypes.byref(count)
        )
        rows.append(text[: count.value].rstrip())
    out.write_text("\n".join(rows), "utf-8")


def page(config: str, marks: Path) -> int:
    from shipyap.automation import cli
    from shipyap.review.service import ReviewDesk

    real = ReviewDesk.queue

    def queue(self):
        (marks / "started").touch()
        time.sleep(float(os.environ["SLOW"]))
        (marks / "finished").touch()
        return real(self)

    ReviewDesk.queue = queue
    (marks / "pid").write_text(str(os.getpid()))
    return cli.main(["review", "--config", config, "--port", "0"])


def parent(config: str, marks: str) -> int:
    child = subprocess.Popen([sys.executable, __file__, "pros", config, marks])
    while True:  # like uv, which leaves Ctrl+C to the program it runs
        try:
            return child.wait()
        except KeyboardInterrupt:
            pass


def get(url: str, out: Path) -> None:
    jar = urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), jar)
    try:
        with opener.open(url, timeout=60) as reply:
            reply.read()
            result = str(reply.status)
    except OSError as exc:
        result = type(exc).__name__
    out.write_text(result, "utf-8")


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "attach":
        attach(int(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])
    elif mode == "get":
        get(sys.argv[2], Path(sys.argv[3]))
    elif mode == "uv":
        raise SystemExit(parent(sys.argv[2], sys.argv[3]))
    else:
        raise SystemExit(page(sys.argv[2], Path(sys.argv[3])))
