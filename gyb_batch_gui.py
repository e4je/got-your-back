"""Batch export controls. The controller owns authorization and state files."""

from __future__ import annotations

import csv
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal
from PySide6.QtGui import QColor, QTextCursor
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QPlainTextEdit, QProgressBar,
    QTableView, QVBoxLayout, QWidget,
)

import gyb_ui_theme as ui
from gyb_batch import (
    RECHECK_HINT, RECHECK_REASON, RECOVERY_HINTS, STATUS_LABELS, SYNC_LABELS, backup_hint,
)
from gyb_directory import parse_emails
from gyb_gui_logic import GuiSettings, batch_quota_text, format_duration, messages_per_minute


def _size(value: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:,.1f} {unit}" if unit != "B" else f"{value} B"
        value /= 1024


def _preview_count(job):
    if (job["status"] in ("queued", "running") and not job.get("reason")
            and not job.get("exported")):
        return job.get("backup_count")


def _preview_hint(job):
    mode = job.get("sync_mode") if job["status"] == "running" else ""
    return backup_hint(_preview_count(job), mode)


class _Mailboxes(QAbstractTableModel):
    """Keep selection and scroll position as progress snapshots arrive."""

    headers = ("邮箱", "状态", "已导出 / 总封数", "大小", "重试", "同步进度与说明")
    colors = {"completed": ui.SUCCESS, "running": ui.BLUE, "retrying": ui.AMBER_TEXT,
              "failed": ui.DANGER, "queued": ui.MUTED, "pending": ui.AMBER_TEXT}

    def __init__(self, parent):
        super().__init__(parent)
        self.rows = []

    def update_rows(self, jobs: list[dict]) -> None:
        if [j["email"] for j in jobs] != [j["email"] for j in self.rows]:
            self.beginResetModel()
            self.rows = jobs
            self.endResetModel()
        elif jobs:
            self.rows = jobs
            self.dataChanged.emit(self.index(0, 0), self.index(len(jobs) - 1, 5))

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return self.headers[section]
        if (orientation == Qt.Horizontal and role == Qt.TextAlignmentRole
                and section in (1, 2, 3, 4)):
            return Qt.AlignCenter

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        job, col = self.rows[index.row()], index.column()
        state = job["status"]
        deferred = col == 1 and state in ("queued", "retrying") and not job.get("selected", True)
        if role == Qt.ForegroundRole:
            if col == 1:
                return QColor(ui.MUTED if deferred else self.colors[state])
            if col == 5 and job.get("precheck_error"):
                return QColor(ui.AMBER_TEXT)
        if role == Qt.TextAlignmentRole and col in (1, 2, 3, 4):
            return Qt.AlignCenter
        if role not in (Qt.DisplayRole, Qt.ToolTipRole):
            return None
        if col == 0:
            return job["email"]
        if col == 1:
            label = "暂不调度" if deferred else STATUS_LABELS[state]
            if role == Qt.ToolTipRole:
                return self._details(job) or label
            return label
        if col == 2:
            if count := _preview_count(job):
                return _preview_hint(job) if role == Qt.ToolTipRole else f"已有备份 {count:,} 封"
            total = job.get("total")
            known = f"{total:,}" if total is not None else "—"
            if not job.get("exported") and job.get("reason") == RECHECK_REASON:
                return f"待核验 / {known}"
            if total is None and not job.get("exported"):
                return "—"
            return f"{job.get('exported', 0):,} / {known}"
        if col == 3:
            return _size(job["size"]) if job.get("size") else "—"
        if col == 4:
            return str(job.get("retries", 0))
        return self._details(job) or "—"

    @staticmethod
    def _details(job):
        state = job["status"]
        notes = []
        if hint := _preview_hint(job):
            notes.append(hint)
        if state == "retrying" and job.get("selected", True) and job.get("retry_at"):
            notes.append(time.strftime("%m-%d %H:%M:%S 重试", time.localtime(job["retry_at"])))
        if state in ("failed", "retrying") and job.get("reason"):
            notes.append(job["reason"])
        if job.get("sync_mode"):
            notes.extend((SYNC_LABELS[job["sync_mode"]],
                          f"新增 {job['added']:,} 封，失败 {job['failed']:,} 封"))
        if state == "running" and job.get("target_percent"):
            mode = "自适应" if job["adaptive"] else "固定"
            notes.append(f"{mode} {job['target_percent']}%")
            if job.get("remaining_units") is not None and job.get("limit"):
                notes.append(f"剩余 {job['remaining_units']:,} / {job['limit']:,} 单位/分钟")
        if state not in ("failed", "retrying") and job.get("reason"):
            notes.append(job["reason"])
        if job.get("failure_detail"):
            notes.append(job["failure_detail"])
        if job.get("precheck_error"):
            notes.append("预检失败，" + job["precheck_error"])
        return " · ".join(notes)


