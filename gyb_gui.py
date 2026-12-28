#!/usr/bin/env python3
"""GYB desktop GUI for single and batch mailbox exports.

The GUI is a formal front-end around the existing gyb.py core: it assembles
CLI arguments, runs the core as a subprocess, parses its output for progress
and translates failures into actionable Chinese dialogs.  Google sign-in is
always performed by the core in the system default browser (Google forbids
embedded-WebView OAuth); this window never sees passwords or tokens.
"""

from __future__ import annotations

import codecs
from dataclasses import dataclass, replace
import multiprocessing
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import QProcess, QProcessEnvironment, QSignalBlocker, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFont
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QRadioButton,
    QSizePolicy,
    QSlider,
    QStackedLayout,
    QStackedWidget,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

import gyb_gui_logic as logic
import gyb_quota_detect as quota_detect
import gyb_remember as remember
from gyb_lock import directory_lock
import gyb_ui_theme as ui
from gyb_batch_controller import BatchController
from gyb_accounts_gui import AccountsPage
from gyb_batch_gui import BatchPage
from gyb_directory_gui import DirectoryPage
from gyb_gui_logic import GuiSettings
from gyb_ui_theme import QSS, card

# Keep the tuple in stack order. The grouped sidebar uses these stable IDs,
# including for navigation initiated by the batch controller and error dialogs.
PAGES = (
    ("邮件导出", "将 Gmail 邮件和标签增量备份到本地。", "mail"),
    ("账号与授权", "配置 Google 账号的访问权限。", "shield"),
    ("设置", "管理网络连接、接口配额和本地配置。", "settings"),
    ("运行日志", "查看本次运行的任务记录和错误信息。", "terminal"),
    ("组织邮箱", "查询、筛选和导出 Google Workspace 邮箱清单。", "users"),
    ("批量导出", "管理邮箱名单，跟踪各邮箱的导出进度。", "layers"),
    ("已导出账号", "查看本地已导出账号统计，删除后可重新导出。", "layers"),
)
IDLE_PROGRESS = "尚未开始。这里将显示邮件数量和导出进度。"
NAV_GROUPS = (("导出", (0, 4, 5, 6)), ("配置", (1, 2)), ("系统", (3,)))
_SECRET_LINE = re.compile(
    r"(?i)\b(?:bearer|basic)\s+\S+|(?:access_token|refresh_token|id_token|client_secret|"
    r"authorization|assertion|password|[?&]code)[\"']?\s*[:=]|"
    r"\bya29\.|\b1//|://[^/\s]+:[^/\s]+@")


def field_row(label_text: str, widget: QWidget, extra: QWidget | None = None) -> QHBoxLayout:
    row = QHBoxLayout()
    row.setSpacing(12)
    label = ui.label(label_text, "fieldLabel")
    label.setMinimumWidth(72)
    label.setBuddy(widget)
    row.addWidget(label)
    row.addWidget(widget, 1)
    if extra is not None:
        row.addWidget(extra)
    return row


class _AuthStack(QStackedLayout):
    """Hidden modes can have long, wrapped login details. Size only the visible one."""

    def heightForWidth(self, width):
        page = self.currentWidget()
        return page.heightForWidth(width) if page else super().heightForWidth(width)


@dataclass
class _QuotaRequest:
    mode: str
    account: str
    edited: bool = False


