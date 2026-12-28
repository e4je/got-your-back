"""Pure (Qt-free) logic for the GYB desktop GUI.

Everything in this module is importable and testable without a display:
argument assembly for the gyb.py core (whole-mailbox export), progress-line
parsing, error classification and settings persistence.  No secrets are ever
stored by the settings helpers in this module.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path
from urllib.parse import quote, unquote

APP_NAME = "MailVault"
APP_SUBTITLE = "组织邮箱备份"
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

# The personal address also forms a filename in the credential directory.
EMAIL_RE = re.compile(r'^[^@/\\:\s\x00]+@[^@/\\:\s\x00]+\.[^@/\\:\s\x00]+$')
SA_EMAIL_RE = re.compile(r"^[a-z0-9-]+@[a-z0-9.-]+\.iam\.gserviceaccount\.com$")

# Gmail API quota profiles (per user per minute). "new" = projects created
# after 2026-05-01: 6,000 units, messages.get raw=60. "legacy" = older
# projects: 15,000 units, messages.get=5. Custom uses new-profile costs.
QUOTA_PROFILE_NEW = "new"
QUOTA_PROFILE_LEGACY = "legacy"
QUOTA_PROFILE_CUSTOM = "custom"
QUOTA_PROFILES = (QUOTA_PROFILE_NEW, QUOTA_PROFILE_LEGACY, QUOTA_PROFILE_CUSTOM)
QUOTA_PROFILE_TITLES = {
    QUOTA_PROFILE_NEW: "新项目", QUOTA_PROFILE_LEGACY: "旧项目", QUOTA_PROFILE_CUSTOM: "自定义上限",
}
QUOTA_PROFILE_LABELS = {
    QUOTA_PROFILE_NEW: "新项目（6,000 单位/分钟，raw 邮件 60/封）",
    QUOTA_PROFILE_LEGACY: "老项目（15,000 单位/分钟，邮件 5/封）",
    QUOTA_PROFILE_CUSTOM: "自定义上限（按新项目成本计）",
}
QUOTA_LIMITS = {QUOTA_PROFILE_NEW: 6000, QUOTA_PROFILE_LEGACY: 15000}
CUSTOM_QUOTA_RANGE = (60, 10_000_000)
QUOTA_COST_PER_MESSAGE = {QUOTA_PROFILE_NEW: 60, QUOTA_PROFILE_LEGACY: 5,
                          QUOTA_PROFILE_CUSTOM: 60}
EXPORT_STATE_FILENAME = ".gyb-export-state.json"

# OAuth client resolution for personal mode.  The shipped exe may carry a
# built-in desktop OAuth client (embedded_client_secrets.json, added to the
# PyInstaller datas at build time when present on the build machine; it is
# git-ignored and must never be committed).  Resolution order:
# user-picked file > built-in file > none.  Whichever wins is staged into
# the config folder as client_secrets.json, which is where the core reads.
EMBEDDED_CLIENT_SECRETS_FILENAME = "embedded_client_secrets.json"
CLIENT_SECRETS_FILENAME = "client_secrets.json"
# Sidecar recording which client the staged copy came from (source +
# client_id + content hash only, never the secret itself).
CLIENT_SECRETS_SOURCE_FILENAME = ".client-secrets-source.json"
CLIENT_SOURCE_CUSTOM = "custom"
CLIENT_SOURCE_EMBEDDED = "embedded"
CLIENT_SOURCE_NONE = "none"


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
    batch_mb: int = 0  # 0 means one raw message per request
    quota_profile: str = QUOTA_PROFILE_NEW
    quota_units_per_minute: int = 6000   # only used by custom profile
    quota_target_percent: int = 80       # proactive throttle target
    adaptive_quota: bool = True
    auto_detect_quota: bool = True
    batch_folder: str = ""
    admin_email: str = ""
    # Keyless operator login persistence (DPAPI-encrypted, Windows only;
    # the token itself is never in this settings file).
    remember_login: bool = True
    organize_view: bool = True

    @property
    def quota_limit(self) -> int:
        return QUOTA_LIMITS.get(self.quota_profile, self.quota_units_per_minute)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "GuiSettings":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        clean = {k: v for k, v in (data or {}).items() if k in known}
        settings = cls(**clean)
        try:
            settings.batch_mb = max(0, min(512, int(settings.batch_mb)))
        except (ValueError, TypeError):
            settings.batch_mb = 0
        if settings.mode not in MODES:
            settings.mode = MODE_PERSONAL
        if settings.proxy_type not in ("none", "http", "socks5"):
            settings.proxy_type = "none"
        if settings.quota_profile not in QUOTA_PROFILES:
            settings.quota_profile = QUOTA_PROFILE_NEW
        if not isinstance(settings.adaptive_quota, bool):
            settings.adaptive_quota = True
        if not isinstance(settings.auto_detect_quota, bool):
            settings.auto_detect_quota = True
        if not isinstance(settings.remember_login, bool):
            settings.remember_login = True
        if not isinstance(settings.organize_view, bool):
            settings.organize_view = True
        try:
            settings.quota_units_per_minute = max(
                60, int(settings.quota_units_per_minute))
        except (TypeError, ValueError):
            settings.quota_units_per_minute = 6000
        try:
            settings.quota_target_percent = max(
                10, min(100, int(settings.quota_target_percent)))
        except (TypeError, ValueError):
            settings.quota_target_percent = 80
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
    data = settings.to_dict()
    # Users sometimes paste a complete proxy URL (including the password).
    # Closing the window also saves settings, even if validation failed.
    if re.search(r"[@/?#\\]", settings.proxy_host):
        data["proxy_host"] = ""
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


def resource_dir() -> Path:
    """Folder holding bundled data files (PyInstaller onefile or source)."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    return Path(__file__).resolve().parent


