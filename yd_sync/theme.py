"""Цветовые темы окна.

«Системная» — как было в первой версии: окно не навязывает своих цветов и берёт их у рабочего
стола (у пользователя их задаёт Нокталия через тему GTK). От себя добавляем только приглушённое
выделение строки: системное было светло-голубым, и надписи на нём не читались.

«Стандартная» — палитра Catppuccin: ночная (Mocha) и дневная (Latte). Цвета взяты из официального
репозитория catppuccin/palette (версия 1.8.0). Отрисовку ведёт стиль Fusion с нашей палитрой —
он подчиняется ей целиком.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication

PALETTE = {
    "dark": {
        "label": "Стандартная: ночь · Catppuccin Mocha",
        "rosewater": "#f5e0dc", "flamingo": "#f2cdcd", "pink": "#f5c2e7", "mauve": "#cba6f7",
        "red": "#f38ba8", "maroon": "#eba0ac", "peach": "#fab387", "yellow": "#f9e2af",
        "green": "#a6e3a1", "teal": "#94e2d5", "sky": "#89dceb", "sapphire": "#74c7ec",
        "blue": "#89b4fa", "lavender": "#b4befe", "text": "#cdd6f4", "subtext0": "#a6adc8",
        "subtext1": "#bac2de", "overlay0": "#6c7086", "overlay1": "#7f849c", "overlay2": "#9399b2",
        "surface0": "#313244", "surface1": "#45475a", "surface2": "#585b70", "base": "#1e1e2e",
        "mantle": "#181825", "crust": "#11111b",
    },
    "light": {
        "label": "Стандартная: день · Catppuccin Latte",
        "rosewater": "#dc8a78", "flamingo": "#dd7878", "pink": "#ea76cb", "mauve": "#8839ef",
        "red": "#d20f39", "maroon": "#e64553", "peach": "#fe640b", "yellow": "#df8e1d",
        "green": "#40a02b", "teal": "#179299", "sky": "#04a5e5", "sapphire": "#209fb5",
        "blue": "#1e66f5", "lavender": "#7287fd", "text": "#4c4f69", "subtext0": "#6c6f85",
        "subtext1": "#5c5f77", "overlay0": "#9ca0b0", "overlay1": "#8c8fa1", "overlay2": "#7c7f93",
        "surface0": "#ccd0da", "surface1": "#bcc0cc", "surface2": "#acb0be", "base": "#eff1f5",
        "mantle": "#e6e9ef", "crust": "#dce0e8",
    },
}

THEMES = (("system", "Системная"), ("light", "Стандартная: день"), ("dark", "Стандартная: ночь"))
DEFAULT = "dark"
_current = DEFAULT

# Цвета состояний строк для «Системной» — те же, что были в первой версии окна.
SYSTEM_STATUS = {
    "dark": {"ok": "#57c773", "error": "#ff7b72", "muted": "#9aa4af", "busy": "#6cb6ff", "warn": "#ffb36b"},
    "light": {"ok": "#1a7f37", "error": "#cf222e", "muted": "#6e7781", "busy": "#0969da", "warn": "#9a6700"},
}


def mode_for(setting: str) -> str:
    return setting if setting in ("system", "dark", "light") else DEFAULT


def current() -> str:
    return _current


def label(mode: str | None = None) -> str:
    mode = mode or _current
    return "Системная · цвета рабочего стола" if mode == "system" else PALETTE[mode]["label"]


def _blend(first: QColor, second: QColor, part: float) -> str:
    """Смешать два цвета: part — доля второго. Так получаем приглушённый оттенок акцента."""
    return QColor.fromRgbF(
        first.redF() * (1 - part) + second.redF() * part,
        first.greenF() * (1 - part) + second.greenF() * part,
        first.blueF() * (1 - part) + second.blueF() * part).name()


def system_colors() -> dict:
    """Цвета «Системной»: из текущей палитры Qt, то есть из темы рабочего стола.

    Пересчитываются при каждом вызове — тема рабочего стола может смениться на ходу.
    """
    palette = QGuiApplication.palette()
    dark = QGuiApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
    role = palette.color
    # Выделение строки: акцент системы, разбавленный фоном окна, — приглушённый, но «свой».
    return {
        "mode": "system",
        "window": role(QPalette.ColorRole.Window).name(),
        "surface": role(QPalette.ColorRole.Button).name(),
        "surface_alt": role(QPalette.ColorRole.AlternateBase).name(),
        "border": _blend(role(QPalette.ColorRole.WindowText), role(QPalette.ColorRole.Window), 0.75),
        "text": role(QPalette.ColorRole.WindowText).name(),
        **SYSTEM_STATUS["dark" if dark else "light"],
        "header": role(QPalette.ColorRole.WindowText).name(),
        "selection": _blend(role(QPalette.ColorRole.Highlight), role(QPalette.ColorRole.Base), 0.62),
        "accent": role(QPalette.ColorRole.Highlight).name(),
        "accent_text": role(QPalette.ColorRole.HighlightedText).name(),
        "link": role(QPalette.ColorRole.Link).name(),
        # Тумблер: белая ручка видна и на строке, и на выделении.
        "knob_off": "#ffffff", "track_off": "#77767b" if dark else "#9a9996",
    }


def colors(mode: str | None = None) -> dict:
    """Смысловые цвета темы: окно, поверхности, текст, выделение, акцент, статусы."""
    mode = mode or _current
    if mode == "system":
        return system_colors()
    c = PALETTE[mode]
    if mode == "dark":
        return {
            "mode": mode, "window": c["base"], "surface": c["surface0"], "surface_alt": c["mantle"],
            "border": c["surface0"], "text": c["text"], "muted": c["overlay2"], "header": c["subtext0"],
            "selection": c["surface1"], "accent": c["lavender"], "accent_text": c["crust"],
            "link": c["blue"], "ok": c["green"], "error": c["red"], "busy": c["blue"],
            "warn": c["peach"], "knob_off": c["text"], "track_off": c["overlay0"],
            "mid": c["surface1"],
        }
    return {
        "mode": mode, "window": c["base"], "surface": c["surface0"], "surface_alt": c["mantle"],
        "border": c["surface1"], "text": c["text"], "muted": c["subtext0"], "header": c["subtext0"],
        "selection": c["surface1"], "accent": c["blue"], "accent_text": c["base"],
        "link": c["blue"], "ok": c["green"], "error": c["red"], "busy": c["blue"],
        "warn": c["peach"], "knob_off": c["base"], "track_off": c["overlay0"],
        "mid": c["overlay1"],        # рамки галочек и кнопок: заметнее, чем surface1, на светлом фоне
    }


# «Системная» почти целиком рисуется темой рабочего стола; от себя — читаемое выделение
# и одинаковые с «Стандартной» отступы в таблице.
SYSTEM_QSS = """
QTableWidget::item {{ padding: 0 8px; }}
QTableWidget::item:selected, QTreeWidget::item:selected {{ background-color: {selection}; color: {text}; }}
QTreeWidget {{ outline: 0; }}
QTreeWidget::item {{ padding: 3px 2px; }}
QHeaderView::section {{ padding: 6px 8px; }}
QFrame#HLine {{ color: {border}; max-height: 1px; }}
QPushButton#Link {{
    background: transparent;
    border: none;
    padding: 0;
    color: {link};
    text-align: left;
}}
QLabel[muted="true"] {{ color: {muted}; }}
"""

QSS = """
QTableWidget, QTreeWidget {{
    background-color: {window};
    alternate-background-color: {surface_alt};
    selection-background-color: {selection};
    selection-color: {text};
    border: 1px solid {border};
}}
QTableWidget::item {{ padding: 0 8px; }}
QTableWidget::item:selected, QTreeWidget::item:selected {{ background-color: {selection}; color: {text}; }}
QTreeWidget {{ outline: 0; }}
QTreeWidget::item {{ padding: 3px 2px; }}
QTreeWidget::branch {{ background-color: {window}; }}
QHeaderView::section {{
    background-color: {surface_alt};
    color: {header};
    border: none;
    border-bottom: 1px solid {border};
    border-right: 1px solid {border};
    padding: 6px 8px;
    font-weight: 600;
}}
QTableCornerButton::section {{ background-color: {surface_alt}; border: none; }}
/* Системная GTK-тема отдаёт Qt жирный шрифт для всех кнопок — задаём толщину явно. */
QPushButton, QToolButton {{ font-weight: 400; }}
QPushButton#Primary {{
    background-color: {accent};
    color: {accent_text};
    border: none;
    border-radius: 6px;
    padding: 7px 18px;
    font-weight: 700;
}}
QPushButton#Primary:hover {{ background-color: {accent_hover}; }}
QPushButton#Primary:disabled {{ background-color: {surface}; color: {muted}; }}
QPushButton#Link {{
    background: transparent;
    border: none;
    padding: 0;
    color: {link};
    text-align: left;
}}
QPushButton#Link:hover {{ color: {accent}; }}
QLabel[muted="true"] {{ color: {muted}; }}
QProgressBar {{
    background-color: {surface};
    border: none;
    border-radius: 4px;
    max-height: 8px;
    min-height: 8px;
}}
QProgressBar::chunk {{ background-color: {accent}; border-radius: 4px; }}
QToolTip {{ background-color: {surface_alt}; color: {text}; border: 1px solid {border}; padding: 5px 7px; }}
QTabWidget::pane {{ border: 1px solid {border}; top: -1px; }}
QTabBar::tab {{
    background-color: {surface_alt};
    color: {muted};
    padding: 8px 18px;
    border: 1px solid {border};
    border-bottom: none;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
    margin-right: 2px;
}}
QTabBar::tab:selected {{ background-color: {window}; color: {text}; }}
QFrame#HLine {{ color: {border}; max-height: 1px; }}
"""


def apply(app: QApplication, setting: str) -> str:
    """Применить тему к приложению; возвращает фактически выбранный режим."""
    global _current
    _current = mode_for(setting)
    if _current == "system":
        app.setPalette(QPalette())          # без своей палитры — окно красит тема рабочего стола
        app.setStyleSheet(SYSTEM_QSS.format(**colors()))
        return _current

    k = colors()
    accent = QColor(k["accent"])
    k["accent_hover"] = accent.lighter(106).name() if _current == "dark" else accent.darker(112).name()

    p = QPalette()

    def color(role: QPalette.ColorRole, value: str, group: QPalette.ColorGroup = QPalette.ColorGroup.All):
        p.setColor(group, role, QColor(value))

    color(QPalette.ColorRole.Window, k["window"])
    color(QPalette.ColorRole.WindowText, k["text"])
    color(QPalette.ColorRole.Base, k["window"])
    color(QPalette.ColorRole.AlternateBase, k["surface_alt"])
    color(QPalette.ColorRole.Text, k["text"])
    color(QPalette.ColorRole.Button, k["surface"])
    color(QPalette.ColorRole.ButtonText, k["text"])
    color(QPalette.ColorRole.Light, k["selection"])
    color(QPalette.ColorRole.Midlight, k["surface"])
    color(QPalette.ColorRole.Mid, k["mid"])
    color(QPalette.ColorRole.Dark, PALETTE[_current]["surface2"])
    color(QPalette.ColorRole.Shadow, PALETTE[_current]["crust"])
    color(QPalette.ColorRole.Highlight, k["accent"])
    color(QPalette.ColorRole.HighlightedText, k["accent_text"])
    color(QPalette.ColorRole.ToolTipBase, k["surface_alt"])
    color(QPalette.ColorRole.ToolTipText, k["text"])
    color(QPalette.ColorRole.PlaceholderText, k["muted"])
    color(QPalette.ColorRole.Link, k["link"])
    color(QPalette.ColorRole.LinkVisited, PALETTE[_current]["mauve"])
    for role in (QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText, QPalette.ColorRole.WindowText):
        p.setColor(QPalette.ColorGroup.Disabled, role, QColor(PALETTE[_current]["overlay0"]))
    app.setPalette(p)
    app.setStyleSheet(QSS.format(**k))
    return _current
