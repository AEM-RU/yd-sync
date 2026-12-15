"""Мастер подключения к Яндекс.Диску — два шага: вход в аккаунт и папка Диска на компьютере.

Вход выполняет сам rclone: открывает страницу Яндекса в браузере (см. connect.py). Что
синхронизировать, пользователь отмечает галочками в главном окне — там дерево папок и файлов
(tree.py).
"""
from __future__ import annotations

import copy
import os
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QLabel
from PySide6.QtWidgets import (
    QDialog, QFileDialog, QHBoxLayout, QLineEdit, QPushButton, QStackedWidget, QVBoxLayout, QWidget,
)

from . import common, connect
from .widgets import muted_label


class _Bridge(QObject):
    """Сигналы из фоновых потоков в поток интерфейса."""
    login = Signal(str, object)               # событие входа: вид, значение


# ---------------------------------------------------------------- вход через браузер

class LoginBox(QWidget):
    """Вход через браузер: кнопка, ход выполнения и ссылка на страницу входа — на случай,
    если браузер не открылся сам."""

    done = Signal(bool, str)             # получился ли вход; пояснение

    def __init__(self, rclone: str, remote: str = common.REMOTE, parent=None):
        super().__init__(parent)
        self.rclone, self.remote = rclone, remote
        self.login: connect.Login | None = None
        self.bridge = _Bridge(self)
        self.bridge.login.connect(self._event)
        self.button = QPushButton("Войти в Яндекс")
        self.button.setObjectName("Primary")
        self.button.clicked.connect(self.start)
        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.link = QLabel("")
        self.link.setOpenExternalLinks(True)
        self.link.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.link.hide()
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(connect.LOGIN_TIMEOUT * 1000)
        self.timer.timeout.connect(self._timed_out)
        col = QVBoxLayout(self)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(8)
        line = QHBoxLayout()
        line.addWidget(self.button)
        line.addStretch(1)
        col.addLayout(line)
        col.addWidget(self.status)
        col.addWidget(self.link)

    def start(self, _checked: bool = False) -> None:
        self.login = connect.Login(self.rclone, self.remote)
        self.button.setEnabled(False)
        self.link.hide()
        self.status.setText("Открываю страницу входа в браузере…")
        self.timer.start()
        self.login.start(lambda kind, value="": self.bridge.login.emit(kind, value))

    def _event(self, kind: str, value) -> None:
        if kind == "link":
            self.link.setText(f'Если браузер не открылся, откройте страницу вручную: '
                              f'<a href="{value}">страница входа</a>')
            self.link.setToolTip(str(value))
            self.link.show()
        elif kind == "status":
            self.status.setText(str(value))
        elif kind == "done":
            self.timer.stop()
            self.login = None
            self.button.setEnabled(True)
            self.link.hide()
            self.done.emit(bool(value), self.status.text())

    def _timed_out(self) -> None:
        if self.login is not None:
            self.cancel()
            self.status.setText("Время ожидания вышло. Нажмите «Войти в Яндекс» ещё раз.")

    def cancel(self) -> None:
        self.timer.stop()
        if self.login is not None:
            self.login.cancel()
            self.login = None


