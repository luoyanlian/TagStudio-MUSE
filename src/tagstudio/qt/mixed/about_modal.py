# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only


from contextlib import suppress
from pathlib import Path

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPalette, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from tagstudio.core.constants import (
    BUILD_TYPE,
    COPYRIGHT,
    DISCORD_URL,
    DOCS_URL,
    FORK_VERSION,
    GITHUB_REPO_URL,
    PRODUCT_NAME,
    VERSION,
)
from tagstudio.core.library.alchemy.constants import DB_VERSION
from tagstudio.core.portable_runtime import portable_root
from tagstudio.core.utils.ffmpeg_status import FfmpegStatus, FfprobeStatus
from tagstudio.core.utils.local_files import local_stat
from tagstudio.core.utils.ripgrep_status import RipgrepStatus
from tagstudio.i18n.translations import Translations
from tagstudio.qt.controllers.clickable_label import ClickableLabel
from tagstudio.qt.themes import MINIMAL_BLACK_ASSETS
from tagstudio.qt.utils.file_opener import open_file
from tagstudio.qt.views.styles.palette import ColorType, UiColor, get_ui_color
from tagstudio.qt.views.styles.stylesheets import header
from tagstudio.qt.views.wordmark import WordmarkLabel

SUPPORT_IMAGE_DIR = Path(__file__).resolve().parents[2] / "resources" / "support"


def apply_document_appearance(window: QWidget, object_name: str) -> None:
    window.setObjectName(object_name)
    window.setProperty("tagstudioFixedAppearance", True)  # noqa: FBT003
    window.setProperty("themeOwnTitle", True)  # noqa: FBT003
    window.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
    mark = QIcon(str(MINIMAL_BLACK_ASSETS / "tag.svg"))
    window.setWindowIcon(mark)
    palette = QPalette(window.palette())
    for role in (QPalette.ColorRole.Window, QPalette.ColorRole.Base):
        palette.setColor(role, QColor("#ffffff"))
    for role in (
        QPalette.ColorRole.WindowText,
        QPalette.ColorRole.Text,
        QPalette.ColorRole.ButtonText,
    ):
        palette.setColor(role, QColor("#000000"))
    palette.setColor(QPalette.ColorRole.Link, QColor("#245caa"))
    palette.setColor(QPalette.ColorRole.LinkVisited, QColor("#5b399c"))
    window.setPalette(palette)


