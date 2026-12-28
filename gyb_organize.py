"""Readable organized view over an existing GYB backup.

The original 年/月/日/<id>.eml layout and msg-db.sqlite mapping are never
touched.  The view is a derived tree:

    <view_root>/<邮箱>/<标签>/<YYYY-MM-DD_主题_短ID>.eml

Multi-label messages appear in each label folder, hard-linked when the
filesystem allows it and copied otherwise.  Re-running syncs the view:
new messages are added, removed labels disappear from the view only.
"""

from __future__ import annotations

import email
import email.parser
import email.policy
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
from pathlib import Path

from gyb_lock import directory_lock

VIEW_DIR_NAME = "整理视图"
MANIFEST_NAME = ".gyb-organize-manifest.json"

LABEL_NAMES = {
    "INBOX": "收件箱",
    "SENT": "已发送",
    "DRAFT": "草稿",
    "DRAFTS": "草稿",
    "SPAM": "垃圾邮件",
    "TRASH": "回收站",
    "IMPORTANT": "重要邮件",
    "STARRED": "星标邮件",
    "UNREAD": "未读邮件",
    "CHAT": "聊天记录",
    "CATEGORY_PERSONAL": "分类-个人",
    "CATEGORY_SOCIAL": "分类-社交",
    "CATEGORY_PROMOTIONS": "分类-推广",
    "CATEGORY_UPDATES": "分类-动态",
    "CATEGORY_FORUMS": "分类-论坛",
}

_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL",
             *(f"COM{i}" for i in range(1, 10)),
             *(f"LPT{i}" for i in range(1, 10))}
MAX_PATH = 240          # stay below the classic Windows MAX_PATH
MAX_FILENAME = 120
MAX_SEGMENT = 60


def sanitize_segment(text: str, fallback: str = "未命名",
                     limit: int = MAX_SEGMENT) -> str:
    cleaned = _ILLEGAL.sub("_", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = fallback
    if cleaned.split(".")[0].rstrip().upper() in _RESERVED:
        cleaned = "_" + cleaned
    if len(cleaned) > limit:
        cleaned = cleaned[:limit].rstrip(" .") or fallback
    return cleaned


def label_folder_parts(label: str) -> list[str]:
    """Gmail nested labels (工作/项目A) become nested folders."""
    mapped = LABEL_NAMES.get((label or "").strip().upper())
    if mapped:
        return [mapped]
    parts = [sanitize_segment(part, "未命名标签")
             for part in str(label or "").split("/") if part.strip()]
    return parts or ["未分类"]


def parse_subject(eml_path: Path) -> str:
    """Subject from the EML header block, MIME-decoded; '' when absent."""
    try:
        with open(eml_path, "rb") as handle:
            head = handle.read(131072)
    except OSError:
        return ""
    split = head.find(b"\r\n\r\n")
    if split < 0:
        split = head.find(b"\n\n")
    header_block = head if split < 0 else head[:split]
    try:
        message = email.parser.BytesParser(
            policy=email.policy.default).parsebytes(header_block + b"\n\n")
        subject = message["Subject"]
        return str(subject).strip() if subject is not None else ""
    except Exception:
        return ""


def _date_text(internaldate, filename: str, source: Path) -> str:
    text = str(internaldate or "")[:10]
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text
    parts = Path(filename).parts
    if len(parts) >= 4 and all(p.isdigit() for p in parts[:3]):
        return "%04d-%02d-%02d" % tuple(int(p) for p in parts[:3])
    try:
        import datetime
        return datetime.date.fromtimestamp(source.stat().st_mtime).isoformat()
    except OSError:
        return "0000-00-00"


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _label_folder(mailbox_dir: Path, label: str) -> Path:
    parts = label_folder_parts(label)
    # Leave space for the date, subject, ID and optional collision suffix.
    available = MAX_PATH - _units(str(mailbox_dir)) - 40
    if sum(_units(p) + 1 for p in parts) > available:
        limit = available // len(parts) - 1
        if limit < 9:
            raise ValueError("整理视图路径过长，请缩短保存目录。")
        for index, part in enumerate(parts):
            if _units(part) > limit:
                suffix = "~" + hashlib.sha256(part.encode()).hexdigest()[:6]
                while _units(part) + len(suffix) > limit:
                    part = part[:-1]
                parts[index] = part + suffix
    return mailbox_dir.joinpath(*parts)


def view_filename(date_text: str, subject: str, uid: str,
                  folder: Path, extra: str = "") -> str:
    short = re.sub(r"[^A-Za-z0-9]", "", uid or "")[-6:] or \
        hashlib.sha256((uid or "").encode()).hexdigest()[:6]
    subject_clean = sanitize_segment(subject, "无主题", limit=200)
    suffix = f"_{short}{extra}.eml"
    budget = min(MAX_FILENAME, MAX_PATH - _units(str(folder)) - 1)
    room = budget - len(date_text) - 1 - len(suffix)
    if room < 1:
        raise ValueError("整理视图路径过长，请缩短保存目录。")
    # Windows counts UTF-16 units. Other filesystems also cap UTF-8 bytes.
    subject_clean = subject_clean[:room]
    while (_units(subject_clean) > room or
           len(subject_clean.encode()) > 200 - len(date_text) - 1 - len(suffix)):
        subject_clean = subject_clean[:-1]
    return f"{date_text}_{subject_clean.rstrip(' .') or '_'}{suffix}"


def _check_path(path: Path, base: Path | None = None) -> None:
    """Reject links, including Windows junctions, at every component."""
    base = base or Path(path.anchor)
    for part in path.relative_to(base).parts:
        if part == ".." or _ILLEGAL.search(part) or part.endswith((" ", ".")):
            raise ValueError("整理路径包含不安全的目录或文件名。")
        base /= part
        try:
            info = base.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode) or
                getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("整理路径不能包含符号链接或目录联接。")


