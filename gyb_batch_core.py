"""Long-lived GUI child. Owns the operator login, scheduling and durable state."""

from __future__ import annotations

import json
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import replace
from pathlib import Path

# gyb first: it points the CA env vars at the bundled cacerts.pem before
# httplib2 (pulled in by google_auth_httplib2) freezes its default
# CA_CERTS to certifi data the frozen exe does not ship.
import gyb
import google_auth_httplib2
from google.auth import impersonated_credentials
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError
import gyb_directory as directory
import gyb_gui_logic as logic
from gyb_batch import (
    Batch, RECHECK_HINT, RECHECK_REASON, RECOVERY_HINTS, backup_count, batch_lock,
    mailbox_folder, recovery_issue,
)
from gyb_batch_worker import AUTH_REQUIRED, DISK_FULL, MailboxWorker, api_service

DAILY_MESSAGE = "每日配额已耗尽，整批已暂停。请在配额重置后继续导出。"
LOGIN_MESSAGE = "尚未登录或登录已失效。请到「账号与授权」页重新授权，授权后点继续导出会自动续跑未完成邮箱。"
REFRESH_MESSAGE = "暂时无法刷新登录。请检查网络和代理能否访问 oauth2.googleapis.com 后重试，已保存的登录仍保留。"


class LoginRequired(Exception):
    pass


class DailyLimit(Exception):
    pass


class Stopped(Exception):
    pass


class TaskError(Exception):
    """User-visible messages only. Never wrap raw API or OAuth text."""


class RecoveryError(TaskError):
    def __init__(self, issue):
        self.issue = issue
        super().__init__(RECOVERY_HINTS[issue][1])


def gmail_failure(exc):
    """Classify Gmail/profile failures without forwarding their contents."""
    if gyb.login_expired(exc):
        raise LoginRequired from None
    if isinstance(exc, HttpError):
        status, reason, _ = gyb.http_details(exc)
        decision = gyb.retry_decision(status, reason)
        if decision == "daily_limit":
            raise DailyLimit from None
        if decision == "retry":
            return "Gmail 暂时限流或服务繁忙"
        if status != 403:
            return "请求失败，请检查网络、代理和邮箱是否已开通 Gmail"
    # Systemic configuration errors: pausing the whole batch beats
    # retrying every mailbox for 21 minutes against the same wall.
    kind, hint = gyb.gmail_auth_error(exc, keyless=True)
    if kind in ("signjwt_missing", "dwd_not_authorized"):
        raise TaskError(f"整批已暂停：{hint}，修好后点继续导出。") from None
    if kind == "token_expired" and isinstance(exc, RefreshError):
        raise LoginRequired from None
    if kind in ("mailbox_unavailable", "gmail_forbidden") or isinstance(exc, RefreshError):
        return hint
    return "请求失败，请检查网络、代理和邮箱是否已开通 Gmail"


class Operator:
    """Only this process holds a renewable source. Serialize source renewal."""

    def __init__(self, source, principal):
        self.source = source
        self.principal = principal
        self.lock = threading.Lock()
        self.expired = False

    def delegated(self, subject, scope):
        http = gyb._createHttpObj(timeout=30)
        request = google_auth_httplib2.Request(http)
        try:
            with self.lock:
                if self.expired:
                    raise LoginRequired
                if not self.source.valid:
                    try:
                        self.source.refresh(request)
                    except Exception as exc:
                        if gyb.oauth_login_invalid(exc):
                            self.expired = True
                            raise LoginRequired from None
                        raise TaskError(
                            REFRESH_MESSAGE + "（%s）"
                            % gyb.transport_failure_reason(exc)) from None
                credentials = impersonated_credentials.Credentials(
                    source_credentials=self.source, target_principal=self.principal,
                    target_scopes=[scope], subject=subject)
            credentials.refresh(request)
            return credentials
        finally:
            http.close()

    def grant(self, email):
        creds = self.delegated(email, logic.READONLY_SCOPE)
        return creds.token, creds.expiry

    def profile(self, email, stop):
        credentials = self.delegated(email, logic.READONLY_SCOPE)
        if stop.is_set():
            raise Stopped
        service = api_service(credentials)
        try:
            return directory.get_profile(service)
        finally:
            service.close()