class BatchPage(QWidget):
    start = Signal(str, list, int, bool)
    resume = Signal(str, bool)
    pause = Signal()
    cancel = Signal()
    reauth = Signal()
    report = Signal(str, str, bool)
    folder_changed = Signal(str)
    draft_changed = Signal(str, list)
    remove = Signal(str, str, object)
    open_directory = Signal()
    organize = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._batch = None
        self._batch_folder = ""
        self._issue = ""
        self._separate_draft = False
        self._draft = []
        self._history = {}
        self._show_draft = True
        self._busy = False
        self._samples = []
        self._last_folder = ""
        self._draft_options = (8, True)
        layout = ui.page_layout(self)
        # Keep three rows of the running queue visible on compact displays.
        layout.setContentsMargins(20, 12, 20, 12)
        layout.setSpacing(8)
        self.retry_button = ui.button("仅重试失败邮箱", icon="refresh")
        self.retry_button.setToolTip("只处理失败邮箱，其他未完成的邮箱可在之后继续。")
        self.retry_button.clicked.connect(lambda: self.resume.emit(self.folder(), True))
        self.cancel_button = ui.button("取消整批", "danger", "close")
        self.cancel_button.setToolTip("保留已导出的邮件和批次进度，之后可继续。")
        self.cancel_button.clicked.connect(self.cancel.emit)
        self.organize_button = ui.button("整理已有备份", icon="folder")
        self.organize_button.setToolTip(
            "按邮箱和标签整理已导出的邮件。优先硬链接，失败时复制。请勿直接修改链接中的邮件。")
        self.organize_button.clicked.connect(
            lambda: self.organize.emit(self.folder()))
        self.action = ui.button("开始导出", "primary", "play")
        self.action.clicked.connect(self._execute)
        layout.addLayout(ui.page_heading(
            "批次概览", "使用 Workspace 无密钥只读授权，并行导出多个邮箱。",
            self.organize_button, self.retry_button,
            self.cancel_button, self.action))

        metrics = QHBoxLayout()
        metrics.setSpacing(16)
        self.values = {}
        for key, title, icon, tone in (
            ("total", "邮箱总数", "mail", ""),
            ("completed", "已完成", "check", "ok"),
            ("running", "进行中", "activity", "info"),
            ("failed", "失败", "error", ""),
            ("rate", "速率（封/分）", "clock", ""),
        ):
            frame, self.values[key] = ui.metric(title, icon, tone)
            metrics.addWidget(frame, 1)
        layout.addLayout(metrics)

        self._quota_settings = GuiSettings()
        self._submitted_quota = None
        self._quota_source = "尚未探测，当前使用手选配额。"
        self.quota_card, quota = ui.card()
        self.quota_card.setMinimumWidth(0)
        quota.setContentsMargins(20, 8, 20, 8)
        quota.setSpacing(2)
        quota_row = QHBoxLayout()
        quota_row.setSpacing(8)
        quota_row.addWidget(ui.icon_label("gauge"))
        quota_row.addWidget(ui.label("配额与限速", "cardTitle"))
        self.quota_summary = ui.WrappedLabel("", "fieldLabel")
        quota_row.addWidget(self.quota_summary, 1)
        quota.addLayout(quota_row)
        self.quota_details = ui.WrappedLabel()
        quota.addWidget(self.quota_details)
        layout.addWidget(self.quota_card)

        config_card, config = ui.card()
        config.setContentsMargins(20, 12, 20, 12)
        config.setSpacing(8)
        layout.addWidget(config_card)
        self.roster_tools = QWidget()
        tools = QHBoxLayout(self.roster_tools)
        tools.setContentsMargins(0, 0, 0, 0)
        tools.setSpacing(8)
        tools.addWidget(ui.label("名单与导出选项", "cardTitle"))
        tools.addStretch()
        self.switch = ui.button("", "ghost")
        self.switch.clicked.connect(lambda: self._view(not self._show_draft))
        self.import_button = ui.button("导入 CSV", icon="upload")
        self.import_button.clicked.connect(self._import)
        self.paste_button = ui.button("粘贴名单", icon="paste")
        self.paste_button.clicked.connect(self._paste)
        for button in (self.switch, self.import_button, self.paste_button):
            tools.addWidget(button)
        config.addWidget(self.roster_tools)

        options = QHBoxLayout()
        options.setSpacing(8)
        self.path = QLineEdit()
        self.path.setPlaceholderText("每个邮箱保存到独立子目录")
        self.path.textChanged.connect(self._update_start_state)
        self.path.editingFinished.connect(self._folder_edited)
        folder_label = ui.label("保存目录", "fieldLabel")
        folder_label.setBuddy(self.path)
        options.addWidget(folder_label)
        options.addWidget(self.path, 1)
        self.browse = ui.button("选择目录", icon="folder")
        self.browse.clicked.connect(self._choose_folder)
        options.addWidget(self.browse)
        options.addSpacing(12)
        self.parallel = ui.SpinBox()
        self.parallel.setRange(1, 20)
        self.parallel.setValue(8)
        self.parallel.setToolTip("可同时导出 1–20 个邮箱。继续批次时使用原并行数。")
        parallel_label = ui.label("并行数", "fieldLabel")
        parallel_label.setBuddy(self.parallel)
        options.addWidget(parallel_label)
        options.addWidget(self.parallel)
        options.addSpacing(12)
        self.precheck = QCheckBox("预检邮件数，大邮箱优先")
        self.precheck.setChecked(True)
        self.precheck.setToolTip(
            "逐个查询邮箱的邮件总数，估算所需磁盘空间，优先导出邮件较多的邮箱。"
            "预检失败时仍会尝试导出。")
        options.addWidget(self.precheck)
        config.addLayout(options)
        self.folder_hint = ui.WrappedLabel("开始导出前，请填写或选择批量保存目录。", "message")
        ui.set_state(self.folder_hint, "warn")
        config.addWidget(self.folder_hint)
        self.status = ui.WrappedLabel()
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        config.addWidget(self.status)

        queue_card, progress = ui.card()
        progress.setContentsMargins(20, 12, 20, 12)
        progress.setSpacing(8)
        layout.addWidget(queue_card, 1)
        heading = QHBoxLayout()
        heading.setSpacing(8)
        self.queue_title = ui.label("邮箱队列", "cardTitle")
        heading.addWidget(self.queue_title)
        self.state = QLabel()
        self.state.setObjectName("authPill")
        heading.addWidget(self.state, 0, Qt.AlignVCenter)
        heading.addStretch()
        self.remove_button = ui.button("移除邮箱", "ghost")
        self.remove_button.clicked.connect(self._remove_selected)
        heading.addWidget(self.remove_button)
        self.failures = ui.button("导出失败清单", "ghost")
        self.failures.clicked.connect(lambda: self._report(True))
        self.report_button = ui.button("导出报告", icon="download")
        self.report_button.clicked.connect(lambda: self._report(False))
        heading.addWidget(self.failures)
        heading.addWidget(self.report_button)
        progress.addLayout(heading)

        self.progress_summary = QWidget()
        summary = QVBoxLayout(self.progress_summary)
        summary.setContentsMargins(0, 0, 0, 0)
        summary.setSpacing(8)
        stats = QHBoxLayout()
        stats.setSpacing(8)
        self.details = ui.label("", "hint")
        self.details.setWordWrap(True)
        stats.addWidget(self.details, 1)
        for key, title in (("queued", "待处理"), ("eta", "预计剩余")):
            stats.addSpacing(12)
            stats.addWidget(ui.label(title, "hint"))
            self.values[key] = ui.label("—", "fieldLabel")
            stats.addWidget(self.values[key])
        self.values["queued"].setToolTip("包括排队中、等待重试和暂不调度的邮箱。")
        summary.addLayout(stats)
        bar = QHBoxLayout()
        bar.setSpacing(12)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setAccessibleName("批次导出进度")
        bar.addWidget(self.bar, 1)
        self.percent = ui.label("", "fieldLabel")
        self.percent.setObjectName("percent")
        bar.addWidget(self.percent)
        summary.addLayout(bar)
        progress.addWidget(self.progress_summary)

        self.table = QTableView()
        self.table.setAccessibleName("各邮箱导出进度")
        self.model = _Mailboxes(self.table)
        self.table.setModel(self.model)
        ui.setup_table(self.table)
        self.table.setSelectionMode(QTableView.SingleSelection)
        self.table.selectionModel().selectionChanged.connect(self._update_remove)
        header = self.table.horizontalHeader()
        header.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        header.setMinimumSectionSize(48)
        for col, width in enumerate((212, 92, 162, 106, 60, 300)):
            self.table.setColumnWidth(col, width)
        header.setStretchLastSection(True)
        # Keep the table's size hint in the scroll area when status text wraps.
        self.table.setMinimumHeight(
            header.sizeHint().height() + 3 * self.table.verticalHeader().defaultSectionSize()
            + self.table.horizontalScrollBar().sizeHint().height() + 2 * self.table.frameWidth())
        progress.addWidget(self.table, 1)

        choose = ui.button("从组织邮箱选择", icon="users")
        choose.clicked.connect(self.open_directory.emit)
        self.empty = ui.empty_state(
            "list", "尚未添加邮箱。可从组织邮箱选择，或导入 CSV、粘贴邮箱名单。", choose)
        progress.addWidget(self.empty, 1)
        self._view(True)

    def folder(self) -> str:
        return self.path.text().strip()

    def set_folder(self, path: str) -> None:
        self.path.setText(path)
        self._last_folder = self.folder()

    def _update_start_state(self):
        folder = self.folder()
        self.path.setToolTip(folder)
        missing = self._show_draft and not self._busy and not folder
        self.folder_hint.setVisible(missing)
        matches = self._show_draft or folder == self._batch_folder
        self.action.setEnabled(self._busy or (matches and not missing and self.model.rowCount() > 0))
        can_report = matches and not self._busy and not self._show_draft
        self.report_button.setEnabled(can_report)
        self.retry_button.setEnabled(can_report)
        self.failures.setEnabled(can_report and any(j["status"] == "failed" for j in self.model.rows))
        self._update_remove()

    def _folder_edited(self):
        if self.folder() != self._last_folder:
            self._last_folder = self.folder()
            self.folder_changed.emit(self.folder())

    def _choose_folder(self):
        path = QFileDialog.getExistingDirectory(self, "选择批量保存目录", self.folder())
        if path:
            self.path.setText(path)
            # Selecting the same path again is an explicit request to recheck it.
            self._last_folder = self.folder()
            self.folder_changed.emit(self.folder())

    def _update_remove(self):
        running = self._busy or (not self._show_draft and self._batch["status"] == "running")
        selected = self.table.selectionModel().selectedRows()
        matches = self._show_draft or self.folder() == self._batch_folder
        self.remove_button.setEnabled(matches and not running and len(selected) == 1)
        self.remove_button.setToolTip(
            "请先暂停整批导出，再移除邮箱。" if running else
            "选中一行即可移除邮箱，已导出的文件和整理视图会保留。")

    def _remove_selected(self):
        rows = self.table.selectionModel().selectedRows()
        if len(rows) != 1 or not self.remove_button.isEnabled():
            return
        email = rows[0].data()
        folder, draft = self.folder(), self._show_draft
        if not draft and folder != self._batch_folder:
            return
        roster = tuple(job["email"] for job in self.model.rows)
        name = "草稿名单" if draft else "当前批次"
        text = (f"确定从{name}移除 {email} 吗？\n"
                "已导出的邮件、数据库和整理视图都会保留。重新加入后在原目录开始导出，可增量核验并补导。")
        if not draft:
            text += ("\n这是最后一个邮箱，移除后将清除批次状态，原报告保留。" if len(roster) == 1
                     else "\n原报告保留，之后导出的报告按新名单统计。")
        if QMessageBox.question(self, "移除邮箱", text, QMessageBox.Yes | QMessageBox.No,
                                QMessageBox.No) != QMessageBox.Yes:
            return
        if (self._busy or folder != self.folder() or draft != self._show_draft
                or roster != tuple(job["email"] for job in self.model.rows)):
            return
        if draft:
            self._draft.remove(email)
            self._view(bool(self._draft) or not self._batch)
        else:
            self.remove.emit(folder, email, roster)

    def _report(self, failed):
        name = "失败清单" if failed else "导出报告"
        path, _ = QFileDialog.getSaveFileName(
            self, "保存" + name, str(Path(self.folder()) / f"{name}.csv"), "CSV 文件 (*.csv)")
        if path:
            self.report.emit(self.folder(), path, failed)

    def _import(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择邮箱名单", "", "邮箱名单 (*.csv *.txt *.tsv);;所有文件 (*)")
        if path:
            try:
                content = Path(path).read_bytes()
                try:
                    text = content.decode("utf-8-sig")
                except UnicodeDecodeError:
                    text = content.decode("gb18030")
                self._read(text)
            except (UnicodeError, OSError):
                QMessageBox.warning(self, "无法导入", "请检查文件权限，并使用 UTF-8 或 GB18030 编码。")

    def _paste(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("编辑批量导出名单")
        dialog.resize(500, 390)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel("每行一个邮箱地址。可直接编辑，重复地址会自动合并。"))
        editor = QPlainTextEdit()
        editor.setPlaceholderText("user@example.com\nadmin@example.com")
        if self._draft:
            editor.setPlainText("\n".join(self._draft) + "\n")
            editor.moveCursor(QTextCursor.End)
        layout.addWidget(editor)
        buttons = QDialogButtonBox()
        buttons.addButton("应用名单", QDialogButtonBox.AcceptRole).setObjectName("primary")
        buttons.addButton("取消", QDialogButtonBox.RejectRole)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec():
            self._read(editor.toPlainText(), replace=True)

    def add_emails(self, emails: list[str]) -> None:
        self._read("\n".join(emails))

    def _read(self, text, replace=False):
        try:
            emails, errors = parse_emails(text)
        except csv.Error:
            QMessageBox.warning(self, "无法解析名单", "请检查表格内容和分隔符。")
            return
        if errors:
            box = QDialog(self)
            box.setWindowTitle("名单校验")
            layout = QVBoxLayout(box)
            layout.addWidget(QLabel(f"读到 {len(emails)} 个有效邮箱，已忽略 {len(errors)} 行无效内容。"))
            details = QPlainTextEdit()
            details.setPlainText("\n".join(errors))
            details.setReadOnly(True)
            layout.addWidget(details)
            close = ui.button("确定", "primary")
            close.clicked.connect(box.accept)
            layout.addWidget(close, 0, Qt.AlignRight)
            box.exec()
            if not emails:
                return
        previous = [] if replace else self._draft
        self._draft = list(dict.fromkeys(previous + emails))
        self._view(bool(self._draft) or not self._batch)

    def _execute(self):
        if self._busy:
            self.pause.emit()
        elif self._show_draft:
            if not self._draft:
                return
            if not self.folder():
                QMessageBox.warning(self, "缺少目录", "请选择批量保存目录。")
                return
            self.start.emit(self.folder(), self._draft.copy(),
                            self.parallel.value(), self.precheck.isChecked())
        elif self._batch["status"] == "auth_required":
            self.reauth.emit()
        else:
            self.resume.emit(self.folder(), False)

    def set_status(self, text: str) -> None:
        self.status.setText(text)

    def set_quota(self, settings: GuiSettings, source: str) -> None:
        self._quota_settings = replace(settings)
        self._quota_source = source
        self._render_quota()

    def _render_quota(self):
        # A probe launched from Settings can finish after this batch started.
        settings = self._submitted_quota or self._quota_settings
        summary, usage = batch_quota_text(settings, self.model.rows if self._busy else [])
        self.quota_summary.setText(summary)
        auto = "开" if self._quota_settings.auto_detect_quota else "关"
        source = self._quota_source
        if (settings.quota_profile != self._quota_settings.quota_profile
                or settings.quota_limit != self._quota_settings.quota_limit):
            source = "下次启动时采用新配额 · " + source
        self.quota_details.setText(f"{usage} · 自动探测{auto} · {source}")

    def set_busy(self, busy: bool) -> None:
        if busy != self._busy:
            self._samples.clear()
            self._submitted_quota = self._quota_settings if busy else None
        self._busy = busy
        self._render()

    def set_history(self, folder: str, counts: dict) -> None:
        if (not self._busy and self._show_draft and folder == self.folder()
                and list(counts) == self._draft):
            self._history = counts
            self._render()

    def set_batch(self, data: dict | None, issue: str = "") -> None:
        # Keep the visible roster as a new draft only for a lost checkpoint
        # at the very same path. Never carry a saved queue into a folder edit.
        self._separate_draft = False
        if (issue in ("missing_folder", "missing_state") and self._batch
                and self.folder() == self._batch_folder):
            if self._draft:
                self._separate_draft = True
            else:
                self._draft = list(self._batch["jobs"])
                self._draft_options = (self._batch["parallel"], self._batch["precheck"])
        self._issue = issue
        self._batch_folder = self.folder() if data else ""
        self._batch = data
        if data and self._busy and set(self._draft) == set(data["jobs"]):
            self._draft = []
        # A directory edit can finish while the user is clicking Start. Keep
        # the draft visible so that this click cannot resume a different job.
        if not data or not self._busy:
            self._view(not data or (self._show_draft and bool(self._draft)))
        elif self._show_draft:
            self._view(False)
        else:
            self._render()

    def _view(self, draft):
        if self._show_draft:
            self._draft_options = (self.parallel.value(), self.precheck.isChecked())
        self._show_draft = draft
        if draft:
            self._history = {}
            self.parallel.setValue(self._draft_options[0])
            self.precheck.setChecked(self._draft_options[1])
            if self._issue:
                note = "当前显示之前编辑的草稿，未合并原批次名单。" if self._separate_draft else ""
                self.set_status(note + RECOVERY_HINTS[self._issue][1])
            elif self._batch and self._batch["status"] == "completed":
                self.set_status("在原目录开始新批次可保留已导出的邮件，并自动检查各邮箱的新增邮件。")
            elif self._batch:
                self.set_status("此目录已有批次。点击「查看原批次」可继续导出，点击「开始导出」将使用新名单。")
            else:
                self.set_status("每个邮箱独立保存和限速。预检只读取邮件总数，不下载邮件。")
        elif not self._busy:
            status = self._batch["status"]
            if self.needs_recheck():
                self.set_status(RECHECK_HINT)
            elif status == "cancelled":
                self.set_status("此批次已取消。可以查看报告或继续导出。")
            elif status == "pending":
                self.set_status("有邮箱待增量（Gmail 封数多于本地）。点击「继续增量导出」"
                                "只补新增邮件。")
            elif status == "completed":
                self.set_status("此批次已完成。点击「再次增量导出」只补新增邮件；"
                                "导入或粘贴名单可开始新批次。")
            elif status == "failed":
                self.set_status("此批次已结束但有失败邮箱。点击「再次增量导出」重新核验全部邮箱，"
                                "或「仅重试失败邮箱」只处理失败项。")
            else:
                self.set_status("检测到未完成批次。继续时会跳过已核验完成的邮箱，保留已有邮件。")
        self._render()
        if draft and self._draft and self.folder() and self._issue != "missing_folder":
            self.draft_changed.emit(self.folder(), self._draft.copy())

    def needs_recheck(self):
        return self._batch and any(job.get("reason") == RECHECK_REASON
                                   for job in self._batch["jobs"].values())

    def _render(self):
        batch = None if self._show_draft else self._batch
        if batch:
            self.parallel.setValue(batch["parallel"])
            self.precheck.setChecked(batch["precheck"])
            jobs = list(batch["jobs"].values())
        else:
            jobs = [dict(email=email, status="queued", backup_count=self._history.get(email))
                    for email in self._draft]
        counts = Counter(j["status"] for j in jobs)
        counts["queued"] += counts["retrying"] + counts["pending"]
        pending = counts["queued"] + counts["running"]
        failed = counts["failed"]
        status = batch["status"] if batch else "draft"
        self.values["total"].setText(f"{len(jobs):,}")
        label, tone = {
            "draft": ("待开始", "info"),
            "ready": ("准备中", "info"),
            "precheck": ("正在预检", "info"),
            "running": ("正在导出", "info"),
            "paused": ("已暂停，可继续", "warn"),
            "cancelled": ("已取消，可继续", "warn"),
            "daily_limit": ("每日配额已用完，重置后可继续", "warn"),
            "auth_required": ("需先到「账号与授权」登录", "bad"),
            "completed": ("已完成", "ok"),
            "pending": ("待增量", "warn"),
            "failed": ("全部失败" if failed == len(jobs) else "部分失败", "bad"),
        }.get(status, ("未完成，可继续", "warn"))
        if self._busy and not batch:
            label, tone = "准备中", "info"
        elif self._issue:
            label, tone = RECOVERY_HINTS[self._issue][0], "warn"
        elif batch and not self._busy and status in ("cancelled", "paused") and self.needs_recheck():
            label, tone = "备份需重新核验", "warn"
        if batch and not self._busy and pending and status in ("running", "precheck", "ready"):
            label, tone = "有未完成的批次", "warn"
        if self._busy and status == "running" and counts["retrying"] and not counts["running"]:
            waiting = [j for j in jobs
                       if j.get("selected", True) and j["status"] in ("queued", "retrying")]
            if waiting and all(j["status"] == "retrying" for j in waiting):
                label, tone = "等待重试", "warn"
                retry_at = min(j.get("retry_at", 0) for j in waiting)
                if retry_at:
                    label += time.strftime(" · %H:%M:%S", time.localtime(retry_at))
        if self.state.text() != label:
            self.state.setText(label)
            for widget in (self.state, self.bar, self.percent):
                ui.set_state(widget, tone)

        self.roster_tools.setVisible(not self._busy)
        self.browse.setVisible(not self._busy)
        for widget in (self.path, self.browse, self.paste_button, self.import_button):
            widget.setEnabled(not self._busy)
        for widget in (self.parallel, self.precheck):
            widget.setEnabled(self._show_draft and not self._busy)
        self.switch.setVisible(bool(self._batch and self._draft) and not self._busy)
        self.switch.setText("查看原批次" if self._show_draft else "查看新名单")
        self.paste_button.setText("编辑名单" if self._draft else "粘贴名单")
        self.cancel_button.setVisible(self._busy)
        self.retry_button.setVisible(bool(failed) and not self._busy and status != "auth_required")
        self.action.setVisible(True)
        terminal = bool(batch) and status in ("completed", "failed") and not pending
        action = ("暂停整批" if self._busy else "开始导出" if not batch
                  else "再次增量导出" if terminal
                  else "继续增量导出" if status == "pending" else "继续导出")
        self.action.setToolTip(
            "按当前名单和目录增量核验，只补导新增或缺损邮件。" if terminal else "")
        if self.action.text() != action:
            self.action.setText(action)
            self.action.setIcon(ui.icon("pause" if self._busy else "play", ui.SURFACE))
        self.model.update_rows(jobs)
        self.remove_button.setVisible(bool(jobs))
        self._render_quota()
        self._update_start_state()
        self.progress_summary.setVisible(bool(jobs))
        self.table.setVisible(bool(jobs))
        self.empty.setEnabled(not self._busy)
        self.empty.setVisible(not jobs)
        for key in ("completed", "running", "queued", "failed"):
            self.values[key].setText(f"{counts[key]:,}")
        ui.set_state(self.values["failed"], "bad" if failed else "")
        self._progress(jobs, counts["completed"], self._busy and status == "running")

    def _progress(self, jobs, completed, running):
        exported = sum(j.get("exported", 0) for j in jobs)
        size = sum(j.get("size", 0) for j in jobs)
        known = bool(jobs) and all(j.get("total") is not None for j in jobs)
        total = sum(j["total"] for j in jobs) if known else 0
        done = bool(jobs) and len(jobs) == completed
        fraction = exported / total if total else completed / max(1, len(jobs))
        percent = 100 if done else min(99, int(100 * fraction))
        self.bar.setValue(percent)
        basis = "邮件" if total else "邮箱"
        self.percent.setText(f"按{basis}  {percent}%")
        count = f"{exported:,} / {total:,} 封" if known else f"{exported:,} 封"
        added = sum(j.get("added", 0) for j in jobs)
        summary = f"已导出 {count}    ·    {_size(size)}"
        if not exported and (archived := sum(_preview_count(j) or 0 for j in jobs)):
            plan = "正在核验" if running else "待增量核验"
            summary = f"本地已有备份记录 {archived:,} 封，{plan}"
        elif self._show_draft:
            summary = "尚未开始导出"
        if any(j.get("sync_mode") for j in jobs):
            summary += f"    ·    本批新增 {added:,} 封"
        self.details.setText(summary)
        rate = 0
        if running:
            now = time.monotonic()
            # Existing local messages count towards reconciliation, not transfer rate.
            if self._samples and added < self._samples[-1][1]:
                self._samples.clear()
            self._samples.append((now, added))
            self._samples = self._samples[-120:]
            rate = messages_per_minute(self._samples, now)
        else:
            self._samples.clear()
        eta = (total - exported) * 60 / rate if total > exported and rate > 0 else None
        self.values["rate"].setText(f"{rate:,.0f}" if rate > 0 else "—")
        self.values["eta"].setText(format_duration(eta))
