"""CLI эмулятора терминала «Электроника 15ИЭ-00-013».

Примеры:
  # отладка экрана без сети (скрипт событий)
  python3 -m ie15emu --script demo --png shots/demo.png

  # терминал к линии tty SIMH БЭСМ-6 напрямую (токовая петля поверх TCP)
  python3 -m ie15emu --line tcp://127.0.0.1:4202 --png shots/besm6.png

  # тот же терминал, но через SSH-канал (см. besm6/ssh_bridge.py)
  python3 -m ie15emu --line ssh://ie15@127.0.0.1:2222 --password ie15
"""
from __future__ import annotations

import argparse
import configparser
import os
import select
import sys
import time
from pathlib import Path

from . import COLS, MAX_COLS, ROWS, __version__
from .charset import Charset, encode_koi7
from .keyboard import DEFAULT_LAYOUT, decode_keys, group_paste, key_to_bytes
from .link import LinkError, open_link
from .parser import Parser
from .render import to_png_bytes, to_text
from .session import CHECK_INTERVAL, DEFAULT_BUFFER, PULSE_INTERVAL, TerminalSession
from .undo import DEFAULT_UNDO

from .hardterm import Output
from .rawterm import RawInput

DRAW_MIN_GAP = 0.015   # с, минимальный интервал между кадрами
                       # (защита от потока перерисовок при мыши)

ROM_DEFAULT = Path(__file__).resolve().parent.parent / "rom"
CONF_DEFAULT = ROM_DEFAULT.parent / "ie15.conf"

# Вывод в терминал. На «жёстком» терминале (ASCII-локаль, нет юникодного
# шрифта) Output подставляет латиницу вместо кириллицы и ASCII вместо
# псевдографики — иначе первый же русский знак обрывает сеанс
# UnicodeEncodeError. Управляющие последовательности (ESC …) в
# подстраховку не попадают: они всегда ASCII.
OUT = Output()


def load_conf(path: str | None = None) -> configparser.ConfigParser:
    """Читает ie15.conf (рядом с пакетом, если путь не указан).

    optionxform=str — опции [keys] чувствительны к знаку (это нажатия,
    а не имена настроек); interpolation=None — «%» и «$» в значениях
    читаются как есть."""
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str
    p = Path(path).expanduser() if path else CONF_DEFAULT
    if p.is_file():
        cp.read(p, encoding="utf-8")
    return cp


def keymap_from_conf(cp: configparser.ConfigParser) -> dict[str, str]:
    """Переназначение клавиш из [keys]: «что прислал терминал = что
    набирать». Ключ/значение — знак, строка, KEY-имя или код «\\xNN»
    (УП от Ctrl+клавиша); пустое значение гасит клавишу. Если терминал
    говорит по CSI-u (kitty/foot/wezterm/xterm modifyOtherKeys), ключом
    бывает и нажатие с модификатором: «ctrl+Б = <» — тогда сочетания
    не дублируют обычные знаки. Знак «=» ключом не выразить."""
    if not cp.has_section("keys"):
        return {}
    from .keyboard import normalize_combo, unescape_key
    return {normalize_combo(unescape_key(k)): unescape_key(v)
            for k, v in cp.items("keys")}


def line_url_from_conf(cp: configparser.ConfigParser) -> str | None:
    """URL линии из секции [line]: ssh://user@server:ssh_port[?port=...] |
    tcp://server:port.

    Для ssh порт ДКС-линии из [line] port (один/список/диапазон) едет
    параметром ?port= — мост по нему сам перебирает линии Э-60.
    """
    server = cp.get("line", "server", fallback="") if cp.has_section("line") else ""
    if not server:
        return None
    port = cp.get("line", "port", fallback="4202-4223")
    if cp.get("line", "type", fallback="tcp").lower() == "ssh":
        user = cp.get("ssh", "user", fallback="ie15")
        sport = cp.get("line", "ssh_port", fallback="2222")
        url = f"ssh://{user}@{server}:{sport}"
        if str(port).strip() not in (sport, ""):
            url += f"?port={str(port).strip()}"
        return url
    return f"tcp://{server}:{port}"


def say(msg: str) -> None:
    """Сообщение пользователю: перенос по 80 знаков, слова не разрывать."""
    import textwrap
    for ln in textwrap.wrap(msg, width=COLS) or [""]:
        OUT.write(ln + "\n")


def apply_port(url: str | None, spec: str) -> str:
    """Спецификация портов (--port) становится портовой частью URL линии;
    без URL — tcp://127.0.0.1:<spec> (дефолт стоячего запуска).

    У ssh:// спецификация линий Э-60 живёт в параметре ?port= (порт в URL
    — это порт самого моста), --port заменяет именно его.
    """
    if url and url.startswith("stdio"):
        return url                       # локальная линия — порта нет
    if not url or "://" not in url:
        return f"tcp://127.0.0.1:{spec}"
    head, _, rest = url.partition("://")
    if "?" in rest:                       # «:port?param…» — порт в параметре
        stem, _, tail = rest.partition("?")
        kv = [p for p in tail.split("&") if p and not p.startswith("port=")]
        kv.append("port=" + str(spec))
        out = f"{head}://{stem}"
        if kv:
            out += "?" + "&".join(kv)
        return out
    if head == "ssh":
        # у ssh:порт в URL — это мост; линии Э-60 кладём в ?port=
        return f"{head}://{rest}?port={spec}"
    pre, colon, last = rest.rpartition(":")
    if colon and (not last or last[0].isdigit() or last[0] == "-"):
        return f"{head}://{pre}:{spec}"        # порт есть — заменяем
    return f"{head}://{rest}:{spec}"           # порта нет — добавляем


