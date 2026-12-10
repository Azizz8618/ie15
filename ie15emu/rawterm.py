"""Необработанный ввод терминала: POSIX и Windows.

Интерактивный сеанс (`ie15emu.__main__.run_line`) читает клавиши по мере
нажатия, а не по строкам: на POSIX для этого служат `termios`/`tty` и
неблокирующий `select` по stdin.  На **нативном Windows** (python.org,
mingw) ни `termios`, ни `select` по консоли нет, и сеанс падал уже на
`import termios`.

Здесь платформенная разница спрятана за одним классом `RawInput`:

* POSIX (в том числе сборки MSYS2/Cygwin, где ``os.name == "posix"``):
  `termios`/`tty` + `select` + `os.read` — как было.
* Windows (``os.name == "nt"``): консоль переводится в режим VT
  (`ENABLE_VIRTUAL_TERMINAL_INPUT` на входе, `ENABLE_VIRTUAL_TERMINAL_PROCESSING`
  на выходе).  Тогда стрелки и F-клавиши приходят теми же
  escape-последовательностями, что и на POSIX, и общий `decode_keys`
  разбирает их одинаково.  `select` с консолью на Windows не работает,
  поэтому ввод собирает фоновый поток в очередь, а `ready()`/`read()`
  отдают её главному циклу.
"""
from __future__ import annotations

import os
import queue
import sys
import threading
import time

#: Нативный Windows (не Cygwin/MSYS2: там os.name == "posix").
IS_WINDOWS = os.name == "nt"

# Биты консольного режима Windows (wincon.h)
_ENABLE_PROCESSED_INPUT = 0x0001
_ENABLE_LINE_INPUT = 0x0002
_ENABLE_ECHO_INPUT = 0x0004
_ENABLE_VIRTUAL_TERMINAL_INPUT = 0x0200
_ENABLE_PROCESSED_OUTPUT = 0x0001
_ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004


class RawInput:
    """Построчный (raw) ввод клавиатуры, единый для POSIX и Windows.

    Использование::

        kb = RawInput().open()          # активен, только если stdin — tty
        ...
        if kb.active and kb.ready(0):
            chunk = kb.read(256)
        ...
        kb.close()

    На POSIX методы `ready`/`read` работают напрямую с дескриптором stdin.
    На Windows `ready` смотрит в очередь, которую наполняет фоновый поток,
    а `read` её сливает; при закрытии восстанавливается исходный режим
    консоли.
    """

    def __init__(self) -> None:
        self.fd: int | None = None
        self.active = False
        # POSIX: дескриптор stdin годится для select (главный цикл включает
        # его в общий select — ввод отзывчив без задержки). Windows: select
        # с консолью не работает, ввод идёт через очередь (kb.ready).
        self.selectable = not IS_WINDOWS
        self._queue: "queue.Queue[bytes] | None" = None
        self._thread: "threading.Thread | None" = None
        self._pending = b""                    # недоданный хвост (Windows)
        self._termios = None                   # POSIX
        self._saved = None                     # POSIX: исходные атрибуты
        self._win_saved = None                 # Windows: (in_mode, out_mode)

    # -- открытие/закрытие ------------------------------------------------
    def open(self, stream=None) -> "RawInput":
        stream = sys.stdin if stream is None else stream
        try:
            if not stream.isatty():
                return self
        except (ValueError, OSError):
            return self
        try:
            self.fd = stream.fileno()
        except (ValueError, OSError):
            return self
        if IS_WINDOWS:
            self._open_windows()
        else:
            self._open_posix()
        self.active = True
        return self

    def _open_posix(self) -> None:
        import termios
        import tty
        self._termios = termios
        self._saved = termios.tcgetattr(self.fd)
        # TCSADRAIN: уже набранное/вставленное до cbreak не затираем
        tty.setcbreak(self.fd, termios.TCSADRAIN)

    def _open_windows(self) -> None:
        self._win_saved = _win_console_modes(self.fd)
        self._queue = queue.Queue()
        self._thread = threading.Thread(target=self._win_reader, daemon=True)
        self._thread.start()

    def _win_reader(self) -> None:
        """Фоновое чтение консоли: select с консолью на Windows не работает."""
        try:
            import msvcrt
        except ImportError:                    # pragma: no cover - резерв
            msvcrt = None
        q = self._queue
        while True:
            try:
                if msvcrt is not None:
                    ch = msvcrt.getwch()
                    if not ch:
                        continue
                    q.put(ch.encode("utf-8", "surrogatepass"))
                else:                          # pragma: no cover - резерв
                    data = os.read(self.fd, 256)
                    if data:
                        q.put(data)
                    else:
                        time.sleep(0.02)
            except (OSError, ValueError):
                break

    def close(self) -> None:
        if not self.active:
            return
        if IS_WINDOWS:
            _win_restore_modes(self.fd, self._win_saved)
            # поток-демон сам завершится вместе с процессом
        elif self._saved is not None and self._termios is not None:
            try:
                self._termios.tcsetattr(self.fd, self._termios.TCSADRAIN,
                                        self._saved)
            except (OSError, ValueError):
                pass
        self.active = False

    # -- опрос/чтение -----------------------------------------------------
    def ready(self, timeout: float = 0.0) -> bool:
        """Готов ли ввод. timeout>0 — подождать его (POSIX: select)."""
        if not self.active:
            return False
        if IS_WINDOWS:
            if self._pending or (self._queue is not None
                                 and not self._queue.empty()):
                return True
            if timeout > 0:
                time.sleep(timeout)
                return bool(self._pending) or (
                    self._queue is not None and not self._queue.empty())
            return False
        import select
        try:
            return bool(select.select([self.fd], [], [], timeout)[0])
        except (OSError, ValueError):
            return False

    def read(self, size: int = 256) -> bytes:
        """До `size` байт ввода (без блокировки)."""
        if not self.active:
            return b""
        if not IS_WINDOWS:
            try:
                return os.read(self.fd, size)
            except (OSError, ValueError):
                return b""
        if not self._pending and self._queue is not None:
            try:
                self._pending = self._queue.get_nowait()
            except queue.Empty:
                self._pending = b""
        data, self._pending = self._pending[:size], self._pending[size:]
        return data


