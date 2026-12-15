"""Общие части: где что лежит, настройки, состояние, журнал, мелкие утилиты."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
import traceback
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

APP = "yd-sync"                    # внутреннее имя: папки настроек, службы systemd
NAME = "RC4YD"                     # имя программы в трее
TITLE = "RClone4Yandex.Disk"       # имя программы в заголовке окна

HOME = Path.home()
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or HOME / ".config") / APP
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME") or HOME / ".local/state") / APP
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME") or HOME / ".cache") / APP
CONFIG_FILE = CONFIG_DIR / "config.json"
STATE_FILE = STATE_DIR / "state.json"
SIZES_FILE = CACHE_DIR / "sizes.json"
# Дополнительные исключения rclone: файл пишут вручную, пути — от корня Диска (см. selection.extra_text).
EXTRA_FILTER = CONFIG_DIR / "exclude.txt"
# Файл исключений ранних версий — при обновлении настроек переносится в exclude.txt.
LEGACY_FILTER = CONFIG_DIR / "obsidian.filter"
LOG_FILE = HOME / "yd-sync.log"
ENGINE_LOCK = CACHE_DIR / "engine.lock"
RUN_NOW_FLAG = CACHE_DIR / "run-now"
RESYNC_FLAG = CACHE_DIR / "resync"
SWEEP_OK_FLAG = CACHE_DIR / "sweep-ok"     # подтверждение уборки с компьютера (см. prune.py)

SERVICE = "yd-sync.service"
TIMER = "yd-sync.timer"
GUI_SERVICE = "yd-sync-gui.service"

ROOT_FILES = "(файлы в корне диска)"   # так называлась строка «файлы в корне» в настройках ранних версий
ROOT_UNIT = "/*"                        # ключ единицы «отдельные файлы в корне Диска» (см. selection.py)
LOG_MAX_BYTES = 5_000_000      # предохранитель: журнал хранится по времени, а не по размеру
LOG_KEEP_DAYS = 7              # сколько дней хранятся события журнала
LOG_PRUNE_SEC = 3600           # как часто журнал чистится от устаревших событий
_LOG_LINE = re.compile(r"^\[(\d{2})\.(\d{2})\.(\d{4}) (\d{2}):(\d{2}):(\d{2})\] ?(.*)$")
_pruned_at = 0.0
REMOTE = "rc4yd"          # подключение к Диску, которое программа создаёт в настройке rclone


def default_config() -> dict:
    return {
        "version": 3,
        "root": "",                    # папка Диска на компьютере — её выбирают в мастере
        "remote": REMOTE,
        "rclone": "rclone",
        "default_interval": 15,
        "intervals": [5, 15, 30, 60, 360, 1440, 10080],   # минуты: 5/15/30 мин, 1 ч, 6 ч, 24 ч, 7 дней
        "tree": {},                    # что отмечено галочками в дереве главного окна (см. selection.py)
        "folders": {},                 # период по строкам синхронизации (вкл/выкл — это галочка)
        "gui": {"close_to_tray": True, "start_minimized": True, "autostart": True,
                "seen": False, "tray_hint_shown": False},
    }


# ---------------------------------------------------------------- файлы и JSON

def _merge(base: dict, extra: dict) -> dict:
    out = dict(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def write_json(path: Path, data: dict) -> None:
    """Записать JSON так, чтобы при сбое не остался наполовину пустой файл."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load_config() -> dict:
    saved = read_json(CONFIG_FILE)
    if saved and saved.get("version", 1) < 3:
        try:
            saved = _upgrade(saved)      # настройки ранних версий — один раз, при первом запуске
            _forget_stamps()
            write_json(CONFIG_FILE, saved)
        except Exception:  # noqa: BLE001 — обновление не должно мешать программе работать
            log("Не получилось обновить настройки:\n" + traceback.format_exc())
    cfg = _merge(default_config(), saved)
    # Периоды — фиксированный набор программы: новые значения появляются и в старых настройках.
    cfg["intervals"] = sorted({*default_config()["intervals"], *(cfg.get("intervals") or [])})
    return cfg