def apply_conf(ns, cp: configparser.ConfigParser):
    """Значения из конфига туда, где CLI-аргумент не задан (None/false)."""
    if ns.line is None and not getattr(ns, "script", None):
        ns.line = line_url_from_conf(cp)
    # --port (один/список/диапазон) важнее порта в URL --line/конфига;
    # без URL вовсе — стоячая локальная линия с этим диапазоном
    if getattr(ns, "port", None) and not getattr(ns, "script", None):
        ns.line = apply_port(ns.line, ns.port)
    if ns.mode is None:
        ns.mode = cp.get("terminal", "mode", fallback="host") or "host"
    if ns.sets is None:
        ns.sets = cp.get("terminal", "sets", fallback="2") or "2"
    if not ns.koi7:
        ns.koi7 = cp.getboolean("terminal", "koi7", fallback=False)
    if ns.layout is None:
        lay = cp.get("terminal", "layout", fallback="").strip().lower()
        ns.layout = lay or None    # "" — не задано; "off" снимет разбор в main()
    if ns.password is None:
        ns.password = cp.get("ssh", "password", fallback="") or None
    if ns.keyfile is None:
        kf = cp.get("ssh", "keyfile", fallback="")
        kf = str(Path(kf).expanduser()) if kf else ""
        # закрытый ключ по умолчанию — только если файл существует
        ns.keyfile = kf if kf and Path(kf).is_file() else None
    if getattr(ns, "history", None) is None:
        ns.history = cp.get("terminal", "history", fallback="1000") or "1000"
    if getattr(ns, "undo", None) is None:
        # глубина отмены правок набора (АВТОНОМНО); 0 — отмена выключена
        ns.undo = cp.get("terminal", "undo", fallback=str(DEFAULT_UNDO)) \
            or str(DEFAULT_UNDO)
    if getattr(ns, "cols", None) is None:
        # ширина кадра: 80 у настоящего 15ИЭ, до 130 — чтобы смотреть
        # широкую выдачу (АЦПУ-128; программа ЛИСТ в КРАБе)
        ns.cols = cp.get("terminal", "cols", fallback="") or ""
    if getattr(ns, "buffer", None) is None:
        # предел буфера набора в АВТОНОМНО (знаков); 0 — не ограничивать
        ns.buffer = cp.get("terminal", "buffer",
                           fallback=str(DEFAULT_BUFFER)) or str(DEFAULT_BUFFER)
    if getattr(ns, "pulse", None) is None:
        # «пробел поддержки» в линию (сек); 0 — выключен
        ns.pulse = cp.get("terminal", "pulse", fallback="60") or "60"
    if getattr(ns, "check", None) is None:
        # проверка живости линии (моста) (сек); 0 — выключена
        ns.check = cp.get("terminal", "check", fallback="60") or "60"
    if getattr(ns, "nabor", None) is None:
        term = "terminal" if cp.has_section("terminal") else None
        nb = cp.get(term, "nabor", fallback="") if term else ""
        if not nb:                       # устаревшие ключи: charset > sets
            ch = getattr(ns, "charset", None) or (
                cp.get(term, "charset", fallback="") if term else "")
            if ch == "n1":
                nb = "n1"
            elif ch == "n0":
                nb = "n0" if ns.sets == "1" else "n2"
            elif ns.sets == "1":
                nb = "n0"
            else:
                nb = "n2"
        ns.nabor = nb
    ns.keymap = keymap_from_conf(cp)
    if not getattr(ns, "mouse", None):
        # мышь терминала отдана эмулятору: колесо листает «историю» выдачи
        # (циклической прокрутки нет); mouse = off — листает сам терминал
        ns.mouse = cp.getboolean("terminal", "mouse", fallback=True)
    if getattr(ns, "show_help", None):
        # --show-help задан явно: справка видна при старте
        ns.no_help = False
    elif not getattr(ns, "no_help", None):
        # справка подвала (легенда клавиш): [terminal] help = on/off;
        # по умолчанию СКРЫТА — включается --show-help, help = on или F12;
        # в ns.no_help хранится ОБРАТНОЕ («--no-help»), поэтому инверсия
        ns.no_help = not cp.getboolean("terminal", "help", fallback=False)
    if not getattr(ns, "machine", None):
        # номер ЭВМ в строке состояния над кадром (пусто — не показываем)
        ns.machine = (cp.get("line", "machine", fallback="") or "").strip()
    if not getattr(ns, "fit", None):
        # fit = off (по умолчанию): окно не трогаем — кадр ЭВМ дотягивается
        # до низа окна, подвал занимает минимум рядов; fit = on — эмулятор
        # подгоняет окно ровно на «25 рядов кадра + подвал»
        ns.fit = cp.getboolean("terminal", "fit", fallback=False)
    return ns


def koi7(text: str) -> bytes:
    """Unicode-строка → внутренний КОИ7 Н1 поток (см. charset.encode_koi7)."""
    return encode_koi7(text)


DEMO_SCRIPT = (
    b"\x1bE",                                   # стирание + курсор в «дом»
    koi7("электроника 15ие-00-013\n\r"),
    koi7("фрязинский дисплей 80х25\n\r"),
    b"\x1bY5\x28" + koi7(">> "),                # курсор в позицию (5;8)
    koi7("готов к работе\n\r"),
)


def run_script(parser: Parser, png: str | None) -> None:
    sc = parser.screen
    sc.set_service("СЕТЬ=АВТОНОМНО|НАБОР=Н2|ЛИНИЯ=ДЕМО|РАСК=ВЫКЛ\n"
                   "ВИДЕО=НОРМ|БУФЕР=ПУСТО")
    for chunk in DEMO_SCRIPT:
        parser.feed(chunk)
    parser.feed(b"\x1bY8\x20")  # курсор к последнему ряду кадра (поз. 25)
    print(to_text(sc, parser.charset))
    if png:
        _write_png(png, parser)


def _write_png(path: str, parser: Parser) -> None:
    from .render import to_png_bytes
    charset = parser.charset
    to_png_bytes(parser.screen, charset, path)
    print(f"[png] {path}")


def _drain_banner(session, timeout: float = 2.0) -> None:
    """Считать вступление линии (баннер «Encoding is …») до первого SEND.

    Только для сетевых линий: StdioLink.recv() блокирует до ввода.
    """
    deadline = time.time() + timeout
    while not session.enc_decided and time.time() < deadline:
        try:
            data = session.link.recv()
        except (OSError, LinkError):
            return
        if data:
            session.handle_line_reply(data)
        else:
            time.sleep(0.05)


def _open_keylog(path: str | None):
    """Открыть журнал клавиш (--keylog): пишется как есть, при ошибке — None."""
    if not path:
        return None
    try:
        f = open(path, "a", encoding="utf-8")
        f.write(f"=== сеанс {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n")
        f.flush()
        return f
    except OSError:
        return None


def _esc(data: bytes) -> None:
    """Управляющая последовательность мимо текстового буфера stdout."""
    sys.stdout.flush()
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def fit_rows(parser: Parser) -> int:
    """Рядов, на которые подгоняем окно при включённом «fit»: строка
    состояния, черта и пустая строка над кадром, сам кадр 25 рядов, черта
    и ряды подвала.

    По умолчанию окно не трогаем: кадр ЭВМ дотягивается до низа окна сам
    (`Screen.set_rows`), а подвал занимает минимум рядов. «fit» нужен
    только тем, кто хочет окно ровно под «железные» 25 рядов кадра.
    """
    return ROWS + 5 + len(parser.screen.service_more)


