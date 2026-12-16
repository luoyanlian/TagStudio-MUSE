# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Shared visual settings for Qt widgets and TagStudio's painted components."""

import gc
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import override
from weakref import WeakKeyDictionary, WeakSet

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QGuiApplication,
    QIcon,
    QPalette,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QMainWindow,
    QMenu,
    QMenuBar,
    QPushButton,
    QToolButton,
    QWidget,
)
from shiboken6 import isValid

from tagstudio.core.enums import Theme
from tagstudio.qt.app_settings import AppearanceSettings, InterfaceTheme
from tagstudio.qt.views.styles.palette import Palette
from tagstudio.qt.window_sizing import fit_window_content

RESOURCES = Path(__file__).resolve().parents[1] / "resources"
SHOUJO_ASSETS = RESOURCES / "themes" / "shoujo"
SAKURA_ASSETS = RESOURCES / "themes" / "sakura"
MINIMAL_BLACK_ASSETS = RESOURCES / "themes" / "minimal-black"
THEME_ICONS = {
    InterfaceTheme.SHOUJO: SHOUJO_ASSETS / "sakura.svg",
    InterfaceTheme.SHOUJO_2: SAKURA_ASSETS / "flower.ico",
    InterfaceTheme.MINIMAL_BLACK: MINIMAL_BLACK_ASSETS / "tag.svg",
}
FONT_FILENAME = "MaoKenTangYuan-beta0.12-20210702.ttf"
SYSTEM_FONT = "system"
_default_families: WeakKeyDictionary[QApplication, str] = WeakKeyDictionary()
_sakura_styles: WeakKeyDictionary[QApplication, SakuraStyle] = WeakKeyDictionary()


@contextmanager
def _defer_automatic_collection() -> Iterator[None]:
    # Qt sends Python events while iterating its widget pointers. A collection in
    # these callbacks can destroy a cyclic widget before Qt reaches that pointer.
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


@dataclass(frozen=True)
class SakuraStyle:
    accent: str = "#F7C7CF"
    ink: str = "#392531"
    lavender: str = "#DEC8EF"


SAKURA_STYLE = SakuraStyle()


def shoujo_enabled() -> bool:
    app = QApplication.instance()
    return isinstance(app, QApplication) and app.property("tagstudioShoujo") is True


def minimal_black_enabled() -> bool:
    app = QApplication.instance()
    return isinstance(app, QApplication) and app.property("tagstudioMinimalBlack") is True


def sakura_style() -> SakuraStyle | None:
    app = QApplication.instance()
    return _sakura_styles.get(app) if isinstance(app, QApplication) else None


def blend(color: str, other: str, weight: float) -> str:
    base, target = QColor(color), QColor(other)
    return QColor(
        round(base.red() * (1 - weight) + target.red() * weight),
        round(base.green() * (1 - weight) + target.green() * weight),
        round(base.blue() * (1 - weight) + target.blue() * weight),
    ).name()


def bundled_font_family() -> str:
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        return ""
    if app not in _default_families:
        ident = QFontDatabase.addApplicationFont(str(RESOURCES / "fonts" / FONT_FILENAME))
        families = QFontDatabase.applicationFontFamilies(ident) if ident >= 0 else []
        _default_families[app] = families[0] if families else ""
    return _default_families[app]


def interface_font(settings: AppearanceSettings, base_font: QFont) -> QFont:
    """Allow Qt to shape mixed scripts with platform glyph fallback and one paint color."""
    font = QFont(base_font)
    system = QFontDatabase.systemFont(QFontDatabase.SystemFont.GeneralFont).family()
    selected = settings.font_family
    if not selected:
        selected = bundled_font_family()
    elif selected == SYSTEM_FONT or selected not in QFontDatabase.families():
        selected = system
    font.setFamilies(list(dict.fromkeys(family for family in (selected, system) if family)))
    if settings.font_points:
        font.setPointSize(settings.font_points)
    return font


