"""Stdlib-only helpers for waiting on or reacting to another process's exit.

Uses native OS wait primitives where available (`os.pidfd_open` on Linux, `select.kqueue` on macOS and BSD) and falls back to polling on other platforms (including Windows `OpenProcess`). Passing a non-positive `pid` to `wait_pid` or `watch_pid` raises `ValueError`.

```{python}
import os

os.environ["WATCHPID_DEMO"] = str(os.getpid())
assert parent_pid("WATCHPID_DEMO") == os.getpid()
del os.environ["WATCHPID_DEMO"]
```
"""
# - title: Process exit watchers

__version__ = "0.1.2"

import errno, logging, os, select, sys, threading, time
from collections.abc import Callable

__all__ = ["__version__", "watch_parent", "watch_pid", "wait_pid", "parent_pid"]

_log = logging.getLogger("watchpid")


def watch_parent(
    callback: Callable[[], None], # Zero-argument callable invoked when the parent process exits
    *,
    env: str = "JPY_PARENT_PID",  # Environment variable holding the parent PID
    timeout: float | None = None, # Maximum seconds to wait (`None` waits indefinitely)
    poll: float = 0.1,            # Polling interval in seconds when native OS waiters are unavailable
    daemon: bool = True,          # Run watcher thread as a daemon thread?
    name: str = "watchpid-parent",# Name for the watcher thread
) -> threading.Thread | None:     # Started watcher `Thread`, or `None` when `env` is unset or invalid
    "Watch the parent PID named by `env` and invoke `callback` when it exits, returning `None` if unset or invalid."
    pid = parent_pid(env)
    return None if pid is None else watch_pid(pid, callback, timeout=timeout, poll=poll, daemon=daemon, name=name)


def watch_pid(
    pid: int,                     # Positive OS process ID to watch
    callback: Callable[[], None], # Zero-argument callable invoked if `pid` exits before `timeout`
    *,
    timeout: float | None = None, # Maximum seconds to wait (`None` waits indefinitely)
    poll: float = 0.1,            # Polling interval in seconds when native OS waiters are unavailable
    daemon: bool = True,          # Run watcher thread as a daemon thread?
    name: str | None = None,      # Thread name (defaults to `f"watchpid-{pid}"`)
) -> threading.Thread:            # Started background `Thread`
    "Start a background thread that invokes `callback` when `pid` exits; callback exceptions are logged."
    def run():
        try:
            if wait_pid(pid, timeout=timeout, poll=poll): callback()
        except Exception: _log.exception("watchpid callback for pid %s failed", pid)
    thread = threading.Thread(target=run, daemon=daemon, name=name or f"watchpid-{pid}")
    thread.start()
    return thread


def wait_pid(
    pid: int,                     # Positive OS process ID to wait on
    timeout: float | None = None, # Maximum seconds to wait (`None` waits indefinitely)
    poll: float = 0.1,            # Polling interval in seconds when native OS waiters are unavailable
) -> bool:                        # `True` when `pid` has exited, `False` on timeout
    "Block until process `pid` exits (using `pidfd_open`, `kqueue`, or polling), returning `False` on timeout."
    if pid <= 0: raise ValueError("pid must be positive")
    if not _pid_exists(pid): return True
    for waiter in (_wait_pidfd, _wait_kqueue):
        if (res := waiter(pid, timeout)) is not None: return res
    return _wait_poll(pid, timeout, poll)


def parent_pid(
    env: str = "JPY_PARENT_PID", # Environment variable holding an integer PID
) -> int | None:                 # Parsed PID > 1, or `None` when unset, invalid, or `<= 1`
    "Return the parent PID from `env`, or `None` when unset, non-integer, or `<= 1` (such as `init`)."
    try: pid = int(os.environ.get(env) or 0)
    except ValueError: return None
    return pid if pid > 1 else None


if sys.platform == "win32":
    def _pid_exists(pid:int)->bool:
        "True if `pid` is running. Uses OpenProcess; `os.kill(pid,0)` would kill it on Windows."
        import ctypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        PROCESS_QUERY_LIMITED_INFORMATION, STILL_ACTIVE, ERROR_ACCESS_DENIED = 0x1000, 259, 5
        h = k.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h: return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        try:
            code = ctypes.c_ulong()
            if not k.GetExitCodeProcess(h, ctypes.byref(code)): return True
            return code.value == STILL_ACTIVE
        finally: k.CloseHandle(h)
else:
    def _pid_exists(pid:int)->bool:
        "True if `pid` is running (POSIX). Note: an unreaped child stays 'alive' until waited on."
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError: return False
        except PermissionError: return True


def _wait_pidfd(pid:int, timeout:float|None)->bool|None:
    pidfd_open = getattr(os, "pidfd_open", None)
    if pidfd_open is None: return None
    try: fd = pidfd_open(pid)
    except ProcessLookupError: return True
    except OSError: return None
    try:
        ready, _, _ = select.select([fd], [], [], timeout)
        return bool(ready)
    finally: os.close(fd)


def _wait_kqueue(pid:int, timeout:float|None)->bool|None:
    if not hasattr(select, "kqueue"): return None
    kq = None
    try:
        kq = select.kqueue()
        event = select.kevent(pid, filter=select.KQ_FILTER_PROC,
            flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE | select.KQ_EV_ONESHOT, fflags=select.KQ_NOTE_EXIT)
        kq.control([event], 0, 0)
        return bool(kq.control(None, 1, timeout))
    except OSError as exc:
        if exc.errno == errno.ESRCH: return True
        return None
    finally:
        if kq is not None: kq.close()


def _wait_poll(pid:int, timeout:float|None, poll:float)->bool:
    end = None if timeout is None else time.monotonic() + timeout
    while _pid_exists(pid):
        if end is not None:
            rem = end - time.monotonic()
            if rem <= 0: return False
            time.sleep(min(poll, rem))
        else: time.sleep(poll)
    return True
