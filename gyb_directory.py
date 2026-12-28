"""Read-only Workspace directory requests and mailbox list interchange."""

from __future__ import annotations

import csv
import io
import json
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
        kwargs = dict(customer="my_customer", maxResults=500,
                      orderBy="email", fields=_USER_FIELDS)
        if token:
            kwargs["pageToken"] = token
        page = service.users().list(**kwargs).execute()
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


def _google_error(exc):
    """HttpError has content, while IAM signJwt puts JSON in RefreshError.args[1]."""
    content = getattr(exc, "content", None)
    if not content and type(exc).__name__ == "RefreshError" and len(exc.args) > 1:
        content = exc.args[1]
    try:
        body = content if isinstance(content, dict) else json.loads(content)
    except (ValueError, TypeError, RecursionError):
        return {}
    detail = body.get("error") if isinstance(body, dict) else None
    return detail if isinstance(detail, dict) else {}


def _identifier(value):
    # Error codes are short identifiers, never arbitrary strings or objects.
    if isinstance(value, str) and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,30}", value):
        return value
    return ""


def _safe_message(value):
    if not isinstance(value, str):
        return ""
    value = "".join(c for c in " ".join(value.split()) if c.isprintable())
    # Do not try to guess where an echoed credential or nested payload ends.
    if re.search(r"(?i)\b(?:bearer|basic|authorization|assertion|password|"
                 r"(?:access|refresh|id)[_-]?token|client[_-]?secret|api[_-]?key)\b"
                 r"|\b(?:code|token|key|secret)\s*[:=]|\bya29\.|\b1//|[<>{}]", value):
        return "<redacted>"
    value = re.sub(r"(?i)https?://\S+", "<url>", value)
    value = " ".join("<email>" if "@" in word else word for word in value.split())
    value = re.sub(r"[A-Za-z0-9_./+=-]{32,}", "<redacted>", value)
    return value[:200]


def _error_fields(exc):
    """Safe diagnostic fields from a Google API exception.

    Only status/reason/error-status and the structured Google message are
    extracted; arbitrary exception text (which may embed credentials) is
    never relayed. Known OAuth error codes are matched by name only.
    """
    detail = _google_error(exc)
    status = getattr(getattr(exc, "resp", None), "status", None) or detail.get("code")
    try:
        status = int(status) if status is not None else None
    except (TypeError, ValueError, OverflowError):
        status = None
    message = _safe_message(detail.get("message"))
    error_status = _identifier(detail.get("status"))
    reason = ""
    for field in ("errors", "details"):
        rows = detail.get(field)
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict):
                    reason = _identifier(row.get("reason"))
                    if reason:
                        break
        if reason:
            break
    text = str(exc).lower()
    if status is None or not 100 <= status <= 599:
        match = re.search(r"(?:^|\bhttp(?:\s+error)?\s+)(400|401|403|404|429|5\d\d)\b", text)
        status = int(match.group(1)) if match else None
    if not reason:
        compact = text.replace("_", "").replace(" ", "")
        for code in ("unauthorized_client", "invalid_grant", "invalid_client",
                     "accessnotconfigured", "service_disabled", "signjwt",
                     "insufficientpermissions", "ratelimitexceeded",
                     "quotaexceeded", "dailylimitexceeded"):
            if code.replace("_", "") in compact:
                reason = code
                break
    return status, reason, error_status, message


def _format_diagnostic(exc, status, reason, error_status, message):
    parts = [_identifier(type(exc).__name__) or "Error"]
    if status:
        parts.append(f"HTTP {status}")
    if reason:
        parts.append(f"reason={reason}")
    if error_status:
        parts.append(f"status={error_status}")
    if message:
        parts.append(message)
    return "组织邮箱诊断：" + " · ".join(parts)


def directory_diagnostic(exc: BaseException) -> str:
    """One-line diagnostic for the GUI log using only sanitized fields."""
    return _format_diagnostic(exc, *_error_fields(exc))


def directory_error(exc: BaseException) -> str:
    """Actionable Chinese guidance plus the safe diagnostic suffix."""
    status, reason, error_status, message = _error_fields(exc)
    text = str(exc).lower()
    key = (reason + " " + error_status).lower().replace("_", "")
    diag = "（" + _format_diagnostic(exc, status, reason, error_status, message) + "）"
    name = type(exc).__name__.lower()
    # A CONNECT refusal can itself be HTTP 403. It says nothing about the
    # administrator's Workspace permissions. A transport URL can contain signJwt.
    if isinstance(exc, OSError) or any(
            s in name for s in ("timeout", "connection", "ssl", "transporterror",
                                "proxy", "socket", "servernotfound", "httplib2")) or (
            status is None and any(s in text for s in (
                "timed out", "connection", "proxy", "name resolution", "network",
                "name or service not known", "unable to find the server"))):
        return ("连接 Google 服务失败。组织目录使用 admin.googleapis.com，"
                "签名使用 iamcredentials.googleapis.com。请在设置页点「测试连接」，"
                "分别检查代理是否放行这些域名。" + diag)
    if status == 429 or "ratelimitexceeded" in key or "quotaexceeded" in key \
            or "dailylimitexceeded" in key or "resourceexhausted" in key:
        return "组织目录请求受到限流，请稍后再获取。" + diag
    if status and status >= 500:
        return "Google 服务或代理暂时不可用，请稍后重试。" + diag
    if status == 401 or "unauthenticated" in key:
        return "登录授权已失效，请到「账号与授权」页重新登录。" + diag
    if "accessnotconfigured" in key or "servicedisabled" in key:
        api = ("IAM Service Account Credentials API"
               if "iamcredentials.googleapis.com" in text or "signjwt" in text
               else "Admin SDK API")
        return f"请在 Google Cloud 控制台确认请求所用项目已启用 {api}，生效后再试。" + diag
    if "unauthorizedclient" in key or "invalidclient" in key:
        return ("域名委派令牌被 Google 拒绝。若刚修改过委派，请等几分钟让其"
                "生效，并确认管理员邮箱有权读取用户、委派客户端 ID 是"
                "服务账号唯一 ID 且包含范围 " + DIRECTORY_SCOPE + "。" + diag)
    if "invalidgrant" in key:
        if any(s in text for s in ("email", "user", "suspended", "disabled", "deleted")):
            return "无法以该管理员身份获取目录。请核对管理员邮箱是否正确、账号是否启用。" + diag
        return ("Google 拒绝了委派凭据。请核对管理员邮箱是否正确、账号是否启用。"
                "若操作者授权已失效，请到「账号与授权」页重新登录。" + diag)
    if ("signjwt" in key or "signjwt" in text or "signjwt" in message.lower()
            or (name == "refresherror" and "permissiondenied" in key)):
        return ("服务账号签名失败，请检查服务账号邮箱及操作者是否具有 "
                "iam.serviceAccounts.signJwt 权限（Google Cloud IAM 的 "
                "Service Account Token Creator 角色）。" + diag)
    if status == 400:
        return "Google 拒绝了目录请求参数（400）。请将诊断行发给维护者核对请求字段。" + diag
    if status == 404:
        return ("未找到请求的资源（404）。请检查服务账号、管理员邮箱和所属组织。" + diag)
    if status == 403 or "insufficientpermissions" in key or "forbidden" in key:
        return ("组织目录请求被拒绝。请确认管理员邮箱有用户读取权限。若委派与 API "
                "已确认无误，请在设置页测试代理是否放行 admin.googleapis.com。" + diag)
    return ("获取组织邮箱失败，请把诊断行发给维护者定位，不要反复改委派配置。"
            + diag)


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
