"""Пульт: окно и значок в трее.

Сам ничего не синхронизирует: показывает состояние движка (файл state.json) и включает или
выключает расписание (systemd-таймер) — единственная кнопка управления.
Главное окно — две вкладки: дерево папок и файлов с галочками (tree.py) — галочка сразу решает,
что синхронизируется, у строк стоят период, размер и состояние; и история синхронизации за неделю.
"""
from __future__ import annotations

import html
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import QEvent, QLibraryInfo, QLocale, QObject, QPoint, Qt, QTimer, QTranslator, QUrl, Signal
from PySide6.QtGui import QAction, QBrush, QColor, QDesktopServices, QFont, QGuiApplication, QTextCursor
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from datetime import datetime

from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QMainWindow,
    QMenu, QProgressBar, QPushButton, QRadioButton, QSizePolicy, QSystemTrayIcon, QTabWidget, QTextBrowser,
    QToolButton, QVBoxLayout, QWidget,
)

from . import common, engine, icons, prune, selection, theme, tree, wizard
from .widgets import AskDialog, Switch, ask, block, hline, muted_label, row, set_elided_text, tell

POLL_MS = 4000
SIZES_MAX_AGE = 7 * 86400
INSTANCE = "yd-sync-gui"


def running_text(st: dict, titles: dict, files: dict) -> str:
    """Подзаголовок, пока идёт проход: что делает движок; для папки — с какого времени и сколько
    файлов уже изменено. files — сколько файлов в каждой строке (из sizes.json); если число ещё
    не посчитано — только сколько изменено."""
    kind, _, key = (st.get("phase") or "").partition(":")
    clock = common.clock(st.get("phase_since"))
    since = f" с {clock}" if clock else ""
    if kind == "two-way":
        changed = (st.get("progress") or {}).get("changed")
        text = f"Синхронизирую: {titles.get(key, key)}{since}"
        if changed is None:
            return text
        total = files.get(key)
        if total:
            return f"{text} (изменено {changed} из {total} файлов)"
        return f"{text} (изменено: {common.fmt_files(changed)})"
    if kind == "check":
        return "Проверяю связь с Яндекс.Диском" + since
    if kind == "prune":
        return f"Убираю с компьютера: {key}" + since
    return "Работаю…"


def count_files(path: Path) -> int:
    """Сколько файлов в папке вместе с подпапками (в фоне и с низким приоритетом — не мешать диску)."""
    try:
        out = subprocess.run(["nice", "-n", "19", "ionice", "-c3", "find", str(path), "-type", "f"],
                             capture_output=True, text=True, timeout=7200, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return 0
    return out.count("\n")


def focus_in_niri(left: int = 4) -> None:
    """Показать окно на его рабочем столе и дать ему фокус командой самого niri: обычный запрос фокуса
    из меню значка niri иногда оставляет без ответа. Окно появляется в списке niri не сразу после
    показа — поэтому несколько попыток с промежутком. В других рабочих столах ничего не делает."""
    socket, binary = os.environ.get("NIRI_SOCKET"), shutil.which("niri")
    if not socket or not binary:
        return
    wanted = QGuiApplication.desktopFileName().removesuffix(".desktop")
    try:
        out = subprocess.run([binary, "msg", "--json", "windows"], capture_output=True, text=True,
                             timeout=5, check=False).stdout
        mine = [w for w in json.loads(out or "[]") if w.get("app_id") == wanted]
        mine.sort(key=lambda w: w.get("title") != common.TITLE)      # главное окно — раньше диалогов
        if mine:
            subprocess.run([binary, "msg", "action", "focus-window", "--id", str(mine[0]["id"])],
                           capture_output=True, timeout=5, check=False)
        elif left > 1:
            QTimer.singleShot(250, lambda: focus_in_niri(left - 1))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        pass


OFF_HINT = ("Выключает расписание. Идущий проход останавливается, "
            "недоделанное будет сделано в следующий раз.")
ON_HINT = "Включает расписание: дальше программа синхронизирует сама."
TURN_ON = "Нажмите «Включить синхронизацию» — дальше программа будет синхронизировать сама."


def first_upper(text: str) -> str:
    """Первая буква заглавная, остальное не трогаем (в отличие от capitalize())."""
    return text[:1].upper() + text[1:] if text else text


def describe_account(info: dict) -> str:
    name, login = info.get("name") or "", info.get("login") or ""
    if name and login and name != login:
        return f"{name} ({login})"
    return login or name or "не удалось узнать"


def compute_status(st: dict, units: dict) -> dict:
    """Одно общее состояние программы по состоянию движка и таймера."""
    last = st.get("last_run") or {}
    running = units["running"] or bool(st.get("running"))
    paused = not units["timer_active"]
    titles = units.get("titles") or {}

    def needing(flag: str) -> tuple[list[str], list[str]]:
        """Строки, помеченные движком флагом: их ключи и названия для показа."""
        keys = [key for key, rec in (st.get("folders") or {}).items()
                if rec.get(flag) and (not titles or key in titles)
                and (flag != "needs_resync" or rec.get("stamp"))]    # без штампа движок повторит сверку сам
        return keys, [titles.get(key, key) for key in keys]

    resync_keys, resync = needing("needs_resync")
    confirm_keys, confirm = needing("needs_confirm")
    sweep_info = st.get("sweep") if isinstance(st.get("sweep"), dict) else {}
    sweep = [str(name) for name in sweep_info.get("names") or []]
    sweep_ok = bool(sweep_info.get("ok")) or common.SWEEP_OK_FLAG.exists()

    def listed(names: list[str]) -> str:
        return ", ".join(names[:2]) + ("…" if len(names) > 2 else "")

    synced = ""
    if last.get("ok", True) and last.get("finished") and not last.get("dry_run"):
        synced = f"Последний запуск: {common.fmt_time(last.get('finished'))}"
        if last.get("brief"):
            synced += f" · {last['brief']}"
    out = {"paused": paused, "configured": bool(units.get("configured", True)),
           "needs_resync": bool(resync_keys), "resync_keys": resync_keys,
           "resync_names": resync, "confirm_keys": confirm_keys, "confirm_names": confirm,
           "sweep_names": sweep, "sweep_ok": sweep_ok}

    if not out["configured"]:
        return out | {"key": "idle", "title": "Программа ещё не настроена",
                      "sub": "Нажмите «Настроить»: вход в аккаунт и папка Диска."}
    if running:
        return out | {"key": "sync", "title": "Идёт синхронизация…",
                      "sub": running_text(st, units.get("titles") or {}, units.get("files") or {})}
    if confirm_keys:
        return out | {"key": "error", "title": "Нужно подтвердить удаление",
                      "sub": f"В «{listed(confirm)}» файлов стало намного меньше — на всякий случай ничего "
                             "не удалено. Если это правильно, нажмите «Всё верно, продолжить»."}
    if sweep_ok:
        return out | {"key": "error", "title": "Убираю с компьютера",
                      "sub": f"«{listed(sweep)}» убираются по вашему подтверждению — по 3 записи за "
                             "проход; что уже убрано, видно в «Истории». Кнопка неактивна, пока эта "
                             "разница не устранена, и исчезнет вместе с ней."}
    if sweep:
        return out | {"key": "error", "title": "Нужно подтвердить уборку с компьютера",
                      "sub": f"«{listed(sweep)}» не отмечены галочкой, но копии их есть в облаке "
                             "(в дереве — «не отмечено — лежит на компьютере»). Нажмите «Убрать "
                             "с компьютера» — копии будут убраны с компьютера, в облаке останутся."}
    if resync_keys:
        return out | {"key": "error", "title": "Нужно пересинхронизировать",
                      "sub": f"«{listed(resync)}»: нажмите «Пересинхронизировать» — файлы не пропадут."}
    if last and not last.get("ok", True) and not (paused and last.get("stopped")):
        # остановленный пользователем проход — не ошибка, когда синхронизация выключена
        message = last.get("message", "")
        if "не подключён" in message or "отключился диск" in message:
            return out | {"key": "disk", "title": "Диск не подключён",
                          "sub": "Папка Яндекс.Диска на компьютере не найдена или пуста. "
                                 "Синхронизация продолжится, когда диск появится."}
        return out | {"key": "error", "title": "Ошибка синхронизации", "sub": message}
    if units.get("selected") is False:
        return out | {"key": "idle", "title": "Не выбрано, что синхронизировать",
                      "sub": "Поставьте галочки у папок и файлов в окне — отмеченное будет синхронизироваться."}
    if paused:
        parts = [f"Всё синхронизировано. {synced}"] if synced else []
        if last.get("stopped"):
            parts.append("Последний проход остановлен вами.")
        parts.append(TURN_ON)
        return out | {"key": "paused", "title": "Отключена", "sub": " ".join(parts)}
    if not last or last.get("dry_run"):
        return out | {"key": "idle", "title": "Ещё не синхронизировалось",
                      "sub": "Отмеченное синхронизируется в ближайшем проходе: расписание включено."}
    return out | {"key": "ok", "title": "Всё синхронизировано", "sub": synced or "Изменений нет"}


def open_path(path: Path) -> None:
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


def file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def load_qt_translations(app: QApplication) -> None:
    """Русские надписи на стандартных кнопках Qt («Да», «Отмена») и в его окнах."""
    translator = QTranslator(app)
    if translator.load("qtbase_" + QLocale.system().name(),
                       QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)):
        app.installTranslator(translator)


