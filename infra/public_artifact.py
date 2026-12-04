"""Deterministic browser-safe projection for generated artifact bytes.

Canonical objects remain immutable because workflow reviews and lineage bind
their exact bytes.  Public download routes use this module to derive a safe
view without changing the stored checksum.  Files that need no replacement
are returned byte-for-byte unchanged.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote

from contracts.events import sanitize_public_runtime_identity_tokens_text


MAX_PUBLIC_TEXT_BYTES = 64 * 1024 * 1024
MAX_PUBLIC_ARCHIVE_MEMBERS = 4096
MAX_PUBLIC_ARCHIVE_EXPANDED_BYTES = 64 * 1024 * 1024
MAX_PUBLIC_ARCHIVE_DEPTH = 4

_TEXT_SUFFIXES = frozenset(
    {
        ".bed",
        ".cfg",
        ".conf",
        ".csv",
        ".css",
        ".fa",
        ".faa",
        ".fasta",
        ".ffn",
        ".fna",
        ".frn",
        ".gb",
        ".gbk",
        ".genbank",
        ".gff",
        ".gff3",
        ".gtf",
        ".html",
        ".ini",
        ".js",
        ".json",
        ".jsonl",
        ".log",
        ".md",
        ".py",
        ".sh",
        ".toml",
        ".ts",
        ".tsv",
        ".txt",
        ".vcf",
        ".xml",
        ".yaml",
        ".yml",
    }
)
_TEXT_CONTENT_TYPES = frozenset(
    {
        "application/javascript",
        "application/json",
        "application/ld+json",
        "application/sql",
        "application/toml",
        "application/x-httpd-php",
        "application/x-javascript",
        "application/x-ndjson",
        "application/x-python-code",
        "application/x-sh",
        "application/xml",
        "application/yaml",
        "image/svg+xml",
    }
)
_USER_SUPPLIED_TOOLS = frozenset({"user_upload"})
_ZIP_COMPATIBLE_SUFFIXES = frozenset(
    {
        ".apk",
        ".crx",
        ".docm",
        ".docx",
        ".dotm",
        ".dotx",
        ".egg",
        ".epub",
        ".ipa",
        ".jar",
        ".kmz",
        ".nupkg",
        ".npz",
        ".odp",
        ".ods",
        ".odt",
        ".potm",
        ".potx",
        ".ppam",
        ".ppsm",
        ".ppsx",
        ".pptm",
        ".pptx",
        ".vsdx",
        ".whl",
        ".xlam",
        ".xlsb",
        ".xlsm",
        ".xlsx",
        ".xpi",
        ".zip",
    }
)
_ZIP_COMPATIBLE_CONTENT_TYPES = frozenset(
    {
        "application/java-archive",
        "application/vnd.android.package-archive",
        "application/vnd.google-earth.kmz",
        "application/x-java-archive",
        "application/x-zip",
        "application/x-zip-compressed",
        "application/zip",
    }
)
_ZIP_SIGNATURES = (
    b"PK\x03\x04",  # local file header
    b"PK\x01\x02",  # central directory entry
    b"PK\x05\x05",  # digital signature
    b"PK\x05\x06",  # end of central directory
    b"PK\x06\x06",  # ZIP64 end of central directory
    b"PK\x06\x07",  # ZIP64 end-of-central-directory locator
    b"PK\x06\x08",  # archive extra data record
    b"PK\x07\x08",  # data descriptor
)
_SHA256_RE = re.compile(r"^(?:sha256:)?(?P<digest>[0-9a-f]{64})$", re.IGNORECASE)
_ALPHATOOL_SDK_ROOT_RE = re.compile(
    r"/tmp/aio_alphatool_sdk_[A-Za-z0-9_.-]+/sdk_[A-Za-z0-9_.-]+"
)
_PUBLIC_PYTHON_RUNTIME_PATH_RE = re.compile(
    r"/opt/(?:conda|python[A-Za-z0-9_.-]*)/bin/"
    r"python3(?:\.[0-9]+)*(?![A-Za-z0-9_.-])"
)
_PRIVATE_STORAGE_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/"
    r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/",
    re.IGNORECASE,
)
_RESIDUAL_PRIVATE_PATH_PATTERNS = (
    re.compile(r"/root/workspace/AIO_DNA(?:/|\b)", re.IGNORECASE),
    re.compile(r"/root/\.codex(?:/|\b)", re.IGNORECASE),
    re.compile(r"/home/user(?:/|\b)", re.IGNORECASE),
    re.compile(r"/home/gem(?:/|\b)", re.IGNORECASE),
    re.compile(r"/tmp/aio[A-Za-z0-9_.-]*(?:/|\b)", re.IGNORECASE),
    re.compile(r"/opt/conda(?:/|\b)", re.IGNORECASE),
    re.compile(r"/opt/python[A-Za-z0-9_.-]*(?:/|\b)", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9])/app(?:/|\b)", re.IGNORECASE),
    _PRIVATE_STORAGE_PREFIX_RE,
)
_RAW_RUNTIME_FAILURE_PATTERNS = (
    re.compile(r"Traceback \(most recent call last\):", re.IGNORECASE),
    re.compile(r"unresolvable_trusted_vector_review_reference", re.IGNORECASE),
    re.compile(
        r"^(?:RuntimeError|ValueError|TypeError|AssertionError|Exception):\s+\S",
        re.IGNORECASE | re.MULTILINE,
    ),
)
_CREDENTIAL_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?<![A-Z0-9])AKIA[A-Z0-9]{16}(?![A-Z0-9])"),
    re.compile(r"(?<![A-Za-z0-9])LTAI[A-Za-z0-9]{12,}(?![A-Za-z0-9])"),
    re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"(?<![A-Za-z0-9_])ghp_[A-Za-z0-9]{30,}(?![A-Za-z0-9])"),
    re.compile(
        r"(?i)authorization[\"']?\s*[:=]\s*[\"']?bearer\s+"
        r"[A-Za-z0-9._~+/-]{16,}"
    ),
    re.compile(
        r"(?i)(?<![A-Za-z0-9])(?:api[_-]?key|access[_-]?token|"
        r"secret[_-]?key|client[_-]?secret)[\"']?\s*[:=]\s*[\"']?"
        r"[A-Za-z0-9._~+/=-]{16,}"
    ),
)
_JWT_CREDENTIAL_RE = re.compile(
    r"(?<![A-Za-z0-9_-])"
    r"eyJ[A-Za-z0-9_-]{5,}\.eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{16,}"
    r"(?![A-Za-z0-9_-])"
)
_DATABASE_CREDENTIAL_URL_RE = re.compile(
    r"(?i)(?:postgres(?:ql)?|mysql(?:\+[A-Za-z0-9_.-]+)?|mariadb|"
    r"mongodb(?:\+srv)?|redis|rediss|amqp|amqps|mssql|oracle)://"
    r"(?P<username>[^\s:/@'\"]+):(?P<password>[^\s/@'\"]+)@"
)
_PEM_PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN (?P<label>(?:(?:RSA|EC|DSA|OPENSSH|ENCRYPTED) )?PRIVATE KEY)-----"
    r"(?P<body>.*?)"
    r"-----END (?P=label)-----",
    re.IGNORECASE | re.DOTALL,
)
_STRUCTURED_CREDENTIAL_FIELDS = frozenset(
    {
        "access_token",
        "api_key",
        "authorization",
        "aws_access_key_id",
        "aws_secret_access_key",
        "aws_session_token",
        "client_secret",
        "password",
        "passwd",
        "pwd",
        "refresh_token",
        "secret_access_key",
        "secret_key",
        "session_token",
    }
)
_STRUCTURED_CREDENTIAL_SUFFIXES = (
    "_access_token",
    "_api_key",
    "_client_secret",
    "_password",
    "_refresh_token",
    "_secret_access_key",
    "_secret_key",
)
_GENERIC_TOKEN_FIELDS = frozenset({"token"})
_DATABASE_URL_FIELDS = frozenset(
    {
        "database_url",
        "db_url",
        "sqlalchemy_database_uri",
        "sqlalchemy_url",
    }
)
_STRUCTURED_FAILURE_FIELDS = frozenset(
    {
        "error",
        "error_class",
        "error_type",
        "exception",
        "exception_class",
        "exception_type",
        "failure",
        "failure_reason",
        "fatal",
        "fatal_error",
        "stack_trace",
        "stacktrace",
        "stderr",
        "traceback",
    }
)
_STRUCTURED_FAILURE_MESSAGE_FIELDS = frozenset(
    {"detail", "message", "reason", "result_summary", "status_message"}
)
_STRUCTURED_DOCUMENTATION_FIELDS = frozenset(
    {
        "documented_exceptions",
        "documentation",
        "docs",
        "example",
        "examples",
        "exceptions",
        "raises",
    }
)
_EXCEPTION_CLASS_RE = re.compile(
    r"\b[A-Z][A-Za-z0-9_]*(?:Error|Exception)\b"
)
_EXCEPTION_OUTPUT_RE = re.compile(
    r"^\s*[A-Z][A-Za-z0-9_]*(?:Error|Exception)(?::\s*\S|\s*$)"
)
_SAFE_SECRET_PLACEHOLDERS = frozenset(
    {
        "",
        "none",
        "not_set",
        "null",
        "redacted",
        "replace_me",
        "replace_with_token",
        "unset",
        "unknown",
        "your_password",
        "your_token",
        "your_token_here",
    }
)
_CREDENTIAL_ASSIGNMENT_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(?P<key>"
    r"aws_access_key_id|aws_secret_access_key|secret_access_key|"
    r"aws_session_token|session_token|"
    r"api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|"
    r"(?:[A-Za-z0-9]+[_-])?password|passwd|pwd|"
    r"(?:[A-Za-z0-9]+[_-])*token|"
    r"(?:[A-Za-z0-9]+[_-])*database[_-]?url|db[_-]?url|"
    r"sqlalchemy[_-]?(?:database[_-]?)?(?:uri|url)"
    r")[\s'\"`]*[:=][\s'\"`]*(?P<value>[^\s,;}}\]]+)"
)
_MAX_STRUCTURED_AUDIT_NODES = 100_000

# Keep the structured-artifact audit deliberately independent from the event
# sanitizer.  The latter is allowed to preserve scientific ``provider`` and
# ``model`` fields, while this scanner must still notice a reasoning-service
# identity after JSON decoding (including values hidden behind ``\uXXXX`` or
# escaped slash sequences).  These are intentionally the same high-confidence
# families used by the public event contract; unknown identities in explicit
# runtime metadata fields are handled key-wise below.
_KNOWN_RUNTIME_IDENTITY_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"qwen(?:[-_.]?[A-Za-z0-9]+)*|"
    r"glm(?:[-_.]?[A-Za-z0-9]+)*|"
    r"deepseek(?:[-_.]?[A-Za-z0-9]+)*|"
    r"gpt(?:[-_.]?[0-9][A-Za-z0-9_.-]*)?|"
    r"claude(?:[-_.]?[A-Za-z0-9]+)*|"
    r"gemini(?:[-_.]?[A-Za-z0-9]+)*|"
    r"llama(?:[-_.]?[0-9][A-Za-z0-9_.-]*)?|"
    r"mistral(?:[-_.]?[A-Za-z0-9]+)*|"
    r"mixtral(?:[-_.]?[A-Za-z0-9]+)*|"
    r"moonshot(?:[-_.]?[A-Za-z0-9]+)*|"
    r"minimax(?:[-_.]?[A-Za-z0-9]+)*|"
    r"doubao(?:[-_.]?[A-Za-z0-9]+)*|"
    r"ernie(?:[-_.]?[A-Za-z0-9]+)*|"
    r"grok(?:[-_.]?[A-Za-z0-9]+)*|"
    r"openai|anthropic|dashscope|aliyuncs"
    r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_RUNTIME_IDENTITY_ASSIGNMENT_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:llm|runtime|reasoning)[ _.-]*"
    r"(?:model|provider|deployment|base[ _.-]*url)"
    r"[\s'\"`]*[:=][\s'\"`]*"
    r"(?!(?:\[?runtime identity redacted\]?|redacted|none|null|unknown)\b)"
    r"[A-Za-z0-9][A-Za-z0-9_.:/-]{2,}",
    re.IGNORECASE,
)
_STRUCTURED_RUNTIME_IDENTITY_FIELDS = frozenset(
    {
        "llm_model",
        "llm_model_id",
        "llm_provider",
        "llm_provider_id",
        "reasoning_model",
        "reasoning_model_id",
        "reasoning_provider",
        "reasoning_provider_id",
        "runtime_model",
        "runtime_model_id",
        "runtime_provider",
        "runtime_provider_id",
    }
)
_STRUCTURED_RUNTIME_CONTEXT_FIELDS = frozenset(
    {"llm", "reasoning", "runtime", "runtime_metadata", "runtime_identity"}
)
_SAFE_RUNTIME_IDENTITY_VALUES = frozenset(
    {
        "",
        "none",
        "null",
        "not_set",
        "reasoning_service",
        "redacted",
        "runtime_identity_redacted",
        "runtime_metadata_redacted",
        "unknown",
        "unset",
    }
)


class PublicArtifactProjectionError(ValueError):
    """Canonical bytes cannot be exposed through a safe public projection."""


@dataclass(frozen=True)
class PublicArtifactProjection:
    """Exact public bytes and their independently derived metadata."""

    content: bytes
    checksum: str
    size_bytes: int
    changed: bool


def normalize_sha256(value: Any) -> str | None:
    """Normalize a supported SHA-256 representation to ``sha256:<digest>``."""

    match = _SHA256_RE.fullmatch(str(value or "").strip())
    if match is None:
        return None
    return "sha256:" + match.group("digest").lower()


def sha256_bytes(content: bytes) -> str:
    return "sha256:" + hashlib.sha256(content).hexdigest()


def is_public_artifact_key(relative_key: str) -> bool:
    """Return whether a workspace key is a deliberate public file.

    Python bytecode is an execution cache, not a deliverable.  Besides being
    unusable to browser users it embeds the private compilation source path.
    """

    normalized = str(relative_key or "").replace("\\", "/").lstrip("/")
    path = PurePosixPath(normalized)
    return bool(
        normalized
        and not path.is_absolute()
        and ".." not in path.parts
        and "__pycache__" not in path.parts
        and path.suffix.lower() not in {".pyc", ".pyo"}
    )


def is_text_artifact(file_name: str, content_type: str | None = None) -> bool:
    suffix = PurePosixPath(str(file_name or "")).suffix.lower()
    media_type = str(content_type or "").split(";", 1)[0].strip().lower()
    return bool(
        suffix in _TEXT_SUFFIXES
        or media_type.startswith("text/")
        or media_type in _TEXT_CONTENT_TYPES
        or media_type.endswith("+json")
        or media_type.endswith("+xml")
    )


def is_user_supplied_artifact(
    *,
    source_tool: str | None = None,
    relative_key: str | None = None,
) -> bool:
    """Return whether immutable provenance identifies a genuine user upload.

    A storage path is placement, not provenance.  Generated artifacts can be
    written below ``uploads/`` and must still be projected or rejected.  Keep
    ``relative_key`` in the signature for callers that already pass it, but do
    not use it as an authorization signal.
    """

    del relative_key
    return str(source_tool or "").strip().lower() in _USER_SUPPLIED_TOOLS


def is_zip_compatible_artifact(
    file_name: str,
    content_type: str | None = None,
) -> bool:
    """Return whether artifact metadata declares a ZIP-compatible container."""

    suffix = PurePosixPath(str(file_name or "")).suffix.lower()
    media_type = str(content_type or "").split(";", 1)[0].strip().lower()
    return bool(
        suffix in _ZIP_COMPATIBLE_SUFFIXES
        or media_type in _ZIP_COMPATIBLE_CONTENT_TYPES
        or media_type.endswith("+zip")
        or media_type.startswith("application/vnd.openxmlformats-officedocument.")
        or media_type.startswith("application/vnd.oasis.opendocument.")
    )


def contains_zip_signature(content: bytes) -> bool:
    """Detect ZIP/ZIP64/SFX evidence anywhere in a payload."""

    payload = bytes(content)
    return any(signature in payload for signature in _ZIP_SIGNATURES)


def is_safe_zip_member_name(value: str) -> bool:
    """Reject absolute, traversal, drive-qualified, and NUL ZIP member paths."""

    raw = str(value or "")
    if not raw or "\x00" in raw:
        return False
    normalized = raw.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:/", normalized):
        return False
    path = PurePosixPath(normalized)
    return bool(
        not path.is_absolute()
        and all(part not in {"", ".", ".."} for part in path.parts)
    )


def decoded_public_text_views(content: bytes) -> tuple[str, ...]:
    """Return UTF-8 plus plausible UTF-16/32 views for leak auditing.

    UTF-16LE without a BOM is also valid byte-wise UTF-8 because its NUL bytes
    decode successfully.  Auditing only the UTF-8 view therefore misses paths
    and credentials hidden behind the interleaved NULs.
    """

    payload = bytes(content)
    views = [payload.decode("utf-8", errors="replace")]
    bom = payload.startswith(
        (b"\xff\xfe", b"\xfe\xff", b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")
    )
    if not bom:
        zero_count = payload.count(b"\x00")
        # A handful of NULs in a binary payload is not enough evidence to
        # spend memory decoding several alternate Unicode representations.
        # UTF-16/32 text has a sustained NUL cadence for ordinary text.
        if zero_count < 2 or zero_count * 20 < max(1, len(payload)):
            return tuple(views)

    if not payload:
        return tuple(views)

    encodings: list[str] = []
    if payload.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        encodings.append("utf-32")
    if payload.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings.append("utf-16")
    if len(payload) % 2 == 0:
        encodings.extend(("utf-16-le", "utf-16-be"))
    if len(payload) % 4 == 0:
        encodings.extend(("utf-32-le", "utf-32-be"))

    for encoding in dict.fromkeys(encodings):
        try:
            decoded = payload.decode(encoding)
        except UnicodeDecodeError:
            continue
        if decoded not in views:
            views.append(decoded)
    return tuple(views)


def _normalized_structured_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip(
        "_"
    )


def _secret_value_is_exposed(value: Any) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, str):
        stripped = value.strip()
        normalized = _normalized_structured_key(stripped.strip("[]<>*"))
        if normalized in _SAFE_SECRET_PLACEHOLDERS:
            return False
        if re.fullmatch(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}", stripped):
            return False
        return bool(stripped)
    if isinstance(value, (list, tuple, dict, set)):
        return bool(value)
    return True


def _generic_token_value_is_exposed(value: Any) -> bool:
    """Recognize credential-shaped generic tokens without flagging domain labels."""

    if not isinstance(value, str) or not _secret_value_is_exposed(value):
        return False
    stripped = value.strip().strip("'\"`")
    if _JWT_CREDENTIAL_RE.fullmatch(stripped):
        return True
    if any(pattern.fullmatch(stripped) for pattern in _CREDENTIAL_PATTERNS[:5]):
        return True
    if len(stripped) < 24 or re.fullmatch(r"[A-Za-z0-9._~+/=-]+", stripped) is None:
        return False
    # Ordinary scientific/domain tokens are frequently alphabetic labels or
    # biological sequences. Require mixed credential-like character classes
    # before treating a generic ``*_token`` field as secret material.
    return bool(
        re.search(r"[A-Za-z]", stripped)
        and (
            re.search(r"[0-9]", stripped)
            or re.search(r"[._~+/=-]", stripped)
        )
    )


def _is_generic_token_field(value: str) -> bool:
    return bool(value in _GENERIC_TOKEN_FIELDS or value.endswith("_token"))


def _is_database_url_field(value: str) -> bool:
    return bool(value in _DATABASE_URL_FIELDS or value.endswith("_database_url"))


def _database_url_credentials_are_exposed(value: str) -> bool:
    for match in _DATABASE_CREDENTIAL_URL_RE.finditer(str(value or "")):
        password = unquote(match.group("password")).strip("'\"`[]<>*")
        normalized = _normalized_structured_key(password)
        if normalized in {
            *_SAFE_SECRET_PLACEHOLDERS,
            "db_password",
            "example_password",
            "password",
            "password_here",
        }:
            continue
        if re.fullmatch(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}", password):
            continue
        if password:
            return True
    return False


def _pem_private_key_is_exposed(value: str) -> bool:
    for match in _PEM_PRIVATE_KEY_BLOCK_RE.finditer(str(value or "")):
        compact_body = re.sub(
            r"\s+|\\r|\\n|\\t",
            "",
            match.group("body"),
        )
        # Header-only documentation and explicit placeholders are not keys.
        if len(compact_body) < 32:
            continue
        if re.fullmatch(r"[A-Za-z0-9+/=]+", compact_body):
            return True
    return False


def _structured_credential_value_is_exposed(key: str, value: Any) -> bool:
    if _is_structured_credential_field(key):
        return _secret_value_is_exposed(value)
    if _is_database_url_field(key):
        return isinstance(value, str) and _database_url_credentials_are_exposed(value)
    if _is_generic_token_field(key):
        return _generic_token_value_is_exposed(value)
    return False


def _credential_assignment_is_exposed(value: str) -> bool:
    for match in _CREDENTIAL_ASSIGNMENT_RE.finditer(value):
        key = _normalized_structured_key(match.group("key"))
        candidate = match.group("value").strip("'\"`")
        if _structured_credential_value_is_exposed(key, candidate):
            return True
    return _database_url_credentials_are_exposed(value)


def _is_structured_credential_field(value: str) -> bool:
    return bool(
        value in _STRUCTURED_CREDENTIAL_FIELDS
        or value.endswith(_STRUCTURED_CREDENTIAL_SUFFIXES)
    )


def _contains_direct_public_credential_material(value: str) -> bool:
    """Check non-structured text without recursively parsing JSON.

    ``structured_public_text_findings`` calls this helper while walking parsed
    values.  Keeping the direct checks separate prevents the structured and
    unstructured paths from recursing into one another.
    """

    text = str(value or "")
    if any(pattern.search(text) for pattern in _CREDENTIAL_PATTERNS):
        return True
    if _JWT_CREDENTIAL_RE.search(text):
        return True
    if _pem_private_key_is_exposed(text):
        return True
    return _credential_assignment_is_exposed(text)


def contains_public_credential_material(value: str) -> bool:
    """Return whether public text contains high-confidence credential material.

    This shared predicate is used by both the browser projection and the paper
    release scanner so a credential class cannot be blocked on one surface but
    silently accepted by the other.
    """

    text = str(value or "")
    if _contains_direct_public_credential_material(text):
        return True
    return "credential-like material" in structured_public_text_findings(text)


def _structured_json_values(value: str) -> list[Any]:
    stripped = value.strip()
    if not stripped:
        return []
    try:
        return [json.loads(stripped)]
    except (json.JSONDecodeError, RecursionError):
        pass

    # Generated logs and result streams often use JSON Lines.  Only attempt
    # line parsing when every non-empty line is independently structured.
    lines = [line.strip() for line in value.splitlines() if line.strip()]
    if len(lines) <= 1 or len(lines) > 4096:
        return []
    parsed: list[Any] = []
    for line in lines:
        try:
            parsed.append(json.loads(line))
        except (json.JSONDecodeError, RecursionError):
            return []
    return parsed


def _structured_runtime_value_is_exposed(value: Any) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, str):
        normalized = _normalized_structured_key(value.strip().strip("[]<>*"))
        return normalized not in _SAFE_RUNTIME_IDENTITY_VALUES and bool(value.strip())
    if isinstance(value, (dict, list, tuple, set)):
        return bool(value)
    return True


def _contains_direct_public_runtime_identity(value: str) -> bool:
    """Detect runtime identity in one decoded, non-structured string."""

    text = str(value or "")
    return bool(
        _KNOWN_RUNTIME_IDENTITY_RE.search(text)
        or _RUNTIME_IDENTITY_ASSIGNMENT_RE.search(text)
    )


def _structured_string_findings(value: str) -> set[str]:
    """Audit one already-decoded JSON string value.

    JSON escaping is intentionally absent from this function's input: callers
    pass values emitted by ``json.loads``.  That makes ``\\/home`` and
    ``\\u002Fhome`` indistinguishable from their literal counterparts and
    closes the exact bypass where the raw serialized bytes evaded regexes.
    """

    text = str(value or "")
    findings: set[str] = set()
    if any(pattern.search(text) for pattern in _RESIDUAL_PRIVATE_PATH_PATTERNS):
        findings.add("unmapped private runtime path")
    if _contains_direct_public_credential_material(text):
        findings.add("credential-like material")
    if _contains_direct_public_runtime_identity(text):
        findings.add("runtime identity")
    return findings


def structured_public_text_findings(value: str) -> frozenset[str]:
    """Classify high-confidence secrets and raw failures in JSON/JSONL.

    Detection is key-aware so ordinary scientific values such as
    ``{"error": 0.05}`` and domain model fields remain valid.  Documentation
    fields such as ``raises`` are likewise not treated as runtime output.
    """

    findings: set[str] = set()
    stack = [(item, False, False, False) for item in _structured_json_values(value)]
    visited = 0
    while stack:
        current, failure_context, documentation_context, runtime_context = stack.pop()
        visited += 1
        if visited > _MAX_STRUCTURED_AUDIT_NODES:
            findings.add("raw runtime failure details")
            break
        if isinstance(current, dict):
            for key, item in current.items():
                normalized_key = _normalized_structured_key(key)
                # Keys can themselves be escaped (for example
                # ``runtime_\\u006Dodel``), so inspect their decoded spelling
                # as well.  This does not expose the key in any finding.
                findings.update(_structured_string_findings(str(key)))
                if _structured_credential_value_is_exposed(normalized_key, item):
                    findings.add("credential-like material")
                rendered = item if isinstance(item, str) else ""
                findings.update(_structured_string_findings(rendered))
                item_runtime_context = bool(
                    runtime_context
                    or normalized_key in _STRUCTURED_RUNTIME_CONTEXT_FIELDS
                )
                if (
                    normalized_key in _STRUCTURED_RUNTIME_IDENTITY_FIELDS
                    and _structured_runtime_value_is_exposed(item)
                ):
                    findings.add("runtime identity")
                if (
                    normalized_key in {"model", "model_id", "model_name", "provider"}
                    and runtime_context
                    and _structured_runtime_value_is_exposed(item)
                ):
                    findings.add("runtime identity")
                item_documentation_context = bool(
                    documentation_context
                    or normalized_key in _STRUCTURED_DOCUMENTATION_FIELDS
                )
                item_failure_context = bool(
                    failure_context
                    or normalized_key in _STRUCTURED_FAILURE_FIELDS
                )
                if (
                    not item_documentation_context
                    and rendered
                    and _credential_assignment_is_exposed(rendered)
                ):
                    findings.add("credential-like material")
                if not item_documentation_context and item_failure_context and (
                    _EXCEPTION_CLASS_RE.search(rendered)
                    or _RAW_RUNTIME_FAILURE_PATTERNS[0].search(rendered)
                ):
                    findings.add("raw runtime failure details")
                if (
                    not item_documentation_context
                    and normalized_key in _STRUCTURED_FAILURE_MESSAGE_FIELDS
                    and _EXCEPTION_OUTPUT_RE.search(rendered)
                ):
                    findings.add("raw runtime failure details")
                if (
                    not item_documentation_context
                    and (
                        _EXCEPTION_CLASS_RE.fullmatch(rendered.strip())
                        or _EXCEPTION_OUTPUT_RE.search(rendered)
                    )
                ):
                    findings.add("raw runtime failure details")
                if (
                    not item_documentation_context
                    and failure_context
                    and _EXCEPTION_CLASS_RE.fullmatch(str(key).strip())
                    and item not in (
                        None,
                        "",
                        False,
                    )
                ):
                    findings.add("raw runtime failure details")
                if isinstance(item, (dict, list)):
                    stack.append(
                        (
                            item,
                            item_failure_context,
                            item_documentation_context,
                            item_runtime_context,
                        )
                    )
                elif isinstance(item, str) and item.lstrip().startswith(("{", "[")):
                    # A few generated JSON documents contain a JSON object as a
                    # string field.  Walk that second layer too, but only for
                    # object/array-looking strings to avoid turning ordinary
                    # scalar values into an unbounded parse tree.
                    nested_values = _structured_json_values(item)
                    stack.extend(
                        (
                            nested,
                            item_failure_context,
                            item_documentation_context,
                            item_runtime_context,
                        )
                        for nested in nested_values
                    )
        elif isinstance(current, list):
            stack.extend(
                (item, failure_context, documentation_context, runtime_context)
                for item in current
            )
        elif isinstance(current, str):
            # Lists and top-level JSON strings do not pass through the dict
            # branch above.  Audit them with exactly the same decoded-string
            # predicate so ``["\\u002Fhome..."]`` and ``"ghp_\\u0031..."``
            # cannot bypass the shared scanner.
            findings.update(_structured_string_findings(current))
            if not documentation_context and (
                _EXCEPTION_CLASS_RE.fullmatch(current.strip())
                or _EXCEPTION_OUTPUT_RE.search(current)
            ):
                findings.add("raw runtime failure details")
    return frozenset(findings)


def requires_public_projection(
    *,
    file_name: str,
    content_type: str | None = None,
    source_tool: str | None = None,
    relative_key: str | None = None,
) -> bool:
    return bool(
        is_text_artifact(file_name, content_type)
        and not is_user_supplied_artifact(
            source_tool=source_tool,
            relative_key=relative_key,
        )
    )


def _project_known_paths(
    value: str,
    *,
    private_storage_prefix: str | None,
) -> str:
    result = value
    if private_storage_prefix:
        prefix = str(private_storage_prefix).replace("\\", "/").strip("/")
        if prefix:
            result = result.replace(prefix + "/", "")
    result = result.replace("/root/workspace/AIO_DNA/", "")
    result = re.sub(
        r"/root/workspace/AIO_DNA(?=$|[\s'\"`),;:\]}}])",
        ".",
        result,
    )
    result = result.replace("/home/user/bucket/", "")
    result = result.replace("/home/gem/bucket/", "")
    result = result.replace("/home/user/skills/", "skills/")
    result = result.replace("/home/user/capability/", "skills/")
    result = result.replace("/home/user/workspace/", "")
    for private_root, public_root in (
        ("/home/user/bucket", "."),
        ("/home/user/skills", "skills"),
        ("/home/user/capability", "skills"),
        ("/home/user/workspace", "."),
        ("/home/gem/bucket", "."),
    ):
        result = re.sub(
            rf"{re.escape(private_root)}(?=$|[\s'\"`),;:\]}}])",
            public_root,
            result,
        )
    result = re.sub(
        r"/home/user/workspace(?=$|[\s'\"`),;:\]}}])",
        ".",
        result,
    )
    result = _ALPHATOOL_SDK_ROOT_RE.sub("offline_sdk", result)
    result = _PUBLIC_PYTHON_RUNTIME_PATH_RE.sub("python3", result)
    return result


def _unsafe_public_reason(
    value: str,
    *,
    include_runtime_identity: bool = True,
) -> str | None:
    if any(pattern.search(value) for pattern in _RESIDUAL_PRIVATE_PATH_PATTERNS):
        return "unmapped private runtime path"
    if contains_public_credential_material(value):
        return "credential-like material"
    structured_findings = structured_public_text_findings(value)
    if include_runtime_identity and (
        _contains_direct_public_runtime_identity(value)
        or "runtime identity" in structured_findings
    ):
        return "runtime model/provider identity"
    if "unmapped private runtime path" in structured_findings:
        return "unmapped private runtime path"
    if any(pattern.search(value) for pattern in _RAW_RUNTIME_FAILURE_PATTERNS):
        return "raw runtime failure details"
    if "raw runtime failure details" in structured_findings:
        return "raw runtime failure details"
    return None


def _unsafe_public_bytes_reason(content: bytes) -> str | None:
    for view in decoded_public_text_views(content):
        reason = _unsafe_public_reason(view)
        if reason:
            return reason
    return None


def _audit_archive_content(
    content: bytes,
    *,
    depth: int,
    budget: dict[str, int],
    archive_expected: bool = False,
) -> None:
    """Recursively audit ZIP-compatible members under one shared safe budget."""

    source = io.BytesIO(content)
    if not zipfile.is_zipfile(source):
        if archive_expected or contains_zip_signature(content):
            raise PublicArtifactProjectionError(
                "generated archive could not be completely audited"
            )
        return
    if depth >= MAX_PUBLIC_ARCHIVE_DEPTH:
        raise PublicArtifactProjectionError("generated archive nesting is too deep")
    source.seek(0)
    try:
        with zipfile.ZipFile(source) as handle:
            members = handle.infolist()
            budget["members"] += len(members)
            if budget["members"] > MAX_PUBLIC_ARCHIVE_MEMBERS:
                raise PublicArtifactProjectionError(
                    "generated archive exceeds member audit limit"
                )
            for member in members:
                if not is_safe_zip_member_name(member.filename):
                    raise PublicArtifactProjectionError(
                        "generated archive contains an unsafe member path"
                    )
                name_reason = _unsafe_public_reason(member.filename)
                if name_reason:
                    raise PublicArtifactProjectionError(name_reason)
                if member.is_dir():
                    continue
                if member.flag_bits & 0x1:
                    raise PublicArtifactProjectionError(
                        "generated archive contains an encrypted member"
                    )
                budget["expanded"] += int(member.file_size)
                if budget["expanded"] > MAX_PUBLIC_ARCHIVE_EXPANDED_BYTES:
                    raise PublicArtifactProjectionError(
                        "generated archive exceeds expanded-byte audit limit"
                    )
                member_content = handle.read(member)
                if len(member_content) != int(member.file_size):
                    raise PublicArtifactProjectionError(
                        "generated archive member could not be completely read"
                    )
                member_reason = _unsafe_public_bytes_reason(member_content)
                if member_reason:
                    raise PublicArtifactProjectionError(member_reason)
                _audit_archive_content(
                    member_content,
                    depth=depth + 1,
                    budget=budget,
                    archive_expected=is_zip_compatible_artifact(member.filename),
                )
    except PublicArtifactProjectionError:
        raise
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
        raise PublicArtifactProjectionError(
            "generated archive could not be completely audited"
        ) from exc


def _audit_binary_or_archive(
    content: bytes,
    *,
    file_name: str = "",
    content_type: str | None = None,
) -> None:
    """Fail closed on private material hidden in generated binary containers."""

    outer_reason = _unsafe_public_bytes_reason(content)
    if outer_reason:
        raise PublicArtifactProjectionError(outer_reason)
    _audit_archive_content(
        content,
        depth=0,
        budget={"members": 0, "expanded": 0},
        archive_expected=is_zip_compatible_artifact(file_name, content_type),
    )


def project_public_artifact_bytes(
    canonical_content: bytes,
    *,
    file_name: str,
    content_type: str | None = None,
    source_tool: str | None = None,
    relative_key: str | None = None,
    private_storage_prefix: str | None = None,
) -> PublicArtifactProjection:
    """Return a deterministic public view while preserving canonical bytes.

    User-supplied and non-text files are never rewritten.  Generated text is
    decoded strictly, mapped only for known runtime roots, sanitized for private
    reasoning-service identity, and rejected if a private root remains.  If no
    substitution is needed, the original ``bytes`` object is retained exactly.
    """

    content = bytes(canonical_content)
    user_supplied = is_user_supplied_artifact(
        source_tool=source_tool,
        relative_key=relative_key,
    )
    if user_supplied:
        return PublicArtifactProjection(
            content=content,
            checksum=sha256_bytes(content),
            size_bytes=len(content),
            changed=False,
        )

    archive_candidate = bool(
        is_zip_compatible_artifact(file_name, content_type)
        or contains_zip_signature(content)
        or zipfile.is_zipfile(io.BytesIO(content))
    )
    if archive_candidate:
        _audit_binary_or_archive(
            content,
            file_name=file_name,
            content_type=content_type,
        )
        return PublicArtifactProjection(
            content=content,
            checksum=sha256_bytes(content),
            size_bytes=len(content),
            changed=False,
        )

    if not requires_public_projection(
        file_name=file_name,
        content_type=content_type,
        source_tool=source_tool,
        relative_key=relative_key,
    ):
        _audit_binary_or_archive(
            content,
            file_name=file_name,
            content_type=content_type,
        )
        return PublicArtifactProjection(
            content=content,
            checksum=sha256_bytes(content),
            size_bytes=len(content),
            changed=False,
        )
    if len(content) > MAX_PUBLIC_TEXT_BYTES:
        raise PublicArtifactProjectionError("generated text artifact is too large")
    alternate_views = decoded_public_text_views(content)[1:]
    for alternate_view in alternate_views:
        alternate_reason = _unsafe_public_reason(alternate_view)
        if alternate_reason:
            raise PublicArtifactProjectionError(alternate_reason)
    if b"\x00" in content:
        raise PublicArtifactProjectionError(
            "generated text artifact is not valid UTF-8 text"
        )
    try:
        canonical_text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PublicArtifactProjectionError(
            "generated text artifact is not valid UTF-8"
        ) from exc

    projected_text = _project_known_paths(
        canonical_text,
        private_storage_prefix=private_storage_prefix,
    )
    # Only the explicit roots above are allowed to be projected.  Artifact
    # sanitization deliberately does not interpret ordinary domain fields such
    # as ``robot.model`` as runtime metadata.
    # Known runtime tokens in ordinary (non-escaped) JSON can be safely
    # replaced by the text sanitizer below.  Keep that compatibility while
    # still auditing decoded structured values.  The post-sanitize pass uses
    # the strict mode; an escaped identity that the text sanitizer cannot
    # rewrite therefore fails closed instead of leaking through unchanged.
    pre_sanitize_reason = _unsafe_public_reason(
        projected_text,
        include_runtime_identity=False,
    )
    if pre_sanitize_reason:
        raise PublicArtifactProjectionError(pre_sanitize_reason)
    sanitized = sanitize_public_runtime_identity_tokens_text(projected_text)
    if not isinstance(sanitized, str):
        raise PublicArtifactProjectionError("public text sanitizer returned invalid data")
    reason = _unsafe_public_reason(sanitized)
    if reason:
        raise PublicArtifactProjectionError(reason)

    changed = sanitized != canonical_text
    projected_content = sanitized.encode("utf-8") if changed else content
    return PublicArtifactProjection(
        content=projected_content,
        checksum=sha256_bytes(projected_content),
        size_bytes=len(projected_content),
        changed=changed,
    )
