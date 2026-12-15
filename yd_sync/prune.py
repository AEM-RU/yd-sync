"""Убрать копии с компьютера — «хранить только в облаке».

Снятая галочка означает: файлы нужны не на компьютере, а в облаке. Копия убирается с
компьютера только тогда, когда в облаке есть та же версия (проверяется по размеру). Чего
в облаке нет или чья версия в облаке другая, остаётся на компьютере — в «Истории» будет
отчёт, что именно и почему осталось. Отмеченное галочкой не трогается никогда, а обычное
удаление файлов в отмеченных папках в облако переносит сам bisync — здесь этого нет.

Два пути:
  * снятие галочки в окне («Применить») — путь попадает в очередь с загрузкой свежих версий
    в облако (старые правила фильтра хранятся в записи очереди, чтобы залить именно то,
    что синхронизировалось, а исключённое из синхронизации не тащить);
  * автосбор движка — верхние записи на компьютере без галочки, у которых есть копия в
    облаке: убираются после подтверждения в окне и без заливки в облако.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import subprocess
import traceback
from pathlib import Path

from . import common, selection

QUEUE_FILE = common.CACHE_DIR / "prune.json"
QUEUE_LOCK = common.CACHE_DIR / "prune.lock"
CLOUD_TIMEOUT = 5400        # листинг большой папки в облаке может идти десятки минут
EXAMPLES = 5                # сколько имён оставшихся файлов называть в отчёте


# ---------------------------------------------------------------- очередь

@contextlib.contextmanager
def _locked():
    """Очередь правят и окно, и движок — по очереди, через блокировку файла."""
    QUEUE_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with QUEUE_LOCK.open("a+", encoding="utf-8") as f:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        except OSError:
            pass                                    # файловая система не умеет блокировок
        yield


def _read() -> list[dict]:
    try:
        data = json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict) and isinstance(entry.get("path"), str)]


def load() -> list[dict]:
    with _locked():
        return _read()


def add(entries: list[dict]) -> None:
    """Добавить пути в очередь: вложенные смять в верхний путь, повторные не плодить."""
    entries = [entry for entry in entries if entry and entry.get("path") is not None]
    if not entries:
        return
    with _locked():
        common.write_json(QUEUE_FILE, {"entries": _collapse([*_read(), *entries])})


def take(limit: int | None = None) -> list[dict]:
    """Забрать записи себе (не взятые остаются в файле); недоделанное вернётся через add."""
    with _locked():
        entries = _read()
        taken = entries if limit is None else entries[:max(0, limit)]
        if taken:
            common.write_json(QUEUE_FILE, {"entries": entries[len(taken):]})
        return taken


def _collapse(entries: list[dict]) -> list[dict]:
    """Оставить самые верхние пути: потомок убирается вместе с родителем. Если потомку нужна
    загрузка в облако, а родителю нет — родителю она нужна тоже."""
    kept: list[dict] = []
    for entry in sorted(entries, key=lambda e: selection.depth(str(e["path"]))):
        path = str(entry["path"])
        parent = next((k for k in kept if path == k["path"] or path.startswith(k["path"] + "/")), None)
        if parent is not None:
            parent["upload"] = bool(parent.get("upload") or entry.get("upload"))
            continue
        kept.append(dict(entry))
    return kept


def display(path: str) -> str:
    """Путь по-человечески — для статуса, диалогов и истории."""
    return "Весь Диск" if path == selection.WHOLE else path.replace("/", " › ")


# ---------------------------------------------------------------- кто за что отвечал

def owners(old_cfg: dict, unmarked: list[str]) -> dict[str, dict | None]:
    """Какая единица синхронизации отвечала за каждый снятый путь (None — не нашлось).

    Для папки — глубочайшая папка-единица, в которую путь входит (может, он сам);
    для отдельного файла — его files-единица.
    """
    units = selection.units(old_cfg)
    result: dict[str, dict | None] = {}
    for path in unmarked:
        chosen = None
        for unit in sorted((u for u in units if u["kind"] == "dir"),
                           key=lambda u: -selection.depth(u["path"])):
            if path == unit["path"] or path.startswith(unit["path"] + "/"):
                chosen = unit
                break
        if chosen is None:
            chosen = next((u for u in units if u["kind"] == "files" and path in u["files"]), None)
        result[path] = chosen
    return result


def entries_from_owners(owners_map: dict[str, dict | None]) -> list[dict]:
    """Записи очереди по снятым путям: со старыми правилами фильтра, чтобы загрузка в облако
    покрыла именно то, что синхронизировалось (исключённое из синхронизации не тащится)."""
    entries = []
    for path, unit in owners_map.items():
        entry: dict = {"path": path, "upload": True}
        if unit is not None:
            entry["base"] = unit["path"]
            entry["filter"] = selection.filter_text(unit, selection.extra_text(unit["path"]))
            entry["file"] = unit["kind"] == "files"
        entries.append(entry)
    return entries


def subtree_filter(text: str, base: str, path: str) -> str:
    """Правила фильтра единицы, пересчитанные с её папки (base) на поддерево path.

    Правила про другие поддеревья отбрасываются: копируется только убираемый путь.
    """
    if not text or base == path:
        return text
    rel = path[len(base) + 1:]
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line[0] not in "+-":
            continue
        rule = line[1:].strip()
        if not rule.startswith("/"):
            continue
        rule_rel = rule[1:]
        if rule_rel == rel:
            out.append(f"{line[0]} /**")           # правило про сам путь: внутри него всё
        elif rule_rel.startswith(rel + "/"):
            out.append(f"{line[0]} /{rule_rel[len(rel) + 1:]}")
    return "\n".join(out) + "\n" if out else ""


# ---------------------------------------------------------------- автосбор

def sweep_candidates(cfg: dict, cloud_names: set[str], skip: set[str] | None = None) -> list[str]:
    """Верхние записи на компьютере без галочки, у которых есть копия в облаке.

    skip — пути, которые уже пробовали убрать и оставили на компьютере (трогать больше нечего).
    """
    root = cfg.get("root")
    if not root:
        return []
    marked = selection.selector(cfg)
    skip = skip or set()
    try:
        with os.scandir(root) as it:
            names = [entry.name for entry in it
                     if not entry.name.startswith(".") and entry.name not in skip
                     and not marked(entry.name) and entry.name in cloud_names]
    except OSError:
        return []
    return sorted(names, key=str.casefold)


# ---------------------------------------------------------------- уборка

def process_queue(engine, st: dict) -> None:
    """Разобрать очередь: загрузить свежие версии (если просят) и убрать копии с компьютера.

    За один проход — не больше PRUNE_PER_PASS записей: листинг большой папки в облаке дорогой,
    а проход ещё должен успеть синхронизировать отмеченное. Запись, с которой не получилось
    (облако не ответило), вернётся в очередь — повтор при следующем проходе. Запись, где после
    разбора убирать нечего (в облаке нет копий или версии другие), помечается «застрявшей»:
    автосбор больше не будет ставить её в очередь сам. Репетиция ничего не расходует.
    """
    limit = max(1, int(getattr(engine, "PRUNE_PER_PASS", 3)))
    entries = take(limit)
    if not entries:
        return
    marked = selection.selector(engine.cfg)
    retry: list[dict] = []
    for entry in entries:
        if engine.stop_requested:
            retry.append(entry)
            continue
        path = str(entry["path"])
        if marked(path):
            engine.notes.append(f"{display(path)}: снова отмечена — копии на компьютере остаются")
            continue
        if engine.dry_run:
            engine.notes.append(f"{display(path)}: убрать с компьютера (репетиция)")
            retry.append(entry)
            continue
        engine.set_phase(st, f"prune:{display(path)}")
        try:
            done, deleted = _entry(engine, entry)
        except Exception as exc:  # noqa: BLE001 — сбой одной записи не должен ронять проход
            common.log(f"{display(path)}: СБОЙ уборки:\n" + traceback.format_exc())
            engine.notes.append(f"{display(path)}: не получилось убрать копии ({type(exc).__name__})")
            done, deleted = False, 0
        if done and entry.get("sweep") and deleted == 0:
            _mark_stuck(st, path)                    # убирать нечего — не повторять каждый проход
        if done:
            pass                                     # сделано — из очереди уходит
        else:
            retry.append(entry)                      # облако не ответило — попробуем снова
        engine.set_phase(st, None)
    add(retry)


def _mark_stuck(st: dict, path: str) -> None:
    """Запомнить путь автосбора, убирать который нечего: в состоянии и вне списка кандидатов."""
    sweep = st.get("sweep")
    if not isinstance(sweep, dict):
        return                                       # запись не из автосбора — просто очередь
    sweep["stuck"] = [*(sweep.get("stuck") or []), path]
    sweep["paths"] = [p for p in (sweep.get("paths") or []) if p != path]
    sweep["names"] = [n for n in (sweep.get("names") or []) if n != path]
    common.save_state(st)


def _entry(engine, entry: dict) -> tuple[bool, int]:
    """Одна запись очереди: (сделано ли, сколько файлов убрано)."""
    path = str(entry["path"])
    local = common.folder_path(engine.cfg, path)
    if not local.exists():
        engine.notes.append(f"{display(path)}: на компьютере уже нет — убирать нечего")
        return True, 0
    is_file = entry.get("file")
    if is_file is None:                              # вид не указан — видно по диску
        is_file = local.is_file()
    if entry.get("upload") and not _upload(engine, entry, local, is_file):
        return False, 0
    cloud = cloud_files(engine, path)
    if cloud is None:
        engine.notes.append(f"{display(path)}: облако не ответило — уберу копии в следующий раз")
        return False, 0
    deleted = _delete_local(engine, path, local, cloud, is_file)
    return True, deleted


def _upload(engine, entry: dict, local: Path, is_file: bool) -> bool:
    """Свежие версии уезжают в облако — по правилам той единицы, которой путь принадлежал."""
    path = str(entry["path"])
    dest = f"{engine.remote}:{engine.prefix}{path}"
    name = f"prune-{common.safe_name(path)}"
    rules = subtree_filter(entry.get("filter") or "", str(entry.get("base") or ""), path)
    filter_file = None
    if rules:
        filter_file = common.CACHE_DIR / f"{name}.filter"
        filter_file.write_text(rules, encoding="utf-8")
    args = ["copyto" if is_file else "copy", str(local), dest, "--modify-window", engine.modify_window]
    if filter_file is not None:
        args += ["--filter-from", str(filter_file)]   # у copy/copyto правила подаются через --filter-from
    code, stats, err = engine.rclone(args, name)
    if code != 0:
        first = (stats["errors"] or [err.strip() or "rclone не сработал"])[0][:160]
        engine.notes.append(f"{display(path)}: свежие версии не уехали в облако ({first}) — попробую ещё раз")
        common.log(f"СБОЙ Хранить только в облаке: {display(path)} — не получилось загрузить ({first})")
        return False
    if stats["copied"]:
        engine.notes.append(f"{display(path)}: загружено в облако {common.fmt_files(stats['copied'])}")
    common.log(f"Хранить только в облаке: {display(path)} — свежие версии в облаке "
               f"({common.fmt_files(stats['copied'])})")
    return True


def cloud_files(engine, path: str) -> dict[str, int] | None:
    """Файлы пути в облаке: относительный путь -> размер. None — облако не ответило.

    Пустой относительный путь — сам путь оказался файлом."""
    dest = f"{engine.remote}:{engine.prefix}{path}"
    try:
        out = subprocess.run(
            [engine.rclone_bin, *engine.net, "lsjson", dest, "--recursive", "--files-only",
             "--no-modtime", "--no-mimetype",
             # листинг большой папки — тысячи запросов к Яндеку: медленнее, но без отказа 429
             "--tpslimit", "6", "--tpslimit-burst", "6", "--retries", "5", "--low-level-retries", "10"],
            capture_output=True, text=True, errors="replace", timeout=CLOUD_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        common.log(f"{display(path)}: облако не ответило ({exc})")
        return None
    if out.returncode != 0:
        common.log(f"{display(path)}: облако не ответило ({(out.stderr or '').strip()[:160]})")
        return None
    found: dict[str, int] = {}
    for item in common.json_items(out.stdout):
        rel = str(item.get("Path") or "")
        found[rel] = int(item.get("Size") or 0)
    return found


def _delete_local(engine, path: str, local: Path, cloud: dict[str, int], is_file: bool) -> int:
    """Убрать локальные копии тех файлов, что есть в облаке в той же версии (размер совпадает).

    Отмеченные галочкой пути внутри не трогаются: «Весь Диск» мог быть снят, а отдельные
    папки в нём — остаться отмеченными. Возвращает, сколько файлов убрано."""
    marked = selection.selector(engine.cfg)
    deleted = kept = 0
    freed = 0
    examples: list[str] = []
    reasons: set[str] = set()
    folders: list[Path] = [local] if path else []    # сам корень Диска не убирается даже опустевшим

    def disk_rel(rel: str) -> str:
        return f"{path}/{rel}" if path else rel

    if is_file or local.is_file():
        size = cloud.get(local.name, cloud.get("", -1))
        mine = _size_of(local)
        if size >= 0 and size == mine:
            try:
                local.unlink()
                deleted, freed = 1, mine
            except OSError:
                kept, reasons = 1, {"не удаётся"}
        else:
            kept, reasons = 1, {"нет в облаке" if size < 0 else "версия в облаке другая"}
    else:
        for folder, dirnames, filenames in os.walk(local, followlinks=False):
            base = Path(folder)
            inside = base.relative_to(local)
            rel_base = "" if inside == Path(".") else inside.as_posix()
            for name in list(dirnames):
                rel = f"{rel_base}/{name}" if rel_base else name
                if marked(disk_rel(rel)):
                    dirnames.remove(name)        # отмеченное внутри снятого — не убирать
            folders.extend(base / name for name in dirnames)
            for name in filenames:
                rel = f"{rel_base}/{name}" if rel_base else name
                if marked(disk_rel(rel)):
                    continue
                full = base / name
                size = cloud.get(rel)
                mine = _size_of(full)
                if size is not None and size == mine:
                    try:
                        full.unlink()
                        deleted += 1
                        freed += mine
                    except OSError:
                        kept += 1
                        reasons.add("не удаётся")
                else:
                    kept += 1
                    reasons.add("нет в облаке" if size is None else "версия в облаке другая")
                    if len(examples) < EXAMPLES:
                        examples.append(rel)
        for folder in sorted(folders, key=lambda p: len(p.parts), reverse=True):
            try:
                folder.rmdir()                   # удаётся, только если папка опустела
            except OSError:
                pass                             # остались файлы — папка на месте

    title = display(path)
    if deleted:
        line = (f"Убрано с компьютера (хранится только в облаке): {title} — "
                f"{common.fmt_files(deleted)} ({common.fmt_bytes(freed)})")
        common.log(line)
        engine.notes.append(f"{title}: убрано с компьютера {common.fmt_files(deleted)}")
    if kept:
        parts = []
        if "нет в облаке" in reasons:
            parts.append("их нет в облаке")
        if "версия в облаке другая" in reasons:
            parts.append("версия в облаке другая")
        if "не удаётся" in reasons:
            parts.append("не получилось удалить")
        text = f"Остались на компьютере: {title} — {common.fmt_files(kept)}: {' или '.join(parts)}"
        if examples:
            text += ", например: " + ", ".join(examples)
        common.log(text)
    return deleted


def _size_of(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return -1
