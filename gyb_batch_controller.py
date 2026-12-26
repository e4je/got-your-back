"""Qt side of the batch protocol. Only the core ever handles Google credentials."""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QTimer, Signal
from PySide6.QtWidgets import QMessageBox

import gyb_gui_logic as logic
from gyb_batch import Batch, STATE_FILENAME
from gyb_directory import valid_email


class BatchController(QObject):
    inspected = Signal(int, object, str, bool)

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.page = window.batch_page
        self.directory = window.directory_page
        self.process = None
        self.active = ""
        self.authorized = False
        self.buffer = bytearray()
        self.revision = 0
        self.stopping = False
        self.kill_timer = QTimer(self)
        self.kill_timer.setSingleShot(True)
        self.kill_timer.timeout.connect(self._force_stop)
        self.directory.fetch.connect(self.fetch)
        self.directory.cancel.connect(lambda: self.stop("cancelled"))
        self.directory.selected.connect(self.add_emails)
        self.page.start.connect(self.start)
        self.page.resume.connect(self.resume)
        self.page.pause.connect(lambda: self.stop("paused"))
        self.page.cancel.connect(lambda: self.stop("cancelled"))
        self.page.reauth.connect(lambda: self.resume(self.page.folder(), False))
        self.page.report.connect(self.report)
        self.page.folder_changed.connect(self.inspect)
        self.inspected.connect(self._on_inspected)

    def add_emails(self, emails):
        self.page.add_emails(emails)
        self.window._goto_page(5)

    def inspect(self, folder, startup=False):
        self.revision += 1
        revision = self.revision
        self.page.set_batch(None)
        root = Path(folder).expanduser()
        if not folder or not (root / STATE_FILENAME).is_file():
            return
        self.page.set_status("正在核验上次的批次和邮件数据库…")

        def load():
            try:
                batch = Batch.load(root)
                data, error = batch.to_dict() if batch else None, ""
            except (ValueError, OSError):
                data, error = None, "无法核验批次文件，请检查文件和目录权限，或选择其他目录。"
            self.inspected.emit(revision, data, error, startup)

        # Hundreds of mailbox databases may live on a slow external disk.
        threading.Thread(target=load, daemon=True).start()

    def _on_inspected(self, revision, data, error, startup):
        if revision != self.revision:
            return
        self.page.set_batch(data)
        if error:
            self.page.set_status(error)
        elif data and data["status"] != "completed":
            self.page.set_status("检测到未完成批次。继续时会跳过已核验完成的邮箱，保留已有邮件。")
            if startup and not self.active and self.window.stack.currentIndex() == 0:
                self.window._goto_page(5)

    def report(self, folder, path, failed_only):
        try:
            batch = Batch.load(Path(folder).expanduser())
            if batch is None:
                raise ValueError
            batch.report(Path(path), failed_only)
        except (OSError, ValueError):
            QMessageBox.warning(self.window, "报告未保存", "请检查批次状态文件和目标路径是否可用。")
        else:
            self.page.set_status("已保存到 " + path)

    def fetch(self, admin, profiles):
        if not valid_email(admin):
            QMessageBox.warning(self.window, "管理员邮箱", "请填写用于读取组织目录的管理员邮箱。")
            return
        self.submit("directory", profiles=profiles)

    def start(self, folder, emails, parallel, precheck):
        root = Path(folder).expanduser().resolve()
        if (root / STATE_FILENAME).exists():
            if QMessageBox.question(
                    self.window, "此目录已有批次",
                    "开始新批次将替换原名单、批次状态和自动报告。邮箱目录和邮件仍会保留。"
                    "确定要开始新批次吗？",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
        self.submit("batch", root=str(root), emails=emails,
                    parallel=parallel, precheck=precheck)

    def resume(self, folder, failed_only):
        self.submit("batch", root=str(Path(folder).expanduser().resolve()), failed_only=failed_only)

    def submit(self, action, **options):
        w = self.window
        if self.active or w.process is not None:
            QMessageBox.information(w, "任务运行中", "请先暂停或等待当前任务完成。")
            return
        settings = w._collect_settings()
        if settings.mode != logic.MODE_KEYLESS:
            QMessageBox.information(w, "需要无密钥模式", "请在「账号与授权」选择 Workspace 无密钥只读模式。")
            w._goto_page(1)
            return
        # Directory and roster jobs do not depend on the single-mailbox form.
        admin = settings.admin_email
        if admin and not valid_email(admin):
            QMessageBox.warning(w, "管理员邮箱", "请在「组织邮箱」更正管理员邮箱，或留空以自行选择登录账号。")
            w._goto_page(4)
            return
        problems = logic.validate_settings(settings, action)
        if problems:
            QMessageBox.warning(w, "请先完善配置", "\n".join(problems))
            w._goto_page(1 if not logic.SA_EMAIL_RE.fullmatch(settings.impersonate_service_account) else 2)
            return
        if action == "batch":
            self.revision += 1
            self.page.set_folder(options["root"])
        w._save_settings()
        self._ensure_process()
        self.stopping = False
        self._busy(action)
        self._status("正在准备任务…")
        self._send(action, settings=settings.to_dict(), admin=admin,
                   config_dir=str(w.config_dir), **options)

    def _ensure_process(self):
        env = self.window.core_environment()
        if self.process:
            if self.process.processEnvironment() == env:
                return
            self.shutdown()
        process = self.process = QProcess(self)
        process.setProcessEnvironment(env)
        process.readyReadStandardOutput.connect(self._read)
        # Never merge third-party diagnostics into the protocol or the GUI log.
        process.readyReadStandardError.connect(process.readAllStandardError)
        process.finished.connect(self._exited)
        process.errorOccurred.connect(self._error)
        command = (["--gyb-batch"] if getattr(sys, "frozen", False) else
                   ["-u", str(Path(__file__).with_name("gyb_batch_core.py"))])
        process.start(sys.executable, command)

    def _send(self, action, **values):
        self.process.write((json.dumps(dict(action=action, **values)) + "\n").encode("utf-8"))

    def _busy(self, action):
        self.active = action
        self.page.setEnabled(action != "directory")
        self.directory.setEnabled(action != "batch")
        self.page.set_busy(action == "batch")
        self.directory.set_busy(action == "directory")
        self.window._set_running(bool(action))
        self.window.stop_button.setEnabled(False)
        for index in (1, 2):
            self.window.stack.widget(index).setEnabled(not action)
        self.window.statusBar().showMessage(
            {"directory": "正在获取组织邮箱", "batch": "正在批量导出"}.get(action, "就绪"))

    def stop(self, status):
        if self.active and not self.stopping:
            self.stopping = True
            self._send(status)
            self._status("正在停止任务并保留进度…")
            # No kill timer here: browser login can legitimately wait
            # minutes, and killing the core would drop the operator
            # token. Shutdown (GUI close) still force-stops.

    def _force_stop(self):
        if self.stopping and self.process:
            self.process.kill()

    def shutdown(self):
        if self.process:
            process = self.process
            self.stopping = True
            self._send("quit")
            process.closeWriteChannel()
            if not process.waitForFinished(3500):
                process.kill()
                process.waitForFinished(1500)

    def _error(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            self._exited()

    def _exited(self):
        self.kill_timer.stop()
        self._read()
        if self.process:
            self.process.deleteLater()
        self.process = None
        self.buffer.clear()
        self.authorized = False
        if self.active:
            if self.active == "batch":
                self.inspect(self.page.folder())
            self._status("已停止，原有数据已保留。" if self.stopping else
                         "核心进程已中断，请检查配置后重新启动任务。")
            self._busy("")
        self.window._refresh_auth_status()

    def _status(self, text):
        page = self.directory if self.active == "directory" else self.page
        page.set_status(text)

    def _read(self):
        if not self.process:
            return
        self.buffer.extend(self.process.readAllStandardOutput().data())
        while b"\n" in self.buffer:
            line, _, rest = self.buffer.partition(b"\n")
            self.buffer = rest
            try:
                payload = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            self._event(payload)

    def _event(self, payload):
        event = payload["event"]
        if event == "login":
            self._status("请在系统浏览器中登录 Google 并授权，完成后将自动继续。")
        elif event == "authorized":
            self.authorized = True
            self.window._refresh_auth_status()
        elif event == "users":
            self.directory.set_users(payload["users"])
        elif event == "profile":
            self.directory.set_profile(payload["email"], payload["messages"],
                                       payload["threads"], payload["error"])
            self._status(f"正在查封数 {payload['count']} / {payload['total']}，失败 {payload['failed']} 个。")
        elif event == "state":
            self.page.set_batch(payload["batch"])
        elif event == "notice":
            self._status(payload["message"])
            if "GiB" in payload["message"]:
                self.window._log(payload["message"])
        elif event == "end":
            self.kill_timer.stop()
            self._status(payload["message"])
            self.window._log(payload["message"])
            self.authorized = payload["authorized"]
            self.window._refresh_auth_status()
            self._busy("")
            if payload["warning"] and not self.stopping:
                QMessageBox.warning(self.window, "任务提示", payload["message"])
            self.stopping = False