class WindowFit:
    """«Правильный масштаб» окна терминала: кадр 25 рядов + подвал.

    Эмулятор просит у терминала размер текстового поля
    (``CSI 8 ; высота ; ширина t`` — размер окна в знаках) и сверяет
    результат по ioctl: терминал без этой последовательности запрос
    проигнорирует — тогда перестаём просить (попытки считаются) и просто
    рисуем кадр с подвалом от верхнего ряда окна.

    К нужному размеру возвращаемся сами: как только от ЭВМ (или по
    нажатию клавиши) пришёл символ, окно подгоняется заново — сбитый
    масштаб шрифта («Ctrl-»/«Ctrl+», перетаскивание границы окна) сам
    собой возвращается к правильному.
    """

    TRIES = 3         # столько попыток подгонки на один «сбой» размера
    RETRY = 0.5       # с, между попытками (окно переезжает не мгновенно)

    def __init__(self) -> None:
        self.pending = True       # размер окна ещё не подогнан
        self.unsupported = False  # терминал размер не держит — не мучаем
        self.tries = 0
        self.last = 0.0
        self.saved: tuple[int, int] | None = None   # размер до подгонки
        self.warned = False        # окно уже предупредили о ширине кадра

    def restore(self, parser: Parser) -> bool:
        """Подогнать окно под кадр с подвалом. True — отправили запрос."""
        if self.unsupported:
            return False
        need = fit_rows(parser)
        try:
            cols, rows = os.get_terminal_size()
        except OSError:
            return False
        if rows == need and cols >= parser.screen.cols:
            self.pending = False
            self.tries = 0
            return False
        if cols < parser.screen.cols and not self.warned:
            # окно уже короче кадра: правые столбцы не видны — сказать
            self.warned = True
            say(f"[кадр] ширина кадра {parser.screen.cols} знаков, а окно "
                f"терминала — {cols}: правые столбцы не видны, окно "
                f"расширьте или возьмите кадр уже")
        if not self.pending:       # окно сбили (масштаб/граница) — начинаем сначала
            self.pending = True
            self.tries = 0
            self.last = 0.0
        if self.tries >= self.TRIES or time.time() - self.last < self.RETRY:
            if self.tries >= self.TRIES:
                self.unsupported = True      # терминал запрос не выполняет
            return False
        self.tries += 1
        self.last = time.time()
        if self.saved is None:
            self.saved = (cols, rows)         # вернём окно по выходе
        _esc(f"\x1b[8;{need};{max(cols, parser.screen.cols)}t".encode())
        return True

    def restore_saved(self) -> None:
        """Вернуть окно терминала к размеру, какой был до подгонки."""
        if not self.saved:
            return
        cols, rows = self.saved
        self.saved = None
        try:
            cur = os.get_terminal_size()
            if (cur.columns, cur.lines) != (cols, rows):
                _esc(f"\x1b[8;{rows};{cols}t".encode())
        except OSError:
            pass


def _install_winch(fit: WindowFit) -> None:
    """SIGWINCH: окно терминала переехало — масштаб помечаем «сбитым»."""
    try:
        import signal
        signal.signal(signal.SIGWINCH,
                      lambda *_a: setattr(fit, "pending", True))
    except (AttributeError, ImportError, OSError, ValueError):
        pass                              # не POSIX/нет сигнала — не страшно


