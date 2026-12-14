"""Короткий статус в терминал: `yd-sync status` (и последние строки журнала: `yd-sync status log`)."""
from __future__ import annotations

import sys

from . import common, selection


def main(argv=None) -> int:
    argv = list(sys.argv[2:] if argv is None else argv)
    if "log" in argv:
        sys.stdout.write(common.tail(common.LOG_FILE, 40) or "Журнал пока пуст.\n")
        return 0
    cfg = common.load_config()
    st = common.load_state()
    print(f"Диск: {'подключён' if common.disk_connected(cfg) else 'НЕ подключён'}  ({cfg['root']})")
    try:
        timer = common.systemctl("is-active", common.TIMER).stdout.strip()
    except Exception as exc:  # noqa: BLE001 — статус не должен падать
        timer = f"неизвестно ({exc})"
    print(f"Расписание: {timer or 'неизвестно'}")
    print(f"Движок сейчас: {'работает' if st.get('running') else 'свободен'}")
    last = st.get("last_run") or {}
    if last:
        print(f"Последний проход: {common.fmt_time(last.get('finished'))} — "
              f"{'ок' if last.get('ok', True) else 'ОШИБКА'}: {last.get('message', '')}")
    else:
        print("Последний проход: ещё не было")
    print()
    print(f"{'Папка':<24} {'Период':<13} {'Последний запуск':<18} Состояние")
    for row in selection.rows(cfg):
        key, name = row["key"], row["title"]
        settings = common.folder_settings(cfg, key)
        rec = (st.get("folders") or {}).get(key) or {}
        minutes = settings["interval_min"]
        period = f"{minutes} мин" if minutes < 60 else f"{minutes // 60} ч"
        state = rec.get("message") or "ещё не синхронизировалась"
        if rec.get("ok") is False:
            state = "ОШИБКА: " + state
        print(f"{name[:24]:<24} {period:<13} {common.fmt_time(rec.get('last_ok')):<18} {state}")
    return 0
