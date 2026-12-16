# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

import re
from collections.abc import Callable
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import override

from PIL import Image, ImageFilter, ImageQt
from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFontDatabase, QPainter, QPixmap
from PySide6.QtWidgets import (
    QColorDialog,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSlider,
    QSpinBox,
    QWidget,
)

from tagstudio.core.enums import Theme
from tagstudio.i18n.translations import Translations
from tagstudio.previews.cover_crop import load_cover_image
from tagstudio.qt.app_settings import (
    DEFAULT_PREVIEW_BORDER_COLOR,
    MAX_PREVIEW_BORDER_WIDTH,
    AppearanceSettings,
    AppSettings,
    InterfaceTheme,
)
from tagstudio.qt.controllers.cover_crop_dialog import CoverCropDialog
from tagstudio.qt.themes import (
    SYSTEM_FONT,
    blend,
    bundled_font_family,
    minimal_black_enabled,
    sakura_style,
    shoujo_enabled,
)

# v1.7 keeps the background editor and its stored preferences dormant.
CUSTOM_BACKGROUND_ENABLED = False


def color_mode_selector(owner: QWidget, mode: Theme) -> QComboBox:
    selector = QComboBox(owner)
    selector.addItem(Translations["settings.theme.light"], Theme.LIGHT)
    selector.addItem(Translations["settings.theme.dark"], Theme.DARK)
    selector.setPlaceholderText(Translations["settings.theme.system"])
    selector.setCurrentIndex(selector.findData(mode))
    return selector


def add_font_rows(owner: QWidget, layout: QFormLayout) -> tuple[QComboBox, QLineEdit, QComboBox]:
    family = QComboBox(owner)
    family.setObjectName("appearance_font_family")
    family.addItem(Translations["appearance.font_bundled"], "")
    family.addItem(Translations["appearance.font_system"], SYSTEM_FONT)
    bundled = bundled_font_family()
    for name in sorted(set(QFontDatabase.families()) - {bundled}, key=str.casefold):
        family.addItem(name, name)
    layout.addRow(Translations["appearance.font_family"], family)
    color = add_color_row(owner, layout, "appearance.font_color")
    size = QComboBox(owner)
    size.addItem(Translations["appearance.default"], 0)
    for points in range(8, 33):
        size.addItem(f"{points} pt", points)
    layout.addRow(Translations["appearance.font_size"], size)
    return family, color, size


def add_color_row(owner: QWidget, layout: QFormLayout, key: str) -> QLineEdit:
    row = QHBoxLayout()
    field = QLineEdit(owner)
    field.setPlaceholderText(Translations["appearance.default"])
    field.setMaxLength(7)
    choose = QPushButton(Translations["appearance.choose_color"], owner)

    def choose_color() -> None:
        value = QColorDialog.getColor(QColor(field.text()), owner)
        if value.isValid():
            field.setText(value.name())

    choose.clicked.connect(choose_color)
    row.addWidget(field)
    row.addWidget(choose)
    layout.addRow(Translations[key], row)
    return field


def valid_appearance_color(color: str) -> bool:
    return not color or re.fullmatch(r"#[0-9a-fA-F]{6}", color) is not None


def store_background(payload: bytes, directory: Path) -> str:
    name = f"background-{sha256(payload).hexdigest()}.png"
    assets = directory / "appearance"
    assets.mkdir(parents=True, exist_ok=True)
    target = assets / name
    if target.is_file():
        return name
    staged_path: Path | None = None
    try:
        with NamedTemporaryFile(dir=assets, delete=False) as staging:
            staged_path = Path(staging.name)
            staging.write(payload)
        staged_path.replace(target)
    finally:
        if staged_path is not None:
            staged_path.unlink(missing_ok=True)
    return name


def read_background(
    settings: AppearanceSettings, directory: Path, payload: bytes | None = None
) -> QPixmap:
    try:
        if payload is not None:
            return _background_pixmap(None, payload, 0, settings.blur_level)
        name = settings.background_image
        if re.fullmatch(r"background-[a-f0-9]{64}\.png", name):
            path = directory / "appearance" / name
            return _background_pixmap(path, None, path.stat().st_mtime_ns, settings.blur_level)
    except OSError, ValueError:
        pass
    return QPixmap()


