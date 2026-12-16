# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from typing import TYPE_CHECKING

from tagstudio.i18n.translations import Translations

if TYPE_CHECKING:
    from tagstudio.core.library.alchemy.library import Library
    from tagstudio.core.library.alchemy.models import TagColorGroup


def color_display_name(color: TagColorGroup) -> str:
    return Translations.get(f"color.preset.{color.namespace}.{color.slug}", color.name)


def color_namespace_display_name(library: Library, namespace: str) -> str:
    return Translations.get(f"color.palette.{namespace}") or library.get_namespace_name(namespace)