def run_line(parser: Parser, url: str, png: str | None,
             seconds: float, feed: str | None, mode: str = "host",
             layout: str | None = None, keymap: dict[str, str] | None = None,
             take_mouse: bool = True, take_fit: bool = False,
             machine: str = "", show_help: bool = True,
             undo_depth: int = DEFAULT_UNDO,
             buffer_limit: int = DEFAULT_BUFFER,
             keylog: str | None = None,
             pulse: float = PULSE_INTERVAL,
             check: float = CHECK_INTERVAL,
             rus_layout: bool = True,
             **linkkw) -> None:
    import os

    try:
        link = open_link(url, **linkkw)
    except (LinkError, OSError) as e:
        say(f"[линия] {url} — не удалось подключиться: {e}")
        return
    session = TerminalSession(parser, link=link, mode=mode, layout=layout,
                              keymap=keymap, undo_depth=undo_depth,
                              buffer_limit=buffer_limit,
                              rus_layout=rus_layout)
    # «пробел поддержки»: как часто шлём пробел в линию (0 — выключен)
    session.pulse_interval = max(0.0, float(pulse))
    session._pulse_next = time.time() + session.pulse_interval
    # проверка живости линии (моста): как часто спрашиваем состояние
    session.check_interval = max(0.0, float(check))
    session._check_next = time.time() + session.check_interval
    if machine:
        session.machine = str(machine)   # номер ЭВМ — в строке состояния
        session._update_status()
    # справка (ряды-легенды подвала) — по желанию; нижняя строка
    # состояния с полями сеанса остаётся в любом случае
    parser.screen.set_help(show_help)
    say(f"[15ИЭ] версия {__version__} — эмулятор терминала "
        f"«Электроника 15ИЭ-00-013»")
    say(f"[линия] {url} — подключено (режим: {mode})")
    say("[клавиши] ввод — в линию/буфер; Shift+стрелки — выделение "
        "(Shift+Ctrl — колонкой), F4 — ВЗЯТЬ выделенное, "
        "F6 — ЭХО (пароль без вывода), "
        "F8 — РЕЖИМ (набор №1↔№2), F9 — АВТОНОМНО↔С ЭВМ, F10 — SEND, "
        "Ctrl-C — выход")

    # счётчик попыток повторного соединения (ВВОД при «ЛИНИЯ=НЕТ»):
    # показывается в подвале, чтобы было видно, что попытки повторяются
    reconnects = 0

    def _reconnect() -> None:
        """Повторное соединение — ВВОД в С ЭВМ при «ЛИНИЯ=НЕТ».

        Старый сокет закрывается, ссылка в сессии заменяется; новый
        баннер линии отфильтруется заново (сброс _banner_*). При неудаче
        флаг обрыва остаётся — ВВОД повторит попытку (попытки не
        ограничены: обрыв сети сеанс не роняет).
        """
        nonlocal link, reconnects
        if not url.startswith(("tcp://", "ssh://")):
            say("[линия] переподключение предусмотрено для tcp/ssh-линий")
            return
        reconnects += 1
        say(f"[линия] {url} — повторное соединение…")
        # reopen_link не выпускает исключений наружу: любая ошибка
        # соединения (LinkError, OSError, исключения SSH-библиотеки)
        # останется попыткой, а не падением сеанса
        new, err = reopen_link(url, linkkw, link)
        if new is None:
            say(f"[линия] не подключилось: {err} — ВВОД повторит попытку")
            session.last_key = f"ЛИНИЯ: не подключилась ({reconnects})"
            session._update_service()
            return
        link = new
        session.link = new
        reconnects = 0            # счётчик попыток — с нуля (связь есть)
        # новый сокет = баннер заново: служебные строки — в статус,
        # не в кадр
        session._banner_done = False
        session._banner_tail = b""
        session.mark_line_alive()      # сброс обрыва и проверки состояния
        session.last_key = "ЛИНИЯ: восстановлена"
        session._update_service()
        session._update_status()
        say(f"[линия] {url} — соединение восстановлено")

    session.reconnect = _reconnect

    # До отправки первого текста читаем баннер SIMH («Encoding is …»),
    # чтобы направление передачи совпало с кодировкой линии.
    if url.startswith(("tcp://", "ssh://")):
        _drain_banner(session, timeout=2.0)
    if feed:
        session.emit(session.key_bytes(feed))

    # Клавиатура в необработанном режиме: POSIX — termios/tty + select,
    # Windows — VT-режим консоли и фоновый поток (см. ie15emu.rawterm).
    kb = RawInput().open()
    csi_u = False
    mouse = False
    bracketed = False           # вставка в квадратных скобках (2004)
    kb_head = b""               # ввод, съеденный пробой CSI-u (см. ниже)
    if kb.active:
        # управляющие последовательности терминалу (буфер обмена OSC52):
        # тот же вывод, которым ниже включаются мышь и CSI-u
        session.term_write = _esc
        # экран собирается абсолютной позицией — настоящая каретка не нужен
        sys.stdout.write("\x1b[?25l")
        # Мышь — приложению: 1000 (кнопки) + 1002 (движение при нажатой
        # кнопке — без него протяжку для выделения не пришлют) + 1006
        # (SGR, координаты не ограничены 223). Терминалы без 1006
        # отвечают старой формой — разбирается тоже (см. keyboard).
        if take_mouse:
            _esc(b"\x1b[?1000h\x1b[?1002h\x1b[?1006h")
            mouse = True
            session.mouse_on = True
            session._update_service()
            session._update_status()      # «МЫШЬ=ВКЛ» в строке состояния
        # Bracketed paste: терминал оборачивает вставку из буфера обмена
        # (Ctrl+Shift+V) в «ESC [ 200 ~ … ESC [ 201 ~» — границы вставки
        # видны точно, без тайминговой догадки (group_paste остаётся
        # запасным путём для терминалов без такой поддержки)
        _esc(b"\x1b[?2004h")
        bracketed = True
        # Опрос протокола CSI-u: kitty/foot/wezterm/alacritty отвечают
        # «ESC [ ? флаги u» — тогда просим кодировать нажатия с
        # модификаторами отдельно (ctrl+Б перестаёт дублировать знак)
        try:
            _esc(b"\x1b[?u")
            if kb.ready(0.25):
                probe = kb.read(32)
                if probe.startswith(b"\x1b[?") and probe.endswith(b"u"):
                    _esc(b"\x1b[>1u")
                    csi_u = True
                elif probe:
                    # это не ответ протокола, а НАСТОЯЩИЙ ввод —
                    # пользователь уже печатает/вставляет. Проба не должна
                    # его съедать (в т.ч. начало вставки с меткой 200~):
                    # возвращаем в разбор клавиш
                    kb_head = probe
        except OSError:
            pass
        say("[клавиши] " + (
            "CSI-u включён — Ctrl/Alt+клавиша приходит своим именем, "
            "привязки вида «ctrl+Б = <» работают без дублей"
            if csi_u else
            "терминал не ответил на запрос CSI-u — Ctrl+кириллица может "
            "приходить обычным знаком (неотличимо), Alt читается как "
            "ESC+знак и именуется «alt+…»; что прислала клавиша — видно "
            "в подвале (ПОСЛ), этим и привязывают в [keys]"))
    t0 = time.time()
    last_stamp = 0.0
    last_draw = 0.0
    fit = WindowFit()
    if take_fit:                      # по умолчанию окно не трогаем:
        _install_winch(fit)         # кадр сам дотягивается до низа окна
    dirty = True                         # первый кадр рисуем сразу
    kb_pending = b""                     # недобранный хвост escape-последовательности
    paste_until = 0.0                    # до какого срока чтение — вставка
    keylog = _open_keylog(keylog)        # диагностика клавиш (--keylog)
    end_reason = ""                      # чем закончился сеанс (в журнал)

    def _key_chunk(chunk: bytes) -> None:
        """Одно чтение клавиш: разбор (с недобранными хвостами), счёт
        вставки, запись в --keylog и отдача ключей сессии."""
        nonlocal kb_head, kb_pending, paste_until, dirty
        if kb_head:                 # ввод, съеденный пробой CSI-u
            chunk, kb_head = kb_head + chunk, b""
        # недобранный хвост escape-последовательности ждёт следующих
        # байтов: os.read отдаёт нажатие по частям, и разорванная
        # последовательность рассыпалась бы в знаки («[» вместо Ctrl+E)
        pending_before = kb_pending
        decoded, kb_pending = decode_keys(chunk, kb_pending)
        # Взрыв знаков одного чтения — буфер обмена терминала
        # (своя вставка Ctrl+Shift+V), а не набор: одним ключом,
        # чтобы Н2 не портил заглавные посимвольной сменой
        # алфавита («ВНИМАНИЕ» → «DYBVFYBT» — мусор)
        keys, paste_until = group_paste(decoded, time.monotonic(), paste_until)
        if keylog:
            # диагностика клавиш: что реально прислал терминал
            # и как это разобрано (хвост — на случай разрыва)
            line = (f"raw={chunk!r} pending={pending_before!r}"
                    f" -> {decoded!r} tail={kb_pending!r}")
            if keys != decoded:
                line += f" grouped={keys!r}"   # вставка
            keylog.write(line + "\n")
            keylog.flush()
        for key in keys:
            session.emit(session.feed_key(key))
            dirty = True           # АВТОНОМНО: эхо в ОЗУ без ответа линии

    try:
        while seconds <= 0 or time.time() - t0 < seconds:
            try:
                link_fd = link_sock(link)
                # Удержание экрана (Ctrl+L): линию не читаем — выдача копится
                # в буфере сокета и машина упирается в него (обратное
                # давление), а экран остаётся тем, что на нём. Дескриптор
                # линии из select убираем: он и так постоянно «готов», и цикл
                # без этого крутился бы впустую.
                fds = [link_fd] if (link_fd is not None
                                    and not session.hold) else []
                # POSIX: клавиатуру держим в общем select — ввод отзывчив
                # (Windows: консоль в select нельзя, kb.ready смотрит очередь)
                if kb.fd is not None and kb.selectable:
                    fds.append(kb.fd)
                if fds:
                    ready = select_ready(fds, 0.05)
                else:
                    ready = []
                    time.sleep(0.05)
                dirty = False
                kb_ready = kb.ready(0)
                if kb_ready:
                    # Дочитать весь накопившийся ввод за эту итерацию:
                    # по 256 байт на шаг вставка шла бы ползком — каждый
                    # шаг оплачивался ожиданием link.recv() (блокирующий
                    # таймаут сокета линии), ~150 мс на чтение
                    while True:
                        chunk = kb.read(256)
                        if not chunk:
                            break
                        _key_chunk(chunk)
                        if not kb.ready(0):
                            break
                if not getattr(link, "owns_stdin", False) \
                        and not session.line_lost and not session.hold:
                    # линия stdio:// читает тот же stdin, что и клавиатура: её
                    # recv() забирал бы хвост escape-последовательности («ESC [ 1 ; 2 F»)
                    # из-под разбора клавиш — в кадр попадал бы мусор вида «ШХШ1;2Ф».
                    # recv() — блокирующий (таймаут сокета): пока ввод льётся
                    # (вставка), его пропускаем — линию дочитаем на холостом ходу
                    if link_fd is None or link_fd in ready or not kb_ready:
                        try:
                            data = link.recv()
                        except (LinkError, OSError) as e:
                            # линия потеряна (таймаут SSH, разрыв сети) — сеанс НЕ
                            # завершаем: в АВТОНОМНО набор и правка работают без неё,
                            # в строке состояния горит «ЛИНИЯ=НЕТ»
                            if not session.line_lost:
                                say(f"[линия] {e} — сеанс продолжается "
                                    f"(АВТОНОМНО доступен, отправка в линию "
                                    f"выключена); ВВОД в С ЭВМ — "
                                    f"повторное соединение")
                            session.mark_line_lost(str(e))
                            data = b""
                        if data:
                            session.handle_line_reply(data)
                            dirty = True
                now = time.time()
                if now - last_stamp >= 60:  # часы в строке состояния — раз в минуту
                    session._update_status()
                    last_stamp = now
                    dirty = True
                session.paste_tick()        # пауза в кусках вставки —
                if session._paste_pending:
                    dirty = True            # хвост отложенной вставки отдан
                if session.pulse_tick():    # «пробел поддержки» в линию —
                    # ни экрана, ни перерисовки не требует (эхо гасится
                    # при приёме), но статус мог смениться (потеря линии)
                    session._update_status()
                if session.link_check_tick():
                    # состояние линии изменилось (мост ответил или
                    # оказался мёртвым) — подвал и строка состояния
                    # пересобраны, экран — перерисовать
                    dirty = True
                if dirty:
                    # «правильный масштаб»: окно ровно на кадр 25 + подвал;
                    # проверяем по символу от ЭВМ (и по нажатию) — сбитый
                    # масштаб шрифта возвращается сам
                    dirty = fit.restore(parser) if take_fit else False
                    # Протяжка мышью даёт события десятками в секунду: если ввод
                    # ещё не разобран, кадр дорисуем следующим шагом (иначе
                    # терминал получает поток полных перерисовок). Пропуск
                    # ограничен 15 мс и только когда данные уже ждут.
                    now = time.monotonic()
                    if kb.active and now - last_draw < DRAW_MIN_GAP:
                        if kb.ready(0):
                            continue
                    OUT.write(text_screen(parser))
                    OUT.flush()
                    last_draw = time.monotonic()
            except (LinkError, OSError) as e:
                # линия потеряна (таймаут SSH, разрыв сети) — сеанс НЕ
                # завершаем: в АВТОНОМНО набор и правка буфера работают
                # и без линии, отправка просто подавляется до восстановления
                if not session.line_lost:
                    say(f"[линия] {e} — сеанс продолжается, "
                        f"в строке состояния ЛИНИЯ=НЕТ")
                    end_reason = f"обрыв линии: {e}"
                session.mark_line_lost(str(e))
                time.sleep(0.5)
        end_reason = end_reason or (
            f"время вышло ({seconds:g} с)" if seconds > 0
            else "цикл завершён")
    except KeyboardInterrupt:
        end_reason = "Ctrl-C"
    except LinkError as e:            # ЭВМ сбросила линию — не трейсбек, а выход
        sys.stdout.write("\x1b[0m\r\n")
        say(f"[линия] {e} — сеанс завершён")
        end_reason = f"линия закрыта: {e}"
    finally:
        if take_fit:
            fit.restore_saved()
        if kb.active:
            if mouse:
                _esc(b"\x1b[?1006l\x1b[?1002l\x1b[?1000l")
            if bracketed:
                _esc(b"\x1b[?2004l")     # bracketed paste — выкл
            if csi_u:
                sys.stdout.write("\x1b[<1u")
            sys.stdout.write("\x1b[?25h")
        kb.close()                    # POSIX: вернуть режим; Windows: VT off
        if keylog:
            # чем закончился сеанс — по журналу видно причину «обрыва»
            keylog.write(f"=== конец: {end_reason or 'прерван'} "
                         f"({time.strftime('%H:%M:%S')}) ===\n")
            keylog.close()
        link.close()
    if png:
        _write_png(png, parser)