class SupportDialog(QDialog):
    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setPalette(QApplication.palette())
        self.setObjectName("supportDialog")
        self.setWindowTitle(Translations["about.support"])
        self.setWindowModality(Qt.WindowModality.WindowModal)

        layout = QVBoxLayout(self)
        intro = QLabel(Translations["about.support.description"], self)
        intro.setWordWrap(True)
        layout.addWidget(intro)

        area = self.screen().availableGeometry()
        bounds = QSize(
            min(440, max(160, (area.width() - 96) // 2)), min(640, max(180, area.height() - 220))
        )
        ratio = self.devicePixelRatioF()
        cards = QHBoxLayout()
        for provider, filename in (("wechat", "wechat.png"), ("alipay", "alipay.jpg")):
            column = QVBoxLayout()
            name = Translations[f"about.support.{provider}"]
            heading = QLabel(name, self)
            heading.setAlignment(Qt.AlignmentFlag.AlignCenter)
            column.addWidget(heading)
            picture = QLabel(self)
            picture.setObjectName(f"support_{provider}_image")
            picture.setAccessibleName(name)
            picture.setAlignment(Qt.AlignmentFlag.AlignCenter)
            image = QPixmap(str(SUPPORT_IMAGE_DIR / filename))
            if image.isNull():
                picture.setText(Translations["about.support.missing"])
                picture.setWordWrap(True)
            else:
                image = image.scaled(
                    bounds * ratio,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                image.setDevicePixelRatio(ratio)
                picture.setPixmap(image)
                picture.setStyleSheet("background: white")
            column.addWidget(picture, 1)
            cards.addLayout(column, 1)
        layout.addLayout(cards)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class LicenseDialog(QDialog):
    """Read local notices as plain text. Never load markup, images or external URLs from them."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setWindowTitle(Translations["about.licenses"])
        self.setWindowModality(Qt.WindowModality.WindowModal)
        application = portable_root()
        self.root = application or Path(__file__).resolve().parents[4]
        licenses = self.root / "LICENSES"
        notices = licenses if application else self.root
        documents = {
            self.root / "LICENSE": Translations["about.licenses.main"],
            notices / "THIRD_PARTY_NOTICES.md": Translations["about.licenses.third_party"],
            notices / "SOURCE.md": Translations["about.licenses.source"],
        }
        # Never descend into linked directories or Windows junctions.
        with suppress(OSError):
            if local_stat(self.root, licenses, directory=True):
                for directory, subdirs, files in licenses.walk():
                    subdirs[:] = [
                        name
                        for name in sorted(subdirs)
                        if local_stat(self.root, directory / name, directory=True)
                    ]
                    for name in sorted(files):
                        path = directory / name
                        documents.setdefault(path, path.relative_to(licenses).as_posix())

        layout = QVBoxLayout(self)
        self.picker = QComboBox(self)
        self.picker.setAccessibleName(self.windowTitle())
        self.picker.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        for document, label in documents.items():
            self.picker.addItem(label, document)
        layout.addWidget(self.picker)
        self.reader = QPlainTextEdit(self)
        self.reader.setReadOnly(True)
        layout.addWidget(self.reader, 1)
        self.picker.currentIndexChanged.connect(self._read_document)
        self._read_document()
        status = QLabel(Translations["about.licenses.candidate"], self)
        status.setWordWrap(True)
        layout.addWidget(status)
        links = QLabel(
            f'<a href="{GITHUB_REPO_URL}">TagStudio</a> | '
            '<a href="https://github.com/luoyanlian/TagStudio-MUSE">TagStudio-MUSE</a>',
            self,
        )
        links.setOpenExternalLinks(True)
        links.setWordWrap(True)
        layout.addWidget(links)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        available = self.screen().availableGeometry().size() - QSize(20, 50)
        self.setMinimumSize(QSize(440, 340).boundedTo(available))
        self.resize(QSize(800, 620).boundedTo(available))

    def _read_document(self) -> None:
        path = self.picker.currentData()
        self.reader.setAccessibleName(self.picker.currentText())
        try:
            info = local_stat(self.root, path)
            if not info or not 0 < info.st_size <= 8 * 1024 * 1024:
                raise OSError
            text = path.read_text(encoding="utf-8-sig")
        except OSError, UnicodeError:
            text = Translations.format("about.licenses.unavailable", name=path.name)
        self.reader.setPlainText(text)


# TODO: Split to use MVC guidelines.
class AboutModal(QWidget):
    """Modal window showing information about the TagStudio application."""

    def __init__(self, config_path: Path | str):
        super().__init__()
        self.setWindowTitle(Translations["about.title"])
        self._support_dialog: SupportDialog | None = None
        self._license_dialog: LicenseDialog | None = None

        apply_document_appearance(self, "museAbout")
        self.setStyleSheet("""
            QWidget#museAbout { background: #ffffff; }
            QWidget#aboutContent QLabel { color: #000000; }
            QWidget#aboutButtons > QPushButton {
                background: #f4f4f4; color: #000000; border: 1px solid #c4c4c4;
                border-radius: 5px; padding: 4px 9px;
            }
            QWidget#aboutButtons > QPushButton:hover { background: #e8e8e8; }
            QWidget#aboutButtons > QPushButton:pressed { background: #dadada; }
            QWidget#aboutButtons > QPushButton:focus { border-color: #555555; }
        """)

        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        available_width = self.screen().availableGeometry().width() - 20
        self.setMinimumHeight(min(650, self.screen().availableGeometry().height() - 50))
        self.setMaximumHeight(900)
        self.root_layout = QVBoxLayout(self)
        self.root_layout.setContentsMargins(0, 60 if available_width >= 600 else 8, 0, 0)
        self.root_layout.setSpacing(0)

        self.content_widget = QWidget()
        self.content_widget.setObjectName("aboutContent")
        self.content_layout = QVBoxLayout(self.content_widget)
        self.content_layout.setContentsMargins(12, 12, 12, 12)
        self.content_layout.setSpacing(12)

        red = get_ui_color(ColorType.PRIMARY, UiColor.RED)
        green = get_ui_color(ColorType.PRIMARY, UiColor.GREEN)
        amber = get_ui_color(ColorType.PRIMARY, UiColor.AMBER)

        # TagStudio Logo -------------------------------------------------------
        self.logo_widget = WordmarkLabel(min(384, max(120, available_width - 56)))

        # Version --------------------------------------------------------------
        build = f" ({Translations[BUILD_TYPE]})" if BUILD_TYPE else ""
        self.version_label = QLabel(header(f"{PRODUCT_NAME} v{FORK_VERSION}{build}", 2))
        self.version_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.version_label.setWordWrap(True)

        # Copyright ------------------------------------------------------------
        self.copyright_label = QLabel(COPYRIGHT)
        self.copyright_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.copyright_label.setWordWrap(True)

        # Description ----------------------------------------------------------
        self.desc_label = QLabel(Translations["about.description"])
        self.desc_label.setMaximumWidth(500)
        self.desc_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.desc_label.setWordWrap(True)
        self.desc_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        # System Info ----------------------------------------------------------

        self.system_info_widget = QWidget()
        self.system_info_layout = QFormLayout(self.system_info_widget)
        self.system_info_layout.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.system_info_layout.setSpacing(4)
        self.system_info_layout.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        # TagStudio Version
        upstream_title = QLabel(Translations["about.upstream_version"])
        upstream = QLabel(VERSION)
        self.system_info_layout.addRow(upstream_title, upstream)

        # Library DB Version
        db_version_title = QLabel(Translations["about.library_version"])
        db_version_content = QLabel(f"{DB_VERSION}")
        self.system_info_layout.addRow(db_version_title, db_version_content)

        # Config Path
        config_path_title = QLabel(f"{Translations['about.config_path']}")
        config_path_content = ClickableLabel(f"{config_path}")
        config_path_content.clicked.connect(lambda: open_file(config_path, file_manager=True))
        config_path_content.setCursor(Qt.CursorShape.PointingHandCursor)
        config_path_content.setWordWrap(True)
        self.system_info_layout.addRow(config_path_title, config_path_content)

        # TODO: Add row for "App Cache Path" (currently that TagStudio.ini file)

        # Optional Modules -----------------------------------------------------

        self.parent_optional_modules_widget = QWidget()
        self.parent_optional_modules_layout = QVBoxLayout(self.parent_optional_modules_widget)
        self.parent_optional_modules_layout.setContentsMargins(0, 0, 0, 0)
        self.parent_optional_modules_layout.setSpacing(0)

        # Subtitle
        self.optional_modules_label = QLabel(header(Translations["about.modules.title"], 4))

        self.optional_modules_widget = QWidget()
        self.optional_modules_layout = QFormLayout(self.optional_modules_widget)
        self.optional_modules_layout.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.optional_modules_layout.setSpacing(4)
        self.optional_modules_layout.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        ffmpeg_ver = FfmpegStatus.version()
        ffprobe_ver = FfprobeStatus.version()
        ripgrep_ver = RipgrepStatus.version()

        missing = Translations["generic.missing"]
        found = Translations["about.module.found"]

        ffmpeg_status = f'<span style="color:{red}">{missing}</span>'
        if ffmpeg_ver is not None:
            ffmpeg_status = f'<span style="color:{green}">{found}</span> (' + ffmpeg_ver + ")"

        ffprobe_status = f'<span style="color:{red}">{missing}</span>'
        if ffprobe_ver is not None:
            ffprobe_status = f'<span style="color:{green}">{found}</span> (' + ffprobe_ver + ")"

        ripgrep_status = f'<span style="color:{amber}">{missing}</span>'
        if ripgrep_ver is not None:
            ripgrep_status = f'<span style="color:{green}">{found}</span> (' + ripgrep_ver + ")"

        # FFmpeg Status
        ffmpeg_path_title = QLabel("FFmpeg")
        ffmpeg_path_content = ClickableLabel(f"{ffmpeg_status}")
        ffmpeg_location = FfmpegStatus.which()
        if ffmpeg_location:
            ffmpeg_path_content.clicked.connect(
                lambda: open_file(ffmpeg_location, file_manager=True)
            )
            ffmpeg_path_content.setCursor(Qt.CursorShape.PointingHandCursor)
            ffmpeg_path_content.setToolTip(ffmpeg_location)
        self.optional_modules_layout.addRow(ffmpeg_path_title, ffmpeg_path_content)
        ffmpeg_path_content.setMaximumWidth(ffmpeg_path_content.sizeHint().width())

        # FFprobe Status
        ffprobe_path_title = QLabel("FFprobe")
        ffprobe_path_content = ClickableLabel(f"{ffprobe_status}")
        ffprobe_location = FfprobeStatus.which()
        if ffprobe_location:
            ffprobe_path_content.clicked.connect(
                lambda: open_file(ffprobe_location, file_manager=True)
            )
            ffprobe_path_content.setCursor(Qt.CursorShape.PointingHandCursor)
            ffprobe_path_content.setToolTip(ffprobe_location)
        self.optional_modules_layout.addRow(ffprobe_path_title, ffprobe_path_content)
        ffprobe_path_content.setMaximumWidth(ffprobe_path_content.sizeHint().width())

        # ripgrep Status
        ripgrep_path_title = QLabel("ripgrep")  # NOTE: Don't localize
        ripgrep_path_content = ClickableLabel(f"{ripgrep_status}")
        ripgrep_location = RipgrepStatus.which()
        if ripgrep_location:
            ripgrep_path_content.clicked.connect(
                lambda: open_file(ripgrep_location, file_manager=True)
            )
            ripgrep_path_content.setCursor(Qt.CursorShape.PointingHandCursor)
            ripgrep_path_content.setToolTip(ripgrep_location)
        ripgrep_path_content.setMaximumWidth(ripgrep_path_content.sizeHint().width())
        self.optional_modules_layout.addRow(ripgrep_path_title, ripgrep_path_content)
        for path_label in (ffmpeg_path_content, ffprobe_path_content, ripgrep_path_content):
            path_label.setWordWrap(True)

        self.parent_optional_modules_layout.addWidget(self.optional_modules_label)
        self.parent_optional_modules_layout.addWidget(self.optional_modules_widget)

        # Links ----------------------------------------------------------------

        link_style = 'style="color: #245caa; text-decoration: underline;"'
        author = QLabel(
            f'<a href="https://space.bilibili.com/1213871997?" {link_style}>'
            f"{Translations['about.fork_author']} (@luoyanlian)</a>"
        )
        author.setOpenExternalLinks(True)
        author.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        author.setAlignment(Qt.AlignmentFlag.AlignCenter)

        profile = QLabel(
            f'<a href="https://github.com/luoyanlian" {link_style}>'
            f"{Translations['about.github_profile']}</a>"
        )
        profile.setOpenExternalLinks(True)
        profile.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        profile.setAlignment(Qt.AlignmentFlag.AlignCenter)
        author_links = QHBoxLayout()
        author_links.addStretch()
        author_links.addWidget(author)
        author_links.addWidget(profile)
        author_links.addStretch()
        links_width = author.sizeHint().width() + profile.sizeHint().width()
        if links_width > min(600, available_width) - 72:
            author_links.setDirection(QHBoxLayout.Direction.TopToBottom)
            author.setWordWrap(True)
            profile.setWordWrap(True)

        self.links_label = QLabel(
            f'<p><a href="{GITHUB_REPO_URL}" {link_style}>GitHub</a> | '
            f'<a href="{DOCS_URL}" {link_style}>{Translations["about.documentation"]}</a> | '
            f'<a href="{DISCORD_URL}" {link_style}>Discord</a></p>'
        )
        self.links_label.setWordWrap(True)
        self.links_label.setOpenExternalLinks(True)
        self.links_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        # Buttons --------------------------------------------------------------
        self.button_widget = QWidget()
        self.button_widget.setObjectName("aboutButtons")
        self.button_layout = QHBoxLayout(self.button_widget)
        self.button_layout.setContentsMargins(12, 12, 12, 12)
        documents = QPushButton(Translations["about.licenses"], self)
        documents.setObjectName("licenseDocuments")
        documents.clicked.connect(self.show_licenses)
        self.button_layout.addWidget(documents)
        self.button_layout.addStretch(1)

        support = QPushButton(Translations["about.support"], self)
        support.setObjectName("supportDevelopment")
        support.clicked.connect(self.show_support)
        self.button_layout.addWidget(support)

        self.close_button = QPushButton(Translations["generic.close"])
        self.close_button.clicked.connect(lambda: self.close())
        self.button_layout.addWidget(self.close_button)
        desired_width = max(600, self.button_widget.sizeHint().width())
        if self.button_widget.sizeHint().width() > available_width:
            self.button_layout.setDirection(QHBoxLayout.Direction.TopToBottom)
        self.setFixedWidth(min(available_width, desired_width))

        # Add Widgets to Layouts -----------------------------------------------
        self.content_layout.addWidget(self.logo_widget, alignment=Qt.AlignmentFlag.AlignCenter)
        self.content_layout.addWidget(self.version_label)
        self.content_layout.addLayout(author_links)
        self.content_layout.addWidget(self.desc_label)
        self.content_layout.addWidget(self.system_info_widget)
        self.content_layout.addWidget(self.parent_optional_modules_widget)
        self.content_layout.addStretch(1)
        self.content_layout.addWidget(self.links_label)
        self.content_layout.addWidget(self.copyright_label)
        license_label = QLabel(Translations["about.license"], self)
        license_label.setWordWrap(True)
        license_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.content_layout.addWidget(license_label)
        self.content_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        # Long paths and larger fonts can exceed the work area. Keep the
        # buttons outside the scrolling document.
        body = QScrollArea(self)
        body.setFrameShape(QScrollArea.Shape.NoFrame)
        body.setWidgetResizable(True)
        body.setWidget(self.content_widget)
        body.viewport().setAutoFillBackground(False)
        self.content_widget.setAutoFillBackground(False)
        self.root_layout.addWidget(body, 1)
        self.root_layout.addWidget(self.button_widget)
        self.resize(
            self.width(),
            self.content_widget.heightForWidth(self.width())
            + self.button_widget.sizeHint().height()
            + self.root_layout.contentsMargins().top(),
        )

    def show_licenses(self) -> None:
        if self._license_dialog is None:
            self._license_dialog = LicenseDialog(self)
        self._license_dialog.open()

    def show_support(self) -> None:
        if self._support_dialog is None:
            self._support_dialog = SupportDialog(self)
        self._support_dialog.open()