@lru_cache(maxsize=1)
def _background_source(path: Path | None, payload: bytes | None, modified: int) -> Image.Image:
    if path is not None:
        return load_cover_image(path)
    assert payload is not None
    with Image.open(BytesIO(payload), formats=["PNG"]) as image:
        return image.copy()


@lru_cache(maxsize=1)
def _background_pixmap(
    path: Path | None, payload: bytes | None, modified: int, blur: int
) -> QPixmap:
    picture = _background_source(path, payload, modified)
    if blur:
        picture = picture.filter(ImageFilter.GaussianBlur(blur * 3.2))
    return QPixmap.fromImage(ImageQt.ImageQt(picture))


def draw_window_background(window: QWidget, color: QColor, image: QPixmap, veil: QColor) -> None:
    target = QRectF(window.rect())
    if target.isEmpty():
        return
    painter = QPainter(window)
    if not color.isValid():
        color = window.palette().window().color()
    painter.fillRect(target, color)
    if not image.isNull():
        scale = max(target.width() / image.width(), target.height() / image.height())
        width, height = target.width() / scale, target.height() / scale
        source = QRectF((image.width() - width) / 2, (image.height() - height) / 2, width, height)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawPixmap(target, image, source)
        if veil.alpha():
            painter.fillRect(target, veil)
    painter.end()


def background_veil(window: QWidget, strength: int) -> QColor:
    palette = window.palette()
    dark_text = palette.windowText().color().lightness() < 128
    target = "#ffffff" if dark_text else "#000000"
    color = QColor(blend(palette.window().color().name(), target, 0.65))
    color.setAlphaF(strength / 100)
    return color


def background_surface(color: QColor, opacity: int) -> QColor:
    color.setAlphaF(color.alphaF() * opacity / 100)
    return color


def background_css_color(color: str, opacity: int) -> str:
    fill = background_surface(QColor(color), opacity)
    return f"rgba({fill.red()}, {fill.green()}, {fill.blue()}, {fill.alpha()})"


def primary_background_opacity(level: int) -> int:
    return 45 + round(level * 0.55)


def content_background_opacity(level: int) -> int:
    return round(level * (0.50 + level / 200))


