"""Isolated GYB backup process. Only a short-lived Gmail grant crosses the pipe."""

from __future__ import annotations

import contextlib
import re
import errno
import multiprocessing
import os
import sqlite3
import threading
from concurrent.futures import Future

import google_auth_httplib2
from google.auth.credentials import Credentials

import gyb
from gyb_batch import SYNC_LABELS, valid_quota_window

AUTH_REQUIRED = 22
DISK_FULL = 25  # 23 is the core's login-required exit.


class MailboxCredentials(Credentials):
    """Ask the parent for a new grant for this mailbox, including on HTTP 401."""

    def __init__(self, pipe):
        super().__init__()
        self.pipe = pipe

    def refresh(self, request):
        self.pipe.send(("grant",))
        self.token, self.expiry = self.pipe.recv()


def api_service(credentials, directory=False):
    # No discovery request or shared httplib2 transport between mailboxes.
    http = google_auth_httplib2.AuthorizedHttp(credentials, gyb._createHttpObj(timeout=90))
    return gyb.build("admin" if directory else "gmail",
                     "directory_v1" if directory else "v1", http=http,
                     cache_discovery=False, static_discovery=True)


def failure(code):
    """Only allow known diagnostics out of the subprocess, never exception text."""
    if isinstance(code, str):
        if "already in use" in code:
            return 1, "邮箱或目录正由另一项导出使用"
        if "401" in code:
            code = 401
        elif "403" in code:
            code = 403
        else:
            code = 1
    if code in (23, 401):
        return AUTH_REQUIRED, "登录已失效，请重新登录"
    messages = {
        4: "网络连接或数据库版本异常",
        5: "请检查备份目录的所属邮箱",
        20: "部分邮件未能导出",
        21: "每日配额已用完",
        403: gyb.GMAIL_FORBIDDEN,
    }
    return code or 1, messages.get(code, "核心未能完成导出，请检查邮箱和目录")


def _watch_parent():
    # Also release the SQLite/OS locks if the coordinator is killed mid-request.
    multiprocessing.parent_process().join()
    os._exit(1)


def run_mailbox(pipe, args):
    threading.Thread(target=_watch_parent, daemon=True).start()

    def progress(total, exported, size, complete):
        if (all(type(n) is int and n >= 0 for n in (total, exported, size))
                and type(complete) is bool):
            pipe.send(("progress", total, exported, size, complete))

    def status(payload):
        if not isinstance(payload, dict):
            return
        kind = payload.get("type")
        if kind == "sync":
            mode, added, failed = payload.get("mode"), payload.get("added"), payload.get("failed")
            if (type(mode) is str and mode in SYNC_LABELS
                    and type(added) is int and added >= 0
                    and type(failed) is int and failed >= 0):
                pipe.send(("sync", mode, added, failed))
        elif kind == "quota":
            target, adaptive = payload.get("target_percent"), payload.get("adaptive")
            if type(target) is int and 1 <= target <= 100 and type(adaptive) is bool:
                limit, remaining = payload.get("limit"), payload.get("remaining_units")
                if valid_quota_window(limit, remaining):
                    pipe.send(("quota", target, adaptive, limit, remaining))
                else:
                    pipe.send(("quota", target, adaptive))
        elif kind == "message_failure":
            uid, code = payload.get("uid"), payload.get("code")
            http_status, attempt = payload.get("http_status"), payload.get("attempt")
            reason = payload.get("reason", "")
            if (isinstance(uid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,16}", uid)
                    and code in gyb.MESSAGE_FAILURE_LABELS
                    and (http_status is None or type(http_status) is int)
                    and type(attempt) is int and attempt >= 1
                    and isinstance(reason, str)
                    and re.fullmatch(r"[A-Za-z0-9_.-]{0,64}", reason)):
                pipe.send(("message_failure", uid, code, http_status, reason, attempt))
        elif kind == "organize":
            ok, copied, missing = (payload.get(key) for key in ("ok", "copied", "missing"))
            if type(ok) is bool and all(type(n) is int and n >= 0 for n in (copied, missing)):
                pipe.send(("organize", ok, copied, missing))

    # The normal CLI is verbose. Only explicit typed events leave this process.
    with pipe, open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink), \
            contextlib.redirect_stderr(sink):
        try:
            gyb.options = gyb.SetupOptionParser(args)
            service = api_service(MailboxCredentials(pipe))
            gyb.main(args, backup_service=service, backup_progress=progress, backup_status=status)
            code, reason = 0, ""
        except SystemExit as exc:
            code, reason = failure(exc.code)
        except (OSError, sqlite3.Error) as exc:
            if (getattr(exc, "errno", None) == errno.ENOSPC or
                    getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL):
                code, reason = DISK_FULL, "磁盘空间已用完"
            else:
                code, reason = 1, "读写失败，请检查保存目录、权限和数据库"
        except Exception:
            code, reason = 1, "邮件请求或数据处理失败"
        pipe.send(("result", code, reason))
    if code:
        raise SystemExit(1)


