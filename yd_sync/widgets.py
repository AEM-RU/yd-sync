"""Мелкие элементы окна: переключатель-тумблер, строки и блоки настроек, окно вопроса."""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QLayout, QPushButton, QVBoxLayout, QWidget,
)

from . import common, theme

WIDTH, HEIGHT = 44, 26
TRACK = QRectF(3, 3, 38, 20)
KNOB = 16.0


# ---------------------------------------------------------------- тумблер
# Состояние видно по положению и цвету, а не по подписи: на светлом фоне выделенной строки
# подпись «Вкл.» терялась; тумблер читается на любом фоне. Рисует сам, цветами текущей темы.

class Switch(QWidget):
    toggled = Signal(bool)

    def __init__(self, checked: bool = False, accessible: str = "", parent=None):
        super().__init__(parent)
        self._checked = bool(checked)
        self.setFixedSize(WIDTH, HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName(accessible)
        self._sync_tip()

    def _sync_tip(self) -> None:
        self.setToolTip("Включено" if self._checked else "Выключено")

    def isChecked(self) -> bool:
        return self._checked

    def setChecked(self, checked: bool) -> None:
        """Программная установка — без сигнала (как QCheckBox.setChecked)."""
        checked = bool(checked)
        if checked != self._checked:
            self._checked = checked
            self._sync_tip()
            self.update()

    def toggle(self) -> None:
        self._checked = not self._checked
        self._sync_tip()
        self.update()
        self.toggled.emit(self._checked)

    def sizeHint(self) -> QSize:  # noqa: N802 (имя задаёт Qt)
        return QSize(WIDTH, HEIGHT)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.toggle()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.toggle()
            return
        super().keyPressEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        k = theme.colors()
        on, enabled = self._checked, self.isEnabled()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self.hasFocus():
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(k["accent"]), 1.4))
            painter.drawRoundedRect(QRectF(0.7, 0.7, WIDTH - 1.4, HEIGHT - 1.4), 12, 12)
        # Цвет «выключено» темнее выделенной строки — тумблер виден и на ней.
        track = k["accent"] if on else k["track_off"]
        if not enabled:
            track = k["muted"] if on else k["border"]
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(track))
        painter.drawRoundedRect(TRACK, TRACK.height() / 2, TRACK.height() / 2)
        x = TRACK.right() - KNOB / 2 - 2 if on else TRACK.left() + KNOB / 2 + 2
        knob = k["accent_text"] if on else k["knob_off"]
        painter.setBrush(QColor(k["muted"] if not enabled and on else knob))
        painter.drawEllipse(QPointF(x, TRACK.center().y()), KNOB / 2, KNOB / 2)
        painter.end()


# ---------------------------------------------------------------- общие элементы окон
# Нужны и окну программы (gui.py), и мастеру подключения (wizard.py) — поэтому лежат здесь.

def muted_label(text: str = "") -> QLabel:
    label = QLabel(text)
    label.setProperty("muted", True)
    label.setWordWrap(True)
    return label


def hline() -> QFrame:
    line = QFrame()
    line.setObjectName("HLine")
    line.setFrameShape(QFrame.Shape.HLine)
    return line


def row(title: str, hint: str, control: QWidget, value: QLabel | None = None) -> QWidget:
    """Строка настроек: слева название с пояснением, справа управление (как в параметрах GNOME)."""
    widget = QWidget()
    grid = QGridLayout(widget)
    grid.setContentsMargins(0, 7, 0, 7)
    grid.setColumnStretch(1, 1)
    grid.setColumnMinimumWidth(0, 250)     # пояснения переносятся не так часто
    grid.addWidget(QLabel(title), 0, 0)
    grid.addWidget(muted_label(hint), 1, 0)
    right = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
    if value is not None:
        grid.addWidget(value, 0, 1, 1, 1, right)
        grid.addWidget(muted_label(" "), 1, 1)
    grid.addWidget(control, 0, 2, 1 + bool(hint), 1, right)
    return widget


def block(title: str, hint: str, content) -> QWidget:
    """Блок настроек во всю ширину: заголовок с пояснением, а ниже — управление."""
    widget = QWidget()
    col = QVBoxLayout(widget)
    col.setContentsMargins(0, 0, 0, 8)
    col.setSpacing(3)
    heading = QLabel(title)
    heading_font = heading.font()
    heading_font.setBold(True)
    heading.setFont(heading_font)
    col.addWidget(heading)
    if hint:
        col.addWidget(muted_label(hint))
    col.addSpacing(5)
    if isinstance(content, QLayout):
        col.addLayout(content)
    else:
        col.addWidget(content)
    return widget


def set_elided_text(label: QLabel, text: str, max_width: int = 480) -> None:
    """Длинный путь сокращается посередине; целиком он — в подсказке и при копировании."""
    label.setToolTip(text)
    label.setText(label.fontMetrics().elidedText(text, Qt.TextElideMode.ElideMiddle, max_width))


class AskDialog(QDialog):
    """Вопрос или сообщение в стиле программы: наш значок и свои кнопки.

    Стандартное окно Qt берёт кнопки и значки из системной темы — на тёмном фоне
    они почти неразличимы, а подписи приходят по-английски."""

    def __init__(self, gui, icon: str, text: str, ok: str | None = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle(common.TITLE)
        picture = QLabel()
        picture.setPixmap(gui.icons[icon].pixmap(QSize(48, 48)))
        picture.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.label = QLabel(text)
        self.label.setTextFormat(Qt.TextFormat.PlainText)   # пути и имена — не разметка
        self.label.setWordWrap(True)
        # Размер текста считаем сами: обёрнутому тексту Qt в сетке отводит мало места и обрезает его.
        metrics = self.label.fontMetrics()
        width = min(460, max((metrics.horizontalAdvance(line) for line in text.split("\n")), default=0) + 2)
        height = metrics.boundingRect(QRect(0, 0, width, 0), Qt.TextFlag.TextWordWrap, text).height()
        self.label.setFixedSize(width, height + 4)
        grid = QGridLayout()
        grid.setColumnStretch(1, 1)
        grid.setHorizontalSpacing(16)
        grid.addWidget(picture, 0, 0, 1, 1, Qt.AlignmentFlag.AlignTop)
        grid.addWidget(self.label, 0, 1)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.addStretch(1)
        if ok:
            yes = QPushButton(ok)
            yes.setObjectName("Primary")
            yes.clicked.connect(self.accept)
            cancel = QPushButton("Отмена")
            cancel.setDefault(True)          # случайный Enter не подтвердит действие
            cancel.clicked.connect(self.reject)
            buttons.addWidget(yes)
            buttons.addWidget(cancel)
        else:
            close = QPushButton("ОК")
            close.clicked.connect(self.accept)
            buttons.addWidget(close)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 18)
        layout.setSpacing(18)
        layout.addLayout(grid)
        layout.addLayout(buttons)
        self.setFixedSize(self.sizeHint())   # размер по содержимому: композитор не растянет и
                                             # мышью не перетянешь — вёрстка не ломается


def ask(gui, parent: QWidget | None, icon: str, text: str, ok: str = "Да") -> bool:
    return AskDialog(gui, icon, text, ok, parent).exec() == QDialog.DialogCode.Accepted


def tell(gui, parent: QWidget | None, icon: str, text: str) -> None:
    AskDialog(gui, icon, text, None, parent).exec()