class _Bridge(QObject):
    """Сигналы из фоновых потоков в поток интерфейса."""
    account = Signal(dict)
    connection = Signal(bool, str)


class SizeWorker(threading.Thread):
    """Считает в фоне размер и число файлов каждой строки (низкий приоритет, чтобы не мешать диску).
    Пока идёт подсчёт, в окне остаются прежние значения; записи строк, которых больше нет, пропадают."""

    def __init__(self, cfg: dict):
        super().__init__(daemon=True)
        self.cfg = cfg

    def run(self) -> None:
        rows = selection.rows(self.cfg)
        keys = [row["key"] for row in rows]
        kept = common.read_json(common.SIZES_FILE)
        result = {"date": common.iso(common.now_ts()),
                  "folders": {key: size for key, size in (kept.get("folders") or {}).items() if key in keys},
                  "files": {key: count for key, count in (kept.get("files") or {}).items() if key in keys}}
        for row in rows:
            key, path = row["key"], selection.local_path(self.cfg, row)
            if path is None:
                continue
            try:
                if row["kind"] == "files":             # отдельные файлы: считаем только их
                    total = sum(file_size(path / name) for name in row["files"])
                    count = len(row["files"])
                else:
                    out = subprocess.run(
                        ["nice", "-n", "19", "ionice", "-c3", "du", "-sb", str(path)],
                        capture_output=True, text=True, timeout=7200, check=False).stdout
                    total = int(out.split()[0])
                    count = count_files(path)          # для счётчика «изменено N из M» в заголовке
            except (OSError, ValueError, IndexError, subprocess.SubprocessError):
                continue
            result["folders"][key] = total
            result["files"][key] = count
            common.write_json(common.SIZES_FILE, result)   # сохраняем по мере подсчёта


class HistoryPage(QWidget):
    """Вкладка «История синхронизации»: журнал событий последних 7 дней, внизу — самое свежее.

    Пока читающий в конце списка, новые события появляются сами; если он прокрутил вверх, список
    не дёргается, а кнопка «К последним событиям» возвращает в конец.
    """

    HINT = (f"События последних {common.LOG_KEEP_DAYS} дней: что и когда синхронизировалось, ошибки "
            "и ваши действия. Проверки, ничего не изменившие, не показываются; записи старше недели "
            "удаляются сами.")
    ACTIONS = ("Настройки изменены", "Настройки обновлены", "Исключения из", "Пользователь подтвердил",
               "Запрошена пересинхронизация", "Синхронизация отключена", "Синхронизация включена",
               "Вход ", "Резервная копия", "Убрано с компьютера", "Убираю с компьютера",
               "Остались на компьютере", "Нашёл на компьютере без галочки", "Хранить только в облаке")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.stamp: tuple | None = None          # (время изменения, размер) журнала — не читать зря
        self.follow = True                       # читатель смотрит на самое свежее: новые события приезжают сами
        self.position = 0                        # где он остановился, если ушёл от конца (пиксели прокрутки)
        # Содержимое журнала не должно влиять на размер окна: вкладка просто занимает отведённое место
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.hint = muted_label(self.HINT)
        self.hint.setWordWrap(True)
        self.view = QTextBrowser()
        self.view.setReadOnly(True)
        self.view.setOpenExternalLinks(False)
        self.view.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.jump = QToolButton(text="К последним событиям ↓")
        self.jump.setToolTip("Прокрутить журнал к самым свежим событиям")
        self.jump.clicked.connect(self.to_end)
        self.jump.setEnabled(False)
        # Действия читателя — колесо, клавиши, полоса прокрутки — узнаём по самим событиям ввода,
        # а не по положению прокрутки: его двигает и Qt при каждой перестройке страницы.
        self.view.installEventFilter(self)
        self.view.viewport().installEventFilter(self)
        self.view.verticalScrollBar().sliderMoved.connect(lambda _value: self._after_input())
        self.view.verticalScrollBar().actionTriggered.connect(lambda _action: self._after_input())
        self.view.document().documentLayout().documentSizeChanged.connect(self._laid_out)
        row = QHBoxLayout()
        row.setContentsMargins(0, 8, 0, 0)
        row.addStretch(1)
        row.addWidget(self.jump)
        col = QVBoxLayout(self)
        col.setContentsMargins(10, 10, 10, 0)
        col.setSpacing(8)
        col.addWidget(self.hint)
        col.addWidget(self.view, 1)
        col.addLayout(row)

    def eventFilter(self, watched, event) -> bool:   # noqa: N802 (имя задаёт Qt)
        if event.type() in (QEvent.Type.Wheel, QEvent.Type.KeyPress, QEvent.Type.MouseButtonRelease):
            self._after_input()
        return super().eventFilter(watched, event)

    def _after_input(self) -> None:
        QTimer.singleShot(0, self._reader_moved)  # место читателя узнаём после того, как ввод обработан

    def _reader_moved(self) -> None:
        """Читатель прокрутил журнал: запомнить, где он теперь."""
        bar = self.view.verticalScrollBar()
        self.position = bar.value()
        self.follow = self.position >= bar.maximum() - 4
        self.jump.setEnabled(not self.follow)

    def to_end(self) -> None:
        self.follow = True
        QTimer.singleShot(0, self._settle)

    def _settle(self) -> None:
        """Вернуть читателя на место после перерисовки или перестройки страницы: кто смотрел на самое
        свежее — на самое свежее. Курсор вида ставится туда же: Qt сам прокручивает к курсору."""
        bar = self.view.verticalScrollBar()
        if self.follow:
            bar.setValue(bar.maximum())
            self.view.moveCursor(QTextCursor.MoveOperation.End)
            self.jump.setEnabled(False)
        else:
            bar.setValue(min(self.position, bar.maximum()))
            self.view.setTextCursor(self.view.cursorForPosition(QPoint(4, 10)))
            self.jump.setEnabled(True)

    def _laid_out(self, _size) -> None:
        """Журнал разложился по странице окончательно (это случается позже перерисовки): кто смотрел
        на самое свежее — остаётся на самом свежем."""
        if self.follow:
            self.view.verticalScrollBar().setValue(self.view.verticalScrollBar().maximum())

    def showEvent(self, event) -> None:   # noqa: N802 (имя задаёт Qt)
        super().showEvent(event)
        self.refresh(force=True)

    def resizeEvent(self, event) -> None:   # noqa: N802 (имя задаёт Qt)
        super().resizeEvent(event)
        QTimer.singleShot(0, self._settle)

    def restyle(self) -> None:
        """Тема сменилась — раскрасить журнал заново, не трогая прокрутку."""
        self.stamp = None
        self.refresh()

    def refresh(self, force: bool = False) -> None:
        try:
            stat = common.LOG_FILE.stat()
            mark = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            mark = None
        if not force and mark == self.stamp:
            return
        events = common.events()
        if not events and mark and mark[1] > 0:
            return                            # журнал в этот момент перечитывается — дождёмся
        self.stamp = mark
        self.view.setHtml(self.render(events))  # при этом прокрутка сбрасывается
        QTimer.singleShot(0, self._settle)

    @classmethod
    def render(cls, events) -> str:
        """События — строкой HTML: дата приглушённым, «ОК» зелёным, «СБОЙ» красным, действия — акцентом."""
        colors = theme.colors()
        rows = []
        for when, text in events:
            if text.startswith("Проход завершён"):           # сводка прохода — только если что-то не так
                tail = text.partition(": ")[2]
                if not tail.startswith(("Ошибка", "Репетиция")) and "Остановлен" not in tail:
                    continue
            elif "изменений нет" in text and "Ошибка" not in text:
                continue                                      # проверка ничего не изменила — не событие
            day = f"{when:%d.%m}" if when.year == datetime.now().year else f"{when:%d.%m.%Y}"
            stamp = f'<span style="color:{colors["muted"]}">{day} {when:%H:%M}</span>'
            word, _, rest = text.partition(" ")
            line = html.escape(text).replace("\n", "<br>")
            if word in ("ОК", "СБОЙ"):
                colour = colors["ok"] if word == "ОК" else colors["error"]
                body = (f'<span style="color:{colour};font-weight:600">{word}</span>'
                        + html.escape(rest).replace("\n", "<br>"))
            elif "Ошибка" in text or "не удался" in text:
                body = f'<span style="color:{colors["error"]}">{line}</span>'
            elif "Остановлен" in text:
                body = f'<span style="color:{colors["warn"]}">{line}</span>'
            elif text.startswith(cls.ACTIONS):
                body = f'<span style="color:{colors["busy"]}">{line}</span>'
            else:
                body = line
            rows.append(f'<p style="margin:0 0 5px 0; white-space:pre-wrap">{stamp}&nbsp;&nbsp;{body}</p>')
        if not rows:
            rows.append(f'<p style="color:{colors["muted"]}">За последнюю неделю событий не было.</p>')
        return "".join(rows)


