"""Подключение к Яндекс.Диску: вход через браузер и проверка, что чтение и запись работают.

Вход выполняет сам rclone (команда `rclone config create`): он открывает в браузере страницу
Яндекса, человек входит и нажимает «Разрешить». Ключ доступа rclone хранит у себя в настройке
(`~/.config/rclone/rclone.conf`) — программа им пользуется и нигде больше не сохраняет.
При повторном входе rclone задаёт вопросы «да/нет» («заменить ключ?», «открывать браузер?») —
программа отвечает на них за человека, иначе rclone завершается, не начав вход.

Проверка после входа: читается корень Диска, затем в корне на несколько секунд появляется папка
с маленьким файлом — файл читается обратно, и папка удаляется насовсем, без Корзины.
"""
from __future__ import annotations

import json
import re
import secrets
import shutil
import subprocess
import threading
import time

from . import common

CHECK_FOLDER = "_rc4yd-check-"
CHECK_TEXT = "проверка RC4YD"
NET = ["--contimeout", "20s", "--timeout", "60s", "--retries", "2", "--low-level-retries", "2",
       "--log-level", "ERROR"]
LOGIN_TIMEOUT = 15 * 60          # сколько ждать, пока человек войдёт в браузере
ANSWERS = "y\n" * 8              # «да» на вопросы rclone при входе (сегодня их два — с запасом)
TROUBLE = ("level=error", '"level":"error"', "ERROR", "CRITICAL", "Fatal error")   # строки об ошибках
_LONG_CODE = re.compile(r"[A-Za-z0-9_\-]{24,}")     # похоже на ключ или код — в журнал не пишем


def find_rclone(cfg: dict) -> str | None:
    """Путь к rclone: из настройки, из PATH или ~/.local/bin. None — rclone не найден."""
    for candidate in (cfg.get("rclone") or "", "rclone", str(common.HOME / ".local/bin/rclone")):
        if candidate and shutil.which(candidate):
            return candidate
    return None


def _run(args: list[str], timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=timeout, check=False)


def remotes(rclone: str) -> dict[str, str]:
    """Подключения в настройке rclone: имя -> тип."""
    try:
        out = _run([rclone, "listremotes", "--long"], timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    result = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].endswith(":"):
            result[parts[0][:-1]] = parts[1]
    return result


def readable_error(text: str) -> str:
    """Ошибка rclone о входе — коротко и по-человечески (без технических подробностей)."""
    text = text or ""
    low = text.lower()
    if "410" in text and "gone" in low:
        return ("Яндекс не принял вход для rclone (ошибка 410). Попробуйте ещё раз; если не выйдет — "
                "напишите разработчикам программы.")
    if any(k in low for k in ("invalid_grant", "unauthorized_client", "invalid_client")):
        return "Яндекс не принял вход. Попробуйте ещё раз; если не выйдет — напишите разработчикам программы."
    if any(k in low for k in ("access_denied", "access denied", "unauthorized", "нет доступа")):
        return "Вход не получился: доступ не разрешён. На странице Яндекса нужно нажать «Разрешить»."
    if "already in use" in low or "auth webserver" in low:
        return ("Вход не получился: страница входа уже открыта в другой программе (например, в терминале "
                "запущен rclone). Закройте её и попробуйте ещё раз.")
    if any(k in low for k in ("no such host", "dial tcp", "i/o timeout", "network is unreachable",
                              "tls handshake", "unexpected eof", "connection refused")):
        return "Нет связи с Яндексом. Проверьте подключение к интернету и попробуйте ещё раз."
    if "failed to read" in low:
        return "Вход не получился: программе не удалось договориться с rclone. Причина — во вкладке «История синхронизации»."
    return "Вход не получился. Попробуйте ещё раз."


def _is_trouble(line: str) -> bool:
    """Строка вывода rclone — сообщение об ошибке (в таких строках ключа не бывает)."""
    return any(mark in line for mark in TROUBLE)


def _scrub(text: str) -> str:
    """Убирает из текста всё похожее на ключ или код — чтобы текст можно было записать в журнал."""
    return _LONG_CODE.sub("…", text).strip()


def _answer(process) -> None:
    """Отвечает «да» на вопросы rclone при входе («Заменить ключ?», «Открывать браузер?»).

    rclone читает ответ строкой и без ответа сразу завершается («CRITICAL: Failed to read line: EOF»),
    не начав вход. Лишние ответы он не читает — они не мешают.
    """
    try:
        process.stdin.write(ANSWERS)
        process.stdin.close()
    except (OSError, ValueError):          # rclone уже закончил — ответы не понадобились
        pass