def bundled_ca_certs() -> str | None:
    """CA bundle shipped with the app, or None if it is missing.

    The frozen build deliberately does not collect certifi/httplib2 CA
    data (tools/hooks), so httplib2's default CA_CERTS points at a
    certifi/cacert.pem that does not exist inside the exe and every TLS
    handshake dies at context construction.  Every transport we create
    must therefore pass this bundle explicitly (or via ensure_ca_env
    before httplib2 is first imported).
    """
    path = resource_dir() / "cacerts.pem"
    return str(path) if path.is_file() else None


def ensure_ca_env() -> None:
    """Point CA env vars at the bundled bundle before httplib2 imports.

    httplib2 freezes CA_CERTS at import time from HTTPLIB2_CA_CERTS /
    certifi; in the frozen exe the certifi data file is absent, so any
    process that imports httplib2 before gyb.py sets the env (GUI proxy
    test, batch core) gets a dangling path.  Call at every entry point.
    """
    ca = bundled_ca_certs()
    if not ca:
        return
    for name in ("HTTPLIB2_CA_CERTS", "SSL_CERT_FILE",
                 "REQUESTS_CA_BUNDLE", "DEFAULT_CA_BUNDLE_PATH"):
        os.environ[name] = ca


def embedded_client_secrets_path(base_dir: Path | None = None) -> Path | None:
    """Built-in OAuth client shipped with the exe, if this build has one."""
    path = (base_dir or resource_dir()) / EMBEDDED_CLIENT_SECRETS_FILENAME
    return path if path.is_file() else None