def _upgrade(old: dict) -> dict:
    """Настройки ранних версий → текущие: всё синхронизируется в обе стороны, выбор — в дереве.

    В ранних версиях строками окна были все папки в корне Диска (большинство только отправляли
    изменения) и одна общая строка «файлы в корне». Включённое тогда переносится в дерево
    поимённо, периоды сохраняются, выключенные папки остаются несинхронизируемыми.
    Файл исключений переезжает в exclude.txt (пути в нём — от корня Диска).
    """
    cfg = dict(old)
    tree: dict = {}
    settings = dict(cfg.get("folders") or {})
    if cfg.get("root"):
        names = set(list_folders(cfg)) | set(cfg.get("two_way") or [])
        tree.update({name: True for name in sorted(names) if _was_enabled(cfg, name)})
        if _was_enabled(cfg, ROOT_FILES):
            try:
                with os.scandir(cfg["root"]) as it:
                    tree.update({entry.name: "on" for entry in it
                                 if entry.is_file(follow_symlinks=False) and not entry.name.startswith(".")})
            except OSError:
                pass
    files_settings = settings.pop(ROOT_FILES, None)
    if files_settings and any(isinstance(mark, str) for mark in tree.values()):
        settings[ROOT_UNIT] = files_settings
    cfg.update(tree=tree, folders=settings, version=3)
    for key in ("top_level", "two_way", "initial_stamp"):
        cfg.pop(key, None)
    _move_legacy_filter([name for name in old.get("two_way") or [] if name])
    log("Настройки обновлены до версии 3: отмеченное раньше перенесено в дерево, всё — в обе стороны")
    return cfg


def _move_legacy_filter(owners: list[str]) -> None:
    """Исключения ранних версий (obsidian.filter, пути от папки) — в exclude.txt (пути от корня Диска)."""
    if not owners or not LEGACY_FILTER.exists():
        return
    try:
        lines = LEGACY_FILTER.read_text(encoding="utf-8").splitlines()
        text = EXTRA_FILTER.read_text(encoding="utf-8") if EXTRA_FILTER.exists() else ""
    except OSError:
        return
    rules = []
    for line in lines:
        line = line.strip()
        rule_path = line[1:].lstrip() if line[:1] in "+-" else ""
        if rule_path.startswith("/"):
            rules += [f"{line[0]} /{owner}{rule_path}" for owner in owners]
    fresh = [rule for rule in rules if rule not in text.splitlines()]
    try:
        if fresh:
            if text and not text.endswith("\n"):
                text += "\n"
            if not text:
                text = ("# Дополнительные исключения rclone: знак (+ или -), пробел, путь от корня Диска.\n"
                        "# Можно со знаками * и ?. Пример: - /Obsidian/.obsidian/workspace*\n")
            EXTRA_FILTER.write_text(text + "\n".join(fresh) + "\n", encoding="utf-8")
            log(f"Исключения из {LEGACY_FILTER.name} перенесены в {EXTRA_FILTER.name}")
        LEGACY_FILTER.unlink()
    except OSError:
        return


def _forget_stamps() -> None:
    """Прежние итоги относились к другой схеме — все строки сверяются с облаком заново."""
    st = read_json(STATE_FILE)
    folders = st.get("folders")
    if not isinstance(folders, dict):
        return
    st["folders"] = {ROOT_UNIT if key == ROOT_FILES else key: {} for key in folders}
    st.pop("last_run", None)
    write_json(STATE_FILE, st)


def save_config(cfg: dict) -> None:
    write_json(CONFIG_FILE, cfg)


def load_state() -> dict:
    return read_json(STATE_FILE)


def save_state(st: dict) -> None:
    write_json(STATE_FILE, st)


def ensure_dirs() -> None:
    for d in (CONFIG_DIR, STATE_DIR, CACHE_DIR):
        d.mkdir(parents=True, exist_ok=True)


def take_flag(path: Path) -> bool:
    """Вернуть True, если файл-команда существовал, и убрать его."""
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    except OSError:
        return False
    return True


