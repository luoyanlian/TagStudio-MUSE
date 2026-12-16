# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from dataclasses import replace
from time import time
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QMenu,
    QMessageBox,
    QPushButton,
    QToolButton,
)
from sqlalchemy.exc import SQLAlchemyError

from tagstudio.core.library.alchemy.collections_new import batches, decide
from tagstudio.core.library.management import (
    FileRules,
    ManagementFilters,
    load_management,
    save_management,
)
from tagstudio.i18n.translations import Translations
from tagstudio.previews.file_renderer import legacy_thumbnail_cache_name, thumbnail_cache_name
from tagstudio.qt.controllers.file_rules_dialog import FileRulesDialog, confirm
from tagstudio.qt.controllers.intake_view import IntakePrompt, Manager, Reminder

if TYPE_CHECKING:
    from tagstudio.qt.qt_driver import QtDriver


class LibraryManagement(QObject):
    rules_changed = Signal()

    def __init__(self, driver: QtDriver):
        super().__init__(driver)
        self.driver = driver
        self.rules = FileRules()
        self.filters = ManagementFilters()
        self._actions = {}
        self._controls = {}
        self._force_prompt = False
        self._dismissed = None
        self._manager = None
        self._busy = False
        self._opening = None
        self._notice = None
        self._notice_timer = QTimer(self)
        self._notice_timer.setSingleShot(True)
        self._notice_timer.timeout.connect(self._show_notice)
        self._window = None
        self._open = False

    def bind(self, window) -> None:
        if self._window is window:
            return
        self._window = window
        for index, field in enumerate(("archive", "favorite"), start=1):
            button = QToolButton(window)
            button.setObjectName(field + "_filter")
            button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
            menu = QMenu(button)
            for value in ("hide", "only"):
                action = menu.addAction(Translations[f"management.{field}_{value}"])
                action.setCheckable(True)
                action.triggered.connect(
                    lambda checked, f=field, v=value: self.set_filter(f, v if checked else "all")
                )
                self._actions[field, value] = action
            button.setMenu(menu)
            self._controls[field] = button
            window.extra_input_layout.insertWidget(index, button)
        self.new_filter = QPushButton(window)
        self.new_filter.setCheckable(True)
        self.reminder = Reminder(window.pagination)
        window.pagination.add_center_widget(self.reminder)
        self.reminder.alert.clicked.connect(self._request_prompt)
        self.reminder.dismiss.clicked.connect(self._dismiss)
        QApplication.instance().applicationStateChanged.connect(self._focus_changed)
        self.new_filter.setObjectName("new_file_filter")
        self.new_filter.clicked.connect(self.show_manager)
        window.extra_input_layout.insertWidget(3, self.new_filter)
        self.clear_button = QPushButton(Translations["management.clear_results"], window.pagination)
        self.clear_button.setObjectName("clear_result_new_status")
        self.clear_button.clicked.connect(self.clear_results)
        window.pagination.add_result_action(self.clear_button)
        self.update_controls((0, 0, 0), 0)
        self.set_open(self._open)

    def set_open(self, opened: bool) -> None:
        self._open = opened
        if self._window is not None:
            for widget in (*self._controls.values(), self.new_filter, self.clear_button):
                widget.setVisible(opened)
        if not opened:
            self._notice_timer.stop()
            self._opening = None
            self._release()
            if self._manager is not None:
                self._manager.reject()

    def open(self, state: tuple[FileRules, ManagementFilters] | None = None) -> None:
        root = self.driver.lib.library_dir
        if state is None:
            state = (
                load_management(root, management_dir=self.driver.lib.management_dir)
                if root is not None
                else (FileRules(), ManagementFilters())
            )
        self.rules, self.filters = state
        self.driver.lib.management_rules = self.rules
        self.set_open(True)

    def update_controls(self, counts: tuple[int, int, int], new_results: int) -> None:
        if self._window is None:
            return
        for field, count in zip(("archive", "favorite"), counts[:2], strict=True):
            mode = getattr(self.filters, field)
            label = Translations[
                f"management.{field}" if mode == "all" else f"management.{field}_{mode}"
            ]
            self._controls[field].setText(f"{label} ({count:n})")
            for value in ("hide", "only"):
                self._actions[field, value].setChecked(mode == value)
        with QSignalBlocker(self.new_filter):
            self.new_filter.setChecked(self.filters.new_only)
        label = Translations.format("management.new_filter", count=counts[2])
        if self.filters.batch_id:
            label += " · " + Translations["intake.active"]
        self.new_filter.setText(label)
        state = self.driver.browsing_history.current
        label_key = "management.clear_results"
        if (state.query or "").strip():
            label_key = "management.clear_search_results"
        elif self.filters != ManagementFilters():
            label_key = "management.clear_filtered_results"
        self.clear_button.setText(Translations[label_key])
        self.clear_button.setEnabled(new_results > 0)

    def _save(self, rules: FileRules, filters: ManagementFilters) -> bool:
        root = self.driver.lib.library_dir
        if root is None:
            return False
        try:
            save_management(root, rules, filters, management_dir=self.driver.lib.management_dir)
        except (OSError, ValueError) as error:
            QMessageBox.warning(
                self.driver.main_window,
                Translations["management.title"],
                Translations.format("management.save_error", error=str(error)),
            )
            return False
        changed = self.rules != rules
        self.rules, self.filters = rules, filters
        self.driver.lib.management_rules = rules
        if changed:
            self.rules_changed.emit()
        return True

    def set_filter(self, field, value) -> None:
        if self.driver._search_timer.isActive():
            self.driver._submit_search()
        self._save(self.rules, self.filters.change(field, value))
        self.driver.refresh_management_view(reset_page=True)

    def set_new_filter(self, checked: bool) -> None:
        self.driver.connections.leave_scope()
        if self.driver._search_timer.isActive():
            self.driver._submit_search()
        self._save(self.rules, replace(self.filters, new_only=checked, batch_id=None))
        self.driver.refresh_management_view(reset_page=True)

    def edit_rules(self) -> None:
        driver = self.driver
        root, engine = driver.lib.library_dir, driver.lib.engine
        if root is None:
            return
        dialog = FileRulesDialog(
            driver.main_window, root, self.rules, management_dir=driver.lib.management_dir
        )
        if dialog.exec() == QDialog.DialogCode.Accepted and engine is driver.lib.engine:
            changed = self.rules != dialog.draft
            if self._save(dialog.draft, self.filters) and changed:
                driver.refresh_management_view(reset_page=True)
                driver.request_management_rescan()
        dialog.deleteLater()

    def purge_blacklist(self) -> None:
        driver = self.driver
        if driver.cache_maintenance_active:
            return
        root, engine, cache = driver.lib.library_dir, driver.lib.engine, driver.cache_manager
        if root is None or cache is None or self.rules.mode != "black":
            QMessageBox.information(
                driver.main_window,
                Translations["management.title"],
                Translations["management.no_purge"],
            )
            return
        entries = driver.lib.blacklisted_entries(self.rules)
        if not entries:
            QMessageBox.information(
                driver.main_window,
                Translations["management.title"],
                Translations["management.no_purge"],
            )
            return
        if not confirm(
            driver.main_window, Translations.format("management.purge_prompt", count=len(entries))
        ):
            return
        if engine is not driver.lib.engine:
            return
        eligible = dict(driver.lib.blacklisted_entries(self.rules))
        paths = [(entry_id, path) for entry_id, path in entries if eligible.get(entry_id) == path]
        if not paths:
            return
        ids = {entry_id for entry_id, _ in paths}
        try:
            covers = driver.lib.detach_blacklisted_covers(ids, self.rules)
        except Exception as error:
            QMessageBox.warning(
                driver.main_window,
                Translations["management.title"],
                Translations.format("management.save_error", error=str(error)),
            )
            return

        def clear_files() -> int:
            failures = 0
            for cover in covers:
                try:
                    cover.unlink(missing_ok=True)
                except OSError:
                    failures += 1
            return failures + cache.clear_for_entries(
                ids,
                {
                    key(root / path)
                    for _, path in paths
                    for key in (thumbnail_cache_name, legacy_thumbnail_cache_name)
                },
            )

        def show_result(failures: int) -> None:
            driver.refresh_management_view(reset_page=True)
            QMessageBox.information(
                driver.main_window,
                Translations["management.title"],
                Translations.format("management.purge_result", count=len(paths), failures=failures),
            )

        driver.run_cache_maintenance(
            Translations["management.purge_progress"], clear_files, show_result
        )

    def matching_new(self, *, probe: bool = False):
        state = self.driver.browsing_history.current.with_page_index(0)
        return self.driver.lib.search_library(
            state, None, filters=replace(self.filters, new_only=True), rules=self.rules, probe=probe
        )

    def clear_results(self) -> None:
        driver = self.driver
        if driver._search_timer.isActive():
            driver._submit_search()
        engine = driver.lib.engine
        ids = self.matching_new().ids
        if (
            ids
            and confirm(
                driver.main_window, Translations.format("management.clear_prompt", count=len(ids))
            )
            and driver.lib.engine is engine
        ):
            driver.lib.clear_new_status(ids)
            driver.connections.import_status_changed()
            driver.refresh_management_view()

    def _release(self):
        self._force_prompt = False
        self._dismissed = None
        if self._window is not None:
            self.reminder.hide()
        if self._notice is not None:
            self._notice.release()
            self._notice = None

    def _dismiss(self):
        self._dismissed = self._shown
        self.reminder.hide()

    def _request_prompt(self):
        self._force_prompt = True
        self._show_notice()

    def _focus_changed(self, state):
        if not self._open:
            return
        if state == Qt.ApplicationState.ApplicationActive:
            self._force_prompt = True
            self._notice_timer.start(100)

    def files_added(self, count: int, *, startup=False, background=False):
        if not self._open:
            return
        self._force_prompt |= startup or background or not self._active()
        if (count or startup or self._notice) and not self._notice_timer.isActive():
            self._notice_timer.start(180)

    def _active(self):
        return (
            QApplication.applicationState() == Qt.ApplicationState.ApplicationActive
            and not self._window.isMinimized()
        )

    def _show_notice(self):
        if not self._open or self._window is None or self._busy:
            return
        driver = self.driver
        engine = driver.lib.engine
        if engine is None:
            return
        try:
            records = batches(engine, pending=True)
        except SQLAlchemyError:
            self._window.status_bar.showMessage(Translations["intake.error"])
            self._notice_timer.start(2000)
            return
        if not records:
            self._release()
            return
        batch = records[0]
        if not self._active():
            self._force_prompt = True
            return
        if self._force_prompt or self._notice:
            if (
                QApplication.activeModalWidget()
                or QApplication.activePopupWidget()
                or driver.connections.notice_open
                or driver._manual_scan_token is not None
            ):
                self._notice_timer.start(250)
                return
            self.reminder.hide()
            if self._notice is None:
                name = driver._library_name(driver.lib.library_dir)
                self._notice = IntakePrompt(self._window, name)
                self._notice.chosen.connect(self._choose)
            self._notice.display(batch)
        else:
            self._shown = (batch.key, batch.count)
            self.reminder.setVisible(self._shown != self._dismissed)

    def _choose(self, action):
        if self._busy or self._notice is None:
            return
        self._busy = True
        try:
            batch = self._notice.batch
            stamp = time() if action == "manage" else None
            if not decide(self.driver.lib.engine, batch, action):
                self._notice.error.setText(Translations["intake.changed"])
                self._notice.error.show()
                self._notice_timer.start(0)
                return
            self._release()
            if action == "manage":
                self._enter(batch, stamp)
            elif action == "save":
                self.driver.refresh_management_view(preserve_previews=True)
        except SQLAlchemyError:
            if self._notice:
                self._notice.error.setText(Translations["intake.error"])
                self._notice.error.show()
            else:
                self._window.status_bar.showMessage(Translations["intake.error"])
        finally:
            self._busy = False

    def finish_open(self, success):
        request, self._opening = self._opening, None
        if not request or request[0] != self.filters.batch_id:
            return
        if not success:
            self.filters = request[2]
            return
        from tagstudio.core.library.alchemy.collections_new import mark_open

        try:
            mark_open(self.driver.lib.engine, request[0], request[1])
        except SQLAlchemyError:
            self._window.status_bar.showMessage(Translations["intake.error"])

    def _enter(self, batch, stamp):
        self.driver.connections.leave_scope()
        self._opening = batch.key, stamp, self.filters
        self.filters = replace(self.filters, new_only=True, batch_id=batch.key)
        try:
            self.driver.refresh_management_view(reset_page=True)
        except SQLAlchemyError:
            self.finish_open(success=False)
            raise

    def show_manager(self):
        self.new_filter.setChecked(self.filters.new_only)
        if self._manager or not self._open:
            return
        engine = self.driver.lib.engine
        try:
            records = batches(engine)
        except SQLAlchemyError:
            QMessageBox.warning(
                self._window, Translations["intake.manager"], Translations["intake.error"]
            )
            return
        dialog = Manager(self._window)
        self._manager = dialog
        dialog.populate(records)

        def selected(action, batch):
            if self._busy or engine is not self.driver.lib.engine:
                return
            stamp = time()
            self._busy = True
            try:
                if action in ("all", "exit"):
                    self.set_new_filter(action == "all")
                    dialog.accept()
                    return
                if action == "clear" and (
                    not confirm(dialog, Translations["intake.confirm"])
                    or engine is not self.driver.lib.engine
                ):
                    return
                if not decide(engine, batch, action):
                    QMessageBox.information(
                        dialog, Translations["intake.manager"], Translations["intake.changed"]
                    )
                elif action == "open":
                    self._enter(batch, stamp)
                    dialog.accept()
                    return
                else:
                    if self.filters.batch_id == batch.key:
                        self.filters = replace(self.filters, batch_id=None, new_only=False)
                    self.driver.connections.import_status_changed()
                    self.driver.refresh_management_view()
                dialog.populate(batches(engine))
            except SQLAlchemyError:
                QMessageBox.warning(
                    dialog, Translations["intake.manager"], Translations["intake.error"]
                )
            finally:
                self._busy = False

        def finish(_):
            self._manager = None
            dialog.deleteLater()

        dialog.chosen.connect(selected)
        dialog.finished.connect(finish)
        dialog.open()