def link_sock(link):
    """Дескриптор линии для select (если он есть).

    У мёртвой линии дескриптор взять не выйдет (SSH-канал закрыт, сокет
    обнулён) — тогда просто опрашиваем линию без select.
    """
    try:
        sock = getattr(link, "sock", None)
        if sock is not None:
            fd = sock.fileno()
            # закрытый сокет отдаёт fileno() == -1: такой дескриптор в
            # select нельзя (ValueError) — линию читаем без select
            return fd if fd >= 0 else None
        chan = getattr(link, "chan", None)
        if chan is not None and hasattr(chan, "recv_ready"):
            return None          # SSH-канал опрашивается неблокирующе
        btn = getattr(link, "_in", None)
        return btn.fileno() if btn is not None else None
    except Exception:
        return None


def select_ready(fds, timeout: float) -> list:
    """Готовые к чтению дескрипторы из select — с защитой от «мёртвых».

    Линия может умереть между выборкой дескриптора и select'ом (сокет
    закрыт — fileno() == -1): select на таком дескрипторе поднимает
    ValueError, и сеанс падал с трейсбеком. Мёртвые дескрипторы
    отбрасываем, линию опрашиваем вручную (recv без select).
    """
    alive = [f for f in fds if f is not None and f >= 0]
    if not alive:
        time.sleep(timeout)
        return []
    try:
        ready, _, _ = select.select(alive, [], [], timeout)
        return list(ready)
    except (OSError, ValueError):
        # дескриптор умер прямо во время select — ждём и идём дальше
        time.sleep(timeout)
        return []


def reopen_link(url: str, linkkw: dict, old_link):
    """Повторное соединение: закрыть старую линию и открыть новую тем же URL.

    Возвращает (link, err): link — новая линия (err пусто) либо None и
    причина неудачи. Исключения наружу не выпускаем: обрыв сети не
    должен ронять сеанс — ВВОД в С ЭВМ повторит попытку.
    """
    if old_link is not None:
        try:
            old_link.close()
        except Exception:
            pass                 # линия уже мёртва (сокет закрыт)
    try:
        return open_link(url, **linkkw), ""
    except Exception as e:
        # LinkError, OSError и исключения SSH-библиотеки — причина одна:
        # связаться не вышло. Текст — в подвал, сеанс продолжается.
        return None, (str(e) or e.__class__.__name__)