class SettingsDialog(QDialog):
    def __init__(self, gui: "Gui", tab: int = 0):
        parent = gui.window if gui.window.isVisible() else None
        super().__init__(parent)
        self.gui = gui
        self.pending_root: str | None = None
        self.setWindowTitle("Настройки")
        self.setMinimumWidth(640)
        saved = gui.cfg.get("gui", {})
        has_tray = gui.tray is not None

        # ---- вкладка «Общие»: тема, папка, запуск
        general = QWidget()
        col = QVBoxLayout(general)
        col.setContentsMargins(18, 16, 18, 16)
        col.setSpacing(2)

        # ---- тема: системная (как раньше) либо стандартная (Catppuccin) с выбором день/ночь
        chosen = saved.get("theme", theme.DEFAULT)
        self.radio_system = QRadioButton("Системная")
        self.radio_standard = QRadioButton("Стандартная")
        self.radio_day = QRadioButton("День")
        self.radio_night = QRadioButton("Ночь")
        # Две независимые пары. Группы храним в полях: во временную переменную нельзя —
        # PySide6 уничтожит такую группу, и переключатели перестанут сниматься друг с друга.
        self.theme_group = QButtonGroup(self)
        for radio in (self.radio_system, self.radio_standard):
            self.theme_group.addButton(radio)
        self.day_night_group = QButtonGroup(self)
        for radio in (self.radio_day, self.radio_night):
            self.day_night_group.addButton(radio)
        self.radio_standard.setChecked(chosen != "system")
        self.radio_system.setChecked(chosen == "system")
        self.radio_night.setChecked(chosen != "light")
        self.radio_day.setChecked(chosen == "light")
        self.radio_day.setEnabled(chosen != "system")
        self.radio_night.setEnabled(chosen != "system")
        theme_choice = QWidget()
        choice = QVBoxLayout(theme_choice)
        choice.setContentsMargins(0, 0, 0, 0)
        choice.setSpacing(4)
        choice.addWidget(self.radio_system)
        choice.addWidget(self.radio_standard)
        day_night = QHBoxLayout()
        day_night.setContentsMargins(22, 0, 0, 0)
        day_night.setSpacing(18)
        day_night.addWidget(self.radio_day)
        day_night.addWidget(self.radio_night)
        day_night.addStretch(1)              # иначе пара «День — Ночь» разъезжается по краям
        choice.addLayout(day_night)
        for radio in (self.radio_system, self.radio_standard, self.radio_day, self.radio_night):
            radio.toggled.connect(self._preview_theme)
        col.addWidget(block("Тема", "Системная — как раньше, в цветах рабочего стола.\n"
                                    "Стандартная — палитра Catppuccin.", theme_choice))
        col.addWidget(hline())

        self.root_value = QLabel()
        self.root_value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        set_elided_text(self.root_value, gui.cfg["root"])
        change = QPushButton("Изменить…")
        change.clicked.connect(self._choose_root)
        path_row = QHBoxLayout()
        path_row.setSpacing(12)
        path_row.addWidget(self.root_value)
        path_row.addWidget(change)
        path_row.addStretch(1)
        col.addWidget(block("Папка Диска на компьютере", "Папка, которая повторяет Яндекс.Диск.",
                            path_row))
        col.addWidget(hline())

        def switch(checked: bool, name: str, needs_tray: bool) -> Switch:
            widget = Switch(checked, accessible=name)
            widget.setEnabled(has_tray or not needs_tray)
            return widget

        self.chk_auto = switch(gui.autostart_enabled(), "Запускать вместе с системой", needs_tray=False)
        self.chk_tray = switch(bool(saved.get("close_to_tray", True)), "Сворачивать в трей", True)
        self.chk_min = switch(bool(saved.get("start_minimized", True)), "Запускать свёрнутым", True)
        col.addWidget(row("Запускать вместе с системой", "Значок появляется в трее при входе.",
                          self.chk_auto))
        col.addWidget(row("Сворачивать в трей при закрытии окна", "Крестик не останавливает программу.",
                          self.chk_tray))
        col.addWidget(row("Запускать свёрнутым", "При входе программа сразу прячется в трей.",
                          self.chk_min))
        col.addStretch(1)

        # ---- вкладка «Аккаунт»: под кем работаем и как подключаемся
        account = QWidget()
        acol = QVBoxLayout(account)
        acol.setContentsMargins(18, 16, 18, 16)
        acol.setSpacing(6)
        self.acc_name = QLabel("Уточняю…")
        name_font = QFont(self.acc_name.font())
        name_font.setPointSizeF(name_font.pointSizeF() + 2)
        name_font.setBold(True)
        self.acc_name.setFont(name_font)
        self.acc_login = muted_label("")
        acol.addWidget(self.acc_name)
        acol.addWidget(self.acc_login)
        self.acc_bar = QProgressBar()
        self.acc_bar.setRange(0, 100)
        self.acc_bar.setTextVisible(False)
        self.acc_usage = muted_label("")
        acol.addWidget(self.acc_bar)
        acol.addWidget(self.acc_usage)
        acol.addSpacing(6)
        acol.addWidget(hline())

        check = QPushButton("Проверить связь")
        check.clicked.connect(self._check_connection)
        how = QWidget()                       # пустышка: в этой строке только справка, без кнопки
        self.acc_how = QLabel("")
        self.acc_state = QLabel("Ещё не проверялась.")   # без переноса: иначе обрезается в узкой ячейке
        self.acc_state.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        acol.addWidget(row("Связь с облаком", "Быстрая проверка без передачи файлов.", check,
                           self.acc_state))

        acol.addWidget(row("Способ подключения", "Так программа обращается к Яндекс.Диску.",
                           how, self.acc_how))

        other = QPushButton("Сменить аккаунт…")
        other.clicked.connect(self._relogin)
        acol.addWidget(row("Другой аккаунт", "Вход — через страницу Яндекса в браузере; после него "
                                              "программа проверит чтение и запись.", other))
        acol.addStretch(1)

        tabs = QTabWidget()
        tabs.addTab(general, "Общие")
        tabs.addTab(account, "Аккаунт")
        tabs.setCurrentIndex(1 if tab == 1 else 0)

        cancel = QPushButton("Отмена")
        cancel.clicked.connect(self.reject)
        ok = QPushButton("ОК")
        ok.setObjectName("Primary")
        ok.setDefault(True)
        ok.clicked.connect(self.accept)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(cancel)
        buttons.addWidget(ok)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(12)
        layout.addWidget(tabs, 1)
        layout.addLayout(buttons)
        gui.load_account()

    # ------------------------------------------------------------ действия в окне

    def current_theme(self) -> str:
        if self.radio_system.isChecked():
            return "system"
        return "light" if self.radio_day.isChecked() else "dark"

    def _preview_theme(self, _checked: bool = False) -> None:
        standard = self.radio_standard.isChecked()
        for radio in (self.radio_day, self.radio_night):
            radio.setEnabled(standard)
        self.gui.apply_theme(self.current_theme())    # предпросмотр сразу, без «ОК»

    def _choose_root(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Папка Яндекс.Диска на компьютере",
                                                self.gui.cfg["root"])
        if path:
            path = os.path.normpath(path)   # «/папка/» и «/папка» — одна и та же папка
        if not path or path == self.gui.cfg["root"]:
            return
        if ask(self.gui, self, "disk",
               f"Считать папкой Диска:\n{path} ?\n\n"
               "Список папок начнётся заново, содержимое будет заново сверено с облаком. "
               "Сама папка при этом не меняется."):
            self.pending_root = path
            set_elided_text(self.root_value, path)

    def _check_connection(self) -> None:
        self.acc_state.setText("Проверяю…")
        threading.Thread(target=self._check_work, daemon=True).start()

    def _check_work(self) -> None:
        ok, text = self.gui.check_connection()
        self.gui.bridge.connection.emit(ok, text)

    def connection_checked(self, ok: bool, text: str) -> None:
        self.acc_state.setText(text if len(text) <= 70 else text[:69].rstrip(" ,;:") + "…")
        self.acc_state.setToolTip(text)   # длинная ошибка — целиком в подсказке
        self.acc_state.setStyleSheet(f"color: {theme.colors()['ok' if ok else 'error']};")

    def show_account(self, info: dict) -> None:
        login, name = info.get("login") or "", info.get("name") or ""
        remote = self.gui.cfg.get("remote", "")
        kind = common.remotes(self.gui.cfg).get(remote)
        way = {"yandex": "родной API Яндекса", "webdav": "WebDAV, пароль приложения"}.get(
            kind, kind or "неизвестный способ")
        self.acc_how.setText(f"{first_upper(way)} («{remote}»)")
        self.acc_name.setText(name or login or "Яндекс.Диск")
        parts = []
        if name and login and name != login:
            parts.append(login)
        if info.get("remote"):
            parts.append(f"подключение «{info['remote']}»")
        if info.get("expires"):
            parts.append(f"вход действует до {common.fmt_time(info['expires'])}")
        self.acc_login.setText(" · ".join(parts))
        used, total = int(info.get("used") or 0), int(info.get("total") or 0)
        if total:
            self.acc_bar.setValue(round(used / total * 100))
            self.acc_usage.setText(f"Занято {common.fmt_bytes(used)} из {common.fmt_bytes(total)}"
                                   f" · свободно {common.fmt_bytes(total - used)}")
        else:
            self.acc_bar.setValue(0)
            self.acc_usage.setText("Не удалось узнать, сколько места занято.")

    def _relogin(self) -> None:
        if wizard.LoginDialog(self.gui, self).exec() == QDialog.DialogCode.Accepted:
            self.gui.reload_account()

    def apply(self) -> None:
        cfg = common.load_config()
        cfg.setdefault("gui", {}).update(theme=self.current_theme(),
                                         close_to_tray=self.chk_tray.isChecked(),
                                         start_minimized=self.chk_min.isChecked(),
                                         autostart=self.chk_auto.isChecked())
        root_changed = bool(self.pending_root) and self.pending_root != cfg.get("root")
        if root_changed:
            cfg["root"] = self.pending_root
        common.save_config(cfg)
        self.gui.cfg = cfg
        self.gui.set_autostart(self.chk_auto.isChecked())
        if root_changed:                   # состояние — только при настоящей смене папки
            self.gui.reset_sync_state()


