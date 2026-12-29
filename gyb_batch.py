"""Batch scheduler and recovery state shared by the coordinator and idle roster editor."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import time
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from gyb_directory import excel_text, valid_email
from gyb_lock import export_lock


STATE_FILENAME = ".gyb-batch-state.json"
RETRY_DELAYS = (60, 300, 900)
AVERAGE_BYTES = 200 * 1024
RESERVE_BYTES = 256 * 1024 ** 2
STATUS_LABELS = {
    "queued": "排队中", "running": "导出中", "retrying": "等待重试",
    "completed": "已完成", "failed": "失败", "pending": "待增量",
}
SYNC_LABELS = {"full": "全量", "incremental": "增量"}
PAUSED = {"paused", "cancelled", "daily_limit", "auth_required"}
RECOVERY_HINTS = {
    "missing_folder": (
        "保存目录不存在",
        "保存目录不存在，点击「开始导出」将新建目录。若之前导出过，原路径下已找不到邮件，"
        "目录可能已删除、移动或磁盘未连接。请重新选择原目录，或核对名单后在此重新导出。"),
    "missing_state": (
        "无批次记录",
        "目录存在，但没有批次状态文件，无法恢复原进度。已导出的邮件可能仍在。"
        "请重新选择原目录，或在此目录核对名单后点击「开始导出」，程序会核验并复用已有备份。"),
    "unreadable": (
        "无法核验批次",
        "无法读取批次状态，现有文件未改动。请检查目录、文件和访问权限，或选择其他目录。"),
}
RECHECK_REASON = "备份数据库或原始邮件缺失，或与完成记录不符，需重新核验。"
RECHECK_HINT = (
    "部分已完成邮箱的备份数据库或原始邮件缺失，或与记录不符，已重新排队。"
    "现有文件保留。请确认保存目录，继续后将核验已有备份，重新导出 Gmail 中仍可获取的缺失邮件。")
_WINDOWS_DEVICE = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])\.")


def batch_lock(root: Path):
    """Serialize roster edits with the coordinator, including other windows."""
    return export_lock("batch:" + os.path.normcase(str(root.resolve())))


def recovery_issue(root: Path) -> str:
    """Classify missing paths before any operation that could create them."""
    try:
        state = root / STATE_FILENAME
        return "" if stat.S_ISREG(state.lstat().st_mode) else "unreadable"
    except FileNotFoundError:
        try:
            return "missing_state" if stat.S_ISDIR(root.stat().st_mode) else "unreadable"
        except FileNotFoundError:
            return "missing_folder"
        except OSError:
            return "unreadable"
    except OSError:
        return "unreadable"


def _valid_time(value) -> bool:
    # Keep persisted deadlines representable by time.localtime on Windows.
    return type(value) in (int, float) and 0 <= value < 32503680000  # year 3000


def valid_quota_window(limit, remaining) -> bool:
    return (type(limit) is int and limit > 0 and type(remaining) is int
            and 0 <= remaining <= limit)


def mailbox_folder(root: Path, email: str) -> Path:
    """Use a readable, portable child name even for Windows device names."""
    if not valid_email(email):
        raise ValueError("邮箱地址无效。")
    name = email.lower()
    if _WINDOWS_DEVICE.match(name):
        name = "~" + name
    if len(name) > 100:
        name = name[:80] + "~" + hashlib.sha256(name.encode()).hexdigest()[:16]
    folder = Path(root) / name
    if folder.is_symlink() or folder.resolve().parent != Path(root).resolve():
        raise ValueError("邮箱目录不能是链接或指向保存目录之外。")
    return folder


@contextmanager
def _backup_index(root: Path, email: str):
    """Open only this mailbox's index. Never create a DB or wait for a writer."""
    folder = mailbox_folder(root, email)
    db = folder / "msg-db.sqlite"
    if not stat.S_ISREG(db.lstat().st_mode):
        raise ValueError("备份数据库不是普通文件。")
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=0)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        owners = conn.execute(
            "SELECT value FROM settings WHERE name='email_address' LIMIT 2").fetchall()
        if len(owners) != 1 or str(owners[0][0]).lower() != email.lower():
            raise ValueError("无法确认备份数据库归属此邮箱。")
        yield conn, folder.resolve()


