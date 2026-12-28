"""Mailbox-scoped Gmail history checkpoints. Archived EML and UIDs are never removed."""

from dataclasses import dataclass, field
import json
import os
import re

from googleapiclient.errors import HttpError


class InvalidHistory(ValueError):
    """An incomplete or ambiguous response must never advance a checkpoint."""


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,19}', value) is not None


def message_id(message):
    uid = message.get('id') if isinstance(message, dict) else None
    if not isinstance(uid, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', uid):
        raise InvalidHistory('邮件标识无效')
    return uid


def _items(obj, key):
    if not isinstance(obj, dict) or not isinstance(obj.get(key, []), list):
        raise InvalidHistory('历史记录格式无效')
    return obj.get(key, [])


@dataclass
class Changes:
    cursor: str
    touched: dict = field(default_factory=dict)
    deleted: set = field(default_factory=set)
    events: list = field(default_factory=list)

    def add(self, record):
        hid = record.get('id') if isinstance(record, dict) else None
        if not valid_id(hid):
            raise InvalidHistory('历史记录缺少有效编号')
        specific = set()
        for key in ('messagesAdded', 'labelsAdded', 'labelsRemoved', 'messagesDeleted'):
            for item in _items(record, key):
                if not isinstance(item, dict):
                    raise InvalidHistory('历史记录格式无效')
                uid = message_id(item.get('message'))
                labels = _items(item, 'labelIds')
                if not all(isinstance(label, str) for label in labels):
                    raise InvalidHistory('标签标识无效')
                self.events.append((hid, uid, key, json.dumps(sorted(labels))))
                specific.add(uid)
                if key == 'messagesDeleted':
                    self.deleted.add(uid)
                    self.touched.pop(uid, None)
                elif key == 'messagesAdded' or uid not in self.deleted:
                    self.deleted.discard(uid)
                    self.touched[uid] = None
        # Gmail also returns a generic list, normally duplicating typed events.
        for message in _items(record, 'messages'):
            uid = message_id(message)
            if uid not in specific and uid not in self.deleted:
                self.touched[uid] = None
                self.events.append((hid, uid, 'messages', '[]'))
        return hid


def read_changes(users, start, call):
    """Only a history.list 404 means the cursor expired, even on a later page."""
    result = Changes(start)
    token = None
    seen = set()
    highest = int(start)
    while True:
        try:
            page = call(users.history(), 'list', userId='me', startHistoryId=start,
                        maxResults=500, pageToken=token, throw_statuses=(404,))
        except HttpError as exc:
            if exc.resp.status != 404:
                raise
            return None
        for record in _items(page, 'history'):
            hid = int(result.add(record))
            if hid < highest:
                raise InvalidHistory('历史记录次序无效')
            highest = hid
        token = page.get('nextPageToken')
        if token is None or token == '':
            cursor = page.get('historyId')
            if not valid_id(cursor) or int(cursor) < highest:
                raise InvalidHistory('历史记录末页缺少有效游标')
            result.cursor = cursor
            return result
        if not isinstance(token, str) or token in seen:
            raise InvalidHistory('历史记录分页标记无效或重复')
        seen.add(token)


def ensure_tables(db):
    # Separate active membership from the permanent archive and legacy schema.
    db.execute('''CREATE TABLE IF NOT EXISTS sync_active (
        uid TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER, ctime_ns INTEGER)''')
    db.execute('''CREATE TABLE IF NOT EXISTS gmail_changes (
        history_id TEXT, uid TEXT, event TEXT, label_ids TEXT,
        PRIMARY KEY(history_id, uid, event, label_ids))''')
    db.execute('CREATE TABLE IF NOT EXISTS backup_failures (uid TEXT PRIMARY KEY)')
    columns = {row[1] for row in db.execute('PRAGMA table_info(backup_failures)')}
    for name, kind in (('category', 'TEXT'), ('http_status', 'INTEGER'),
                       ('reason', 'TEXT'), ('attempts', 'INTEGER')):
        if name not in columns:
            db.execute(f'ALTER TABLE backup_failures ADD COLUMN {name} {kind}')


def journal(db, changes):
    """Keep observed changes even if a later download fails and history expires."""
    if changes.events:
        with db:
            db.executemany('INSERT OR IGNORE INTO gmail_changes VALUES (?,?,?,?)', changes.events)


def signature(path):
    info = os.stat(path)
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns


def scan_local(db, folder, changes):
    """Stat unchanged active files. Only suspect files need a fresh SHA-256."""
    candidates = changes.touched.copy()
    count = size = 0
    for uid, filename, length, mtime, ctime in db.execute('''
            SELECT a.uid, message_filename, size, mtime_ns, ctime_ns
            FROM sync_active a LEFT JOIN uids USING(uid)
            LEFT JOIN messages USING(message_num)'''):
        if uid in changes.deleted or uid in candidates:
            continue
        try:
            if filename and signature(os.path.join(folder, filename)) == (length, mtime, ctime):
                count += 1
                size += length
                continue
        except FileNotFoundError:
            pass
        candidates[uid] = None
    return candidates, count, size


def finish(db, scope, changes, full, files, excluded, failed, details=None, skipped=()):
    """Commit membership and cursor together, after all mail commits."""
    with db:
        db.execute('DELETE FROM backup_failures')
        details = details or {}
        db.executemany(
            'INSERT INTO backup_failures(uid, category, http_status, reason, attempts)'
            ' VALUES (?, ?, ?, ?, ?)',
            ((uid, *details.get(uid, (None, None, None, None))) for uid in failed))
        if failed or not scope:
            return
        if full:
            db.execute('DELETE FROM sync_active')
        else:
            db.executemany('DELETE FROM sync_active WHERE uid=?',
                           ((uid,) for uid in changes.deleted | excluded | set(skipped)))
        db.executemany('INSERT OR REPLACE INTO sync_active VALUES (?,?,?,?)',
                       ((uid, *sig) for uid, sig in files.items()
             if uid not in excluded and uid not in set(skipped)))
        db.executemany('INSERT OR REPLACE INTO settings VALUES (?,?)',
                       [('history_id', changes.cursor), ('history_scope', scope),
                        ('history_count', str(db.execute('SELECT count(*) FROM sync_active').fetchone()[0]))])