class MainWindow(QMainWindow):
    proxy_test_done = Signal(bool, str)
    quota_detect_done = Signal(object, object, str, object)
    organize_done = Signal(bool, str)

    def __init__(self) -> None:
        super().__init__()
        self.config_dir = logic.app_config_dir()
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.settings = logic.load_settings(self.config_dir)
        self._quota_request: _QuotaRequest | None = None
        self._quota_display_account = None
        self._quota_result: quota_detect.QuotaDetection | None = None
        self._manual_quota_for: set[str] = set()
        self.process: QProcess | None = None
        self.current_action = ""
        self.output_buffer = ""
        self.output_decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.full_output = ""
        self.progress = logic.Progress()
        self.authorized = False
        self._verified_target = None
        self.login_expired = False
        self.export_state: logic.ExportState | None = None
        self.rate_samples: list[tuple[float, int]] = []
        self.wait_deadline = 0.0
        self.stopping = False
        self.cancelling = False
        self.organizing = False
        self._backup_target: tuple[str, str] | None = None
        self._state_saved_at = 0.0

        self.setWindowTitle(f"{logic.APP_NAME} — {logic.APP_SUBTITLE}")
        self.resize(1280, 800)
        self.setMinimumSize(1024, 700)

        root = QWidget()
        root.setObjectName("root")
        shell = QHBoxLayout(root)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        shell.addWidget(self._build_sidebar())
        content = QVBoxLayout()
        content.setSpacing(0)
        content.addWidget(self._build_header())
        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_backup_page())
        self.stack.addWidget(self._build_auth_page())
        self.stack.addWidget(self._build_settings_page())
        self.stack.addWidget(self._build_log_page())
        self.directory_page = DirectoryPage()
        self.batch_page = BatchPage()
        self.stack.addWidget(self.directory_page)
        self.stack.addWidget(self.batch_page)
        self.accounts_page = AccountsPage()
        self.stack.addWidget(self.accounts_page)
        self.accounts_page.deleted.connect(self._on_account_deleted)
        self.batch_page.open_directory.connect(lambda: self._goto_page(4))
        self.batch_page.organize.connect(self._organize_batch)
        self.stack.currentChanged.connect(self._sync_navigation)
        self.nav_group.idClicked.connect(self._goto_page)
        self._sync_navigation(self.stack.currentIndex())
        self.batch = BatchController(self)
        content.addWidget(self.stack, 1)
        self._status_bar = QStatusBar()
        content.addWidget(self._status_bar)
        shell.addLayout(content, 1)
        self.setCentralWidget(root)
        self.statusBar().showMessage("就绪")

        self._apply_settings_to_ui()
        self.quota_detect_done.connect(self._on_quota_detect_done)
        self.auto_detect_quota_check.toggled.connect(self._on_auto_detect_toggled)
        self.quota_profile_combo.currentIndexChanged.connect(self._mark_manual_quota)
        self.quota_units_spin.valueChanged.connect(self._mark_manual_quota)
        self.quota_target_spin.valueChanged.connect(self._update_batch_quota)
        self.adaptive_quota_check.toggled.connect(self._update_batch_quota)
        for field in (self.email_edit, self.folder_edit, self.client_secrets_edit,
                      self.sa_file_edit, self.impersonate_edit):
            field.textChanged.connect(self._update_form_actions)
        for field in (self.email_edit, self.client_secrets_edit, self.sa_file_edit):
            field.editingFinished.connect(self._refresh_auth_status)
        # Stage the resolved OAuth client (built-in on first use) so the
        # config folder always matches what the core will read.
        self._stage_credentials()
        self._refresh_auth_status()
        self._check_resume()
        self.batch.inspect(self.batch_page.folder(), startup=True)
        self._update_batch_quota()
        self._update_quota_ui()
        self.tick_timer = QTimer(self)
        self.tick_timer.setInterval(1000)
        self.tick_timer.timeout.connect(self._on_tick)
        self.tick_timer.start()
        self.proxy_test_done.connect(self._on_proxy_test_done)
        self.organize_done.connect(self._on_organize_done)
        self._log(f"配置目录：{self.config_dir}")

    # ------------------------------------------------------------- layout
    def statusBar(self) -> QStatusBar:
        """Keep task messages inside the workspace, beside the full-height rail."""
        return self._status_bar

    def _build_header(self) -> QFrame:
        header = QFrame()
        header.setObjectName("header")
        layout = QHBoxLayout(header)
        layout.setContentsMargins(24, 12, 24, 12)
        layout.setSpacing(16)
        titles = QVBoxLayout()
        titles.setSpacing(0)
        self.page_title = QLabel()
        self.page_title.setObjectName("appTitle")
        self.page_description = QLabel()
        self.page_description.setObjectName("appSubtitle")
        titles.addWidget(self.page_title)
        titles.addWidget(self.page_description)
        layout.addLayout(titles, 1)
        self.auth_pill = QLabel("待检查")
        self.auth_pill.setObjectName("authPill")
        layout.addWidget(self.auth_pill, 0, Qt.AlignVCenter)
        chip = QLabel(f"核心 v{logic.CORE_VERSION}")
        chip.setObjectName("versionChip")
        layout.addWidget(chip)
        return header

    def _build_sidebar(self) -> QFrame:
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(224)
        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(12, 20, 12, 24)
        layout.setSpacing(4)
        brand = QHBoxLayout()
        brand.setContentsMargins(8, 0, 8, 16)
        brand.setSpacing(12)
        logo = ui.brand_label(40)
        logo.setObjectName("logo")
        brand.addWidget(logo)
        product = QVBoxLayout()
        product.setSpacing(0)
        name = QLabel(logic.APP_NAME)
        name.setObjectName("brandName")
        subtitle = QLabel("组织邮箱备份")
        subtitle.setObjectName("brandSubtitle")
        product.addWidget(name)
        product.addWidget(subtitle)
        brand.addLayout(product, 1)
        layout.addLayout(brand)
        layout.addWidget(ui.rule(sidebar=True))

        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        for group, indices in NAV_GROUPS:
            layout.addWidget(ui.label(group, "navGroup"))
            for index in indices:
                text, _, glyph = PAGES[index]
                button = ui.button(text, "nav")
                button.setCheckable(True)
                button.setIcon(ui.nav_icon(glyph))
                button.setIconSize(QSize(28, 20))
                self.nav_group.addButton(button, index)
                layout.addWidget(button)
        layout.addStretch(1)
        layout.addWidget(ui.rule(sidebar=True))
        footer = QVBoxLayout()
        footer.setContentsMargins(12, 12, 12, 0)
        footer.setSpacing(6)
        line = QHBoxLayout()
        line.setSpacing(8)
        line.addWidget(ui.icon_label("disk", "#A6BDD3", 16))
        line.addWidget(ui.label("本地增量备份", "footTitle"), 1)
        footer.addLayout(line)
        foot = QLabel("中断后可继续导出")
        foot.setObjectName("sidebarFoot")
        footer.addWidget(foot)
        layout.addLayout(footer)
        return sidebar

    def _sync_navigation(self, index: int) -> None:
        title, description, _ = PAGES[index]
        self.page_title.setText(title)
        self.page_description.setText(description)
        if hasattr(self, "_auth_feedback"):
            self._show_auth_feedback()
        active = self.nav_group.button(index)
        active.setChecked(True)
        if self.focusWidget() in self.nav_group.buttons():
            active.setFocus()
        if index == 2:
            self._refresh_quota_detection()
        elif index == 5:
            self._update_batch_quota()
        elif index == 6 and hasattr(self, "accounts_page"):
            running = {j["email"] for j in self.batch_page.model.rows
                       if j.get("status") == "running"}
            if self.process is not None and self.current_action == "backup":
                running.add(self.email_edit.text().strip())
            self.accounts_page.set_context(
                self.batch_page.folder(), self.folder_edit.text().strip(),
                self.email_edit.text().strip(), running)
            self.accounts_page.refresh()

    def _page(self) -> tuple[QWidget, QVBoxLayout]:
        page = QWidget()
        return page, ui.page_layout(page)

    def _build_backup_page(self) -> QWidget:
        page, layout = self._page()
        self.count_button = ui.button("统计数量", icon="chart")
        self.count_button.clicked.connect(lambda: self._start("count"))
        self.organize_button = ui.button("整理已有备份", icon="folder")
        self.organize_button.setToolTip(
            "按标签整理已导出的邮件。优先硬链接，失败时复制。请勿直接修改链接中的邮件。")
        self.organize_button.clicked.connect(self._organize_single)
        self.backup_button = ui.button("开始导出", "primary", "download")
        self.backup_button.clicked.connect(lambda: self._start("backup"))
        self.stop_button = ui.button("暂停（可续传）", "primary", "pause")
        self.stop_button.setEnabled(False)
        self.stop_button.hide()
        self.stop_button.clicked.connect(self._stop)
        self.cancel_button = ui.button("取消任务", "danger", "close")
        self.cancel_button.setToolTip(
            "结束本次任务并清除未完成提示；已导出邮件保留，重新导出会跳过。")
        self.cancel_button.hide()
        self.cancel_button.clicked.connect(self._cancel_task)
        layout.addLayout(ui.page_heading(
            "单邮箱任务", "统计数量只查询邮件总数，不下载邮件。",
            self.count_button, self.organize_button,
            self.cancel_button, self.stop_button, self.backup_button))

        self.auth_guide = ui.Banner("authGuide", "info")
        self.guide_button = ui.button("前往账号与授权", icon="shield")
        self.guide_button.clicked.connect(lambda: self._goto_page(1))
        self.auth_guide.row.addWidget(self.guide_button)
        layout.addWidget(self.auth_guide)

        self.resume_box = ui.Banner("resumeBox", "warn")
        self.resume_label = self.resume_box.message
        self.resume_button = ui.button("继续导出", "primary", "play")
        # Leaving an edited field can dismiss this banner between mouse-down
        # and the click. A dismissed prompt must not start a different task.
        self.resume_button.clicked.connect(
            lambda: not self.resume_box.isHidden() and self._start("backup"))
        self.resume_box.row.addWidget(self.resume_button)
        self.resume_cancel_button = ui.button("取消任务", "danger", "close")
        self.resume_cancel_button.clicked.connect(self._cancel_task)
        self.resume_box.row.addWidget(self.resume_cancel_button)
        self.resume_box.hide()
        layout.addWidget(self.resume_box)

        task_card, task = card()
        header = QHBoxLayout()
        header.setSpacing(8)
        header.addWidget(ui.icon_label("mail"))
        header.addWidget(ui.label("导出配置", "cardTitle"), 1)
        self.open_folder_button = ui.button("打开保存目录", "ghost", "folder")
        self.open_folder_button.clicked.connect(self._open_backup_folder)
        header.addWidget(self.open_folder_button)
        task.addLayout(header)
        self.email_edit = QLineEdit()
        self.email_edit.setPlaceholderText("user@example.com")
        self.folder_edit = QLineEdit()
        self.folder_edit.setPlaceholderText("导出文件保存目录")
        self.email_edit.editingFinished.connect(self._check_resume)
        self.folder_edit.editingFinished.connect(self._check_resume)
        browse = self.folder_button = ui.button("选择目录")
        browse.clicked.connect(self._choose_folder)
        self.email_hint = ui.label("", "hint")
        self.folder_hint = ui.label("", "hint")
        for title, field, hint in (("邮箱地址", self.email_edit, self.email_hint),
                                   ("保存目录", self.folder_edit, self.folder_hint)):
            group = QVBoxLayout()
            group.setSpacing(6)
            label = ui.label(title, "fieldLabel")
            label.setBuddy(field)
            caption = QHBoxLayout()
            caption.addWidget(label)
            caption.addWidget(hint, 1)
            group.addLayout(caption)
            row = QHBoxLayout()
            row.setSpacing(8)
            row.addWidget(field, 1)
            if field is self.folder_edit:
                row.addWidget(browse)
            group.addLayout(row)
            task.addLayout(group)
        task.addWidget(ui.WrappedLabel(
            "导出全部邮件和标签，包括草稿、垃圾邮件和回收站，不含聊天记录。"))

        progress_card, progress = card()
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(ui.icon_label("activity"))
        head.addWidget(ui.label("执行进度", "cardTitle"), 1)
        self.sync_label = ui.label("", "hint")
        self.sync_label.setObjectName("syncSummary")
        self.sync_label.setMinimumWidth(0)
        self.sync_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        head.addWidget(self.sync_label)
        self.progress_percent = QLabel("0%")
        self.progress_percent.setObjectName("percent")
        head.addWidget(self.progress_percent)
        progress.addLayout(head)
        self.progress_bar = QProgressBar()
        self.progress_bar.setAccessibleName("邮件导出进度")
        self.progress_bar.setTextVisible(False)
        self.progress_bar.valueChanged.connect(lambda value: self.progress_percent.setText(f"{value}%"))
        self.progress_bar.setValue(0)
        progress.addWidget(self.progress_bar)
        self.progress_status = ui.WrappedLabel(IDLE_PROGRESS, "message")
        progress.addWidget(self.progress_status)
        progress.addWidget(ui.rule())
        stats = QGridLayout()
        stats.setHorizontalSpacing(16)
        stats.setVerticalSpacing(12)
        self.stat_values: dict[str, QLabel] = {}
        self.stat_totals = {}
        for i, (key, title) in enumerate((
                ("total", "邮件总数"), ("already", "已导出（跳过）"),
                ("backed", "本次下载"), ("refresh", "标签刷新"))):
            group = QVBoxLayout()
            group.setSpacing(2)
            caption = QHBoxLayout()
            caption.setSpacing(4)
            caption_label = ui.label(title, "statLabel")
            caption_label.setMinimumWidth(0)
            caption_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            caption.addWidget(caption_label)
            if key in ("backed", "refresh"):
                self.stat_totals[key] = ui.label("", "hint")
                self.stat_totals[key].setMinimumWidth(0)
                self.stat_totals[key].setSizePolicy(
                    QSizePolicy.Ignored, QSizePolicy.Preferred)
                caption.addWidget(self.stat_totals[key])
            caption.addStretch()
            group.addLayout(caption)
            self.stat_values[key] = ui.label("—", "progressValue")
            self.stat_values[key].setMinimumWidth(0)
            self.stat_values[key].setSizePolicy(
                QSizePolicy.Ignored, QSizePolicy.Preferred)
            group.addWidget(self.stat_values[key])
            stats.addLayout(group, i // 2, i % 2)
            stats.setColumnStretch(i % 2, 1)
        progress.addLayout(stats, 1)
        columns = QHBoxLayout()
        columns.setSpacing(16)
        columns.addWidget(task_card, 1)
        columns.addWidget(progress_card, 1)
        layout.addLayout(columns)

        quota_card, quota = card()
        heading = QHBoxLayout()
        heading.setSpacing(8)
        heading.addWidget(ui.icon_label("gauge"))
        heading.addWidget(ui.label("Google 接口限速统计", "cardTitle"), 1)
        self.quota_used_label = QLabel()
        self.quota_used_label.setObjectName("quotaValue")
        self.quota_used_label.setMinimumWidth(0)
        self.quota_used_label.setSizePolicy(
            QSizePolicy.Ignored, QSizePolicy.Preferred)
        heading.addWidget(self.quota_used_label)
        quota.addLayout(heading)
        self.quota_bar = QProgressBar()
        self.quota_bar.setAccessibleName("近 60 秒配额使用率")
        self.quota_bar.setObjectName("quotaBar")
        self.quota_bar.setTextVisible(False)
        self.quota_bar.setValue(0)
        quota.addWidget(self.quota_bar)
        self.quota_wait_label = QLabel()
        self.quota_wait_label.setObjectName("wait")
        self.quota_wait_label.hide()
        quota.addWidget(self.quota_wait_label)
        metrics = QHBoxLayout()
        metrics.setSpacing(12)
        self.quota_values: dict[str, QLabel] = {}
        self.quota_details = {}
        for key, title, glyph, unit in (
                ("rate", "当前速率", "activity", "封 / 分钟"),
                ("remaining", "剩余配额", "gauge", "单位"),
                ("eta", "预计剩余时间", "clock", "按速率和配额估算"),
                ("cumulative", "本次累计消耗", "chart", "单位")):
            frame, value = ui.metric(title, glyph)
            frame.setProperty("class", "inset")
            self.quota_values[key] = value
            detail = ui.WrappedLabel(unit)
            detail.setProperty("role", "hint")
            self.quota_details[key] = detail
            frame.layout().addWidget(detail)
            metrics.addWidget(frame, 1)
        quota.addLayout(metrics)
        quota.addWidget(ui.WrappedLabel(
            "用量由本机按最近 60 秒的请求估算。接近目标时会自动等待，遇到 Google 限流会自动重试。"))
        layout.addWidget(quota_card)
        layout.addStretch(1)
        return page

    def _build_auth_page(self) -> QWidget:
        page, layout = self._page()
        self.authorize_button = ui.button("前往 Google 授权", "primary", "shield")
        self.authorize_button.clicked.connect(self._authorize)
        self.reauthorize_button = ui.button("重新授权", icon="refresh")
        self.reauthorize_button.clicked.connect(self._reauthorize)
        layout.addLayout(ui.page_heading(
            "邮箱访问权限", "查询组织邮箱和批量导出均需使用无密钥只读模式。",
            self.reauthorize_button, self.authorize_button))

        mode_card, mode_layout = card("授权方式", "users")
        self.mode_group = QButtonGroup(self)
        self.mode_radios: dict[str, QRadioButton] = {}
        choices = QVBoxLayout()
        choices.setSpacing(8)
        for mode in logic.MODES:
            title = logic.MODE_LABELS[mode]
            radio = QRadioButton(title + ("（推荐）" if mode == logic.MODE_KEYLESS else ""))
            radio.setCursor(Qt.PointingHandCursor)
            radio.toggled.connect(lambda checked, m=mode: checked and self._on_mode_changed(m))
            self.mode_group.addButton(radio)
            self.mode_radios[mode] = radio
            choices.addWidget(radio, 1)
        mode_layout.addLayout(choices)
        layout.addWidget(mode_card)

        config_card, config = card("授权配置", "shield")
        self.target_row = QWidget()
        self.auth_target = ui.WrappedLabel(role="message")
        self.edit_target_button = ui.button("填写邮箱", "ghost")
        self.edit_target_button.clicked.connect(self._edit_target)
        target = field_row("目标邮箱", self.auth_target, self.edit_target_button)
        target.setContentsMargins(0, 0, 0, 0)
        self.target_row.setLayout(target)
        config.addWidget(self.target_row)
        self.auth_stack = _AuthStack()
        personal = QWidget()
        personal_layout = QVBoxLayout(personal)
        personal_layout.setContentsMargins(0, 0, 0, 0)
        personal_layout.setSpacing(12)
        self.client_resolution = logic.resolve_client_secrets("")
        if self.client_resolution.available:
            hint = "已内置 OAuth 客户端，可直接登录 Google。高级选项中指定的文件会覆盖内置客户端。"
        elif self.client_resolution.error:
            hint = self.client_resolution.error
        else:
            hint = ("此版本未内置 OAuth 客户端。请在 Google Cloud 控制台创建桌面应用客户端，"
                    "下载 JSON 文件后在下方选择。")
        self.client_hint_label = ui.WrappedLabel(hint)
        personal_layout.addWidget(self.client_hint_label)
        personal_layout.addWidget(ui.label("高级选项", "fieldLabel"))
        self.client_secrets_edit = QLineEdit()
        self.client_secrets_edit.setPlaceholderText("client_secrets.json 文件路径")
        pick_cs = ui.button("选择文件", icon="folder")
        pick_cs.clicked.connect(lambda: self._choose_credential_file("client_secrets"))
        client_row = field_row("客户端文件", self.client_secrets_edit, pick_cs)
        clear_cs = ui.button("改用内置" if self.client_resolution.available else "清空", "ghost")
        clear_cs.clicked.connect(self._clear_client_secrets)
        client_row.addWidget(clear_cs)
        personal_layout.addLayout(client_row)
        personal_layout.addWidget(ui.WrappedLabel(
            "客户端文件仅复制到本机配置目录。切换客户端会使原授权失效，需要重新授权。"))

        service = QWidget()
        service_layout = QVBoxLayout(service)
        service_layout.setContentsMargins(0, 0, 0, 0)
        service_layout.setSpacing(12)
        service_layout.addWidget(ui.WrappedLabel(
            "使用已配置域名级委派的服务账号导出域内邮箱，无需为每个邮箱单独登录。"))
        self.sa_file_edit = QLineEdit()
        self.sa_file_edit.setPlaceholderText("服务账号密钥文件（oauth2service.json）")
        pick_sa = ui.button("选择文件", icon="folder")
        pick_sa.clicked.connect(lambda: self._choose_credential_file("service_account"))
        service_layout.addLayout(field_row("密钥文件", self.sa_file_edit, pick_sa))
        self.sa_info_label = ui.WrappedLabel("")
        self.sa_file_edit.textEdited.connect(self.sa_info_label.clear)
        service_layout.addWidget(self.sa_info_label)

        keyless = QWidget()
        keyless_layout = QVBoxLayout(keyless)
        keyless_layout.setContentsMargins(0, 0, 0, 0)
        keyless_layout.setSpacing(12)
        keyless_layout.addWidget(ui.WrappedLabel(
            "请用操作者账号登录 Google。下方填写的是服务账号邮箱，无需提供待导出的邮箱。"))
        self.impersonate_edit = QLineEdit()
        self.impersonate_edit.editingFinished.connect(self._refresh_auth_status)
        self.impersonate_edit.setPlaceholderText("backup@project-id.iam.gserviceaccount.com")
        keyless_layout.addLayout(field_row("服务账号邮箱", self.impersonate_edit))
        self.service_email_hint = ui.WrappedLabel(role="message")
        ui.set_state(self.service_email_hint, "warn")
        keyless_layout.addWidget(self.service_email_hint)
        keyless_layout.addWidget(ui.WrappedLabel(
            "超级管理员需为该服务账号配置只读的域名级委派，并授予操作者 iam.serviceAccounts.signJwt 权限。"))
        self.remember_login_check = QCheckBox("在本机保存登录（授权时自动开启）")
        self.remember_login_check.setObjectName("rememberLogin")
        self.remember_login_check.toggled.connect(self._on_remember_toggled)
        self.logout_button = ui.button("退出登录", "danger")
        self.logout_button.clicked.connect(self._logout)
        keyless_layout.addLayout(field_row(
            "记住登录", self.remember_login_check, self.logout_button))
        keyless_layout.addWidget(ui.WrappedLabel(
            "关闭「记住登录」或退出登录会清除本机登录凭证，并停止正在进行的组织邮箱查询或批量导出。"))
        self.remember_status_label = ui.WrappedLabel("")
        keyless_layout.addWidget(self.remember_status_label)

        config.addLayout(self.auth_stack)
        for widget in (personal, service, keyless):
            self.auth_stack.addWidget(widget)
        self.auth_banner = ui.Banner("authStatus", "warn")
        self.auth_status_label = self.auth_banner.message
        self.lamp = self.auth_banner.symbol
        self.lamp.setObjectName("lamp")
        config.addWidget(self.auth_banner)
        layout.addWidget(config_card)

        note = ui.Banner(
            "noteBox", "info",
            "Google 登录会在默认浏览器中完成。域名级委派和服务账号签名权限需由管理员在 Google 控制台配置。")
        layout.addWidget(note)
        layout.addStretch(1)
        return page

    def _build_settings_page(self) -> QWidget:
        page, layout = self._page()
        save = ui.button("保存设置", "primary", "save")
        save.clicked.connect(lambda: self._save_settings(show_message=True))
        layout.addLayout(ui.page_heading(
            "导出偏好", "代理与限速设置在下次启动任务时生效。", save))
        columns = QHBoxLayout()
        columns.setSpacing(16)
        proxy_card, proxy_layout = card("网络代理", "network")
        self.proxy_type_combo = ui.ComboBox()
        self.proxy_type_combo.addItems(["不使用代理", "HTTP 代理", "SOCKS5 代理"])
        proxy_layout.addLayout(field_row("代理类型", self.proxy_type_combo))
        self.proxy_host_edit = QLineEdit()
        self.proxy_host_edit.setPlaceholderText("例如 127.0.0.1")
        proxy_layout.addLayout(field_row("代理主机", self.proxy_host_edit))
        self.proxy_port_edit = QLineEdit()
        self.proxy_port_edit.setPlaceholderText("例如 8080")
        proxy_layout.addLayout(field_row("代理端口", self.proxy_port_edit))
        self.proxy_user_edit = QLineEdit()
        self.proxy_user_edit.setPlaceholderText("可选")
        proxy_layout.addLayout(field_row("用户名", self.proxy_user_edit))
        self.proxy_pass_edit = QLineEdit()
        self.proxy_pass_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.proxy_pass_edit.setPlaceholderText("可选，仅本次运行有效")
        proxy_layout.addLayout(field_row("密码", self.proxy_pass_edit))
        buttons = QHBoxLayout()
        self.proxy_test_button = ui.button("测试连接", icon="activity")
        self.proxy_test_button.clicked.connect(self._test_proxy)
        self.proxy_result_label = ui.WrappedLabel(role="message")
        buttons.addWidget(self.proxy_test_button)
        buttons.addWidget(self.proxy_result_label, 1)
        proxy_layout.addLayout(buttons)
        proxy_layout.addStretch()
        columns.addWidget(proxy_card, 1)

        quota_card, quota_layout = card("配额与限速", "gauge")
        self.auto_detect_quota_check = QCheckBox("自动探测")
        self.auto_detect_quota_check.setToolTip(
            "打开设置时查询 Gmail 每用户每分钟的配额。需启用 Cloud Quotas API，结果缓存 7 天。")
        self.quota_detect_button = ui.button("重新探测")
        self.quota_detect_button.clicked.connect(lambda: self._refresh_quota_detection(force=True))
        quota_layout.addLayout(field_row(
            "配额来源", self.auto_detect_quota_check, self.quota_detect_button))
        self.quota_detect_label = ui.WrappedLabel("尚未探测，当前使用手选配额。")
        quota_layout.addWidget(self.quota_detect_label)
        self.quota_profile_combo = ui.ComboBox()
        for profile in logic.QUOTA_PROFILES:
            self.quota_profile_combo.addItem(logic.QUOTA_PROFILE_TITLES[profile], profile)
            self.quota_profile_combo.setItemData(
                self.quota_profile_combo.count() - 1,
                logic.QUOTA_PROFILE_LABELS[profile], Qt.ToolTipRole)
        self.quota_profile_combo.currentIndexChanged.connect(
            self._on_quota_profile_changed)
        quota_layout.addLayout(field_row("配额类型", self.quota_profile_combo))
        self.quota_units_spin = ui.SpinBox()
        self.quota_units_spin.setRange(*logic.CUSTOM_QUOTA_RANGE)
        self.quota_units_spin.setSingleStep(100)
        self.quota_units_spin.setSuffix(" 单位/分钟")
        quota_layout.addLayout(field_row("自定义上限", self.quota_units_spin))
        target_box = QWidget()
        target_row = QHBoxLayout(target_box)
        target_row.setContentsMargins(0, 0, 0, 0)
        self.quota_target_slider = QSlider(Qt.Orientation.Horizontal)
        self.quota_target_slider.setAccessibleName("目标利用率")
        self.quota_target_slider.setRange(10, 100)
        self.quota_target_spin = ui.SpinBox()
        self.quota_target_spin.setAccessibleName("目标利用率")
        self.quota_target_spin.setRange(10, 100)
        self.quota_target_spin.setSuffix(" %")
        self.quota_target_slider.valueChanged.connect(
            self.quota_target_spin.setValue)
        self.quota_target_spin.valueChanged.connect(
            self.quota_target_slider.setValue)
        target_row.addWidget(self.quota_target_slider, 1)
        target_row.addWidget(self.quota_target_spin)
        quota_layout.addLayout(field_row("目标利用率", target_box))
        self.adaptive_quota_check = QCheckBox("按每个邮箱的限流情况自动调整")
        self.adaptive_quota_check.setObjectName("adaptiveQuota")
        quota_layout.addLayout(field_row("自适应限速", self.adaptive_quota_check))
        quota_layout.addWidget(ui.rule())
        quota_layout.addWidget(ui.WrappedLabel(
            "2026 年 5 月后新建的项目，每用户每分钟 6,000 单位，每封消耗 60 单位。"
            "旧项目每分钟 15,000 单位，每封消耗 5 单位。自定义上限按新项目计算用量。"
            "开启自适应后，从设定值起步，稳定时逐步提高至 100%，遇限流会降速。"
            "关闭后使用固定目标，仍会等待和重试。"))
        quota_layout.addStretch()
        columns.addWidget(quota_card, 1)
        layout.addLayout(columns)

        config_card, config_layout = card("本地配置", "disk")
        self.config_dir_label = ui.WrappedLabel(str(self.config_dir), "message")
        self.config_dir_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        open_config = ui.button("打开配置目录", icon="folder")
        open_config.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.config_dir))))
        config_layout.addLayout(field_row("配置目录", self.config_dir_label, open_config))
        self.organize_view_check = QCheckBox(
            "导出完成后自动生成整理视图（优先硬链接，失败时复制）")
        self.organize_view_check.setObjectName("organizeView")
        config_layout.addLayout(field_row("整理视图", self.organize_view_check))
        config_layout.addWidget(ui.WrappedLabel(
            "此目录保存界面设置和独立的授权文件。代理密码仅在本次运行期间使用。"))
        layout.addWidget(config_card)
        layout.addStretch(1)
        return page

    def _build_log_page(self) -> QWidget:
        page, layout = self._page()
        self.log_view = QPlainTextEdit()
        self.log_view.setObjectName("log")
        self.log_view.setAccessibleName("运行日志")
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(5000)
        self.auto_scroll = QCheckBox("自动滚动")
        self.auto_scroll.setChecked(True)
        self.auto_scroll.toggled.connect(self._scroll_log)
        clear = ui.button("清空日志", icon="trash")
        clear.clicked.connect(self.log_view.clear)
        export = ui.button("导出日志", "primary", "download")
        export.clicked.connect(self._export_log)
        layout.addLayout(ui.page_heading(
            "会话记录", "保留最近 5,000 行，可导出为本地文本文件。",
            self.auto_scroll, clear, export))
        layout.addWidget(self.log_view, 1)
        return page

    # ---------------------------------------------------------- settings
    def _apply_settings_to_ui(self) -> None:
        s = self.settings
        self.email_edit.setText(s.email)
        self.directory_page.set_admin(s.admin_email)
        self.batch_page.set_folder(s.batch_folder or str(Path.home() / "MailVault-Batch"))
        self.folder_edit.setText(s.local_folder or logic.default_backup_folder(s.email))
        self.client_secrets_edit.setText(s.client_secrets_path)
        self.sa_file_edit.setText(s.service_account_path)
        self.impersonate_edit.setText(s.impersonate_service_account)
        # No toggled handler while applying: it would save half-applied UI.
        self.remember_login_check.blockSignals(True)
        self.remember_login_check.setChecked(s.remember_login)
        self.remember_login_check.blockSignals(False)
        self.proxy_type_combo.setCurrentIndex(
            {"none": 0, "http": 1, "socks5": 2}.get(s.proxy_type, 0))
        self.proxy_host_edit.setText(s.proxy_host)
        self.proxy_port_edit.setText(str(s.proxy_port) if s.proxy_port else "")
        self.proxy_user_edit.setText(s.proxy_username)
        index = self.quota_profile_combo.findData(s.quota_profile)
        self.quota_profile_combo.setCurrentIndex(max(0, index))
        self.quota_units_spin.setValue(s.quota_units_per_minute)
        self.quota_target_spin.setValue(s.quota_target_percent)
        self.quota_target_slider.setValue(s.quota_target_percent)
        self.adaptive_quota_check.setChecked(s.adaptive_quota)
        self.auto_detect_quota_check.setChecked(s.auto_detect_quota)
        self.organize_view_check.setChecked(s.organize_view)
        self._on_quota_profile_changed()
        self.mode_radios[s.mode].setChecked(True)
        self.auth_stack.setCurrentIndex(logic.MODES.index(s.mode))
        self._refresh_sa_info()

    def _collect_settings(self) -> GuiSettings:
        s = self.settings
        s.email = self.email_edit.text().strip()
        s.admin_email = self.directory_page.admin_email()
        s.batch_folder = self.batch_page.folder()
        s.local_folder = self.folder_edit.text().strip()
        s.client_secrets_path = self.client_secrets_edit.text().strip()
        s.service_account_path = self.sa_file_edit.text().strip()
        s.impersonate_service_account = self.impersonate_edit.text().strip()
        if hasattr(self, "remember_login_check"):
            s.remember_login = self.remember_login_check.isChecked()
        s.proxy_type = ("none", "http", "socks5")[self.proxy_type_combo.currentIndex()]
        s.proxy_host = self.proxy_host_edit.text().strip()
        try:
            s.proxy_port = int(self.proxy_port_edit.text().strip() or 0)
        except ValueError:
            s.proxy_port = 0
        s.proxy_username = self.proxy_user_edit.text().strip()
        if hasattr(self, "quota_profile_combo"):
            s.quota_profile = self.quota_profile_combo.currentData() \
                or logic.QUOTA_PROFILE_NEW
            s.quota_units_per_minute = self.quota_units_spin.value()
            s.quota_target_percent = self.quota_target_spin.value()
            s.adaptive_quota = self.adaptive_quota_check.isChecked()
            s.auto_detect_quota = self.auto_detect_quota_check.isChecked()
            s.organize_view = self.organize_view_check.isChecked()
        for mode, radio in self.mode_radios.items():
            if radio.isChecked():
                s.mode = mode
        return s

    def _save_settings(self, show_message: bool = False) -> None:
        self._collect_settings()
        logic.save_settings(self.settings, self.config_dir)
        if show_message:
            self._update_quota_ui()
            self.statusBar().showMessage("设置已保存", 3000)

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        if self.process is not None or self.batch.active:
            answer = QMessageBox.question(
                self, "任务运行中",
                "当前任务仍在运行，确定要退出吗？导出进度会保存，"
                "下次打开可继续导出，已下载的邮件不会重复下载。")
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            if self.process is not None:
                self.stopping = True
                if self.current_action == "backup" and not self.cancelling:
                    self._persist_export_state("interrupted", force=True)
                self.process.kill()
                if self.process is not None:
                    self.process.waitForFinished(1500)
        self.batch.shutdown()
        self._quota_request = None
        self._save_settings()
        event.accept()

    # ------------------------------------------------------------- files
    def _choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, "选择保存目录", self.folder_edit.text() or str(Path.home()))
        if folder:
            self.folder_edit.setText(folder)
            self._check_resume()

    def _choose_credential_file(self, kind: str) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 JSON 文件", str(Path.home()), "JSON 文件 (*.json);;所有文件 (*)")
        if not path:
            return
        if kind == "client_secrets":
            self.client_secrets_edit.setText(path)
        else:
            self.sa_file_edit.setText(path)
            self._refresh_sa_info()
        self._stage_credentials()
        self._save_settings()
        self._refresh_auth_status()

    def _clear_client_secrets(self) -> None:
        self.client_secrets_edit.setText("")
        self._stage_credentials()
        self._save_settings()
        self._refresh_auth_status()

    def _stage_credentials(self) -> logic.ClientSecretsStageResult:
        """Stage credential files where the core expects them.

        Personal mode resolves user-picked file > built-in client and
        copies the winner to <config>/client_secrets.json; switching
        clients invalidates authorizations bound to the old client.
        """
        s = self._collect_settings()
        try:
            result = logic.stage_client_secrets(s.client_secrets_path,
                                                self.config_dir)
        except OSError:
            self._log("无法把 OAuth 客户端写入配置目录，请检查目录权限。")
            result = logic.ClientSecretsStageResult(
                logic.ClientSecretsResolution(
                    error="无法把 OAuth 客户端写入配置目录，请检查目录权限。"))
        resolution = result.resolution
        if resolution.error:
            self._log(resolution.error)
        elif result.staged:
            source_text = ("自选" if resolution.source == logic.CLIENT_SOURCE_CUSTOM
                           else "内置")
            self._log(f"OAuth 客户端：{source_text}（已载入配置目录）")
        if result.invalidated_credentials:
            self.authorized = False
            self._log("客户端已切换，旧授权已失效（原凭证改名保留）："
                      + "、".join(result.invalidated_credentials)
                      + "，请重新授权。")
            self.statusBar().showMessage(
                "客户端已切换，旧授权已失效，请重新授权", 6000)
        source, target = (s.service_account_path,
                          self.config_dir / "oauth2service.json")
        if s.mode == logic.MODE_SERVICE_ACCOUNT and source and Path(source).is_file() and not (
                target.exists()
                and Path(source).resolve() == target.resolve()):
            shutil.copyfile(source, target)
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
            self._log(f"已载入凭据文件：{target.name}")
        return result

    def _refresh_sa_info(self) -> None:
        info = logic.read_sa_public_info(self.sa_file_edit.text().strip()) \
            if hasattr(self, "sa_file_edit") else {}
        if info.get("client_email"):
            self.sa_info_label.setText(
                f"服务账号：{info['client_email']}    客户端 ID：{info.get('client_id', '—')}")
        elif hasattr(self, "sa_info_label"):
            self.sa_info_label.setText("")

    def _open_backup_folder(self) -> None:
        folder = self.folder_edit.text().strip()
        if folder and Path(folder).is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))
        else:
            QMessageBox.information(self, "保存目录", "保存目录尚不存在，开始导出后会自动创建。")

    def _export_log(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "导出日志", str(Path.home() / "MailVault.log"), "日志文件 (*.log *.txt)")
        if path:
            Path(path).write_text(self.log_view.toPlainText(), encoding="utf-8")
            self.statusBar().showMessage(f"日志已导出：{path}", 4000)

    # --------------------------------------------------- quota / resume
    def _update_batch_quota(self) -> None:
        settings = self._collect_settings()
        account = quota_detect.service_account_for(settings)
        result = self._quota_result
        source = self.quota_detect_label.text()
        if self._quota_display_account != account:
            # Opening the batch page must not issue a probe or show a different
            # service account's previous result.
            result = quota_detect.load_cache(self.config_dir, account)
            source = "尚未探测，当前使用手选配额。"
        if result:
            manual = (account in self._manual_quota_for or settings.quota_profile != result.profile
                      or settings.quota_limit != result.value)
            choice = "手选配额" if manual else "与探测值一致"
            source = f"{choice} · 上次探测 {result.value:,} 单位/分钟（{result.source}）"
        self.batch_page.set_quota(settings, source)

    def _set_quota_source(self, text: str, result: quota_detect.QuotaDetection | None = None) -> None:
        self._quota_display_account = quota_detect.service_account_for(self.settings)
        self._quota_result = result
        self.quota_detect_label.setText(text)
        self._update_batch_quota()

    def _mark_manual_quota(self) -> None:
        if self._quota_request:
            self._quota_request.edited = True
        self._manual_quota_for.add(quota_detect.service_account_for(self.settings))
        self._update_batch_quota()

    def _on_auto_detect_toggled(self, checked: bool) -> None:
        if not checked:
            self._quota_request = None
        self._save_quota_settings()
        self._refresh_quota_detection()

    def _save_quota_settings(self) -> None:
        try:
            self._save_settings()
        except OSError:
            self._log("未能保存配额设置，请检查配置目录权限。")

    def _show_quota_detection(self, result: quota_detect.QuotaDetection) -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(result.detected_at))
        text = f"上次探测 {result.value:,} 单位/分钟 · {result.source} · {stamp}"
        if result.profile == logic.QUOTA_PROFILE_CUSTOM:
            text += " · 非标准值，按自定义处理"
        self._set_quota_source(text, result)

    def _quota_detection_failed(self, reason: str, diagnostics=None) -> None:
        hint = "，详情见运行日志" if diagnostics else ""
        self._set_quota_source(f"{reason}，已沿用手动配额类型{hint}。")
        self._log(f"配额自动探测失败：{reason}；已沿用手动配额类型。")
        for line in diagnostics or []:
            self._log(line)

    def _refresh_quota_detection(self, *, force: bool = False) -> None:
        settings = replace(self._collect_settings())
        account = quota_detect.service_account_for(settings)
        pending = self._quota_request
        if pending and pending.mode == settings.mode and pending.account == account:
            self._update_batch_quota()
            return
        self._quota_request = None
        self.quota_detect_button.setEnabled(bool(account))
        if not account:
            self._set_quota_source(
                "个人模式使用手选配额。" if settings.mode == logic.MODE_PERSONAL
                else "尚未探测，请先配置服务账号。")
            return
        if not force:
            cached = quota_detect.load_cache(self.config_dir, account)
            if cached:
                # The user may have picked a different profile since the last probe.
                self._show_quota_detection(cached)
                return
            if not settings.auto_detect_quota or account in self._manual_quota_for:
                self._set_quota_source("尚未探测，当前使用手选配额。")
                return
        status = remember.login_status(self.config_dir) if settings.remember_login else None
        if not status or self.login_expired:
            self._quota_detection_failed(quota_detect.NO_LOGIN)
            return
        if not remember.binding_matches(status, account):
            self._quota_detection_failed(quota_detect.WRONG_ACCOUNT)
            return

        self._quota_request = request = _QuotaRequest(settings.mode, account)
        self.quota_detect_button.setEnabled(False)
        self._set_quota_source("正在查询 Gmail 每用户每分钟的配额…")
        password = self.proxy_pass_edit.text()
        config_dir = self.config_dir

        def run():
            diagnostics = []
            try:
                result, reason = quota_detect.detect_quota(
                    settings, config_dir, proxy_password=password, diagnostics=diagnostics)
            except Exception:
                result, reason = None, "无法读取配额信息"
            self.quota_detect_done.emit(request, result, reason, diagnostics)

        threading.Thread(target=run, daemon=True).start()

    def _on_quota_detect_done(self, request: _QuotaRequest,
                              result: quota_detect.QuotaDetection | None, reason: str,
                              diagnostics=None) -> None:
        # A later visit with a different account or a cancelled request supersedes this one.
        if self._quota_request is not request:
            return
        self._quota_request = None
        self.quota_detect_button.setEnabled(True)
        settings = self._collect_settings()
        account = quota_detect.service_account_for(settings)
        if settings.mode != request.mode or account != request.account:
            return
        if result is None:
            self._quota_detection_failed(reason, diagnostics)
            return
        status = remember.login_status(self.config_dir)
        if (result.service_account != account or self.login_expired or not status
                or not remember.binding_matches(status, account)):
            self._quota_detection_failed("操作者登录已变更")
            return
        self._show_quota_detection(result)
        try:
            quota_detect.save_cache(self.config_dir, result)
        except OSError:
            self._log("未能保存配额探测结果，请检查配置目录权限。")
        if request.edited:
            self._log("配额探测期间已手动修改配额，保留手动设置。")
            return
        self._manual_quota_for.discard(account)
        with QSignalBlocker(self.quota_profile_combo), QSignalBlocker(self.quota_units_spin):
            self.quota_profile_combo.setCurrentIndex(
                self.quota_profile_combo.findData(result.profile))
            self.quota_units_spin.setValue(result.value)
        self._on_quota_profile_changed()
        self._save_quota_settings()
        self._update_batch_quota()
        self._update_quota_ui()
        self._log(f"配额自动探测成功：每用户每分钟 {result.value:,} 单位。")

    def _on_quota_profile_changed(self, _index: int = 0) -> None:
        if not hasattr(self, "quota_units_spin"):
            return
        profile = self.quota_profile_combo.currentData()
        self.quota_units_spin.setEnabled(
            profile == logic.QUOTA_PROFILE_CUSTOM)

    def _update_backup_button_label(self) -> None:
        """Completed/existing backup in this folder reruns incrementally."""
        folder = self.folder_edit.text().strip()
        email = self.email_edit.text().strip()
        existing = bool(folder) and (Path(folder) / "msg-db.sqlite").is_file()
        if not existing and folder:
            saved = logic.load_export_state(folder)
            existing = bool(saved and saved.status == "completed" and saved.email
                            and saved.email.casefold() == email.casefold())
        self.backup_button.setText("再次增量导出" if existing else "开始导出")
        self.backup_button.setToolTip(
            "增量核验已有备份，只补导新增或缺损邮件。" if existing else "")

    def _check_resume(self) -> None:
        if self.process is not None or not hasattr(self, "resume_box"):
            return
        folder = self.folder_edit.text().strip()
        email = self.email_edit.text().strip()
        state = logic.detect_unfinished(folder, email)
        self.export_state = state
        self.backup_button.setVisible(state is None)
        self._update_backup_button_label()
        if state is None:
            if not self.resume_box.isHidden():
                self.resume_box.hide()
                self.sync_label.clear()
                self.progress_status.setText(IDLE_PROGRESS)
                self._set_progress_tone("info")
                self.progress_bar.setValue(0)
                for value in self.stat_values.values():
                    value.setText("—")
                for total in self.stat_totals.values():
                    total.clear()
            self._update_form_actions()
            return
        status_text = {
            "running": "上次导出未完成（程序曾中断）",
            "interrupted": "上次导出已暂停",
            "rate_limited": "上次导出因 Google 限速中断",
            "failed": "上次导出失败",
        }.get(state.status, "上次导出未完成")
        tone = "bad" if state.status == "failed" else "warn"
        self.resume_box.set_state(tone)
        self._set_progress_tone(tone)
        instruction = (f"请在下方填写 {state.email} 后继续导出。"
                       if state.email and not email else "继续导出时会跳过已保存的邮件。")
        self.resume_label.setText(f"{status_text}。{instruction}")
        self.resume_box.setVisible(True)
        self._update_form_actions()
        # Show saved progress so the numbers are visible before resuming.
        self.progress.total = state.total
        self.progress.already = state.already_exported
        self.progress.backed_up = state.downloaded
        self.progress.to_backup = max(
            0, state.total - state.already_exported)
        self._update_progress_ui()
        if state.total:
            self.progress_bar.setValue(
                min(99, int(state.exported * 100 / state.total)))
        remaining = f"剩余 {state.remaining:,} 封" if state.total else "总数待统计"
        retry = f"，其中 {state.failed:,} 封待重试" if state.failed else ""
        self.progress_status.setText(f"已导出 {state.exported:,} 封，{remaining}{retry}。")

    def _persist_export_state(self, status: str, force: bool = False) -> None:
        if self.current_action != "backup" or self.cancelling:
            return
        folder, email = self._backup_target or (
            self.folder_edit.text().strip(), self.email_edit.text().strip())
        if not folder:
            return
        now = time.time()
        if not force and now - self._state_saved_at < 2.0:
            return
        self._state_saved_at = now
        previous = self.export_state
        state = logic.ExportState(
            email=email,
            total=(self.progress.total if status == "completed" else
                   self.progress.total or (previous.total if previous else 0)),
            already_exported=self.progress.already,
            downloaded=self.progress.backed_up,
            failed=self.progress.failed,
            status=status,
            started_at=previous.started_at if previous else "",
        )
        if not logic.save_export_state(folder, state):
            self._log("未能保存导出状态，请检查目录权限和剩余空间。已提交的邮件仍可复用。")
        self.export_state = state

    def _update_quota_ui(self) -> None:
        if not hasattr(self, "quota_bar"):
            return
        quota = self.progress.quota
        # Before the core reports, show the configured limit.
        reported = bool(quota.state or quota.total_calls or quota.used_window)
        if not reported:
            profile = self.settings.quota_profile
            limit = self.settings.quota_limit
            quota.limit = limit
            quota.target_percent = self.settings.quota_target_percent
            quota.adaptive = self.settings.adaptive_quota
            quota.target_limit = int(
                limit * self.settings.quota_target_percent / 100)
            quota.remaining_units = limit
            quota.cost_per_message = logic.QUOTA_COST_PER_MESSAGE.get(
                profile, 60)
            quota.remaining_messages = limit // quota.cost_per_message
        percent = min(100, int(round(quota.percent)))
        self.quota_bar.setValue(percent)
        state = "bad" if quota.percent >= 90 else \
            "warn" if quota.percent >= 70 else "ok"
        ui.set_state(self.quota_bar, state)
        remaining_value = self.quota_values["remaining"]
        ui.set_state(remaining_value, state if reported else "")
        target = f"{'自适应' if quota.adaptive else '固定'}目标 {quota.target_percent}%"
        if not reported:
            usage = f"每分钟上限 {quota.limit:,} 单位"
            ui.set_metric(remaining_value, "—")
            self.quota_details["remaining"].setText("获取用量后显示")
        else:
            prefix = "已用" if self.current_action else "上次记录"
            usage = f"{prefix} {quota.used_window:,} / {quota.limit:,}（{quota.percent:g}%）"
            if quota.percent >= 90:
                usage += "已达上限" if quota.percent >= 100 else "接近上限"
            ui.set_metric(remaining_value, f"{quota.remaining_units:,}")
            self.quota_details["remaining"].setText(f"单位，约 {quota.remaining_messages:,} 封")
        self.quota_used_label.setText(f"{usage} · {target}")
        exporting = self.current_action == "backup" and quota.state not in ("complete", "daily_limit")
        rate = logic.messages_per_minute(self.rate_samples) if exporting else 0
        ui.set_metric(self.quota_values["rate"], f"{rate:,.0f}" if rate else "—")
        remaining = self.progress.remaining
        if not remaining and self.progress.to_backup:
            remaining = max(0, self.progress.to_backup
                            - self.progress.backed_up)
        eta = logic.eta_seconds(remaining, rate, quota) if exporting and remaining else None
        ui.set_metric(self.quota_values["eta"], logic.format_duration(eta))
        ui.set_metric(self.quota_values["cumulative"], f"{quota.total_units:,}")
        self.quota_details["cumulative"].setText(f"单位，{quota.total_calls:,} 次调用")
        self._refresh_wait_label()

    def _refresh_wait_label(self) -> None:
        if not hasattr(self, "quota_wait_label"):
            return
        remaining = self.wait_deadline - time.time()
        if remaining > 0:
            self.quota_wait_label.setText(
                f"限速等待中，约 {int(remaining) + 1} 秒后自动继续…")
        elif self.progress.quota.state == "daily_limit":
            self.quota_wait_label.setText("今日配额已用完，请在配额重置后继续导出。")
        else:
            self.quota_wait_label.setText("")
        self.quota_wait_label.setVisible(bool(self.quota_wait_label.text()))

    def _on_tick(self) -> None:
        if self.process is not None:
            self._update_quota_ui()
        else:
            self._refresh_wait_label()

    # -------------------------------------------------------------- auth
    def _edit_target(self) -> None:
        self._goto_page(0)
        self.email_edit.setFocus()
        self.email_edit.selectAll()

    def _update_form_actions(self) -> None:
        """Reflect local form requirements without probing files or login on each keystroke."""
        idle = self.email_edit.isEnabled()
        email = self.email_edit.text().strip()
        valid = bool(logic.EMAIL_RE.fullmatch(email))
        folder = self.folder_edit.text().strip()
        email_hint = "请填写完整的邮箱地址" if email else "必填"
        self.email_hint.setText("" if valid else email_hint)
        ui.set_state(self.email_hint, "warn" if email and not valid else "")
        self.folder_hint.setText("" if folder else "请选择保存目录")
        self.folder_edit.setToolTip(folder)
        self.count_button.setEnabled(idle and valid)
        self.backup_button.setEnabled(idle and valid and bool(folder))
        self.resume_button.setEnabled(idle and valid and bool(folder))
        self.organize_button.setEnabled(idle and bool(folder))
        self.open_folder_button.setEnabled(bool(folder))

        mode = logic.MODES[self.auth_stack.currentIndex()]
        if mode == logic.MODE_KEYLESS:
            address = self.impersonate_edit.text().strip()
            ready = bool(logic.SA_EMAIL_RE.fullmatch(address))
            hint = "请填写完整的服务账号邮箱，例如 backup@project-id.iam.gserviceaccount.com。"
            self.service_email_hint.setText(hint if address and not ready else "")
            self.service_email_hint.setVisible(bool(address) and not ready)
        else:
            self.auth_target.setText(email if valid else "请先在「邮件导出」填写有效的邮箱地址。")
            ui.set_state(self.auth_target, "" if valid else "warn")
            self.edit_target_button.setText("更改邮箱" if email else "填写邮箱")
            if mode == logic.MODE_PERSONAL:
                ready = valid and (self.client_resolution.available
                                   or bool(self.client_secrets_edit.text().strip()))
            else:
                ready = valid and bool(self.sa_file_edit.text().strip())
        self.authorize_button.setEnabled(idle and ready)
        self.reauthorize_button.setEnabled(idle and ready)
        self._show_auth_feedback()
        self.auth_guide.setVisible(idle and self.resume_box.isHidden()
                                   and self.auth_banner.property("state") != "ok"
                                   and not (mode == logic.MODE_SERVICE_ACCOUNT and ready))

    def _on_mode_changed(self, mode: str) -> None:
        current = logic.MODES.index(mode)
        # Do not reserve space for the personal-mode controls in shorter modes.
        for index in range(self.auth_stack.count()):
            vertical = QSizePolicy.Preferred if index == current else QSizePolicy.Ignored
            self.auth_stack.widget(index).setSizePolicy(QSizePolicy.Preferred, vertical)
        self.auth_stack.setCurrentIndex(current)
        self.target_row.setVisible(mode != logic.MODE_KEYLESS)
        self.reauthorize_button.setVisible(mode != logic.MODE_SERVICE_ACCOUNT)
        self.auth_guide.message.setText(
            "请先填写服务账号邮箱，用操作者账号登录。批量导出可在登录后到「组织邮箱」勾选邮箱。"
            if mode == logic.MODE_KEYLESS else
            "批量导出请先选择「Workspace 无密钥只读」并登录，再到「组织邮箱」勾选邮箱。\n"
            "使用个人 Gmail 或密钥文件时，请先填写下方邮箱地址，再前往授权。")
        self.authorize_button.setText(
            "检查授权" if mode == logic.MODE_SERVICE_ACCOUNT else "前往 Google 授权")
        self.authorized = False
        self._refresh_auth_status()

    def _display_target(self) -> tuple[str, str, str]:
        """An earlier successful check only describes the displayed mailbox and client."""
        mode = logic.MODES[self.auth_stack.currentIndex()]
        if mode == logic.MODE_KEYLESS:
            return mode, self.impersonate_edit.text().strip(), ""
        file = self.sa_file_edit if mode == logic.MODE_SERVICE_ACCOUNT else self.client_secrets_edit
        return mode, self.email_edit.text().strip(), file.text().strip()

    def _refresh_auth_status(self) -> None:
        s = self._collect_settings()
        state, text = "warn", "待授权"
        if s.mode == logic.MODE_KEYLESS:
            status = remember.login_status(self.config_dir)
            if not remember.supported():
                state, text = "bad", "无密钥登录需要 Windows，请在 Windows 上运行桌面版"
            elif status and not remember.binding_matches(status, s.impersonate_service_account):
                text = "已记住的登录绑定了其他服务账号，请重新授权"
            elif self.login_expired and status:
                text = "登录已失效，请在本页重新授权"
            elif s.remember_login and status:
                state, text = "ok", "已登录。可到「组织邮箱」获取清单，或在「批量导出」导入名单。"
            else:
                text = "未登录，请填写服务账号邮箱后点击「前往 Google 授权」"
        elif self.authorized and self._verified_target == self._display_target():
            state, text = "ok", "已授权"
        elif s.mode == logic.MODE_PERSONAL:
            resolution = logic.resolve_client_secrets(s.client_secrets_path)
            cfg = self.config_dir / f"{s.email}.cfg" if logic.EMAIL_RE.fullmatch(s.email) else None
            if resolution.error:
                state, text = "bad", "客户端文件不可用，请检查路径或重新选择有效的 JSON 文件"
            elif cfg and cfg.is_file():
                matches = logic.credential_matches_client(
                    self.config_dir, s.email, resolution.client_id)
                if matches is False:
                    state, text = "warn", "客户端已切换，需重新授权"
                else:
                    state, text = "ok", "已授权（本地凭证）"
            elif resolution.available:
                source_text = ("自选客户端" if resolution.source
                               == logic.CLIENT_SOURCE_CUSTOM else "内置客户端")
                text = f"待授权（{source_text}，点「前往 Google 授权」登录）"
            else:
                state, text = "bad", "请在「高级选项」中选择 OAuth 客户端 JSON 文件"
        elif s.mode == logic.MODE_SERVICE_ACCOUNT:
            if not s.service_account_path:
                state, text = "bad", "请选择服务账号密钥 JSON 文件"
            else:
                text = "待检查授权"
        self._refresh_remember_status(s)
        pill = {"ok": "已授权", "bad": "授权配置不完整", "warn": "待授权"}[state]
        if state == "warn" and s.mode == logic.MODE_KEYLESS:
            pill = "登录已失效" if self.login_expired and status else "未登录"
        elif state == "warn" and s.mode == logic.MODE_SERVICE_ACCOUNT:
            pill = "待检查授权"
        self._auth_feedback = self._display_target(), state, pill, text
        self._update_form_actions()

    def _show_auth_feedback(self) -> None:
        target, state, pill, text = self._auth_feedback
        mode = target[0]
        if self.current_action == "authorize":
            state, pill = "info", "正在检查授权"
            text = ("正在检查服务账号的邮箱访问权限…" if mode == logic.MODE_SERVICE_ACCOUNT else
                    "如果浏览器打开 Google 登录页，请完成授权后返回本窗口。")
        elif target != self._display_target():
            state, pill, text = "warn", "待检查", "账号信息已更改，填写完成后将更新授权状态。"
        self.auth_status_label.setText(f"{logic.MODE_LABELS[mode]} · {text}")
        self.auth_banner.set_state(state)
        tooltip = self.auth_status_label.text()
        if self.stack.currentIndex() in (4, 5) and mode != logic.MODE_KEYLESS:
            state, pill = "warn", "需无密钥授权"
            tooltip = "请到「账号与授权」选择「Workspace 无密钥只读」，用操作者账号登录。"
        self.auth_pill.setText(pill)
        self.auth_pill.setToolTip(tooltip)
        ui.set_state(self.auth_pill, state)

    def _refresh_remember_status(self, s: GuiSettings) -> None:
        if not hasattr(self, "remember_status_label"):
            return
        status = remember.login_status(self.config_dir)
        self.logout_button.setEnabled(self.process is None and (
            remember.login_path(self.config_dir).exists() or self.batch.authorized))
        if not remember.supported():
            text = "当前系统不支持记住登录，无法跨任务共享授权。请使用 Windows 版。"
        elif self.login_expired and status and remember.binding_matches(status, s.impersonate_service_account):
            text = "登录已失效，请点「重新授权」。"
        elif status is None:
            text = "未记住登录。开启后，登录凭证经 Windows 加密保存在本机配置目录，绑定当前 Windows 账号。"
        else:
            who = status["operator_email"] or "操作者"
            text = (f"已记住 {who} 的登录（服务账号 {status['service_account']}），"
                    "启动任务时会检查登录状态。")
            if s.impersonate_service_account.strip().lower() \
                    != status["service_account"]:
                text += "当前填写的服务账号与已记住的不一致，启动时需重新授权。"
        self.remember_status_label.setText(text)

    def _on_remember_toggled(self, checked: bool) -> None:
        if not checked:
            self._clear_remembered_login("已关闭记住登录，保存的登录凭证已删除。")
        self._save_settings()
        self._refresh_auth_status()

    def _clear_remembered_login(self, message: str) -> bool:
        if self.process is not None:
            QMessageBox.information(
                self, "任务运行中", "请先停止当前任务，再退出登录。")
            self.remember_login_check.setChecked(True)
            return False
        if self.batch.active:
            # Logging out must also drop the batch core's in-memory login.
            self._log("退出登录：同步停止批量任务与批量核心…")
        self.batch.shutdown()
        self.batch.authorized = False
        self.authorized = False
        self.login_expired = False
        if not remember.clear_login(self.config_dir) and remember.login_path(self.config_dir).exists():
            self.remember_login_check.setChecked(True)
            QMessageBox.warning(self, "未能清除登录", "登录文件删除失败，请检查配置目录权限后重试。")
            return False
        self._log(message)
        self.statusBar().showMessage(message, 4000)
        return True

    def _logout(self) -> None:
        self._clear_remembered_login("已退出登录，下次启动任务需重新授权。")
        self._refresh_auth_status()

    def _authorize(self) -> None:
        # The auth page is the only browser-login entry. Keyless login is
        # stored (DPAPI) and shared by single, directory and batch tasks,
        # so remember-login is switched on for the unified flow.
        s = self._collect_settings()
        if s.mode == logic.MODE_KEYLESS and not s.remember_login:
            self.remember_login_check.setChecked(True)
            self._log("已开启记住登录：授权后单箱、组织清单与批量共用同一登录。")
        self._start("authorize")

    def _reauthorize(self) -> None:
        s = self._collect_settings()
        problems = logic.validate_settings(s, "authorize")
        if problems:
            QMessageBox.warning(self, "请先完善配置", "\n".join(problems))
            return
        if s.mode == logic.MODE_PERSONAL and logic.EMAIL_RE.fullmatch(s.email):
            cfg = self.config_dir / f"{s.email}.cfg"
            if cfg.is_file():
                answer = QMessageBox.question(
                    self, "重新授权",
                    "将删除本地保存的授权凭证，并在系统浏览器中重新登录授权。继续吗？")
                if answer != QMessageBox.StandardButton.Yes:
                    return
                try:
                    cfg.unlink()
                except OSError:
                    QMessageBox.warning(self, "未能清除登录", "请检查配置目录权限后重试。")
                    return
                self._log("已删除本地授权凭证，准备重新授权。")
        elif s.mode == logic.MODE_KEYLESS:
            if not self._clear_remembered_login("已清除记住的登录，准备重新授权。"):
                return
        self.authorized = False
        self._refresh_auth_status()
        self._authorize()

    # -------------------------------------------------------------- core
    def _core_command(self) -> list[str]:
        if getattr(sys, "frozen", False):
            return [sys.executable, "--gyb-core"]
        core = Path(__file__).resolve().parent / "gyb.py"
        return [sys.executable, "-u", str(core)]

    def _start(self, action: str) -> None:
        if self.process is not None or self.batch.active or self.organizing:
            QMessageBox.information(self, "任务运行中", "已有任务在运行，请等待完成或先停止。")
            return
        s = self._collect_settings()
        if action != "authorize" and s.mode == logic.MODE_KEYLESS and not s.remember_login:
            QMessageBox.information(self, "尚未登录", "请到「账号与授权」页登录后再试。")
            self._goto_page(1)
            return
        problems = logic.validate_settings(s, action)
        if problems:
            QMessageBox.warning(self, "请先完善配置", "\n".join(problems))
            if action in ("authorize", "check-service-account"):
                self._goto_page(1)
            return
        self._save_settings()
        stage_result = self._stage_credentials()
        if s.mode == logic.MODE_PERSONAL and not stage_result.staged:
            QMessageBox.warning(
                self, "OAuth 客户端不可用",
                stage_result.resolution.error
                or "缺少 OAuth 客户端文件，请在「账号与授权」页高级选项中导入。")
            self._goto_page(1)
            self._refresh_auth_status()
            return
        if action == "authorize" and s.mode == logic.MODE_KEYLESS:
            self.batch.shutdown()
        if action == "backup":
            try:
                Path(s.local_folder).mkdir(parents=True, exist_ok=True)
            except OSError:
                QMessageBox.warning(self, "无法使用保存目录", "请检查目录路径和写入权限。")
                return
            self._backup_target = (s.local_folder, s.email)
            self.export_state = logic.detect_unfinished(s.local_folder, s.email)

        args = logic.build_core_args(s, action, self.config_dir)
        self.current_action = action
        self.full_output = ""
        self.output_buffer = ""
        self.output_decoder.reset()
        self.progress = logic.Progress()
        self.rate_samples = []
        self.wait_deadline = 0.0
        self.stopping = False
        self.cancelling = False
        if action == "backup":
            self.resume_box.setVisible(False)
            # Wait for core progress before replacing another session's state.
        self._update_progress_ui()
        self._update_quota_ui()

        process = QProcess(self)
        process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        process.setProcessEnvironment(self.core_environment())
        process.readyReadStandardOutput.connect(self._on_output)
        process.finished.connect(self._on_finished)
        process.errorOccurred.connect(self._on_process_error)
        self.process = process
        self._set_running(True)
        labels = {"count": "统计数量", "backup": "导出全部邮件",
                  "authorize": "授权", "check-service-account": "检查服务账号授权"}
        prompt = ("如浏览器打开 Google 登录页，请完成授权后返回本窗口。"
                  if action == "authorize" and s.mode != logic.MODE_SERVICE_ACCOUNT else "")
        self.progress_status.setText(f"正在{labels[action]}…" + prompt)
        self.statusBar().showMessage(f"正在{labels[action]}…" + prompt)
        self._log(f"启动核心：{labels[action]}（模式：{logic.MODE_LABELS[s.mode]}）")
        command = self._core_command()
        process.start(command[0], command[1:] + args)
        stdin_text = logic.stdin_for_mode(s.mode) if action == "authorize" else ""
        if stdin_text:
            process.write(stdin_text.encode("utf-8"))

    def core_environment(self) -> QProcessEnvironment:
        # Collect first: the core must use the proxy currently shown in
        # the form, not whatever was last saved.
        settings = self._collect_settings()
        env = QProcessEnvironment.systemEnvironment()
        env.insert("PYTHONUNBUFFERED", "1")
        env.insert("GYB_GUI", "1")
        env.insert("GYB_NO_CONSOLE_AUTH", "1")
        env.insert("PYTHONUTF8", "1")
        env.insert("PYTHONIOENCODING", "utf-8")
        ca = logic.bundled_ca_certs()
        if ca:
            # Batch core imports httplib2 before gyb.py can set these;
            # without them its default CA path dangles in the frozen exe.
            for name in ("HTTPLIB2_CA_CERTS", "SSL_CERT_FILE",
                         "REQUESTS_CA_BUNDLE", "DEFAULT_CA_BUNDLE_PATH"):
                env.insert(name, ca)
        proxy = logic.proxy_env(settings, self.proxy_pass_edit.text())
        if proxy:
            for key, value in proxy.items():
                env.insert(key, value)
        else:
            # "No proxy" must not silently inherit a system proxy the
            # settings page says is off.
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy",
                        "https_proxy", "ALL_PROXY", "all_proxy"):
                env.remove(key)
        return env

    def _stop(self) -> None:
        if self.process is None:
            return
        self.stopping = True
        self._log("正在暂停导出…" if self.current_action == "backup" else "正在停止操作…")
        process = self.process
        process.terminate()
        if not process.waitForFinished(3000):
            process.kill()

    def _cancel_task(self) -> None:
        """Cancel differs from pause: no unfinished banner/state remains,
        but exported EML is kept and a fresh export skips saved mail."""
        process = self.process
        if self.batch.active or self.organizing or self.stopping:
            return
        if process is not None:
            if self.current_action != "backup":
                return
        elif self.resume_box.isHidden() or self.export_state is None:
            return
        keep = ("如需稍后继续，请使用「暂停（可续传）」。"
                if process is not None else "如需保留续传提示，请关闭此对话框。")
        if QMessageBox.question(
                self, "取消任务",
                "确定要取消本次导出任务吗？\n\n"
                "取消后将清除未完成提示和任务状态。已导出的邮件会保留，重新导出时会自动跳过。\n"
                + keep,
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No) != QMessageBox.Yes:
            return
        # A modal dialog runs a nested event loop. The export may already
        # have finished while the user was deciding.
        if self.process is not process:
            return
        self.cancelling = True
        if process is not None:
            self.stopping = True
            self._log("用户取消导出任务，正在停止核心程序…")
            process.terminate()
            if not process.waitForFinished(3000):
                process.kill()
            return
        self._finish_cancel()

    def _finish_cancel(self) -> None:
        folder, email = self._backup_target or (
            self.folder_edit.text().strip(), self.email_edit.text().strip())
        self.cancelling = False
        self.stopping = False
        # Do not remove another window's marker, including when a second
        # export has taken the same folder since this banner was shown.
        try:
            with directory_lock(folder):
                state = logic.load_export_state(folder)
                if state and state.unfinished:
                    if ((email and state.email and state.email.casefold() != email.casefold())
                            or state != self.export_state or not logic.clear_export_state(folder)):
                        raise OSError
                elif logic.export_state_path(folder).exists():
                    raise OSError
        except (OSError, SystemExit):
            self._check_resume()
            QMessageBox.warning(self, "未清除任务状态",
                                "目录正在使用、任务状态已变化或无删除权限。已保留原状态和邮件，请核对后重试。")
            return
        self.export_state = None
        self.resume_box.hide()
        self._update_form_actions()
        self.cancel_button.hide()
        self.backup_button.setVisible(True)
        self._update_backup_button_label()
        self.progress = logic.Progress()
        self._update_progress_ui()
        self._update_quota_ui()
        self._set_progress_tone("warn")
        self.progress_status.setText(
            "任务已取消。已导出的邮件保留在保存目录，重新导出会跳过已保存邮件。")
        self.statusBar().showMessage("任务已取消")
        self._log("导出任务已取消，未完成状态已清除，已导出邮件保留。")

    def _set_running(self, running: bool) -> None:
        single = running and self.process is not None
        backup = single and self.current_action == "backup"
        for widget in (self.email_edit, self.folder_edit, self.folder_button,
                       self.batch_page.organize_button, self.resume_cancel_button):
            widget.setEnabled(not running)
        self.stack.widget(1).setEnabled(not single)
        self._update_form_actions()
        if single:
            self._set_progress_tone("info")
        self.stop_button.setText("暂停（可续传）" if backup else "停止操作")
        self.stop_button.setEnabled(single)
        self.stop_button.setVisible(single)
        self.cancel_button.setEnabled(backup)
        self.cancel_button.setVisible(backup)
        self.backup_button.setVisible(self.resume_box.isHidden() and self.stop_button.isHidden())

    def _on_output(self) -> None:
        if self.process is None:
            return
        # Incremental decode: a multibyte character split across pipe
        # chunks must not turn into replacement characters.
        chunk = self.output_decoder.decode(
            bytes(self.process.readAllStandardOutput()))
        self.output_buffer += chunk
        # Core progress uses carriage returns; treat both as line breaks.
        parts = self.output_buffer.replace("\r", "\n").split("\n")
        self.output_buffer = parts.pop()
        for line in parts:
            self._handle_line(line)

    def _handle_line(self, line: str) -> None:
        text = line.strip()
        if not text:
            return
        # Filter completed lines so neither a split token nor the diagnostic
        # buffer bypasses redaction when stderr is merged with stdout.
        if _SECRET_LINE.search(text):
            text = "已隐藏一行含敏感凭据的核心输出。"
        self.full_output = (self.full_output + text + "\n")[-131072:]
        if text.startswith("GYB-STATUS "):
            # Sync events must not restart the previous retry countdown.
            previous = self.progress.quota
            if logic.parse_progress_line(text, self.progress):
                self.sync_label.setText(self.progress.sync_text)
                quota = self.progress.quota
                if quota is previous:
                    self._update_progress_ui()
                    return
                if quota.waiting:
                    self.wait_deadline = time.time() + quota.wait_seconds
                else:
                    self.wait_deadline = 0.0
                self._update_quota_ui()
            return
        if not text.startswith("backed up "):
            self._log(text)
        if logic.parse_progress_line(text, self.progress):
            self.rate_samples.append(
                (time.time(), self.progress.backed_up
                 + self.progress.refreshed))
            self.rate_samples = self.rate_samples[-200:]
            self._update_progress_ui()
            self._update_quota_ui()
            if self.current_action == "backup":
                self._persist_export_state("running")
        if "authentication flow has completed" in text.lower():
            self.authorized = True
            self._verified_target = self._display_target()
            self._refresh_auth_status()
            self.progress_status.setText("授权完成，正在继续…")

    def _set_progress_tone(self, tone: str) -> None:
        ui.set_state(self.progress_bar, tone)
        ui.set_state(self.progress_percent, tone)
        ui.set_state(self.progress_status, tone)

    def _update_progress_ui(self) -> None:
        p = self.progress
        self.sync_label.setText(p.sync_text)
        self.progress_bar.setValue(p.percent)
        finished = p.phase == "done" and p.count_result is None
        for key, count in (("total", p.total), ("already", p.already)):
            self.stat_values[key].setText(f"{count:,}" if count or finished else "—")
        for key, count, total in (("backed", p.backed_up, p.to_backup),
                                  ("refresh", p.refreshed, p.to_refresh)):
            known = count or total or (key == "backed" and finished)
            self.stat_values[key].setText(f"{count:,}" if known else "—")
            self.stat_totals[key].setText(f"共 {total:,}" if total else "")
        if p.phase == "listing":
            self.progress_status.setText(f"正在获取邮件列表，已发现 {p.total:,} 封…")
        elif p.phase == "examine":
            self.progress_status.setText(f"正在核对本地已导出邮件，共 {p.total:,} 封…")
        elif p.phase == "backup":
            self.progress_status.setText(
                f"正在下载邮件 {p.backed_up:,} / {p.to_backup:,}，已跳过 {p.already:,} 封。")
        elif p.phase == "refresh":
            self.progress_status.setText(f"正在刷新标签 {p.refreshed:,} / {p.to_refresh:,}")

    def _on_process_error(self, error) -> None:
        if self.process is not None and error == QProcess.ProcessError.FailedToStart:
            self._log("核心程序启动失败。")
            self._on_finished(1, QProcess.ExitStatus.CrashExit)

    def _on_finished(self, exit_code: int, _status) -> None:
        if self.process is not None:
            self._on_output()
            self.output_buffer += self.output_decoder.decode(b"", final=True)
            self.process.deleteLater()
        if self.output_buffer.strip():
            self._handle_line(self.output_buffer)
            self.output_buffer = ""
        action, self.current_action = self.current_action, ""
        self.process = None
        self.wait_deadline = 0.0
        self._set_running(False)
        self._update_quota_ui()
        self._log(f"核心程序结束，退出码 {exit_code}。")
        if (action == "backup" and exit_code == 0 and
                (self.stopping or _status == QProcess.ExitStatus.CrashExit or
                 self.progress.quota.state != "complete" or self.progress.failed or
                 self.progress.backed_up != self.progress.to_backup or
                 self.progress.total != self.progress.already + self.progress.backed_up)):
            exit_code = 20
        if self.cancelling and action == "backup":
            self._finish_cancel()
        elif self.stopping and action != "backup":
            self._set_progress_tone("warn")
            self.progress_status.setText("操作已停止。")
            self.statusBar().showMessage("操作已停止")
            self.stopping = False
        elif exit_code == 0 and _status != QProcess.ExitStatus.CrashExit:
            self._on_success(action)
        else:
            self._set_progress_tone("warn" if self.stopping else "bad")
            self.statusBar().showMessage("导出已暂停" if self.stopping else "操作未完成")
            if action == "backup":
                if self.stopping:
                    status = "interrupted"
                    self.progress_status.setText(
                        "已暂停，进度已保存。点「继续导出」只补未完成的邮件。")
                elif exit_code in (20, 21) or \
                        self.progress.quota.state == "daily_limit":
                    status = "rate_limited" if exit_code == 21 else "failed"
                    self.progress_status.setText(
                        "部分邮件未导出。进度已保存，可继续导出。")
                else:
                    status = "failed"
                    self.progress_status.setText(
                        "操作未完成，详见运行日志。"
                        "已导出的邮件已保存，可继续导出。")
                # _persist needs the action context restored briefly.
                self.current_action = action
                if (exit_code != 23 and "already in use" not in self.full_output
                        and "backup folder should only be used" not in self.full_output
                        and "database schema" not in self.full_output):
                    self._persist_export_state(status, force=True)
                self.current_action = ""
                self._check_resume()
            else:
                self.progress_status.setText("操作未完成，详见弹出的说明与运行日志。")
            if not self.stopping:
                self._show_classified_error(exit_code)
            self.stopping = False
        self._backup_target = None

    def _on_success(self, action: str) -> None:
        self.authorized = True
        self._verified_target = self._display_target()
        self.login_expired = False
        self._refresh_auth_status()
        self._set_progress_tone("ok")
        self.statusBar().showMessage("完成")
        if action == "count":
            count = self.progress.count_result
            self.progress_bar.setValue(100)
            self.progress_status.setText(
                f"统计完成，共 {count:,} 封邮件。" if count is not None
                else "统计完成。")
            if count is not None:
                self.stat_values["total"].setText(f"{count:,}")
        elif action == "backup":
            self.progress.phase = "done"
            self._update_progress_ui()
            self.current_action = action
            self._persist_export_state("completed", force=True)
            self.current_action = ""
            state = self.export_state
            reconcile = state.reconcile_text() if state else ""
            summary = self.progress.sync_text or "导出完成"
            warning = ("\n整理视图更新失败，原始备份不受影响。请手动整理查看详情。"
                       if "整理视图更新失败" in self.full_output else "")
            self.progress_status.setText(
                f"{summary}。共导出 {self.progress.exported:,} 封。{warning}")
            if warning:
                ui.set_state(self.progress_status, "warn")
            self.resume_box.setVisible(False)
            self.backup_button.setVisible(True)
            self._update_backup_button_label()
            QMessageBox.information(self, "导出完成",
                                    f"{summary}。{reconcile}。保存目录为 {self.folder_edit.text()}{warning}")
        elif action in ("authorize", "check-service-account"):
            if self.settings.mode == logic.MODE_KEYLESS:
                self.progress_status.setText("已登录。填写目标邮箱并确认保存目录，即可开始导出。")
                QMessageBox.information(
                    self, "登录完成", "到「组织邮箱」获取清单，勾选邮箱后点击「加入批量导出」。"
                    "已有名单也可直接到「批量导出」导入或粘贴。\n首次访问时会检查相应的委派权限。")
                return
            self.progress_status.setText("授权检查通过，可以开始统计或导出。")
            QMessageBox.information(
                self, "授权完成",
                "Google 授权已完成。现在可以到「邮件导出」页统计数量或开始导出。")

    def _show_classified_error(self, exit_code: int) -> None:
        s = self.settings
        info = logic.read_sa_public_info(s.service_account_path) \
            if s.mode == logic.MODE_SERVICE_ACCOUNT and s.service_account_path else {}
        error = logic.classify_error(
            self.full_output, exit_code, s.mode,
            service_account_email=(s.impersonate_service_account if s.mode == logic.MODE_KEYLESS
                                   else info.get("client_email", "")),
            service_account_client_id=info.get("client_id", ""),
        )
        if error.kind in ("login_required", "token_expired"):
            self.authorized = False
            self.login_expired = s.mode == logic.MODE_KEYLESS and bool(remember.login_status(self.config_dir))
            self._refresh_auth_status()
            self._goto_page(1)
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(error.title)
        box.setText(error.message)
        if error.detail_values:
            box.setInformativeText("\n".join(f"{k}：{v}" for k, v in error.detail_values))
        handlers = {
            "reauthorize": ("去账号与授权页", lambda: self._goto_page(1)),
            "open_admin_console": (
                "打开管理控制台",
                lambda: QDesktopServices.openUrl(QUrl(logic.ADMIN_DWD_URL))),
            "open_iam_console": (
                "打开 IAM 控制台",
                lambda: QDesktopServices.openUrl(QUrl(logic.IAM_SERVICE_ACCOUNTS_URL))),
            "open_auth_page": ("去账号与授权页", lambda: self._goto_page(1)),
            "open_settings": ("去设置页", lambda: self._goto_page(2)),
        }
        buttons = {}
        for action in error.actions:
            if action in handlers:
                label, handler = handlers[action]
                buttons[box.addButton(label, QMessageBox.ButtonRole.ActionRole)] = handler
        box.addButton("关闭", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        handler = buttons.get(box.clickedButton())
        if handler:
            handler()

    def _on_account_deleted(self, record) -> None:
        self._log(f"已删除 {record.email} 的本地备份，Gmail 原件不受影响。")
        self.statusBar().showMessage("已删除本地备份")
        if record.source == "批量导出":
            # Sync roster/batch state: the mailbox returns to not-exported.
            try:
                from gyb_batch import Batch
                batch = Batch.load(Path(record.root))
                if batch and record.email in batch.jobs:
                    Batch.remove_saved(Path(record.root), record.email,
                                       tuple(batch.jobs))
            except Exception:
                pass
            if hasattr(self, "batch"):
                self.batch.inspect(self.batch_page.folder())
        self._update_backup_button_label()
        self._check_resume()

    def _goto_page(self, index: int) -> None:
        self.stack.setCurrentIndex(index)

    # ---------------------------------------------------------- organize
    def _organize_single(self) -> None:
        folder = self.folder_edit.text().strip()
        email = self.email_edit.text().strip()
        if not folder:
            QMessageBox.information(self, "整理已有备份", "请先填写保存目录。")
            return
        self._run_organize("single", folder, email)

    def _organize_batch(self, folder: str) -> None:
        if not folder:
            QMessageBox.information(self, "整理已有备份", "请先填写批量保存目录。")
            return
        self._run_organize("batch", folder, "")

    def _run_organize(self, kind: str, folder: str, email: str) -> None:
        if self.organizing or self.process is not None or self.batch.active:
            return
        self.organizing = True
        self._set_running(True)
        self.statusBar().showMessage("正在整理已有备份…")
        self._log("开始整理已有备份（生成按邮箱/标签/主题命名的可读目录）…")

        def run() -> None:
            try:
                import gyb_organize
                if kind == "batch":
                    results = gyb_organize.organize_batch_root(folder)
                    if not results:
                        raise FileNotFoundError(
                            "该目录下没有找到已导出的邮箱备份。")
                    lines = [gyb_organize.summary_text(r) if "error" not in r
                             else f"{r['mailbox']} 整理失败：{r['error']}"
                             for r in results]
                    ok = all("error" not in r for r in results)
                    self.organize_done.emit(ok, "\n".join(lines))
                else:
                    counts = gyb_organize.organize_existing(
                        folder, Path(folder) / gyb_organize.VIEW_DIR_NAME,
                        email)
                    self.organize_done.emit(
                        True, gyb_organize.summary_text(counts)
                        + f" 位置：{counts['view_dir']}")
            except Exception as exc:
                self.organize_done.emit(False, f"整理失败：{exc}")

        threading.Thread(target=run, daemon=True).start()

    def _on_organize_done(self, ok: bool, message: str) -> None:
        self.organizing = False
        self._set_running(False)
        self.statusBar().showMessage("整理完成" if ok else "整理失败")
        for line in message.splitlines():
            self._log(line)
        if ok:
            QMessageBox.information(self, "整理已有备份", message)
        else:
            QMessageBox.warning(self, "整理已有备份", message)

    # ------------------------------------------------------------- proxy
    def _test_proxy(self) -> None:
        s = replace(self._collect_settings())
        password = self.proxy_pass_edit.text()
        self.proxy_result_label.setText("正在测试…")
        ui.set_state(self.proxy_result_label, "info")
        self.proxy_test_button.setEnabled(False)

        def run() -> None:
            try:
                ok, message = logic.test_proxy(s, proxy_password=password)
            except Exception:
                # Never leave the button disabled on an unexpected probe
                # failure; report a safe generic result instead.
                ok, message = False, "代理测试未完成，请检查代理设置后重试。"
            self.proxy_test_done.emit(ok, message)

        threading.Thread(target=run, daemon=True).start()

    def _on_proxy_test_done(self, ok: bool, message: str) -> None:
        self.proxy_test_button.setEnabled(True)
        self.proxy_result_label.setText(message)
        ui.set_state(self.proxy_result_label, "ok" if ok else "bad")
        self._log(f"代理测试：{message}")

    def _scroll_log(self, enabled: bool) -> None:
        if enabled:
            bar = self.log_view.verticalScrollBar()
            bar.setValue(bar.maximum())

    def _log(self, text: str) -> None:
        if hasattr(self, "log_view"):
            if self.auto_scroll.isChecked():
                self.log_view.appendPlainText(text)
                self._scroll_log(True)
                return
            # Keep the same line in view even as the block cap evicts old rows.
            bar = self.log_view.verticalScrollBar()
            first = self.log_view.firstVisibleBlock()
            offset = bar.value() - first.firstLineNumber()
            self.log_view.appendPlainText(text)
            bar.setValue(first.firstLineNumber() + offset if first.isValid() else 0)


def ensure_std_streams() -> None:
    """Windowed PyInstaller builds have sys.stdout/stderr = None; any
    stray print or traceback formatting then crashes with a popup.
    Point them at devnull so writes are harmless. Covers the GUI, the
    --gyb-core subprocess and multiprocessing children (which re-enter
    through main via freeze_support)."""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None or getattr(stream, "closed", False):
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8",
                                    errors="replace"))
        elif getattr(stream, "reconfigure", None) is not None:
            # Frozen windowed builds inherit the cp936 locale encoding on
            # the pipe to the GUI, which decodes UTF-8: force UTF-8 here
            # too (core/batch entry points share this function).
            try:
                stream.reconfigure(encoding="utf-8",
                                   errors="backslashreplace")
            except (ValueError, OSError):
                pass


def main(argv: list[str] | None = None) -> int:
    ensure_std_streams()
    # Before any httplib2 import in this process (proxy test, quota
    # detection): point CA vars at the bundled cacerts.pem, since the
    # frozen exe ships no certifi data for httplib2's default path.
    logic.ensure_ca_env()
    argv = list(sys.argv if argv is None else argv)
    multiprocessing.freeze_support()
    if "--gyb-batch" in argv:
        import gyb_batch_core
        return gyb_batch_core.main()
    if "--gyb-core" in argv:
        # Frozen GUI exe re-invoked as the backup core subprocess.
        import gyb

        gyb.main(argv[argv.index("--gyb-core") + 1:])
        return 0
    app = QApplication(argv)
    app.setApplicationName(logic.APP_NAME)
    app.setWindowIcon(ui.brand_icon())
    app.setStyle("Fusion")
    font = QFont()
    font.setFamilies(ui.FONTS)
    font.setPixelSize(14)
    app.setFont(font)
    app.setStyleSheet(QSS)
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
