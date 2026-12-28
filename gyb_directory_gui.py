"""Organization inventory page. The parent controller owns login and network I/O."""

from __future__ import annotations

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QFileDialog, QHBoxLayout, QLineEdit,
    QMessageBox, QTableWidget, QTableWidgetItem, QWidget,
)

import gyb_ui_theme as ui
from gyb_directory import valid_email, write_directory_csv


def _enabled(user: dict) -> bool:
    return not (user.get("suspended") or user.get("archived"))


def _status(user: dict) -> str:
    return "、".join(text for key, text in (("suspended", "停用"), ("archived", "归档"))
                    if user.get(key)) or "启用"


def _roles(user: dict) -> str:
    return "、".join(role for key, role in (("admin", "超级管理员"), ("delegated_admin", "委派管理员"))
                    if user.get(key)) or "普通用户"


class DirectoryPage(QWidget):
    fetch = Signal(str, bool)
    cancel = Signal()
    selected = Signal(list)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.users = []
        self._rows = {}
        self._busy = False
        layout = ui.page_layout(self)
        self.fetch_button = ui.button("获取组织邮箱", "primary", "refresh")
        self.fetch_button.clicked.connect(
            lambda: self.fetch.emit(self.admin_email(), self.profiles.isChecked()))
        self.cancel_button = ui.button("取消查询", "danger", "close")
        self.cancel_button.clicked.connect(self._cancel)
        layout.addLayout(ui.page_heading(
            "组织通讯录", "使用 Workspace 无密钥只读授权，查询组织内所有域的用户。",
            self.cancel_button, self.fetch_button))

        info_card, info = ui.card()
        layout.addWidget(info_card)
        fields = QHBoxLayout()
        fields.setSpacing(12)
        label = ui.label("管理员邮箱", "fieldLabel")
        self.admin = QLineEdit()
        label.setBuddy(self.admin)
        self.admin.setPlaceholderText("admin@example.com")
        fields.addWidget(label)
        fields.addWidget(self.admin, 1)
        self.profiles = QCheckBox("同时查询邮件数和会话数")
        self.profiles.setToolTip("逐个查询 Gmail，每个邮箱需额外请求一次。可随时停止查询。")
        fields.addWidget(self.profiles)
        info.addLayout(fields)
        self.admin_hint = ui.WrappedLabel(role="message")
        info.addWidget(self.admin_hint)
        self.status = ui.WrappedLabel(
            "首次查询前，请在「账号与授权」页用操作者账号完成授权。")
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        info.addWidget(self.status)

        inventory_card, inventory = ui.card()
        layout.addWidget(inventory_card, 1)
        tools = QHBoxLayout()
        tools.setSpacing(12)
        tools.addWidget(ui.label("邮箱清单", "cardTitle"))
        self.search = QLineEdit()
        self.search.setAccessibleName("搜索组织邮箱")
        search_icon = self.search.addAction(
            ui.icon("search", ui.MUTED), QLineEdit.ActionPosition.LeadingPosition)
        search_icon.triggered.connect(self.search.setFocus)
        self.search.setPlaceholderText("搜索邮箱、姓名、组织单位或别名")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter)
        tools.addWidget(self.search, 1)
        self.state = ui.ComboBox()
        self.state.setAccessibleName("邮箱状态")
        self.state.addItems(["全部状态", "启用", "停用", "归档"])
        self.state.currentIndexChanged.connect(self._filter)
        tools.addWidget(self.state)
        self.csv = ui.button("导出全部 CSV", icon="download")
        self.csv.setToolTip("导出全部组织邮箱，不受筛选和勾选影响")
        self.csv.clicked.connect(self._export)
        tools.addWidget(self.csv)
        inventory.addLayout(tools)

        selects = QHBoxLayout()
        selects.setSpacing(4)
        self.count = ui.label("", "fieldLabel")
        selects.addWidget(self.count, 1)
        self._select_buttons = {}
        for text, mode in (("全选", "all"), ("反选", "invert"), ("仅启用", "enabled"),
                           ("清空勾选", "clear")):
            button = ui.button(text, "ghost")
            button.setToolTip("清空全部勾选" if mode == "clear" else "仅作用于当前筛选结果")
            button.clicked.connect(lambda checked=False, m=mode: self._select(m))
            self._select_buttons[mode] = button
            selects.addWidget(button)
        inventory.addLayout(selects)

        headers = ["邮箱", "姓名", "状态", "邮件封数", "会话数", "组织单位", "账号角色",
                   "创建时间", "最后登录时间", "别名", "查询失败原因"]
        self.table = QTableWidget(0, len(headers))
        ui.setup_table(self.table)
        self.table.setAccessibleName("组织邮箱清单")
        # Highlight the current row for reading. Only checkboxes feed the batch.
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setHorizontalHeaderLabels(headers)
        self.table.horizontalHeader().setDefaultAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        for column, width in enumerate((236, 112, 104, 100, 92, 144, 120, 212, 212, 260, 260)):
            self.table.setColumnWidth(column, width)
        self.table.itemChanged.connect(self._update_count)
        self.table.setMinimumHeight(180)
        inventory.addWidget(self.table, 1)

        self.empty_button = ui.button("", icon="users")
        self.admin.textChanged.connect(self._update_query_controls)
        self.empty_button.clicked.connect(self._begin_query)
        self.empty = ui.empty_state("users", "获取邮箱名单后，可在这里筛选用户并加入批量导出。",
                                    self.empty_button)
        reset = ui.button("清除筛选", icon="filter")
        reset.clicked.connect(self._reset_filters)
        self.no_results = ui.empty_state("search", "没有符合当前筛选条件的邮箱。", reset)
        inventory.addWidget(self.empty, 1)
        inventory.addWidget(self.no_results, 1)

        footer = QHBoxLayout()
        self.selection_note = ui.WrappedLabel(role="message")
        footer.addWidget(self.selection_note, 1)
        self.send = ui.button("加入批量导出", "primary", "plus")
        self.send.clicked.connect(lambda: self.selected.emit(self._checked()))
        footer.addWidget(self.send)
        inventory.addLayout(footer)
        self.set_busy(False)

    def _update_query_controls(self) -> None:
        email = self.admin_email()
        valid = valid_email(email)
        self.fetch_button.setEnabled(valid and not self._busy)
        self.fetch_button.setText("正在查询…" if self._busy else "获取组织邮箱")
        action = self.fetch_button.text()
        hint = ""
        if not valid and not self._busy:
            action = "更正管理员邮箱" if email else "填写管理员邮箱"
            hint = ("邮箱格式有误，请输入完整地址，例如 admin@example.com。"
                    if email else "请填写有权读取组织用户清单的管理员邮箱。")
        self.empty_button.setText(action)
        self.admin_hint.setText(hint)
        self.admin_hint.setVisible(bool(hint))
        ui.set_state(self.admin_hint, "warn" if email and hint else "")
        self.admin.setAccessibleDescription(hint)

    def _begin_query(self) -> None:
        if self.fetch_button.isEnabled():
            self.fetch_button.click()
        else:
            self.admin.setFocus()

    def _reset_filters(self) -> None:
        with QSignalBlocker(self.state):
            self.state.setCurrentIndex(0)
        # Let QLineEdit update its own clear button and trigger a single filter pass.
        if self.search.text():
            self.search.clear()
        else:
            self._filter()
        self.search.setFocus()

    def admin_email(self) -> str:
        return self.admin.text().strip()

    def set_admin(self, email: str) -> None:
        self.admin.setText(email)

    def set_status(self, text: str) -> None:
        self.status.setText(text)

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        for widget in (self.admin, self.profiles, self.empty_button):
            widget.setEnabled(not busy)
        self._update_query_controls()
        self.cancel_button.setVisible(busy)
        self.cancel_button.setEnabled(busy)
        self._update_count()

    def _cancel(self) -> None:
        self.cancel_button.setEnabled(False)
        self.set_status("正在停止查询，已获取的信息将保留。")
        self.cancel.emit()

    def set_users(self, users: list[dict]) -> None:
        self.users = [dict(user) for user in users]
        self._rows = {user["email"]: row for row, user in enumerate(self.users)}
        with QSignalBlocker(self.table):
            self.table.clearSelection()
            self.table.setRowCount(len(self.users))
            for row, user in enumerate(self.users):
                fields = (user["email"], user.get("name", ""), _status(user), "", "",
                          user.get("ou", ""), _roles(user), user.get("created", ""),
                          user.get("last_login", ""), "; ".join(user.get("aliases", [])), "")
                for column, value in enumerate(fields):
                    item = QTableWidgetItem(value)
                    item.setToolTip(value)
                    if column == 0:
                        item.setCheckState(Qt.CheckState.Unchecked)
                    elif column == 2:
                        item.setForeground(QColor(ui.SUCCESS if _enabled(user) else ui.AMBER_TEXT))
                    self.table.setItem(row, column, item)
                self._show_profile(row, user)
        self._filter()

    def set_profile(self, email, messages, threads, error) -> None:
        row = self._rows.get(email)
        if row is None:
            return
        user = self.users[row]
        user.update(messages=messages, threads=threads, error=error)
        with QSignalBlocker(self.table):
            self._show_profile(row, user)

    def _show_profile(self, row, user) -> None:
        error = user.get("error") or ""
        for column, key in ((3, "messages"), (4, "threads")):
            item = self.table.item(row, column)
            value = user.get(key)
            item.setText("查询失败" if error else "—" if value is None else f"{value:,}")
            item.setForeground(QColor(ui.DANGER if error else ui.TEXT))
            item.setToolTip(error)
        self.table.item(row, 10).setText(error)
        self.table.item(row, 10).setToolTip(error)

    def _filter(self) -> None:
        needle = self.search.text().strip().casefold()
        state = self.state.currentIndex()
        for row, user in enumerate(self.users):
            match = (True, _enabled(user), user.get("suspended"), user.get("archived"))[state]
            text = " ".join((user["email"], user.get("name", ""), user.get("ou", ""),
                             *user.get("aliases", [])))
            self.table.setRowHidden(row, not match or needle not in text.casefold())
        self._update_count()

    def _select(self, mode: str) -> None:
        with QSignalBlocker(self.table):
            for row, user in enumerate(self.users):
                if mode != "clear" and self.table.isRowHidden(row):
                    continue
                item = self.table.item(row, 0)
                check = (mode == "all" or (mode == "enabled" and _enabled(user))
                         or (mode == "invert" and item.checkState() != Qt.CheckState.Checked))
                item.setCheckState(Qt.CheckState.Checked if check else Qt.CheckState.Unchecked)
        self._update_count()

    def _checked(self) -> list[str]:
        return [user["email"] for row, user in enumerate(self.users)
                if self.table.item(row, 0).checkState() == Qt.CheckState.Checked]

    def _update_count(self) -> None:
        total = len(self.users)
        visible = sum(not self.table.isRowHidden(row) for row in range(total))
        checked = self._checked()
        count = len(checked)
        hidden = (sum(self.table.isRowHidden(self._rows[email]) for email in checked)
                  if visible < total else 0)
        self.count.setText(f"显示 {visible:,} / {total:,}   ·   已勾选 {count:,}")
        self.selection_note.setText(
            f"将加入全部 {count:,} 个已勾选邮箱，其中 {hidden:,} 个不在当前筛选结果中。"
            if hidden else "仅勾选的邮箱会加入批量导出。切换筛选条件会保留勾选。")
        ui.set_state(self.selection_note, "warn" if hidden else "")
        self.table.setVisible(visible > 0)
        self.empty.setVisible(total == 0)
        self.no_results.setVisible(total > 0 and visible == 0)
        for mode, button in self._select_buttons.items():
            button.setEnabled(count > 0 if mode == "clear" else visible > 0)
        self.csv.setEnabled(total > 0)
        self.send.setEnabled(count > 0 and not self._busy)

    def _export(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "导出组织邮箱清单", "组织邮箱.csv", "CSV 文件 (*.csv)")
        if path:
            try:
                write_directory_csv(path, self.users)
            except OSError:
                QMessageBox.warning(self, "导出失败", "请检查文件是否被占用，或尝试其他保存目录。")
            else:
                self.set_status(f"已导出 {len(self.users)} 个邮箱的清单到 {path}")
