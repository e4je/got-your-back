"""Pure (Qt-free) logic for the GYB desktop GUI.

Everything in this module is importable and testable without a display:
argument assembly for the gyb.py core (whole-mailbox export), progress-line
parsing, error classification and settings persistence.  No secrets are ever
stored by the settings helpers in this module.
"""

from __future__ import annotations

import json
import os
import re
import socket
import sys
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from urllib.parse import quote

APP_NAME = "GYB 邮件导出"
APP_SUBTITLE = "Got Your Back · Gmail Backup"
CORE_VERSION = "1.97"

MODE_PERSONAL = "personal"
MODE_SERVICE_ACCOUNT = "service_account"
MODE_KEYLESS = "keyless"
MODES = (MODE_PERSONAL, MODE_SERVICE_ACCOUNT, MODE_KEYLESS)

MODE_LABELS = {
    MODE_PERSONAL: "个人 Gmail",
    MODE_SERVICE_ACCOUNT: "Workspace 服务账号（密钥文件）",
    MODE_KEYLESS: "Workspace 无密钥只读",
}

# A search that can never match; used to trigger the core's OAuth flow for
# an "authorize only" run without listing the whole mailbox.
AUTHORIZE_SEARCH = "after:2999/01/01"

# Whole-mailbox export scope.  The core lists messages with
# q=options.gmail_search and includeSpamTrash=options.spamtrash, with no
# label filter, so "-is:chat" + --spam-trash covers every message in the
# mailbox (inbox, sent, drafts, spam, trash and all labels); only chat
# records are excluded (core default search, and backup_message skips
# CHAT-labelled items).  Without --spam-trash the core would exclude
# spam and trash.
EXPORT_SEARCH = "-is:chat"

READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
# The core requests full-mail scope for service-account mode
# (API_SCOPE_MAPPING in gyb.py); keyless mode is read-only.
SERVICE_ACCOUNT_SCOPE = "https://mail.google.com/"
ADMIN_DWD_URL = "https://admin.google.com/ac/owl/domainwidedelegation"
IAM_SERVICE_ACCOUNTS_URL = "https://console.cloud.google.com/iam-admin/serviceaccounts"

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
SA_EMAIL_RE = re.compile(r"^[a-z0-9-]+@[a-z0-9.-]+\.iam\.gserviceaccount\.com$")


def app_config_dir() -> Path:
    """Per-user config folder for GUI settings and staged core credentials."""
    override = os.environ.get("GYB_GUI_CONFIG_DIR")
    if override:
        return Path(override)
    if sys.platform.startswith("win"):
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "GYB"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "GYB"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "gyb"


@dataclass
class GuiSettings:
    email: str = ""
    local_folder: str = ""
    mode: str = MODE_PERSONAL
    client_secrets_path: str = ""   # path only, never file contents
    service_account_path: str = ""  # path only, never file contents
    impersonate_service_account: str = ""
    proxy_type: str = "none"  # none | http | socks5
    proxy_host: str = ""
    proxy_port: int = 0
    proxy_username: str = ""
    # NOTE: proxy password is intentionally not a field; it is kept in
    # memory only for the current run.

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "GuiSettings":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        clean = {k: v for k, v in (data or {}).items() if k in known}
        settings = cls(**clean)
        if settings.mode not in MODES:
            settings.mode = MODE_PERSONAL
        if settings.proxy_type not in ("none", "http", "socks5"):
            settings.proxy_type = "none"
        return settings


def settings_path(config_dir: Path | None = None) -> Path:
    return (config_dir or app_config_dir()) / "gui-settings.json"


def load_settings(config_dir: Path | None = None) -> GuiSettings:
    path = settings_path(config_dir)
    try:
        return GuiSettings.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return GuiSettings()