def backup_count(root: Path, email: str) -> int | None:
    """Count archived mappings, including mail since deleted from Gmail.

    This preview is neither live Gmail membership nor proof of intact files.
    Only the worker's reconciliation can advance the job's exported count.
    """
    try:
        with _backup_index(root, email) as (conn, _):
            return conn.execute(
                "SELECT count(*) FROM uids JOIN messages USING(message_num)").fetchone()[0]
    except (sqlite3.Error, OSError, ValueError, RuntimeError):
        return None


def backup_hint(count: int | None, mode: str = "") -> str:
    if not count:
        return ""
    plan = {"full": "正在全量核对清单", "incremental": "正在增量核验"}.get(mode, "优先增量核验")
    return f"已有备份 {count:,} 封（本地记录），{plan}，只补导新增或缺损邮件。"


def _has_originals(conn, folder: Path, expected: int) -> bool:
    """Check the files recorded by this backup, excluding derived view copies."""
    active = {col[1] for col in conn.execute("PRAGMA table_info(sync_active)")}
    if active:
        # LEFT JOIN exposes broken mappings, including an active UID with no EML.
        size = "a.size" if "size" in active else "NULL"
        rows = conn.execute(f"""
            SELECT m.message_filename, {size} FROM sync_active a
            LEFT JOIN uids u USING(uid) LEFT JOIN messages m USING(message_num)""")
    elif any(col[1] == "message_filename" for col in conn.execute("PRAGMA table_info(messages)")):
        rows = conn.execute(
            "SELECT message_filename, NULL FROM uids JOIN messages USING(message_num)")
    else:
        # Legacy flat backups without a filename column.
        rows = conn.execute(
            "SELECT message_num || '.eml', NULL FROM uids JOIN messages USING(message_num)")

    checked_dirs = {folder}
    found = 0
    for filename, size in rows:
        if not isinstance(filename, str):
            return False
        relative = Path(filename.replace("\\", "/"))
        if (relative.anchor or ".." in relative.parts or "整理视图" in relative.parts
                or relative.suffix.lower() != ".eml"):
            return False
        path = folder / relative
        if path.parent not in checked_dirs:
            if path.parent.resolve() != path.parent:
                return False
            checked_dirs.add(path.parent)
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or not info.st_size
                or (size is not None and info.st_size != size)):
            return False
        found += 1
    # Pre-history indexes may also contain mail since deleted from Gmail.
    return found == expected if active else found >= expected


@contextmanager
def _report_stream(path: Path):
    """Publish a complete CSV without writing through existing links."""
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8-sig",
                                      newline="", delete=False)
    try:
        with tmp:
            yield tmp
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


@dataclass
class Job:
    email: str
    status: str = "queued"
    total: int | None = None
    exported: int = 0
    size: int = 0
    retries: int = 0
    reason: str = ""
    precheck_error: str = ""
    failure_detail: str = ""
    started_at: float = 0
    ended_at: float = 0
    retry_at: float = 0
    elapsed: float = 0
    attempt_at: float = 0
    exit_code: int | None = None
    complete: bool = False
    selected: bool = True
    sync_mode: str = ""
    added: int = 0
    failed: int = 0
    target_percent: int = 0
    adaptive: bool = False
    backup_count: int | None = None
    pending_diff: int = 0
    limit: int | None = None
    remaining_units: int | None = None

    def reconciled(self) -> bool:
        return (self.exit_code == 0 and self.complete and not self.failed and self.total is not None
                and self.exported == self.total)

    def has_backup(self, root: Path) -> bool:
        """Never skip a job whose completion evidence or local DB was lost."""
        if not self.reconciled():
            return False
        try:
            with _backup_index(root, self.email) as (conn, folder):
                return _has_originals(conn, folder, self.exported)
        except (sqlite3.Error, OSError, ValueError, RuntimeError):
            return False

    def end_attempt(self, now: float) -> None:
        self.elapsed += max(0, now - self.attempt_at)
        self.ended_at = now
        self.attempt_at = 0

    @classmethod
    def restore(cls, email: str, data: dict) -> Job:
        job = cls(**data)
        if (job.email != email or job.status not in STATUS_LABELS
                or type(job.complete) is not bool or type(job.selected) is not bool
                or (job.sync_mode != "" and job.sync_mode not in SYNC_LABELS)
                or type(job.adaptive) is not bool or type(job.target_percent) is not int
                or not 0 <= job.target_percent <= 100
                or ((job.limit is not None or job.remaining_units is not None)
                    and not valid_quota_window(job.limit, job.remaining_units))
                or not isinstance(job.reason, str) or not isinstance(job.precheck_error, str)
                or not isinstance(job.failure_detail, str)
                or (job.exit_code is not None and type(job.exit_code) is not int)
                or (job.total is not None and (type(job.total) is not int or job.total < 0))
                or (job.backup_count is not None and
                    (type(job.backup_count) is not int or job.backup_count < 0))
                or any(type(n) is not int or n < 0 for n in (
                    job.exported, job.size, job.retries, job.added, job.failed, job.pending_diff))
                or job.retries > len(RETRY_DELAYS)
                or not all(map(_valid_time, (job.started_at, job.ended_at, job.attempt_at,
                                             job.elapsed, job.retry_at)))):
            raise ValueError("邮箱状态记录无效。")
        return job


