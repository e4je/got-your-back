"""Scan and delete locally exported mailbox folders (read-only statistics)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from gyb_directory import valid_email

ORGANIZED_DIR = "整理视图"


def gmail_difference(gmail_total: int | None, exported: int | None) -> int | None:
    """Gmail current total minus local records; either unknown stays unknown."""
    if gmail_total is None or exported is None:
        return None
    return gmail_total - exported


@dataclass
class AccountRecord:
    email: str
    folder: Path
    root: Path
    source: str  # 批量导出 | 单邮箱导出
    count: int | None
    size: int
    modified: float
    organized: bool
    status: str  # 正常 | 无数据库 | 数据库损坏 | 链接目录
    deletable: bool = True


def _folder_stats(folder: Path) -> tuple[int, float]:
    """Total bytes (hard links counted once) and newest mtime, no link following."""
    size, newest, seen = 0, 0.0, set()
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        dirnames[:] = [d for d in dirnames
                       if not Path(dirpath, d).is_symlink()]
        for name in filenames:
            try:
                info = Path(dirpath, name).lstat()
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            newest = max(newest, info.st_mtime)
            key = (info.st_dev, info.st_ino)
            if key not in seen:
                seen.add(key)
                size += info.st_size
    if not newest:
        try:
            newest = folder.stat().st_mtime
        except OSError:
            newest = 0.0
    return size, newest


def _db_stats(folder: Path) -> tuple[str, int | None, str]:
    """(owner email, exported count, status); never creates a database."""
    db = folder / "msg-db.sqlite"
    try:
        if not stat.S_ISREG(db.lstat().st_mode):
            return "", None, "无数据库"
    except OSError:
        return "", None, "无数据库"
    try:
        with closing(sqlite3.connect(
                db.resolve().as_uri() + "?mode=ro", uri=True, timeout=0)) as conn:
            conn.execute("PRAGMA trusted_schema=OFF")
            owners = conn.execute(
                "SELECT value FROM settings WHERE name='email_address' LIMIT 2").fetchall()
            owner = str(owners[0][0]) if len(owners) == 1 else ""
            count = conn.execute(
                "SELECT count(*) FROM uids JOIN messages USING(message_num)").fetchone()[0]
        return owner, int(count), "正常"
    except (sqlite3.Error, OSError, ValueError, RuntimeError):
        return "", None, "数据库损坏"


def _state_email(folder: Path) -> str:
    try:
        data = json.loads((folder / ".gyb-export-state.json").read_text(encoding="utf-8"))
        email = data.get("email", "")
        return email if isinstance(email, str) else ""
    except (OSError, ValueError, AttributeError):
        return ""


def _record(folder: Path, root: Path, source: str, hint_email: str = "") -> AccountRecord:
    owner, count, status = _db_stats(folder)
    email = owner or hint_email or _state_email(folder) or folder.name
    if source == "批量导出":
        organized = (root / ORGANIZED_DIR / email).is_dir() if valid_email(email) else False
    else:
        organized = (folder / ORGANIZED_DIR).is_dir()
    size, modified = _folder_stats(folder)
    return AccountRecord(email=email, folder=folder, root=root, source=source,
                         count=count, size=size, modified=modified,
                         organized=organized, status=status)


def scan_accounts(batch_root: str | Path = "", single_folder: str | Path = "",
                  single_email: str = "") -> list[AccountRecord]:
    records: list[AccountRecord] = []
    seen: set[Path] = set()
    root = Path(batch_root).expanduser() if batch_root else None
    if root and root.is_dir() and not root.is_symlink():
        root = root.resolve()
        for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if child.name == ORGANIZED_DIR:
                continue
            try:
                if child.is_symlink():
                    records.append(AccountRecord(
                        email=child.name, folder=child, root=root, source="批量导出",
                        count=None, size=0, modified=0.0, organized=False,
                        status="链接目录", deletable=False))
                    continue
                if not child.is_dir():
                    continue
            except OSError:
                continue
            # Only mailbox-like folders: valid email name or a backup DB/state.
            if not (valid_email(child.name) or (child / "msg-db.sqlite").exists()
                    or (child / ".gyb-export-state.json").exists()):
                continue
            seen.add(child.resolve())
            records.append(_record(child, root, "批量导出"))
    if single_folder:
        folder = Path(single_folder).expanduser()
        try:
            resolved = folder.resolve()
        except OSError:
            resolved = folder
        if (folder.is_dir() and not folder.is_symlink() and resolved not in seen
                and ((folder / "msg-db.sqlite").exists()
                     or (folder / ".gyb-export-state.json").exists())):
            records.append(_record(folder, folder.parent.resolve(), "单邮箱导出",
                                   single_email.strip()))
    records.sort(key=lambda r: (r.source != "批量导出", r.email.lower()))
    return records


def _validated_child(root: Path, folder: Path) -> Path:
    root = root.resolve()
    if folder.is_symlink():
        raise ValueError("链接目录不能删除。")
    resolved = folder.resolve()
    if resolved.parent != root or resolved == root or resolved.name == ORGANIZED_DIR:
        raise ValueError("目录不在保存目录下，已拒绝删除。")
    if not resolved.is_dir():
        raise ValueError("目录不存在或不是文件夹。")
    return resolved


def delete_account(record: AccountRecord) -> None:
    """Delete one mailbox folder (and its organized view) after validation."""
    if not record.deletable:
        raise ValueError("该目录不能删除。")
    if record.source == "批量导出":
        folder = _validated_child(record.root, record.folder)
        shutil.rmtree(folder)
        if valid_email(record.email):
            view_root = record.root / ORGANIZED_DIR
            view = view_root / record.email
            if view.is_dir() and not view.is_symlink():
                shutil.rmtree(_validated_child(view_root.resolve(), view))
    else:
        folder = _validated_child(record.root, record.folder)
        shutil.rmtree(folder)