class Session:
    def __init__(self, emit):
        self.emit = emit
        self.operator = None
        self.pool = ThreadPoolExecutor(max_workers=20)
        self.stop = threading.Event()
        self.stop_status = "paused"
        self.batch = None
        self.last_saved = 0.0

    def interrupt(self, status):
        if not self.stop.is_set():
            self.stop_status = status
        self.stop.set()

    def check_stop(self):
        if self.stop.is_set():
            raise Stopped

    def notice(self, message):
        self.emit("notice", message=message)

    def checkpoint(self, *, force=False, precheck=False):
        now = time.monotonic()
        if force or now - self.last_saved >= 1:
            self.batch.save()
            data = self.batch.to_dict()
            if precheck:
                data["status"] = "precheck"
            self.emit("state", batch=data)
            self.last_saved = now

    def login(self, settings, admin, config_dir=None):
        # Reopen the same DPAPI record for each command. Logout or a new
        # login in another window must not leave a stale operator cached.
        self.check_stop()
        self.operator = None
        if not settings.remember_login:
            raise LoginRequired
        try:
            source = gyb.getCloudCredentials(
                None, renewable=True, remember_dir=config_dir,
                service_account=settings.impersonate_service_account,
                notify=self.notice, require_remembered=True)
        except gyb.LoginRequiredError:
            self.check_stop()
            raise LoginRequired from None
        except gyb.LoginRefreshError as exc:
            self.check_stop()
            detail = "（%s）" % exc.reason if exc.reason else ""
            raise TaskError(REFRESH_MESSAGE + detail) from None
        self.check_stop()
        self.operator = Operator(source, settings.impersonate_service_account)
        self.emit("authorized")

    def profiles(self, emails, parallel):
        """Bound in-flight requests so cancellation never queues the entire org."""
        todo = iter(emails)
        pending = {}
        try:
            while True:
                self.check_stop()
                while len(pending) < parallel and (email := next(todo, None)) is not None:
                    pending[self.pool.submit(self.operator.profile, email, self.stop)] = email
                if not pending:
                    return
                ready, _ = wait(pending, timeout=0.2, return_when=FIRST_COMPLETED)
                for future in ready:
                    self.check_stop()
                    email = pending.pop(future)
                    try:
                        messages, threads = future.result()
                        error = ""
                    except (LoginRequired, Stopped, TaskError):
                        raise
                    except Exception as exc:
                        messages = threads = None
                        error = gmail_failure(exc)
                    yield email, messages, threads, error
        finally:
            for future in pending:
                future.cancel()

    def account_profiles_login_failed(self, command):
        emails = list(dict.fromkeys(
            e.strip().lower() for e in command.get("emails", [])
            if isinstance(e, str) and directory.valid_email(e.strip())))
        error = "尚未登录或登录已失效，请到「账号与授权」页重新授权后再刷新。"
        for n, email in enumerate(emails, 1):
            self.emit("account_profile", email=email, messages=None, error=error,
                      count=n, total=len(emails), failed=n)
        return f"Gmail 封数刷新失败：{error}"

    def account_profiles(self, command):
        emails = list(dict.fromkeys(
            e.strip().lower() for e in command.get("emails", [])
            if isinstance(e, str) and directory.valid_email(e.strip())))
        done, failed = set(), 0
        try:
            for n, (email, messages, _threads, error) in enumerate(
                    self.profiles(emails, 8), 1):
                done.add(email)
                failed += bool(error)
                self.emit("account_profile", email=email, messages=messages,
                          error=error, count=n, total=len(emails), failed=failed)
        except (LoginRequired, DailyLimit, TaskError, Stopped) as exc:
            if isinstance(exc, LoginRequired):
                error = "尚未登录或登录已失效，请到「账号与授权」页重新授权后再刷新。"
            elif isinstance(exc, DailyLimit):
                error = "Gmail 每日配额已耗尽，暂时无法查询封数。"
            elif isinstance(exc, Stopped):
                error = "查询已停止。"
            else:
                error = str(exc)
            remaining = [e for e in emails if e not in done]
            for offset, email in enumerate(remaining, 1):
                failed += 1
                self.emit("account_profile", email=email, messages=None,
                          error=error, count=len(done) + offset,
                          total=len(emails), failed=failed)
            if isinstance(exc, Stopped):
                raise
        return (f"Gmail 封数刷新完成：共 {len(emails)} 个邮箱，失败 {failed} 个。"
                if emails else "没有可查询的邮箱。")

    def inventory(self, command):
        self.notice("正在读取组织目录…")
        try:
            creds = self.operator.delegated(command["admin"], directory.DIRECTORY_SCOPE)
            service = api_service(creds, directory=True)
            try:
                users = directory.list_users(service, self.stop.is_set)
            finally:
                service.close()
        except (LoginRequired, TaskError):
            raise
        except Exception as exc:
            self.check_stop()
            if gyb.login_expired(exc):
                self.notice(directory.directory_diagnostic(exc))
                raise LoginRequired from None
            raise TaskError(directory.directory_error(exc)) from None
        if users or not self.stop.is_set():
            self.emit("users", users=users)
        self.check_stop()
        summary = f"共获取 {len(users)} 个组织邮箱。"
        if command["profiles"]:
            self.notice(summary + "正在查询 Gmail 封数…")
            failed = 0
            emails = [u["email"] for u in users]
            for n, (email, messages, threads, error) in enumerate(self.profiles(emails, 8), 1):
                failed += bool(error)
                self.emit("profile", email=email, messages=messages, threads=threads,
                          error=error, count=n, total=len(users), failed=failed)
            summary += f"已查完封数，失败 {failed} 个。"
        return summary

    def precheck(self):
        batch = self.batch
        emails = [j.email for j in batch.jobs.values() if j.selected and
                  j.status in ("queued", "retrying") and j.total is None]
        if batch.precheck and emails:
            self.checkpoint(force=True, precheck=True)
            self.notice(f"正在预检 0 / {len(emails)} 个邮箱…")
            for n, (email, messages, _, error) in enumerate(self.profiles(emails, batch.parallel), 1):
                job = batch.jobs[email]
                job.total, job.precheck_error = messages, error
                self.checkpoint(precheck=True)
                self.notice(f"正在预检 {n} / {len(emails)} 个邮箱，查询失败的邮箱仍会尝试导出。")
        ok, message = batch.disk_check()
        if not ok:
            raise TaskError(message)
        self.notice(message)

    def export(self, settings, config_dir):
        batch = self.batch
        workers = {}
        try:
            while not batch.finished:
                self.check_stop()
                changed = False
                for email, worker in list(workers.items()):
                    try:
                        outcome = worker.poll()
                        for note in worker.notices:
                            self.notice(f"{email} {note}")
                        worker.notices.clear()
                    except (LoginRequired, TaskError):
                        raise
                    except Exception as exc:
                        outcome = 1, False, gmail_failure(exc)
                    if outcome is None:
                        continue
                    code, complete, reason = outcome
                    if code == AUTH_REQUIRED:
                        raise LoginRequired
                    if code == DISK_FULL:
                        raise TaskError("目标磁盘已满，整批已暂停。清理空间后可继续。")
                    if worker.view_warning:
                        self.notice(f"{email} {worker.view_warning}")
                    batch.finish(email, code, complete, reason, time.time())
                    changed = True
                    workers.pop(email).close()
                    if code == 21:
                        raise DailyLimit
                for job in batch.take(time.time()):
                    self.check_stop()
                    folder = mailbox_folder(batch.root, job.email)
                    mailbox = replace(settings, email=job.email, local_folder=str(folder))
                    args = logic.build_core_args(mailbox, "backup", config_dir,
                                         organize_root=batch.root / "整理视图")
                    workers[job.email] = MailboxWorker(job, args, self.pool, self.operator.grant)
                if workers or changed:
                    self.checkpoint(force=changed and not workers)
                if not batch.finished:
                    self.stop.wait(0.1 if workers else 1)
        finally:
            for worker in workers.values():
                worker.close()

    def run_batch(self, command, settings):
        root = Path(command["root"]).expanduser().resolve()
        if "emails" in command:
            batch = Batch(root, command["emails"], command["parallel"], command["precheck"])
        else:
            issue = recovery_issue(root)
            if issue:
                raise RecoveryError(issue)
            try:
                batch = Batch.load(root)
            except (OSError, ValueError):
                raise RecoveryError(recovery_issue(root) or "unreadable") from None
            if batch is None:
                raise RecoveryError(recovery_issue(root) or "missing_state")
            if any(job.reason == RECHECK_REASON for job in batch.jobs.values()):
                self.notice(RECHECK_HINT)
        batch.resume(command.get("failed_only", False))
        self.batch = batch
        stopped = False
        try:
            # Batch.load revalidated any saved previews. New jobs and legacy
            # checkpoints need their own lookup, independent of the GUI.
            for job in batch.jobs.values():
                if (job.selected and job.status in ("queued", "retrying")
                        and not job.exported and job.backup_count is None):
                    self.check_stop()
                    job.backup_count = backup_count(root, job.email)
            self.checkpoint(force=True)
            self.check_stop()
            if not batch.finished:
                ok, message = batch.disk_check()
                if not ok:
                    raise TaskError(message)
                self.login(settings, command["admin"], command.get("config_dir"))
                self.precheck()
                self.export(settings, Path(command["config_dir"]))
        except LoginRequired:
            batch.pause("auth_required")
            raise
        except DailyLimit:
            batch.pause("daily_limit")
            raise
        except Stopped:
            batch.pause(self.stop_status)
            stopped = True
        finally:
            if batch.status == "running":
                batch.pause("paused")
            self.checkpoint(force=True)
        # Commit cancellation first. Report generation can take time or
        # fail if the previous CSV is open in Excel.
        try:
            batch.report(root / "批量导出报告.csv")
        except OSError:
            if stopped:
                action = "取消" if self.stop_status == "cancelled" else "暂停"
                raise TaskError(f"整批已{action}，自动报告未保存。请使用「导出报告」另存。") from None
            raise TaskError("本轮已结束，自动写入报告失败，请使用「导出报告」另存。") from None
        if stopped:
            raise Stopped
        return {"completed": "全部邮箱已对账完成。", "failed": "本轮已结束，仍有失败邮箱，可只重试失败项。"
                }.get(batch.status, "本轮已结束，其他未完成邮箱可继续导出。") + "报告已保存到批量导出目录。"

    def execute(self, command):
        self.batch = None
        self.operator = None
        warning = True
        login_required = False
        issue = ""
        try:
            settings = logic.GuiSettings.from_dict(command["settings"])
            admin = command["admin"]
            if settings.mode != logic.MODE_KEYLESS or not logic.SA_EMAIL_RE.fullmatch(
                    settings.impersonate_service_account):
                raise TaskError("请配置 Workspace 无密钥只读模式和服务账号邮箱。")
            if command["action"] == "directory" and not directory.valid_email(admin):
                raise TaskError("请填写有效的管理员邮箱。")
            if command["action"] == "directory":
                self.login(settings, admin, command.get("config_dir"))
                message = self.inventory(command)
            elif command["action"] == "accounts":
                try:
                    self.login(settings, admin, command.get("config_dir"))
                except (LoginRequired, TaskError):
                    # Per-row errors instead of a modal: the local list stays usable.
                    message = self.account_profiles_login_failed(command)
                else:
                    message = self.account_profiles(command)
            else:
                root = Path(command["root"]).expanduser().resolve()
                with batch_lock(root):
                    message = self.run_batch(command, settings)
            warning = False
        except LoginRequired:
            self.stop.set()
            self.operator = None
            login_required = True
            message = (LOGIN_MESSAGE if self.batch else
                       "尚未登录或登录已失效。请到「账号与授权」页重新授权后再获取组织邮箱。")
        except DailyLimit:
            self.stop.set()
            message = DAILY_MESSAGE if self.batch else "Gmail 每日配额已耗尽，已停止查询。"
        except Stopped:
            warning = False
            if self.batch:
                action = "取消" if self.stop_status == "cancelled" else "暂停"
                message = f"整批已{action}，进度和批量导出报告已保存，可继续导出。"
            else:
                message = "已取消查询，已获取的数据保留在列表中。"
        except RecoveryError as exc:
            issue, message = exc.issue, str(exc)
        except TaskError as exc:
            message = str(exc)
        except SystemExit:
            message = "此批次正在另一窗口运行，请勿重复启动。"
        except OSError:
            if self.batch:
                issue = recovery_issue(self.batch.root)
            message = (RECOVERY_HINTS[issue][1] if issue else
                       "无法读写批次目录，请检查权限和磁盘空间。已提交的邮件可在原目录续传。")
        except Exception:
            message = "批次无法运行，请核对状态文件、邮箱名单和保存目录。"
        authorized = self.operator is not None
        self.operator = None
        self.emit("end", message=message, warning=warning, authorized=authorized,
                  login_required=login_required, recovery_issue=issue)


def main():
    gyb.configure_utf8_stdio()
    # Read commands while the coordinator handles network I/O. EOF (GUI crash)
    # also stops all workers. Protocol output has no OAuth or CLI diagnostics.
    gyb.options = gyb.SetupOptionParser([])
    output = sys.stdout.buffer

    def emit(event, **values):
        data = json.dumps(dict(event=event, **values), ensure_ascii=False)
        output.write(data.encode("utf-8") + b"\n")
        output.flush()

    session = Session(emit)
    thread = None
    try:
        for line in sys.stdin.buffer:
            command = json.loads(line)
            action = command["action"]
            if action == "quit":
                break
            if action in ("paused", "cancelled"):
                session.interrupt(action)
                continue
            if thread:
                thread.join()
            session.stop = threading.Event()
            thread = threading.Thread(target=session.execute, args=(command,), daemon=True)
            thread.start()
    finally:
        session.interrupt("paused")
        if thread:
            thread.join(timeout=3)
        session.pool.shutdown(wait=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
