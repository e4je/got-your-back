#!/usr/bin/env python3
"""GYB desktop GUI (first version: whole-mailbox export + count only).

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
import subprocess
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import QProcess, QProcessEnvironment, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFont
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

import gyb_gui_logic as logic
from gyb_gui_logic import GuiSettings

QSS = """
* { font-family: "Microsoft YaHei UI", "Microsoft YaHei",
    "Noto Sans CJK SC", "PingFang SC", sans-serif; font-size: 14px;
    color: #1f2a37; }
QMainWindow, QWidget#root { background: #f4f6f9; }
QFrame#header { background: #ffffff; border-bottom: 1px solid #dde3ea; }
QLabel#appTitle { font-size: 20px; font-weight: 700; color: #12263a; }
QLabel#appSubtitle { font-size: 12px; color: #66788c; }
QLabel#versionChip { background: #e8eef5; color: #33506e; border-radius: 9px;
    padding: 2px 10px; font-size: 12px; }
QLabel#authPill { border-radius: 11px; padding: 3px 12px; font-size: 12px;
    background: #eef1f4; color: #5b6b7c; }
QLabel#authPill[state="ok"] { background: #e3f2e7; color: #1e6b34; }
QLabel#authPill[state="warn"] { background: #fdf0dc; color: #8a5a00; }
QLabel#authPill[state="bad"] { background: #fbe4e4; color: #9c2323; }
QFrame#sidebar { background: #16324f; }
QPushButton#nav { background: transparent; color: #c7d5e4; border: none;
    text-align: left; padding: 12px 20px; font-size: 15px; border-radius: 0; }
QPushButton#nav:hover { background: #1d4066; color: #ffffff; }
QPushButton#nav:checked { background: #20507f; color: #ffffff;
    border-left: 4px solid #4da3ff; padding-left: 16px; }
QLabel#sidebarFoot { color: #7e97ad; font-size: 11px; padding: 12px 20px; }
QFrame.card { background: #ffffff; border: 1px solid #dde3ea;
    border-radius: 10px; }