@lru_cache(maxsize=1)
def _stylesheet() -> str:
    return (
        (SHOUJO_ASSETS / "widgets.qss")
        .read_text(encoding="utf-8")
        .replace("@assets", SHOUJO_ASSETS.as_posix())
    )


@lru_cache(maxsize=1)
def _sakura_stylesheet() -> str:
    return (SAKURA_ASSETS / "widgets.qss").read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def _minimal_black_stylesheet() -> str:
    return (
        (MINIMAL_BLACK_ASSETS / "widgets.qss")
        .read_text(encoding="utf-8")
        .replace("@assets", MINIMAL_BLACK_ASSETS.as_posix())
    )


def _style_sheet_for(style: SakuraStyle) -> str:
    colors = {
        "accent": style.accent,
        "light": blend(style.accent, "#ffffff", 0.66),
        "paper": blend(style.accent, "#ffffff", 0.84),
        "surface": blend(style.accent, "#ffffff", 0.93),
        "edge": blend(style.accent, "#9f4a68", 0.27),
        "strong": blend(style.accent, "#8c3b58", 0.44),
        "lavender": style.lavender,
        "assets": SAKURA_ASSETS.as_posix(),
    }
    return _stylesheet() + _sakura_stylesheet().format_map(colors)


def _dropdown_anchor(popup: QWidget, owner: QWidget) -> QRect | None:
    if isinstance(owner, QComboBox) and owner.view().window() is popup:
        return owner.rect()
    if isinstance(popup, QMenu):
        if isinstance(owner, (QPushButton, QToolButton)) and owner.menu() is popup:
            return owner.rect()
        if isinstance(owner, QMenuBar) and popup.menuAction() in owner.actions():
            return owner.actionGeometry(popup.menuAction())
    return None


def _position_dropdown(popup: QWidget) -> None:
    owner = popup.parentWidget()
    if owner is None or (anchor := _dropdown_anchor(popup, owner)) is None:
        return
    if not anchor.isValid():
        return

    # Both widget coordinates and QScreen geometries are in Qt logical pixels.
    anchor.moveTopLeft(owner.mapToGlobal(anchor.topLeft()))
    screen = QGuiApplication.screenAt(anchor.center()) or owner.screen()
    if screen is None:
        return
    available = screen.availableGeometry()
    frame = popup.frameGeometry()
    if frame.width() > available.width() or frame.height() > available.height():
        decorations = frame.size() - popup.size()
        popup.resize(popup.size().boundedTo(available.size() - decorations))
        frame = popup.frameGeometry()

    # Qt's menu-style combos center the selected item over the control. Native
    # list-style combos may also overlap by a pixel or adjust at the screen edge.
    below = anchor.bottom() + 1
    above = anchor.top() - frame.height()
    if below + frame.height() <= available.bottom() + 1:
        y = below
    elif (
        above >= available.top() or anchor.top() - available.top() > available.bottom() + 1 - below
    ):
        y = above
    else:
        y = below
    x = anchor.right() + 1 - frame.width() if owner.isRightToLeft() else anchor.left()
    target = QPoint(
        max(available.left(), min(x, available.right() + 1 - frame.width())),
        max(available.top(), min(y, available.bottom() + 1 - frame.height())),
    )
    if target != frame.topLeft():
        popup.move(target)


