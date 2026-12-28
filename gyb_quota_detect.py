"""Read Gmail per-user limits using only a bound, remembered operator login."""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlencode

import gyb_gui_logic as logic
import gyb_remember as remember


CACHE_FILENAME = "quota-detect-cache.json"
CACHE_TTL = 7 * 24 * 60 * 60
SOURCE = "Cloud Quotas API"
NO_LOGIN = "没有可用的操作者登录"
WRONG_ACCOUNT = "已记住的登录与当前服务账号不匹配"
NO_MATCH = "未能唯一确定 Gmail 每用户每分钟的配额"
INVALID_RESPONSE = "Cloud Quotas API 返回的数据不完整"


def service_account_for(settings: logic.GuiSettings) -> str:
    if settings.mode == logic.MODE_KEYLESS:
        account = settings.impersonate_service_account
    elif settings.mode == logic.MODE_SERVICE_ACCOUNT:
        account = logic.read_sa_public_info(settings.service_account_path).get("client_email", "")
    else:
        return ""
    account = account.strip().lower()
    return account if logic.SA_EMAIL_RE.fullmatch(account) else ""


@dataclass(frozen=True)
class QuotaDetection:
    service_account: str
    project: str
    value: int
    quota_id: str
    detected_at: float
    source: str = SOURCE

    @property
    def profile(self) -> str:
        for profile, limit in logic.QUOTA_LIMITS.items():
            if self.value == limit:
                return profile
        return logic.QUOTA_PROFILE_CUSTOM


def _supported_value(value: int) -> bool:
    # Never silently clamp a detected limit to the bounds of the spin box.
    low, high = logic.CUSTOM_QUOTA_RANGE
    return type(value) is int and low <= value <= high


def load_cache(config_dir: Path, service_account: str, *, now=None) -> QuotaDetection | None:
    account = service_account.strip().lower()
    project = remember.project_of(account)
    if not project:
        return None
    try:
        data = json.loads((Path(config_dir) / CACHE_FILENAME).read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("source") != SOURCE:
            return None
        result = QuotaDetection(**data)
        if (result.service_account == account and result.project == project
                and _supported_value(result.value) and isinstance(result.quota_id, str)
                and type(result.detected_at) in (int, float)
                and 0 <= (time.time() if now is None else now) - result.detected_at < CACHE_TTL):
            return result
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        pass
    return None


def save_cache(config_dir: Path, result: QuotaDetection) -> None:
    path = Path(config_dir) / CACHE_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False)
    try:
        with tmp:
            json.dump(asdict(result), tmp, ensure_ascii=False, allow_nan=False)
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _words(text: str) -> str:
    # Quota IDs may use camelCase, dashes or underscores.
    text = re.sub(r"([A-Z])([A-Z][a-z])", r"\1 \2", text)
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    return " ".join(re.findall(r"[a-z]+|[0-9]+", text.lower()))


def _quota_value(info: dict) -> int | None:
    """Prefer the default (dimensionless) row; otherwise rows must agree."""
    rows = info.get("dimensionsInfos", [])
    if not isinstance(rows, list):
        return None
    parsed = []
    for row in rows or [info]:
        if not isinstance(row, dict):
            return None
        details = row.get("details")
        raw = details.get("value") if isinstance(details, dict) else None
        if not isinstance(raw, (str, int)) or isinstance(raw, bool) \
                or not re.fullmatch(r"[0-9]{1,19}", str(raw)):
            return None
        dims = row.get("dimensions")
        parsed.append((not dims, int(raw)))
    defaults = {v for is_default, v in parsed if is_default}
    values = defaults or {v for _, v in parsed}
    if len(values) == 1:
        value = values.pop()
        if 0 < value < 2**63:
            return value
    return None


def _one_minute(count: str, unit: str) -> bool:
    if unit in ("m", "min", "mins", "minute", "minutes"):
        return count in ("", "1")
    return count == "60" and unit in ("s", "sec", "secs", "second", "seconds")


def _dimension_names(info: dict) -> list[str]:
    dims = info.get("dimensions", [])
    if isinstance(dims, dict):
        return [str(k) for k in dims]
    if isinstance(dims, list):
        return [d for d in dims if isinstance(d, str)]
    return []