def take_keys(path: Path) -> set[str] | None:
    """Файл-команда со списком имён (JSON): вернуть имена и убрать файл. None — команды не было.
    Пустой или непонятный файл значит «все»: вернётся пустое множество."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        path.unlink()
    except OSError:
        pass
    try:
        data = json.loads(text)
    except ValueError:
        return set()
    return {str(name) for name in data if name} if isinstance(data, list) else set()


# ---------------------------------------------------------------- время и текст

def now_ts() -> float:
    return time.time()


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def ts_of(value) -> float | None:
    """Строка времени из настроек или состояния -> секунды (или None)."""
    if value in (None, ""):
        return None
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (ValueError, TypeError):
        return None


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(int(n)) % 100
    tail = n % 10
    if 10 < n < 20:
        return many
    if 1 < tail < 5:
        return few
    if tail == 1:
        return one
    return many


def fmt_files(n) -> str:
    n = int(n or 0)
    return f"{n} {plural(n, 'файл', 'файла', 'файлов')}"


def fmt_files_of(n) -> str:
    """То же в родительном падеже — после «у»: у 1 файла, у 2 файлов, у 21 файла."""
    n = int(n or 0)
    return f"{n} {'файла' if n % 10 == 1 and n % 100 != 11 else 'файлов'}"


def fmt_bytes(n) -> str:
    if n is None:
        return "—"
    value = float(n)
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if value < 1024 or unit == "ТБ":
            if unit == "Б":
                return f"{int(value)} {unit}"
            digits = 0 if value >= 100 else 1
            return f"{value:.{digits}f}".replace(".", ",") + f" {unit}"
        value /= 1024
    return f"{value:.0f} ТБ"


def fmt_time(value) -> str:
    ts = ts_of(value)
    if ts is None:
        return "—"
    dt = datetime.fromtimestamp(ts)
    now = datetime.now()
    if dt.date() == now.date():
        return f"сегодня в {dt:%H:%M}"
    if dt.date() == (now - timedelta(days=1)).date():
        return f"вчера в {dt:%H:%M}"
    if dt.year == now.year:
        return f"{dt:%d.%m} в {dt:%H:%M}"
    return f"{dt:%d.%m.%Y}"


def clock(value) -> str:
    """Только время «ЧЧ:ММ» из строки настроек или состояния (пусто, если даты нет)."""
    ts = ts_of(value)
    return datetime.fromtimestamp(ts).strftime("%H:%M") if ts is not None else ""


def period_label(minutes: int) -> str:
    """Период по-человечески: «каждые 15 мин», «каждые 6 часов», «каждые 24 часа», «каждые 7 дней»."""
    if minutes < 60:
        return f"каждые {minutes} мин"
    if minutes <= 1440:
        hours = minutes // 60
        return "каждый час" if hours == 1 else f"каждые {hours} {plural(hours, 'час', 'часа', 'часов')}"
    days = minutes // 1440
    return "каждый день" if days == 1 else f"каждые {days} {plural(days, 'день', 'дня', 'дней')}"


def fmt_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds < 60:
        return f"{seconds} с"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} мин" + (f" {sec} с" if sec else "")
    hours, minutes = divmod(minutes, 60)
    return f"{hours} ч {minutes} мин"


# ---------------------------------------------------------------- папки

def folder_settings(cfg: dict, name: str) -> dict:
    """Период строки синхронизации. Включена ли она — решает галочка в дереве (cfg["tree"])."""
    saved = cfg.get("folders", {}).get(name, {})
    return {"interval_min": int(saved.get("interval_min", cfg.get("default_interval", 15)))}


def _was_enabled(cfg: dict, name: str) -> bool:
    """Настройки ранних версий: там строку выключали отдельным тумблером."""
    return bool((cfg.get("folders") or {}).get(name, {}).get("enabled", True))


def folder_path(cfg: dict, path: str) -> Path:
    """Путь в папке Диска (пустой path — сама папка Диска)."""
    root = Path(cfg["root"])
    return root if not path else root / path


def list_folders(cfg: dict) -> list[str]:
    """Обычные папки в корне Диска (без скрытых), по алфавиту."""
    try:
        with os.scandir(cfg["root"]) as it:
            names = [e.name for e in it if e.is_dir(follow_symlinks=False) and not e.name.startswith(".")]
    except OSError:
        return []
    return sorted(names, key=str.casefold)


def disk_connected(cfg: dict) -> bool:
    """Папка Диска на месте."""
    return bool(cfg.get("root")) and Path(cfg["root"]).is_dir()


def root_emptied(cfg: dict, st: dict) -> bool:
    """Уже была сверка, а папка Диска совсем пуста — похоже, отключился диск."""
    if not any(isinstance(rec, dict) and rec.get("stamp") for rec in (st.get("folders") or {}).values()):
        return False
    try:
        with os.scandir(cfg["root"]) as it:
            return next(it, None) is None
    except OSError:
        return False


# ---------------------------------------------------------------- журнал и systemd

def _stamp_of(line: str):
    """Дата и время в начале строки журнала; None — строка без даты (продолжение записи)."""
    found = _LOG_LINE.match(line)
    if not found:
        return None
    day, month, year, hour, minute, second = (int(part) for part in found.groups()[:6])
    try:
        return datetime(year, month, day, hour, minute, second)
    except ValueError:                   # например, 32.13.2026 — битая строка
        return None


def _prune_locked(f) -> None:
    """Убрать из журнала события старше LOG_KEEP_DAYS дней. Файл уже открыт и заблокирован;
    пишем на место тому же файлу — другие процессы дописывают в тот же файл и ничего не теряют."""
    global _pruned_at
    _pruned_at = time.time()
    f.seek(0)
    lines = f.readlines()
    if lines and not lines[-1].endswith("\n"):
        lines.pop()                    # оборванная на середине запись (писатель держит блокировку — значит, погиб)
    cutoff = datetime.now() - timedelta(days=LOG_KEEP_DAYS)
    kept, keep = [], False
    for line in lines:
        when = _stamp_of(line)
        if when is None:                 # продолжение многострочной записи — живёт или умирает с ней
            if keep:
                kept.append(line)
            continue
        keep = when >= cutoff
        if keep:
            kept.append(line)
    if sum(len(line) for line in kept) > LOG_MAX_BYTES:     # предохранитель: оставить только хвост
        kept, size = [], 0
        for line in reversed(lines):
            size += len(line)
            if size > LOG_MAX_BYTES // 2:
                break
            kept.insert(0, line)
    if len(kept) == len(lines):
        return
    f.seek(0)
    f.truncate()
    f.write("".join(kept))
    f.flush()


def prune_log() -> None:
    """Почистить журнал сейчас (при запуске программы — чтобы старое не ждало часа)."""
    global _pruned_at
    if time.time() - _pruned_at < 60:    # только что уже чистили
        return
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a+", encoding="utf-8") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            _prune_locked(f)
    except OSError:
        pass


def log(message: str) -> None:
    """Дописать строку в ~/yd-sync.log (с датой). Хранятся события последних LOG_KEEP_DAYS дней:
    устаревшие убираются здесь же, не чаще раза в час."""
    global _pruned_at
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a+", encoding="utf-8") as f:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX)    # движок и окно пишут в один файл
            except OSError:
                pass                                    # файловая система не умеет блокировок
            f.write(f"[{datetime.now():%d.%m.%Y %H:%M:%S}] {message}\n")
            f.flush()
            if time.time() - _pruned_at >= LOG_PRUNE_SEC:
                _prune_locked(f)
    except OSError:
        pass


def events(days: float = LOG_KEEP_DAYS) -> list[tuple[datetime, str]]:
    """События журнала за последние days дней — (когда, что), по времени. Многострочная запись
    (например, трассировка сбоя) остаётся одним событием."""
    try:
        with LOG_FILE.open("r", encoding="utf-8", errors="replace") as f:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_SH)      # журнал в этот момент могут чистить — ждём
            except OSError:
                pass                                    # файловая система не умеет блокировок
            lines = f.readlines()
    except OSError:
        return []
    if lines and not lines[-1].endswith("\n"):
        lines.pop()                      # журнал в этот момент перечитывается — дождёмся следующего раза
    cutoff = datetime.now() - timedelta(days=days)
    found, current = [], None
    for line in lines:
        when = _stamp_of(line)
        if when is not None:
            if when >= cutoff:
                found.append([when, _LOG_LINE.match(line).group(7)])
                current = len(found) - 1
            else:
                current = None
        elif current is not None:
            found[current][1] += "\n" + line.rstrip("\n")
    return [(when, text) for when, text in found]


def tail(path: Path, lines: int) -> str:
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            return "".join(f.readlines()[-lines:])
    except OSError:
        return ""


def json_items(text: str):
    """Словари из вывода rclone lsjson: массив JSON или по записи в строке — без загрузки всего в память."""
    decoder = json.JSONDecoder()
    pos = 0
    while pos < len(text):
        while pos < len(text) and text[pos] in " \r\n\t,[]":
            pos += 1
        try:
            item, pos = decoder.raw_decode(text, pos)
        except ValueError:
            break
        if isinstance(item, dict):
            yield item


def safe_name(name: str) -> str:
    """Имя для файла-соседа (фильтра, журнала): понятное слово и короткий отпечаток исходного."""
    digest = hashlib.md5(name.encode("utf-8")).hexdigest()[:8]
    plain = re.sub(r"[^\w-]+", "_", name, flags=re.ASCII).strip("_") or "folder"
    return f"{plain}-{digest}"


def systemctl(*args: str, timeout: float = 15) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True,
                          errors="replace", timeout=timeout)


# ---------------------------------------------------------------- аккаунт и подключения

ACCOUNT_FILE = CACHE_DIR / "account.json"


def remotes(cfg: dict) -> dict:
    """Какие подключения к облаку настроены в rclone: имя -> тип."""
    try:
        out = subprocess.run([cfg.get("rclone") or "rclone", "listremotes", "--long"],
                             capture_output=True, text=True, errors="replace", timeout=30,
                             check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    result = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].endswith(":"):
            result[parts[0][:-1]] = parts[1]
    return result


def account_info(cfg: dict, max_age: float = 600) -> dict:
    """Под кем программа работает с Яндекс.Диском и сколько места занято.

    Только чтение. Токен из конфига rclone используется здесь же, в памяти:
    никуда не записывается и не печатается. Результат кэшируется на max_age секунд.
    """
    cache = read_json(ACCOUNT_FILE)
    saved = ts_of(cache.get("time"))
    remote = cfg.get("remote", "")
    if cache.get("remote") == remote and saved is not None and "error" not in cache \
            and now_ts() - saved < max_age:
        return cache
    info: dict = {"remote": remote, "time": iso(now_ts())}
    rclone = cfg.get("rclone") or "rclone"
    kind = remotes(cfg).get(remote, "")
    try:
        section = {}
        if kind in ("yandex", "webdav"):
            dump = subprocess.run([rclone, "config", "dump"], capture_output=True, text=True,
                                  errors="replace", timeout=30, check=True).stdout
            section = json.loads(dump).get(remote) or {}
        info["kind"] = kind
        if kind == "yandex":
            token = json.loads(section.get("token") or "{}")
            if token.get("access_token"):
                request = urllib.request.Request(
                    "https://cloud-api.yandex.net/v1/disk",
                    headers={"Authorization": f"OAuth {token['access_token']}"})
                with urllib.request.urlopen(request, timeout=20) as response:
                    data = json.load(response)
                user = data.get("user") or {}
                info.update(login=user.get("login") or "", name=user.get("display_name") or "",
                            used=int(data.get("used_space") or 0),
                            total=int(data.get("total_space") or 0),
                            paid=bool(data.get("is_paid")),
                            expires=(token.get("expiry") or "")[:10])
        else:
            info.update(login=section.get("user") or "", name="")
    except Exception as exc:  # noqa: BLE001 — справочные сведения, ошибка не критична
        info["error"] = f"{type(exc).__name__}: {exc}"[:160]
    try:
        about = subprocess.run([rclone, "about", f"{remote}:", "--json"], capture_output=True,
                               text=True, errors="replace", timeout=60, check=False)
        if about.returncode == 0:
            data = json.loads(about.stdout)
            info.setdefault("used", int(data.get("used") or data.get("Used") or 0))
            info.setdefault("total", int(data.get("total") or data.get("Total") or 0))
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    write_json(ACCOUNT_FILE, info)
    return info