class LoginDialog(QDialog):
    """Вход в аккаунт или смена аккаунта — из настроек."""

    def __init__(self, gui, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Вход в Яндекс.Диск")
        self.setMinimumWidth(520)
        self.box = LoginBox(connect.find_rclone(gui.cfg) or gui.cfg.get("rclone") or "rclone",
                            gui.cfg.get("remote") or common.REMOTE)
        self.box.done.connect(self._done)
        close = QPushButton("Отмена")
        close.clicked.connect(self.reject)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(close)
        col = QVBoxLayout(self)
        col.setContentsMargins(20, 20, 20, 16)
        col.setSpacing(16)
        col.addWidget(muted_label(
            "Откроется страница Яндекса в браузере. Войдите в аккаунт и нажмите «Разрешить» — "
            "программа проверит, что чтение и запись работают. Пароль и ключ доступа она "
            "нигде не сохраняет: ключ хранится в настройке rclone.\n"
            "Повторный вход в тот же аккаунт ничего не пересчитывает: отмеченные папки "
            "и результаты прежних сверок сохраняются."))
        col.addWidget(self.box)
        col.addStretch(1)
        col.addLayout(buttons)

    def _done(self, ok: bool, _text: str) -> None:
        if ok:
            self.accept()

    def reject(self) -> None:            # закрытие окна и Esc прерывают ожидание входа
        self.box.cancel()
        super().reject()


# ---------------------------------------------------------------- мастер

def _page(title: str, hint: str) -> tuple[QWidget, QVBoxLayout]:
    """Страница мастера: крупный заголовок, пояснение и место для управления."""
    widget = QWidget()
    col = QVBoxLayout(widget)
    col.setContentsMargins(24, 22, 24, 20)
    col.setSpacing(8)
    heading = QLabel(title)
    font = QFont(heading.font())
    font.setPointSizeF(font.pointSizeF() + 4)
    font.setBold(True)
    heading.setFont(font)
    col.addWidget(heading)
    col.addWidget(muted_label(hint))
    col.addSpacing(10)
    return widget, col


class Wizard(QDialog):
    """Мастер: аккаунт → папка Диска на компьютере.

    Настройки меняются в рабочей копии; в настоящие попадают только после «Готово»
    (gui.apply_selection). Отмена ничего не меняет и прерывает ожидание входа.
    """

    def __init__(self, gui, parent=None):
        super().__init__(parent)
        self.gui = gui
        self.cfg = copy.deepcopy(gui.cfg)
        self.rclone = connect.find_rclone(self.cfg) or self.cfg.get("rclone") or "rclone"
        self.remote_ready = self.cfg.get("remote", common.REMOTE) in connect.remotes(self.rclone)
        self.setWindowTitle("Подключение Яндекс.Диска")
        self.setMinimumSize(640, 400)
        self.resize(760, 420)

        self.stack = QStackedWidget()

        # 1. аккаунт
        page, col = _page("Вход в Яндекс.Диск",
                          "Откроется страница Яндекса в браузере. Войдите в свой аккаунт и нажмите "
                          "«Разрешить».\nПароль программа не спрашивает; ключ доступа хранит rclone.")
        self.login = LoginBox(self.rclone, self.cfg.get("remote") or common.REMOTE)
        self.login.done.connect(self._login_done)
        col.addWidget(self.login)
        if self.remote_ready:
            col.addWidget(muted_label(f"Подключение «{self.cfg.get('remote')}» уже настроено — "
                                      "можно продолжить с ним или войти заново."))
        col.addStretch(1)
        self.stack.addWidget(page)

        # 2. папка Диска
        page, col = _page("Папка Диска на компьютере",
                          "Папка, которая будет повторять Яндекс.Диск.")
        self.path = QLineEdit(self.cfg.get("root") or str(Path.home() / "Yandex.Disk"))
        browse = QPushButton("Выбрать…")
        browse.clicked.connect(self._browse)
        line = QHBoxLayout()
        line.setSpacing(10)
        line.addWidget(self.path, 1)
        line.addWidget(browse)
        col.addLayout(line)
        self.folder_note = muted_label("")
        col.addWidget(self.folder_note)
        col.addStretch(1)
        col.addWidget(muted_label("Дальше в окне программы отметьте галочками папки и файлы, "
                                  "которые нужно синхронизировать."))
        self.stack.addWidget(page)

        self.back = QPushButton("Назад")
        self.back.clicked.connect(lambda: self.show_page(self.stack.currentIndex() - 1))
        self.next = QPushButton("Далее")
        self.next.setObjectName("Primary")
        self.next.clicked.connect(self._next)
        cancel = QPushButton("Отмена")
        cancel.setDefault(True)
        cancel.clicked.connect(self.reject)
        nav = QHBoxLayout()
        nav.setSpacing(8)
        nav.addWidget(self.back)
        nav.addStretch(1)
        nav.addWidget(cancel)
        nav.addWidget(self.next)
        col = QVBoxLayout(self)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(0)
        col.addWidget(self.stack, 1)
        edge = QWidget()
        edge_layout = QVBoxLayout(edge)
        edge_layout.setContentsMargins(24, 12, 24, 16)
        edge_layout.addLayout(nav)
        col.addWidget(edge)

        self.path.textChanged.connect(self._update_nav)
        self.show_page(0)

    # ------------------------------------------------------------ шаги

    def show_page(self, index: int) -> None:
        self.stack.setCurrentIndex(max(0, min(index, self.stack.count() - 1)))
        self._update_nav()

    def _next(self, _checked: bool = False) -> None:
        if self.stack.currentIndex() < self.stack.count() - 1:
            self.show_page(self.stack.currentIndex() + 1)
        else:
            self.accept()

    def folder(self) -> str:
        text = self.path.text().strip()
        return os.path.normpath(os.path.expanduser(text)) if text else ""

    def _folder_ok(self) -> bool:
        path = self.folder()
        if not path or not os.path.isabs(path):
            return False
        return os.path.isdir(path) or os.path.isdir(os.path.dirname(path))

    def _browse(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Папка Яндекс.Диска на компьютере", self.folder())
        if path:
            self.path.setText(os.path.normpath(path))

    def _update_nav(self, *_args) -> None:
        index = self.stack.currentIndex()
        self.back.setVisible(index > 0)
        self.next.setText("Готово" if index == self.stack.count() - 1 else "Далее")
        if index == 0:
            self.next.setEnabled(self.remote_ready)
            return
        path = self.folder()
        if not path or not os.path.isabs(path):
            self.folder_note.setText("Укажите полный путь, например /home/имя/Yandex.Disk.")
        elif not self._folder_ok():
            self.folder_note.setText("Не получится создать папку в этом месте.")
        elif not os.path.isdir(path):
            self.folder_note.setText("Папка будет создана. Отмеченное появится в ней при первой синхронизации.")
        else:
            try:
                with os.scandir(path) as it:
                    filled = any(not entry.name.startswith(".") for entry in it)
            except OSError:
                filled = False
            self.folder_note.setText(
                "В папке уже есть файлы. При первой сверке с облаком совпадающие останутся на месте, "
                "а из разных версий — более новая." if filled else
                "Папка пустая. Отмеченное появится в ней при первой синхронизации.")
        self.next.setEnabled(self._folder_ok())

    def _login_done(self, ok: bool, _text: str) -> None:
        self.remote_ready = self.remote_ready or ok
        self._update_nav()
        if ok:
            self.show_page(1)

    def result(self) -> dict:
        self.cfg["root"] = self.folder()
        return self.cfg

    def reject(self) -> None:
        self.login.cancel()
        super().reject()