def _win_handle(fd: int):
    """CRT-дескриптор → системный HANDLE (или None)."""
    try:
        import msvcrt
        return msvcrt.get_osfhandle(fd)
    except (ImportError, OSError, ValueError):
        return None


def _win_console_modes(fd: int):
    """Перевести вход/выход консоли в режим VT. Возврат — исходные режимы."""
    try:
        import ctypes
    except ImportError:                        # pragma: no cover
        return None
    kernel32 = ctypes.windll.kernel32
    saved = [None, None]                       # [in_mode, out_mode]

    hin = _win_handle(fd)
    if hin is not None:
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(hin, ctypes.byref(mode)):
            saved[0] = mode.value
            new = (mode.value
                   & ~(_ENABLE_PROCESSED_INPUT
                       | _ENABLE_LINE_INPUT
                       | _ENABLE_ECHO_INPUT))  # raw: без строк/эха
            new |= _ENABLE_VIRTUAL_TERMINAL_INPUT
            kernel32.SetConsoleMode(hin, new)

    try:
        out_fd = sys.stdout.fileno()
    except (ValueError, OSError):
        out_fd = None
    hout = _win_handle(out_fd) if out_fd is not None else None
    if hout is not None:
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(hout, ctypes.byref(mode)):
            saved[1] = mode.value
            new = mode.value | _ENABLE_PROCESSED_OUTPUT \
                | _ENABLE_VIRTUAL_TERMINAL_PROCESSING
            kernel32.SetConsoleMode(hout, new)
    return tuple(saved)


def _win_restore_modes(fd: int, saved) -> None:
    if not saved:
        return
    try:
        import ctypes
    except ImportError:                        # pragma: no cover
        return
    kernel32 = ctypes.windll.kernel32
    in_mode, out_mode = saved
    if in_mode is not None:
        hin = _win_handle(fd)
        if hin is not None:
            try:
                kernel32.SetConsoleMode(hin, in_mode)
            except OSError:
                pass
    if out_mode is not None:
        try:
            out_fd = sys.stdout.fileno()
        except (ValueError, OSError):
            out_fd = None
        hout = _win_handle(out_fd) if out_fd is not None else None
        if hout is not None:
            try:
                kernel32.SetConsoleMode(hout, out_mode)
            except OSError:
                pass