def window_surface_styles(window: QWidget, opacity: int) -> tuple[str, str, str]:
    """Apply alpha to main-window fills while retaining theme borders, assets and typography."""
    palette = window.palette()

    rgba = background_css_color
    primary_opacity = primary_background_opacity(opacity)
    content_opacity = content_background_opacity(opacity)

    surface = palette.window().color().name()
    field = palette.base().color().name()
    button = palette.button().color().name()
    accent = palette.highlight().color().name()
    border = palette.mid().color().name()
    if style := sakura_style():
        panel = blend(style.accent, "#ffffff", 0.84)
        bar = blend(style.accent, "#ffffff", 0.66)
        button = blend(style.accent, "#ffffff", 0.81)
        field = blend(style.accent, "#ffffff", 0.93)
        disabled = "#f5edf0"
    elif shoujo_enabled():
        panel, bar, field, button = "#fffafb", "#fce9ef", "#fffafd", "#fff0f5"
        accent, disabled = "#f4c6d6", "#f4eaee"
    elif minimal_black_enabled():
        panel, bar, disabled = field, surface, "#f4f4f4"
    else:
        panel, bar, disabled = surface, surface, button

    control_area = ("QFrame#sakuraSearch", "QFrame#sakuraFilters", "QWidget#sakuraPagination")
    controls = (
        *(
            f"{area} {control}"
            for area in control_area
            for control in ("QPushButton", "QToolButton", "QComboBox")
        ),
        "QWidget#inspectorActions > QPushButton",
    )

    def state(name: str) -> str:
        return ", ".join(f"{selector}:{name}" for selector in controls)

    control_border = ""
    if not (shoujo_enabled() or minimal_black_enabled()):
        # Native Windows button borders can otherwise cover the stylesheet fill.
        control_border = f"border: 1px solid {border}; border-radius: 4px; padding: 2px 5px;"

    panels = ", ".join((*control_area[:2], 'QFrame[themeInspector="true"]'))
    hover = blend(button, accent, 0.40)
    pressed = blend(button, accent, 0.75)
    state_opacity = 65 + round(opacity * 0.25)
    primary = ""
    if minimal_black_enabled():
        primary = f"""
        QFrame#sakuraSearch QPushButton#search_button:enabled {{
            background-color: {rgba("#151515", state_opacity)};
        }}
        QFrame#sakuraSearch QPushButton#search_button:hover {{
            background-color: {rgba("#383838", state_opacity)};
        }}
        QFrame#sakuraSearch QPushButton#search_button:pressed {{
            background-color: {rgba("#000000", state_opacity)};
        }}
        """
    body = f"""
        {panels} {{ background-color: {rgba(panel, primary_opacity)}; }}
        QWidget#sakuraPagination {{ background-color: {rgba(panel, content_opacity)}; }}
        QWidget#inspector_empty_panel {{ background-color: transparent; }}
        QLineEdit#search_field, QWidget#sakuraPagination QSpinBox {{
            background-color: {rgba(field, 26)};
        }}
        QWidget#sakuraPagination QSpinBox QLineEdit {{ background-color: transparent; }}
        {", ".join(controls)} {{ background-color: {rgba(button, 18)}; {control_border} }}
        {state("hover")} {{ background-color: {rgba(hover, state_opacity)}; }}
        {state("pressed")}, {state("checked")}, {state("on")} {{
            background-color: {rgba(pressed, state_opacity)};
        }}
        {state("disabled")} {{ background-color: {rgba(disabled, 14)}; }}
        {primary}
    """
    menu = f"QMenuBar {{ background-color: {rgba(bar, primary_opacity)}; }}"
    if not (shoujo_enabled() or minimal_black_enabled()):
        menu += """
        QMenuBar::item { background-color: transparent; }
        QMenuBar::item:selected, QMenuBar::item:pressed {
            background-color: palette(highlight); color: palette(highlighted-text);
        }
        """
    status_color = "#fcecf2" if shoujo_enabled() and not sakura_style() else bar
    status = f"QStatusBar {{ background-color: {rgba(status_color, content_opacity)}; }}"
    return body, menu, status


