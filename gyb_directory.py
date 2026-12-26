"""Read-only Workspace directory requests and mailbox list interchange."""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path


DIRECTORY_SCOPE = "https://www.googleapis.com/auth/admin.directory.user.readonly"
_USER_FIELDS = (
    "nextPageToken,users(primaryEmail,name/fullName,orgUnitPath,suspended,"
    "archived,creationTime,lastLoginTime,isAdmin,isDelegatedAdmin,aliases,"
    "nonEditableAliases)"
)


def list_users(service, cancelled=lambda: False) -> list[dict]:
    """Fetch all domains. Cancellation returns the rows from completed pages."""
    users = {}
    token = None
    seen_tokens = set()
    while not cancelled():
        page = service.users().list(
            customer="my_customer", maxResults=500, orderBy="email",
            fields=_USER_FIELDS, pageToken=token,
        ).execute()
        for account in page.get("users", []):
            if not account.get("primaryEmail"):
                continue
            email = account["primaryEmail"].strip().lower()
            aliases = (account.get("aliases") or []) + (account.get("nonEditableAliases") or [])
            users[email] = {
                "email": email,
                "name": (account.get("name") or {}).get("fullName", ""),
                "ou": account.get("orgUnitPath", ""),
                "suspended": account.get("suspended", False),
                "archived": account.get("archived", False),
                "created": account.get("creationTime", ""),
                "last_login": account.get("lastLoginTime", ""),
                "admin": account.get("isAdmin", False),
                "delegated_admin": account.get("isDelegatedAdmin", False),
                "aliases": list(dict.fromkeys(aliases)),
            }
        token = page.get("nextPageToken")
        if not token or token in seen_tokens:
            break
        seen_tokens.add(token)
    return list(users.values())


def get_profile(service) -> tuple[int, int]:
    """One getProfile request per mailbox. Missing counts are not zero."""
    data = service.users().getProfile(
        userId="me", fields="messagesTotal,threadsTotal",
    ).execute()
    return int(data["messagesTotal"]), int(data["threadsTotal"])


def directory_error(exc: BaseException) -> str:
    """Never relay an exception body, which may include authentication data."""
    text = str(exc).lower()
    status = getattr(getattr(exc, "resp", None), "status", None)
    if (status == 429 or re.search(r"\b429\b", text)
            or any(s in text for s in ("ratelimitexceeded", "quotaexceeded"))):
        return "组织目录请求受到限流，请稍后再获取。"
    if status == 403 or re.search(r"\b403\b", text) or any(s in text for s in (
            "unauthorized_client", "permission_denied", "not authorized", "accessnotconfigured",
            "insufficient permission", "signjwt", "service_disabled", "insufficientpermissions")):
        return (
            "读取组织邮箱的权限不足。请用有用户读取权限的管理员邮箱登录，在 Google Cloud "
            "启用 Admin SDK API，并核对操作者的 iam.serviceAccounts.signJwt 权限。"
            "请超级管理员在域名级委派中使用「服务账号唯一 ID」作为客户端 ID，新增范围\n"
            + DIRECTORY_SCOPE
        )
    if status == 401 or "invalid_grant" in text or re.search(r"\b401\b", text):
        return "管理员登录已失效，请核对管理员邮箱并重新登录。"
    return "获取组织邮箱失败，请检查网络、代理和管理员邮箱后重试。"


_LOCAL = re.compile(r"[a-zA-Z0-9_+%.'-]{1,64}")
_LABEL = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")


def valid_email(value: str) -> bool:
    """Common Workspace mailbox syntax, without display names or path separators."""
    local, _, domain = value.partition("@")
    labels = domain.split(".")
    return (len(value) <= 254 and bool(_LOCAL.fullmatch(local))
            and not local.startswith(".") and not local.endswith(".") and ".." not in local
            and len(labels) > 1 and all(_LABEL.fullmatch(label) for label in labels)
            and not labels[-1].isdigit())


_EMAIL_HEADERS = (
    "primaryemail", "primaryemailaddress", "主邮箱", "主邮箱地址", "主要电子邮件地址",
    "邮箱地址", "电子邮件地址", "emailaddress", "email",
    "电子邮件", "电子邮箱", "邮箱", "邮件地址", "邮箱账号", "userprincipalname", "upn",
)


def parse_emails(text: str) -> tuple[list[str], list[str]]:
    """Read a pasted list or an address column, preserving first-seen order."""
    text = text.lstrip("\ufeff")
    first = next((line for line in text.splitlines() if line.strip()), "")
    delimiter = max((",", "\t", ";"), key=first.count)
    rows = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, skipinitialspace=True)
    column = None
    emails = {}
    errors = []
    for row in rows:
        if not any(cell.strip() for cell in row):
            continue
        if column is None:
            headers = [re.sub(r"[-_\s]|\[(?:required|必填)\]", "", cell.casefold()) for cell in row]
            column = next((headers.index(key) for key in _EMAIL_HEADERS if key in headers), 0)
            if valid_email(row[0].strip()):
                column = 0
            elif headers[column] in _EMAIL_HEADERS or headers[0] in ("账号", "账户", "account", "address"):
                continue
        address = row[column].strip() if column < len(row) else ""
        if address.startswith(("'+", "'-")):
            address = address[1:]
        if not valid_email(address):
            errors.append(f"第 {rows.line_num} 行：{address or '邮箱为空'}")
        else:
            emails[address.lower()] = None
    return list(emails), errors


def excel_text(value):
    # Directory attributes (including display names) may be user-controlled.
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def write_directory_csv(path: str | Path, users: list[dict]) -> None:
    """Keep raw timestamps and separate flags for filtering in a spreadsheet."""
    with Path(path).open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("邮箱", "姓名", "组织单位路径", "停用", "归档", "创建时间",
                         "最后登录时间", "超级管理员", "委派管理员", "别名", "邮件封数",
                         "会话数", "查询失败原因"))
        for user in users:
            row = (
                user["email"], user.get("name"), user.get("ou"),
                "是" if user.get("suspended") else "否", "是" if user.get("archived") else "否",
                user.get("created"), user.get("last_login"),
                "是" if user.get("admin") else "否", "是" if user.get("delegated_admin") else "否",
                "; ".join(user.get("aliases", [])), user.get("messages"), user.get("threads"),
                user.get("error"),
            )
            writer.writerow(map(excel_text, row))