def parse_client_secrets(path: Path) -> tuple[str, str]:
    """Validate a desktop OAuth client JSON; return (client_id, error).

    Exactly one of the two is non-empty.  Errors are Chinese and safe to
    show in the UI; the secret value is never returned or logged.
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError:
        return "", "无法读取 OAuth 客户端文件，请确认文件存在且可读。"
    except ValueError:
        return "", "OAuth 客户端文件不是有效的 JSON，请重新下载桌面应用类型的客户端文件。"
    if not isinstance(data, dict):
        return "", "OAuth 客户端文件格式不正确，应为 Google 下载的桌面应用 JSON。"
    installed = data.get("installed")
    if not isinstance(installed, dict):
        if isinstance(data.get("web"), dict):
            return "", ("这是 Web 应用类型的 OAuth 客户端，本程序需要桌面应用类型。"
                        "请在 Google Cloud 控制台新建「桌面应用」客户端并下载 JSON。")
        return "", "OAuth 客户端文件缺少 installed 段，请使用 Google 下载的桌面应用 JSON。"
    client_id = installed.get("client_id")
    client_secret = installed.get("client_secret")
    if not isinstance(client_id, str) or not client_id.strip():
        return "", "OAuth 客户端文件缺少 client_id，请重新下载桌面应用 JSON。"
    if not isinstance(client_secret, str) or not client_secret.strip():
        return "", "OAuth 客户端文件缺少 client_secret，请重新下载桌面应用 JSON。"
    return client_id.strip(), ""


@dataclass
class ClientSecretsResolution:
    source: str = CLIENT_SOURCE_NONE  # custom | embedded | none
    path: Path | None = None
    client_id: str = ""
    error: str = ""  # Chinese, UI-safe; set when a chosen/built-in file is bad

    @property
    def available(self) -> bool:
        return self.source != CLIENT_SOURCE_NONE and not self.error


def resolve_client_secrets(
    custom_path: str = "",
    embedded_path: Path | None = None,
    *,
    detect_embedded: bool = True,
) -> ClientSecretsResolution:
    """Pick the OAuth client: user-picked file > built-in > none.

    A picked-but-broken file is an error, never a silent fallback to the
    built-in client: silently switching projects would strand the saved
    authorization and confuse quota accounting.
    """
    custom = (custom_path or "").strip()
    if custom:
        path = Path(custom)
        if not path.is_file():
            return ClientSecretsResolution(
                CLIENT_SOURCE_CUSTOM, path, "",
                "所选 OAuth 客户端文件不存在，请重新选择，或清空该项改用内置客户端。")
        client_id, error = parse_client_secrets(path)
        if error:
            return ClientSecretsResolution(
                CLIENT_SOURCE_CUSTOM, path, "",
                "所选 OAuth 客户端文件不可用：" + error)
        return ClientSecretsResolution(CLIENT_SOURCE_CUSTOM, path, client_id)
    embedded = embedded_path
    if embedded is None and detect_embedded:
        embedded = embedded_client_secrets_path()
    if embedded is not None and Path(embedded).is_file():
        client_id, error = parse_client_secrets(Path(embedded))
        if error:
            return ClientSecretsResolution(
                CLIENT_SOURCE_EMBEDDED, Path(embedded), "",
                "内置 OAuth 客户端不可用：" + error
                + "可在「账号与授权」页高级选项中导入自己的客户端文件。")
        return ClientSecretsResolution(
            CLIENT_SOURCE_EMBEDDED, Path(embedded), client_id)
    return ClientSecretsResolution()


@dataclass
class ClientSecretsStageResult:
    resolution: ClientSecretsResolution
    staged: bool = False        # config-dir copy now matches the resolution
    changed_client: bool = False  # staged client_id differs from previous
    invalidated_credentials: list[str] = field(default_factory=list)


def _read_client_source_marker(config_dir: Path) -> dict:
    try:
        data = json.loads(
            (config_dir / CLIENT_SECRETS_SOURCE_FILENAME).read_text(
                encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _credential_client_id(cfg_path: Path) -> str:
    """client_id recorded in a saved {email}.cfg authorization, or ''."""
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if isinstance(data, dict):
        client_id = data.get("client_id")
        if isinstance(client_id, str):
            return client_id.strip()
    return ""


def _same_client(first: str, second: str) -> bool:
    # The upstream core strips this suffix before requesting personal OAuth.
    suffix = ".apps.googleusercontent.com"
    return first.removesuffix(suffix) == second.removesuffix(suffix)


def credential_matches_client(
    config_dir: Path, email: str, client_id: str,
) -> bool | None:
    """True/False if a saved authorization exists for email, else None."""
    if not email or not client_id:
        return None
    cfg = Path(config_dir) / f"{email}.cfg"
    if not cfg.is_file():
        return None
    saved = _credential_client_id(cfg)
    if not saved:
        return None
    return _same_client(saved, client_id)


def stage_client_secrets(
    custom_path: str,
    config_dir: Path,
    embedded_path: Path | None = None,
    *,
    detect_embedded: bool = True,
) -> ClientSecretsStageResult:
    """Stage the resolved OAuth client into the config folder.

    The core only reads ``<config>/client_secrets.json``, so the winning
    file (user-picked or built-in) is copied there (mode 600) whenever it
    differs from what is already staged.  If the client_id changes, saved
    authorizations issued to the old client can never refresh against the
    new one, so each mismatched ``*.cfg`` is renamed aside
    (``*.cfg.invalid-<timestamp>``, kept for recovery) to force a clean
    re-authorization instead of a confusing token error mid-export.
    """
    config_dir = Path(config_dir)
    resolution = resolve_client_secrets(
        custom_path, embedded_path, detect_embedded=detect_embedded)
    result = ClientSecretsStageResult(resolution)
    if not resolution.available or resolution.path is None:
        return result
    config_dir.mkdir(parents=True, exist_ok=True)
    target = config_dir / CLIENT_SECRETS_FILENAME
    source_bytes = resolution.path.read_bytes()
    digest = hashlib.sha256(source_bytes).hexdigest()
    marker = _read_client_source_marker(config_dir)
    previous_client_id = ""
    if target.is_file():
        previous_client_id, _ = parse_client_secrets(target)
    if not previous_client_id:
        previous_client_id = str(marker.get("client_id") or "")
    result.changed_client = bool(
        previous_client_id and previous_client_id != resolution.client_id)

    up_to_date = (
        target.is_file()
        and hashlib.sha256(target.read_bytes()).hexdigest() == digest
        and marker.get("source") == resolution.source
        and marker.get("client_id") == resolution.client_id
    )
    if not up_to_date:
        tmp = config_dir / (CLIENT_SECRETS_FILENAME + ".tmp")
        tmp.write_bytes(source_bytes)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, target)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        (config_dir / CLIENT_SECRETS_SOURCE_FILENAME).write_text(
            json.dumps({"source": resolution.source,
                        "client_id": resolution.client_id,
                        "sha256": digest}, ensure_ascii=False, indent=2),
            encoding="utf-8")
    result.staged = True

    # Invalidate authorizations bound to a different client, whether the
    # switch happened just now or the staged copy was already switched by
    # an earlier run that never cleaned up.
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    for cfg in sorted(config_dir.glob("*.cfg")):
        saved = _credential_client_id(cfg)
        if saved and not _same_client(saved, resolution.client_id):
            renamed = cfg.with_name(f"{cfg.name}.invalid-{stamp}")
            try:
                cfg.replace(renamed)
            except OSError:
                continue
            result.invalidated_credentials.append(cfg.name)
    if result.invalidated_credentials:
        result.changed_client = True
    return result


def validate_settings(
    settings: GuiSettings,
    action: str,
    embedded_available: bool | None = None,
) -> list[str]:
    """Return Chinese validation problems; empty list means OK to run.

    ``embedded_available`` says whether this build carries a usable
    built-in OAuth client; None auto-detects from the resource folder.
    Personal mode needs a client only when neither a user-picked file nor
    a built-in one exists.
    """
    problems: list[str] = []
    if (action in ("backup", "batch") and settings.quota_profile == QUOTA_PROFILE_CUSTOM
            and settings.quota_units_per_minute * settings.quota_target_percent < 6000):
        problems.append("自定义上限乘以目标利用率后须至少为 60 单位，才能下载一封完整邮件。")
    operator_login = action == "authorize" and settings.mode == MODE_KEYLESS
    if (not operator_login and action not in ("batch", "directory")
            and not EMAIL_RE.fullmatch((settings.email or "").strip())):
        problems.append("请填写有效的邮箱地址。")
    if action in ("batch", "directory") and settings.mode != MODE_KEYLESS:
        return ["请在「账号与授权」选择 Workspace 无密钥只读模式。"]
    if action == "batch" and not (settings.batch_folder or "").strip():
        problems.append("请选择批量保存目录。")
    if action == "backup" and not (settings.local_folder or "").strip():
        problems.append("请选择保存目录。")
    if settings.mode == MODE_PERSONAL:
        if settings.client_secrets_path:
            resolution = resolve_client_secrets(
                settings.client_secrets_path, detect_embedded=False)
            if resolution.error:
                problems.append(resolution.error)
        else:
            embedded_error = ""
            if embedded_available is None:
                resolution = resolve_client_secrets("")
                embedded_error = resolution.error
                embedded_available = resolution.available
            if embedded_error:
                problems.append(embedded_error)
            elif not embedded_available:
                problems.append(
                    "此版本未内置 OAuth 客户端，个人模式需要先在「账号与授权」页"
                    "高级选项中选择自己的 client_secrets.json 文件"
                    "（Google Cloud 控制台创建桌面应用类型 OAuth 客户端后下载）。")
    if settings.mode == MODE_SERVICE_ACCOUNT and not Path(settings.service_account_path).is_file():
        problems.append("服务账号模式需要先在「账号与授权」页选择服务账号密钥 JSON 文件。")
    if settings.mode == MODE_KEYLESS and not SA_EMAIL_RE.match(
        (settings.impersonate_service_account or "").strip()
    ):
        problems.append("无密钥模式需要填写服务账号邮箱（…@….iam.gserviceaccount.com）。")
    if settings.proxy_type != "none":
        problems.extend(_proxy_errors(settings))
    return problems


def build_core_args(
    settings: GuiSettings,
    action: str,
    config_dir: Path,
    organize_root: str | Path | None = None,
) -> list[str]:
    """Assemble gyb.py CLI arguments for count / backup / authorize runs.

    Keyless login needs only the operator and the service account. Other
    modes use a count with an impossible search so the
    core performs its normal OAuth flow (system browser) and then exits
    quickly; For SA mode the same impossible count verifies the exact
    service-account backup path (the core's check-service-account also
    probes Drive/Groups scopes that backup does not need).
    """
    if action not in ("count", "backup", "authorize", "check-service-account"):
        raise ValueError(f"unsupported GUI action: {action}")
    if action == "authorize" and settings.mode == MODE_KEYLESS:
        return ["--action", "authorize-operator", "--config-folder", str(config_dir),
                "--impersonate-service-account", settings.impersonate_service_account.strip(),
                "--remember-operator-login"]
    core_action = "count" if action == "authorize" else action
    address = settings.email.strip()
    args = [
        *(["--email=" + address] if address.startswith("-") else ["--email", address]),
        "--action", core_action,
        "--config-folder", str(config_dir),
    ]
    if core_action in ("count", "backup"):
        # A separate -is:chat argument is parsed as an option by argparse.
        if action == "authorize":
            args += ["--search", AUTHORIZE_SEARCH]
        else:
            args.append("--search=" + EXPORT_SEARCH)
        if action != "authorize":
            # Whole-mailbox export: always include spam and trash.
            args.append("--spam-trash")
    if action == "backup":
        args += ["--local-folder", settings.local_folder.strip()]
        # Skip label refresh for already-exported mail: under the new
        # quota profile each refresh costs 20 units/message, which would
        # burn the budget on resume runs. With the view enabled the core
        # fetches metadata only for messages touched by incremental history.
        args.append("--fast-incremental")
        if settings.organize_view:
            root = organize_root or (Path(settings.local_folder.strip())
                                     / "整理视图")
            args += ["--organize-view", str(root)]
        if settings.batch_mb:
            args += ["--memory-limit", str(settings.batch_mb)]
        else:
            args += ["--batch-size", "1"]
    # Proactive quota throttling + statistics in the core.
    args += ["--quota-profile", settings.quota_profile,
             "--quota-target-percent", str(settings.quota_target_percent)]
    if not settings.adaptive_quota:
        args.append("--no-adaptive-quota")
    if settings.quota_profile == QUOTA_PROFILE_CUSTOM:
        args += ["--quota-units-per-minute",
                 str(settings.quota_units_per_minute)]
    if settings.mode == MODE_SERVICE_ACCOUNT:
        args.append("--service-account")
    elif settings.mode == MODE_KEYLESS:
        args += ["--impersonate-service-account",
                 settings.impersonate_service_account.strip()]
        # Unified authorization: only the auth page (authorize action)
        # opens a browser and stores the login; count/backup reuse it.
        args.append("--remember-operator-login")
        if action in ("count", "backup"):
            args.append("--require-remembered-login")
    elif settings.mode == MODE_PERSONAL and action in ("count", "backup"):
        args.append("--require-remembered-login")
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


def _proxy_errors(settings: GuiSettings) -> list[str]:
    problems = []
    host = settings.proxy_host.strip()
    if not host:
        problems.append("已启用代理但未填写代理主机。")
    elif re.search(r"[\s@/#?\\]", host):
        problems.append("代理主机只填写主机名或 IP，用户名和密码请分别填写。")
    try:
        port = int(settings.proxy_port or 0)
    except (TypeError, ValueError):
        port = 0
    if not 1 <= port <= 65535:
        problems.append("代理端口应在 1–65535 之间。")
    return problems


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


def decode_proxy_info(info):
    """httplib2 passes URL-escaped credentials to PySocks verbatim."""
    if info is not None:
        if info.proxy_user:
            info.proxy_user = unquote(info.proxy_user)
        if info.proxy_pass:
            info.proxy_pass = unquote(info.proxy_pass)
    return info


def gui_proxy_info(settings: GuiSettings, proxy_password: str = ""):
    """Match the core's HTTPS proxy without changing the GUI process environment."""
    ensure_ca_env()
    import httplib2
    if settings.proxy_type == "none":
        # Explicit None disables the proxy in httplib2; falling back to
        # the environment would let quota detection (GUI process, whose
        # env is never cleaned) silently use a system proxy the user
        # turned off in settings.
        return None
    if _proxy_errors(settings):
        raise ValueError("Invalid proxy configuration")
    env = proxy_env(settings, proxy_password)
    return decode_proxy_info(httplib2.proxy_info_from_url(
        env["HTTPS_PROXY"], "https", noproxy=env["NO_PROXY"]))


