"""Необработанный ввод терминала: POSIX и Windows (ie15emu.rawterm).

Проверяем, что платформенная разница спрятана за RawInput и что интерактивный
сеанс импортируется там, где `termios`/`tty` недоступны (нативный Windows).

Запуск: python3 tests/test_rawterm.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ie15emu.rawterm import IS_WINDOWS, RawInput


class _FdStream:
    """Поток-обёртка вокруг дескриптора (isatty/fileno для RawInput)."""

    def __init__(self, fd: int) -> None:
        self._fd = fd

    def isatty(self) -> bool:
        return True

    def fileno(self) -> int:
        return self._fd


class _NotTty:
    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        return 0


def test_platform_flag():
    # Нативный Windows — os.name == "nt"; MSYS2/Cygwin — "posix" (там
    # termios/select работают, и путь POSIX остаётся прежним)
    assert IS_WINDOWS == (os.name == "nt")


def test_inactive_when_not_a_tty():
    kb = RawInput().open(_NotTty())
    assert kb.active is False
    assert kb.ready(0) is False
    assert kb.read(10) == b""
    kb.close()                       # закрытие неактивного — безопасно


def test_read_without_open_is_empty():
    kb = RawInput()
    assert kb.active is False
    assert kb.ready(0) is False
    assert kb.read(16) == b""


def test_main_module_imports_here():
    # __main__ должен импортироваться в среде без termios/tty (нативный
    # Windows): раньше он падал на import termios прямо в run_line.
    import ie15emu.__main__ as m
    assert hasattr(m, "run_line")
    assert hasattr(m, "RawInput")


def test_posix_reads_pty():
    # POSIX-путь: клавиши читаются из pty неблокирующе через select/os.read
    if not hasattr(os, "openpty"):
        return                       # Windows без pty — путь недоступен
    master, slave = os.openpty()
    try:
        kb = RawInput().open(_FdStream(slave))
        assert kb.active is True
        os.write(master, b"\x1b[A")          # стрелка вверх (VT-последовательность)
        assert kb.ready(1.0) is True
        assert kb.read(256) == b"\x1b[A"
        kb.close()
    finally:
        os.close(master)
        os.close(slave)


def test_posix_close_restores_and_reopen():
    if not hasattr(os, "openpty"):
        return
    master, slave = os.openpty()
    try:
        kb = RawInput().open(_FdStream(slave))
        assert kb.active
        kb.close()
        assert kb.active is False
        # повторное открытие того же дескриптора — снова активно
        kb2 = RawInput().open(_FdStream(slave))
        assert kb2.active is True
        kb2.close()
    finally:
        os.close(master)
        os.close(slave)


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
    print("все проверки пройдены")
