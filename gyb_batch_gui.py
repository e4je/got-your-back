"""Batch export controls. The controller owns authorization and state files."""

from __future__ import annotations

import csv
import time
from collections import Counter
from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal
from PySide6.QtGui import QColor, QTextCursor
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QPlainTextEdit, QProgressBar, QSizePolicy,
    QTableView, QVBoxLayout, QWidget,
)

import gyb_ui_theme as ui
from gyb_batch import STATUS_LABELS
from gyb_directory import parse_emails
from gyb_gui_logic import format_duration, messages_per_minute


def _size(value: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:,.1f} {unit}" if unit != "B" else f"{value} B"
        value /= 1024


class _Mailboxes(QAbstractTableModel):
    """Keep selection and scroll position as progress snapshots arrive."""

    headers = ("邮箱", "状态", "已导出 / 总封数", "大小", "重试", "说明")
    colors = {"completed": ui.SUCCESS, "running": ui.BLUE, "retrying": ui.WARNING,
              "failed": ui.DANGER, "queued": ui.MUTED}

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
        if role == Qt.ForegroundRole:
            if col == 1:
                return QColor(self.colors[state])
            if col == 5 and job.get("precheck_error"):
                return QColor(ui.WARNING)
        if role == Qt.TextAlignmentRole and col in (1, 2, 3, 4):
            return Qt.AlignCenter
        if role not in (Qt.DisplayRole, Qt.ToolTipRole):
            return None
        if col == 0:
            return job["email"]
        if col == 1:
            return "暂不调度" if not job.get("selected", True) and state == "queued" else STATUS_LABELS[state]
        if col == 2:
            total = job.get("total")
            known = f"{total:,}" if total is not None else "—"
            return f"{job.get('exported', 0):,} / {known}"
        if col == 3:
            return _size(job["size"]) if job.get("size") else "—"
        if col == 4:
            return str(job.get("retries", 0))
        notes = []
        if state == "retrying" and job.get("retry_at"):
            notes.append(time.strftime("%m-%d %H:%M:%S 重试", time.localtime(job["retry_at"])))
        if job.get("reason"):
            notes.append(job["reason"])
        if job.get("precheck_error"):
            notes.append("预检失败，" + job["precheck_error"])
        return " · ".join(notes) or "—"


