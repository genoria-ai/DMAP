"""MinerU precise parsing API client.

This module only wraps the external API contract. It does not expose tokens to
the frontend, mutate DocumentParseJob rows, or unpack parse bundles; later Phase
6 steps compose those concerns around this client.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from ipaddress import ip_address
from typing import Any, Callable, Iterable, Protocol
from urllib.parse import urlparse, urlunparse

import requests
from requests import RequestException
from requests_toolbelt.adapters.host_header_ssl import HostHeaderSSLAdapter

from infra.config import settings


class MinerUClientError(RuntimeError):
    """Base error for MinerU client failures."""


class MinerUConfigError(MinerUClientError):
    """Raised when required MinerU configuration is missing."""


class MinerUHTTPError(MinerUClientError):
    """Raised for transport-level HTTP failures."""

    def __init__(self, status_code: int, message: str):
        super().__init__(f"MinerU HTTP {status_code}: {message}")
        self.status_code = status_code


class MinerUAPIError(MinerUClientError):
    """Raised when MinerU returns a non-zero API code."""

    def __init__(self, code: int | str, message: str, trace_id: str | None = None):
        super().__init__(f"MinerU API error {code}: {message}")
        self.code = code
        self.message = message
        self.trace_id = trace_id


class MinerUTimeoutError(MinerUClientError):
    """Raised when polling exceeds the configured timeout."""


class MinerUDownloadError(MinerUClientError):
    """Raised when result zip download fails after retry budget is exhausted."""

    def __init__(self, zip_url: str, attempts: int, last_error: Exception):
        super().__init__(
            f"MinerU result zip download failed after {attempts} attempts "
            f"from {zip_url}: {last_error}"
        )
        self.zip_url = zip_url
        self.attempts = attempts
        self.last_error = last_error


class _HTTPResponse(Protocol):
    status_code: int
    content: bytes
    text: str

    def json(self) -> dict[str, Any]:
        ...


class _HTTPTransport(Protocol):
    def request(self, method: str, url: str, **kwargs: Any) -> _HTTPResponse:
        ...


@dataclass(frozen=True)
class MinerUParseOptions:
    """Options shared by precise single/batch parsing calls."""

    model_version: str = settings.MINERU_DEFAULT_MODEL_VERSION
    language: str | None = None
    enable_table: bool = settings.MINERU_ENABLE_TABLE
    enable_formula: bool = settings.MINERU_ENABLE_FORMULA
    is_ocr: bool | None = None
    page_ranges: str | None = None
    extra_formats: list[str] = field(default_factory=list)
    no_cache: bool | None = None
    cache_tolerance: int | None = None


@dataclass(frozen=True)
class MinerUUploadFile:
    """One local file request for `/api/v4/file-urls/batch`."""

    name: str
    data_id: str | None = None
    page_ranges: str | None = None
    is_ocr: bool | None = None


@dataclass(frozen=True)
class MinerUUploadBatch:
    batch_id: str
    file_urls: list[str]
    trace_id: str | None = None


@dataclass(frozen=True)
class MinerUTaskCreated:
    task_id: str
    trace_id: str | None = None


@dataclass(frozen=True)
class MinerUTaskResult:
    task_id: str
    state: str
    full_zip_url: str | None = None
    err_msg: str | None = None
    data_id: str | None = None
    extract_progress: dict[str, Any] | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class MinerUBatchExtractResult:
    file_name: str
    state: str
    full_zip_url: str | None = None
    err_msg: str | None = None
    data_id: str | None = None
    extract_progress: dict[str, Any] | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class MinerUBatchResult:
    batch_id: str
    results: list[MinerUBatchExtractResult]
    trace_id: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def is_terminal(self) -> bool:
        return all(item.state in TERMINAL_STATES for item in self.results)

    @property
    def has_failure(self) -> bool:
        return any(item.state == "failed" for item in self.results)


SUPPORTED_LANGUAGES = {
    "ch",
    "ch_server",
    "en",
    "japan",
    "korean",
    "chinese_cht",
    "ta",
    "te",
    "ka",
    "el",
    "th",
    "latin",
}

IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".jp2",
    ".webp",
    ".gif",
    ".bmp",
}

NON_TERMINAL_STATES = {"waiting-file", "pending", "running", "converting"}
TERMINAL_STATES = {"done", "failed"}
_DATA_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_MINERU_CDN_DNS_FALLBACK_HOSTS = {"cdn-mineru.openxlab.org.cn"}
_PUBLIC_DNS_RESOLVE_URL = "https://dns.google/resolve"


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= char <= "\u9fff" for char in text)


def resolve_mineru_language(
    *,
    explicit: str | None = None,
    file_name: str | None = None,
    text_hint: str | None = None,
    configured_mode: str | None = None,
    fallback_language: str | None = None,
) -> str:
    """Resolve internal auto language to a MinerU-supported concrete value."""

    configured = (configured_mode or settings.MINERU_LANGUAGE_MODE or "auto").strip()
    fallback = (fallback_language or settings.MINERU_FALLBACK_LANGUAGE or "ch").strip()
    candidate = (explicit or configured or "auto").strip()

    if candidate and candidate != "auto":
        if candidate not in SUPPORTED_LANGUAGES:
            raise MinerUConfigError(f"Unsupported MinerU language: {candidate}")
        return candidate

    hint = " ".join(part for part in [file_name or "", text_hint or ""] if part)
    if _has_cjk(hint):
        return "ch"
    if hint and all(ord(char) < 128 for char in hint):
        return "en"
    if fallback not in SUPPORTED_LANGUAGES:
        raise MinerUConfigError(f"Unsupported MinerU fallback language: {fallback}")
    return fallback


def resolve_mineru_ocr(
    *,
    explicit: bool | None = None,
    file_name: str | None = None,
    configured_mode: str | None = None,
) -> bool:
    """Resolve OCR strategy without passing the local `auto` sentinel upstream."""

    if explicit is not None:
        return explicit

    mode = (configured_mode or settings.MINERU_OCR_MODE or "auto").strip().lower()
    if mode in {"true", "1", "yes", "on"}:
        return True
    if mode in {"false", "0", "no", "off"}:
        return False
    if mode != "auto":
        raise MinerUConfigError(f"Unsupported MinerU OCR mode: {mode}")

    lower = (file_name or "").lower()
    return any(lower.endswith(ext) for ext in IMAGE_EXTENSIONS)


def validate_data_id(data_id: str | None) -> str | None:
    if data_id is None:
        return None
    if not _DATA_ID_RE.fullmatch(data_id):
        raise MinerUConfigError("MinerU data_id must match [A-Za-z0-9_.-]{1,128}")
    return data_id


class MinerUClient:
    """Synchronous client for MinerU precise v4 APIs."""

    def __init__(
        self,
        *,
        token: str | None = None,
        base_url: str | None = None,
        timeout_seconds: int | None = None,
        poll_interval_seconds: int | None = None,
        transport: _HTTPTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.token = token if token is not None else settings.MINERU_API_TOKEN
        self.base_url = (base_url or settings.MINERU_BASE_URL).rstrip("/")
        self.timeout_seconds = timeout_seconds or settings.MINERU_TIMEOUT_SECONDS
        self.poll_interval_seconds = (
            poll_interval_seconds or settings.MINERU_POLL_INTERVAL_SECONDS
        )
        self.transport = transport or requests.Session()
        self.sleep_fn = sleep_fn

    def _auth_headers(self) -> dict[str, str]:
        if not self.token:
            raise MinerUConfigError("MINERU_API_TOKEN is required for precise API")
        return {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "*/*",
        }

    def _json_request(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        auth: bool = True,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        headers = self._auth_headers() if auth else {"Content-Type": "application/json"}
        response = self.transport.request(
            method,
            url,
            headers=headers,
            json=payload,
            timeout=self.timeout_seconds,
        )
        return self._parse_json_response(response)

    def _parse_json_response(self, response: _HTTPResponse) -> dict[str, Any]:
        if response.status_code < 200 or response.status_code >= 300:
            raise MinerUHTTPError(response.status_code, response.text[:500])

        try:
            payload = response.json()
        except ValueError as exc:
            raise MinerUHTTPError(response.status_code, "Invalid JSON response") from exc

        code = payload.get("code")
        if code not in (0, "0", None):
            raise MinerUAPIError(code, payload.get("msg") or "unknown", payload.get("trace_id"))
        return payload

    def _options_payload(
        self,
        options: MinerUParseOptions | None,
        *,
        file_name: str | None = None,
    ) -> dict[str, Any]:
        opts = options or MinerUParseOptions()
        payload: dict[str, Any] = {
            "model_version": opts.model_version,
            "enable_formula": opts.enable_formula,
            "enable_table": opts.enable_table,
            "language": resolve_mineru_language(
                explicit=opts.language,
                file_name=file_name,
            ),
        }
        if opts.extra_formats:
            payload["extra_formats"] = opts.extra_formats
        if opts.no_cache is not None:
            payload["no_cache"] = opts.no_cache
        if opts.cache_tolerance is not None:
            payload["cache_tolerance"] = opts.cache_tolerance
        return payload

    def create_url_task(
        self,
        *,
        file_url: str,
        file_name: str | None = None,
        data_id: str | None = None,
        options: MinerUParseOptions | None = None,
    ) -> MinerUTaskCreated:
        """Submit one URL to `/api/v4/extract/task`."""

        opts = options or MinerUParseOptions()
        payload = self._options_payload(opts, file_name=file_name)
        payload["url"] = file_url
        payload["is_ocr"] = resolve_mineru_ocr(
            explicit=opts.is_ocr,
            file_name=file_name or file_url,
        )
        if data_id:
            payload["data_id"] = validate_data_id(data_id)
        if opts.page_ranges:
            payload["page_ranges"] = opts.page_ranges

        response = self._json_request("POST", "/api/v4/extract/task", payload=payload)
        task_id = response.get("data", {}).get("task_id")
        if not task_id:
            raise MinerUAPIError("missing_task_id", "MinerU response missing task_id")
        return MinerUTaskCreated(task_id=task_id, trace_id=response.get("trace_id"))

    def get_task_result(self, task_id: str) -> MinerUTaskResult:
        """Fetch one precise parsing task result."""

        response = self._json_request("GET", f"/api/v4/extract/task/{task_id}")
        data = response.get("data") or {}
        return MinerUTaskResult(
            task_id=data.get("task_id") or task_id,
            state=data.get("state") or "unknown",
            full_zip_url=data.get("full_zip_url"),
            err_msg=data.get("err_msg"),
            data_id=data.get("data_id"),
            extract_progress=data.get("extract_progress"),
            raw=data,
        )

    def create_upload_batch(
        self,
        files: Iterable[MinerUUploadFile],
        *,
        options: MinerUParseOptions | None = None,
    ) -> MinerUUploadBatch:
        """Request signed upload URLs through `/api/v4/file-urls/batch`."""

        file_list = list(files)
        if not file_list:
            raise MinerUConfigError("At least one file is required")
        if len(file_list) > 50:
            raise MinerUConfigError("MinerU precise batch upload accepts at most 50 files")

        first_name = file_list[0].name
        opts = options or MinerUParseOptions()
        payload = self._options_payload(opts, file_name=first_name)
        payload["files"] = []
        for item in file_list:
            file_payload: dict[str, Any] = {
                "name": item.name,
                "is_ocr": resolve_mineru_ocr(
                    explicit=item.is_ocr if item.is_ocr is not None else opts.is_ocr,
                    file_name=item.name,
                ),
            }
            if item.data_id:
                file_payload["data_id"] = validate_data_id(item.data_id)
            if item.page_ranges or opts.page_ranges:
                file_payload["page_ranges"] = item.page_ranges or opts.page_ranges
            payload["files"].append(file_payload)

        response = self._json_request("POST", "/api/v4/file-urls/batch", payload=payload)
        data = response.get("data") or {}
        batch_id = data.get("batch_id")
        file_urls = data.get("file_urls") or []
        if not batch_id or not isinstance(file_urls, list):
            raise MinerUAPIError("invalid_batch_response", "MinerU response missing batch_id/file_urls")
        return MinerUUploadBatch(
            batch_id=batch_id,
            file_urls=[str(url) for url in file_urls],
            trace_id=response.get("trace_id"),
        )

    def upload_to_signed_url(self, file_url: str, content: bytes) -> None:
        """PUT local file bytes to MinerU's signed OSS URL without auth headers."""

        response = self.transport.request(
            "PUT",
            file_url,
            data=content,
            timeout=self.timeout_seconds,
        )
        if response.status_code < 200 or response.status_code >= 300:
            raise MinerUHTTPError(response.status_code, response.text[:500])

    def get_batch_results(self, batch_id: str) -> MinerUBatchResult:
        """Fetch precise batch parsing progress/results."""

        response = self._json_request("GET", f"/api/v4/extract-results/batch/{batch_id}")
        data = response.get("data") or {}
        raw_results = data.get("extract_result") or []
        results = [
            MinerUBatchExtractResult(
                file_name=item.get("file_name") or "",
                state=item.get("state") or "unknown",
                full_zip_url=item.get("full_zip_url"),
                err_msg=item.get("err_msg"),
                data_id=item.get("data_id"),
                extract_progress=item.get("extract_progress"),
                raw=item,
            )
            for item in raw_results
        ]
        return MinerUBatchResult(
            batch_id=data.get("batch_id") or batch_id,
            results=results,
            trace_id=response.get("trace_id"),
            raw=data,
        )

    def poll_batch_until_done(
        self,
        batch_id: str,
        *,
        timeout_seconds: int | None = None,
        poll_interval_seconds: int | None = None,
    ) -> MinerUBatchResult:
        """Poll batch results until every file is done/failed or timeout expires."""

        timeout = timeout_seconds if timeout_seconds is not None else self.timeout_seconds
        interval = (
            poll_interval_seconds
            if poll_interval_seconds is not None
            else self.poll_interval_seconds
        )
        deadline = time.monotonic() + timeout
        last_result: MinerUBatchResult | None = None

        while time.monotonic() <= deadline:
            last_result = self.get_batch_results(batch_id)
            if last_result.results and last_result.is_terminal:
                return last_result
            self.sleep_fn(interval)

        raise MinerUTimeoutError(
            f"Timed out waiting for MinerU batch {batch_id}; last={last_result}"
        )

    def download_zip(self, zip_url: str) -> bytes:
        """Download the MinerU result zip from CDN."""

        attempts = max(1, settings.MINERU_DOWNLOAD_RETRIES)
        backoff = max(0.0, settings.MINERU_DOWNLOAD_BACKOFF_SECONDS)
        last_error: Exception | None = None

        for attempt in range(1, attempts + 1):
            try:
                response = self.transport.request(
                    "GET",
                    zip_url,
                    timeout=self.timeout_seconds,
                )
                if response.status_code < 200 or response.status_code >= 300:
                    raise MinerUHTTPError(response.status_code, response.text[:500])
                return response.content
            except (RequestException, MinerUHTTPError) as exc:
                last_error = exc
                if attempt >= attempts:
                    break
                self.sleep_fn(backoff * attempt)

        fallback_result = self._download_zip_with_public_dns_fallback(zip_url)
        if isinstance(fallback_result, bytes):
            return fallback_result
        if fallback_result is not None:
            last_error = fallback_result

        raise MinerUDownloadError(
            zip_url,
            attempts,
            last_error or RuntimeError("unknown download error"),
        )

    def _download_zip_with_public_dns_fallback(
        self,
        zip_url: str,
    ) -> bytes | Exception | None:
        parsed = urlparse(zip_url)
        hostname = parsed.hostname or ""
        if hostname not in _MINERU_CDN_DNS_FALLBACK_HOSTS:
            return None

        try:
            candidate_ips = self._public_dns_a_records(hostname)
        except Exception as exc:
            return exc

        last_error: Exception | None = None
        for ip in candidate_ips:
            try:
                return self._download_zip_via_resolved_ip(zip_url, hostname, ip)
            except Exception as exc:
                last_error = exc
        return last_error

    def _public_dns_a_records(self, hostname: str) -> list[str]:
        session = requests.Session()
        session.trust_env = False
        response = session.get(
            _PUBLIC_DNS_RESOLVE_URL,
            params={"name": hostname, "type": "A"},
            timeout=min(15, self.timeout_seconds),
        )
        if response.status_code < 200 or response.status_code >= 300:
            raise MinerUHTTPError(response.status_code, response.text[:500])
        payload = response.json()
        if payload.get("Status") not in (0, "0", None):
            raise MinerUAPIError(
                payload.get("Status"),
                f"Public DNS failed to resolve {hostname}",
            )

        ips: list[str] = []
        for answer in payload.get("Answer") or []:
            if answer.get("type") != 1:
                continue
            raw_ip = str(answer.get("data") or "").strip()
            try:
                parsed_ip = ip_address(raw_ip)
            except ValueError:
                continue
            if parsed_ip.version == 4:
                ips.append(raw_ip)
        return ips

    def _download_zip_via_resolved_ip(
        self,
        zip_url: str,
        hostname: str,
        resolved_ip: str,
    ) -> bytes:
        parsed = urlparse(zip_url)
        if not parsed.scheme or not parsed.path:
            raise MinerUConfigError(f"Invalid MinerU result zip URL: {zip_url}")

        netloc = resolved_ip
        if parsed.port:
            netloc = f"{resolved_ip}:{parsed.port}"
        resolved_url = urlunparse(parsed._replace(netloc=netloc))

        session = requests.Session()
        session.trust_env = False
        session.mount("https://", HostHeaderSSLAdapter())
        response = session.get(
            resolved_url,
            headers={"Host": hostname},
            timeout=self.timeout_seconds,
        )
        if response.status_code < 200 or response.status_code >= 300:
            raise MinerUHTTPError(response.status_code, response.text[:500])
        return response.content