def _stamp(path: Path) -> list[int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("整理路径不是普通文件。")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def _place(source: Path, target: Path, previous, unchanged: bool) -> str:
    """Hard-link when possible; returns 'linked'|'copied'|'exists'."""
    current = _stamp(target)
    if current:
        if source.samefile(target):
            return "exists"
        if previous != current:
            raise FileExistsError("整理视图中已有同名文件，已保留原文件。")
        if unchanged:
            return "exists"
        # Only replace a recorded view entry, never an arbitrary existing file.
        _check_path(target)
        target.unlink()
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, target)
        return "linked"
    except FileExistsError:
        raise
    except OSError:
        # Never open a target for writing: it might be another hard link to
        # a backup. Publish a complete copy so interruption is recoverable.
        tmp = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
        temp = Path(tmp.name)
        try:
            with tmp, source.open("rb") as stream:
                shutil.copyfileobj(stream, tmp)
            _check_path(target)
            if _stamp(target):
                raise FileExistsError("整理视图中已有同名文件，已保留原文件。")
            os.replace(temp, target)
        finally:
            temp.unlink(missing_ok=True)
        return "copied"


def _load_manifest(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        return {key: value for key, value in data.items()
                if isinstance(value, dict) and isinstance(value.get("files"), dict)}
    except (OSError, ValueError):
        return {}


def _save_manifest(path: Path, data: dict) -> None:
    _check_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                      dir=path.parent, delete=False)
    try:
        with tmp:
            json.dump(data, tmp, ensure_ascii=False)
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _remove_stale(mailbox_dir: Path, files: dict, desired: set[Path]) -> int:
    """Only remove unchanged, recorded entries. The manifest is untrusted."""
    removed = 0
    for relative, stamp in files.items():
        parts = relative.split("/")
        if (len(parts) < 2 or any(not p or p.endswith((" ", "."))
                                 or _ILLEGAL.search(p) for p in parts)
                or not re.fullmatch(r"\d{4}-\d\d-\d\d_.+_[A-Za-z0-9]+\.eml", parts[-1])):
            continue
        path = mailbox_dir.joinpath(*parts)
        if path in desired:
            continue
        _check_path(path)
        if not stamp or _stamp(path) != stamp:
            continue
        path.unlink()
        removed += 1
        folder = path.parent
        while folder != mailbox_dir:
            try:
                folder.rmdir()
            except OSError:
                break
            folder = folder.parent
    return removed