def save_settings(settings: GuiSettings, config_dir: Path | None = None) -> Path:
    folder = config_dir or app_config_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = settings_path(folder)
    path.write_text(
        json.dumps(settings.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


def validate_settings(settings: GuiSettings, action: str) -> list[str]:
    """Return Chinese validation problems; empty list means OK to run."""
    problems: list[str] = []
    if not EMAIL_RE.match((settings.email or "").strip()):
        problems.append("请填写有效的邮箱地址。")
    if action == "backup" and not (settings.local_folder or "").strip():
        problems.append("请选择保存目录。")
    if settings.mode == MODE_PERSONAL and not settings.client_secrets_path:
        problems.append("个人模式需要先在「账号与授权」页选择 client_secrets.json 文件。")
    if settings.mode == MODE_SERVICE_ACCOUNT and not settings.service_account_path:
        problems.append("服务账号模式需要先在「账号与授权」页选择服务账号密钥 JSON 文件。")
    if settings.mode == MODE_KEYLESS and not SA_EMAIL_RE.match(
        (settings.impersonate_service_account or "").strip()
    ):
        problems.append("无密钥模式需要填写服务账号邮箱（…@….iam.gserviceaccount.com）。")
    if settings.proxy_type != "none":
        if not settings.proxy_host.strip():
            problems.append("已启用代理但未填写代理主机。")
        if not (1 <= int(settings.proxy_port or 0) <= 65535):
            problems.append("代理端口应在 1–65535 之间。")
    return problems


def build_core_args(
    settings: GuiSettings,
    action: str,
    config_dir: Path,
) -> list[str]:
    """Assemble gyb.py CLI arguments for count / backup / authorize runs.

    ``authorize`` is implemented as a count with an impossible search so the
    core performs its normal OAuth flow (system browser) and then exits
    quickly; For SA mode the same impossible count verifies the exact
    service-account backup path (the core's check-service-account also
    probes Drive/Groups scopes that backup does not need).
    """
    if action not in ("count", "backup", "authorize", "check-service-account"):
        raise ValueError(f"unsupported GUI action: {action}")
    core_action = "count" if action == "authorize" else action
    args = [
        "--email", settings.email.strip(),
        "--action", core_action,
        "--config-folder", str(config_dir),
    ]
    if core_action in ("count", "backup"):
        args += ["--search", AUTHORIZE_SEARCH if action == "authorize"
                 else EXPORT_SEARCH]
        if action != "authorize":
            # Whole-mailbox export: always include spam and trash.
            args.append("--spam-trash")
    if action == "backup":
        args += ["--local-folder", settings.local_folder.strip()]
    if settings.mode == MODE_SERVICE_ACCOUNT:
        args.append("--service-account")
    elif settings.mode == MODE_KEYLESS:
        args += ["--impersonate-service-account",
                 settings.impersonate_service_account.strip()]
    return args


def stdin_for_mode(mode: str) -> str:
    """Input fed to the core subprocess.

    Personal OAuth shows an interactive scope menu in the core; answer it
    with "1) Gmail Backup Only (read-only)", turn the two pre-selected
    extra scopes off, then "7) Continue".  If a valid token already exists
    the menu never appears and the input is simply never read.
    """
    if mode == MODE_PERSONAL:
        return "1\n5\n6\n7\n"
    return ""


def proxy_env(settings: GuiSettings, proxy_password: str = "") -> dict[str, str]:
    """Environment variables that make the core (httplib2/PySocks) use a proxy."""
    if settings.proxy_type == "none" or not settings.proxy_host.strip():
        return {}
    scheme = "http" if settings.proxy_type == "http" else "socks5"
    auth = ""
    if settings.proxy_username.strip():
        auth = quote(settings.proxy_username.strip(), safe="")
        if proxy_password:
            auth += ":" + quote(proxy_password, safe="")
        auth += "@"
    url = f"{scheme}://{auth}{settings.proxy_host.strip()}:{int(settings.proxy_port)}"
    return {
        "HTTP_PROXY": url,
        "HTTPS_PROXY": url,
        "http_proxy": url,
        "https_proxy": url,
        "NO_PROXY": "localhost,127.0.0.1",
        "no_proxy": "localhost,127.0.0.1",
    }


def test_proxy(settings: GuiSettings, timeout: float = 8.0) -> tuple[bool, str]:
    """Best-effort proxy reachability check (TCP + protocol greeting)."""
    host, port = settings.proxy_host.strip(), int(settings.proxy_port or 0)
    if settings.proxy_type == "none":
        return True, "未启用代理，将直接连接。"
    if not host or not port:
        return False, "请先填写代理主机和端口。"
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            if settings.proxy_type == "socks5":
                sock.sendall(b"\x05\x01\x00")
                reply = sock.recv(2)
                if len(reply) == 2 and reply[0] == 5:
                    return True, f"SOCKS5 代理 {host}:{port} 可达。"
                return False, f"{host}:{port} 未返回 SOCKS5 响应，请确认代理类型。"
            sock.sendall(
                b"CONNECT gmail.googleapis.com:443 HTTP/1.1\r\n"
                b"Host: gmail.googleapis.com:443\r\n\r\n"
            )
            reply = sock.recv(256).decode("latin-1", "replace")
            first = reply.splitlines()[0] if reply else ""
            if " 200" in first:
                return True, f"HTTP 代理 {host}:{port} 可达，且能连通 Gmail 接口。"
            return False, f"代理已响应但 CONNECT 未成功：{first or '无响应'}"
    except OSError as exc:
        return False, f"无法连接代理 {host}:{port}：{exc}"


# --------------------------------------------------------------------------
# Progress parsing
# --------------------------------------------------------------------------

@dataclass
class Progress:
    phase: str = ""          # listing | examine | backup | refresh | done
    total: int = 0           # message IDs found
    already: int = 0         # already backed up
    to_backup: int = 0
    backed_up: int = 0
    to_refresh: int = 0
    refreshed: int = 0
    count_result: int | None = None

    @property
    def percent(self) -> int:
        if self.phase == "done":
            return 100
        if self.phase == "backup" and self.to_backup:
            return min(99, int(self.backed_up * 100 / self.to_backup))
        if self.phase == "refresh" and self.to_refresh:
            base = 100 if not self.to_backup else 90
            span = 100 - base
            return min(99, base + int(self.refreshed * span / self.to_refresh))
        if self.phase in ("listing", "examine"):
            return 2
        return 0


_PATTERNS = [
    ("listing", re.compile(r"Got (\d+) Message IDs")),
    ("examine", re.compile(r"GYB needs to examine (\d+) messages")),
    ("already", re.compile(r"GYB already has a backup of (\d+) messages")),
    ("to_backup", re.compile(r"GYB needs to backup (\d+) messages")),
    ("backed_up", re.compile(r"backed up (\d+) of (\d+) messages")),
    ("to_refresh", re.compile(r"GYB needs to refresh (\d+) messages")),
    ("refreshed", re.compile(r"refreshed (\d+) of (\d+) messages")),
    ("count", re.compile(r"^[^@\s]+@[^@\s]+,(\d+)\s*$")),
]


def parse_progress_line(line: str, progress: Progress) -> bool:
    """Update ``progress`` from one core output line; True if it matched."""
    text = line.strip()
    for kind, pattern in _PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        if kind == "listing":
            progress.phase, progress.total = "listing", int(match.group(1))
        elif kind == "examine":
            progress.phase, progress.total = "examine", int(match.group(1))
        elif kind == "already":
            progress.already = int(match.group(1))
        elif kind == "to_backup":
            progress.phase, progress.to_backup = "backup", int(match.group(1))
            if progress.to_backup == 0:
                progress.phase = "refresh"
        elif kind == "backed_up":
            progress.phase = "backup"
            progress.backed_up, progress.to_backup = int(match.group(1)), int(match.group(2))
        elif kind == "to_refresh":
            progress.phase, progress.to_refresh = "refresh", int(match.group(1))
        elif kind == "refreshed":
            progress.phase = "refresh"
            progress.refreshed, progress.to_refresh = int(match.group(1)), int(match.group(2))
        elif kind == "count":
            progress.count_result = int(match.group(1))
            progress.phase = "done"
        return True
    return False


# --------------------------------------------------------------------------
# Error classification
# --------------------------------------------------------------------------

@dataclass
class ClassifiedError:
    kind: str
    title: str
    message: str
    # actions: subset of {"reauthorize", "open_admin_console",
    # "open_iam_console", "open_auth_page", "open_settings"}
    actions: list[str] = field(default_factory=list)
    detail_values: list[tuple[str, str]] = field(default_factory=list)


def classify_error(
    output: str,
    exit_code: int,
    mode: str,
    *,
    service_account_email: str = "",
    service_account_client_id: str = "",
) -> ClassifiedError:
    """Turn core output/exit code into a Chinese, actionable explanation."""
    text = output or ""
    low = text.lower()

    def has(*needles: str) -> bool:
        return any(n.lower() in low for n in needles)

    if has("signjwt", "iam.serviceaccounts.signjwt",
           "service account token creator", "iam.serviceaccounttokencreator"):
        values = []
        if service_account_email:
            values.append(("服务账号", service_account_email))
        values.append(("需要的权限", "iam.serviceAccounts.signJwt"
                                      "（角色：Service Account Token Creator）"))
        return ClassifiedError(
            "signjwt_missing",
            "缺少无密钥模拟权限",
            "当前登录的操作者账号没有对该服务账号的 "
            "iam.serviceAccounts.signJwt 权限，界面无法自行授予。"
            "请管理员在 Google Cloud IAM 中把该权限（或 Service Account "
            "Token Creator 角色）授予操作者账号，且只授到这一个服务账号上，"
            "然后重新授权。",
            ["open_iam_console", "reauthorize"],
            values,
        )
    if has("unauthorized_client", "client is unauthorized to retrieve access tokens",
           "domain-wide delegation", "some scopes failed", "not authorized to access"):
        values = []
        if service_account_client_id:
            values.append(("客户端 ID", service_account_client_id))
        if service_account_email:
            values.append(("服务账号", service_account_email))
        values.append(("需要授权的范围", READONLY_SCOPE if mode == MODE_KEYLESS
                       else SERVICE_ACCOUNT_SCOPE))
        return ClassifiedError(
            "dwd_not_authorized",
            "域名级委派未授权",
            "Google Workspace 尚未为该服务账号授权域名级委派（DWD），"
            "界面无法自行完成这一步。请超级管理员在管理控制台的"
            "「域名级委派」中添加下面的客户端 ID 与范围，"
            "授权生效可能需要几分钟，然后重新检查。",
            ["open_admin_console", "reauthorize"],
            values,
        )
    if has("insufficientpermissions", "insufficient authentication scopes",
           "insufficient permission", "request had insufficient"):
        if mode == MODE_PERSONAL:
            return ClassifiedError(
                "insufficient_scope", "授权范围不足",
                "当前授权不包含读取邮件所需的范围。点击「重新授权」，"
                "在系统浏览器打开的 Google 页面中确认授权即可。",
                ["reauthorize"],
            )
        return ClassifiedError(
            "insufficient_scope", "授权范围不足",
            "服务账号被授予的范围不包含导出所需的范围。"
            "请管理员在域名级委派中补上下面的范围后重试。",
            ["open_admin_console", "reauthorize"],
            [("需要授权的范围", READONLY_SCOPE if mode == MODE_KEYLESS
              else SERVICE_ACCOUNT_SCOPE)],
        )
    if has("invalid_grant", "token has been expired or revoked",
           "refresherror", "invalid credentials", "credentials are invalid"):
        if mode == MODE_SERVICE_ACCOUNT:
            return ClassifiedError(
                "dwd_not_authorized", "服务账号授权被拒绝",
                "服务账号换取访问令牌被拒绝，常见原因是域名级委派未授权"
                "或范围不匹配。请超级管理员核对管理控制台中的客户端 ID "
                "与范围后重新检查。",
                ["open_admin_console", "reauthorize"],
                [("需要授权的范围", SERVICE_ACCOUNT_SCOPE)],
            )
        return ClassifiedError(
            "token_expired", "登录授权已过期",
            "保存的 Google 授权已过期或被撤销。点击「重新授权」，"
            "在系统浏览器中重新登录并确认即可，导出会从断点继续。",
            ["reauthorize"],
        )
    if has("access_denied", "user denied", "the user has denied"):
        return ClassifiedError(
            "user_denied", "授权被取消",
            "Google 授权页面中没有完成确认。点击「重新授权」再试一次，"
            "并在浏览器中选择正确的账号完成授权。",
            ["reauthorize"],
        )
    if has("please configure a project", "client_secrets", "client secrets") \
            or exit_code == 14:
        return ClassifiedError(
            "missing_client_secrets", "缺少 OAuth 客户端文件",
            "个人模式需要 client_secrets.json。请在「账号与授权」页选择该文件；"
            "如果还没有，需要先在 Google Cloud 控制台创建桌面应用类型的 "
            "OAuth 客户端并下载 JSON。",
            ["open_auth_page"],
        )
    if has("oauth2service.json") or exit_code == 6:
        return ClassifiedError(
            "missing_sa_key", "缺少服务账号密钥文件",
            "服务账号模式需要密钥 JSON（oauth2service.json）。"
            "请在「账号与授权」页选择该文件后重新检查授权。",
            ["open_auth_page"],
        )
    if exit_code == 9 or has("does not match", "token does not match"):
        return ClassifiedError(
            "account_mismatch", "授权账号不一致",
            "浏览器中授权的 Google 账号与填写的邮箱不一致。"
            "请重新授权，并在 Google 登录页选择填写的那个账号。",
            ["reauthorize"],
        )
    if has("ratelimitexceeded", "userratelimitexceeded", "quota exceeded",
           "resource_exhausted"):
        return ClassifiedError(
            "quota", "Google 接口配额受限",
            "Gmail 接口暂时限流。稍等几分钟后重新开始导出即可，"
            "已导出的邮件不会重复下载。",
            [],
        )
    if has("servernotfound", "unable to find the server", "connection refused",
           "connection timed out", "timed out", "proxy", "name or service not known",
           "temporary failure in name resolution", "network is unreachable") \
            or exit_code == 4:
        return ClassifiedError(
            "network", "网络连接失败",
            "无法连接 Google 服务。国内网络通常需要代理，"
            "请在「设置」页检查代理配置并测试连接后重试。",
            ["open_settings"],
        )
    return ClassifiedError(
        "unknown", "操作未完成",
        f"核心程序退出（退出码 {exit_code}）。详细原文已保留在「日志」页，"
        "可导出日志排查；常见原因是授权或网络问题，可先重新授权再试。",
        ["reauthorize"],
    )


def read_sa_public_info(path: str) -> dict[str, str]:
    """Read only non-secret identifiers from a service-account JSON file."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {
        "client_id": str(data.get("client_id", "")),
        "client_email": str(data.get("client_email", "")),
        "project_id": str(data.get("project_id", "")),
    }


def default_backup_folder(email: str) -> str:
    base = Path.home() / "GYB-GMail-Backup"
    if email.strip():
        return str(base / email.strip())
    return str(base)


def today_iso() -> str:
    return date.today().isoformat()
