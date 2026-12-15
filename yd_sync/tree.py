"""Дерево папок и файлов с галочками — сердце главного окна программы.

Выбор лежит прямо в настройках: в cfg["tree"] (см. selection.py). Галочки копятся отдельно
(см. edits и apply_pending): щелчок меняет только вид дерева, а настоящие настройки
переписываются по кнопке «Применить» — одним махом, без запроса на каждую папку.

Содержимое папки читается только когда её раскрывают: с компьютера и из облака, по одному
запросу к облаку на раскрытую папку. Целиком дерево не читается никогда. При открытии окна
прочитывается только верхний уровень, а путь до каждой синхронизирующейся папки раскрывается
сам — чтобы сразу было видно её состояние.

У папок, которые синхронизируются, в строке стоят период, размер, последний запуск и состояние.
Если отмечены только отдельные файлы внутри папки, эти сведения стоят в строке самой папки
(с пометкой «файлы»).
"""
from __future__ import annotations

import os
import subprocess
import threading
import time

from PySide6.QtCore import QObject, QPointF, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QPainter, QPalette, QPen, QPolygonF
from PySide6.QtWidgets import (
    QComboBox, QHeaderView, QStyle, QStyledItemDelegate, QStyleOptionViewItem, QTreeWidget, QTreeWidgetItem,
)

from . import common, connect, selection, theme

PATH, KIND, WHERE, LOADED = (Qt.ItemDataRole.UserRole + i for i in range(4))
ON, MIXED, OFF = Qt.CheckState.Checked, Qt.CheckState.PartiallyChecked, Qt.CheckState.Unchecked
PICK = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsUserCheckable
LEFT = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
RIGHT = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter


class _Bridge(QObject):
    """Сигналы из фоновых потоков в поток интерфейса."""
    listed = Signal(int, str, object, str)    # поколение дерева, путь, записи, пояснение


class _Combo(QComboBox):
    """Список периода в строке дерева: колесо мыши над ним прокручивает дерево, а не меняет период."""

    def wheelEvent(self, event) -> None:   # noqa: N802 (имя задаёт Qt)
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()


class _CheckPainter(QStyledItemDelegate):
    """Галочки своего рисунка (только колонка имени).

    Серый фон у галочки — элемент включён не своей галочкой: вместе с папкой над ним (чирка) или
    в нём включена только часть (чёрточка). Обычный фон — галочка поставлена здесь. Пустая рамка —
    выключено.
    """

    def initStyleOption(self, option: QStyleOptionViewItem, index) -> None:   # noqa: N802 (имя задаёт Qt)
        super().initStyleOption(option, index)
        if index.column() == SelectionTree.COL_NAME:
            # рамку галочки рисует стиль — всегда пустую (он смотрит и на checkState, и на флаги);
            # знак поверх ставим сами
            option.checkState = Qt.CheckState.Unchecked
            option.state = ((option.state & ~(QStyle.StateFlag.State_On | QStyle.StateFlag.State_NoChange))
                            | QStyle.StateFlag.State_Off)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        option = QStyleOptionViewItem(option)
        self.initStyleOption(option, index)
        tree = self.parent()
        item, rect = None, None
        if (index.column() == SelectionTree.COL_NAME
                and option.features & QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator):
            item = tree.itemFromIndex(index)
            if item is not None and item.data(0, KIND) != "holder":
                rect = tree.style().subElementRect(QStyle.SubElement.SE_ItemViewItemCheckIndicator, option, tree)
        tree.style().drawControl(QStyle.ControlElement.CE_ItemViewItem, option, painter, tree)
        if rect is not None and rect.isValid():
            self._sign(painter, rect, item, option, tree)

    @staticmethod
    def _sign(painter: QPainter, rect, item: QTreeWidgetItem, option: QStyleOptionViewItem, tree) -> None:
        state = item.checkState(0)
        own = item.data(0, PATH) in (tree.preview_cfg.get("tree") or {})
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if not own and state in (ON, MIXED):        # серый фон: включено не своей галочкой
            haze = QColor(option.palette.color(QPalette.ColorRole.Mid))
            haze.setAlpha(150)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(haze)
            painter.drawRoundedRect(rect.adjusted(2, 2, -2, -2), 2.0, 2.0)
        picked = option.state & QStyle.StateFlag.State_Selected
        ink = QColor(option.palette.highlightedText().color() if picked else option.palette.text().color())
        pen = QPen(ink, 1.7)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        x, y, w, h = rect.x(), rect.y(), rect.width(), rect.height()
        if state == ON:
            painter.drawPolyline(QPolygonF([QPointF(x + .22 * w, y + .53 * h), QPointF(x + .43 * w, y + .74 * h),
                                            QPointF(x + .79 * w, y + .30 * h)]))
        elif state == MIXED:
            painter.drawLine(QPointF(x + .28 * w, y + .5 * h), QPointF(x + .72 * w, y + .5 * h))
        painter.restore()


