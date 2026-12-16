# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only


from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QPushButton, QTextBrowser, QVBoxLayout

from tagstudio.i18n.translations import Translations
from tagstudio.qt.views.styles.stylesheets import header
from tagstudio.qt.views.wordmark import WordmarkLabel

_TOP_SPACING = 60
_LOGO_WIDTH = 384


class ChangelogModalView(QVBoxLayout):
    def __init__(self) -> None:
        super().__init__()
        self.setContentsMargins(6, 0, 6, 0)

        self.logo_label = WordmarkLabel(_LOGO_WIDTH)

        self.title_label = QLabel(header(Translations["changelog.title"], 2))
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.text_browser = QTextBrowser()
        # NOTE: Guard against stray internal markdown links breaking the page.
        # All links are opened by the controller class instead using the default browser.
        self.text_browser.setOpenLinks(False)
        self.text_browser.setStyleSheet(
            "QTextBrowser {background: #ffffff; border: none; color: #000000;}"
        )
        self.text_browser.document().setDocumentMargin(6)

        self.addSpacing(_TOP_SPACING)
        self.addWidget(self.logo_label, alignment=Qt.AlignmentFlag.AlignCenter)
        self.addWidget(self.title_label)
        self.addSpacing(6)
        self.addWidget(self.text_browser)

        self.view_more_button = QPushButton(Translations["changelog.button.view_more"])
        self.view_more_button.setStyleSheet("QPushButton {padding: 3px 16px;}")
