"""Batch scheduler and recovery state. Only the coordinator modifies jobs."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path

from gyb_directory import excel_text, valid_email


STATE_FILENAME = ".gyb-batch-state.json"
RETRY_DELAYS = (60, 300, 900)
AVERAGE_BYTES = 200 * 1024
RESERVE_BYTES = 256 * 1024 ** 2
STATUS_LABELS = {
    "queued": "排队中", "running": "导出中", "retrying": "等待重试",
    "completed": "已完成", "failed": "失败",
}
PAUSED = {"paused", "cancelled", "daily_limit", "auth_required"}
_WINDOWS_DEVICE = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])\.")


def _valid_time(value) -> bool:
    # Keep persisted deadlines representable by time.localtime on Windows.
    return type(value) in (int, float) and 0 <= value < 32503680000  # year 3000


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
    started_at: float = 0
    ended_at: float = 0
    retry_at: float = 0
    elapsed: float = 0
    attempt_at: float = 0
    exit_code: int | None = None
    complete: bool = False
    selected: bool = True

    def reconciled(self) -> bool:
        return (self.exit_code == 0 and self.complete and self.total is not None
                and self.exported == self.total)

    def has_backup(self, root: Path) -> bool:
        """Never skip a job whose completion evidence or local DB was lost."""
        db = mailbox_folder(root, self.email) / "msg-db.sqlite"
        if not self.reconciled() or not db.is_file() or db.is_symlink():
            return False
        try:
            with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True,
                                         timeout=0)) as conn:
                owner = conn.execute(
                    "SELECT value FROM settings WHERE name='email_address'").fetchone()
                # Incremental backups can contain older, now deleted messages.
                rows = conn.execute(
                    "SELECT count(*) FROM uids JOIN messages USING(message_num)").fetchone()
                if not (bool(owner) and str(owner[0]).lower() == self.email
                        and rows[0] >= self.exported):
                    return False
            # DB alone is not proof: EML files deleted behind our back
            # must send the mailbox back through export verification.
            found = 0
            for _ in db.parent.rglob("*.eml"):
                found += 1
                if found >= self.exported:
                    break
            return found >= self.exported
        except sqlite3.Error:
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
                or not isinstance(job.reason, str) or not isinstance(job.precheck_error, str)
                or (job.exit_code is not None and type(job.exit_code) is not int)
                or (job.total is not None and (type(job.total) is not int or job.total < 0))
                or any(type(n) is not int or n < 0 for n in (job.exported, job.size, job.retries))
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

    def save(self) -> Path:
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / STATE_FILENAME
        tmp = tempfile.NamedTemporaryFile(dir=self.root, prefix=STATE_FILENAME,
                                          mode="w", encoding="utf-8", delete=False)
        try:
            with tmp:
                json.dump(self.to_dict(), tmp, ensure_ascii=False, allow_nan=False)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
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
                    or status not in PAUSED | {"running", "completed", "failed"}
                    or type(data["precheck"]) is not bool or type(data["parallel"]) is not int
                    or not _valid_time(data["saved_at"])):
                raise ValueError
            batch = cls(root, list(jobs), data["parallel"], data["precheck"])
            if list(batch.jobs) != list(jobs):
                raise ValueError
            for email, item in jobs.items():
                job = Job.restore(email, item)
                if job.status == "running":
                    # Do not count downtime as export time after a crash.
                    job.end_attempt(data["saved_at"])
                    job.status = "queued"
                if job.status == "completed" and not job.has_backup(batch.root):
                    job.status, job.complete = "queued", False
                    job.reason = "完成记录与本地备份未能对账，需重新核验。"
                    job.exported = job.size = 0
                    job.retries = 0
                batch.jobs[email] = job
        except (KeyError, TypeError, OverflowError, ValueError) as exc:
            raise ValueError("批次状态文件损坏或版本不兼容，请检查文件或选择其他目录。") from exc
        batch.status = status if status in PAUSED else batch._idle_status()
        return batch

    def _idle_status(self) -> str:
        states = {job.status for job in self.jobs.values()}
        if states == {"completed"}:
            return "completed"
        return "failed" if states <= {"completed", "failed"} else "paused"

    @property
    def finished(self) -> bool:
        return all(not job.selected or job.status in ("completed", "failed")
                   for job in self.jobs.values())

    def resume(self, failed_only: bool = False) -> None:
        """Keep the current retry subset across pauses, including login renewal."""
        if self.status == "running":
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
        ready = [j for j in self.jobs.values() if j.selected and j.status in ("queued", "retrying")
                 and j.retry_at <= now]
        ready.sort(key=lambda j: j.total if j.total is not None else -1, reverse=True)
        jobs = ready[:capacity]
        for job in jobs:
            job.status = "running"
            job.started_at = job.started_at or now
            job.attempt_at, job.ended_at, job.retry_at = now, 0, 0
            job.exit_code, job.complete = None, False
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
        self.root.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(self.root).free
        pending = [j for j in self.jobs.values()
                   if j.selected and j.status not in ("completed", "failed")]
        known = sum(max(0, j.total - j.exported) for j in pending if j.total is not None)
        unknown = sum(j.total is None for j in pending)
        estimate = known * AVERAGE_BYTES
        available = free - RESERVE_BYTES
        info = (f"可用 {free / 1024**3:.2f} GiB，预留 256 MiB。"
                f"已知剩余 {known:,} 封，按每封 200 KiB 估算需 {estimate / 1024**3:.2f} GiB。")
        if unknown:
            info += f"另有 {unknown} 个邮箱封数未知，未计入估算。"
        if available <= 0 or available < estimate:
            return False, "磁盘空间明显不足，请清理空间后继续。" + info
        if unknown or available < estimate * 1.2:
            info = "请注意磁盘余量，含大附件的邮件可能超出估算。" + info
        return True, info

    def report(self, path: Path, failed_only: bool = False) -> None:
        with Path(path).open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(("邮箱", "邮件封数", "已导出", "大小（字节）", "耗时（秒）",
                             "状态", "重试轮次", "失败原因", "预检失败原因"))
            for job in self.jobs.values():
                if failed_only and job.status != "failed":
                    continue
                elapsed = job.elapsed
                if job.status == "running":
                    elapsed += max(0, time.time() - job.attempt_at)
                writer.writerow(map(excel_text, (
                    job.email, job.total, job.exported, job.size, round(elapsed, 2),
                    STATUS_LABELS[job.status], job.retries, job.reason, job.precheck_error,
                )))