class MainWindow(QMainWindow):
    """Главное окно: состояние программы, кнопки и дерево папок и файлов с галочками."""

    def __init__(self, gui: "Gui"):
        super().__init__()
        self.gui = gui
        self.unit_keys: list[str] = []
        self.tree_note = ""
        self._seen_finished: str | None = None   # конец последнего увиденного прохода
        self._sweep_seen: tuple = ()             # какие кандидаты уборки были в прошлый раз
        self.setWindowTitle(common.TITLE)
        self.setWindowIcon(gui.icons["ok"])
        self.setMinimumSize(980, 560)
        self.resize(1120, 820)
        self._build()

    def _link(self, text: str, slot) -> QPushButton:
        button = QPushButton(text)
        button.setObjectName("Link")
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.clicked.connect(slot)
        return button

    def _build(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(22, 18, 22, 14)
        root.setSpacing(14)

        head = QHBoxLayout()
        head.setSpacing(14)
        self.icon_label = QLabel()
        self.icon_label.setFixedSize(60, 60)
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title = QLabel("…")
        self.title.setWordWrap(True)
        title_font = QFont(self.title.font())
        title_font.setPointSizeF(title_font.pointSizeF() + 6)
        title_font.setBold(True)
        self.title.setFont(title_font)
        self.subtitle = QLabel("")
        self.subtitle.setWordWrap(True)
        texts = QVBoxLayout()
        texts.setSpacing(3)
        texts.addWidget(self.title)
        texts.addWidget(self.subtitle)
        head.addWidget(self.icon_label)
        head.addLayout(texts, 1)
        root.addLayout(head)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        # Единственная кнопка управления: отключить синхронизацию (или включить, если она выключена)
        self.btn_pause = QPushButton("Отключить синхронизацию")
        self.btn_pause.setObjectName("Primary")
        self.btn_pause.setToolTip(OFF_HINT)
        self.btn_pause.clicked.connect(self.gui.toggle_pause)
        self.btn_resync = QPushButton("Пересинхронизировать")
        self.btn_resync.clicked.connect(self.gui.resync_now)
        self.btn_confirm = QPushButton("Всё верно, продолжить")
        self.btn_confirm.setToolTip("Подтверждение массового действия: без него ничего не удаляется.")
        self.btn_confirm.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips)   # подсказка и у неактивной кнопки
        self.btn_confirm.clicked.connect(self.gui.confirm_pending)
        self.btn_open = QPushButton("Открыть папку")
        self.btn_open.clicked.connect(self._open_selected)
        self.btn_setup = QPushButton("Настроить")
        self.btn_setup.setObjectName("Primary")
        self.btn_setup.clicked.connect(self.gui.show_setup)
        self.btn_settings = QPushButton("Настройки")
        self.btn_settings.clicked.connect(self.gui.show_settings)
        for button in (self.btn_pause, self.btn_resync, self.btn_confirm, self.btn_open, self.btn_setup):
            buttons.addWidget(button)
        buttons.addStretch(1)
        buttons.addWidget(self.btn_settings)
        root.addLayout(buttons)

        # Две вкладки: синхронизация (дерево с галочками) и история за неделю
        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)
        page = QWidget()
        body = QVBoxLayout(page)
        body.setContentsMargins(0, 10, 0, 0)
        body.setSpacing(10)

        # Дерево: галочки копятся до кнопки «Применить», папка читается, когда её раскрывают
        self.tree = tree.SelectionTree(self.gui.cfg)
        self.tree.changed.connect(self._summary)
        self.tree.period_changed.connect(self.gui.set_interval)
        self.tree.reported.connect(self._show_note)
        self.tree.setMinimumHeight(200)
        body.addWidget(self.tree, 1)

        where = QHBoxLayout()
        self.btn_root = self._link("", lambda: self.gui.show_settings(0))
        self.btn_account = self._link("Аккаунт: уточняю…", lambda: self.gui.show_settings(1))
        where.addWidget(self.btn_root)
        where.addSpacing(24)
        where.addWidget(self.btn_account)
        where.addStretch(1)
        # Появляется, только когда есть накопленные правки галочек
        self.btn_apply = QPushButton("Применить")
        self.btn_apply.setObjectName("Primary")
        self.btn_apply.setToolTip("Накопленные правки вступят в силу: выбор сохранится, "
                                  "изменившееся движок сверит с облаком заново")
        self.btn_apply.clicked.connect(self.gui.apply_tree_selection)
        self.btn_apply.setVisible(False)
        where.addWidget(self.btn_apply)
        reload = QToolButton(text="Обновить")
        reload.setToolTip("Перечитать раскрытые папки: вдруг на Диске что-то появилось с другого устройства")
        reload.clicked.connect(self.tree.refresh_open)
        where.addWidget(reload)
        recalc = QToolButton(text="Пересчитать размеры")
        recalc.clicked.connect(self.gui.refresh_sizes)
        where.addWidget(recalc)
        body.addLayout(where)

        self.note = muted_label("")
        body.addWidget(self.note)
        self.history = HistoryPage()
        self.tabs.addTab(page, "Синхронизация")
        self.tabs.addTab(self.history, "История синхронизации")
        self.tree.set_root(self.gui.cfg.get("root") or "")

    def _open_selected(self) -> None:
        """«Открыть папку»: папка выделенной строки, нет выделения — корень Диска."""
        item = self.tree.currentItem()
        if item is not None and item.data(0, tree.KIND) != "holder" and item.data(0, tree.WHERE) == "cloud":
            tell(self.gui, self, "disk",
                 "Эта папка есть только в облаке. Она появится на компьютере, когда включите галочку.")
            return
        path = self.tree.selected_folder()
        if path is not None and path.is_dir():
            open_path(path)
        elif path is not None:
            tell(self.gui, self, "error", f"Папки нет на диске:\n{path}")

    def _show_note(self, text: str) -> None:
        self.tree_note = text
        self._summary()

    def _summary(self) -> None:
        colors = theme.colors()
        edited = len(self.tree.edits)
        self.btn_apply.setVisible(edited > 0)
        self.btn_apply.setText(f"Применить ({edited})")
        if self.tree_note:
            self.note.setText(self.tree_note)
            self.note.setStyleSheet(f"color: {colors['error']};")
            return
        if edited:
            self.note.setText(tree.selection_summary(self.tree.preview_cfg).rstrip(".")
                              + f". Не применено изменений: {edited} — нажмите «Применить».")
            self.note.setStyleSheet(f"color: {colors['warn']};")
            return
        self.note.setText(tree.selection_summary(self.gui.cfg).rstrip(".")
                          + ". Галочка включит или выключит синхронизацию после «Применить»; "
                            "треугольник слева раскрывает папку.")
        self.note.setStyleSheet(f"color: {colors['muted']};")

    def apply(self, st: dict, status: dict) -> None:
        colors = theme.colors()
        self.icon_label.setPixmap(self.gui.icons[status["key"]].pixmap(60, 60))
        self.title.setText(status["title"])
        self.subtitle.setText(status["sub"])
        self.subtitle.setStyleSheet(f"color: {colors['muted']};")
        self.btn_root.setText(f"Папка Диска: {self.gui.cfg.get('root') or 'не выбрана'}")

        configured = status.get("configured", True)
        self.btn_open.setEnabled(bool(self.gui.cfg.get("root")))
        self.btn_pause.setText("Включить синхронизацию" if status["paused"] else "Отключить синхронизацию")
        self.btn_pause.setToolTip(ON_HINT if status["paused"] else OFF_HINT)
        self.btn_setup.setVisible(not configured)
        self.btn_resync.setVisible(bool(status.get("resync_names")))
        confirm_pending = bool(status.get("confirm_names"))
        sweep_names = status.get("sweep_names") or []
        sweep_ok = bool(status.get("sweep_ok"))
        self.btn_confirm.setVisible(confirm_pending or sweep_ok or bool(sweep_names))
        self.btn_confirm.setEnabled(not sweep_ok)    # подтверждено — кнопка неактивна до конца разницы
        if confirm_pending:
            self.btn_confirm.setText("Всё верно, продолжить")
            self.btn_confirm.setToolTip("Файлов в отмеченных строках стало намного меньше: подтверждаете, "
                                        "что это правильно, — и удаление заканчивается (и в облаке тоже).")
        elif sweep_ok:
            self.btn_confirm.setText("Убрать с компьютера")
            self.btn_confirm.setToolTip("Уже подтверждено: записи убираются по 3 за проход; прогресс — "
                                        "в «Истории синхронизации». Кнопка неактивна, пока разница "
                                        "«на компьютере есть, но не отмечено» не устранена, и исчезнет "
                                        "вместе с ней.")
        else:
            self.btn_confirm.setText("Убрать с компьютера")
            self.btn_confirm.setToolTip("Эти записи лежат на компьютере без галочки, а копии их есть "
                                        "в облаке (в дереве — «не отмечено — лежит на компьютере»). "
                                        "Подтверждение разрешит убрать их копии с компьютера; в облаке "
                                        "всё останется, а файлы без копии в облаке останутся и на компьютере.")

        cfg = self.gui.cfg
        if self.tree.root != (cfg.get("root") or ""):      # сменили папку Диска — дерево заново
            self.tree_note = ""
            self.unit_keys = []
            self.tree.set_root(cfg.get("root") or "")
        keys = [row["key"] for row in selection.rows(cfg)]
        if keys != self.unit_keys:                        # выбор изменился не через это окно
            self.unit_keys = keys
            self.tree.sync_states()
        # Проход закончился (или уборка с компьютера продвинулась) — перечитать раскрытые папки
        # сам: пометки «есть только в облаке» и «не отмечено» обновляются без нажатия «Обновить».
        last = st.get("last_run") or {}
        finished = last.get("finished")
        sweep_paths = tuple((st.get("sweep") or {}).get("paths") or [])
        if self._seen_finished is not None and not st.get("running") \
                and (finished != self._seen_finished or sweep_paths != self._sweep_seen):
            self.tree.refresh_open()
        self._seen_finished, self._sweep_seen = finished, sweep_paths
        self.tree.show_info(st)                           # само дерево не перечитывается
        self._summary()
        self.history.refresh()

    def closeEvent(self, event) -> None:   # noqa: N802 (имя задаёт Qt)
        gui = self.gui
        if gui.cfg.get("gui", {}).get("close_to_tray", True) and gui.tray is not None:
            event.ignore()
            self.hide()
            if not gui.cfg.get("gui", {}).get("tray_hint_shown", False):
                gui.tray.showMessage("Программа свернулась в трей",
                                     "Синхронизация продолжает работать. Чтобы открыть окно снова, "
                                     "щёлкните по значку.",
                                     QSystemTrayIcon.MessageIcon.Information, 7000)
                cfg = common.load_config()
                cfg.setdefault("gui", {})["tray_hint_shown"] = True
                common.save_config(cfg)
                gui.cfg = cfg
        else:
            event.accept()
            QApplication.quit()