class MailboxWorker:
    """Parent endpoint. The worker cannot choose a subject, principal or scope."""

    def __init__(self, job, args, pool, grant):
        self.job = job
        # Each worker reports cumulative additions for one attempt. Keep
        # additions already committed by earlier attempts of the same batch.
        self.added_before = job.added
        self.pool = pool
        self.grant = grant
        self.pending: Future | None = None
        self.complete = False
        self.view_warning = ""
        self.notices = []
        self.result = None
        self.closed = False
        # Never fork a process that holds the operator's refresh token.
        ctx = multiprocessing.get_context("spawn")
        self.pipe, child = ctx.Pipe()
        self.process = ctx.Process(target=run_mailbox, args=(child, args))
        try:
            self.process.start()
        except BaseException:
            self.pipe.close()
            raise
        finally:
            child.close()

    def poll(self):
        """Return (code, completed event, safe message) after the actual OS exit."""
        if self.pending is not None and self.pending.done():
            token, expiry = self.pending.result()
            self.pending = None
            self.pipe.send((token, expiry))
        exited = self.process.exitcode
        try:
            while not self.closed and self.pipe.poll():
                event, *values = self.pipe.recv()
                if event == "grant":
                    self.pending = self.pool.submit(self.grant, self.job.email)
                elif event == "progress":
                    self.job.total, self.job.exported, self.job.size, self.complete = values
                    # The earlier sync event only announces a plan. This is
                    # the first reconciled count, even when it is zero.
                    self.job.backup_count = None
                elif event == "sync":
                    self.job.sync_mode, added, self.job.failed = values
                    self.job.added = self.added_before + added
                elif event == "quota":
                    self.job.target_percent, self.job.adaptive, *window = values
                    self.job.limit, self.job.remaining_units = window or (None, None)
                elif event == "organize":
                    ok, copied, missing = values
                    if not ok:
                        self.view_warning = "整理视图更新失败，原始备份不受影响。请手动整理查看详情。"
                    else:
                        self.view_warning = (f"整理视图有 {copied} 个文件无法硬链接，已复制，占用额外空间。"
                                             if copied else "")
                        if missing:
                            self.view_warning += f"整理视图跳过 {missing} 封缺失的原始邮件。"
                elif event == "message_failure":
                    uid, code, http_status, reason, attempt = values
                    label = gyb.MESSAGE_FAILURE_LABELS[code]
                    extra = f"，HTTP {http_status}" if http_status else ""
                    if reason:
                        extra += f"，{reason}"
                    detail = f"邮件 {uid}… {label}{extra}（第 {attempt} 次尝试）"
                    self.job.failure_detail = detail
                    self.notices.append(detail + "，继续处理其余邮件。")
                elif event == "result":
                    self.result = values
        except (OSError, EOFError):
            self.closed = True
        if exited is None:
            return None
        if self.result is None or (exited and not self.result[0]):
            return 1, False, "导出进程异常退出"
        code, reason = self.result
        return code, self.complete and exited == 0, reason

    def close(self):
        if self.pending is not None:
            self.pending.cancel()
        if self.process.is_alive():
            self.process.terminate()
        self.process.join(2)
        if self.process.is_alive():
            self.process.kill()
            self.process.join()
        self.process.close()
        self.pipe.close()