def text_screen(parser: Parser) -> str:
    """Псевдо-ЭЛТ: текстовый вывод 80×25 (коды КОИ7 → буквы) с историей.

    Над кадром — «история» сошедших наверх строк (глубина — [terminal]
    history в конфиге, по умолчанию 1000); PgUp/PgDn листают окно вывода
    до первой выданной строки и обратно. Курсор — инверсный блок; образные
    знаки УП (блинк) мигают, как dim на Видеотоне-340.
    """
    from .charset import decode_koi7
    from .screen import ATTR_BLINK, ATTR_CTRL

    sc = parser.screen
    try:
        term_w, term_h = os.get_terminal_size()
    except OSError:
        term_w, term_h = COLS, 24
    # подвал тянется на всю ширину окна: ячеек в ряду больше — панель ниже
    sc.set_panel_cols(term_w)
    # верх окна: строка состояния линии, под ней [выпадающая строка
    # сообщения ЭВМ] черта и пустая строка — обе вне кадра ЭВМ; дальше
    # «вид» (контент) и подвал с чертой над ним. Подвал прижат к нижней
    # кромке окна и в листании не участвует: прокрутка двигает только
    # контент (историю + кадр), подвал остаётся на месте.
    notice = sc.notice                      # строка гасится первой клавишей
    view_h = max(1, term_h - 3 - (1 if notice else 0))
    panel_n = sc.panel_rows() + 1       # ряды подвала + черта над ним
    # окно ниже, чем подвал: часть рядов подвала урезаем (показываем верхние
    # — состояния), но не ценой последних рядов контента
    MIN_CONTENT = 3                     # меньше трёх рядов контента не вид
    panel_n = min(panel_n, max(2, view_h - MIN_CONTENT))
    content_h = max(1, view_h - panel_n)
    sc.set_rows(content_h)


    def row_line(cells, attr, y=None, kind=None, idx=0):
        from .charset import display_char
        mark = None
        if has_sel and kind is not None:
            text = sc.row_text(kind, idx) or ""
            if sel_text.get((kind, idx)) == text:
                mark = sel_key.get((kind, idx))
            elif kind == "hist":       # ряд уехал из кадра в историю
                mark = sel_by_text.get(text)
        toks = []
        for x, code in enumerate(cells):
            a = attr[x]
            if a & ATTR_CTRL:
                ch = (display_char(code | 0x40, "n0") if sc.show_ctrl
                      else " ")
                if not sc.show_ctrl:
                    a = 0                        # скрытый УП не мигает
            else:
                ch = display_char(code, sc.display_set)
            if a & ATTR_BLINK:
                # 5 мигающий, 7 инверсия: там, где мигание отключено
                # (большинство современных терминалов), знак остаётся
                # различим инверсным блоком
                ch = f"\x1b[5;7m{ch}\x1b[0m"
            if y is not None and y == sc.y and x == sc.x:
                ch = f"\x1b[7m{ch}\x1b[27m"      # курсор 15ИЭ — над текстом
            elif mark and any(a0 <= x <= b0 for a0, b0 in mark):
                ch = f"\x1b[7m{ch}\x1b[27m"      # выделенный текст
            toks.append(ch)
        return "".join(toks)

    def hist_line(i):
        cells, attrs = sc.history[i]
        return row_line(cells, attrs, None, "hist", i)

    def frame_line(y):
        return row_line(sc.cells[y], sc.attr[y], y, "frame", y)

    # в вид идут только ИСПОЛЬЗУЕМЫЕ ряды кадра: пустые ряды под кадром
    # не занимали бы место в окне — из-за них первые строки вывода
    # выталкивались из вида, а подвал уезжал за нижний край
    used = max(sc.last_used() + 1, sc.y + 1)
    nh, nf = len(sc.history), used
    total = nh + nf                     # контент: подвал в развёртке не участвует
    # окно просмотра (PgUp/PgDn): закреплённый сдвиг или авто-следование
    # за курсором; рисуем абсолютной позицией — в коротком окне ничего
    # не скроллится, верх поля всегда виден
    sc._view_h = content_h
    # верх окна — по sync_view_top: в следящем режиме кадр всегда с первого
    # ряда (история над ним не выползает), в закреплённом (PgUp/PgDn) — по
    # контенту; нехватку контента добираем пустыми рядами внизу поля, а
    # подвал внизу окна рисуем всегда — он от прокрутки не зависит
    top = sc.sync_view_top(content_h)
    # карта «ряд окна → ряд кадра/истории»: по ней клик мыши попадает в
    # текст, а подсветка выделения сверяется с видимыми рядами. Считаем
    # карту ДО отрисовки: иначе сверка шла бы с картой прошлого кадра —
    # и выделение подсвечивало бы не те строки (либо терялось вовсе)
    view_map = [("hist", i) for i in range(nh)]
    view_map += [("frame", y) for y in range(nf)]
    # карта — только по полю просмотра: подвал в листании не участвует,
    # и ряд под ним «текстом» не считается
    sc.view_map = view_map[top:top + content_h]
    while len(sc.view_map) < content_h:
        sc.view_map.append(None)       # контента не хватило — пустые ряды
    sc.view_top_row = 4 + (1 if notice else 0)   # ряд начала контента
    sel_key, sel_text, sel_by_text = sc.sel_spans()   # выделение мышью
    # выделение есть и у завершённых фрагментов, и у незаконченной
    # протяжки — во втором случае её видно прямо под указателем
    has_sel = bool(sc.selections) or sc._drag is not None
    panel_lines = sc.panel_styled_rows()

    def line_at(pos: int) -> str:
        """Ряд контента по номеру развёртки: история, кадр."""
        if pos < nh:
            return hist_line(pos)
        return frame_line(pos - nh)

    # В следящем режиме верх по контенту: кадр с первого используемого
    # ряда, при нехватке места — по курсору (живой текст важнее пустоты).
    # Строка состояния и чёрта с пустой строкой — вне кадра, прижаты к
    # верху окна и никуда не уезжают. Ряды за пределами окна не строим
    # вовсе — при длинной истории это заметная экономия.
    view = [line_at(pos) for pos in range(top, min(total, top + content_h))]
    view += [""] * (content_h - len(view))    # контента мало — пустота внизу
    out = "\x1b[H\x1b[2J"
    # строка состояния линии, [выпадающая строка сообщения] черта и пустая
    # строка — вне кадра ЭВМ, в листание (PgUp/колесо) они не попадают
    out += f"\x1b[1;1H{sc.status_line()}"
    base = 2
    if notice:
        # инверсная строка под состоянием: текст сообщения от ЭВМ целиком,
        # шириной не больше окна (обрезка слева — виден конец сообщения)
        txt = notice if len(notice) <= term_w else "…" + notice[-(term_w - 1):]
        out += f"\x1b[2;1H\x1b[7m{txt}\x1b[27m"
        base = 3
    out += f"\x1b[{base};1H{'-' * sc.panel_cols}\x1b[{base + 1};1H"
    for i, ln in enumerate(view):
        out += f"\x1b[{i + base + 2};1H{ln}"
    # подвал с чертой — всегда по нижней кромке окна, независимо от
    # прокрутки: при PgUp/колесе уезжает только контент над ним
    out += f"\x1b[{content_h + base + 2};1H{'-' * sc.panel_cols}"
    for i, ln in enumerate(panel_lines[:panel_n - 1]):
        out += f"\x1b[{content_h + base + 3 + i};1H{ln}"
    return out


