"""Баннер SIMH Э100-25: верхнее служебное поле «ПВС (Э100-25)».

Без распознавания баннера линия кажется «не отошедшей» и в строке
состояния горит «ПРОВЕРЬ ЛИНИЮ!». Тест кормит эмулятор баннером SIMH
и проверяет и подпись машины, и сохранение баннеров БЭСМ-6/ДКС.

Запуск: python3 -m pytest tests/test_e10025_banner.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ie15emu.__main__ import load_conf
from ie15emu.charset import encode_koi7
from ie15emu.parser import Parser
from ie15emu.session import MODE_HOST, TerminalSession

BANNER = b"ELECTRONICA-100-25 simulator V4.0-0 Current\r\n"
PVS = "ПВС (Э100-25)"


class FakeLink:
    banner = True          # как у реальной сети: ждём баннер линии
    port = 4202

    def __init__(self) -> None:
        self.sent: list[bytes] = []

    def send(self, data: bytes) -> None:
        self.sent.append(bytes(data))


def make_session():
    link = FakeLink()
    return TerminalSession(Parser(), link=link, mode=MODE_HOST), link


def status(session) -> str:
    """Видимый текст верхней строки состояния без ANSI и правого паддинга."""
    line = session.parser.screen.status_line()
    return re.sub(r"\x1b\[[0-9;]*m", "", line).rstrip()


def test_e10025_banner_shows_pvs_instead_of_warning():
    session, _ = make_session()
    assert "ПРОВЕРЬ ЛИНИЮ!" in status(session)   # баннер ещё не пришёл

    session.handle_line_reply(BANNER)

    st = status(session)
    assert PVS in st
    assert "ПРОВЕРЬ ЛИНИЮ!" not in st
    assert session.banner_seen is True
    assert session.machine_name == PVS
    # служебная строка не попала в кадр ЭВМ
    frame = session.parser.screen.text()
    assert "ELECTRONICA" not in frame and "simulator" not in frame.lower()


def test_e10025_keeps_n2_and_koi7_defaults():
    # Из ie15.conf/config: nabor = n2 (рабочий набор №2, VT-52) и
    # layout = positional (КОИ7 ЙЦУКЕН); в Н2 русская раскладка живёт через
    # rus_layout: Shift+латинская даёт русскую букву позиции клавиши.
    session, _ = make_session()
    session.handle_line_reply(BANNER)

    assert session.nabor == "n2"
    assert session.rus_layout is True
    assert session.key_bytes("W") == encode_koi7("Ц")   # W → Ц (КОИ7)

    # в ie15.conf те же значения по умолчанию: рабочий набор №2 и
    # позиционная раскладка КОИ7 ЙЦУКЕН (фонетическая для Э100-25 не нужна)
    conf = load_conf(ROOT / "ie15.conf")
    assert conf["terminal"]["nabor"].strip() == "n2"
    assert conf["terminal"]["layout"].strip() == "positional"


def test_e10025_pattern_tolerates_case_wording_and_split_reads():
    for raw in (
            b"electronica 100-25 simulator V4.0-0 Current\r\n",
            b"E100-25 simulator V4.0-0 Current\r\n",
            b"ELECTRONICA-100-25 simulator V4.0-0 Current\r\n"):
        session, _ = make_session()
        session.handle_line_reply(raw)
        assert PVS in status(session), raw
        assert "ПРОВЕРЬ ЛИНИЮ!" not in status(session), raw

    # баннер может прийти двумя чтениями — фильтр должен его дождаться
    session, _ = make_session()
    session.handle_line_reply(b"ELECTRONICA-100-")
    assert "ELECTRONICA" not in session.parser.screen.text()  # ждём продолжения
    session.handle_line_reply(b"25 simulator V4.0-0 Current\r\n")
    assert PVS in status(session)
    assert "ELECTRONICA" not in session.parser.screen.text()


def test_besm6_and_dks_banners_are_not_broken():
    # БЭСМ-6: tmxr-баннер по-прежнему даёт номер терминала и режим линии,
    # но не подпись Э100-25.
    session, _ = make_session()
    session.handle_line_reply(
        b"Connected to the PDP-11/70 simulator TTY device, line 3\r\n"
        b"Encoding is RAW\r\n")
    st = status(session)
    assert session.banner_seen is True and session.line_no == 3
    assert session.line_mode == "RAW" and session.line_type == "КВУ"
    assert "ТЕРМ=3" in st and "РЕЖИМ=RAW" in st
    assert PVS not in st and "ПРОВЕРЬ ЛИНИЮ!" not in st

    # ДКС: тип линии по «Connected to DKS» остаётся ДКС
    session, _ = make_session()
    session.handle_line_reply(b"Encoding is RAW\r\nConnected to DKS\r\n")
    assert session.line_type == "ДКС"
    assert PVS not in status(session)