def verify(rclone: str, remote: str) -> tuple[bool, str]:
    """Связь есть и операции выполняются: чтение корня, запись файла, чтение его, удаление."""
    try:
        listing = _run([rclone, *NET, "lsd", f"{remote}:", "--max-depth", "1"], timeout=90)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"Не получилось запустить rclone: {exc}"
    if listing.returncode != 0:
        return False, "Прочитать Диск не получилось: " + readable_error(listing.stderr)

    name = CHECK_FOLDER + secrets.token_hex(4)
    target = f"{remote}:{name}"
    common.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    local = common.CACHE_DIR / "check.txt"
    local.write_text(CHECK_TEXT, encoding="utf-8")
    try:
        sent = _run([rclone, *NET, "copyto", str(local), f"{target}/check.txt"], timeout=120)
        if sent.returncode != 0:
            return False, "Записать файл на Диск не получилось: " + readable_error(sent.stderr)
        back = _run([rclone, *NET, "cat", f"{target}/check.txt"], timeout=90)
        if back.returncode != 0 or back.stdout != CHECK_TEXT:
            return False, "Файл записался, но прочитать его обратно не получилось."
    finally:
        hard = ["--yandex-hard-delete"] if remotes(rclone).get(remote) == "yandex" else []
        try:
            _run([rclone, *NET, *hard, "purge", target], timeout=120)   # убрать проверочную папку
        except (OSError, subprocess.SubprocessError):
            pass
        local.unlink(missing_ok=True)
    return True, ""


class Login:
    """Вход через браузер. Работает в фоне; о событиях сообщает функциям-обработчикам.

    on_event(kind, value): kind — "status" (строка для показа), "link" (адрес страницы входа)
    или "done" (True/False — получилось ли; value — пояснение при отказе).
    """

    def __init__(self, rclone: str, remote: str = common.REMOTE):
        self.rclone = rclone
        self.remote = remote
        self.process: subprocess.Popen | None = None
        self.link: str | None = None
        self.cancelled = False
        self._lock = threading.Lock()

    def start(self, on_event) -> None:
        threading.Thread(target=self._work, args=(on_event,), daemon=True).start()

    def cancel(self) -> None:
        self.cancelled = True
        with self._lock:
            process = self.process
        if process is not None and process.poll() is None:
            process.kill()

    def _work(self, on_event) -> None:
        say = lambda kind, value="": on_event(kind, value)   # noqa: E731 (короткая запись)
        rclone, remote = self.rclone, self.remote
        kind = remotes(rclone).get(remote)
        if kind == "yandex":
            # Повторный вход: rclone сам заменяет ключ, а если вход не состоялся — прежний ключ остаётся.
            command = [rclone, "config", "reconnect", f"{remote}:"]
        elif kind:
            _run([rclone, "config", "delete", remote], timeout=60)     # подключение другого типа — заменяем
            command = [rclone, "config", "create", remote, "yandex"]
        else:
            command = [rclone, "config", "create", remote, "yandex"]
        say("status", "Открываю страницу входа в браузере…")
        tail = ""
        try:
            with self._lock:
                self.process = subprocess.Popen(
                    command,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, errors="replace")
            _answer(self.process)
            for line in self.process.stdout:            # вывод читаем, но не показываем: там ключ
                if self.cancelled:
                    return
                if _is_trouble(line):
                    tail = (tail + line)[-400:]
                if "go to the following link:" in line:
                    self.link = line.split("link:", 1)[1].strip()
                    say("link", self.link)
                elif "Waiting for code" in line:
                    say("status", "Жду, пока вы войдёте в браузере и нажмите «Разрешить»…")
                elif "Got code" in line:
                    say("status", "Ключ получен. Проверяю, что чтение и запись работают…")
        except OSError as exc:
            say("status", f"Не получилось запустить rclone: {exc}")
            say("done", False)
            return
        code = self.process.wait()
        if self.cancelled:
            return
        if code != 0 or self.link is None:
            reason = readable_error(tail)
            common.log("Вход через браузер не удался: " + reason + (f"  [{_scrub(tail)}]" if tail else ""))
            say("status", reason)
            say("done", False)
            return
        ok, problem = verify(rclone, remote)
        if ok:
            common.log("Вход в Яндекс.Диск через браузер выполнен: чтение и запись работают")
        say("status", "Готово: чтение и запись работают." if ok else problem)
        say("done", ok)


def wait_login(login: Login, on_event, timeout: float = LOGIN_TIMEOUT) -> bool:
    """Запустить вход и ждать результата в текущем потоке (для испытаний и командной строки)."""
    result: dict = {}
    event = threading.Event()

    def handler(kind, value=""):
        on_event(kind, value)
        if kind == "done":
            result["ok"] = value
            event.set()

    login.start(handler)
    if not event.wait(timeout):
        login.cancel()
        return False
    return bool(result.get("ok"))