def run_headless(parser: Parser, url: str, feed: str | None, dump: str | None,
                 wait: float, seconds: float, want_status: bool = False,
                 mode: str = "host", layout: str | None = None,
                 keymap: dict[str, str] | None = None, machine: str = "",
                 check: float = CHECK_INTERVAL,
                 rus_layout: bool = True, feed_pace: float = 0.0,
                 **linkkw) -> None:
    """Работа без окна терминала: ни панели, ни справки, ни мыши.

    `--dump` — вывести кадр текстом и выйти (после `--wait` секунд ожидания
    выдачи). Без `--dump` линия просто держится открытой `--seconds` — так
    эмулятор ставят в конвейер или рядом с другой программой.
    """
    from .agent import Terminal, frame_lines, history_text

    try:
        term = Terminal(url, mode=mode, layout=layout, keymap=keymap,
                        machine=machine, rus_layout=rus_layout, **linkkw)
    except (LinkError, OSError) as e:
        say(f"[линия] {url} — не удалось подключиться: {e}")
        return
    # проверка живости линии (моста) — как и в интерактивном сеансе
    term.session.check_interval = max(0.0, float(check))
    term.session._check_next = time.time() + term.session.check_interval
    closed_by_machine = ""
    try:
        if feed:
            # в «АВТОНОМНО» набранное без ПЕРЕДАЧИ в линию не уходит.
            # ЭВМ может закрыть линию прямо во время ввода (например, HALT
            # в конце программы) — кадр всё равно берём из уже принятого.
            #
            # При --feed-pace>0 дробим ввод по ПР и после каждой строки
            # ждём, пока ЭВМ кончит печатать ответ (drain).  Сквозной ввод
            # всех знаков подряд теряет знаки: пока машина выдаёт строку,
            # её буфер ввода переполняется и часть знаков пропадает (напр.
            # `PROBA` → `PRO` + `.BA`).  При drained-вводе каждый следующий
            # запрос набирается только после тишины линии.
            try:
                if feed_pace > 0:
                    # и ПР, и LF — концы строк; нормализуем к \n перед split
                    rows = feed.replace("\r\n", "\n").replace("\r", "\n").split("\n")
                    if rows and rows[-1] == "":
                        rows.pop()          # завершающий ПР — не пустая строка
                    for row in rows:
                        term.type(row + "\r", send=mode != "host")
                        # ждём тишины: ответ ЭВМ на предыдущий запрос
                        try:
                            term.drain(quiet=0.3, timeout=feed_pace)
                        except (LinkError, OSError):
                            raise
                else:
                    term.type(feed, send=mode != "host")
            except (LinkError, OSError) as e:
                closed_by_machine = str(e)
                say(f"[линия] ЭВМ закрыла линию во время ввода: {e}")
        if dump is None:
            if want_status:
                say(term.status())
            deadline = time.time() + seconds
            while seconds <= 0 or time.time() < deadline:
                try:
                    term.pump()
                except (LinkError, OSError):
                    break
            return
        if wait > 0 and not closed_by_machine:
            try:
                term.wait_quiet(quiet=0.5, timeout=wait)
            except (LinkError, OSError) as e:
                closed_by_machine = str(e)
                say(f"[линия] ЭВМ закрыла линию до дампа: {e}")
        # Кадр берём из буфера парсера: он уже заполнен принятыми байтами,
        # даже если линия закрылась.  Это позволяет получить последний
        # устойчивый экран вместо пустого файла/трейсбека.
        lines = frame_lines(term.parser)
        hist = history_text(term.parser)
        if want_status:
            status = term.status()
            if closed_by_machine:
                status += " | ЛИНИЯ ЗАКРЫТА ЭВМ"
            lines = [status, ""] + lines
        out = "\n".join(lines) + "\n"
        if wait > 0 and hist:               # что было на экране до прокрутки
            out += "\n--- ушло с экрана (хвост истории) ---\n" + hist + "\n"
        if dump == "-":
            OUT.write(out)
            OUT.flush()
        else:
            with open(dump, "w", encoding="utf-8") as f:
                f.write(out)
            say(f"[кадр] записан в {dump} ({len(lines)} строк)"
                + ("; линия закрыта ЭВМ" if closed_by_machine else ""))
    finally:
        term.close()


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="ie15emu",
                                 description="Эмулятор терминала 15ИЭ-00-013")
    ap.add_argument("--conf", default=str(CONF_DEFAULT),
                    help="конфигурационный файл (по умолчанию ie15.conf "
                         "рядом с пакетом)")
    ap.add_argument("--line", default=None,
                    help="tcp://host:port | ssh://user@host:port | stdio:// "
                         "(по умолчанию — из секции [line] конфига)")
    ap.add_argument("--port", default=None,
                    help="порт линии: один («4202»), список («4202,4210») или "
                         "диапазон («4202-4223»); подставляется в --line/конфиг, "
                         "при занятой линии берётся следующий свободный порт")
    ap.add_argument("--script", choices=["demo"],
                    help="без сети: прогнать встроенный скрипт")
    ap.add_argument("--feed", help="строка, отправить в линию после подключения")
    ap.add_argument("--feed-pace", type=float, default=0.0, metavar="СЕК",
                    help="после каждой ПР в --feed ждать тишины линии до СЕК "
                         "(0 — не ждать); убирает потерю знаков при быстром "
                         "наборе, когда ЭВМ ещё печатает предыдущий ответ")
    ap.add_argument("--seconds", type=float, default=0.0,
                    help="длительность сеанса в секундах: по умолчанию 0 — "
                         "до Ctrl-C (сеанс сам не закрывается); "
                         "больше нуля — выход по истечении времени")
    ap.add_argument("--png", help="сохранить итоговый экран в PNG")
    ap.add_argument("--keylog", default=None, metavar="ФАЙЛ",
                    help="записывать сырые нажатия клавиатуры и их разбор "
                         "в файл — диагностика, что шлёт терминал "
                         "(Shift+Home/End и т. п.)")
    ap.add_argument("--pulse", type=float, default=None, metavar="СЕК",
                    help="интервал «пробела поддержки» в линию, секунд: "
                         "раз в это время в линию уходит пробел, чтобы "
                         "программы БЭСМ-6 не считали сеанс уснувшим "
                         "(его эхо на экран не выводится); только в "
                         "АВТОНОМНО — в С ЭВМ пробел сбивает выдачу; "
                         "0 — выключить. "
                         "По умолчанию 60 (секция [terminal] pulse)")
    ap.add_argument("--check", type=float, default=None, metavar="СЕК",
                    help="интервал проверки живости линии (моста SSH), "
                         "секунд: раз в это время у линии спрашивается "
                         "состояние, и «ЛИНИЯ=ДКС» сменяется на «ЛИНИЯ=НЕТ», "
                         "если связи давно нет; 0 — выключить. "
                         "По умолчанию 60 (секция [terminal] check)")
    ap.add_argument("--roms", default=str(ROM_DEFAULT))
    ap.add_argument("--password", default=None,
                    help="пароль для ssh://-линии (иначе из [ssh])")
    ap.add_argument("--keyfile", default=None,
                    help="закрытый ключ ssh (иначе keyfile из [ssh])")
    ap.add_argument("--koi7", action="store_true",
                    help="включить русскую раскладку (по умолчанию — позиционная)")
    ap.add_argument("--layout", choices=["positional", "phonetic", "off"],
                    default=None, help="русская раскладка: positional — по "
                    "положению ЙЦУКЕН (по умолчанию), phonetic — фонетическая, "
                    "off — выключена")
    ap.add_argument("--mode", choices=["local", "host"], default=None,
                    help="автономная работа (local) или работа с ЭВМ (host, "
                         "по умолчанию); F8 — режим наборов №1/№2, "
                         "F9 — смена режима, F10 — SEND")
    ap.add_argument("--sets", choices=["1", "2"], default=None, type=str,
                    help="набор команд терминала при запуске: №1 (только УП) "
                         "или №2 (VT52, по умолчанию — как на линии БЭСМ-6)")
    ap.add_argument("--history", default=None, type=str,
                    help="строк «истории» выдачи над экраном для PgUp "
                         "(по умолчанию 1000; 0 — не сохранять)")
    ap.add_argument("--undo", default=None, type=str,
                    help="глубина отмены правок набора в АВТОНОМНО "
                         f"(Ctrl+U, по умолчанию {DEFAULT_UNDO}; 0 — выключить)")
    ap.add_argument("--cols", default=None, type=str,
                    help=f"ширина кадра, знаков (по умолчанию {COLS}; "
                         f"до {MAX_COLS} — широкая выдача, АЦПУ-128; "
                         "окно терминала должно быть не уже)")
    ap.add_argument("--buffer", default=None, type=str,
                    help="предел буфера набора в АВТОНОМНО, знаков "
                         f"(по умолчанию {DEFAULT_BUFFER}; 0 — не ограничивать)")
    ap.add_argument("--nabor", choices=["n0", "n1", "n2"], default=None,
                    help="НАБОР терминала: Н0 — знаки ASCII, Н1 — русские "
                         "верхний и нижний регистры (КОИ-7), Н2 — набор "
                         "команд №2 (VT-52, по умолчанию)")
    ap.add_argument("--charset", choices=["n0", "n1"], default=None,
                    help="только набор знаков (без смены командного режима); "
                         "устаревший — см. --nabor")
    ap.add_argument("--mouse", action="store_true", default=None,
                    help="отдать мышь терминала эмулятору: колесо листает "
                         "«историю» выдачи (циклической прокрутки нет); без "
                         "флага мышь остаётся терминалу (mouse = off в "
                         "конфиге)")
    ap.add_argument("--machine", default=None,
                    help="номер ЭВМ для строки состояния над кадром "
                         "(в конфиге: [line] machine)")
    ap.add_argument("--no-help", action="store_true", default=None,
                    help="убрать из подвала ряды-справку (легенду клавиш); "
                         "нижняя строка состояния остаётся")
    ap.add_argument("--show-help", action="store_true", default=None,
                    help="показать ряды-справку при старте (по умолчанию "
                         "она скрыта; включается также [terminal] help = on "
                         "и клавишей F12 в ходе сеанса)")
    ap.add_argument("--fit", action="store_true", default=None,
                    help="подогнать окно терминала ровно на «25 рядов кадра + "
                         "подвал» (по умолчанию окно не трогаем: кадр ЭВМ "
                         "дотягивается до низа окна)")
    ap.add_argument("--headless", action="store_true",
                    help="без окна терминала: без панели, справки и мыши; "
                         "кадр доступен как текст (см. ie15emu.agent)")
    ap.add_argument("--dump", nargs="?", const="-", default=None,
                    metavar="ФАЙЛ",
                    help="вывести кадр ЭВМ текстом и выйти («-» — stdout); "
                         "--headless подразумевается")
    ap.add_argument("--wait", type=float, default=3.0,
                    help="сколько секунд ждать выдачи перед --dump "
                         "(0 — не ждать)")
    ap.add_argument("--status", action="store_true",
                    help="в --dump добавить строку состояния линии")
    ap.add_argument("--version", action="version",
                    version=f"ie15emu {__version__} — Электроника "
                            f"15ИЭ-00-013 (эмулятор терминала)")
    args = ap.parse_args(argv)
    args = apply_conf(args, load_conf(args.conf))
    args.mode = args.mode or "host"
    args.sets = args.sets or "2"
    # Итоговая раскладка: --layout/off явнее всего; иначе --koi7 (или
    # koi7 в конфиге) включает позиционную по умолчанию.
    if args.layout == "off":
        layout = None
    elif args.layout:
        layout = args.layout
    elif args.koi7:
        layout = DEFAULT_LAYOUT
    else:
        layout = None
    # Русская раскладка в Н2 (Shift+латинская → русская буква позиции).
    # layout = off — набор чистой латиницей: так набирают команды ДИСПАК
    # («HOM» = «НОМ»). В Н1/Н0 флаг не значим.
    rus_layout = args.layout != "off"

    charset = Charset(Path(args.roms) / "chargen-15ie.bin")
    cols = COLS
    if args.cols:
        try:
            cols = int(args.cols)
        except ValueError:
            say(f"[кадр] ширина «{args.cols}» не число — беру {COLS}")
    parser = Parser(mode=2 if args.nabor == "n2" else 1,
                    history=int(args.history), cols=cols)
    parser.screen.display_set = args.charset or args.nabor
    parser.charset = charset

    if args.line:
        if args.headless or args.dump is not None:
            run_headless(parser, args.line, args.feed, args.dump,
                         args.wait, args.seconds, bool(args.status),
                         mode=args.mode, layout=layout,
                         keymap=args.keymap, machine=args.machine or "",
                         check=float(args.check),
                         rus_layout=rus_layout, feed_pace=float(args.feed_pace),
                         password=args.password, keyfile=args.keyfile)
        else:
            run_line(parser, args.line, args.png, args.seconds,
                     args.feed, mode=args.mode, layout=layout,
                     keymap=args.keymap, take_mouse=bool(args.mouse),
                     take_fit=bool(args.fit), machine=args.machine or "",
                     show_help=not bool(args.no_help),
                     undo_depth=int(args.undo),
                     buffer_limit=int(args.buffer),
                     keylog=args.keylog,
                     pulse=float(args.pulse),
                     check=float(args.check),
                     rus_layout=rus_layout,
                     password=args.password, keyfile=args.keyfile)
    else:
        run_script(parser, args.png)


if __name__ == "__main__":
    main()