class AppearanceDialog(QDialog):
    def __init__(
        self,
        parent: QWidget,
        settings: AppSettings,
        *,
        preview: Callable[[bytes | None], None] | None = None,
        preview_background: Callable[[bytes | None], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self._original = settings.appearance.model_copy()
        self._original_color_mode = settings.theme
        self._preview = preview
        self._background_preview = preview_background or preview
        self._previewed = False
        self._background_payload: bytes | None = None
        self._image_name = ""
        self._background_preview_timer = QTimer(self)
        self._background_preview_timer.setSingleShot(True)
        self._background_preview_timer.setInterval(90)
        self._background_preview_timer.timeout.connect(self._preview_background)
        self.setWindowTitle(Translations["appearance.customize"].removesuffix("…"))
        self.setMinimumWidth(390)
        layout = QFormLayout(self)

        self.color_mode = color_mode_selector(self, settings.theme)
        self.color_mode.setObjectName("appearance_color_mode")
        self.color_mode.setEnabled(settings.interface_theme is InterfaceTheme.CLASSIC)
        layout.addRow(Translations["appearance.color_mode"], self.color_mode)
        color_mode_hint = QLabel(Translations["appearance.color_mode_hint"], self)
        color_mode_hint.setWordWrap(True)
        layout.addRow(color_mode_hint)

        self.font_family, self.font_color, self.font_points = add_font_rows(self, layout)
        background_panel = QWidget(self)
        background_layout = QFormLayout(background_panel)
        background_layout.setContentsMargins(0, 0, 0, 0)
        self.background_color = add_color_row(
            self, background_layout, "appearance.background_color"
        )
        self.background_color.textChanged.connect(self._schedule_background_preview)

        image_row = QHBoxLayout()
        self.image_label = QLabel(self)
        self.image_label.setWordWrap(True)
        browse = QPushButton(Translations["appearance.choose_image"], self)
        clear = QPushButton(Translations["appearance.clear_image"], self)
        browse.clicked.connect(self._choose_image)
        clear.clicked.connect(self._clear_image)
        image_row.addWidget(self.image_label, 1)
        image_row.addWidget(browse)
        image_row.addWidget(clear)
        background_layout.addRow(Translations["appearance.background_image"], image_row)

        self.ui_background_opacity = self._adjustment_row(
            background_layout, "appearance.ui_background_opacity", 100, suffix="%"
        )
        self.background_veil_strength = self._adjustment_row(
            background_layout, "appearance.background_veil", 100, suffix="%"
        )
        self.blur = self._adjustment_row(background_layout, "appearance.blur", 10)
        layout.addRow(background_panel)
        background_panel.setVisible(CUSTOM_BACKGROUND_ENABLED)

        self.preview_border_color = add_color_row(self, layout, "appearance.preview_border_color")
        self.preview_border_width = QSpinBox(self)
        self.preview_border_width.setRange(0, MAX_PREVIEW_BORDER_WIDTH)
        self.preview_border_width.setSuffix(" px")
        layout.addRow(Translations["appearance.preview_border_width"], self.preview_border_width)
        buttons = QHBoxLayout()
        reset = QPushButton(Translations["appearance.reset"], self)
        reset.setObjectName("appearance_reset")
        reset.clicked.connect(self._reset)
        confirm = QPushButton(Translations["appearance.confirm"], self)
        confirm.setObjectName("appearance_confirm")
        confirm.setDefault(True)
        confirm.clicked.connect(self.accept)
        apply = QPushButton(Translations["generic.apply_alt"], self)
        apply.setObjectName("appearance_apply")
        apply.clicked.connect(self._apply)
        cancel = QPushButton(Translations["generic.cancel"], self)
        cancel.clicked.connect(self.reject)
        buttons.addWidget(reset)
        buttons.addStretch(1)
        buttons.addWidget(confirm)
        buttons.addWidget(apply)
        buttons.addWidget(cancel)
        layout.addRow(buttons)
        self.finished.connect(self._restore_cancelled)
        self._load(settings.appearance)

    def _adjustment_row(
        self, layout: QFormLayout, key: str, maximum: int, *, suffix: str = ""
    ) -> QSlider:
        label = QLabel(Translations[key], self)
        hint = Translations[f"{key}_hint"]
        label.setToolTip(hint)
        slider = QSlider(Qt.Orientation.Horizontal, self)
        slider.setRange(0, maximum)
        slider.setAccessibleName(label.text())
        slider.setAccessibleDescription(hint)
        slider.setToolTip(hint)
        label.setBuddy(slider)
        value = QLabel(f"0{suffix}", self)
        value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        value.setMinimumWidth(value.fontMetrics().horizontalAdvance(f"{maximum}{suffix}"))
        slider.valueChanged.connect(lambda current: value.setText(f"{current}{suffix}"))
        slider.valueChanged.connect(self._schedule_background_preview)
        row = QHBoxLayout()
        row.addWidget(slider, 1)
        row.addWidget(value)
        layout.addRow(label, row)
        return slider

    def _load(self, settings: AppearanceSettings) -> None:
        family_index = self.font_family.findData(settings.font_family)
        if family_index < 0 and settings.font_family:
            self.font_family.addItem(settings.font_family, settings.font_family)
            family_index = self.font_family.count() - 1
        self.font_family.setCurrentIndex(max(0, family_index))
        self.font_color.setText(settings.font_color)
        self.font_points.setCurrentIndex(max(0, self.font_points.findData(settings.font_points)))
        self.background_color.setText(settings.background_color)
        self._background_payload = None
        self._image_name = settings.background_image
        label = "appearance.image_set" if self._image_name else "appearance.default"
        self.image_label.setText(Translations[label])
        self.ui_background_opacity.setValue(settings.ui_background_opacity)
        self.background_veil_strength.setValue(settings.background_veil_strength)
        self.blur.setValue(settings.blur_level)
        self.preview_border_color.setText(settings.preview_border_color)
        self.preview_border_width.setValue(settings.preview_border_width)

    def _choose_image(self) -> None:
        if not CUSTOM_BACKGROUND_ENABLED:
            return
        filename, _ = QFileDialog.getOpenFileName(
            self, Translations["appearance.choose_image"], "", Translations["cover.image_filter"]
        )
        if not filename:
            return
        window = self.parentWidget()
        aspect = (window.width() / max(1, window.height())) if window else 16 / 9
        source = Path(filename)
        crop = CoverCropDialog(source, self, background_aspect=max(0.2, min(5.0, aspect)))
        if crop.exec() and crop.payload is not None:
            self._background_payload = crop.payload
            self._image_name = ""
            self.image_label.setText(source.name)
            self._schedule_background_preview()

    def _clear_image(self) -> None:
        self._background_payload = None
        self._image_name = ""
        self.image_label.setText(Translations["appearance.default"])
        self._schedule_background_preview()

    def _reset(self) -> None:
        self._load(AppearanceSettings())
        self._schedule_background_preview()

    def _schedule_background_preview(self) -> None:
        if (
            CUSTOM_BACKGROUND_ENABLED
            and self._background_preview is not None
            and self.isVisible()
            and not self._background_preview_timer.isActive()
        ):
            self._background_preview_timer.start()

    def _background_draft(self) -> AppearanceSettings:
        if not CUSTOM_BACKGROUND_ENABLED:
            return self._settings.appearance
        return self._settings.appearance.model_copy(
            update={
                "background_color": self.background_color.text(),
                "background_image": self._image_name,
                "ui_background_opacity": self.ui_background_opacity.value(),
                "background_veil_strength": self.background_veil_strength.value(),
                "blur_level": self.blur.value(),
            }
        )

    def _preview_background(self) -> None:
        draft = self._background_draft()
        if not draft.background_color or re.fullmatch(r"#[0-9a-fA-F]{6}", draft.background_color):
            self._show_preview(draft, background_only=True)

    def _show_preview(self, draft: AppearanceSettings, *, background_only: bool = False) -> None:
        self._settings.appearance = draft
        self._previewed = True
        callback = self._background_preview if background_only else self._preview
        if callback is not None:
            callback(self._background_payload)

    def _draft(self) -> AppearanceSettings | None:
        font = self.font_color.text()
        draft = self._background_draft()
        border = self.preview_border_color.text() or DEFAULT_PREVIEW_BORDER_COLOR
        colors = (
            (font, draft.background_color, border) if CUSTOM_BACKGROUND_ENABLED else (font, border)
        )
        for color in colors:
            if not valid_appearance_color(color):
                QMessageBox.warning(self, self.windowTitle(), Translations["appearance.bad_color"])
                return None
        return draft.model_copy(
            update={
                "font_family": self.font_family.currentData(),
                "font_color": font,
                "font_points": self.font_points.currentData(),
                "preview_border_color": border,
                "preview_border_width": self.preview_border_width.value(),
            }
        )

    def _apply(self) -> None:
        draft = self._draft()
        if draft is not None:
            self._background_preview_timer.stop()
            self._settings.theme = self._color_mode()
            self._show_preview(draft)

    def _color_mode(self) -> Theme:
        if not self.color_mode.isEnabled():
            return self._original_color_mode
        mode = self.color_mode.currentData()
        return Theme.SYSTEM if mode is None else Theme(mode)

    @override
    def accept(self) -> None:
        draft = self._draft()
        if draft is None:
            return
        color_mode = self._color_mode()
        try:
            if self._background_payload is not None:
                draft.background_image = store_background(
                    self._background_payload, self._settings.loaded_from.parent
                )
            self._settings.model_copy(update={"appearance": draft, "theme": color_mode}).save()
        except ValueError, OSError:
            QMessageBox.warning(self, self.windowTitle(), Translations["appearance.save_error"])
            return
        self._background_preview_timer.stop()
        self._settings.appearance = draft
        self._settings.theme = color_mode
        if self._preview is not None:
            self._preview(None)
        super().accept()

    def _restore_cancelled(self, result: int) -> None:
        self._background_preview_timer.stop()
        if result == QDialog.DialogCode.Rejected and self._previewed:
            self._settings.appearance = self._original
            self._settings.theme = self._original_color_mode
            if self._preview is not None:
                self._preview(None)
