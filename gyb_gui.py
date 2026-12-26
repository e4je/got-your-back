#!/usr/bin/env python3
"""GYB desktop GUI for single and batch mailbox exports.

The GUI is a formal front-end around the existing gyb.py core: it assembles
CLI arguments, runs the core as a subprocess, parses its output for progress
and translates failures into actionable Chinese dialogs.  Google sign-in is
always performed by the core in the system default browser (Google forbids
embedded-WebView OAuth); this window never sees passwords or tokens.
"""

from __future__ import annotations

import multiprocessing
import os
import shutil
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import QProcess, QProcessEnvironment, QSize, Qt, QTimer, QUrl, Signal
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
    QStackedWidget,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

import gyb_gui_logic as logic
import gyb_ui_theme as ui
from gyb_batch_controller import BatchController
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
)
IDLE_PROGRESS = "尚未开始。填写邮箱地址并确认保存目录后即可导出。"
NAV_GROUPS = (("导出", (0, 4, 5)), ("配置", (1, 2)), ("系统", (3,)))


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


class MainWindow(QMainWindow):
    proxy_test_done = Signal(bool, str)

    def __init__(self) -> None:
        super().__init__()
        self.config_dir = logic.app_config_dir()
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.settings = logic.load_settings(self.config_dir)
        self.process: QProcess | None = None
        self.current_action = ""
        self.output_buffer = ""
        self.full_output = ""
        self.progress = logic.Progress()
        self.authorized = False
        self.export_state: logic.ExportState | None = None
        self.rate_samples: list[tuple[float, int]] = []
        self.wait_deadline = 0.0
        self.stopping = False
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
        self.batch_page.open_directory.connect(lambda: self._goto_page(4))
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
        # Stage the resolved OAuth client (built-in on first use) so the
        # config folder always matches what the core will read.
        self._stage_credentials()
        self._refresh_auth_status()
        self._check_resume()
        self.batch.inspect(self.batch_page.folder(), startup=True)
        self._update_quota_ui()
        self.tick_timer = QTimer(self)
        self.tick_timer.setInterval(1000)
        self.tick_timer.timeout.connect(self._on_tick)
        self.tick_timer.start()
        self.proxy_test_done.connect(self._on_proxy_test_done)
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
        logo = ui.icon_label("brand", ui.SURFACE, 26)
        logo.setObjectName("logo")
        logo.setFixedSize(40, 40)
        brand.addWidget(logo)
        product = QVBoxLayout()
        product.setSpacing(0)
        name = QLabel(logic.APP_NAME)
        name.setObjectName("brandName")
        subtitle = QLabel("Got Your Back")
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
        foot = QLabel(f"中断后可继续导出\nGYB  v{logic.CORE_VERSION}")
        foot.setObjectName("sidebarFoot")
        footer.addWidget(foot)
        layout.addLayout(footer)
        return sidebar

    def _sync_navigation(self, index: int) -> None:
        title, description, _ = PAGES[index]
        self.page_title.setText(title)
        self.page_description.setText(description)
        active = self.nav_group.button(index)
        active.setChecked(True)
        if self.focusWidget() in self.nav_group.buttons():
            active.setFocus()

    def _page(self) -> tuple[QWidget, QVBoxLayout]:
        page = QWidget()
        return page, ui.page_layout(page)

    def _build_backup_page(self) -> QWidget:
        page, layout = self._page()
        self.count_button = ui.button("统计数量", icon="chart")
        self.count_button.clicked.connect(lambda: self._start("count"))
        self.backup_button = ui.button("开始导出", "primary", "download")
        self.backup_button.clicked.connect(lambda: self._start("backup"))
        self.stop_button = ui.button("暂停（可续传）", "danger", "pause")
        self.stop_button.setEnabled(False)
        self.stop_button.hide()
        self.stop_button.clicked.connect(self._stop)
        layout.addLayout(ui.page_heading(
            "单邮箱任务", "首次导出前，可先统计邮箱中的邮件总数。",
            self.count_button, self.stop_button, self.backup_button))

        self.resume_box = ui.Banner("resumeBox", "warn")
        self.resume_label = self.resume_box.message
        self.resume_button = ui.button("继续导出", "primary", "play")
        # Leaving an edited field can dismiss this banner between mouse-down
        # and the click. A dismissed prompt must not start a different task.
        self.resume_button.clicked.connect(
            lambda: not self.resume_box.isHidden() and self._start("backup"))
        self.resume_box.row.addWidget(self.resume_button)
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
        browse = ui.button("选择目录")
        browse.clicked.connect(self._choose_folder)
        for title, field in (("邮箱地址", self.email_edit), ("保存目录", self.folder_edit)):
            group = QVBoxLayout()
            group.setSpacing(6)
            label = ui.label(title, "fieldLabel")
            label.setBuddy(field)
            group.addWidget(label)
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
        percent = QLabel("0%")
        percent.setObjectName("percent")
        head.addWidget(percent)
        progress.addLayout(head)
        self.progress_bar = QProgressBar()
        self.progress_bar.setAccessibleName("邮件导出进度")
        self.progress_bar.setTextVisible(False)
        self.progress_bar.valueChanged.connect(lambda value: percent.setText(f"{value}%"))
        self.progress_bar.setValue(0)
        progress.addWidget(self.progress_bar)
        self.progress_status = ui.WrappedLabel(IDLE_PROGRESS)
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
            caption.addWidget(ui.label(title, "statLabel"))
            if key in ("backed", "refresh"):
                self.stat_totals[key] = ui.label("", "hint")
                caption.addWidget(self.stat_totals[key])
            caption.addStretch()
            group.addLayout(caption)
            self.stat_values[key] = ui.label("—", "progressValue")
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
        heading.addWidget(self.quota_used_label)
        quota.addLayout(heading)
        self.quota_bar = QProgressBar()
        self.quota_bar.setAccessibleName("本分钟配额使用率")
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
                ("remaining", "本分钟剩余配额", "gauge", "单位"),
                ("eta", "预计剩余时间", "clock", "根据当前速率估算"),
                ("cumulative", "本次累计消耗", "chart", "单位")):
            frame, value = ui.metric(title, glyph)
            frame.setProperty("class", "inset")
            self.quota_values[key] = value
            detail = ui.label(unit, "hint")
            self.quota_details[key] = detail
            frame.layout().addWidget(detail)
            metrics.addWidget(frame, 1)
        quota.addLayout(metrics)
        quota.addWidget(ui.WrappedLabel(
            "接近目标上限时会自动等待。遇到 Google 限流，程序会稍后重试。"))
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
            "邮箱访问权限", "检查单邮箱授权前，请在「邮件导出」中填写目标邮箱。",
            self.reauthorize_button, self.authorize_button))

        mode_card, mode_layout = card("授权方式", "users")
        self.mode_group = QButtonGroup(self)
        self.mode_radios: dict[str, QRadioButton] = {}
        choices = QHBoxLayout()
        choices.setSpacing(12)
        for mode in logic.MODES:
            radio = QRadioButton(logic.MODE_LABELS[mode])
            radio.setCursor(Qt.PointingHandCursor)
            radio.toggled.connect(lambda checked, m=mode: checked and self._on_mode_changed(m))
            self.mode_group.addButton(radio)
            self.mode_radios[mode] = radio
            choices.addWidget(radio, 1)
        mode_layout.addLayout(choices)
        mode_layout.addWidget(ui.WrappedLabel("组织邮箱查询和批量导出请使用 Workspace 无密钥只读模式。"))
        layout.addWidget(mode_card)

        config_card, config = card("授权配置", "shield")
        self.auth_stack = QStackedWidget()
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
        service_layout.addWidget(self.sa_info_label)

        keyless = QWidget()
        keyless_layout = QVBoxLayout(keyless)
        keyless_layout.setContentsMargins(0, 0, 0, 0)
        keyless_layout.setSpacing(12)
        keyless_layout.addWidget(ui.WrappedLabel(
            "可在「组织邮箱」或「批量导出」中直接登录，两项任务共用授权，无需下载密钥。"))
        self.impersonate_edit = QLineEdit()
        self.impersonate_edit.setPlaceholderText("backup@项目ID.iam.gserviceaccount.com")
        keyless_layout.addLayout(field_row("服务账号", self.impersonate_edit))
        keyless_layout.addWidget(ui.WrappedLabel(
            "超级管理员需为该服务账号配置只读的域名级委派，并授予操作者 iam.serviceAccounts.signJwt 权限。"))

        for widget in (personal, service, keyless):
            self.auth_stack.addWidget(widget)
        config.addWidget(self.auth_stack)
        self.auth_banner = ui.Banner("authStatus", "warn")
        self.auth_status_label = self.auth_banner.message
        self.lamp = self.auth_banner.symbol
        self.lamp.setObjectName("lamp")
        config.addWidget(self.auth_banner)
        layout.addWidget(config_card)

        note = ui.Banner(
            "noteBox", "info",
            "Google 登录会在系统默认浏览器中完成。个人账号或操作者权限不足时，可在此重新授权。"
            "域名级委派和服务账号签名权限需由管理员在 Google 控制台配置。")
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
        self.quota_profile_combo = ui.ComboBox()
        profile_titles = {logic.QUOTA_PROFILE_NEW: "新项目", logic.QUOTA_PROFILE_LEGACY: "旧项目",
                          logic.QUOTA_PROFILE_CUSTOM: "自定义上限"}
        for profile in logic.QUOTA_PROFILES:
            self.quota_profile_combo.addItem(profile_titles[profile], profile)
            self.quota_profile_combo.setItemData(
                self.quota_profile_combo.count() - 1,
                logic.QUOTA_PROFILE_LABELS[profile], Qt.ToolTipRole)
        self.quota_profile_combo.currentIndexChanged.connect(
            self._on_quota_profile_changed)
        quota_layout.addLayout(field_row("配额类型", self.quota_profile_combo))
        self.quota_units_spin = ui.SpinBox()
        self.quota_units_spin.setRange(60, 10000000)
        self.quota_units_spin.setSingleStep(100)
        self.quota_units_spin.setSuffix(" 单位/分钟")
        quota_layout.addLayout(field_row("自定义上限", self.quota_units_spin))
        self.batch_mb_spin = ui.SpinBox()
        self.batch_mb_spin.setRange(0, 512)
        self.batch_mb_spin.setSpecialValueText("逐封下载（推荐）")
        self.batch_mb_spin.setSuffix(" MiB")
        self.batch_mb_spin.setToolTip(
            "按预估邮件大小拆批，需额外查询大小。大邮件单独下载，实际内存可能更高。")
        quota_layout.addLayout(field_row("每批预估大小", self.batch_mb_spin))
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
        quota_layout.addWidget(ui.rule())
        quota_layout.addWidget(ui.WrappedLabel(
            "2026 年 5 月后新建的项目，每用户每分钟 6,000 单位，每封消耗 60 单位。"
            "旧项目每分钟 15,000 单位，每封消耗 5 单位。自定义上限按新项目计算用量。"
            "默认目标利用率为 80%，接近上限时自动等待。"))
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
        self.batch_page.set_folder(s.batch_folder or str(Path.home() / "GYB-Batch"))
        self.folder_edit.setText(s.local_folder or logic.default_backup_folder(s.email))
        self.client_secrets_edit.setText(s.client_secrets_path)
        self.sa_file_edit.setText(s.service_account_path)
        self.impersonate_edit.setText(s.impersonate_service_account)
        self.proxy_type_combo.setCurrentIndex(
            {"none": 0, "http": 1, "socks5": 2}.get(s.proxy_type, 0))
        self.proxy_host_edit.setText(s.proxy_host)
        self.proxy_port_edit.setText(str(s.proxy_port) if s.proxy_port else "")
        self.proxy_user_edit.setText(s.proxy_username)
        index = self.quota_profile_combo.findData(s.quota_profile)
        self.quota_profile_combo.setCurrentIndex(max(0, index))
        self.quota_units_spin.setValue(s.quota_units_per_minute)
        self.batch_mb_spin.setValue(s.batch_mb)
        self.quota_target_spin.setValue(s.quota_target_percent)
        self.quota_target_slider.setValue(s.quota_target_percent)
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
            s.batch_mb = self.batch_mb_spin.value()
            s.quota_units_per_minute = self.quota_units_spin.value()
            s.quota_target_percent = self.quota_target_spin.value()
        for mode, radio in self.mode_radios.items():
            if radio.isChecked():
                s.mode = mode
        return s

    def _save_settings(self, show_message: bool = False) -> None:
        self._collect_settings()
        logic.save_settings(self.settings, self.config_dir)
        if show_message:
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
                self._persist_export_state("interrupted", force=True)
                self.process.kill()
        self.batch.shutdown()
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
        if source and Path(source).is_file() and not (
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
            self, "导出日志", str(Path.home() / "gyb-gui.log"), "日志文件 (*.log *.txt)")
        if path:
            Path(path).write_text(self.log_view.toPlainText(), encoding="utf-8")
            self.statusBar().showMessage(f"日志已导出：{path}", 4000)

    # --------------------------------------------------- quota / resume
    def _on_quota_profile_changed(self, _index: int = 0) -> None:
        if not hasattr(self, "quota_units_spin"):
            return
        profile = self.quota_profile_combo.currentData()
        self.quota_units_spin.setEnabled(
            profile == logic.QUOTA_PROFILE_CUSTOM)

    def _check_resume(self) -> None:
        if self.process is not None or not hasattr(self, "resume_box"):
            return
        folder = self.folder_edit.text().strip()
        email = self.email_edit.text().strip()
        state = logic.detect_unfinished(folder, email)
        self.export_state = state
        self.backup_button.setVisible(state is None)
        if state is None:
            if not self.resume_box.isHidden():
                self.resume_box.hide()
                self.progress_status.setText(IDLE_PROGRESS)
                self.progress_bar.setValue(0)
                for value in self.stat_values.values():
                    value.setText("—")
                for total in self.stat_totals.values():
                    total.clear()
            return
        status_text = {
            "running": "上次导出未完成（程序曾中断）",
            "interrupted": "上次导出已暂停",
            "rate_limited": "上次导出因 Google 限速中断",
            "failed": "上次导出未完成",
        }.get(state.status, "上次导出未完成")
        self.resume_label.setText(f"{status_text}。继续导出时会跳过已保存的邮件。")
        self.resume_box.setVisible(True)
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
        if self.current_action not in ("backup", "") and status == "running":
            return
        folder = self.folder_edit.text().strip()
        if not folder:
            return
        now = time.time()
        if not force and now - self._state_saved_at < 2.0:
            return
        self._state_saved_at = now
        previous = self.export_state
        state = logic.ExportState(
            email=self.email_edit.text().strip(),
            total=(self.progress.total if status == "completed" else
                   self.progress.total or (previous.total if previous else 0)),
            already_exported=self.progress.already,
            downloaded=self.progress.backed_up,
            failed=self.progress.failed,
            status=status,
            started_at=previous.started_at if previous else "",
        )
        logic.save_export_state(folder, state)
        self.export_state = state

    def _update_quota_ui(self) -> None:
        if not hasattr(self, "quota_bar"):
            return
        quota = self.progress.quota
        # Before the core reports, show the configured limit.
        if not quota.total_calls and not quota.used_window:
            profile = self.settings.quota_profile
            limit = self.settings.quota_units_per_minute \
                if profile == logic.QUOTA_PROFILE_CUSTOM \
                else logic.QUOTA_LIMITS.get(profile, 6000)
            quota.limit = limit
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
        self.quota_used_label.setText(
            f"本分钟已用 {quota.used_window:,} / {quota.limit:,} 单位"
            f"（{quota.percent:.0f}%）  ·  目标上限 {quota.target_limit:,}")
        rate = logic.messages_per_minute(self.rate_samples)
        self.quota_values["rate"].setText(f"{rate:,.0f}" if rate else "—")
        self.quota_values["remaining"].setText(f"{quota.remaining_units:,}")
        self.quota_details["remaining"].setText(f"单位，约 {quota.remaining_messages:,} 封")
        remaining = self.progress.remaining
        if not remaining and self.progress.to_backup:
            remaining = max(0, self.progress.to_backup
                            - self.progress.backed_up)
        eta = logic.eta_seconds(remaining, rate, quota) if remaining else None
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
            self.quota_wait_label.setText("今日配额已用完，进度已保存")
        else:
            self.quota_wait_label.setText("")
        self.quota_wait_label.setVisible(bool(self.quota_wait_label.text()))

    def _on_tick(self) -> None:
        if self.process is not None:
            self._update_quota_ui()
        else:
            self._refresh_wait_label()

    # -------------------------------------------------------------- auth
    def _on_mode_changed(self, mode: str) -> None:
        current = logic.MODES.index(mode)
        # Do not reserve space for the personal-mode controls in shorter modes.
        for index in range(self.auth_stack.count()):
            vertical = QSizePolicy.Preferred if index == current else QSizePolicy.Ignored
            self.auth_stack.widget(index).setSizePolicy(QSizePolicy.Preferred, vertical)
        self.auth_stack.setCurrentIndex(current)
        self.authorize_button.setText(
            "检查授权" if mode == logic.MODE_SERVICE_ACCOUNT else "前往 Google 授权")
        self.authorized = False
        self._refresh_auth_status()

    def _refresh_auth_status(self) -> None:
        s = self._collect_settings()
        state, text = "warn", "待授权"
        if self.authorized:
            state, text = "ok", "已授权"
        elif s.mode == logic.MODE_PERSONAL:
            resolution = logic.resolve_client_secrets(s.client_secrets_path)
            cfg = self.config_dir / f"{s.email}.cfg" if s.email else None
            if resolution.error:
                state, text = "bad", "OAuth 客户端文件不可用"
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
                state, text = "bad", "缺少 OAuth 客户端文件"
        elif s.mode == logic.MODE_SERVICE_ACCOUNT:
            if not s.service_account_path:
                state, text = "bad", "缺少服务账号密钥文件"
            else:
                text = "待检查授权"
        elif self.batch.authorized:
            state, text = "ok", "组织与批量任务已登录"
        else:
            text = "启动任务时在浏览器登录"
        self.auth_status_label.setText(f"{logic.MODE_LABELS[s.mode]} · {text}")
        self.auth_pill.setText({"ok": "已授权", "bad": "授权配置不完整", "warn": "待授权"}[state])
        self.auth_pill.setToolTip(self.auth_status_label.text())
        ui.set_state(self.auth_pill, state)
        self.auth_banner.set_state(state)

    def _authorize(self) -> None:
        # Authorize = impossible-search count in every mode: it runs the
        # real auth path (browser OAuth / SA token / impersonation) and
        # exits without listing the mailbox.
        self._start("authorize")

    def _reauthorize(self) -> None:
        s = self._collect_settings()
        if s.mode == logic.MODE_PERSONAL and s.email:
            cfg = self.config_dir / f"{s.email}.cfg"
            if cfg.is_file():
                answer = QMessageBox.question(
                    self, "重新授权",
                    "将删除本地保存的授权凭证，并在系统浏览器中重新登录授权。继续吗？")
                if answer != QMessageBox.StandardButton.Yes:
                    return
                cfg.unlink()
                self._log("已删除本地授权凭证，准备重新授权。")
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
        if self.process is not None or self.batch.active:
            QMessageBox.information(self, "任务运行中", "已有任务在运行，请等待完成或先停止。")
            return
        s = self._collect_settings()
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
        # The core checks GitHub for updates weekly and may pause 15s with a
        # console prompt; a fresh lastcheck.txt keeps GUI runs non-interactive.
        try:
            (self.config_dir / "lastcheck.txt").write_text(
                str(int(time.time())), encoding="utf-8")
        except OSError:
            pass
        if action == "backup":
            Path(s.local_folder).mkdir(parents=True, exist_ok=True)

        args = logic.build_core_args(s, action, self.config_dir)
        self.current_action = action
        self.full_output = ""
        self.output_buffer = ""
        self.progress = logic.Progress()
        self.rate_samples = []
        self.wait_deadline = 0.0
        self.stopping = False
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
        self.progress_status.setText(
            f"正在{labels[action]}…如浏览器打开 Google 登录页，请完成授权后返回本窗口。")
        self.statusBar().showMessage(f"正在{labels[action]}")
        self._log(f"启动核心：{labels[action]}（模式：{logic.MODE_LABELS[s.mode]}）")
        command = self._core_command()
        process.start(command[0], command[1:] + args)
        stdin_text = logic.stdin_for_mode(s.mode)
        if stdin_text:
            process.write(stdin_text.encode("utf-8"))

    def core_environment(self) -> QProcessEnvironment:
        env = QProcessEnvironment.systemEnvironment()
        env.insert("PYTHONUNBUFFERED", "1")
        env.insert("GYB_NO_CONSOLE_AUTH", "1")
        env.insert("PYTHONIOENCODING", "utf-8")
        for key, value in logic.proxy_env(self.settings, self.proxy_pass_edit.text()).items():
            env.insert(key, value)
        return env

    def _stop(self) -> None:
        if self.process is None:
            return
        self.stopping = True
        self._log("用户暂停导出，进度已保存，可继续导出。")
        self._persist_export_state("interrupted", force=True)
        process = self.process
        process.terminate()
        if not process.waitForFinished(3000):
            process.kill()

    def _set_running(self, running: bool) -> None:
        self.count_button.setEnabled(not running)
        self.backup_button.setEnabled(not running)
        self.authorize_button.setEnabled(not running)
        self.reauthorize_button.setEnabled(not running)
        self.stop_button.setEnabled(running)
        self.stop_button.setVisible(running and not self.batch.active)
        self.backup_button.setVisible(self.resume_box.isHidden() and self.stop_button.isHidden())
        if hasattr(self, "resume_button"):
            self.resume_button.setEnabled(not running)

    def _on_output(self) -> None:
        if self.process is None:
            return
        chunk = bytes(self.process.readAllStandardOutput()).decode("utf-8", "replace")
        self.full_output = (self.full_output + chunk)[-131072:]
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
        if text.startswith("GYB-STATUS "):
            # Structured quota/retry status: drive the quota card without
            # flooding the log page.
            if logic.parse_progress_line(text, self.progress):
                quota = self.progress.quota
                if quota.waiting:
                    self.wait_deadline = time.time() + quota.wait_seconds
                elif quota.state in ("ok", "complete"):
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
            self._refresh_auth_status()
            self.progress_status.setText("授权完成，正在继续…")

    def _update_progress_ui(self) -> None:
        p = self.progress
        self.progress_bar.setValue(p.percent)
        for key, count in (("total", p.total), ("already", p.already)):
            self.stat_values[key].setText(f"{count:,}" if count else "—")
        for key, count, total in (("backed", p.backed_up, p.to_backup),
                                  ("refresh", p.refreshed, p.to_refresh)):
            self.stat_values[key].setText(f"{count:,}" if count or total else "—")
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

    def _on_process_error(self, _error) -> None:
        if self.process is not None and self.process.state() == QProcess.ProcessState.NotRunning:
            self._log("核心程序启动失败。")

    def _on_finished(self, exit_code: int, _status) -> None:
        if self.process is not None:
            self._on_output()
        if self.output_buffer.strip():
            self._handle_line(self.output_buffer)
            self.output_buffer = ""
        action, self.current_action = self.current_action, ""
        self.process = None
        self.wait_deadline = 0.0
        self._set_running(False)
        self._log(f"核心程序结束，退出码 {exit_code}。")
        if (action == "backup" and exit_code == 0 and
                (self.stopping or _status == QProcess.ExitStatus.CrashExit or
                 self.progress.quota.state != "complete" or self.progress.failed or
                 self.progress.backed_up != self.progress.to_backup or
                 self.progress.total != self.progress.already + self.progress.backed_up)):
            exit_code = 20
        if exit_code == 0:
            self._on_success(action)
        else:
            self.statusBar().showMessage("操作未完成")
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
                if "already in use" not in self.full_output:
                    self._persist_export_state(status, force=True)
                self.current_action = ""
                self._check_resume()
            else:
                self.progress_status.setText("操作未完成，详见弹出的说明与运行日志。")
            if not self.stopping:
                self._show_classified_error(exit_code)
            self.stopping = False

    def _on_success(self, action: str) -> None:
        self.authorized = True
        self._refresh_auth_status()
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
            self.progress_bar.setValue(100)
            self.current_action = action
            self._persist_export_state("completed", force=True)
            self.current_action = ""
            state = self.export_state
            reconcile = state.reconcile_text() if state else ""
            self.progress_status.setText(
                f"导出完成：{reconcile}。保存目录：{self.folder_edit.text()}")
            self.resume_box.setVisible(False)
            QMessageBox.information(self, "导出完成", self.progress_status.text())
        elif action in ("authorize", "check-service-account"):
            self.progress_status.setText("授权检查通过，可以开始统计或导出。")
            QMessageBox.information(
                self, "授权完成",
                "Google 授权已完成。现在可以到「邮件导出」页统计数量或开始导出。")

    def _show_classified_error(self, exit_code: int) -> None:
        s = self.settings
        info = logic.read_sa_public_info(s.service_account_path) \
            if s.service_account_path else {}
        error = logic.classify_error(
            self.full_output, exit_code, s.mode,
            service_account_email=s.impersonate_service_account
            or info.get("client_email", ""),
            service_account_client_id=info.get("client_id", ""),
        )
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(error.title)
        box.setText(error.message)
        if error.detail_values:
            box.setInformativeText("\n".join(f"{k}：{v}" for k, v in error.detail_values))
        handlers = {
            "reauthorize": ("重新授权", self._reauthorize),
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

    def _goto_page(self, index: int) -> None:
        self.stack.setCurrentIndex(index)

    # ------------------------------------------------------------- proxy
    def _test_proxy(self) -> None:
        s = self._collect_settings()
        self.proxy_result_label.setText("正在测试…")
        ui.set_state(self.proxy_result_label, "info")
        self.proxy_test_button.setEnabled(False)

        def run() -> None:
            ok, message = logic.test_proxy(s)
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


def main(argv: list[str] | None = None) -> int:
    ensure_std_streams()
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
