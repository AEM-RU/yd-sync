#!/usr/bin/env python3
"""Яндекс.Диск — синхронизация через rclone. Точка входа.

    yd-sync run       один проход синхронизации (его запускает systemd-таймер)
    yd-sync gui       окно и значок в трее
    yd-sync status    короткий статус в терминал
    yd-sync selftest  проверка окна без показа на экране (делает снимок)

Подробнее — в README.md рядом с этим файлом.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "gui"
    args = sys.argv[2:]
    if cmd == "run":
        from yd_sync import engine
        return engine.main(args)
    if cmd == "gui":
        from yd_sync import gui
        return gui.main(args)
    if cmd == "selftest":
        from yd_sync import gui
        return gui.main(["--selftest", *args])
    if cmd == "status":
        from yd_sync import status
        return status.main(args)
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
