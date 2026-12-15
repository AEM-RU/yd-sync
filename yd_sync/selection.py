"""Что синхронизируется: дерево с галочками и его разбор в единицы работы для движка.

Выбор хранится как отличия от родителя: в словаре tree лежат только те узлы, чьё состояние
отличается от состояния папки, в которой они лежат (папки — true/false, отдельные файлы —
"on"/"off"). Поэтому дерево из сотни тысяч файлов описывается несколькими строками, а
неотмеченная папка «включается» целиком одной записью.

Из отмеченного получаются единицы:
  * dir   — отмеченная папка, ни одна папка над которой не отмечена (rules — снятые и вновь
            отмеченные узлы внутри неё);
  * files — отдельные отмеченные файлы в неотмеченной папке.
Вся единица синхронизируется в обе стороны (rclone bisync).
"""
from __future__ import annotations

import re

from . import common

WHOLE = ""                      # ключ всего Диска
ROOT_UNIT = common.ROOT_UNIT    # ключ единицы «отдельные файлы в корне Диска» ("/*")


def parent(path: str) -> str:
    return path.rpartition("/")[0]


def depth(path: str) -> int:
    return path.count("/") + 1 if path else 0


def is_file(value) -> bool:
    return isinstance(value, str)


def glob(name: str) -> str:
    """Имя для правила rclone: спецсимволы шаблона ([ ] * ? { } \\) заключаются в скобки."""
    return re.sub(r"[\[\]*?{}\\]", lambda m: "[" + ("\\" if m.group() == "\\" else "") + m.group() + "]", name)


def _marked(tree: dict):
    """Функция «отмечен ли узел» для конкретного дерева (состояние папок над ним учтено)."""
    def marked(path: str) -> bool:
        node = path
        while node:
            if node in tree:
                return tree[node] is True or tree[node] == "on"
            node = parent(node)
        return tree.get(WHOLE) is True

    return marked


def selector(cfg: dict):
    """Функция: отмечен ли узел — с учётом состояния всех папок над ним."""
    return _marked(cfg.get("tree") or {})


def unmarked_between(old_tree: dict, new_tree: dict) -> list[str]:
    """Пути, отмеченные в старом дереве и не отмеченные в новом, — самые верхние из снятых.

    Потомки снятого родителя не возвращаются: убирается весь путь целиком. Пустой путь —
    был снят «Весь Диск».
    """
    was, now = _marked(old_tree or {}), _marked(new_tree or {})
    nodes = set(known_nodes(old_tree or {})) | set(known_nodes(new_tree or {})) | {WHOLE}
    top: list[str] = []
    for path in sorted((p for p in nodes if was(p) and not now(p)), key=depth):
        if not any(path == q or path.startswith(q + "/") for q in top):
            top.append(path)
    return top


def known_nodes(tree: dict) -> list[str]:
    """Все узлы выбора и папки над ними — от корня вниз."""
    nodes: set[str] = set()
    for path in tree:
        while path and path not in nodes:
            nodes.add(path)
            path = parent(path)
    return sorted(nodes, key=lambda p: (depth(p), p))


def set_marked(cfg: dict, path: str, on: bool, file: bool = False) -> None:
    """Отметить или снять узел (в cfg["tree"]) и убрать записи, ставшие лишними.

    Папка отмечается или снимается целиком: всё, что было выбрано внутри неё, забывается.
    """
    tree = cfg.setdefault("tree", {})
    for node in [n for n in tree if not path or n.startswith(path + "/")]:
        del tree[node]
    tree[path] = ("on" if on else "off") if file else on
    marked = selector(cfg)
    for node in list(tree):
        if node and marked(node) == marked(parent(node)):
            del tree[node]
    if tree.get(WHOLE) is False and not any(marked(node) for node in tree if node):
        del tree[WHOLE]          # «весь Диск выключен», а внутри ничего не отмечено — то же, что ничего