QLabel.cardTitle { font-size: 16px; font-weight: 700; color: #12263a; }
QLabel.hint { color: #66788c; font-size: 12px; }
QLabel.fieldLabel { color: #3c4c5e; font-weight: 600; }
QLineEdit, QComboBox { background: #ffffff;
    border: 1px solid #c4cfdb; border-radius: 6px; padding: 7px 10px;
    min-height: 20px; }
QLineEdit:focus, QComboBox:focus { border-color: #2f6fb4; }
QLineEdit:disabled, QComboBox:disabled {
    background: #eef1f4; color: #8a99a9; }
QPushButton { background: #ffffff; border: 1px solid #c4cfdb;
    border-radius: 6px; padding: 8px 18px; }
QPushButton:hover { border-color: #2f6fb4; color: #20507f; }
QPushButton:disabled { color: #a5b3c2; border-color: #dde3ea; }
QPushButton#primary { background: #20507f; border-color: #20507f;
    color: #ffffff; font-weight: 700; }
QPushButton#primary:hover { background: #2a639c; }
QPushButton#primary:disabled { background: #9db8cf; border-color: #9db8cf; }
QPushButton#danger { color: #9c2323; border-color: #e0b4b4; }
QPushButton#danger:hover { background: #fbe4e4; }
QProgressBar { background: #e8eef5; border: none; border-radius: 6px;
    height: 14px; text-align: center; color: #33506e; font-size: 11px; }
QProgressBar::chunk { background: #2f7fc4; border-radius: 6px; }
QLabel.statValue { font-size: 22px; font-weight: 700; color: #12263a; }
QLabel.statLabel { font-size: 12px; color: #66788c; }
QPlainTextEdit#log { background: #10222f; color: #d5e4f0; border: none;
    border-radius: 8px; font-family: "Cascadia Mono", "Consolas",
    "Noto Sans Mono CJK SC", monospace; font-size: 12px; padding: 10px; }
QRadioButton { spacing: 8px; padding: 4px 0; }
QFrame#noteBox { background: #eef4fb; border: 1px solid #c9dcee;
    border-radius: 8px; }
QLabel#lamp { font-size: 16px; }
"""


def card(title: str | None = None) -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame()
    frame.setProperty("class", "card")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(20, 16, 20, 16)
    layout.setSpacing(12)
    if title:
        label = QLabel(title)
        label.setProperty("class", "cardTitle")
        layout.addWidget(label)
    return frame, layout


def field_row(label_text: str, widget: QWidget, extra: QWidget | None = None) -> QHBoxLayout:
    row = QHBoxLayout()
    row.setSpacing(10)
    label = QLabel(label_text)
    label.setProperty("class", "fieldLabel")
    label.setFixedWidth(110)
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

        self.setWindowTitle(f"{logic.APP_NAME} — {logic.APP_SUBTITLE}")
        self.resize(1180, 780)
        self.setMinimumSize(1020, 660)

        root = QWidget()
        root.setObjectName("root")
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)
        root_layout.addWidget(self._build_header())

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        body.addWidget(self._build_sidebar())
        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_backup_page())
        self.stack.addWidget(self._build_auth_page())
        self.stack.addWidget(self._build_settings_page())
        self.stack.addWidget(self._build_log_page())
        body.addWidget(self.stack, 1)
        root_layout.addLayout(body, 1)
        self.setCentralWidget(root)
        self.statusBar().showMessage("就绪")

        self._apply_settings_to_ui()
        self._refresh_auth_status()
        self.proxy_test_done.connect(self._on_proxy_test_done)
        self._log(f"配置目录：{self.config_dir}")

    # ------------------------------------------------------------- layout
    def _build_header(self) -> QFrame:
        header = QFrame()
        header.setObjectName("header")
        layout = QHBoxLayout(header)
        layout.setContentsMargins(22, 12, 22, 12)
        titles = QVBoxLayout()
        titles.setSpacing(1)
        title = QLabel(logic.APP_NAME)
        title.setObjectName("appTitle")
        subtitle = QLabel(logic.APP_SUBTITLE)
        subtitle.setObjectName("appSubtitle")
        titles.addWidget(title)
        titles.addWidget(subtitle)
        layout.addLayout(titles)
        layout.addSpacing(14)
        chip = QLabel(f"核心 v{logic.CORE_VERSION}")
        chip.setObjectName("versionChip")
        layout.addWidget(chip, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addStretch(1)
        self.auth_pill = QLabel("授权状态：待检查")
        self.auth_pill.setObjectName("authPill")
        self.auth_pill.setProperty("state", "warn")
        layout.addWidget(self.auth_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        return header

    def _build_sidebar(self) -> QFrame:
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(196)
        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(0, 16, 0, 0)
        layout.setSpacing(2)
        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        for index, text in enumerate(["邮件导出", "账号与授权", "设置", "运行日志"]):
            button = QPushButton(text)
            button.setObjectName("nav")
            button.setCheckable(True)
            button.clicked.connect(lambda _=False, i=index: self.stack.setCurrentIndex(i))
            self.nav_group.addButton(button, index)
            layout.addWidget(button)
            if index == 0:
                button.setChecked(True)
        layout.addStretch(1)
        foot = QLabel("第一版仅提供整箱导出与统计\n恢复功能将在后续版本提供")
        foot.setObjectName("sidebarFoot")
        layout.addWidget(foot)
        return sidebar

    def _page(self) -> tuple[QWidget, QVBoxLayout]:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(16)
        return page, layout

    def _build_backup_page(self) -> QWidget:
        page, layout = self._page()
        task_card, task = card("导出任务")

        self.email_edit = QLineEdit()
        self.email_edit.setPlaceholderText("例如 user@example.com")
        task.addLayout(field_row("邮箱地址", self.email_edit))

        self.folder_edit = QLineEdit()
        self.folder_edit.setPlaceholderText("导出文件保存目录")
        browse = QPushButton("选择目录")
        browse.clicked.connect(self._choose_folder)
        task.addLayout(field_row("保存目录", self.folder_edit, browse))

        scope_note = QLabel(
            "导出范围：该邮箱全部邮件，含收件箱、已发送、草稿、垃圾邮件、"
            "回收站及全部标签（不含聊天记录）。")
        scope_note.setProperty("class", "hint")
        scope_note.setWordWrap(True)
        task.addWidget(scope_note)

        buttons = QHBoxLayout()
        buttons.setSpacing(10)
        self.count_button = QPushButton("统计数量")
        self.count_button.clicked.connect(lambda: self._start("count"))
        self.backup_button = QPushButton("开始导出")
        self.backup_button.setObjectName("primary")
        self.backup_button.clicked.connect(lambda: self._start("backup"))
        self.stop_button = QPushButton("停止")
        self.stop_button.setObjectName("danger")
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self._stop)
        self.open_folder_button = QPushButton("打开保存目录")
        self.open_folder_button.clicked.connect(self._open_backup_folder)
        buttons.addWidget(self.count_button)
        buttons.addWidget(self.backup_button)
        buttons.addWidget(self.stop_button)
        buttons.addStretch(1)
        buttons.addWidget(self.open_folder_button)
        task.addLayout(buttons)
        layout.addWidget(task_card)

        progress_card, progress_layout = card("执行进度")
        self.progress_status = QLabel("尚未开始。建议先「统计数量」确认邮箱邮件总数，再开始导出。")
        progress_layout.addWidget(self.progress_status)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(False)
        progress_layout.addWidget(self.progress_bar)
        stats = QHBoxLayout()
        self.stat_values: dict[str, QLabel] = {}
        for key, label_text in [("total", "邮件总数"), ("already", "已导出（跳过）"),
                                ("backed", "本次已下载"), ("refresh", "标签已刷新")]:
            box = QVBoxLayout()
            value = QLabel("—")
            value.setProperty("class", "statValue")
            label = QLabel(label_text)
            label.setProperty("class", "statLabel")
            box.addWidget(value)
            box.addWidget(label)
            stats.addLayout(box, 1)
            self.stat_values[key] = value
        progress_layout.addLayout(stats)
        layout.addWidget(progress_card)
        layout.addStretch(1)
        return page

    def _build_auth_page(self) -> QWidget:
        page, layout = self._page()
        mode_card, mode_layout = card("授权方式")
        self.mode_group = QButtonGroup(self)
        self.mode_radios: dict[str, QRadioButton] = {}
        descriptions = {
            logic.MODE_PERSONAL: "个人 Gmail：使用 OAuth 客户端文件，在系统浏览器中登录授权，"
                                 "授权后可重复导出。",
            logic.MODE_SERVICE_ACCOUNT: "Workspace 管理员模式：服务账号密钥文件 + 域名级委派，"
                                        "可导出域内任意邮箱，无需逐个登录。",
            logic.MODE_KEYLESS: "Workspace 无密钥模式：不下载服务账号密钥，每次导出时由操作者"
                                "在系统浏览器登录，只读权限。",
        }
        for mode in logic.MODES:
            radio = QRadioButton(logic.MODE_LABELS[mode])
            radio.toggled.connect(lambda checked, m=mode: checked and self._on_mode_changed(m))
            self.mode_group.addButton(radio)
            self.mode_radios[mode] = radio
            mode_layout.addWidget(radio)
            hint = QLabel(descriptions[mode])
            hint.setProperty("class", "hint")
            hint.setWordWrap(True)
            hint.setContentsMargins(26, 0, 0, 4)
            mode_layout.addWidget(hint)
        layout.addWidget(mode_card)

        config_card, config_layout = card("授权配置")
        self.auth_stack = QStackedWidget()

        personal = QWidget()
        personal_layout = QVBoxLayout(personal)
        personal_layout.setContentsMargins(0, 0, 0, 0)
        self.client_secrets_edit = QLineEdit()
        self.client_secrets_edit.setPlaceholderText("client_secrets.json 文件路径")
        pick_cs = QPushButton("选择文件")
        pick_cs.clicked.connect(lambda: self._choose_credential_file("client_secrets"))
        personal_layout.addLayout(field_row("OAuth 客户端", self.client_secrets_edit, pick_cs))
        personal_layout.addWidget(self._hint(
            "文件会被复制到本机配置目录供核心程序读取，不会上传到任何服务器。"))

        service = QWidget()
        service_layout = QVBoxLayout(service)
        service_layout.setContentsMargins(0, 0, 0, 0)
        self.sa_file_edit = QLineEdit()
        self.sa_file_edit.setPlaceholderText("服务账号密钥 JSON（oauth2service.json）")
        pick_sa = QPushButton("选择文件")
        pick_sa.clicked.connect(lambda: self._choose_credential_file("service_account"))
        service_layout.addLayout(field_row("密钥文件", self.sa_file_edit, pick_sa))
        self.sa_info_label = self._hint("")
        service_layout.addWidget(self.sa_info_label)

        keyless = QWidget()
        keyless_layout = QVBoxLayout(keyless)
        keyless_layout.setContentsMargins(0, 0, 0, 0)
        self.impersonate_edit = QLineEdit()
        self.impersonate_edit.setPlaceholderText("backup@项目ID.iam.gserviceaccount.com")
        keyless_layout.addLayout(field_row("服务账号", self.impersonate_edit))
        keyless_layout.addWidget(self._hint(
            "操作者需被授予该服务账号的 iam.serviceAccounts.signJwt 权限，"
            "且超级管理员已为其授权域名级委派（只读范围）。"))

        for widget in (personal, service, keyless):
            self.auth_stack.addWidget(widget)
        config_layout.addWidget(self.auth_stack)

        status_row = QHBoxLayout()
        self.lamp = QLabel("●")
        self.lamp.setObjectName("lamp")
        self.lamp.setStyleSheet("color: #d99a16;")
        self.auth_status_label = QLabel("授权状态：待检查")
        status_row.addWidget(self.lamp)
        status_row.addWidget(self.auth_status_label, 1)
        config_layout.addLayout(status_row)

        buttons = QHBoxLayout()
        self.authorize_button = QPushButton("前往 Google 授权")
        self.authorize_button.setObjectName("primary")
        self.authorize_button.clicked.connect(self._authorize)
        self.reauthorize_button = QPushButton("重新授权")
        self.reauthorize_button.clicked.connect(self._reauthorize)
        buttons.addWidget(self.authorize_button)
        buttons.addWidget(self.reauthorize_button)
        buttons.addStretch(1)
        config_layout.addLayout(buttons)
        layout.addWidget(config_card)

        note = QFrame()
        note.setObjectName("noteBox")
        note_layout = QVBoxLayout(note)
        note_layout.setContentsMargins(16, 12, 16, 12)
        note_label = QLabel(
            "说明：Google 禁止在软件内嵌网页中登录，授权会在系统默认浏览器中完成，"
            "完成后自动返回本窗口。个人/操作者登录类权限不足时可在此重新授权；"
            "域名级委派与 signJwt 权限必须由管理员在 Google 控制台授予，"
            "界面会明确提示缺失项并提供控制台入口。")
        note_label.setWordWrap(True)
        note_layout.addWidget(note_label)
        layout.addWidget(note)
        layout.addStretch(1)
        return page

    def _build_settings_page(self) -> QWidget:
        page, layout = self._page()
        proxy_card, proxy_layout = card("网络代理")
        self.proxy_type_combo = QComboBox()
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
        self.proxy_pass_edit.setPlaceholderText("可选，仅本次运行有效，不保存")
        proxy_layout.addLayout(field_row("密码", self.proxy_pass_edit))
        buttons = QHBoxLayout()
        self.proxy_test_button = QPushButton("测试连接")
        self.proxy_test_button.clicked.connect(self._test_proxy)
        self.proxy_result_label = QLabel("")
        self.proxy_result_label.setWordWrap(True)
        buttons.addWidget(self.proxy_test_button)
        buttons.addWidget(self.proxy_result_label, 1)
        proxy_layout.addLayout(buttons)
        layout.addWidget(proxy_card)

        config_card, config_layout = card("本地配置")
        self.config_dir_label = QLabel(str(self.config_dir))
        self.config_dir_label.setWordWrap(True)
        open_config = QPushButton("打开配置目录")
        open_config.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.config_dir))))
        config_layout.addLayout(field_row("配置目录", self.config_dir_label, open_config))
        config_layout.addWidget(self._hint(
            "界面设置（邮箱、目录、模式、代理）保存在此目录；"
            "不保存任何密码、令牌或密钥内容。核心程序的授权文件也存放在此目录。"))
        save = QPushButton("保存设置")
        save.setObjectName("primary")
        save.clicked.connect(lambda: self._save_settings(show_message=True))
        save_row = QHBoxLayout()
        save_row.addWidget(save)
        save_row.addStretch(1)
        config_layout.addLayout(save_row)
        layout.addWidget(config_card)
        layout.addStretch(1)
        return page

    def _build_log_page(self) -> QWidget:
        page, layout = self._page()
        log_card, log_layout = card("运行日志")
        self.log_view = QPlainTextEdit()
        self.log_view.setObjectName("log")
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(5000)
        log_layout.addWidget(self.log_view, 1)
        buttons = QHBoxLayout()
        clear = QPushButton("清空日志")
        clear.clicked.connect(self.log_view.clear)
        export = QPushButton("导出日志")
        export.clicked.connect(self._export_log)
        buttons.addWidget(clear)
        buttons.addWidget(export)
        buttons.addStretch(1)
        log_layout.addLayout(buttons)
        layout.addWidget(log_card, 1)
        return page

    def _hint(self, text: str) -> QLabel:
        label = QLabel(text)
        label.setProperty("class", "hint")
        label.setWordWrap(True)
        return label

    # ---------------------------------------------------------- settings
    def _apply_settings_to_ui(self) -> None:
        s = self.settings
        self.email_edit.setText(s.email)
        self.folder_edit.setText(s.local_folder or logic.default_backup_folder(s.email))
        self.client_secrets_edit.setText(s.client_secrets_path)
        self.sa_file_edit.setText(s.service_account_path)
        self.impersonate_edit.setText(s.impersonate_service_account)
        self.proxy_type_combo.setCurrentIndex(
            {"none": 0, "http": 1, "socks5": 2}.get(s.proxy_type, 0))
        self.proxy_host_edit.setText(s.proxy_host)
        self.proxy_port_edit.setText(str(s.proxy_port) if s.proxy_port else "")
        self.proxy_user_edit.setText(s.proxy_username)
        self.mode_radios[s.mode].setChecked(True)
        self.auth_stack.setCurrentIndex(logic.MODES.index(s.mode))
        self._refresh_sa_info()

    def _collect_settings(self) -> GuiSettings:
        s = self.settings
        s.email = self.email_edit.text().strip()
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
        if self.process is not None:
            answer = QMessageBox.question(
                self, "任务运行中", "导出任务仍在运行，确定要退出吗？已下载的邮件会保留。")
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self.process.kill()
        self._save_settings()
        event.accept()

    # ------------------------------------------------------------- files
    def _choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, "选择保存目录", self.folder_edit.text() or str(Path.home()))
        if folder:
            self.folder_edit.setText(folder)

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

    def _stage_credentials(self) -> None:
        """Copy picked credential files where the core expects them."""
        s = self._collect_settings()
        pairs = [
            (s.client_secrets_path, self.config_dir / "client_secrets.json"),
            (s.service_account_path, self.config_dir / "oauth2service.json"),
        ]
        for source, target in pairs:
            if not source or not Path(source).is_file():
                continue
            if target.exists() and Path(source).resolve() == target.resolve():
                continue
            shutil.copyfile(source, target)
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
            self._log(f"已载入凭据文件：{target.name}")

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

    # -------------------------------------------------------------- auth
    def _on_mode_changed(self, mode: str) -> None:
        self.auth_stack.setCurrentIndex(logic.MODES.index(mode))
        self.authorize_button.setText(
            "检查授权" if mode == logic.MODE_SERVICE_ACCOUNT else "前往 Google 授权")
        self.authorized = False
        self._refresh_auth_status()

    def _refresh_auth_status(self) -> None:
        s = self._collect_settings()
        state, text, color = "warn", "待授权", "#d99a16"
        if self.authorized:
            state, text, color = "ok", "已授权", "#2e9e4f"
        elif s.mode == logic.MODE_PERSONAL:
            cfg = self.config_dir / f"{s.email}.cfg" if s.email else None
            if cfg and cfg.is_file():
                state, text, color = "ok", "已授权（本地凭证）", "#2e9e4f"
            elif not s.client_secrets_path:
                state, text, color = "bad", "缺少 OAuth 客户端文件", "#c0392b"
        elif s.mode == logic.MODE_SERVICE_ACCOUNT:
            if not s.service_account_path:
                state, text, color = "bad", "缺少服务账号密钥文件", "#c0392b"
            else:
                text = "待检查授权"
        else:
            text = "每次运行需浏览器登录"
        self.lamp.setStyleSheet(f"color: {color};")
        self.auth_status_label.setText(f"授权状态：{text}（{logic.MODE_LABELS[s.mode]}）")
        self.auth_pill.setText(f"授权：{text}")
        self.auth_pill.setProperty("state", state)
        self.auth_pill.style().unpolish(self.auth_pill)
        self.auth_pill.style().polish(self.auth_pill)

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
        if self.process is not None:
            QMessageBox.information(self, "任务运行中", "已有任务在运行，请等待完成或先停止。")
            return
        s = self._collect_settings()
        problems = logic.validate_settings(s, action)
        if problems:
            QMessageBox.warning(self, "请先完善配置", "\n".join(problems))
            if action in ("authorize", "check-service-account"):
                self.stack.setCurrentIndex(1)
                self.nav_group.button(1).setChecked(True)
            return
        self._save_settings()
        self._stage_credentials()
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
        self._update_progress_ui()

        process = QProcess(self)
        process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        env = QProcessEnvironment.systemEnvironment()
        env.insert("PYTHONUNBUFFERED", "1")
        env.insert("PYTHONIOENCODING", "utf-8")
        for key, value in logic.proxy_env(s, self.proxy_pass_edit.text()).items():
            env.insert(key, value)
        process.setProcessEnvironment(env)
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

    def _stop(self) -> None:
        if self.process is None:
            return
        self._log("用户停止任务。")
        self.process.terminate()
        if not self.process.waitForFinished(3000):
            self.process.kill()

    def _set_running(self, running: bool) -> None:
        self.count_button.setEnabled(not running)
        self.backup_button.setEnabled(not running)
        self.authorize_button.setEnabled(not running)
        self.reauthorize_button.setEnabled(not running)
        self.stop_button.setEnabled(running)

    def _on_output(self) -> None:
        if self.process is None:
            return
        chunk = bytes(self.process.readAllStandardOutput()).decode("utf-8", "replace")
        self.full_output += chunk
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
        self._log(text)
        if logic.parse_progress_line(text, self.progress):
            self._update_progress_ui()
        if "authentication flow has completed" in text.lower():
            self.authorized = True
            self._refresh_auth_status()
            self.progress_status.setText("授权完成，正在继续…")

    def _update_progress_ui(self) -> None:
        p = self.progress
        self.progress_bar.setValue(p.percent)
        self.stat_values["total"].setText(str(p.total) if p.total else "—")
        self.stat_values["already"].setText(str(p.already) if p.already else "—")
        self.stat_values["backed"].setText(
            f"{p.backed_up} / {p.to_backup}" if p.to_backup else str(p.backed_up or "—"))
        self.stat_values["refresh"].setText(
            f"{p.refreshed} / {p.to_refresh}" if p.to_refresh else "—")
        if p.phase == "listing":
            self.progress_status.setText(f"正在获取邮件列表，已发现 {p.total} 封…")
        elif p.phase == "examine":
            self.progress_status.setText(f"正在核对本地已导出邮件，共 {p.total} 封…")
        elif p.phase == "backup":
            self.progress_status.setText(
                f"正在下载邮件：{p.backed_up} / {p.to_backup}（已跳过已导出 {p.already} 封）")
        elif p.phase == "refresh":
            self.progress_status.setText(f"正在刷新标签：{p.refreshed} / {p.to_refresh}")

    def _on_process_error(self, _error) -> None:
        if self.process is not None and self.process.state() == QProcess.ProcessState.NotRunning:
            self._log("核心程序启动失败。")

    def _on_finished(self, exit_code: int, _status) -> None:
        if self.output_buffer.strip():
            self._handle_line(self.output_buffer)
            self.output_buffer = ""
        action, self.current_action = self.current_action, ""
        self.process = None
        self._set_running(False)
        self._log(f"核心程序结束，退出码 {exit_code}。")
        if exit_code == 0:
            self._on_success(action)
        else:
            self.statusBar().showMessage("操作未完成")
            self.progress_status.setText("操作未完成，详见弹出的说明与运行日志。")
            self._show_classified_error(exit_code)

    def _on_success(self, action: str) -> None:
        self.authorized = True
        self._refresh_auth_status()
        self.statusBar().showMessage("完成")
        if action == "count":
            count = self.progress.count_result
            self.progress_bar.setValue(100)
            self.progress_status.setText(
                f"统计完成：该邮箱全部邮件共 {count} 封。" if count is not None
                else "统计完成。")
            if count is not None:
                self.stat_values["total"].setText(str(count))
        elif action == "backup":
            self.progress.phase = "done"
            self.progress_bar.setValue(100)
            self.progress_status.setText(
                f"导出完成：本次下载 {self.progress.backed_up} 封，"
                f"跳过已导出 {self.progress.already} 封。保存目录："
                f"{self.folder_edit.text()}")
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
        self.nav_group.button(index).setChecked(True)

    # ------------------------------------------------------------- proxy
    def _test_proxy(self) -> None:
        s = self._collect_settings()
        self.proxy_result_label.setText("正在测试…")
        self.proxy_test_button.setEnabled(False)

        def run() -> None:
            ok, message = logic.test_proxy(s)
            self.proxy_test_done.emit(ok, message)

        threading.Thread(target=run, daemon=True).start()

    def _on_proxy_test_done(self, ok: bool, message: str) -> None:
        self.proxy_test_button.setEnabled(True)
        self.proxy_result_label.setText(message)
        self.proxy_result_label.setStyleSheet(
            "color: #1e6b34;" if ok else "color: #9c2323;")
        self._log(f"代理测试：{message}")

    def _log(self, text: str) -> None:
        if hasattr(self, "log_view"):
            self.log_view.appendPlainText(text)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv if argv is None else argv)
    multiprocessing.freeze_support()
    if "--gyb-core" in argv:
        # Frozen GUI exe re-invoked as the backup core subprocess.
        import gyb

        gyb.main(argv[argv.index("--gyb-core") + 1:])
        return 0
    app = QApplication(argv)
    app.setApplicationName(logic.APP_NAME)
    font = QFont()
    font.setFamilies(["Microsoft YaHei UI", "Microsoft YaHei",
                      "Noto Sans CJK SC", "PingFang SC", "sans-serif"])
    font.setPointSize(10)
    app.setFont(font)
    app.setStyleSheet(QSS)
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