class ThemeController(QObject):
    def __init__(self, app: QApplication):
        super().__init__(app)
        self.app = app
        self.classic_scheme = app.styleHints().colorScheme()
        self.classic_mode = Theme.SYSTEM
        self.classic_palette = QPalette(app.palette())
        self._theme_base_palette = QPalette(self.classic_palette)
        self.classic_font = QFont(app.font())
        self.classic_icon = app.windowIcon()
        self.classic_style = app.styleSheet()
        self.native_dialogs = not app.testAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs)
        self.popup_effects = {
            effect: app.isEffectEnabled(effect)
            for effect in (
                Qt.UIEffect.UI_AnimateMenu,
                Qt.UIEffect.UI_FadeMenu,
                Qt.UIEffect.UI_AnimateCombo,
            )
        }
        self.current_icon = self.classic_icon
        self._theme_widgets: WeakSet[QWidget] = WeakSet()
        self._applying_styles = False
        self.app.installEventFilter(self)

    def apply(
        self,
        theme: InterfaceTheme,
        appearance: AppearanceSettings,
        *,
        classic_mode: Theme | None = None,
    ) -> None:
        from tagstudio.qt.theme_widgets import style_theme_popup

        style = SAKURA_STYLE if theme is InterfaceTheme.SHOUJO_2 else None
        use_shoujo = theme.is_shoujo
        use_minimal = theme is InterfaceTheme.MINIMAL_BLACK
        if classic_mode is not None:
            self.classic_mode = classic_mode
        if style is None:
            _sakura_styles.pop(self.app, None)
        else:
            _sakura_styles[self.app] = style
        sheet = self.classic_style
        if style:
            sheet = _style_sheet_for(style)
        elif use_shoujo:
            sheet = _stylesheet()
        elif use_minimal:
            sheet = _minimal_black_stylesheet()
        self._applying_styles = True
        try:
            with _defer_automatic_collection():
                self.app.setProperty("tagstudioShoujo", use_shoujo)
                self.app.setProperty("tagstudioMinimalBlack", use_minimal)
                themed = use_shoujo or use_minimal
                scheme = (
                    Qt.ColorScheme.Light
                    if themed
                    else {
                        Theme.LIGHT: Qt.ColorScheme.Light,
                        Theme.DARK: Qt.ColorScheme.Dark,
                        Theme.SYSTEM: self.classic_scheme,
                    }[self.classic_mode]
                )
                self.app.styleHints().setColorScheme(scheme)
                if themed or self.classic_mode is not Theme.SYSTEM:
                    # An explicit palette can otherwise mask the color-scheme notification.
                    self.app.setPalette(QPalette())
                    self._theme_base_palette = QPalette(self.app.palette())
                    if not themed and self.classic_mode is Theme.DARK:
                        self._ensure_dark_palette(self._theme_base_palette)
                else:
                    self._theme_base_palette = QPalette(self.classic_palette)
                self.app.setAttribute(
                    Qt.ApplicationAttribute.AA_DontUseNativeDialogs,
                    not self.native_dialogs or (sys.platform != "win32" and use_shoujo),
                )
                # Disable Qt's temporary rectangular menu frame for custom popups.
                for effect, enabled in self.popup_effects.items():
                    self.app.setEffectEnabled(effect, style is None and not use_minimal and enabled)
                self.app.setStyleSheet(sheet)
                icon_path = THEME_ICONS.get(theme)
                icon = QIcon(str(icon_path)) if icon_path else QIcon()
                self.current_icon = self.classic_icon if icon.isNull() else icon
                self.app.setWindowIcon(self.current_icon)
                self.apply_typography(appearance)
        finally:
            self._applying_styles = False
        # Qt's process-wide widget snapshot can include unrelated or dying widgets.
        # The event filter registers the windows and widgets that use our theme hooks.
        for widget in tuple(self._theme_widgets):
            if not isValid(widget):
                continue
            if use_shoujo and widget.isWindow() and widget.isVisible():
                self._decorate_window(widget)
            refresh = getattr(widget, "refresh_interface_theme", None)
            if callable(refresh):
                refresh()
            if isValid(widget) and widget.isWindow():
                style_theme_popup(widget)
                if widget.isVisible():
                    self._refresh_window(widget)

    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        kind = event.type()
        if kind in (QEvent.Type.Move, QEvent.Type.Show) and (
            not self._applying_styles
            and isinstance(watched, QWidget)
            and watched.windowType() == Qt.WindowType.Popup
            and (kind == QEvent.Type.Show or not watched.isVisible())
        ):
            _position_dropdown(watched)
        if kind not in (
            QEvent.Type.ParentChange,
            QEvent.Type.Polish,
            QEvent.Type.PolishRequest,
            QEvent.Type.Resize,
            QEvent.Type.Show,
            QEvent.Type.StyleChange,
        ) or not isinstance(watched, QWidget):
            return False
        window = watched.isWindow()
        if window or callable(getattr(type(watched), "refresh_interface_theme", None)):
            self._theme_widgets.add(watched)
        if window and not self._applying_styles:
            if kind in (QEvent.Type.Show, QEvent.Type.Resize):
                from tagstudio.qt.theme_widgets import style_theme_popup

                style_theme_popup(watched, decorate=kind == QEvent.Type.Show)
            if kind == QEvent.Type.Show:
                if shoujo_enabled():
                    self._decorate_window(watched)
                fit_window_content(watched)
                self._refresh_window(watched)
        return False

    def _refresh_window(self, widget: QWidget) -> None:
        if (
            widget.property("tagstudioFixedAppearance")
            or isinstance(widget, QMenu)
            or widget.windowType()
            in (
                Qt.WindowType.Popup,
                Qt.WindowType.ToolTip,
            )
        ):
            return
        widget.setWindowIcon(self.current_icon)
        style = sakura_style()
        use_minimal = minimal_black_enabled()
        if style is None and not use_minimal and not widget.property("tagstudioCaption"):
            return
        from tagstudio.qt.theme_widgets import set_window_caption

        if set_window_caption(widget, style, minimal_black=use_minimal):
            widget.setProperty("tagstudioCaption", style is not None or use_minimal)

    @staticmethod
    def _decorate_window(widget: QWidget) -> None:
        if (
            not widget.isWindow()
            or not widget.windowTitle()
            or isinstance(widget, QMainWindow)
            or widget.property("themeOwnTitle")
        ):
            return
        if not isinstance(widget, QDialog) and not type(widget).__module__.startswith(
            "tagstudio.qt."
        ):
            return
        if not (layout := widget.layout()) or layout.menuBar() is not None:
            return

        from tagstudio.qt.theme_widgets import RibbonHeading

        widget.setProperty("tagstudioWindow", "true")
        heading = RibbonHeading(widget.windowTitle(), widget)
        heading.setToolTip(widget.windowTitle())
        widget.windowTitleChanged.connect(heading.setToolTip)
        widget.windowTitleChanged.connect(heading.setText)
        layout.setMenuBar(heading)

    @staticmethod
    def _ensure_dark_palette(palette: QPalette) -> None:
        if palette.window().color().lightness() < 128:
            return
        # A platform plugin can accept the request without furnishing a dark palette.
        for role, color in {
            QPalette.ColorRole.Window: "#303030",
            QPalette.ColorRole.Base: "#202020",
            QPalette.ColorRole.AlternateBase: "#383838",
            QPalette.ColorRole.Button: "#383838",
            QPalette.ColorRole.WindowText: "#f4f4f4",
            QPalette.ColorRole.Text: "#f4f4f4",
            QPalette.ColorRole.ButtonText: "#f4f4f4",
            QPalette.ColorRole.ToolTipBase: "#303030",
            QPalette.ColorRole.ToolTipText: "#f4f4f4",
            QPalette.ColorRole.PlaceholderText: "#aaaaaa",
            QPalette.ColorRole.Link: "#87baff",
            QPalette.ColorRole.Light: "#535353",
            QPalette.ColorRole.Midlight: "#464646",
            QPalette.ColorRole.Mid: "#5c5c5c",
            QPalette.ColorRole.Dark: "#1c1c1c",
            QPalette.ColorRole.Shadow: "#141414",
        }.items():
            palette.setColor(role, QColor(color))
        for role in (
            QPalette.ColorRole.WindowText,
            QPalette.ColorRole.Text,
            QPalette.ColorRole.ButtonText,
        ):
            palette.setColor(QPalette.ColorGroup.Disabled, role, QColor("#898989"))

    def apply_typography(self, appearance: AppearanceSettings) -> None:
        palette = QPalette(self._theme_base_palette)
        if shoujo_enabled():
            for role, color in {
                QPalette.ColorRole.Window: "#fff5f7",
                QPalette.ColorRole.Base: "#fffdfb",
                QPalette.ColorRole.AlternateBase: "#fff4f7",
                QPalette.ColorRole.WindowText: "#533747",
                QPalette.ColorRole.Text: "#533747",
                QPalette.ColorRole.ButtonText: "#533747",
                QPalette.ColorRole.Button: "#fff0f4",
                QPalette.ColorRole.Highlight: "#b080d0",
                QPalette.ColorRole.HighlightedText: "#ffffff",
                QPalette.ColorRole.PlaceholderText: "#8b6479",
                QPalette.ColorRole.Link: "#845092",
                QPalette.ColorRole.ToolTipBase: "#fff5f7",
                QPalette.ColorRole.ToolTipText: "#533747",
            }.items():
                palette.setColor(role, QColor(color))
            for role in (
                QPalette.ColorRole.WindowText,
                QPalette.ColorRole.Text,
                QPalette.ColorRole.ButtonText,
            ):
                palette.setColor(QPalette.ColorGroup.Disabled, role, QColor("#9a8390"))
        if style := sakura_style():
            for role, color in {
                QPalette.ColorRole.Window: blend(style.accent, "#ffffff", 0.77),
                QPalette.ColorRole.Base: blend(style.accent, "#ffffff", 0.93),
                QPalette.ColorRole.AlternateBase: blend(style.accent, "#ffffff", 0.85),
                QPalette.ColorRole.WindowText: style.ink,
                QPalette.ColorRole.Text: style.ink,
                QPalette.ColorRole.ButtonText: style.ink,
                QPalette.ColorRole.Button: blend(style.accent, "#ffffff", 0.48),
                QPalette.ColorRole.Highlight: style.accent,
                QPalette.ColorRole.HighlightedText: style.ink,
                QPalette.ColorRole.PlaceholderText: blend(style.ink, "#ffffff", 0.44),
                QPalette.ColorRole.ToolTipBase: blend(style.accent, "#ffffff", 0.77),
                QPalette.ColorRole.ToolTipText: style.ink,
            }.items():
                palette.setColor(role, QColor(color))
        if minimal_black_enabled():
            for role, color in {
                QPalette.ColorRole.Window: "#fafafa",
                QPalette.ColorRole.Base: "#ffffff",
                QPalette.ColorRole.AlternateBase: "#f2f2f2",
                QPalette.ColorRole.WindowText: "#151515",
                QPalette.ColorRole.Text: "#151515",
                QPalette.ColorRole.ButtonText: "#151515",
                QPalette.ColorRole.Button: "#f2f2f2",
                QPalette.ColorRole.Highlight: "#e6e6e6",
                QPalette.ColorRole.HighlightedText: "#151515",
                QPalette.ColorRole.PlaceholderText: "#696969",
                QPalette.ColorRole.Link: "#414141",
                QPalette.ColorRole.ToolTipBase: "#ffffff",
                QPalette.ColorRole.ToolTipText: "#151515",
            }.items():
                palette.setColor(role, QColor(color))
            for role in (
                QPalette.ColorRole.WindowText,
                QPalette.ColorRole.Text,
                QPalette.ColorRole.ButtonText,
            ):
                palette.setColor(QPalette.ColorGroup.Disabled, role, QColor("#777777"))
        selected_color = QColor(appearance.font_color)
        if selected_color.isValid():
            for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
                for role in (
                    QPalette.ColorRole.WindowText,
                    QPalette.ColorRole.Text,
                    QPalette.ColorRole.ButtonText,
                    QPalette.ColorRole.ToolTipText,
                ):
                    palette.setColor(group, role, selected_color)
        Palette.set_palette(palette)
        with _defer_automatic_collection():
            self.app.setPalette(palette)
            self.app.setFont(interface_font(appearance, self.classic_font))