class BatchPage(QWidget):
    start = Signal(str, list, int, bool)
    resume = Signal(str, bool)
    pause = Signal()
    cancel = Signal()
    reauth = Signal()
    report = Signal(str, str, bool)
    folder_changed = Signal(str)
    open_directory = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._batch = None
        self._draft = []
        self._show_draft = True
        self._busy = False
        self._samples = []
        self._last_folder = ""
        self._draft_options = (8, True)
        layout = ui.page_layout(self)
        self.retry_button = ui.button("仅重试失败邮箱", icon="refresh")
        self.retry_button.setToolTip("只处理失败邮箱，其他未完成的邮箱可在之后继续。")
        self.retry_button.clicked.connect(lambda: self.resume.emit(self.folder(), True))
        self.cancel_button = ui.button("取消整批", "danger", "close")
        self.cancel_button.setToolTip("保留已导出的邮件和批次进度，之后可继续。")
        self.cancel_button.clicked.connect(self.cancel.emit)
        self.action = ui.button("开始导出", "primary", "play")
        self.action.clicked.connect(self._execute)
        layout.addLayout(ui.page_heading(
            "批次概览", "使用 Workspace 无密钥只读授权，并行导出多个邮箱。",
            self.retry_button, self.cancel_button, self.action))

        metrics = QHBoxLayout()
        metrics.setSpacing(16)
        self.values = {}
        for key, title, icon, tone in (
            ("total", "邮箱总数", "mail", ""),
            ("completed", "已完成", "check", "ok"),
            ("running", "进行中", "activity", "info"),
            ("failed", "失败", "error", "bad"),
            ("rate", "速率（封/分）", "clock", ""),
        ):
            frame, self.values[key] = ui.metric(title, icon, tone)
            metrics.addWidget(frame, 1)
        layout.addLayout(metrics)

        config_card, config = ui.card()
        layout.addWidget(config_card)
        tools = QHBoxLayout()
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
        config.addLayout(tools)

        options = QHBoxLayout()
        options.setSpacing(8)
        self.path = QLineEdit()
        self.path.setPlaceholderText("每个邮箱保存到独立子目录")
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
        self.status = ui.WrappedLabel()
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        config.addWidget(self.status)

        queue_card, progress = ui.card()
        layout.addWidget(queue_card, 1)
        heading = QHBoxLayout()
        heading.setSpacing(8)
        self.queue_title = ui.label("邮箱队列", "cardTitle")
        heading.addWidget(self.queue_title)
        self.state = QLabel()
        self.state.setObjectName("authPill")
        heading.addWidget(self.state, 0, Qt.AlignVCenter)
        heading.addStretch()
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
        for key, title in (("queued", "排队中"), ("eta", "预计剩余")):
            stats.addSpacing(12)
            stats.addWidget(ui.label(title, "hint"))
            self.values[key] = ui.label("—", "fieldLabel")
            stats.addWidget(self.values[key])
        summary.addLayout(stats)
        bar = QHBoxLayout()
        bar.setSpacing(12)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setAccessibleName("批次导出进度")
        bar.addWidget(self.bar, 1)
        self.percent = ui.label("", "fieldLabel")
        bar.addWidget(self.percent)
        summary.addLayout(bar)
        progress.addWidget(self.progress_summary)

        self.table = QTableView()
        self.table.setAccessibleName("各邮箱导出进度")
        self.model = _Mailboxes(self.table)
        self.table.setModel(self.model)
        ui.setup_table(self.table)
        header = self.table.horizontalHeader()
        header.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        header.setMinimumSectionSize(48)
        for col, width in enumerate((224, 96, 200, 112, 64, 180)):
            self.table.setColumnWidth(col, width)
        header.setStretchLastSection(True)
        # Let the enclosing scroll area use the row-based minimum, while the
        # table expands to fill all remaining space in a taller window.
        self.table.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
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

    def _folder_edited(self):
        if self.folder() != self._last_folder:
            self._last_folder = self.folder()
            self.folder_changed.emit(self.folder())

    def _choose_folder(self):
        path = QFileDialog.getExistingDirectory(self, "选择批量保存目录", self.folder())
        if path:
            self.path.setText(path)
            self._folder_edited()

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

    def set_busy(self, busy: bool) -> None:
        if busy != self._busy:
            self._samples.clear()
        self._busy = busy
        self._render()

    def set_batch(self, data: dict | None) -> None:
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
            self.parallel.setValue(self._draft_options[0])
            self.precheck.setChecked(self._draft_options[1])
            if self._batch:
                self.set_status("此目录已有批次记录。可查看原批次，或选择其他目录保存新名单。")
            else:
                self.set_status("每个邮箱独立保存和限速。预检只读取邮件总数，不下载邮件。")
        elif not self._busy:
            self.set_status("此目录有批次记录。导入或粘贴名单可开始新批次。")
        self._render()

    def _render(self):
        batch = None if self._show_draft else self._batch
        if batch:
            self.parallel.setValue(batch["parallel"])
            self.precheck.setChecked(batch["precheck"])
            jobs = list(batch["jobs"].values())
        else:
            jobs = [dict(email=email, status="queued") for email in self._draft]
        counts = Counter(j["status"] for j in jobs)
        counts["queued"] += counts["retrying"]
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
            "auth_required": ("登录失效，已暂停", "bad"),
            "completed": ("已完成", "ok"),
            "failed": ("部分失败", "bad"),
        }.get(status, ("未完成，可继续", "warn"))
        if batch and not self._busy and pending and status in ("running", "precheck", "ready"):
            label, tone = "有未完成的批次", "warn"
        if self.state.text() != label:
            self.state.setText(label)
            ui.set_state(self.state, tone)

        for widget in (self.path, self.browse, self.paste_button, self.import_button):
            widget.setEnabled(not self._busy)
        for widget in (self.parallel, self.precheck):
            widget.setEnabled(self._show_draft and not self._busy)
        self.switch.setVisible(bool(self._batch and self._draft) and not self._busy)
        self.switch.setText("查看原批次" if self._show_draft else "查看新名单")
        self.paste_button.setText("编辑名单" if self._draft else "粘贴名单")
        self.cancel_button.setVisible(self._busy)
        self.retry_button.setVisible(bool(failed) and not self._busy and status != "auth_required")
        self.action.setVisible(self._busy or not batch or bool(pending) or status == "auth_required")
        self.action.setEnabled(self._busy or bool(jobs))
        action = ("暂停整批" if self._busy else "开始导出" if not batch else
                  "重新登录并继续" if status == "auth_required" else "继续导出")
        if self.action.text() != action:
            self.action.setText(action)
            self.action.setIcon(ui.icon("pause" if self._busy else "play", ui.SURFACE))
        self.failures.setEnabled(bool(failed) and not self._busy)
        self.report_button.setEnabled(bool(batch) and not self._busy)
        self.model.update_rows(jobs)
        self.progress_summary.setVisible(bool(jobs))
        self.table.setVisible(bool(jobs))
        self.empty.setEnabled(not self._busy)
        self.empty.setVisible(not jobs)
        for key in ("completed", "running", "queued", "failed"):
            self.values[key].setText(f"{counts[key]:,}")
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
        self.details.setText(f"已导出 {count}    ·    {_size(size)}")
        rate = 0
        if running:
            now = time.monotonic()
            if self._samples and exported < self._samples[-1][1]:
                self._samples.clear()
            self._samples.append((now, exported))
            self._samples = self._samples[-120:]
            rate = messages_per_minute(self._samples, now)
        else:
            self._samples.clear()
        eta = (total - exported) * 60 / rate if total > exported and rate > 0 else None
        self.values["rate"].setText(f"{rate:,.0f}" if rate > 0 else "—")
        self.values["eta"].setText(format_duration(eta))
