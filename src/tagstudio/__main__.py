#!/usr/bin/env python3
# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: MIT


"""TagStudio launcher."""

import argparse
import os
import sys
import traceback

from tagstudio.core.portable_runtime import portable_root, prepare_portable_runtime
from tagstudio.previews.windows_media import WORKER_ARG


def _startup_failed(error: Exception) -> int:
    traceback.print_exc()
    if os.name != "nt" or not getattr(sys, "frozen", False):
        raise error
    from ctypes import windll

    from tagstudio.core.constants import FORK_VERSION, PRODUCT_NAME
    from tagstudio.i18n.translations import Translations, resolve_language

    Translations.change_language(resolve_language("auto"))
    windll.user32.MessageBoxW(
        None,
        f"{Translations['managed.startup_error']}\n\n{error}",
        f"{PRODUCT_NAME} v{FORK_VERSION}",
        0x10,
    )
    return 1


def main():
    worker = sys.argv[1:] == [WORKER_ARG]
    try:
        prepare_portable_runtime()
        if not worker and (root := portable_root()) is not None:
            from tagstudio.core.portable_update import preflight_portable_series

            preflight_portable_series(root)
    except (OSError, ValueError, RecursionError) as error:
        # Never block the isolated worker on a modal notification.
        return 1 if worker else _startup_failed(error)
    if worker:
        from tagstudio.previews.windows_media import run_worker

        return run_worker()

    from tagstudio.core.constants import BUILD_TYPE, FORK_VERSION, PRODUCT_NAME
    from tagstudio.i18n.translations import Translations

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "-o",
        "--open",
        dest="open",
        type=str,
        help="Path to a TagStudio Library folder to open on start.",
    )
    parser.add_argument(
        "-s",
        "--settings-file",
        dest="settings_file",
        type=str,
        help="Path to a TagStudio .toml global settings file to use.",
    )
    parser.add_argument(
        "-c",
        "--cache-file",
        dest="cache_file",
        type=str,
        help="Path to a TagStudio .ini or .plist cache file to use.",
    )
    parser.add_argument(
        "--debug",
        dest="debug",
        action="store_true",
        help="Reveals additional internal data useful for debugging.",
    )
    parser.add_argument(
        "-v",
        "--version",
        action="version",
        help=f"Displays {PRODUCT_NAME} version information.",
        version=f"{PRODUCT_NAME} v{FORK_VERSION} {Translations[BUILD_TYPE] if BUILD_TYPE else ''}",
    )
    args = parser.parse_args()

    from tagstudio.qt.qt_driver import QtDriver

    try:
        QtDriver(args).start()
    except Exception as error:
        return _startup_failed(error)
    return 0


if __name__ == "__main__":
    sys.exit(main())
