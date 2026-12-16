# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only


import html
import re
from urllib.parse import urlsplit

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel

from tagstudio.qt.mixed.field_widget import FieldWidget


# TODO: Split to use MVC guidelines.
class TextContainerWidget(FieldWidget):
    def __init__(self, title: str, text: str) -> None:
        super().__init__(title)
        self.setObjectName("textBox")
        self.base_layout = QHBoxLayout()
        self.base_layout.setContentsMargins(0, 0, 0, 0)
        self.setLayout(self.base_layout)
        self.text_label = QLabel()
        self.text_label.setStyleSheet("font-size: 12px")
        self.text_label.setWordWrap(True)
        self.text_label.setTextFormat(Qt.TextFormat.MarkdownText)
        self.text_label.setOpenExternalLinks(True)
        self.text_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        self.base_layout.addWidget(self.text_label)
        self.set_text(text)

    def set_text(self, text: str):
        text = linkify(text)
        self.text_label.setText(text)


# Earlier releases used a pattern from https://stackoverflow.com/a/6041965.
# 2026-12-13: tokenize schemes and validate each candidate via the standard URL parser.
def linkify(text: str) -> str:
    def anchor(match: re.Match[str]) -> str:
        token = match[0]
        link = token.rstrip(".,;:!?)]}，。；！）")
        try:
            parsed = urlsplit(link)
            host = parsed.hostname
            if not host or "." not in host or not all(host.split(".")) or parsed.username:
                return token
            if parsed.port == 0:
                return token
        except ValueError:
            return token
        escaped = html.escape(link)
        return f'<a href="{escaped}">{escaped}</a>' + token[len(link) :]

    return re.sub(r"""\b(?:https?|ftp)://[^\s<>"']+""", anchor, text, flags=re.I)
