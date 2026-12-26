"""Isolated GYB backup process. Only a short-lived Gmail grant crosses the pipe."""

from __future__ import annotations

import contextlib
import errno
import multiprocessing
import os
import sqlite3
import threading
from concurrent.futures import Future

import google_auth_httplib2
from google.auth.credentials import Credentials

import gyb

AUTH_REQUIRED = 22
DISK_FULL = 23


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
    if code == 401:
        return AUTH_REQUIRED, "登录已失效，请重新登录"
    messages = {
        4: "网络连接或数据库版本异常",
        5: "请检查备份目录的所属邮箱",
        20: "部分邮件未能导出",
        21: "每日配额已用完",
        403: "Gmail 拒绝访问，请检查只读委派范围和邮箱状态",
    }
    return code or 1, messages.get(code, "核心未能完成导出，请检查邮箱和目录")


def _watch_parent():
    # Also release the SQLite/OS locks if the coordinator is killed mid-request.
    multiprocessing.parent_process().join()
    os._exit(1)


def run_mailbox(pipe, args):
    threading.Thread(target=_watch_parent, daemon=True).start()

    def progress(total, exported, size, complete):
        pipe.send(("progress", total, exported, size, complete))

    # The normal CLI is verbose. Only explicit typed events leave this process.
    with pipe, open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink), \
            contextlib.redirect_stderr(sink):
        try:
            gyb.options = gyb.SetupOptionParser(args)
            service = api_service(MailboxCredentials(pipe))
            gyb.main(args, backup_service=service, backup_progress=progress)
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
        self.pool = pool
        self.grant = grant
        self.pending: Future | None = None
        self.complete = False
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
