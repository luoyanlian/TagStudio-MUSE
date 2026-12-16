# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only


import os
import shutil
import subprocess
import sys
from pathlib import Path

import structlog
from PySide6.QtWidgets import QMessageBox, QWidget

from tagstudio.core.utils.silent_subprocess import silent_popen  # pyright: ignore
from tagstudio.i18n.translations import Translations

logger = structlog.get_logger(__name__)


def open_file(
    path: str | Path,
    file_manager: bool = False,
    windows_start_command: bool = False,
    *,
    require_file: bool = False,
) -> bool:
    """Open a file in the default application or file explorer.

    Args:
        path (str): The path to the file to open.
        file_manager (bool, optional): Whether to open the file in the file manager
            (e.g. Finder on macOS). Defaults to False.
        windows_start_command (bool): Flag to determine if the older 'start' command should be used
            on Windows for opening files. This fixes issues on some systems in niche cases.
        require_file (bool): Only allow an existing regular file.
    """
    path = Path(path)
    logger.info("Opening file", path=path)
    try:
        exists = path.is_file() if require_file else path.exists()
    except OSError, ValueError:
        exists = False
    if not exists:
        logger.error("File not found", path=path)
        return False

    try:
        if sys.platform == "win32":
            normpath = os.path.abspath(path)
            flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_BREAKAWAY_FROM_JOB
            if file_manager:
                # Explorer parses the comma and surrounding quotes in its raw command line.
                silent_popen(f'explorer.exe /select,"{normpath}"', creationflags=flags)
            elif windows_start_command:
                # Insert the path via a single expansion with delayed expansion disabled.
                silent_popen(
                    'cmd.exe /d /v:off /c start "" "%TAGSTUDIO_OPEN_FILE%"',
                    env=os.environ | {"TAGSTUDIO_OPEN_FILE": normpath},
                    creationflags=flags,
                )
            else:
                os.startfile(normpath)  # pyright: ignore[reportAttributeAccessIssue]
        else:
            if sys.platform == "darwin":
                command_name = "open"
                command_args = [str(path)]
                if file_manager:
                    # will reveal in Finder
                    command_args.append("-R")
            else:
                if file_manager:
                    command_name = "dbus-send"
                    # might not be guaranteed to launch default?
                    command_args = [
                        "--session",
                        "--dest=org.freedesktop.FileManager1",
                        "--type=method_call",
                        "/org/freedesktop/FileManager1",
                        "org.freedesktop.FileManager1.ShowItems",
                        f"array:string:{path.absolute().as_uri()}",
                        "string:",
                    ]
                else:
                    command_name = "xdg-open"
                    command_args = [str(path)]
            command = shutil.which(command_name)
            if command is not None:
                silent_popen([command] + command_args, close_fds=True)
            else:
                logger.info("Could not find command on system PATH", command=command_name)
                return False
    except (OSError, ValueError) as error:
        logger.warning("Could not launch file action", path=path, error=str(error))
        return False
    return True


def show_file_action_error(parent: QWidget) -> None:
    QMessageBox.warning(
        parent, Translations["window.title.error"], Translations["file.original_open_failed"]
    )


class FileOpenerHelper:
    def __init__(self, filepath: Path):
        """Initialize the FileOpenerHelper.

        Args:
            filepath (Path): The path to the file to open.
        """
        self.filepath = filepath

    def set_filepath(self, filepath: Path):
        """Set the filepath to open.

        Args:
            filepath (Path): The path to the file to open.
        """
        self.filepath = filepath

    def open_file(self, *, windows_start_command: bool = False):
        """Open the file in the default application."""
        return open_file(
            self.filepath, windows_start_command=windows_start_command, require_file=True
        )

    def open_explorer(self):
        """Open the file in the default file explorer."""
        return open_file(self.filepath, file_manager=True, require_file=True)