def _score(info: dict) -> tuple[int, int | None] | None:
    interval = info.get("refreshInterval", "")
    quota_id = info.get("quotaId", "")
    if not isinstance(interval, str) or not isinstance(quota_id, str):
        return None
    # Cloud Quotas uses the bare enum "minute" (real response, 2026-12-28);
    # older spellings 60s / 1m also occur.
    interval_minute = bool(interval) and bool(re.fullmatch(
        r"(?:60(?:\.0+)?\s*(?:s|sec|seconds?)|(?:1(?:\.0+)?\s*)?(?:m|min|minutes?))",
        interval.strip(), re.I))
    if interval and not interval_minute:
        return None
    dims = _dimension_names(info)
    user_dim = any(re.search(r"\buser(?: id| email| name)?\b", _words(d))
                   and "agent" not in _words(d) and "group" not in _words(d)
                   for d in dims)
    names = " | ".join(_words(v) for v in (
        quota_id, info.get("quotaDisplayName"), info.get("metricDisplayName"),
        info.get("metric")) if isinstance(v, str))
    if re.search(r"\bper user (?:agent|group)\b", names):
        return None
    user_name = bool(re.search(r"\bper user\b", names))
    if not (user_dim or user_name):
        return None
    periods = re.findall(
        r"\bper (?:(\d+) )?(s|secs?|seconds?|m|mins?|minutes?|hours?|days?|weeks?|months?)\b",
        names)
    if periods and not all(_one_minute(c, u) for c, u in periods):
        return None
    if not (interval_minute or periods):
        return None
    value = _quota_value(info)
    if value is None or value >= 1_000_000:
        return None
    display = info.get("quotaDisplayName")
    previous = isinstance(display, str) and display.strip().lower().startswith("previous")
    # Current Gmail accounting is total_query_cost; the "Previous quota"
    # default-metric rows keep the pre-2026 values (15000) and must not win.
    current = bool(re.search(r"\btotal query cost\b", names))
    score = (4 * user_dim + 3 * user_name + 3 * interval_minute
             + 2 * bool(periods)
             + 2 * bool(re.search(r"\b(?:units?|query cost|quota units?)\b", names))
             + 8 * current - 8 * previous
             + (1 if 100 <= value <= 200_000 else 0))
    return score, value


def match_quota(infos: list[dict]) -> tuple[int, str] | None:
    """Identify a Gmail per-user minute limit by semantic score.

    Official naming is "Units per minute per user" / per user per project;
    dimension keys and ID spellings vary, so score instead of exact shapes.
    A clear leader wins; a tie with different values stays ambiguous.
    """
    candidates = []
    for info in infos:
        if not isinstance(info, dict):
            continue
        scored = _score(info)
        if scored:
            candidates.append((scored[0], scored[1], info.get("quotaId", "")))
    if not candidates:
        return None
    candidates.sort(key=lambda c: -c[0])
    top = candidates[0]
    rivals = [c for c in candidates[1:] if c[1] != top[1]]
    if rivals and top[0] - rivals[0][0] < 3:
        return None
    return top[1], top[2]


def diagnostics_lines(infos: list[dict]) -> list[str]:
    """Sanitized quota metadata for the run log (no credentials or emails)."""
    def clean(value, limit=120):
        text = re.sub(r"[^A-Za-z0-9 ._/@:+\-]", "?", str(value))[:limit]
        return text
    lines = [f"配额探测诊断：quotaInfos 共 {len(infos)} 条"]
    for info in infos[:50]:
        if not isinstance(info, dict):
            lines.append("- 非对象条目")
            continue
        scored = _score(info)
        lines.append(
            "- quotaId=%s displayName=%s metric=%s dimensions=%s "
            "refreshInterval=%s value=%s score=%s" % (
                clean(info.get("quotaId", "")),
                clean(info.get("quotaDisplayName", "")),
                clean(info.get("metric", "")),
                clean(",".join(_dimension_names(info)) or "-"),
                clean(info.get("refreshInterval", "") or "-"),
                _quota_value(info),
                scored[0] if scored else "-"))
    if len(infos) > 50:
        lines.append(f"- 其余 {len(infos) - 50} 条省略")
    return lines


