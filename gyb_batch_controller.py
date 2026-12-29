"""Qt side of the batch protocol. Only the core ever handles Google credentials."""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, Signal
from PySide6.QtWidgets import QMessageBox

import gyb_gui_logic as logic
from gyb_batch import (
    Batch, RECHECK_HINT, RECOVERY_HINTS, STATE_FILENAME, backup_count, recovery_issue,
)
from gyb_directory import valid_email


class BatchController(QObject):
    inspected = Signal(int, object, str, bool)
    previewed = Signal(int, str, object)
    removed = Signal(int, object, str)
    marked = Signal(str, object)

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.page = window.batch_page
        self.directory = window.directory_page
        self.accounts = window.accounts_page
        self.process = None
        self.active = ""
        self.authorized = False
        self.buffer = bytearray()
        self.revision = 0
        self.inspected_folder = ""
        self.preview_revision = 0
        self.editing = False
        self.stopping = False
        self.directory.fetch.connect(self.fetch)
        self.accounts.refresh_gmail.connect(
            lambda emails: self.submit("accounts", emails=list(emails)))
        self.accounts.gmail_differences.connect(self.mark_pending)
        self.marked.connect(self._on_marked)
        self.directory.cancel.connect(lambda: self.stop("cancelled"))
        self.directory.selected.connect(self.add_emails)
        self.page.start.connect(self.start)
        self.page.resume.connect(self.resume)
        self.page.pause.connect(lambda: self.stop("paused"))
        self.page.cancel.connect(lambda: self.stop("cancelled"))
        self.page.reauth.connect(lambda: self.resume(self.page.folder(), False))
        self.page.report.connect(self.report)
        self.page.folder_changed.connect(self.inspect)
        self.page.draft_changed.connect(self.preview)
        self.previewed.connect(self._on_previewed)
        self.page.remove.connect(self.remove)
        self.removed.connect(self._on_removed)
        self.inspected.connect(self._on_inspected)

    def mark_pending(self, folder, differences):
        """Persist 待增量 flips from a Gmail-count refresh, off the UI thread."""
        root = Path(folder).expanduser()

        def update():
            try:
                batch = Batch.mark_pending_incremental(root, differences)
                data = batch.to_dict() if batch else None
            except (OSError, ValueError, RuntimeError, SystemExit):
                data = None
            self.marked.emit(str(root), data)

        threading.Thread(target=update, daemon=True).start()

    def _on_marked(self, folder, data):
        if not data or self.active:
            return
        if Path(self.page.folder()).expanduser() != Path(folder):
            return
        pending = [j for j in data["jobs"].values() if j["status"] == "pending"]
        self.page.set_batch(data)
        if pending:
            self.page.set_status(
                f"{len(pending)} 个邮箱 Gmail 封数多于本地，已标记为待增量。"
                "点击「继续增量导出」只补新增邮件。")
            self.window._log(f"已标记 {len(pending)} 个邮箱为待增量。")

    def add_emails(self, emails):
        self.page.add_emails(emails)
        self.window._goto_page(5)

    def inspect(self, folder, startup=False):
        self.revision += 1
        self.preview_revision += 1
        self.inspected_folder = folder
        revision = self.revision
        root = Path(folder).expanduser()
        issue = recovery_issue(root) if folder else ""
        self.page.set_batch(None, issue)
        if not folder or issue:
            return
        self.page.set_status("正在核验上次的批次和邮件数据库…")

        def load():
            try:
                batch = Batch.load(root)
                # The drive can disappear while checking thousands of EMLs.
                error = recovery_issue(root) or ("" if batch else "missing_state")
                data = batch.to_dict() if batch and not error else None
            except (ValueError, OSError):
                data, error = None, recovery_issue(root) or "unreadable"
            self.inspected.emit(revision, data, error, startup)

        # Hundreds of mailbox databases may live on a slow external disk.
        threading.Thread(target=load, daemon=True).start()

    def _on_inspected(self, revision, data, error, startup):
        # The path can change before editingFinished starts a new inspection.
        if revision != self.revision or self.page.folder() != self.inspected_folder:
            return
        self.page.set_batch(data, error)
        if (startup and data and data["status"] not in ("cancelled", "completed")
                and not self.active and self.window.stack.currentIndex() == 0):
            self.window._goto_page(5)

    def preview(self, folder, emails):
        self.preview_revision += 1
        revision = self.preview_revision
        root = Path(folder).expanduser()

        def read_counts():
            counts = {}
            for email in emails:
                if revision != self.preview_revision:
                    return
                counts[email] = backup_count(root, email)
            self.previewed.emit(revision, folder, counts)

        threading.Thread(target=read_counts, daemon=True).start()

    def _on_previewed(self, revision, folder, counts):
        if revision == self.preview_revision:
            self.page.set_history(folder, counts)

    def remove(self, folder, email, roster):
        if self.editing or self.active or self.window.process is not None or self.window.organizing:
            QMessageBox.information(self.window, "任务运行中", "请先暂停或等待当前任务完成，再移除邮箱。")
            return
        if not folder or self.page.folder() != folder:
            return
        self.revision += 1
        revision = self.revision
        self.editing = True
        self.page.setEnabled(False)
        self.page.set_status("正在核验并更新批次名单…")
        root = Path(folder).expanduser()

        def update():
            # The coordinator's lock spans load, reconciliation and atomic save.
            try:
                batch = Batch.remove_saved(root, email, roster)
                data, error = batch.to_dict() if batch else None, ""
            except SystemExit:
                data, error = None, "无法取得批次锁。若其他窗口正在导出，请先暂停，再移除邮箱。"
            except (OSError, ValueError, RuntimeError):
                data, error = None, "未能移除邮箱。请重新选择原目录，核对名单、文件和写入权限。"
            self.removed.emit(revision, data, error)

        threading.Thread(target=update, daemon=True).start()

    def _on_removed(self, revision, data, error):
        self.editing = False
        self.page.setEnabled(True)
        if revision != self.revision:
            return
        if error:
            issue = recovery_issue(Path(self.page.folder()).expanduser())
            if issue:
                self.page.set_batch(None, issue)
                error = RECOVERY_HINTS[issue][1]
            else:
                self.page.set_status(error)
            QMessageBox.warning(self.window, "未移除邮箱", error)
            return
        self.page.set_batch(data)
        if not data:
            self.page.set_status("批次名单已清空，原邮件、整理视图和原报告已保留。添加邮箱后可开始新批次。")
        elif not self.page.needs_recheck():
            self.page.set_status("已移除邮箱，原文件保留。重新导出的报告按当前名单统计。")

    def report(self, folder, path, failed_only):
        root = Path(folder).expanduser()
        try:
            batch = Batch.load(root)
            if batch is None:
                raise ValueError
            batch.report(Path(path), failed_only)
        except (OSError, ValueError):
            issue = recovery_issue(root)
            message = "请检查批次状态文件和目标路径是否可用。"
            if issue:
                self.page.set_batch(None, issue)
                message = RECOVERY_HINTS[issue][1]
            QMessageBox.warning(self.window, "报告未保存", message)
        else:
            self.page.set_batch(batch.to_dict())
            hint = RECHECK_HINT if self.page.needs_recheck() else ""
            self.page.set_status(hint + "已保存到 " + path)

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
        if self.active or self.editing or not folder:
            return
        root = Path(folder).expanduser()
        issue = recovery_issue(root)
        if issue:
            self.revision += 1
            self.page.set_batch(None, issue)
            QMessageBox.warning(self.window, "无法继续导出", RECOVERY_HINTS[issue][1])
            return
        self.submit("batch", root=str(root.resolve()), failed_only=failed_only)

    def submit(self, action, **options):
        w = self.window
        if self.active or self.editing or w.process is not None or w.organizing:
            QMessageBox.information(w, "任务运行中", "请先暂停或等待当前任务完成。")
            if action == "accounts":
                self.accounts.finish_gmail_refresh("有任务正在运行，Gmail 封数未刷新。")
            return
        settings = w._collect_settings()
        if settings.mode != logic.MODE_KEYLESS:
            QMessageBox.information(w, "需要无密钥模式", "请在「账号与授权」选择 Workspace 无密钥只读模式。")
            if action == "accounts":
                self.accounts.finish_gmail_refresh("需要 Workspace 无密钥只读模式，Gmail 封数未刷新。")
            w._goto_page(1)
            return
        # Directory and roster jobs do not depend on the single-mailbox form.
        admin = settings.admin_email if action == "directory" else ""
        if action == "directory" and not valid_email(admin):
            QMessageBox.warning(w, "管理员邮箱", "请在「组织邮箱」更正用于读取目录的管理员邮箱。")
            w._goto_page(4)
            return
        problems = logic.validate_settings(settings, action)
        if problems:
            QMessageBox.warning(w, "请先完善配置", "\n".join(problems))
            if action == "accounts":
                self.accounts.finish_gmail_refresh("配置不完整，Gmail 封数未刷新。")
            w._goto_page(1 if not logic.SA_EMAIL_RE.fullmatch(settings.impersonate_service_account) else 2)
            return
        if not settings.remember_login:
            if action == "accounts":
                # Per-row label, no modal or browser authorization.
                for email in options.get("emails", []):
                    self.accounts.set_gmail_profile(
                        email, None, "尚未登录，请到「账号与授权」页登录后再刷新。")
                self.accounts.finish_gmail_refresh(
                    "尚未登录，Gmail 封数未刷新。请到「账号与授权」页登录后再试。")
                return
            QMessageBox.information(w, "尚未登录", "请到「账号与授权」页登录后再试。")
            w._goto_page(1)
            return
        if action == "batch":
            self.revision += 1
            self.preview_revision += 1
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
        self.page.setEnabled(action not in ("directory", "accounts"))
        self.directory.setEnabled(action not in ("batch", "accounts"))
        self.page.set_busy(action == "batch")
        self.directory.set_busy(action == "directory")
        self.window._set_running(bool(action))
        self.window.stop_button.setEnabled(False)
        # Keep logout reachable while locking the identity in use.
        for widget in (*self.window.mode_radios.values(), self.window.impersonate_edit,
                       self.window.remember_login_check, self.window.stack.widget(2)):
            widget.setEnabled(not action)
        self.window.statusBar().showMessage(
            {"directory": "正在获取组织邮箱", "batch": "正在批量导出",
             "accounts": "正在刷新 Gmail 封数"}.get(action, "就绪"))

    def stop(self, status):
        if not self.active or self.stopping:
            return
        if status == "cancelled" and self.active == "batch":
            if QMessageBox.question(
                    self.window, "取消整批",
                    "确定要取消整批导出吗？已导出的邮件和批次进度都会保留。"
                    "之后可以查看报告或继续导出。",
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No) != QMessageBox.Yes:
                return
        if self.active and not self.stopping:
            self.stopping = True
            self._send(status)
            self._status("正在停止任务并保留进度…")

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
        self._read()
        if self.process:
            self.process.deleteLater()
        self.process = None
        self.buffer.clear()
        self.authorized = False
        if self.active:
            was_batch = self.active == "batch"
            self._status("已停止，原有数据已保留。" if self.stopping else
                         "核心进程已中断，请检查配置后重新启动任务。")
            if self.active == "accounts":
                self.accounts.finish_gmail_refresh("核心进程已中断，Gmail 封数刷新未完成。")
            self._busy("")
            if was_batch:
                self.inspect(self.page.folder())
        self.window._refresh_auth_status()

    def _status(self, text):
        if self.active == "accounts":
            self.accounts.summary.setText(text)
            return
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
            self._status("尚未登录，请到「账号与授权」页授权后再试。")
        elif event == "authorized":
            self.authorized = True
            self.window.login_expired = False
            self.window._refresh_auth_status()
        elif event == "users":
            self.directory.set_users(payload["users"])
        elif event == "profile":
            self.directory.set_profile(payload["email"], payload["messages"],
                                       payload["threads"], payload["error"])
            self._status(f"正在统计邮件和会话数量，已查询 {payload['count']} / {payload['total']} 个邮箱，"
                         f"其中 {payload['failed']} 个查询失败。")
        elif event == "account_profile":
            self.accounts.set_gmail_profile(payload["email"], payload["messages"],
                                            payload["error"])
        elif event == "state":
            self.page.set_batch(payload["batch"])
        elif event == "notice":
            self._status(payload["message"])
            if (payload["message"] == RECHECK_HINT or
                    any(key in payload["message"] for key in ("GiB", "诊断", "整理视图"))):
                self.window._log(payload["message"])
        elif event == "end":
            was_accounts = self.active == "accounts"
            self._status(payload["message"])
            if was_accounts:
                self.accounts.finish_gmail_refresh(payload["message"])
            self.window._log(payload["message"])
            self.authorized = payload["authorized"]
            if payload.get("login_required"):
                self.window.login_expired = True
            self.window._refresh_auth_status()
            self._busy("")
            if payload.get("recovery_issue"):
                self.page.set_batch(None, payload["recovery_issue"])
            if payload["warning"] and not was_accounts:
                QMessageBox.warning(self.window, "任务提示", payload["message"])
                if payload.get("login_required"):
                    self.window._goto_page(1)
            self.stopping = False