def units(cfg: dict) -> list[dict]:
    """Единицы работы по дереву выбора: {"key","kind":"dir","path","rules"} или {"key","kind":"files","path","files"}."""
    marked = selector(cfg)
    tree = cfg.get("tree") or {}
    found: dict[str, dict] = {}         # отмеченные папки без отмеченных предков — они и есть единицы
    files: dict[str, list[str]] = {}

    for path in [WHOLE, *known_nodes(tree)]:
        on = marked(path)
        nearest = None                     # ближайший отмеченный предок
        node = parent(path)
        while node:
            if marked(node):
                nearest = node
                break
            node = parent(node)
        file = is_file(tree.get(path))
        if nearest is None and not on:
            continue                              # узел не отмечен и не лежит в отмеченной области
        if nearest is None:
            if file:
                files.setdefault(parent(path), []).append(path)
            else:
                found.setdefault(path, {"key": path, "kind": "dir", "path": path, "rules": []})
        else:
            # Отмеченный предок без отмеченных предков уже прошел — он и есть единица
            found[nearest]["rules"].append({"path": path, "on": on, "file": file})

    return [*found.values(),
            *({"key": f"{folder}/*" if folder else ROOT_UNIT, "kind": "files", "path": folder, "files": sorted(names)}
              for folder, names in sorted(files.items()))]


def filter_text(unit: dict, extra: str = "") -> str:
    """Правила фильтра rclone для единицы.

    Глубокие правила идут первыми: rclone применяет первое подошедшее. Поэтому «папка целиком,
    кроме подпапки, но с двумя файлами внутри неё» записывается так:
        + /Подпапка/файл.txt
        - /Подпапка/**
    Дополнительные исключения из exclude.txt (extra) идут последними.
    """
    base = unit["path"]
    prefix = f"{base}/" if base else ""
    if unit["kind"] == "files":
        lines = [f"+ /{glob(name[len(prefix):])}" for name in unit["files"]]
        lines.append("- /**")
        return "\n".join(lines) + "\n" + extra
    lines = []
    for rule in sorted(unit["rules"], key=lambda r: (-depth(r["path"]), r["path"])):
        rel = glob(rule["path"][len(prefix):])
        tail = "" if rule["file"] else "/**"
        lines.append(f"{'+ ' if rule['on'] else '- '}/{rel}{tail}")
    return ("\n".join(lines) + "\n" if lines else "") + extra


def extra_text(path: str) -> str:
    """Дополнительные исключения (exclude.txt) в применении к папке path.

    Файл пишут вручную, по правилам rclone, пути — от корня Диска: «- /Obsidian/.obsidian/workspace*».
    Для единицы берутся правила из её поддерева, пути пересчитываются от папки единицы.
    """
    try:
        text = common.EXTRA_FILTER.read_text(encoding="utf-8")
    except OSError:
        return ""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line[0] not in "+-":
            continue
        rule_path = line[1:].lstrip()
        if not rule_path.startswith("/"):
            continue                               # не путь от корня Диска
        rel = rule_path[1:]
        if path:
            if not rel.startswith(path + "/"):
                continue                           # правило про другую папку
            rel = rel[len(path) + 1:]
        elif not rel:
            continue
        if rel:
            out.append(f"{line[0]} /{rel}")
    return "\n".join(out) + "\n" if out else ""


def title(unit: dict) -> str:
    if unit["kind"] == "files":
        where = unit["path"].replace("/", " › ") if unit["path"] else "Корень Диска"
        return f"{where} — файлы ({len(unit['files'])})"
    return "Весь Диск" if unit["path"] == WHOLE else unit["path"].replace("/", " › ")


def rows(cfg: dict) -> list[dict]:
    """Строки таблицы в окне — они же единицы работы движка: папки по алфавиту, затем файлы."""
    found = units(cfg)
    folders = sorted((u for u in found if u["kind"] == "dir"), key=lambda u: (u["path"].casefold(), u["path"]))
    loose = sorted((u for u in found if u["kind"] == "files"), key=lambda u: (u["path"].casefold(), u["path"]))
    return [{**unit, "title": title(unit)} for unit in (*folders, *loose)]


def local_path(cfg: dict, row: dict):
    """Папка на компьютере для строки (None, если папка Диска не выбрана)."""
    if not cfg.get("root"):
        return None
    return common.folder_path(cfg, row["path"])