def classify_error(status: int, body: dict) -> str:
    """Return only fixed diagnostics, never Google's message or exception text."""
    if status == 403:
        error = body.get("error", body)
        if isinstance(error, dict):
            reasons = [error.get("reason"), error.get("status")]
            for field in ("details", "errors"):
                rows = error.get(field)
                if isinstance(rows, list):
                    reasons.extend(row.get("reason") for row in rows if isinstance(row, dict))
            if "SERVICE_DISABLED" in reasons or "accessNotConfigured" in reasons:
                return "Cloud Quotas API 未启用，可在 Google Cloud 控制台启用后重试"
        return "操作者无权查看该项目的配额（403）"
    if status == 401:
        return "操作者登录已失效（401）"
    if status == 404:
        return "未找到该项目的 Gmail 配额信息（404）"
    if status == 429:
        return "配额查询过于频繁，请稍后重试（429）"
    if 500 <= status < 600:
        return "Cloud Quotas API 暂时不可用，请稍后重试"
    return "Cloud Quotas API 请求失败"


def _list_quotas(client, project: str) -> tuple[list[dict], str]:
    """Do not select a candidate until all pages have succeeded."""
    url = (f"https://cloudquotas.googleapis.com/v1/projects/{project}/locations/global/"
           "services/gmail.googleapis.com/quotaInfos")
    infos = []
    seen = set()
    token = ""
    while True:
        page_url = url + ("?" + urlencode({"pageToken": token}) if token else "")
        response, content = client.request(page_url, method="GET",
                                           headers={"x-goog-user-project": project})
        try:
            page = json.loads(content)
        except (ValueError, TypeError, RecursionError):
            page = None
        if response.status != 200:
            return [], classify_error(response.status, page if isinstance(page, dict) else {})
        if not isinstance(page, dict) or not isinstance(page.get("quotaInfos", []), list):
            return [], INVALID_RESPONSE
        infos.extend(page.get("quotaInfos", []))
        token = page.get("nextPageToken", "")
        if not isinstance(token, str) or token in seen:
            return [], INVALID_RESPONSE
        if not token:
            return infos, ""
        seen.add(token)


def _http(settings: logic.GuiSettings, proxy_password: str):
    import httplib2

    proxy = logic.gui_proxy_info(settings, proxy_password)
    if proxy is not None and not proxy.isgood():
        raise ValueError("Invalid proxy")
    return httplib2.Http(proxy_info=proxy, timeout=15,
                         ca_certs=str(logic.resource_dir() / "cacerts.pem"),
                         tls_minimum_version="TLSv1_3")


def detect_quota(settings: logic.GuiSettings, config_dir: Path, *, proxy_password: str = "", diagnostics: list | None = None,
                 http_factory=_http, credentials_factory=remember.operator_credentials
                 ) -> tuple[QuotaDetection | None, str]:
    """Worker entry point. Only public quota metadata or a safe reason leaves it."""
    import google_auth_httplib2
    from google.auth.exceptions import RefreshError

    account = service_account_for(settings)
    project = remember.project_of(account)
    if not project:
        return None, "未配置服务账号"
    record = remember.load_login(config_dir) if settings.remember_login else None
    if not record:
        return None, NO_LOGIN
    if not remember.binding_matches(record, account):
        return None, WRONG_ACCOUNT
    try:
        credentials = credentials_factory(record)
        with closing(http_factory(settings, proxy_password)) as http:
            # The first request refreshes the token over this same transport.
            client = google_auth_httplib2.AuthorizedHttp(credentials, http=http)
            infos, reason = _list_quotas(client, project)
    except RefreshError as exc:
        # Google answered and rejected the refresh; say which safe
        # category instead of implying a network/proxy problem.
        text = str(exc).lower()
        for needle, reason in (
                ("invalid_scope", "登录授权范围不匹配，请重新授权"),
                ("invalid_client", "OAuth 客户端被拒绝，请重新授权"),
                ("invalid_rapt", "Google 要求重新验证身份"),
                ("rapt_required", "Google 要求重新验证身份"),
                ("invalid_grant", "登录已失效，请重新授权")):
            if needle in text:
                return None, "无法刷新操作者登录（%s）" % reason
        return None, "无法刷新操作者登录（Google 拒绝刷新）"
    except Exception:
        return None, "网络连接失败，请检查网络或代理设置"
    if reason:
        return None, reason
    match = match_quota(infos)
    if match is None:
        if diagnostics is not None:
            diagnostics.extend(diagnostics_lines(infos))
        return None, NO_MATCH
    value, quota_id = match
    if not _supported_value(value):
        return None, "探测到的配额超出可设置的范围"
    return QuotaDetection(account, project, value, quota_id, time.time()), ""