class Batch:
    def __init__(self, root: Path, emails: list[str], parallel: int = 8, precheck: bool = True):
        self.root = Path(root)
        self.parallel = max(1, min(20, int(parallel)))
        self.precheck = precheck
        self.status = "paused"
        self._saved = False
        self.jobs: dict[str, Job] = {}
        for address in emails:
            email = address.strip().lower()
            if not valid_email(email):
                raise ValueError("批次含无效邮箱地址。")
            self.jobs.setdefault(email, Job(email))
        if not self.jobs:
            raise ValueError("邮箱名单为空。")

    def to_dict(self) -> dict:
        return {"version": 1, "parallel": self.parallel, "precheck": self.precheck,
                "status": self.status, "saved_at": time.time(),
                "jobs": {email: asdict(job) for email, job in self.jobs.items()}}

    def _prepare_root(self) -> None:
        """Only a new export may create the destination or its first checkpoint."""
        if not self._saved:
            self.root.mkdir(parents=True, exist_ok=True)
        elif recovery_issue(self.root):
            raise OSError("原批次状态已无法访问。")

    def save(self) -> Path:
        self._prepare_root()
        path = self.root / STATE_FILENAME
        tmp = tempfile.NamedTemporaryFile(dir=self.root, prefix=STATE_FILENAME,
                                          mode="w", encoding="utf-8", delete=False)
        try:
            with tmp:
                json.dump(self.to_dict(), tmp, ensure_ascii=False, allow_nan=False)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
            self._saved = True
        finally:
            Path(tmp.name).unlink(missing_ok=True)
        return path

    @classmethod
    def load(cls, root: Path) -> Batch | None:
        try:
            text = (Path(root) / STATE_FILENAME).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        try:
            data = json.loads(text)
            jobs = data["jobs"]
            status = data["status"]
            if (data["version"] != 1 or not isinstance(jobs, dict)
                    or status not in PAUSED | {"running", "completed", "failed", "pending"}
                    or type(data["precheck"]) is not bool or type(data["parallel"]) is not int
                    or not _valid_time(data["saved_at"])):
                raise ValueError
            batch = cls(root, list(jobs), data["parallel"], data["precheck"])
            batch._saved = True
            if list(batch.jobs) != list(jobs):
                raise ValueError
            for email, item in jobs.items():
                job = Job.restore(email, item)
                if job.status == "running":
                    # Do not count downtime as export time after a crash.
                    job.end_attempt(data["saved_at"])
                    job.status = "queued"
                if job.status in ("completed", "pending") and not job.has_backup(batch.root):
                    job.status, job.complete = "queued", False
                    job.reason = RECHECK_REASON
                    job.backup_count = None
                    job.exported = job.size = 0
                    job.sync_mode, job.added, job.failed = "", 0, 0
                    job.retries = 0
                    job.pending_diff = 0
                elif job.backup_count is not None:
                    # A paused preview may now point at a missing or different index.
                    job.backup_count = backup_count(batch.root, email)
                batch.jobs[email] = job
        except (KeyError, TypeError, OverflowError, ValueError, RecursionError) as exc:
            raise ValueError("批次状态文件损坏或版本不兼容，请检查文件或选择其他目录。") from exc
        batch.status = status if status in PAUSED else batch._idle_status()
        return batch

    @classmethod
    def remove_saved(cls, root: Path, email: str, expected: tuple[str, ...]) -> Batch | None:
        """Edit the latest checkpoint under the same process lock as run_batch."""
        root = root.resolve()
        with batch_lock(root):
            if recovery_issue(root):
                raise ValueError("无法核验原批次。")
            batch = cls.load(root)
            if not batch or tuple(batch.jobs) != expected or email not in batch.jobs:
                raise ValueError("原名单已变更，请重新核验。")
            if len(batch.jobs) == 1:
                # An empty batch is not resumable. Unlink just the state atomically.
                (root / STATE_FILENAME).unlink()
                return None
            del batch.jobs[email]
            status = batch._idle_status()
            if status != "paused":
                batch.status = status
            elif batch.finished:
                # The last selected retry was removed. Reopen the deferred queue.
                for job in batch.jobs.values():
                    job.selected = True
            batch.save()
            return batch

    @classmethod
    def mark_pending_incremental(cls, root: Path, differences: dict) -> Batch | None:
        """Flip completed jobs with a positive Gmail difference to 待增量.

        Reconciliation evidence (exported/total/complete) is preserved; only
        the job status changes so the next resume runs an incremental pass
        for those mailboxes. A non-positive difference restores 已完成.
        """
        root = root.resolve()
        with batch_lock(root):
            if recovery_issue(root):
                return None
            batch = cls.load(root)
            if batch is None:
                return None
            changed = False
            for email, diff in differences.items():
                job = batch.jobs.get(str(email).strip().lower())
                if job is None or type(diff) is not int:
                    continue
                if diff > 0 and job.status in ("completed", "pending"):
                    reason = f"Gmail 比本地多 {diff:,} 封，待增量导出。"
                    if (job.status, job.pending_diff, job.reason, job.selected) != \
                            ("pending", diff, reason, True):
                        job.status, job.pending_diff, job.reason = "pending", diff, reason
                        job.selected = True
                        changed = True
                elif diff <= 0 and job.status == "pending":
                    job.status, job.pending_diff, job.reason = "completed", 0, ""
                    changed = True
            if changed:
                if batch.status not in PAUSED:
                    batch.status = batch._idle_status()
                batch.save()
            return batch

    def _idle_status(self) -> str:
        states = {job.status for job in self.jobs.values()}
        if states == {"completed"}:
            return "completed"
        if "pending" in states and states <= {"completed", "failed", "pending"}:
            return "pending"
        return "failed" if states <= {"completed", "failed"} else "paused"

    @property
    def finished(self) -> bool:
        return all(not job.selected or job.status in ("completed", "failed")
                   for job in self.jobs.values())

    def resume(self, failed_only: bool = False) -> None:
        """Keep the current retry subset across pauses, including login renewal.

        A batch whose jobs are all terminal (completed/failed) reruns as an
        incremental pass over the full roster: workers reconcile against the
        existing backup and only fetch new or missing mail.
        """
        if self.status == "running":
            return
        if (not failed_only and self.jobs and all(
                job.status in ("completed", "failed") for job in self.jobs.values())):
            for job in self.jobs.values():
                job.status, job.selected = "queued", True
                job.retries = job.retry_at = 0
                job.reason = job.failure_detail = job.precheck_error = ""
                job.total = None
                job.added = job.failed = 0
                job.sync_mode = ""
                job.complete, job.exit_code = False, None
                job.started_at = job.ended_at = job.attempt_at = job.elapsed = 0
            self.status = "running"
            return
        if not failed_only and any(j.status == "pending" for j in self.jobs.values()):
            for job in self.jobs.values():
                job.selected = job.status in ("pending", "queued", "retrying")
            self.status = "running"
            return
        if failed_only or self.finished:
            # Restore the full queue when a retry-only pass has ended. If
            # only terminal failures remain, start a fresh retry budget.
            retry = failed_only or self._idle_status() == "failed"
            for job in self.jobs.values():
                job.selected = not failed_only or job.status == "failed"
                if retry and job.status == "failed":
                    job.status, job.retries, job.retry_at = "queued", 0, 0
        self.status = self._idle_status() if self.finished else "running"

    def take(self, now: float) -> list[Job]:
        if self.status != "running":
            return []
        capacity = self.parallel - sum(j.status == "running" for j in self.jobs.values())
        if capacity <= 0:
            return []
        ready = [j for j in self.jobs.values() if j.selected and j.status in ("queued", "retrying", "pending")
                 and j.retry_at <= now]
        ready.sort(key=lambda j: j.total if j.total is not None else -1, reverse=True)
        jobs = ready[:capacity]
        for job in jobs:
            job.status = "running"
            job.started_at = job.started_at or now
            job.attempt_at, job.ended_at, job.retry_at = now, 0, 0
            job.exit_code, job.complete = None, False
            # A retry has a new limiter. Wait for its first real snapshot.
            job.target_percent, job.adaptive = 0, False
            job.limit = job.remaining_units = None
            job.failure_detail = ""
            job.pending_diff = 0
            job.reason = ""
        return jobs

    def pause(self, status: str, now: float | None = None) -> None:
        if status not in PAUSED:
            raise ValueError("未知的暂停状态。")
        now = time.time() if now is None else now
        self.status = status
        for job in self.jobs.values():
            if job.status == "running":
                job.end_attempt(now)
                job.status = "queued"

    def finish(self, email: str, exit_code: int, complete: bool, reason: str, now: float) -> None:
        job = self.jobs[email]
        if job.status != "running":
            return  # Ignore late worker results after a batch-wide stop.
        job.exit_code, job.complete = exit_code, complete
        if exit_code == 21:
            job.reason = "每日配额已耗尽，请在配额重置后继续。"
            self.pause("daily_limit", now)
            return
        job.end_attempt(now)
        if job.reconciled():
            job.status, job.reason = "completed", ""
        else:
            job.reason = reason or "导出未正常完成或封数对账不符。"
            if job.retries < len(RETRY_DELAYS):
                job.status = "retrying"
                job.retry_at = now + RETRY_DELAYS[job.retries]
                job.retries += 1
            else:
                job.status = "failed"
        if self.finished:
            self.status = self._idle_status()

    def disk_check(self) -> tuple[bool, str]:
        self._prepare_root()
        free = shutil.disk_usage(self.root).free
        pending = [j for j in self.jobs.values()
                   if j.selected and j.status not in ("completed", "failed")]
        remaining = unknown = unverified = 0
        for job in pending:
            if job.total is None:
                unknown += 1
                continue
            # The archive count is an upper bound on re-usable messages.
            # Prefer actual reconciled progress as soon as it is available.
            reusable = job.exported
            if not reusable and job.backup_count:
                reusable = job.backup_count
                unverified += 1
            remaining += max(0, job.total - reusable, job.pending_diff)
        estimate = remaining * AVERAGE_BYTES
        available = free - RESERVE_BYTES
        info = (f"可用 {free / 1024**3:.2f} GiB，预留 256 MiB。"
                f"预计剩余 {remaining:,} 封，按每封 200 KiB 估算需 {estimate / 1024**3:.2f} GiB。")
        if unverified:
            info += (f"其中 {unverified} 个邮箱已有备份待核验，暂按本地记录估算。"
                     "若邮件已从邮箱移除或文件缺损，所需空间可能更多。")
        if unknown:
            info += f"另有 {unknown} 个邮箱封数未知，未计入估算。"
        if available <= 0 or available < estimate:
            return False, "磁盘空间明显不足，请清理空间后继续。" + info
        if unknown or unverified or available < estimate * 1.2:
            info = "请注意磁盘余量，含大附件的邮件可能超出估算。" + info
        return True, info

    def report(self, path: Path, failed_only: bool = False) -> None:
        with _report_stream(Path(path)) as stream:
            writer = csv.writer(stream)
            # Older batches have no per-message sync counters.
            with_sync = any(job.sync_mode for job in self.jobs.values())
            header = ["邮箱", "邮件封数", "已导出", "大小（字节）", "耗时（秒）",
                      "状态", "重试轮次", "失败原因", "预检失败原因", "单封失败详情"]
            if with_sync:
                header += ["同步方式", "本批新增（封）", "失败封数"]
            writer.writerow(header)
            for job in self.jobs.values():
                if failed_only and job.status != "failed":
                    continue
                elapsed = job.elapsed
                if job.status == "running":
                    elapsed += max(0, time.time() - job.attempt_at)
                row = [job.email, job.total, job.exported, job.size, round(elapsed, 2),
                       STATUS_LABELS[job.status], job.retries, job.reason, job.precheck_error,
                       job.failure_detail]
                if with_sync:
                    row += ([SYNC_LABELS[job.sync_mode], job.added, job.failed]
                            if job.sync_mode else ["", "", ""])
                writer.writerow(map(excel_text, row))