PROXY_TEST_HOSTS = (
    ("gmail.googleapis.com", "Gmail 接口"),
    ("admin.googleapis.com", "组织目录接口"),
    ("iamcredentials.googleapis.com", "签名接口"),
    # Remembered-login refresh talks to this host; Gmail being reachable
    # does not prove the proxy rules let the login refresh through.
    ("oauth2.googleapis.com", "登录接口"),
)


def _proxy_failure_reason(exc: Exception) -> str:
    """Classify a probe failure without ever forwarding exception text.

    The stage matters: a refused/rejected proxy handshake usually means
    the port is not listening or the proxy type (HTTP vs SOCKS5) does
    not match what listens there, while a TLS failure means the proxy
    tunnel opened and something after it broke.

    Real PySocks negotiation wraps the interesting error: a CONNECT
    403/407/502 surfaces as GeneralProxyError(socket_err=HTTPError),
    and google-auth wraps again in TransportError.  Unwrap
    socket_err/__cause__/__context__/exception args (cycle-safe) and
    prefer the most specific inner category over generic outer ones.
    """
    import socket
    import ssl
    try:
        import socks
    except ImportError:  # pragma: no cover - PySocks ships with the app
        socks = None

    def classify_one(e) -> str:
        if isinstance(e, FileNotFoundError):
            # CA bundle path dangling inside the frozen exe (see
            # bundled_ca_certs); not a network or proxy problem at all.
            return "本地证书文件缺失"
        if isinstance(e, ssl.SSLCertVerificationError):
            return "TLS 证书验证失败"
        if isinstance(e, (ssl.SSLError, ssl.CertificateError)):
            return "TLS 握手失败"
        if isinstance(e, (TimeoutError, socket.timeout)):
            return "连接超时"
        if socks is not None and isinstance(e, socks.HTTPError):
            # PySocks raises HTTPError("403: Forbidden..."); the leading
            # code alone is safe and tells 403 (rule) from 407 (auth)
            # from 502 (upstream).  Never forward the rest.
            match = re.match(r"([1-5][0-9]{2})\b",
                             str(getattr(e, "msg", "") or ""))
            if match:
                return f"代理拒绝连接（CONNECT {match.group(1)}）"
            return "代理拒绝连接"
        if socks is not None and isinstance(e, socks.ProxyConnectionError):
            return "连不上代理端口"
        import http.client
        if isinstance(e, http.client.RemoteDisconnected):
            return "对端未返回响应即断开"
        if isinstance(e, http.client.IncompleteRead):
            return "响应读取不完整"
        if isinstance(e, http.client.BadStatusLine):
            return "HTTP 响应格式异常"
        if isinstance(e, ConnectionAbortedError):
            return "连接被本机或网络中止"
        if isinstance(e, BrokenPipeError):
            return "请求发送时连接已断开"
        if isinstance(e, (ConnectionRefusedError, ConnectionResetError,
                          socket.gaierror)):
            return "连不上代理端口"
        if socks is not None and isinstance(e, socks.ProxyError):
            return "代理拒绝连接"
        if isinstance(e, OSError):
            return "网络连接失败"
        return "连接失败"

    generic = ("连接失败", "网络连接失败", "代理拒绝连接")
    seen = set()
    stack = [exc]
    best = "连接失败"
    while stack:
        current = stack.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        reason = classify_one(current)
        if reason not in generic:
            return reason
        if best == "连接失败":
            best = reason
        for inner in (getattr(current, "socket_err", None),
                      current.__cause__, current.__context__):
            if isinstance(inner, BaseException):
                stack.append(inner)
        for arg in getattr(current, "args", ()) or ():
            if isinstance(arg, BaseException):
                stack.append(arg)
    return best