# ---------------------------------------------------------------- чтение папок

def local_entries(root: str, rel: str) -> dict[str, str]:
    """Имя -> "dir" или "file": что лежит в папке на компьютере (скрытые не показываем)."""
    try:
        with os.scandir(os.path.join(root, rel) if rel else root) as it:
            return {e.name: "dir" if e.is_dir(follow_symlinks=False) else "file"
                    for e in it if not e.name.startswith(".")}
    except OSError:
        return {}


def cloud_entries(rclone: str, remote: str, rel: str, prefix: str = "") -> dict[str, str] | None:
    """То же в облаке. None — облако не ответило; папки в облаке нет — пусто.

    Пока идёт проход, Яндекс ограничивает и лишние запросы (429) — поэтому до трёх попыток."""
    path = f"{prefix}/{rel}" if prefix and rel else (prefix or rel)
    last = None
    for attempt in range(3):
        try:
            out = subprocess.run(
                [rclone, *connect.NET, "lsjson", f"{remote}:{path}", "--max-depth", "1",
                 "--no-modtime", "--no-mimetype"],
                capture_output=True, text=True, errors="replace", timeout=240, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        if out.returncode == 0:
            found = {}
            for entry in common.json_items(out.stdout):  # rclone отдаёт либо массив JSON, либо по записи в строке
                name = str(entry.get("Name") or "")
                if name and not name.startswith("."):
                    found[name] = "dir" if entry.get("IsDir") else "file"
            return found
        last = out.stderr
        low = last.lower()
        if "not found" in low or "didn't find directory" in low:
            return {}                    # папки в облаке нет — это ответ, а не сбой
        if attempt < 2:
            time.sleep(1.5)
    return None


def list_entries(rclone: str, remote: str, root: str, rel: str, prefix: str = "") -> tuple[dict, str]:
    """Сложить вместе содержимое папки на компьютере и в облаке: имя -> (вид, где есть).

    Если облако не ответило, записи помечаются «offline»: о том, что в облаке, ничего
    утверждать нельзя — ни «есть», ни «нет»."""
    local = local_entries(root, rel)
    cloud = cloud_entries(rclone, remote, rel, prefix)
    if cloud is None:
        return {name: (kind, "offline") for name, kind in local.items()}, \
            "Облако не отвечает — показываю только то, что есть на компьютере."
    entries = {name: (kind, "local") for name, kind in local.items()}
    for name, kind in cloud.items():
        if name in entries:
            entries[name] = (entries[name][0], "both")
        else:
            entries[name] = (kind, "cloud")
    return entries, ""


def selection_summary(cfg: dict) -> str:
    """Одной строкой: что отмечено в дереве."""
    found = selection.units(cfg)
    dirs = sum(1 for unit in found if unit["kind"] == "dir")
    files = sum(len(unit["files"]) for unit in found if unit["kind"] == "files")
    if (cfg.get("tree") or {}).get("") is True:
        return "Выбран весь Диск" + (f", с исключениями: {dirs + files - 1}" if dirs + files > 1 else "")
    if not dirs and not files:
        return "Ничего не отмечено — синхронизироваться ничего не будет."
    parts = []
    if dirs:
        parts.append(f"{dirs} {common.plural(dirs, 'папка', 'папки', 'папок')}")
    if files:
        parts.append(f"{files} {common.plural(files, 'отдельный файл', 'отдельных файла', 'отдельных файлов')}")
    return "Выбрано: " + ", ".join(parts)


# ---------------------------------------------------------------- дерево

class SelectionTree(QTreeWidget):
    changed = Signal()                  # набор накопленных правок изменился (настройки ещё не тронуты)
    period_changed = Signal(str, int)   # в строке выбрали период: ключ строки, минуты
    reported = Signal(str)              # пояснение к чтению (пустая строка — всё в порядке)

    HEADERS = ["Папки и файлы", "Период", "Размер", "Последний запуск", "Состояние"]
    COL_NAME, COL_PERIOD, COL_SIZE, COL_LAST, COL_STATE = range(5)
    CLOUD_ONLY = "есть только в облаке"
    CLOUD_HINT = "Скачается на компьютер, когда включите галочку."
    LOCAL_ONLY = "есть только на компьютере"
    LOCAL_HINT = "В облаке этого нет: с галочкой загрузится в облако при синхронизации."
    OFFLINE_HINT = "Облако не ответило, когда папку читали. Нажмите «Обновить», чтобы перечитать."
    UNMARKED = "не отмечено — лежит на компьютере"
    UNMARKED_HINT = ("Копия будет убрана с компьютера при синхронизации, в облаке останется. "
                     "Файлы, которых в облаке нет, останутся на компьютере.")

    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.root = ""
        self.generation = 0
        self.top: QTreeWidgetItem | None = None
        self.by_path: dict[str, QTreeWidgetItem] = {}
        self.open_paths: set[str] = set()       # какие папки раскрыты — чтобы не терять раскрытие
        self.reveal: set[str] = set()           # папки, до которых нужно раскрыть путь (они отмечены)
        self.edits: dict[str, tuple[bool, bool]] = {}   # правки галочек до «Применить»: путь -> (включить, файл)
        self._preview: dict | None = None       # настройки с этими правками — кэш preview_cfg
        self._preview_src: dict | None = None   # к какому cfg построен кэш
        self.state: dict = {}                   # последнее состояние движка — для колонок сведений
        self.bridge = _Bridge(self)
        self.bridge.listed.connect(self._listed)
        self.setHeaderLabels(self.HEADERS)
        self.setIndentation(20)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        header = self.header()
        header.setHighlightSections(False)
        header.setDefaultAlignment(LEFT)
        header.setStretchLastSection(False)
        header.setSectionResizeMode(self.COL_NAME, QHeaderView.ResizeMode.Stretch)
        for column in (self.COL_PERIOD, self.COL_SIZE, self.COL_LAST):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(self.COL_STATE, QHeaderView.ResizeMode.Interactive)
        header.resizeSection(self.COL_STATE, 340)      # границу можно перетащить мышью
        self.itemExpanded.connect(self._expanded)
        self.itemExpanded.connect(lambda item: self.open_paths.add(item.data(0, PATH)))
        self.itemCollapsed.connect(lambda item: self.open_paths.discard(item.data(0, PATH)))
        self.itemChanged.connect(self._changed)
        self.setItemDelegate(_CheckPainter(self))       # галочки своего рисунка: серый фон — не своя

    # ------------------------------------------------------------ построение

    def set_root(self, root: str) -> None:
        """Начать дерево заново для папки root (пустая строка — показать только вершину)."""
        self.generation += 1
        self.blockSignals(True)
        self.clear()
        self.by_path = {}
        self.open_paths = set()
        self.reveal = set()
        self.edits = {}                      # новое дерево — прежние правки не имеют смысла
        self._preview = None
        self.root = root
        self.top = self._item(None, "Весь Диск", "", "dir", "both")
        self.blockSignals(False)
        self._refresh()
        if root and os.path.isdir(root):
            self.expandItem(self.top)            # верхний уровень — сразу; остальное — по спойлеру
            self._plan_reveal()
            self._reveal()

    def _plan_reveal(self) -> None:
        """Какие папки раскрыть, чтобы были видны все синхронизирующиеся строки."""
        found = selection.units(self.cfg)
        self.reveal |= {parent for unit in found if unit["kind"] == "dir"
                        for parent in self._ancestors(unit["path"])}
        self.reveal |= {path for unit in found if unit["kind"] == "files"
                        for path in self._ancestors(unit["path"], include_self=True)}

    @staticmethod
    def _ancestors(path: str, include_self: bool = False) -> set[str]:
        """Папки над path (и сама path, если попросили), без вершины."""
        found: set[str] = set()
        if include_self and path:
            found.add(path)
        while path:
            path = selection.parent(path)
            if path:
                found.add(path)
        return found

    def _item(self, parent, name: str, path: str, kind: str, where: str) -> QTreeWidgetItem:
        item = QTreeWidgetItem([name, "", "", "", ""])
        item.setData(0, PATH, path)
        item.setData(0, KIND, kind)
        item.setData(0, WHERE, where)
        item.setToolTip(0, name)
        for column in (self.COL_SIZE,):
            item.setTextAlignment(column, RIGHT)
        item.setTextAlignment(self.COL_PERIOD, LEFT)
        if kind == "dir":
            holder = QTreeWidgetItem(["…"])          # заглушка: пока папку не раскрыли, ничего не читаем
            holder.setData(0, KIND, "holder")
            holder.setFlags(Qt.ItemFlag.NoItemFlags)
            item.addChild(holder)
            item.setData(0, LOADED, False)
        if parent is None:
            self.addTopLevelItem(item)
        else:
            parent.addChild(item)
        self.by_path[path] = item
        return item

    def _expanded(self, item: QTreeWidgetItem) -> None:
        """Папку раскрыли впервые — прочитать её содержимое в фоне."""
        if item.data(0, LOADED) is not False:
            return
        path = item.data(0, PATH)
        self.blockSignals(True)
        item.setData(0, LOADED, None)                 # запрос отправлен
        item.child(0).setText(0, "Читаю…")
        self.blockSignals(False)
        self._list(item)

    def _list(self, item: QTreeWidgetItem) -> None:
        """Прочитать папку элемента в фоне (тот же путь — то же поколение дерева)."""
        job = (self.generation, self.rclone, self.remote, self.root, item.data(0, PATH), self.prefix)

        def work() -> None:
            gen, rclone, remote, root, rel, prefix = job
            try:
                entries, note = list_entries(rclone, remote, root, rel, prefix)
            except Exception as exc:  # noqa: BLE001 — ошибка чтения не должна ронять окно
                entries, note = {}, f"Не получилось прочитать папку: {exc}"
            self.bridge.listed.emit(gen, rel, entries, note)

        threading.Thread(target=work, daemon=True).start()

    def _listed(self, generation: int, path: str, entries, note: str) -> None:
        if generation != self.generation:
            return
        item = self.by_path.get(path)
        if item is None:
            return
        self.blockSignals(True)
        for old in item.takeChildren():
            self._forget(old)
        for name in sorted(entries, key=lambda n: (entries[n][0] != "dir", n.casefold(), n)):
            kind, where = entries[name]
            self._item(item, name, f"{path}/{name}" if path else name, kind, where)
        item.setData(0, LOADED, True)
        self.blockSignals(False)
        self.reported.emit(note)
        self._refresh()
        for index in range(item.childCount()):        # после обновления — раскрыть то, что было раскрыто
            child = item.child(index)
            if child.data(0, PATH) in self.open_paths and child.data(0, LOADED) is False:
                self.expandItem(child)
        self._reveal()
        self.show_info()

    def _forget(self, item: QTreeWidgetItem) -> None:
        self.by_path.pop(item.data(0, PATH), None)
        for index in range(item.childCount()):
            self._forget(item.child(index))

    def _reveal(self) -> None:
        """Раскрыть путь до отмеченных папок: иначе не видно их состояния."""
        for path in sorted(self.reveal, key=selection.depth):
            item = self.by_path.get(path)
            if item is not None and item.data(0, LOADED) is False and not item.isExpanded():
                self.expandItem(item)
        self.reveal = {path for path in self.reveal
                       if self.by_path.get(path) is None or not self.by_path[path].isExpanded()}

    def refresh_open(self) -> None:
        """Перечитать раскрытые папки — на Диске могло что-то появиться с другого устройства."""
        for path in sorted(self.open_paths, key=selection.depth):
            item = self.by_path.get(path)
            if item is None or item.data(0, LOADED) is not True:
                continue                              # ещё не прочитана или запрос уже отправлен
            self.blockSignals(True)
            for old in item.takeChildren():
                self._forget(old)
            holder = QTreeWidgetItem(["Читаю…"])
            holder.setData(0, KIND, "holder")
            holder.setFlags(Qt.ItemFlag.NoItemFlags)
            item.addChild(holder)
            item.setData(0, LOADED, False)
            self.blockSignals(False)
            self._list(item)

    @property
    def rclone(self) -> str:
        return connect.find_rclone(self.cfg) or self.cfg.get("rclone") or "rclone"

    @property
    def remote(self) -> str:
        return self.cfg.get("remote") or common.REMOTE

    @property
    def prefix(self) -> str:
        return str(self.cfg.get("remote_prefix") or "").strip("/")

    # ------------------------------------------------------------ галочки

    @property
    def preview_cfg(self) -> dict:
        """Настройки с ещё не применёнными правками галочек.

        Правки проигрываются по порядку щелчков на копии настроек: и галочки на экране, и итог
        внизу окна показывают то, что будет после «Применить», — а cfg не трогается.
        """
        if self._preview is None or self._preview_src is not self.cfg:
            probe = {**self.cfg, "tree": dict(self.cfg.get("tree") or {})}
            for path, (on, file) in self.edits.items():
                selection.set_marked(probe, path, on, file=file)
            self._preview, self._preview_src = probe, self.cfg
        return self._preview

    def _state(self, item: QTreeWidgetItem, marked, tree: dict) -> Qt.CheckState:
        path = item.data(0, PATH)
        on = marked(path)
        below = {marked(node) for node in tree if not path or node.startswith(path + "/")}
        if on and False in below:
            return MIXED                                  # внутри есть исключения
        if not on and True in below:
            return MIXED                                  # внутри что-то выбрано
        return ON if on else OFF

    def _refresh(self) -> None:
        """Привести галочки в соответствие с настройками и правками (по всем раскрытым узлам)."""
        if self.top is None:
            return
        preview = self.preview_cfg
        marked = selection.selector(preview)
        tree = preview.get("tree") or {}

        def walk(item: QTreeWidgetItem) -> None:
            if item.data(0, KIND) == "holder":
                return
            item.setFlags(PICK)
            item.setCheckState(0, self._state(item, marked, tree))
            for index in range(item.childCount()):
                walk(item.child(index))

        self.blockSignals(True)
        walk(self.top)
        self.blockSignals(False)

    def sync_states(self) -> None:
        """Настройки изменились не через это дерево — перепроверить галочки.

        Накопленные правки отбрасываются: они делались по устаревшему состоянию.
        """
        self.edits = {}
        self._preview = None
        self._plan_reveal()
        self._reveal()
        self._refresh()

    def _changed(self, item: QTreeWidgetItem, column: int) -> None:
        """Сигнал приходит и от наших же записей в элемент (колонки сведений, пометка «прочитано»),
        поэтому откликаемся только на галочку, которая стала отличаться от состояния с правками."""
        if column != 0 or item.data(0, KIND) == "holder":
            return
        if not item.flags() & Qt.ItemFlag.ItemIsUserCheckable:
            return
        preview = self.preview_cfg
        expected = self._state(item, selection.selector(preview), preview.get("tree") or {})
        if item.checkState(0) == expected:
            return
        # Правка копится сразу, при щелчке: быстрые щелчки не теряются (последний по пути — сильнее),
        # а применять их одним махом будет кнопка «Применить».
        self.edits[item.data(0, PATH)] = (item.checkState(0) == ON, item.data(0, KIND) == "file")
        self._preview = None
        QTimer.singleShot(0, self._settle)             # когда Qt закончит обрабатывать щелчок

    def _settle(self) -> None:
        """Отложенно показать накопленное (один пересчёт на всю серию быстрых щелчков)."""
        self._refresh()
        self.changed.emit()

    def apply_pending(self) -> None:
        """Перенести накопленные правки в настройки — по порядку щелчков, как их делал пользователь."""
        if not self.edits:
            return
        for path, (on, file) in self.edits.items():
            selection.set_marked(self.cfg, path, on, file=file)
        self.edits = {}
        self._preview = None
        self._refresh()

    def selected_folder(self):
        """Папка, в которой лежит выделенная строка (нет выделения — корень). None — корень не выбран."""
        item = self.currentItem()
        if item is not None and item.data(0, KIND) != "holder" and self.root:
            path = item.data(0, PATH)
            if item.data(0, KIND) == "file":
                path = selection.parent(path)
            return common.folder_path(self.cfg, path)
        return common.folder_path(self.cfg, "") if self.root else None

    # ------------------------------------------------------------ сведения о синхронизации

    def unit_of(self, item: QTreeWidgetItem, units: dict[str, dict]) -> str | None:
        """Ключ строки синхронизации, которой отвечает элемент папки: сама папка или её отдельные файлы."""
        if item.data(0, KIND) != "dir":
            return None
        path = item.data(0, PATH)
        if path in units and units[path]["kind"] == "dir":
            return path
        loose = f"{path}/*" if path else selection.ROOT_UNIT
        return loose if loose in units else None

    def show_info(self, st: dict | None = None) -> None:
        """Обновить колонки сведений по раскрытым строкам (само дерево не перечитывается)."""
        if st is not None:
            self.state = st
        if self.top is None:
            return
        st = self.state or {}
        colors = theme.colors()
        units = {row["key"]: row for row in selection.rows(self.cfg)}
        folders = st.get("folders") or {}
        sizes = (common.read_json(common.SIZES_FILE).get("folders") or {})
        phase = st.get("phase") or ""
        muted = QBrush(QColor(colors["muted"]))
        marked = selection.selector(self.cfg)

        def walk(item: QTreeWidgetItem) -> None:
            if item.data(0, KIND) == "holder":
                return
            key = self.unit_of(item, units)
            combo = self.itemWidget(item, self.COL_PERIOD)
            if key is None:
                if combo is not None:                      # перестала синхронизироваться
                    self.removeItemWidget(item, self.COL_PERIOD)
                item.setText(self.COL_SIZE, "")
                item.setText(self.COL_LAST, "")
                where = item.data(0, WHERE)
                path = item.data(0, PATH)
                if where == "cloud":
                    text, hint = self.CLOUD_ONLY, self.CLOUD_HINT
                elif where == "offline":
                    text, hint = "", self.OFFLINE_HINT     # о содержимом облака утверждать нельзя
                elif where == "local":
                    text, hint = self.LOCAL_ONLY, self.LOCAL_HINT
                elif path and not marked(path):            # копия и там, и там, а галочки нет
                    text, hint = self.UNMARKED, self.UNMARKED_HINT
                else:
                    text, hint = "", ""
                item.setText(self.COL_STATE, text)
                item.setForeground(self.COL_STATE, muted)
                item.setToolTip(self.COL_STATE, hint)
            else:
                loose = units[key]["kind"] == "files"
                if combo is None:
                    combo = _Combo()
                    for minutes in self.cfg.get("intervals") or [5, 15, 30, 60, 360, 1440, 10080]:
                        combo.addItem(period_label(int(minutes)), int(minutes))
                    combo.currentIndexChanged.connect(
                        lambda index, k=key, c=combo: self.period_changed.emit(k, int(c.itemData(index))))
                    combo.setFocusPolicy(Qt.FocusPolicy.ClickFocus)     # колесо и клавиши — дереву
                    self.setItemWidget(item, self.COL_PERIOD, combo)
                combo.blockSignals(True)
                index = combo.findData(common.folder_settings(self.cfg, key)["interval_min"])
                combo.setCurrentIndex(index if index >= 0 else 0)
                combo.blockSignals(False)
                # Период всегда относится к строке-владельцу: на вершине это «отдельные файлы
                # в корне» (или весь Диск, если он отмечен) — а не «какой-то общий период».
                combo.setToolTip(f"Как часто проверять изменения в «{units[key]['title']}». "
                                 "Период у каждой строки свой — этот ничего не перезатирает.")
                size = sizes.get(key)
                rec = folders.get(key) or {}
                text, color = unit_state(rec, phase, key, loose)
                item.setText(self.COL_SIZE, common.fmt_bytes(size) if size is not None else "…")
                item.setText(self.COL_LAST, common.fmt_time(rec.get("last_ok")) or "—")
                item.setText(self.COL_STATE, text)
                item.setForeground(self.COL_STATE, QBrush(QColor(color)))
                item.setToolTip(self.COL_STATE, text)
            for index in range(item.childCount()):
                walk(item.child(index))

        walk(self.top)

    def rows_with_units(self) -> list[tuple[QTreeWidgetItem, str]]:
        """Элементы раскрытых строк, которые синхронизируются, — с их ключами."""
        units = {row["key"]: row for row in selection.rows(self.cfg)}
        found: list[tuple[QTreeWidgetItem, str]] = []

        def walk(item: QTreeWidgetItem) -> None:
            if item.data(0, KIND) == "holder":
                return
            key = self.unit_of(item, units)
            if key is not None:
                found.append((item, key))
            for index in range(item.childCount()):
                walk(item.child(index))

        if self.top is not None:
            walk(self.top)
        return found


def period_label(minutes: int) -> str:
    return common.period_label(minutes)


def _first_upper(text: str) -> str:
    return text[:1].upper() + text[1:] if text else text


def unit_state(rec: dict, phase: str, key: str, loose: bool = False) -> tuple[str, str]:
    """Состояние строки и его цвет. loose — строка про отдельные файлы папки (ставим пометку)."""
    colors = theme.colors()
    if phase == f"two-way:{key}":
        return "Идёт синхронизация…", colors["busy"]
    if rec.get("needs_resync") and rec.get("stamp"):
        # строки без штампа (её первая сверка не закончилась) движок повторит сам — просьба не нужна
        return "Нужно пересинхронизировать", colors["error"]
    if rec.get("needs_confirm"):
        return "Нужно подтвердить удаление", colors["error"]
    if rec.get("ok") is False:
        color = colors["muted"] if rec.get("stopped") else colors["error"]     # остановлено вами — не ошибка
        return _first_upper(rec.get("message") or "Ошибка"), color
    if rec.get("last_ok"):
        return ("файлы: ок" if loose else "Ок"), colors["ok"]
    return ("файлы: ещё не синхронизировались" if loose else "Ещё не синхронизировалась"), colors["muted"]
