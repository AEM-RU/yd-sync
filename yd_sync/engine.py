"""Движок: один проход синхронизации Яндекс.Диска.

Как это работает (простыми словами):
  * Каждая отмеченная в дереве папка (и каждая группа отдельных файлов) — единица работы.
    Единица синхронизируется в обе стороны (rclone bisync): правки с других устройств
    приходят сюда, правки отсюда уходят в облако, удаления передаются туда и обратно.
  * Первый запуск единицы — сверка: ничего не удаляется, при расхождении остаётся более
    новый файл. Одинаковые файлы, у которых просто разные даты (так бывает после других
    программ), rclone не перекачивает, а только выравнивает дату. Даты, отличающиеся
    меньше чем на MODIFY_WINDOW, считаются одинаковыми: такие файлы сверка не читает.
  * Если за проход в единице должно исчезнуть больше половины файлов, rclone останавливается,
    а окно просит подтвердить («Всё верно, продолжить»).
  * Снятые галочки («хранить только в облаке») и записи без галочки, у которых есть копия
    в облаке, убираются с компьютера (prune.py) — в облаке при этом ничего не удаляется.
Движок запускается systemd-таймером каждые 5 минут и сам решает, каким единицам пора.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import traceback
from pathlib import Path

from . import common, prune, selection

TICK_SEC = 300            # как часто systemd запускает движок (yd-sync.timer)
PROGRESS_SEC = 3          # как часто движок сообщает в окно, сколько файлов уже изменено
# Строки журнала rclone, означающие «с этим файлом разобрались» (репетиция — с «Skipped»)
CHANGED = (b'"msg":"Copied', b'"msg":"Updated modification time', b'"msg":"Deleted',
           b'"msg":"Skipped copy as --dry-run', b'"msg":"Skipped update modification time',
           b'"msg":"Skipped delete as --dry-run')
# Допуск по дате файла — на сверке и на каждом проходе. Без него rclone при сверке читает
# целиком каждый файл, чья дата в облаке отличается на доли секунды или секунды (так бывает
# после других программ и на дисках с разной точностью времени), а на следующем проходе
# может отказаться работать из-за такого расхождения. 2 секунды — точность времени на самых
# грубых дисках (FAT); правка даёт дату, как правило, новее чем на 2 секунды, поэтому
# переносится как обычно.
MODIFY_WINDOW = "2s"
NET = ["--contimeout", "20s", "--timeout", "60s", "--retries", "2", "--low-level-retries", "2",
       "--log-level", "ERROR"]

RCLONE_OPTS = [
    "--contimeout", "30s", "--timeout", "300s",
    "--retries", "3", "--low-level-retries", "10",
    "--transfers", "4", "--checkers", "8",
    "--stats", "0", "--log-level", "INFO", "--use-json-log",
]


def safe_name(name: str) -> str:
    return common.safe_name(name)


def read_stats(path: Path, dry_run: bool) -> dict:
    """Разобрать журнал rclone: сколько перенесено, удалено, у скольких выровнена дата, какие ошибки."""
    res = {"copied": 0, "bytes": 0, "deleted": 0, "aligned": 0, "errors": [], "must_resync": False}
    try:
        f = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return res
    with f:
        for line in f:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            msg = entry.get("msg", "")
            level = entry.get("level")
            if level == "error":
                if "resync" in msg and "without --resync" not in msg:
                    res["must_resync"] = True
                text = msg.strip()
                if text and text not in res["errors"] and len(res["errors"]) < 6:
                    res["errors"].append(text)
            elif level == "info":
                if msg.startswith("Copied"):
                    res["copied"] += 1
                    res["bytes"] += int(entry.get("size") or 0)
                elif msg.startswith("Updated modification time"):
                    res["aligned"] += 1          # файл тот же — поправлена только дата
                elif msg.startswith("Deleted"):
                    res["deleted"] += 1
            elif level == "notice" and dry_run:
                if msg.startswith("Skipped copy as --dry-run"):
                    res["copied"] += 1
                elif msg.startswith("Skipped update modification time"):
                    res["aligned"] += 1
                elif msg.startswith("Skipped delete as --dry-run"):
                    res["deleted"] += 1
    return res


# Папку, опустевшую с одной стороны после сверки, rclone синхронизировать отказывается (и --force не помогает):
# он умеет только вернуть файлы на пустую сторону, а удалить их на непустой — нет.
RETICK = "снимите галочку у папки в окне программы и поставьте снова"
EMPTIED_LOCAL = ("папка на компьютере опустела, а в облаке в ней ещё есть файлы — на всякий случай ничего не удаляю. "
                 f"Вернуть файлы из облака: {RETICK}. Удалить и в облаке: снимите галочку и удалите папку "
                 "в облаке вручную")
EMPTIED_CLOUD = ("папка в облаке опустела, а на компьютере в ней ещё есть файлы — на всякий случай ничего не удаляю. "
                 f"Вернуть файлы в облако: {RETICK}. Удалить и на компьютере: удалите папку на компьютере вручную")


def count_changed(path: Path, offset: int) -> tuple[int, int]:
    """Новые строки журнала rclone с места offset: (новое место, сколько среди них изменённых файлов).
    Последнюю строку, возможно недописанную, не читаем — она попадёт в следующий раз."""
    try:
        with path.open("rb") as f:
            f.seek(offset)
            data = f.read()
    except OSError:
        return offset, 0
    cut = data.rfind(b"\n") + 1
    lines = data[:cut].split(b"\n")
    return offset + cut, sum(1 for line in lines if line and any(mark in line for mark in CHANGED))


def friendly_error(errors: list[str], fallback: str = "") -> str:
    """Перевести ошибку rclone на человеческий язык (или показать как есть, коротко)."""
    text = " ".join(errors).strip() or (fallback or "").strip()
    if not text:
        return "Яндекс.Диск не отвечает — попробую ещё раз"
    low = text.lower()
    if any(k in low for k in ("oauth2", "invalid_grant", "unauthorized", "expired token",
                              "invalid token")) or re.search(r"\b(401|403)\b", text):
        return "Яндекс.Диск не принимает подключение: нужно заново войти в аккаунт"
    if any(k in low for k in ("429", "too many requests")):
        return "Яндекс ограничил число запросов — пробую ещё раз позже"
    if any(k in low for k in ("no such host", "dial tcp", "connection refused", "i/o timeout",
                              "network is unreachable", "tls handshake", "unexpected eof",
                              "context deadline", "timeout awaiting")):
        return "Нет связи с Яндекс.Диском — попробую ещё раз"
    first = errors[0] if errors else fallback
    return "Не получилось: " + first.strip()[:200]


class Engine:
    def __init__(self, cfg: dict, *, dry_run=False, force=False, resync: bool | set[str] = False,
                 only=(), skip_net_check=False):
        self.cfg = cfg
        self.dry_run = dry_run
        self.force = force
        self.resync = bool(resync)
        self.resync_keys = set(resync) if isinstance(resync, (set, frozenset)) else None   # только эти строки
        self.only = set(only)
        self.skip_net_check = skip_net_check
        self.rclone_bin = cfg.get("rclone") or "rclone"
        self.remote = cfg["remote"]
        self.net = NET                              # быстрые опции rclone — доступны и помощникам
        self.modify_window = MODIFY_WINDOW          # и допуск по дате файла — тоже
        # Префикс пути в облаке. В настоящей работе пуст (папки лежат в корне Диска);
        # заполнен только в испытаниях на песочнице, чтобы тесты не задевали настоящий Диск.
        prefix = str(cfg.get("remote_prefix") or "").strip("/")
        self.prefix = f"{prefix}/" if prefix else ""
        self.child: subprocess.Popen | None = None
        self.stop_signals = 0
        self.stop_requested = False
        self.problems: list[str] = []      # «Папка: что не так»
        self.notes: list[str] = []         # «Папка: что сделано»

    # ------------------------------------------------------------ служебное

    def plan(self) -> list[dict]:
        """Что делаем в этот проход: строки окна, которым пора (см. selection.rows)."""
        plan = []
        for row in selection.rows(self.cfg):
            if self.only and row["key"] not in self.only:
                continue
            plan.append(row)
        if self.resync_keys is not None:                # из окна пришёл список строк — сверяем только их
            plan = [row for row in plan if row["key"] in self.resync_keys]
        return plan

    def is_due(self, rec: dict, interval_min: int) -> bool:
        if self.force or self.dry_run or self.resync:
            return True
        last = common.ts_of(rec.get("last_ok"))
        # Половину такта таймера прощаем, иначе «каждые 15 мин» из-за сдвига таймера
        # превращалось бы в «каждые 20 мин».
        return last is None or common.now_ts() - last >= interval_min * 60 - TICK_SEC / 2

    def set_phase(self, st: dict, phase: str | None) -> None:
        if st.get("phase") != phase:
            st["phase_since"] = common.iso(common.now_ts())     # с какого времени идёт эта работа
            st.pop("progress", None)
        st["phase"] = phase
        common.save_state(st)

    def request_stop(self) -> None:
        self.stop_signals += 1
        self.stop_requested = True
        child = self.child
        if child is not None and child.poll() is None:
            # Первый сигнал rclone завершает работу аккуратно (для bisync это важно),
            # второй — обрывает сразу.
            child.send_signal(signal.SIGINT if self.stop_signals == 1 else signal.SIGKILL)
            common.log("Движок остановлен: жду, пока rclone завершит работу")

    def rclone(self, args: list[str], log_name: str, on_progress=None) -> tuple[int, dict, str]:
        """Запустить rclone; итог — из его журнала. on_progress(число) — если работу нужно показывать
        в окне прямо во время неё: сколько файлов rclone уже изменил."""
        rlog = common.CACHE_DIR / f"rclone-{log_name}.log"
        rlog.parent.mkdir(parents=True, exist_ok=True)
        cmd = [self.rclone_bin, *args, *RCLONE_OPTS, "--log-file", str(rlog)]
        if self.dry_run:
            cmd.append("--dry-run")
        empty = {"copied": 0, "bytes": 0, "deleted": 0, "aligned": 0, "errors": [], "must_resync": False}
        try:
            rlog.unlink(missing_ok=True)
            self.child = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.PIPE, text=True, errors="replace")
        except OSError as exc:
            self.child = None
            return 127, empty, f"Не удалось запустить rclone: {exc}"
        if on_progress is None:
            try:
                _, err = self.child.communicate()
                code = self.child.returncode
            finally:
                self.child = None
            return code, read_stats(rlog, self.dry_run), (err or "").strip()

        # Долгая работа: пока rclone пишет журнал, через равные промежутки сообщаем, сколько файлов
        # он уже изменил. Канал ошибок читает помощник — иначе rclone может остановиться, если тот заполнится.
        drained: list[str] = []
        child = self.child
        reader = threading.Thread(target=lambda: drained.append(child.stderr.read()), daemon=True)
        reader.start()
        offset = changed = 0
        while True:
            try:
                child.wait(timeout=PROGRESS_SEC)
                break
            except subprocess.TimeoutExpired:
                offset, fresh = count_changed(rlog, offset)
                changed += fresh
                on_progress(changed)
        offset, fresh = count_changed(rlog, offset)      # последнее, что rclone успел сделать перед выходом
        changed += fresh
        on_progress(changed)
        reader.join(timeout=30)
        code = child.returncode
        self.child = None
        return code, read_stats(rlog, self.dry_run), "".join(drained).strip()

    def _result(self, rec: dict, name: str, started: float, ok: bool, message: str,
                sent: int = 0, size: int = 0, note: bool | None = None) -> None:
        """Запомнить итог для строки. note — попадает ли строка в общий отчёт прохода."""
        line = f"{name}: {message}"
        if self.dry_run:
            self.notes.append(line)
            return
        stamp = common.iso(int(started))
        took = common.now_ts() - started
        if took >= 60:                   # долгую работу помечаем временем: когда шла и сколько длилась
            line += (f" (с {common.clock(stamp)} по {common.clock(common.iso(common.now_ts()))}, "
                     f"{common.fmt_duration(took)})")
        rec.update(ok=ok, message=message, last_attempt=stamp, sent=sent, bytes=size)
        rec.pop("stopped", None)
        if ok:
            rec["last_ok"] = stamp
            rec["stamp"] = stamp
            if note is None:
                note = bool(sent)
            if note:
                self.notes.append(line)
        else:
            self.problems.append(line)
        common.log(("ОК   " if ok else "СБОЙ ") + line)

    # ------------------------------------------------------------ шаги прохода

    def check_remote(self) -> set[str] | None:
        """Верхний уровень облака: имена записей. None — Яндекс.Диск не ответил."""
        try:
            r = subprocess.run(
                [self.rclone_bin, *NET, "lsjson", f"{self.remote}:{self.prefix}", "--max-depth", "1",
                 "--no-modtime", "--no-mimetype", "--contimeout", "15s", "--timeout", "25s",
                 "--retries", "1", "--log-level", "ERROR"],
                capture_output=True, text=True, errors="replace", timeout=120)
        except (OSError, subprocess.SubprocessError) as exc:
            self.problems.append(f"Не получилось обратиться к Яндекс.Диску: {exc}")
            return None
        if r.returncode != 0:
            self.problems.append(friendly_error([r.stderr], "Нет связи с Яндекс.Диском"))
            return None
        return {str(item.get("Name") or "") for item in common.json_items(r.stdout) if item.get("Name")}

    @staticmethod
    def _empty_local(folder: Path) -> bool:
        try:
            with os.scandir(folder) as it:
                return next(it, None) is None
        except OSError:
            return False

    def _cloud_empty(self, dest: str) -> bool | None:
        """Пуста ли папка в облаке (None — узнать не удалось)."""
        try:
            out = subprocess.run(
                [self.rclone_bin, *NET, "lsjson", dest, "--max-depth", "1", "--no-modtime", "--no-mimetype"],
                capture_output=True, text=True, errors="replace", timeout=120, check=False).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        return len(out.strip()) <= 2                 # пустой массив «[]» или пустой вывод

    # ------------------------------------------------------------ убрать с компьютера

    PRUNE_PER_PASS = 3       # сколько записей очереди уборки разбирать за один проход

    def handle_prune(self, st: dict, cloud_top: set[str] | None) -> None:
        """«Хранить только в облаке» (prune.py): автосбор записей без галочки и очередь снятых."""
        if not self.cfg.get("root"):
            return
        self.sweep(st, cloud_top)            # сначала сбор: подтверждение встаёт в очередь
        prune.process_queue(self, st)

    def sweep(self, st: dict, cloud_top: set[str] | None) -> None:
        """Записи на компьютере без галочки, у которых есть копия в облаке, — убрать с компьютера.

        Чего в облаке нет, сбор не трогает: иначе пропала бы единственная копия. Отмеченное
        галочкой не трогается никогда. После подтверждения из окна (файл-команда) уборка идёт
        до конца: все кандидаты встают в очередь и разбираются по PRUNE_PER_PASS за проход,
        пока кандидаты не кончатся, — тогда пометка снимается и кнопка исчезает из окна до
        появления новой разницы. Записи, где убирать нечего (копий в облаке нет или версии
        другие), помечаются «застрявшими» и сами больше не повторяются. Свежее в облако при
        этом не заливается: безгалочные папки могли быть не отмечены нарочно.
        """
        if cloud_top is None:
            return
        st_sweep = st.get("sweep") if isinstance(st.get("sweep"), dict) else {}
        candidates = prune.sweep_candidates(self.cfg, cloud_top, skip=set(st_sweep.get("stuck") or []))
        fresh = common.take_flag(common.SWEEP_OK_FLAG)
        armed = bool(st_sweep.get("ok")) or fresh
        if self.dry_run:
            if candidates:
                self.notes.append("убрать с компьютера (хранить только в облаке): "
                                  + ", ".join(candidates) + " — ждёт подтверждения в окне")
            return
        if not candidates:
            if st_sweep or "sweep_ok" in st:   # разница устранена — пометка снята, кнопка исчезнет
                st.pop("sweep", None)
                st.pop("sweep_ok", None)
                common.save_state(st)
            return
        if armed:
            prune.add([{"path": name, "sweep": True} for name in candidates])
            st["sweep"] = {"paths": candidates, "names": candidates, "ok": True,
                           "stuck": list(st_sweep.get("stuck") or [])}
            common.save_state(st)
            if fresh:                          # само подтверждение — одна запись в историю
                tail = f" (и ещё {len(candidates) - 5})" if len(candidates) > 5 else ""
                self.notes.append("убираю с компьютера: " + ", ".join(candidates[:5]) + tail)
                common.log("Убираю с компьютера (галочки нет, копия есть в облаке): "
                           + ", ".join(candidates))
        elif (st_sweep.get("paths") or []) != candidates:
            st["sweep"] = {"paths": candidates, "names": candidates}
            common.save_state(st)
            common.log("Нашёл на компьютере без галочки: " + ", ".join(candidates)
                       + " — после подтверждения в окне уберу их с компьютера (в облаке останется)")

    def sync_row(self, st: dict, row: dict) -> None:
        """Единица работы — папка или отдельные файлы — в обе стороны (rclone bisync)."""
        key = row["key"]
        rec = st["folders"].setdefault(key, {})
        started = common.now_ts()
        self.set_phase(st, f"two-way:{key}")
        folder = selection.local_path(self.cfg, row)

        resync = self.resync or "stamp" not in rec
        if rec.get("needs_resync") and not resync:
            text = "нужно пересинхронизировать — нажмите кнопку в окне"
            if self.dry_run:
                self.notes.append(f"{key}: {text}")
            else:
                rec.update(ok=False, message=text)
                self.problems.append(f"{key}: {text}")
            return

        if not folder.is_dir() and self.dry_run:
            self._result(rec, key, started, True,
                         "на компьютере этой папки ещё нет — она появится при первом настоящем запуске")
            return
        folder.mkdir(parents=True, exist_ok=True)    # папка может быть пока только в облаке
        dest = f"{self.remote}:{self.prefix}{row['path']}"
        if self._empty_local(folder):
            # rclone не синхронизирует совсем пустую папку — разберёмся сами, без него.
            cloud_empty = self._cloud_empty(dest)
            if cloud_empty is False and not resync:
                self._result(rec, key, started, False, EMPTIED_LOCAL)
                return
            if cloud_empty is not False:
                # Пусто с обеих сторон (или облако не отвечает): ждём первого файла.
                self._result(rec, key, started, True, "папка пуста — нечего синхронизировать")
                rec.pop("stamp", None)               # когда появится файл — начнём со сверки
                return
        # От массового удаления защищает сам rclone: если за проход должно исчезнуть больше
        # половины файлов, он останавливается — пока в окне не подтвердят (см. ниже).

        rules = selection.filter_text(row, selection.extra_text(row["path"]))
        filter_file = None
        if rules:
            filter_file = common.CACHE_DIR / f"filter-{safe_name(key)}.txt"
            filter_file.parent.mkdir(parents=True, exist_ok=True)
            filter_file.write_text(rules, encoding="utf-8")

        if resync and not self.dry_run:
            # bisync требует, чтобы папки существовали с обеих сторон.
            made = subprocess.run([self.rclone_bin, "mkdir", dest, "--contimeout", "30s", "--timeout", "60s"],
                                  capture_output=True, text=True, errors="replace", check=False)
            if made.returncode != 0:
                self._result(rec, key, started, False,
                             f"в облаке нет папки «{key}», и создать её не получилось "
                             f"({(made.stderr or '').strip()[:120]})")
                return

        args = ["bisync", str(folder), dest,
                "--resilient", "--recover", "--max-lock", "2m",
                "--conflict-resolve", "newer", "--create-empty-src-dirs",
                "--modify-window", MODIFY_WINDOW]
        if filter_file:
            args += ["--filters-file", str(filter_file)]
        if resync:
            # При сверке ничего не удаляется: совпадающие файлы остаются,
            # при расхождении побеждает более новый.
            args += ["--resync", "--resync-mode", "newer"]
        if rec.get("confirm_loss"):
            args.append("--force")              # пользователь подтвердил в окне: массовое удаление верное
        def report(changed: int, state=st) -> None:
            state["progress"] = {"changed": changed}
            common.save_state(state)

        code, stats, err = self.rclone(args, f"two-way-{safe_name(key)}",
                                       on_progress=None if self.dry_run else report)

        if self.stop_requested:
            rec.update(ok=False, message="Остановлено — продолжится в следующий раз", stopped=True)
            return
        active = bool(stats["copied"] or stats["deleted"])
        if code == 0:
            count = common.fmt_files
            parts = []
            if stats["copied"]:
                size = f" ({common.fmt_bytes(stats['bytes'])})" if stats["bytes"] else ""
                parts.append(f"перенесено {count(stats['copied'])}{size}" if not self.dry_run
                             else f"перенести {count(stats['copied'])}{size}")
            if stats["deleted"]:
                parts.append(f"удалено {count(stats['deleted'])}" if not self.dry_run
                             else f"удалить {count(stats['deleted'])}")
            if stats["aligned"]:
                aligned = common.fmt_files_of(stats["aligned"])
                parts.append(f"даты выровнены у {aligned}" if not self.dry_run else f"выровнять даты у {aligned}")
            if self.dry_run:
                message = ", ".join(parts) if parts else "изменений нет"
            else:
                message = "синхронизирован" + (f": {', '.join(parts)}" if parts else ", изменений нет")
                rec["needs_resync"] = False
                rec.pop("confirm_loss", None)
                rec.pop("needs_confirm", None)
            self._result(rec, key, started, True, message, stats["copied"], stats["bytes"], note=active)
        elif self.dry_run and any("not found" in e.lower() for e in stats["errors"]):
            self._result(rec, key, started, True,
                         "в облаке этой папки ещё нет — она появится при первом настоящем запуске")
        else:
            too_many = any("too many deletes" in e for e in stats["errors"])
            emptied = next((e for e in stats["errors"] if "empty" in e.lower() and "listing" in e.lower()), "")
            if stats["must_resync"] and not self.dry_run and not too_many:
                rec["needs_resync"] = True      # осторожная остановка — не сбой: ждём подтверждения, а не пересинхронизации
            message = friendly_error(stats["errors"], err)
            rec.pop("confirm_loss", None)
            if emptied:
                message = EMPTIED_CLOUD if "path2" in emptied.lower() else EMPTIED_LOCAL
            elif too_many:
                rec["needs_confirm"] = True
                message = ("файлов стало намного меньше — на всякий случай ничего не удаляю. "
                           "Если это правильно, нажмите «Всё верно, продолжить» в окне")
            self._result(rec, key, started, False, message)

    def run(self) -> int:
        st = common.load_state()
        folders = st.setdefault("folders", {})
        started = common.now_ts()
        result = {"started": common.iso(started), "ok": True, "message": "", "dry_run": self.dry_run}
        st.update(running=True, started=result["started"], phase="check")
        common.save_state(st)
        crashed = False
        top: set[str] | None = None                     # верхний уровень облака (для автосбора)
        try:
            if not self.cfg.get("root"):
                self.problems.append("Программа ещё не настроена: откройте окно и пройдите мастер")
            elif not common.disk_connected(self.cfg):
                self.problems.append("Папка Яндекс.Диска на компьютере не подключена")
            elif not self.force and common.root_emptied(self.cfg, st):
                # Уже была сверка, а папка Диска совсем пуста — похоже, отключился диск.
                self.problems.append("Папка Диска на компьютере пуста — возможно, отключился диск. "
                                     "Ничего не делаю (если она и правда пуста, запустите в терминале "
                                     "yd-sync run --force)")
            elif self.skip_net_check or (top := self.check_remote()) is not None:
                self.handle_prune(st, top)
                for row in self.plan():
                    if self.stop_requested:
                        break
                    key = row["key"]
                    rec = folders.setdefault(key, {})
                    interval = common.folder_settings(self.cfg, key)["interval_min"]
                    if not self.is_due(rec, interval):
                        continue
                    self.sync_row(st, row)
                    self.set_phase(st, None)
        except Exception as exc:  # непредвиденное: записать, но не потерять состояние
            crashed = True
            common.log("СБОЙ движка:\n" + traceback.format_exc())
            self.problems.append(f"внутренняя ошибка: {type(exc).__name__}: {exc}")
            print(f"Внутренняя ошибка (подробности в журнале): {type(exc).__name__}: {exc}", file=sys.stderr)
        finally:
            result["finished"] = common.iso(common.now_ts())
            brief = ""
            if self.dry_run:
                lines = [*self.problems, *self.notes]
                result["message"] = "Репетиция: " + ("; ".join(lines) if lines else "изменений нет")
            elif self.stop_requested:
                result.update(ok=False, stopped=True,
                              message="Остановлено. Несделанное будет сделано в следующий раз")
            elif self.problems:
                more = len(self.problems) - 2
                result.update(ok=False,
                              message="Ошибка: " + "; ".join(self.problems[:2]) + (f" (и ещё {more})" if more > 0 else ""))
            elif self.notes:
                more = len(self.notes) - 3
                result["message"] = ("Готово: " + "; ".join(self.notes[:3])
                                     + (f" и ещё {more}" if more > 0 else ""))
                brief = self.notes[0].split(": ", 1)[-1]
            else:
                result["message"] = "Изменений нет"
                brief = "изменений нет"
            result["brief"] = brief
            st.update(running=False, phase=None, last_run=result)
            common.save_state(st)
            took = common.fmt_duration(common.now_ts() - started)
            common.log(f"Проход завершён за {took}: {result['message']}")
            print(f"[{took}] {result['message']}")
            for line in self.notes:
                print("   ", line)
        return 1 if crashed else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="yd-sync run", description="Один проход синхронизации.")
    parser.add_argument("--dry-run", action="store_true",
                        help="репетиция: ничего не менять, только показать")
    parser.add_argument("--force", action="store_true",
                        help="не ждать интервала: синхронизировать все включённые строки")
    parser.add_argument("--only", action="append", default=[], metavar="ПАПКА",
                        help="только эту строку (можно указать несколько раз)")
    parser.add_argument("--resync", action="store_true",
                        help="заново сверить с облаком все включённые строки")
    parser.add_argument("--skip-net-check", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    keys = None if args.resync else common.take_keys(common.RESYNC_FLAG)
    common.ensure_dirs()
    lock = open(common.ENGINE_LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("Синхронизация уже идёт — новый запуск пропущен.")
        return 0

    cfg = common.load_config()
    engine = Engine(cfg, dry_run=args.dry_run,
                    force=args.force or common.take_flag(common.RUN_NOW_FLAG),
                    resync=keys if keys else (args.resync or keys is not None),
                    only=args.only, skip_net_check=args.skip_net_check)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda signum, frame: engine.request_stop())
    return engine.run()