# Failures at the proxy handshake itself; only these justify probing
# whether the same port actually speaks the other proxy protocol.
_PROXY_STAGE_REASONS = ("连不上代理端口", "代理拒绝连接", "连接超时")


def _proxy_connect_ok(proxy, target: str, timeout: float) -> tuple[bool, str]:
    # A CONNECT acknowledgement alone can precede an upstream rejection.
    # Complete the same verified TLS handshake as the core, without API calls.
    # Pass the bundled CA explicitly: httplib2's default CA_CERTS points
    # at certifi data that the frozen exe does not ship, and constructing
    # the connection then raises FileNotFoundError before any network I/O.
    import httplib2
    connection = None
    try:
        connection = httplib2.HTTPSConnectionWithTimeout(
            target, port=443, timeout=timeout, proxy_info=proxy,
            ca_certs=bundled_ca_certs(),
            # Same TLS floor as the core (gyb.py default TLSv1_3), so a
            # green probe cannot hide a core-only TLS failure.
            tls_minimum_version="TLSv1_3")
        connection.connect()
        return True, ""
    except Exception as exc:  # classified, never forwarded (may hold secrets)
        return False, _proxy_failure_reason(exc)
    finally:
        if connection is not None:
            connection.close()


def test_proxy(settings: GuiSettings, timeout: float = 8.0, *,
               proxy_password: str = "") -> tuple[bool, str]:
    """Probe every Google host the app needs through the proxy.

    Gmail working does not prove the directory host is allowed by the
    proxy rules, so each host is reported separately.
    """
    if settings.proxy_type == "none":
        return True, "未设置应用代理，未执行代理测试。"
    problems = _proxy_errors(settings)
    if problems:
        return False, "\n".join(problems)

    def build_proxy(proxy_type: str):
        from dataclasses import replace
        return gui_proxy_info(replace(settings, proxy_type=proxy_type), proxy_password)

    try:
        proxy = build_proxy(settings.proxy_type)
    except ValueError:
        return False, "请检查代理主机和端口。"
    if not proxy.isgood():
        return False, "无法使用代理，请检查代理配置及 PySocks 组件。"
    kind = "SOCKS5" if settings.proxy_type == "socks5" else "HTTP"
    lines = []
    reached = 0
    reasons = []
    for target, label in PROXY_TEST_HOSTS:
        ok, reason = _proxy_connect_ok(proxy, target, timeout)
        reached += int(ok)
        reasons.append(reason)
        lines.append(f"{label} {target}：可达" if ok else
                     f"{label} {target}：不可达（{reason}）")
    all_ok = reached == len(PROXY_TEST_HOSTS)
    head = f"{kind} 代理测试：" + (
        "四个接口均连通，仅验证 TLS 连接，未检查授权。" if all_ok else
        "部分接口不可达，请检查代理规则是否放行以下域名。" if reached else
        "四个接口均不可达，请检查代理地址、端口、认证和网络。")
    message = head + "\n" + "\n".join(lines)
    if not reached and all(
            r in _PROXY_STAGE_REASONS or r.startswith("代理拒绝连接（")
            for r in reasons):
        # Browser traffic working proves nothing about this port (it may
        # ride a system proxy or TUN). If the same host:port answers the
        # other protocol, the type selection is simply wrong: say so.
        other = "http" if settings.proxy_type == "socks5" else "socks5"
        other_kind = "HTTP" if other == "http" else "SOCKS5"
        try:
            ok, _ = _proxy_connect_ok(build_proxy(other),
                                      PROXY_TEST_HOSTS[0][0],
                                      min(timeout, 5.0))
        except Exception:
            ok = False
        if ok:
            message += (f"\n同一地址端口用 {other_kind} 能连通，"
                        f"这个端口实际是 {other_kind} 代理，"
                        f"请把代理类型改成 {other_kind} 再测。")
    return all_ok, message