def organize_mailbox(backup_dir, view_root, mailbox: str = "") -> dict:
    """Sync the organized view for one mailbox backup directory.

    Returns counts: messages, linked, copied, exists, removed, missing.
    Raises FileNotFoundError when the backup DB is absent.
    """
    backup_dir = Path(os.path.abspath(backup_dir))
    view_root = Path(os.path.abspath(view_root))
    db_path = backup_dir / "msg-db.sqlite"
    _check_path(db_path)
    _check_path(view_root)
    if not db_path.is_file():
        raise FileNotFoundError(f"未找到备份数据库：{db_path}")
    conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
    try:
        conn.execute("BEGIN")
        row = conn.execute(
            "SELECT value FROM settings WHERE name='email_address'"
        ).fetchone()
        if row and mailbox and row[0].lower() != mailbox.lower():
            raise ValueError("邮箱与备份数据库中的邮箱不一致，请确认保存目录。")
        mailbox = row[0] if row else mailbox or backup_dir.name
        rows = conn.execute(
            "SELECT u.uid, m.message_filename, m.message_internaldate "
            "FROM uids u JOIN messages m ON m.message_num = u.message_num ORDER BY u.uid"
        ).fetchall()
        labels_by_uid: dict[str, list[str]] = {}
        for uid, label in conn.execute(
                "SELECT u.uid, l.label FROM labels l "
                "JOIN uids u ON u.message_num = l.message_num"):
            labels_by_uid.setdefault(uid, []).append(label)
    finally:
        conn.close()

    name = mailbox.lower()
    if len(name) > 100:
        name = name[:80] + "~" + hashlib.sha256(name.encode()).hexdigest()[:16]
    mailbox_dir = view_root / sanitize_segment(name, "未知邮箱", limit=100)
    if backup_dir.is_relative_to(mailbox_dir) or (mailbox_dir / "msg-db.sqlite").exists():
        raise ValueError("整理视图不能覆盖原始备份目录。")
    manifest_path = mailbox_dir / MANIFEST_NAME
    _check_path(manifest_path, view_root)
    manifest = _load_manifest(manifest_path)
    owners = {path: uid for uid, entry in manifest.items() for path in entry["files"]}
    new_manifest: dict[str, dict] = {}
    desired: set[Path] = set()
    counts = {"messages": 0, "linked": 0, "copied": 0, "exists": 0,
              "removed": 0, "missing": 0}

    for uid, filename, internaldate in rows:
        relative = Path(filename.replace("\\", "/"))
        if (relative.anchor or ".." in relative.parts
                or relative.suffix.lower() != ".eml"):
            raise ValueError("备份索引中的邮件路径无效。")
        source = backup_dir / relative
        if source.is_relative_to(mailbox_dir):
            raise ValueError("整理视图不能包含原始邮件。")
        _check_path(source, backup_dir)
        signature = _stamp(source)
        cached = manifest.get(uid, {})
        if signature is None:
            counts["missing"] += 1
            # The view may be the last surviving copy of a missing EML.
            if cached:
                new_manifest[uid] = manifest.pop(uid)
            continue
        counts["messages"] += 1
        unchanged = cached.get("source") == signature
        if unchanged and isinstance(cached.get("subject"), str):
            subject = cached["subject"]
        else:
            subject = parse_subject(source)
        files = {}
        new_manifest[uid] = {"source": signature, "subject": subject, "files": files}
        date_text = _date_text(internaldate, str(relative), source)
        labels = labels_by_uid.get(uid) or ["未分类"]
        seen_folders = set()
        for label in labels:
            folder = _label_folder(mailbox_dir, label)
            if folder in seen_folders:
                continue
            seen_folders.add(folder)
            target = folder / view_filename(date_text, subject, uid, folder)
            # A new UID can sort before the previous owner of a short ID.
            key = target.relative_to(mailbox_dir).as_posix()
            if target in desired or owners.get(key, uid) != uid:
                extra = "_" + hashlib.sha256(uid.encode()).hexdigest()[:8]
                target = folder / view_filename(date_text, subject, uid, folder, extra)
                key = target.relative_to(mailbox_dir).as_posix()
            _check_path(target, mailbox_dir)
            previous = cached.get("files", {}).get(key)
            counts[_place(source, target, previous, unchanged)] += 1
            files[key] = _stamp(target)
            desired.add(target)

    for cached in manifest.values():
        counts["removed"] += _remove_stale(mailbox_dir, cached["files"], desired)
    _save_manifest(manifest_path, new_manifest)
    counts["view_dir"] = str(mailbox_dir)
    counts["mailbox"] = mailbox
    return counts


def organize_existing(backup_dir, view_root, mailbox: str = "") -> dict:
    """Manual sync takes the same lock the core holds during automatic sync."""
    try:
        with directory_lock(backup_dir):
            return organize_mailbox(backup_dir, view_root, mailbox)
    except SystemExit as exc:
        raise RuntimeError("无法锁定备份目录，请等待其他任务结束并检查临时目录权限。") from exc


def organize_batch_root(root) -> list[dict]:
    """Organize every mailbox backup under a batch root into 整理视图/."""
    root = Path(root)
    results = []
    for child in sorted(root.iterdir()) if root.is_dir() else []:
        if child.is_dir() and child.name != VIEW_DIR_NAME \
                and (child / "msg-db.sqlite").is_file():
            try:
                results.append(organize_existing(child, root / VIEW_DIR_NAME))
            except Exception as exc:  # one bad mailbox must not stop others
                results.append({"mailbox": child.name, "error": str(exc)})
    return results


def summary_text(counts: dict) -> str:
    text = (f"整理视图已更新：{counts.get('mailbox', '')} 共 "
            f"{counts.get('messages', 0)} 封，新增链接 {counts.get('linked', 0)}，"
            f"已存在 {counts.get('exists', 0)}，移除过期 {counts.get('removed', 0)}")
    if counts.get("copied"):
        text += (f"，另有 {counts['copied']} 个因无法创建硬链接"
                 "已复制，占用额外磁盘空间")
    if counts.get("missing"):
        text += f"，{counts['missing']} 封原始文件缺失已跳过"
    return text + "。"
