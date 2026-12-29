"""Exported-accounts page: local statistics and safe deletion."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QFileDialog, QHBoxLayout, QLineEdit, QMessageBox,
    QTableWidget, QTableWidgetItem, QWidget,
)

import gyb_ui_theme as ui
from gyb_accounts import AccountRecord, delete_account, gmail_difference, scan_accounts
from gyb_directory import valid_email


def _size(n: int) -> str:
    for unit, scale in (("GiB", 1024 ** 3), ("MiB", 1024 ** 2), ("KiB", 1024)):
        if n >= scale:
            return f"{n / scale:.1f} {unit}"
    return f"{n} B"


class AccountsPage(QWidget):
    deleted = Signal(object)  # AccountRecord, after successful deletion
    refresh_gmail = Signal(object)  # unique valid emails, queried via batch core
    gmail_differences = Signal(str, object)  # batch root, {email: diff} fresh results
    _scanned = Signal(object)
    _delete_done = Signal(object, str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.records: list[AccountRecord] = []
        self.running_emails: set[str] = set()
        self.single_folder = ""
        self.single_email = ""
        self._busy = False
        self._gmail_busy = False
        self.gmail_results: dict[str, tuple[int | None, str, float]] = {}
        self._gmail_pending: set[str] = set()
        self._gmail_fresh: set[str] = set()
        self._gmail_total = self._gmail_done = self._gmail_failed = 0
        layout = ui.page_layout(self)
        self.refresh_button = ui.button("刷新", "primary", "refresh")
        self.refresh_button.clicked.connect(self.refresh)
        self.gmail_button = ui.button("刷新 Gmail 封数", icon="refresh")
        self.gmail_button.setToolTip("逐个邮箱查询 Gmail 当前总封数（每箱 1 单位配额），使用已记住的登录。")
        self.gmail_button.clicked.connect(self._refresh_gmail)
        self.delete_button = ui.button("删除所选账号", "danger", "close")
        self.delete_button.setToolTip("删除该邮箱全部本地邮件与记录，不可恢复。")
        self.delete_button.clicked.connect(self._delete_selected)
        layout.addLayout(ui.page_heading(
            "本地已导出账号", "查看各邮箱本地备份统计；删除后可重新全量导出。",
            self.delete_button, self.gmail_button, self.refresh_button))
        card, body = ui.card()
        layout.addWidget(card, 1)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(ui.label("批量保存目录", "fieldLabel"))
        self.path = QLineEdit()
        self.path.setPlaceholderText("批量导出保存目录")
        row.addWidget(self.path, 1)
        browse = ui.button("选择目录", icon="folder")
        browse.clicked.connect(self._choose)
        row.addWidget(browse)
        body.addLayout(row)
        self.summary = ui.WrappedLabel("点击刷新扫描本地已导出账号。")
        body.addWidget(self.summary)
        self.table = QTableWidget(0, 9)
        self.table.setHorizontalHeaderLabels(
            ["邮箱", "来源", "Gmail 总封数", "已导出", "差额", "占用大小", "最后同步", "整理视图", "状态"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        ui.setup_table(self.table)
        for col, width in enumerate((220, 90, 110, 90, 80, 100, 150, 80, 130)):
            self.table.setColumnWidth(col, width)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._update_delete)
        body.addWidget(self.table, 1)
        self._scanned.connect(self._on_scanned)
        self._delete_done.connect(self._on_delete_done)
        self._update_delete()

    def set_context(self, batch_folder: str, single_folder: str, single_email: str,
                    running: set[str]) -> None:
        if batch_folder and not self.path.text().strip():
            self.path.setText(batch_folder)
        self.single_folder, self.single_email = single_folder, single_email
        self.running_emails = {e.lower() for e in running}
        self._update_delete()

    def _choose(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择批量保存目录", self.path.text())
        if path:
            self.path.setText(path)
            self.refresh()

    def refresh(self) -> None:
        if self._busy or self._gmail_busy:
            return
        self._busy = True
        self.refresh_button.setEnabled(False)
        self.gmail_button.setEnabled(False)
        self.summary.setText("正在扫描本地已导出账号…")
        root, single, email = self.path.text().strip(), self.single_folder, self.single_email

        def work():
            try:
                records = scan_accounts(root, single, email)
            except Exception:
                records = []
            self._scanned.emit(records)

        threading.Thread(target=work, daemon=True).start()

    def _on_scanned(self, records) -> None:
        self._busy = False
        self.refresh_button.setEnabled(True)
        self.records = list(records)
        self._render()
        self._update_delete()

    def _render(self) -> None:
        self.table.setRowCount(len(self.records))
        for row, r in enumerate(self.records):
            total, error, checked = self.gmail_results.get(r.email.lower(), (None, "", 0.0))
            diff = gmail_difference(total, r.count)
            gmail_text = ("查询失败" if error else f"{total:,} 封" if total is not None
                          else "查询中…" if r.email.lower() in self._gmail_pending else "未查询")
            values = [r.email, r.source, gmail_text,
                      f"{r.count:,} 封" if r.count is not None else "—",
                      f"{diff:+,} 封" if diff is not None else "—",
                      _size(r.size),
                      time.strftime("%Y-%m-%d %H:%M", time.localtime(r.modified)) if r.modified else "—",
                      "有" if r.organized else "无", error or r.status]
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                tip = str(r.folder)
                if col == 2 and checked:
                    tip = "查询时间：" + time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(checked))
                if col == 8 and error:
                    tip = error
                item.setToolTip(tip)
                self.table.setItem(row, col, item)
        self.gmail_button.setEnabled(bool(self.records) and not self._busy and not self._gmail_busy)
        if not self._gmail_busy:
            times = [v[2] for v in self.gmail_results.values() if v[2]]
            checked_text = ("Gmail 封数查询于 " + time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(max(times))) + "。"
                if times else "点「刷新 Gmail 封数」可对照 Gmail 当前总数。")
            total_count = sum(r.count or 0 for r in self.records)
            size = sum(r.size for r in self.records)
            self.summary.setText(
                f"共 {len(self.records)} 个已导出账号，本地记录 {total_count:,} 封，占用 {_size(size)}。"
                f"{checked_text}差额 = Gmail 总封数 − 已导出；已导出为本地记录，含 Gmail 中"
                "已删除后仍保留的备份，两边口径不同，差额可能为负。" if self.records else
                "未找到已导出账号。确认批量保存目录后点击刷新。")

    def _refresh_gmail(self) -> None:
        if self._busy or self._gmail_busy or not self.records:
            return
        emails, now = [], time.time()
        for record in self.records:
            email = record.email.strip().lower()
            if not valid_email(email):
                self.gmail_results[email] = (None, "邮箱格式无效，无法查询 Gmail 封数。", now)
            elif email not in emails:
                emails.append(email)
        if not emails:
            self._render()
            return
        self._gmail_busy = True
        self._gmail_pending = set(emails)
        self._gmail_total, self._gmail_done, self._gmail_failed = len(emails), 0, 0
        self.refresh_button.setEnabled(False)
        self._update_delete()
        self._render()
        self.summary.setText(f"正在刷新 Gmail 封数 0 / {len(emails)} 个邮箱…")
        self.refresh_gmail.emit(emails)

    def set_gmail_profile(self, email: str, messages, error: str) -> None:
        email = email.strip().lower()
        self.gmail_results[email] = (messages, error or "", time.time())
        if self._gmail_busy and not error and messages is not None:
            self._gmail_fresh.add(email)
        if email in self._gmail_pending:
            self._gmail_pending.discard(email)
            self._gmail_done += 1
            self._gmail_failed += bool(error)
        self._render()
        if self._gmail_busy:
            self.summary.setText(
                f"正在刷新 Gmail 封数 {self._gmail_done} / {self._gmail_total} 个邮箱，"
                f"其中 {self._gmail_failed} 个查询失败。")

    def finish_gmail_refresh(self, message: str = "") -> None:
        self._gmail_busy = False
        self._gmail_pending.clear()
        fresh, self._gmail_fresh = self._gmail_fresh, set()
        differences = {}
        for record in self.records:
            email = record.email.lower()
            if email in fresh and record.source == "批量导出":
                diff = gmail_difference(self.gmail_results.get(email, (None,))[0], record.count)
                if diff is not None:
                    differences[email] = diff
        if differences and self.path.text().strip():
            self.gmail_differences.emit(self.path.text().strip(), differences)
        self.refresh_button.setEnabled(not self._busy)
        self._render()
        if message:
            self.summary.setText(message)
        self._update_delete()

    def _selected(self) -> AccountRecord | None:
        rows = self.table.selectionModel().selectedRows()
        if len(rows) != 1 or rows[0].row() >= len(self.records):
            return None
        return self.records[rows[0].row()]

    def _update_delete(self) -> None:
        record = self._selected()
        running = bool(record and record.email.lower() in self.running_emails)
        self.delete_button.setEnabled(
            bool(record and record.deletable and not running and not self._busy and not self._gmail_busy))
        self.delete_button.setToolTip(
            "该账号正在导出，请先暂停或等待完成。" if running else
            "删除该邮箱全部本地邮件与记录，不可恢复。Gmail 原件不受影响。")

    def _delete_selected(self) -> None:
        record = self._selected()
        if not record or not self.delete_button.isEnabled():
            return
        text = (f"确定删除 {record.email} 的本地备份吗？\n"
                f"将删除整个文件夹（{record.folder}）内全部本地邮件、数据库、"
                "整理视图与导出记录，不可恢复。\n"
                "Gmail 中的原件不受影响；删除后重新加入名单可全量重新导出。")
        if QMessageBox.question(self, "删除已导出账号", text,
                                QMessageBox.Yes | QMessageBox.No,
                                QMessageBox.No) != QMessageBox.Yes:
            return
        self._busy = True
        self._update_delete()
        self.summary.setText(f"正在删除 {record.email} 的本地备份…")

        def work():
            try:
                delete_account(record)
                error = ""
            except Exception as exc:
                error = str(exc) or "删除失败，请检查文件占用和权限。"
            self._delete_done.emit(record, error)

        threading.Thread(target=work, daemon=True).start()

    def _on_delete_done(self, record, error: str) -> None:
        self._busy = False
        if error:
            QMessageBox.warning(self, "未删除", error)
        else:
            self.deleted.emit(record)
        self.refresh()