# --------------------------------------------------------------------------
# Progress parsing
# --------------------------------------------------------------------------

def batch_quota_text(settings: GuiSettings, jobs: list[dict]) -> tuple[str, str]:
    """Show configuration until a worker reports its independent quota window."""
    running = [j for j in jobs if j["status"] == "running"]
    reported = [j for j in running if j.get("remaining_units") is not None
                and j.get("limit") is not None]
    profile = QUOTA_PROFILE_TITLES[settings.quota_profile]
    scope = "配置值"
    limit = f"{settings.quota_limit:,}"
    target = f"{settings.quota_target_percent}%"
    adaptive = "开" if settings.adaptive_quota else "关"
    usage = "每个邮箱独立限速"
    if running:
        usage = f"运行中 {len(running)} 箱 · 各箱独立限速，等待上报剩余配额"
    if reported:
        scope = "实时" if len(reported) == len(running) else f"已上报 {len(reported)} 箱"
        limits = {j["limit"] for j in reported}
        limit = f"{min(limits):,}" if len(limits) == 1 else f"{min(limits):,}–{max(limits):,}"
        targets = {j["target_percent"] for j in reported}
        target = f"{min(targets)}%" if len(targets) == 1 else f"{min(targets)}%–{max(targets)}%"
        adaptive = "、".join(sorted({"开" if j["adaptive"] else "关" for j in reported}))
        remaining = sum(j["remaining_units"] for j in reported)
        total = "合计" if len(reported) == len(running) else "仅已上报邮箱合计"
        usage = f"运行中 {len(running)} 箱 · {total}剩余 {remaining:,} 单位/分钟（各箱独立限速）"
    return (f"{scope} · {profile} · 每邮箱上限 {limit} 单位/分钟 · 目标利用率 {target} · 自适应{adaptive}",
            usage)


@dataclass
class QuotaStatus:
    """Live Gmail API quota statistics reported by the core."""
    state: str = ""              # ok | waiting | rate_limited | daily_limit
    profile: str = QUOTA_PROFILE_NEW
    used_window: int = 0         # units used in the last 60 seconds
    limit: int = 6000
    target_limit: int = 4800
    target_percent: int = 80
    adaptive: bool = True
    percent: float = 0.0
    remaining_units: int = 6000
    remaining_messages: int = 100
    cost_per_message: int = 60
    total_units: int = 0         # cumulative this run
    total_calls: int = 0
    wait_seconds: float = 0.0
    reason: str = ""

    @property
    def waiting(self) -> bool:
        return self.state in ("waiting", "rate_limited") and self.wait_seconds > 0


def parse_status_line(line: str, previous: QuotaStatus | None = None) -> QuotaStatus | None:
    """Parse a core ``GYB-STATUS {...}`` line; None if not a status line."""
    text = (line or "").strip()
    if not text.startswith("GYB-STATUS "):
        return None
    try:
        data = json.loads(text[len("GYB-STATUS "):])
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("type") not in ("quota", "retry"):
        return None
    # Retry countdowns and daily-limit events contain only a partial snapshot.
    status = QuotaStatus(**vars(previous)) if previous else QuotaStatus()
    for key in QuotaStatus.__dataclass_fields__:  # type: ignore[attr-defined]
        if key in data:
            setattr(status, key, data[key])
    if data.get("type") == "retry":
        status.state = "rate_limited"
    return status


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
    quota: QuotaStatus = field(default_factory=QuotaStatus)
    failed: int = 0
    sync_mode: str = ""
    added: int = 0

    @property
    def sync_text(self) -> str:
        mode = {"full": "全量", "incremental": "增量"}.get(self.sync_mode)
        return f"{mode}同步 · 新增 {self.added:,} 封" if mode else ""

    @property
    def exported(self) -> int:
        """Messages safely on disk: previously exported + this run."""
        return self.already + self.backed_up

    @property
    def remaining(self) -> int:
        return max(0, self.total - self.exported) if self.total else 0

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
    quota = parse_status_line(text, progress.quota)
    if quota is not None:
        progress.quota = quota
        return True
    if text.startswith("GYB-STATUS "):
        try:
            data = json.loads(text[len("GYB-STATUS "):])
        except ValueError:
            data = {}
        if isinstance(data, dict) and data.get("type") == "sync":
            if (data.get("mode") not in ("full", "incremental")
                    or any(type(data[k]) is not int or data[k] < 0
                           for k in ("added", "failed", "total", "already", "downloaded") if k in data)):
                return False
            progress.sync_mode = data["mode"]
            progress.added = data.get("added", 0)
            progress.failed = data.get("failed", 0)
            # History may include chats. Final counts exclude filtered UIDs.
            if "total" in data:
                progress.total = data["total"]
                progress.already = data.get("already", progress.already)
                progress.backed_up = data.get("downloaded", progress.backed_up)
                progress.to_backup = max(0, progress.total - progress.already)
            return True
        if isinstance(data, dict) and data.get("type") == "incomplete":
            progress.failed = int(data.get("failed", 0))
            if data.get("total"):
                progress.total = int(data["total"])
            return True
        return False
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


def messages_per_minute(samples: list[tuple[float, int]],
                        now: float | None = None) -> float:
    """Download rate from (timestamp, cumulative_downloaded) samples."""
    if len(samples) < 2:
        return 0.0
    now = time.time() if now is None else now
    recent = [(t, c) for t, c in samples if now - t <= 120]
    if len(recent) < 2:
        recent = samples[-2:]
    (t0, c0), (t1, c1) = recent[0], recent[-1]
    if t1 <= t0 or c1 <= c0:
        return 0.0
    return (c1 - c0) * 60.0 / (t1 - t0)