class Gui:
    def __init__(self, app: QApplication, *, with_tray: bool = True):
        self.app = app
        self._cfg = common.load_config()
        self.shape: dict = {}                 # каким был выбор на прошлом проходе — чтобы заметить изменения
        self.icons = icons.all_icons()
        self.status: dict | None = None
        self.tray: QSystemTrayIcon | None = None
        self.settings: SettingsDialog | None = None
        self.tray_menu: QMenu | None = None
        self.account: dict = {}
        self.account_loading = False
        self.rows: dict[str, dict] = {}
        self.reset_pending = False
        self.bridge = _Bridge()
        self.bridge.account.connect(self._account_loaded)
        self.bridge.connection.connect(self._connection_checked)
        self.window = MainWindow(self)
        if with_tray and QSystemTrayIcon.isSystemTrayAvailable():
            self._build_tray()
        self.timer = QTimer()
        self.timer.setInterval(POLL_MS)
        self.timer.timeout.connect(self.poll)

    @property
    def cfg(self) -> dict:
        return self._cfg

    @cfg.setter
    def cfg(self, value: dict) -> None:
        self._cfg = value
        window = getattr(self, "window", None)
        if window is not None:
            window.tree.cfg = value           # дерево выбирает прямо в настройках окна

    # ------------------------------------------------------------ тема

    def apply_theme(self, setting: str) -> None:
        theme.apply(self.app, setting)
        self.window.history.restyle()                  # журнал раскрашен цветами темы
        self.poll()

    # ------------------------------------------------------------ трей

    def _build_tray(self) -> None:
        """Меню значка: статус, включить или отключить синхронизацию, показать окно, выход."""
        tray = QSystemTrayIcon(self.icons["idle"])
        tray.setObjectName("ydSyncTray")
        menu = QMenu()
        self.tray_menu = menu
        self.act_status = menu.addAction(common.NAME)       # статус — первой строкой, как в заголовке окна
        self.act_status.setEnabled(False)
        menu.addSeparator()
        self.act_pause = menu.addAction("Отключить синхронизацию")   # или «Включить синхронизацию»
        self.act_pause.triggered.connect(self.toggle_pause)
        act_window = menu.addAction("Показать окно")
        act_window.triggered.connect(self.show_window)
        menu.addSeparator()
        act_quit = menu.addAction("Выход")
        act_quit.triggered.connect(self.quit)
        menu.aboutToShow.connect(self.poll)
        tray.setContextMenu(menu)
        tray.activated.connect(self._tray_activated)
        tray.messageClicked.connect(self.show_window)
        self.tray = tray
        tray.show()
        self.poll()

    def _tray_activated(self, reason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.show_window()

    def _apply_tray(self, status: dict) -> None:
        if self.tray is None:
            return
        self.tray.setIcon(self.icons[status["key"]])
        self.tray.setToolTip(f"{common.NAME} — {status['title']}\n{status['sub']}")
        self.act_status.setText(f"{common.NAME}: {status['title']}")
        self.act_pause.setText("Включить синхронизацию" if status["paused"] else "Отключить синхронизацию")

    # ------------------------------------------------------------ состояние

    def units(self) -> dict:
        """Что происходит со службами; заодно — настроена ли программа и как называются строки."""
        self.rows = {row["key"]: row for row in selection.rows(self.cfg)}
        running, timer_active = False, True
        try:
            out = common.systemctl("show", common.SERVICE, "-p", "ActiveState", "-p", "SubState",
                                   "--value", timeout=8).stdout
            words = out.split()
            running = "activating" in words and "start" in words
            timer_active = common.systemctl("is-active", common.TIMER, timeout=8).returncode == 0
        except (OSError, subprocess.SubprocessError):
            pass
        self.shape = self._shape(self.cfg)
        return {"running": running, "timer_active": timer_active,
                "configured": bool(self.cfg.get("root")), "selected": bool(self.rows),
                "titles": {key: row["title"] for key, row in self.rows.items()},
                "files": common.read_json(common.SIZES_FILE).get("files") or {}}   # для «изменено N из M»

    def poll(self) -> None:
        st = common.load_state()
        status = compute_status(st, self.units())
        self.status = status
        if self.reset_pending and status["key"] != "sync":     # движок закончил — можно сбрасывать
            self.reset_pending = False
            self.reset_sync_state()
        self.window.apply(st, status)
        self._apply_tray(status)

    # ------------------------------------------------------------ аккаунт

    def load_account(self) -> None:
        """Кто вошёл в Яндекс.Диск (в фоне; сам запрос — только чтение)."""
        if self.account_loading:
            return
        self.account_loading = True

        def work() -> None:
            self.bridge.account.emit(common.account_info(self.cfg))

        threading.Thread(target=work, daemon=True).start()

    def _account_loaded(self, info: dict) -> None:
        self.account_loading = False
        self.account = info
        self.window.btn_account.setText(f"Аккаунт: {describe_account(info)}")
        if self.settings is not None:
            self.settings.show_account(info)
        self._check_account(info)

    def _check_account(self, info: dict) -> None:
        """Вход по-новому: тот же аккаунт — схема папок и прежняя сверка сохраняются, ничего
        не пересчитывается. Другой аккаунт — прежняя сверка относилась к другому облаку:
        отмеченное остаётся, но всё оно сверится с облаком заново, с самого начала."""
        login = info.get("login")
        if not login or login == self.cfg.get("account"):
            return
        saved = self.cfg.get("account")
        self.cfg["account"] = login
        common.save_config(self.cfg)
        if not saved:
            common.log(f"Запомнен аккаунт: {login}")       # первый вход — только запомнить
            return
        common.log(f"Аккаунт сменился: {saved} → {login} — отмеченное сохранено, сверка начнётся заново")
        tell(self, self.window, "error",
             f"Вошёл другой аккаунт: {saved} → {login}.\n\n"
             "Отмеченные папки и файлы сохранены, но прежняя сверка относилась к другому аккаунту — "
             "все отмеченные строки сверятся с облаком заново. Первая сверка может идти долго.")
        if (self.status or {}).get("key") == "sync":
            self.reset_pending = True      # движок перепишет state.json в конце прохода — сбросим после
        else:
            self.reset_sync_state(f"аккаунт = {login}")
        try:
            common.SIZES_FILE.unlink()
        except OSError:
            pass
        self.start_size_worker()
        self.poll()

    def reload_account(self) -> None:
        """Справка об аккаунте устарела (сменились аккаунт или папка) — узнать заново."""
        try:
            common.ACCOUNT_FILE.unlink()
        except OSError:
            pass
        self.account = {}
        self.account_loading = False
        self.load_account()

    def check_connection(self) -> tuple[bool, str]:
        remote = self.cfg.get("remote", "")
        try:
            result = subprocess.run(
                [self.cfg.get("rclone") or "rclone", "lsd", f"{remote}:", "--max-depth", "1",
                 "--contimeout", "15s", "--timeout", "25s", "--retries", "1",
                 "--low-level-retries", "2", "--log-level", "ERROR"],
                capture_output=True, text=True, errors="replace", timeout=90, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"Не получилось проверить: {exc}"[:200]
        if result.returncode == 0:
            return True, "Связь есть, Яндекс.Диск отвечает."
        return False, engine.friendly_error([result.stderr])

    def _connection_checked(self, ok: bool, text: str) -> None:
        if self.settings is not None:
            self.settings.connection_checked(ok, text)

    def reset_sync_state(self, why: str = "") -> None:
        """После смены папки Диска (или аккаунта) — сверить всё заново, начиная с начальной даты."""
        state = common.load_state()
        state["folders"] = {}             # прежние даты и счётчики относились к другому облаку
        state.pop("last_run", None)
        common.save_state(state)
        common.log("Настройки изменены: " + (why or f"папка Диска = {self.cfg['root']}") + " — сверка начнётся заново")

    # ------------------------------------------------------------ действия

    def _start_engine(self) -> None:
        common.ensure_dirs()
        common.RUN_NOW_FLAG.touch()
        result = common.systemctl("start", "--no-block", common.SERVICE)
        if result.returncode != 0:
            self.warn("Не получилось запустить синхронизацию",
                      (result.stderr or "Неизвестная ошибка").strip())
        QTimer.singleShot(600, self.poll)

    def resync_now(self, _checked: bool = False) -> None:
        """Заново сверить с облаком строки, которым это нужно (об этом просит сам движок)."""
        status = self.status or {}
        keys, names = status.get("resync_keys") or [], status.get("resync_names") or []
        if status.get("key") == "sync" or not keys:
            return
        listed = ", ".join(names[:3]) + ("…" if len(names) > 3 else "")
        if not ask(self, self.parent(), "sync",
                   f"Заново сверить с облаком:\n{listed}?\n\n"
                   "Файлы не пропадут: если версии различаются, останется более новая. "
                   "Небольшие папки на всякий случай копируются в домашнюю папку."):
            return
        backup_ok = self.backup_units(keys)
        self._request_resync(keys)
        self._start_engine()
        if not backup_ok:
            self.warn("Резервная копия не получилась", "Синхронизация всё равно запущена.")

    def confirm_pending(self, _checked: bool = False) -> None:
        """Кнопка подтверждения: массовое удаление в синхронизации или уборка с компьютера."""
        status = self.status or {}
        if status.get("confirm_keys"):
            self.confirm_loss()
        elif status.get("sweep_names") and not status.get("sweep_ok"):
            self.confirm_sweep()

    def confirm_loss(self) -> None:
        """«Всё верно, продолжить»: пользователь подтвердил, что массовое удаление — не ошибка."""
        status = self.status or {}
        keys, names = status.get("confirm_keys") or [], status.get("confirm_names") or []
        if status.get("key") == "sync" or not keys:
            return
        if not ask(self, self.parent(), "error",
                   f"В «{', '.join(names[:3])}» файлов стало намного меньше, и программа ничего не стала "
                   "удалять.\n\nТак и должно быть? Тогда удаление будет закончено — и в облаке тоже.",
                   ok="Всё верно, продолжить"):
            return
        st = common.load_state()
        for key in keys:
            rec = (st.get("folders") or {}).get(key)
            if rec is not None:
                rec.pop("needs_confirm", None)
                rec["confirm_loss"] = True
        common.save_state(st)
        common.log(f"Пользователь подтвердил удаление: {', '.join(keys)}")
        self._start_engine()

    def confirm_sweep(self) -> None:
        """«Убрать с компьютера»: папки без галочки, копии которых есть в облаке, будут убраны.

        Подтверждение пишется в файл-команду — его прочтёт ближайший проход, даже если
        сейчас идёт другой (проходы идут почти подряд, ждать свободного момента не надо).
        """
        status = self.status or {}
        names = status.get("sweep_names") or []
        if status.get("sweep_ok") or not names:
            return
        listed = ", ".join(names[:4]) + ("…" if len(names) > 4 else "")
        busy = status.get("key") == "sync"
        if not ask(self, self.parent(), "sync",
                   f"Убрать с компьютера (хранить только в облаке):\n{listed}?\n\n"
                   "Эти папки не отмечены галочкой, а копии их есть в облаке. С компьютера они будут "
                   "убраны, в облаке останутся. Файлы, которых в облаке нет, останутся на компьютере — "
                   "об этом будет запись в «Истории»."
                   + ("\n\nДвижок сейчас занят проходом — уборка пойдёт в начале ближайшего прохода."
                      if busy else ""),
                   ok="Убрать с компьютера"):
            return
        common.ensure_dirs()
        common.SWEEP_OK_FLAG.touch()
        common.log("Пользователь подтвердил уборку с компьютера: " + ", ".join(names))
        if busy:
            self.poll()                  # движок занят: флаг прочтёт ближайший проход сам
        else:
            self._start_engine()

    BACKUP_FILES, BACKUP_BYTES = 5000, 2 * 1024 ** 3     # папки больше этого не копируем

    def backup_units(self, keys: list[str]) -> bool:
        """Копия небольших строк «в обе стороны» в ~/RC4YD-backup-<дата>/ перед пересинхронизацией.

        Большие папки не копируются: копия заняла бы много места и времени.
        Возвращает False, если какая-то из папок не скопировалась.
        """
        ok = True
        base = Path.home() / f"RC4YD-backup-{time.strftime('%Y-%m-%d')}"
        for key in keys:
            row = self.rows.get(key)
            source = selection.local_path(self.cfg, row) if row else None
            if source is None or not source.is_dir():
                ok = False
                continue
            if row["kind"] == "files":                   # отдельные файлы: копируем только их
                chosen = [source / (name[len(row["path"]) + 1:] if row["path"] else name)
                          for name in row["files"]]
            else:
                chosen = (Path(folder) / name            # генератор: большую папку не обходим целиком
                          for folder, _, names in os.walk(source) for name in names)
            total = size = 0
            for path in chosen:
                total += 1
                size += file_size(path)
                if total > self.BACKUP_FILES or size > self.BACKUP_BYTES:
                    break
            if total > self.BACKUP_FILES or size > self.BACKUP_BYTES:
                common.log(f"Резервная копия {key}: папка большая — не делается")
                continue
            target = base / key.replace("/*", " (отдельные файлы)").replace("/", " › ")
            try:
                if row["kind"] == "files":
                    for path in chosen:
                        copy = target / path.relative_to(source)
                        copy.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(path, copy)
                    code = 0
                else:
                    code = subprocess.run(
                        ["rsync", "-rlt", "--chmod=Du=rwx,Dgo=rx,Fu=rw,Fgo=r", f"{source}/", f"{target}/"],
                        capture_output=True, timeout=1800, check=False).returncode
                common.log(f"Резервная копия {key} → {target} (код {code})")
                ok = ok and code == 0
            except (OSError, subprocess.SubprocessError) as exc:
                common.log(f"Не получилось сделать резервную копию {key}: {exc}")
                ok = False
        return ok

    def _request_resync(self, keys: list[str]) -> None:
        """Попросить движок заново сверить перечисленные строки (при ближайшем запуске).

        Файл-команда надёжнее, чем править состояние самому: движок может работать прямо сейчас
        и переписать state.json в конце прохода.
        """
        keys = [key for key in keys if key]
        if not keys:
            return
        names: list | None = []
        if common.RESYNC_FLAG.exists():
            try:
                data = json.loads(common.RESYNC_FLAG.read_text(encoding="utf-8"))
                names = data if isinstance(data, list) else None    # пустой или непонятный файл значил «все»: не сужаем
            except (OSError, ValueError):
                names = None
        if names is not None:
            common.write_json(common.RESYNC_FLAG, list(dict.fromkeys([*names, *keys])))
            common.log("Запрошена пересинхронизация: " + ", ".join(keys))

    @staticmethod
    def _shape(cfg: dict) -> dict:
        """Какие строки получаются из настроек и чем они заданы — чтобы заметить изменения выбора."""
        return {row["key"]: (row["kind"], row["path"],
                             json.dumps(row.get("rules") or row.get("files") or [], sort_keys=True,
                                        ensure_ascii=False))
                for row in selection.rows(cfg)}

    def apply_selection(self, new: dict, *, fresh: bool = False) -> None:
        """Применить настройки из мастера: аккаунт, папка Диска и выбор, который был раньше."""
        cfg = common.load_config()
        before = self._shape(cfg)
        root_changed = bool(new.get("root")) and new["root"] != cfg.get("root")
        remote_changed = bool(new.get("remote")) and new["remote"] != cfg.get("remote")
        for key in ("root", "remote", "tree", "folders"):
            if key in new:
                cfg[key] = new[key]
        if cfg.get("root"):
            cfg["root"] = os.path.normpath(cfg["root"])      # «/папка/..» и «/папка» — один путь
        common.save_config(cfg)
        self.cfg = cfg
        common.log("Настройки изменены: " + ("мастер подключения" if fresh else "что синхронизировать"))
        self.reload_account()                  # свежая справка об аккаунте: заодно заметит смену аккаунта
        if root_changed:
            if (self.status or {}).get("key") == "sync":
                self.reset_pending = True      # движок перепишет state.json в конце прохода — сбросим после
            else:
                self.reset_sync_state()
            try:
                common.SIZES_FILE.unlink()
            except OSError:
                pass
            self.start_size_worker()
        else:
            after = self._shape(cfg)
            # Новые и изменившиеся строки — заново сверить с облаком (снять и снова поставить галочку —
            # способ начать заново для папки, из которой всё исчезло); при смене аккаунта — все.
            changed = list(after) if remote_changed else [
                key for key in after if key not in before or before[key] != after[key]]
            self._request_resync(changed)
        self.poll()

    def show_setup(self, _checked: bool = False) -> None:
        """Мастер: аккаунт → папка Диска. Что синхронизировать, отмечают галочками в окне."""
        if (self.status or {}).get("key") == "sync":
            self.warn("Синхронизация идёт", "Подождите, пока она закончится, и повторите.")
            return
        if self.cfg.get("root") and not ask(self, self.parent(), "sync",
                                            "Пройти настройку заново?\n\n"
                                            "Можно снова войти в аккаунт и выбрать папку Диска на компьютере. "
                                            "Что синхронизировать, вы отметите потом галочками в окне. "
                                            "Сама папка с файлами не меняется."):
            return
        dialog = wizard.Wizard(self, self.parent())
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.apply_selection(dialog.result(), fresh=True)

    def apply_tree_selection(self) -> None:
        """Кнопка «Применить»: перенести накопленные правки дерева в настройки и пересверить изменившееся.

        Снять галочку и снова поставить — способ начать для папки заново, поэтому изменившиеся
        строки сверяются с облаком ещё раз. Снятые галочки означают «хранить только в облаке»:
        свежие версии сначала уедут в облако, затем локальные копии будут убраны (prune.py) —
        для снятых путей спрашиваем подтверждение.
        """
        widget = self.window.tree
        old_tree = dict(self.cfg.get("tree") or {})
        unmarked = selection.unmarked_between(old_tree, widget.preview_cfg.get("tree") or {})
        owners: dict[str, dict | None] = {}
        backup_ok = True
        if unmarked:
            if not ask(self, self.parent(), "sync", self._unmount_text(unmarked),
                       ok="Убрать с компьютера"):
                return
            owners = prune.owners({**self.cfg, "tree": old_tree}, unmarked)
            keys = sorted({unit["key"] for unit in owners.values() if unit})
            backup_ok = self.backup_units(keys)      # небольшие папки — на всякий случай в домашнюю
        widget.apply_pending()
        after = self._shape(self.cfg)
        changed = [key for key in after if key not in self.shape or self.shape[key] != after[key]]
        self.shape = after
        common.save_config(self.cfg)
        common.log("Настройки изменены: что синхронизировать"
                   + (f" (заново сверить: {', '.join(changed)})" if changed else ""))
        self._request_resync(changed)
        if unmarked:
            prune.add(prune.entries_from_owners(owners))
            self._start_engine()                     # пусть уборка начнётся сразу, не дожидаясь таймера
            if not backup_ok:
                self.warn("Резервная копия не получилась", "Уборка с компьютера всё равно запущена.")
        self.poll()

    @staticmethod
    def _unmount_text(unmarked: list[str]) -> str:
        """Вопрос для снятых галочек: что будет убрано с компьютера и что при этом защищено."""
        listed = ", ".join(prune.display(path) for path in unmarked[:6])
        if len(unmarked) > 6:
            listed += f" (и ещё {len(unmarked) - 6})"
        return (f"Убрать с компьютера (хранить только в облаке):\n{listed}?\n\n"
                "Свежие версии сначала загрузятся в облако (это может занять время), затем локальные "
                "копии будут удалены. В облаке ничего не удалится. Файлы, которых в облаке нет или "
                "чьи версии в облаке другие, останутся на компьютере — об этом будет запись в «Истории».")

    def set_interval(self, key: str, minutes: int) -> None:
        """В строке дерева выбрали период."""
        self.cfg.setdefault("folders", {}).setdefault(key, {})["interval_min"] = int(minutes)
        common.save_config(self.cfg)
        self.poll()

    def toggle_pause(self) -> None:
        self.set_paused(not (self.status or {}).get("paused", False))

    def set_paused(self, paused: bool) -> None:
        args = ("disable", "--now", common.TIMER) if paused else ("enable", "--now", common.TIMER)
        result = common.systemctl(*args)
        if result.returncode != 0:
            self.warn("Не получилось", (result.stderr or "Неизвестная ошибка").strip())
            return
        common.log("Синхронизация отключена: расписание выключено" if paused
                   else "Синхронизация включена: расписание работает")
        if paused and (self.status or {}).get("key") == "sync":
            # Идущий проход — остановить аккуратно: движок даёт rclone завершить текущее и запоминает,
            # что остановлен; недоделанное будет сделано в следующий раз.
            common.systemctl("stop", "--no-block", common.SERVICE)
        QTimer.singleShot(400, self.poll)

    def autostart_enabled(self) -> bool:
        try:
            return common.systemctl("is-enabled", common.GUI_SERVICE, timeout=8).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def set_autostart(self, on: bool) -> None:
        result = common.systemctl("enable" if on else "disable", common.GUI_SERVICE)
        if result.returncode != 0:
            self.warn("Не получилось изменить автозапуск",
                      (result.stderr or "Неизвестная ошибка").strip())

    def refresh_sizes(self) -> None:
        try:
            common.SIZES_FILE.unlink()
        except OSError:
            pass
        self.start_size_worker()

    def start_size_worker(self) -> None:
        alive = [t for t in threading.enumerate() if t.name == "yd-sizes" and t.is_alive()]
        if alive:
            return
        kept = common.read_json(common.SIZES_FILE)
        saved = common.ts_of(kept.get("date"))
        fresh = saved is not None and common.now_ts() - saved < SIZES_MAX_AGE
        counted = set(kept.get("files") or {})
        known = [key for key in (kept.get("folders") or {}) if key in counted]   # и размер, и число файлов
        if fresh and all(row["key"] in known for row in selection.rows(self.cfg)):
            return                               # размеры и число файлов свежие и по всем строкам
        worker = SizeWorker(self.cfg)
        worker.name = "yd-sizes"
        worker.start()

    # ------------------------------------------------------------ окно и диалоги

    def parent(self) -> QWidget | None:
        return self.window if self.window.isVisible() else None

    def show_window(self) -> None:
        window = self.window
        self.poll()
        if not window.isVisible() or window.isMinimized():
            window.showNormal()
        window.raise_()
        window.activateWindow()
        QTimer.singleShot(150, focus_in_niri)     # окно только что показано — дать niri привести его

    def warn(self, title: str, text: str) -> None:
        tell(self, self.parent(), "error", f"{title}:\n{text}")

    def show_settings(self, tab: int = 0) -> None:
        self.load_account()
        dialog = SettingsDialog(self, tab)
        self.settings = dialog
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        self.settings = None
        if accepted:
            dialog.apply()
        else:
            self.apply_theme(self.cfg.get("gui", {}).get("theme", theme.DEFAULT))   # откат предпросмотра
        self.poll()

    def quit(self) -> None:
        if ask(self, self.parent(), "idle",
               "Закрыть программу?\n\nЗначок исчезнет из трея, но синхронизация продолжит работать "
               "по расписанию.\nВернуть значок: меню приложений → «RClone для Яндекс.Диск»."):
            self.app.quit()

    def start(self) -> None:
        gui = self.cfg.get("gui", {})
        if gui.get("seen", False) and gui.get("start_minimized", True) and self.tray is not None:
            self.window.hide()
        else:
            self.show_window()
            if not gui.get("seen", False):
                cfg = common.load_config()
                cfg.setdefault("gui", {})["seen"] = True
                common.save_config(cfg)
                self.cfg = cfg
        common.prune_log()                        # в истории — только последние 7 дней
        self.timer.start()
        self.start_size_worker()
        self.load_account()
        if not self.cfg.get("root"):
            QTimer.singleShot(400, self.show_setup)       # первый запуск: сразу мастер


def _already_running() -> bool:
    """Если окно уже запущено — просим его показаться и возвращаем True."""
    socket = QLocalSocket()
    socket.connectToServer(INSTANCE)
    if not socket.waitForConnected(1000):
        QLocalServer.removeServer(INSTANCE)   # остался от прошлого падения
        return False
    socket.write(b"show")
    socket.flush()
    socket.waitForBytesWritten(1000)
    socket.disconnectFromServer()
    return True


def selftest(argv: list[str]) -> int:
    """Проверка без показа на экране: строит окно, делает снимок (--shot путь);
    --open папка — раскрыть папку в дереве (можно несколько раз);
    --dialog [account] — снять окно настроек; --wizard 0|1 — страницу мастера;
    --theme system|dark|light; состояние и размеры можно подменить (--state, --sizes путь-к-json)."""
    def value(flag: str) -> str:
        position = argv.index(flag) + 1 if flag in argv else 0
        return argv[position] if position and position < len(argv) else None

    def values(flag: str) -> list[str]:
        return [argv[i + 1] for i, part in enumerate(argv) if part == flag and i + 1 < len(argv)]

    if value("--state"):
        common.STATE_FILE = Path(value("--state"))
    if value("--sizes"):
        common.SIZES_FILE = Path(value("--sizes"))
    if "--fake-units" in argv:
        paused = "--paused" in argv
        Gui.units = lambda self: {"running": False, "timer_active": not paused,          # type: ignore[method-assign]
                                  "configured": bool(self.cfg.get("root"))}
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication(["yd-sync-selftest"])
    app.setStyle("Fusion")
    load_qt_translations(app)
    app.setQuitOnLastWindowClosed(False)
    gui = Gui(app, with_tray=False)
    gui.apply_theme(value("--theme") or theme.DEFAULT)

    target = gui.window
    if "--dialog" in argv:
        gui.settings = SettingsDialog(gui, 1 if "account" in argv else 0)
        target = gui.settings
    page = value("--wizard")
    if page is not None:
        target = wizard.Wizard(gui)
        target.show_page(int(page))
    target.show()
    if "--history" in argv:                       # снять вкладку истории
        gui.window.tabs.setCurrentWidget(gui.window.history)
        gui.window.history.refresh(force=True)
    window_tree = gui.window.tree
    opened = values("--open")
    if window_tree.top is not None:               # дождаться, пока прочитается всё, что раскрыто
        def pending() -> list:                      # начатые чтения папок (свёрнутые не читаются)
            return [item for item in window_tree.by_path.values()
                    if item.data(0, tree.KIND) == "dir" and item.data(0, tree.LOADED) is None]

        def wait(items: list) -> None:
            deadline = time.time() + 60
            while time.time() < deadline and any(item.data(0, tree.LOADED) is not True for item in items):
                app.processEvents()
                time.sleep(0.05)

        wait([window_tree.top])
        for name in opened:                       # раскрыть заданные папки (путь от корня Диска)
            parts, path = name.strip("/").split("/"), ""
            for part in parts:
                path = f"{path}/{part}" if path else part
                item = window_tree.by_path.get(path)
                if item is not None:
                    window_tree.expandItem(item)
                    wait([item])
        deadline = time.time() + 60
        while time.time() < deadline and pending():
            app.processEvents()
            time.sleep(0.05)
    gui.load_account()
    deadline = time.time() + 12
    while time.time() < deadline and not gui.account:
        app.processEvents()
        time.sleep(0.05)
    for _ in range(6):
        app.processEvents()
        gui.poll()
        time.sleep(0.02)

    print("ТЕМА:", theme.label())
    print("ЗАГОЛОВОК  :", gui.window.title.text())
    print("ПОДЗАГОЛОВОК:", gui.window.subtitle.text())
    print("НИЗ ОКНА   :", gui.window.btn_root.text(), "|", gui.window.btn_account.text())
    print("ПОД ДЕРЕВОМ:", gui.window.note.text())
    print("ИСТОРИЯ   :", f"{len(common.events())} событий; вкладок: {gui.window.tabs.count()}")
    if hasattr(target, "next"):                  # мастер: состояние кнопок
        print("КНОПКИ     :", "«" + target.next.text() + "»",
              "включена" if target.next.isEnabled() else "выключена",
              "| «Назад»", "видна" if not target.back.isHidden() else "скрыта")
    for item, key in window_tree.rows_with_units()[:6]:
        combo = window_tree.itemWidget(item, window_tree.COL_PERIOD)
        period = combo.currentText() if combo is not None else ""
        print("    ", " | ".join([item.text(0), period, item.text(window_tree.COL_SIZE),
                                   item.text(window_tree.COL_LAST), item.text(window_tree.COL_STATE)]))
    shot = value("--shot")
    if shot:
        if target is gui.window:
            target.setGeometry(0, 0, 1120, 820)
        else:
            target.adjustSize()
            app.processEvents()
            target.adjustSize()
        app.processEvents()
        target.grab().save(shot)
        print("СНИМОК:", shot, target.size().toTuple())
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[2:] if argv is None else argv)
    if "--selftest" in argv:
        return selftest(argv)

    QGuiApplication.setApplicationName(common.NAME)   # имя значка в трее (Id и Title)
    QGuiApplication.setDesktopFileName("yd-sync")
    QGuiApplication.setApplicationDisplayName(common.TITLE)
    app = QApplication([common.TITLE, *argv])
    app.setQuitOnLastWindowClosed(False)   # без окна программа живёт в трее
    app.setStyle("Fusion")                 # полностью подчиняется нашей палитре
    load_qt_translations(app)
    theme.apply(app, common.load_config().get("gui", {}).get("theme", theme.DEFAULT))

    if _already_running():
        print("Программа уже запущена — показываю окно.")
        return 0
    server = QLocalServer()
    server.listen(INSTANCE)
    gui = Gui(app)
    server.newConnection.connect(lambda: (server.nextPendingConnection(), gui.show_window()))
    # «Системная»: тема рабочего стола может смениться на ходу — обновить выделение и подписи
    app.paletteChanged.connect(
        lambda palette: gui.apply_theme("system") if theme.current() == "system" else None)
    gui.start()
    return app.exec()