def eta_seconds(remaining_messages: int, rate_per_minute: float,
                quota: QuotaStatus) -> float | None:
    """Estimated seconds left, bounded below by the quota refill rate."""
    if remaining_messages <= 0:
        return 0.0
    estimates = []
    if rate_per_minute > 0:
        estimates.append(remaining_messages * 60.0 / rate_per_minute)
    # Quota bound: at target utilization we can fetch at most
    # target_limit / cost_per_message messages per minute.
    if quota.cost_per_message > 0 and quota.target_limit > 0:
        quota_rate = quota.target_limit / quota.cost_per_message
        estimates.append(remaining_messages * 60.0 / quota_rate)
    return max(estimates) if estimates else None


def format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    seconds = int(round(seconds))
    if seconds < 60:
        return f"约 {seconds} 秒"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"约 {minutes} 分 {sec} 秒" if sec else f"约 {minutes} 分钟"
    hours, minutes = divmod(minutes, 60)
    return f"约 {hours} 小时 {minutes} 分" if minutes else f"约 {hours} 小时"


# --------------------------------------------------------------------------
# Export task state (resume support)
# --------------------------------------------------------------------------

EXPORT_STATES = ("running", "interrupted", "rate_limited",
                 "completed", "failed")


@dataclass
class ExportState:
    """Task state kept in the save folder so an interrupted export can
    be detected and resumed. The core's msg-db.sqlite is the source of
    truth for which messages are done; this file only records progress
    for display and reconciliation."""
    email: str = ""
    total: int = 0
    already_exported: int = 0    # skipped because already on disk
    downloaded: int = 0          # downloaded in the latest run
    exported: int = 0            # already_exported + downloaded
    failed: int = 0
    status: str = "running"
    started_at: str = ""
    updated_at: str = ""
    last_error: str = ""

    @property
    def remaining(self) -> int:
        return max(0, self.total - self.exported) if self.total else 0

    @property
    def unfinished(self) -> bool:
        if self.status == "completed":
            return self.remaining > 0
        return self.status in ("running", "interrupted",
                               "rate_limited", "failed")

    def reconcile_text(self) -> str:
        if not self.total and self.status != "completed":
            return f"已导出 {self.exported} 封（总数待统计）"
        text = (f"共 {self.total} 封，已导出 {self.exported} 封"
                f"（跳过已导出 {self.already_exported} 封，"
                f"本次下载 {self.downloaded} 封）")
        if self.remaining:
            text += f"，还差 {self.remaining} 封"
        else:
            text += "，已全部导出"
        if self.failed:
            text += f"，其中 {self.failed} 封失败待重试"
        return text

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "ExportState":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        clean = {k: v for k, v in (data or {}).items() if k in known}
        state = cls(**clean)
        if state.status not in EXPORT_STATES:
            state.status = "interrupted"
        return state


def export_state_path(folder: str | Path) -> Path:
    return Path(folder) / EXPORT_STATE_FILENAME


def load_export_state(folder: str | Path) -> ExportState | None:
    if not folder:
        return None
    try:
        data = json.loads(
            export_state_path(folder).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("email"), str):
        return None
    state = ExportState.from_dict(data)
    if any(type(n) is not int or n < 0 for n in (
            state.total, state.exported, state.already_exported, state.downloaded, state.failed)):
        return None
    return state


def clear_export_state(folder: str | Path) -> bool:
    """Remove the unfinished-task marker (cancel). Exported EML and the
    core DB stay, so a later export still skips saved messages."""
    if not folder:
        return False
    try:
        export_state_path(folder).unlink()
        return True
    except OSError:
        return False


def save_export_state(folder: str | Path, state: ExportState) -> Path | None:
    if not folder:
        return None
    state.updated_at = datetime.now().isoformat(timespec="seconds")
    if not state.started_at:
        state.started_at = state.updated_at
    state.exported = state.already_exported + state.downloaded
    path = export_state_path(folder)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8",
                                          delete=False)
        try:
            with tmp:
                json.dump(state.to_dict(), tmp, ensure_ascii=False, indent=2)
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    except OSError:
        return None
    return path


def detect_unfinished(folder: str | Path,
                      email: str = "") -> ExportState | None:
    """Return the saved state if it describes an unfinished export."""
    state = load_export_state(folder)
    if state is None or not state.unfinished:
        return None
    if email and state.email and \
            state.email.lower() != email.strip().lower():
        return None
    return state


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

    if has("backup folder should only be used"):
        return ClassifiedError("folder_mismatch", "保存目录属于其他邮箱",
                               "请切换到该邮箱对应的目录，或选择空目录后再导出。")
    if has("database schema"):
        return ClassifiedError("database_version", "备份数据库版本不兼容",
                               "请核对备份目录和核心版本，保留原目录并选择兼容版本。")
    if exit_code == 24 or has("[login_storage]"):
        return ClassifiedError(
            "login_storage", "无法安全保存登录",
            "桌面网页登录依赖 Windows DPAPI。请确认使用 Windows，且当前账号可写入配置目录。",
            ["open_settings"])
    if has("[login_refresh]"):
        # Surface only whitelisted transport categories from the core
        # line, never arbitrary output text.
        reason = next((r for r in (
            "登录授权范围与当前版本不匹配，请重新授权",
            "OAuth 客户端被拒绝，请重新授权",
            "Google 要求重新验证身份，请重新授权",
            "Google 登录服务暂时不可用",
            "Google 拒绝刷新登录，请重新授权",
            "登录已失效，请重新授权",
            "对端未返回响应即断开", "响应读取不完整", "HTTP 响应格式异常",
            "连接被本机或网络中止", "请求发送时连接已断开",
            "连不上代理端口", "连接超时", "TLS 证书验证失败", "TLS 握手失败",
            "本地证书文件缺失", "登录服务暂时不可用", "网络连接失败",
        ) if r in text), "")
        connect = re.search(r"代理拒绝连接（CONNECT [1-5][0-9]{2}）", text)
        if connect:
            reason = connect.group(0)
        elif not reason and "代理拒绝连接" in text:
            reason = "代理拒绝连接"
        detail = f"（{reason}）" if reason else ""
        return ClassifiedError(
            "login_refresh", "暂时无法刷新登录",
            f"失败原因{detail}。请检查网络和代理能否访问 "
            "oauth2.googleapis.com，稍后重试。已保存的登录仍保留。",
            ["open_settings"])
    if has("[login_required]") or exit_code == 23:
        if mode == MODE_PERSONAL:
            return ClassifiedError("login_required", "需要登录个人账号",
                                   "请到「账号与授权」页授权该邮箱后重试。", ["open_auth_page"])
        return ClassifiedError(
            "login_required",
            "尚未登录或登录已失效",
            "单箱、组织清单与批量共用同一份登录。请到「账号与授权」页"
            "点「前往 Google 授权」登录一次，再回来重试。",
            ["open_auth_page"],
            [],
        )
    if has("signjwt", "iam.serviceaccounts.signjwt",
           "service account token creator", "iam.serviceaccounttokencreator") or (
            mode == MODE_KEYLESS and has("permission_denied")
            and not has("gmail 拒绝访问", "access denied", "gmail.googleapis.com")):
        values = []
        if service_account_email:
            values.append(("服务账号", service_account_email))
        values.append(("需要的权限", "iam.serviceAccounts.signJwt"
                                      "（角色：Service Account Token Creator）"))
        return ClassifiedError(
            "signjwt_missing",
            "服务账号签名失败",
            "请检查是否已启用 IAM Service Account Credentials API，"
            "并确认操作者对目标服务账号拥有 iam.serviceAccounts.signJwt 权限。",
            ["open_iam_console", "reauthorize"],
            values,
        )
    if has("[dwd_not_authorized]", "unauthorized_client", "client is unauthorized to retrieve access tokens",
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
            "请超级管理员在管理控制台的「域名级委派」中核对服务账号的数字唯一 ID 和授权范围。"
            "若刚完成配置，请稍后再试。",
            ["open_admin_console", "reauthorize"],
            values,
        )
    if has("[insufficient_scope]", "insufficientpermissions", "insufficient authentication scopes",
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
    if has("mailbox or backup folder already in use"):
        return ClassifiedError("busy", "邮箱或目录正在使用",
                               "请等待其他任务结束后再启动。")
    if has("[mailbox_unavailable]") or (
            mode != MODE_PERSONAL and has("invalid_grant") and
            has("invalid email", "invalid user", "suspended", "disabled", "deleted")):
        return ClassifiedError(
            "mailbox_unavailable", "无法访问目标邮箱",
            "请检查目标邮箱是否存在、是否已停用，以及是否已为该用户开通 Gmail。",
            ["open_auth_page"],
        )
    if has("[token_expired]", "no refresh token issued", "authentication token error",
           "invalid_grant", "token has been expired or revoked",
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
            "请到「账号与授权」页重新授权，完成后返回任务页重试。",
            ["open_auth_page"] if mode == MODE_KEYLESS else ["reauthorize"],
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
            "个人模式需要 OAuth 客户端。此版本未内置客户端时，请在"
            "「账号与授权」页高级选项中选择自己的 client_secrets.json；"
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
    if has("dailylimitexceeded", "daily gmail api quota", "daily limit") \
            or exit_code == 21:
        return ClassifiedError(
            "daily_limit", "今日 Google 配额已用完",
            "Gmail 接口的每日配额已耗尽，等待几分钟无法恢复。"
            "已导出的邮件都保存在本地，进度已记录；配额重置后"
            "（通常次日）点「继续导出」即可从断点续跑，"
            "已导出的不会重复下载。",
            [],
        )
    if exit_code == 20 or has("backup incomplete"):
        return ClassifiedError(
            "incomplete", "导出未完成",
            "部分邮件未能导出或核对。已保存的邮件会保留，请检查运行日志后点「继续导出」。",
            [],
        )
    if has("ratelimitexceeded", "userratelimitexceeded", "quota exceeded",
           "resource_exhausted"):
        return ClassifiedError(
            "quota", "Google 接口配额受限",
            "Gmail 接口暂时限流。稍等几分钟后重新开始导出即可，"
            "已导出的邮件不会重复下载。",
            [],
        )
    # A 403 may also be a quota response. Check the specific reasons first.
    if (exit_code == 403 or re.search(r"(?im)^\s*(?:HTTP\s+)?403\b", text)
            or has("[delegation_failed]", "[gmail_forbidden]", "access denied 403", "access denied (403)")):
        if mode == MODE_PERSONAL:
            return ClassifiedError(
                "gmail_forbidden", "Gmail 拒绝访问",
                "请检查邮箱状态并重新授权读取邮件。", ["reauthorize"],
            )
        return ClassifiedError(
            "gmail_forbidden", "Gmail 拒绝访问",
            "请确认目标邮箱已开通 Gmail，并请超级管理员核对服务账号的域名级委派范围。",
            ["open_admin_console", "reauthorize"],
            [("需要授权的范围", READONLY_SCOPE if mode == MODE_KEYLESS else SERVICE_ACCOUNT_SCOPE)],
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
        f"核心程序退出（退出码 {exit_code}）。请查看「运行日志」中的诊断信息。",
        [],
    )


def read_sa_public_info(path: str) -> dict[str, str]:
    """Read only non-secret identifiers from a service-account JSON file."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        "client_id": str(data.get("client_id", "")),
        "client_email": str(data.get("client_email", "")),
        "project_id": str(data.get("project_id", "")),
    }


def default_backup_folder(email: str) -> str:
    base = Path.home() / "MailVault-Backup"
    if EMAIL_RE.fullmatch(email.strip()):
        return str(base / email.strip())
    return str(base)


def today_iso() -> str:
    return date.today().isoformat()
