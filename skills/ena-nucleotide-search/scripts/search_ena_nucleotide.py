#!/usr/bin/env python3
"""Search EBI ENA (European Nucleotide Archive) for sequence-bearing candidates.

ENA is the European INSDC partner: it mirrors the same nucleotide/CDS records as
GenBank (NCBI Nucleotide), served from independent EBI infrastructure. Use this
as a drop-in alternative/fallback when NCBI E-utilities are unavailable (e.g. the
sandbox egress IP is blocked by NCBI's abuse page). Output contract matches
`search_ncbi_nucleotide.py` so `resolve_multisource_identity.py` can consume it
identically (provider="ena", source_database="EBI ENA").

Endpoints (no key required):
- Portal search : https://www.ebi.ac.uk/ena/portal/api/search
- EBI Search    : https://www.ebi.ac.uk/ebisearch/ws/rest/embl
- EMBL fetch    : https://www.ebi.ac.uk/ena/browser/api/embl/{accession}
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


_REPO_ROOT = Path(__file__).resolve().parents[3]
if (_REPO_ROOT / "contracts").is_dir() and str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from contracts.sequence_discovery import TargetIntentV1, derive_target_intent
from contracts.sequence_identity import extract_insdc_location


PORTAL_SEARCH = "https://www.ebi.ac.uk/ena/portal/api/search"
EBI_SEARCH_BASE = "https://www.ebi.ac.uk/ebisearch/ws/rest"
FASTA_BASE = "https://www.ebi.ac.uk/ena/browser/api/fasta"
EMBL_BASE = "https://www.ebi.ac.uk/ena/browser/api/embl"
SUMMARY_BASE = "https://www.ebi.ac.uk/ena/browser/api/summary"
USER_AGENT = "AIO-DNA/1.0 (ena-nucleotide-search)"
DEFAULT_HTTP_RETRIES = 2
DEFAULT_HTTP_TIMEOUT_SECONDS = 20
DEFAULT_FETCH_LIMIT = 5
# These are total attempts, not retries after the initial request. Keep the
# sequence-fetch default independent so metadata recovery cannot multiply it.
METADATA_SEARCH_RETRIES = 3
METADATA_SEARCH_TIMEOUT_SECONDS = 15
TAXONOMY_LOOKUP_TIMEOUT_SECONDS = 8
# EBI is generous but we stay polite; shared cross-process floor like the NCBI
# skill so concurrent sandbox calls never hammer the endpoint.
_RATE_BUCKET = "ebi_ena"
_MIN_INTERVAL_SECONDS = 0.34
_FIELDS = "accession,description,base_count,scientific_name,mol_type,tax_id"
_EBI_SEARCH_FIELDS = "description,TAXON,molecule_type"


def _polite_wait(bucket: str = _RATE_BUCKET, min_interval: float = _MIN_INTERVAL_SECONDS) -> None:
    """Best-effort cross-process throttle (>= min_interval between requests in
    `bucket`). Rate limiting must never break a request, so every failure path
    silently returns."""
    try:
        import fcntl
    except Exception:
        return
    path = os.path.join(tempfile.gettempdir(), f".aio_ratelimit_{bucket}")
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
    except OSError:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            raw = os.read(fd, 64).decode("ascii", "ignore").strip()
            last = float(raw) if raw else 0.0
        except Exception:
            last = 0.0
        now = time.time()
        wait = last + min_interval - now
        if wait > 0:
            time.sleep(wait)
            now = last + min_interval
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, f"{now:.6f}".encode("ascii"))
    except Exception:
        pass
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _normal(text: Any) -> str:
    return " ".join(str(text or "").strip().lower().split())


class ENARequestError(RuntimeError):
    """Structured terminal error after the script's own HTTP budget is spent."""

    def __init__(
        self,
        message: str,
        *,
        error_type: str,
        endpoint: str,
        attempts: int,
        max_attempts: int,
        retryable: bool,
        fallback_allowed: bool,
        http_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.endpoint = endpoint
        self.attempts = attempts
        self.max_attempts = max_attempts
        self.retryable = retryable
        self.fallback_allowed = fallback_allowed
        self.http_status = http_status

    def as_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "error_type": self.error_type,
            "endpoint": self.endpoint,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "internal_retries_exhausted": self.attempts >= self.max_attempts,
            "retryable": self.retryable,
            "fallback_allowed": self.fallback_allowed,
        }
        if self.http_status is not None:
            payload["http_status"] = self.http_status
        return payload


class ENASearchBackendsError(RuntimeError):
    """Terminal error after both official ENA metadata paths were attempted."""

    def __init__(
        self,
        message: str,
        attempts: list[dict[str, Any]],
        *,
        recovery_failures: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.search_attempts = attempts
        self.recovery_failures = list(recovery_failures or [])

    def as_payload(self) -> dict[str, Any]:
        attempted_requests = sum(
            max(1, int(item.get("attempts") or 1))
            for item in self.search_attempts
        )
        maximum_requests = sum(
            max(1, int(item.get("max_attempts") or 1))
            for item in self.search_attempts
        )
        return {
            "error_type": "metadata_search_backends_unavailable",
            "endpoint": "ENA Portal API + EBI Search",
            "attempts": attempted_requests,
            "max_attempts": maximum_requests,
            "internal_retries_exhausted": True,
            # Recovery is possible after a provider outage, but this command's
            # bounded budget is spent. Do not authorize an executor retry loop.
            "recoverable": bool(self.search_attempts)
            and all(
                item.get("status") == "error" and _transient_failure_payload(item)
                for item in self.search_attempts
            )
            and all(_transient_failure_payload(item) for item in self.recovery_failures),
            "retryable": False,
            "fallback_allowed": False,
            "search_attempts": self.search_attempts,
        }


class ENAInputError(ValueError):
    """A deterministic request conflict that must be corrected by the caller."""

    def as_payload(self) -> dict[str, Any]:
        return {
            "error_type": "invalid_input",
            "retryable": True,
            "fallback_allowed": False,
        }


class ENAExactCDSExportError(ValueError):
    """The requested exact-CDS export cannot be proven unambiguously."""

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason

    def as_payload(self) -> dict[str, Any]:
        return {
            "error_type": "exact_cds_export_error",
            "reason": self.reason,
            "retryable": False,
            "fallback_allowed": False,
        }


def _endpoint_name(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"


def _http_error_type(exc: Exception) -> tuple[str, int | None]:
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 429:
            return "rate_limited", exc.code
        if 400 <= exc.code < 500:
            return "query_error", exc.code
        return "service_http_error", exc.code
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
        return "network_timeout", None
    if isinstance(exc, urllib.error.URLError) and isinstance(
        getattr(exc, "reason", None), TimeoutError
    ):
        return "network_timeout", None
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, (ssl.SSLCertVerificationError, ValueError)) or (
        isinstance(reason, ssl.SSLError)
        and getattr(reason, "reason", None)
        in {
            "CERTIFICATE_VERIFY_FAILED",
            "NO_CIPHERS_AVAILABLE",
            "NO_SHARED_CIPHER",
            "UNSUPPORTED_PROTOCOL",
            "WRONG_VERSION_NUMBER",
        }
    ) or (
        isinstance(reason, OSError)
        and reason.errno in {errno.EACCES, errno.EPERM, errno.ENOENT, errno.EINVAL}
    ):
        return "request_configuration_error", None
    return "network_error", None


def _transient_failure_payload(payload: dict[str, Any]) -> bool:
    error_type = payload.get("error_type")
    if error_type in {"network_timeout", "network_error", "rate_limited"}:
        return True
    if error_type == "service_http_error":
        status = payload.get("http_status")
        return isinstance(status, int) and 500 <= status < 600
    return False


def _http_failure_is_transient(exc: Exception) -> bool:
    error_type, http_status = _http_error_type(exc)
    return _transient_failure_payload(
        {"error_type": error_type, "http_status": http_status}
    )


class ENAResponseText(str):
    """A normal response string retaining successful bounded-retry evidence."""

    def __new__(
        cls, value: str, *, attempts: int, max_attempts: int
    ) -> ENAResponseText:
        response = super().__new__(cls, value)
        response.request_attempts = attempts
        response.request_max_attempts = max_attempts
        return response


def _response_attempt_payload(raw: str) -> dict[str, Any]:
    attempts = int(getattr(raw, "request_attempts", 1))
    return {
        "attempts": attempts,
        "max_attempts": int(
            getattr(raw, "request_max_attempts", METADATA_SEARCH_RETRIES)
        ),
        "recovered_from_transient_failure": attempts > 1,
    }


def _curl_get_once(url: str, timeout: int) -> str:
    """Use libcurl when available.

    The ENA edge currently answers curl reliably from the production sandbox
    while Python's urllib/urllib3 TLS path can stall before returning headers.
    Keeping the fallback below preserves portability outside that image.
    """

    curl = shutil.which("curl")
    if not curl:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")

    marker = "\n__AIO_HTTP_STATUS__:"
    try:
        proc = subprocess.run(
            [
                curl,
                "--silent",
                "--show-error",
                "--location",
                "--http2",
                "--connect-timeout",
                str(min(timeout, 10)),
                "--max-time",
                str(timeout),
                "--write-out",
                f"{marker}%{{http_code}}",
                url,
            ],
            capture_output=True,
            text=True,
            timeout=timeout + 3,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError("ENA request timed out") from exc

    body, separator, raw_status = proc.stdout.rpartition(marker)
    try:
        http_status = int(raw_status.strip()) if separator else 0
    except ValueError:
        http_status = 0
    if 400 <= http_status:
        reason = body.strip() or proc.stderr.strip() or f"HTTP {http_status}"
        raise urllib.error.HTTPError(url, http_status, reason[:240], None, None)
    if proc.returncode != 0:
        reason = proc.stderr.strip() or f"curl exited {proc.returncode}"
        if proc.returncode == 28:
            raise TimeoutError(reason)
        # Malformed options/URLs, missing local files, or certificate setup
        # cannot recover by sending the identical request again.
        if proc.returncode in {1, 2, 3, 4, 43, 48, 51, 58, 59, 60, 66, 77, 82, 83, 90, 91}:
            raise urllib.error.URLError(ValueError(reason))
        raise urllib.error.URLError(reason)
    if not separator or not 200 <= http_status < 300:
        raise urllib.error.URLError(
            f"ENA returned no parseable HTTP status (curl={proc.returncode})"
        )
    return body


def _http_get(
    url: str,
    *,
    retries: int = DEFAULT_HTTP_RETRIES,
    timeout: int = DEFAULT_HTTP_TIMEOUT_SECONDS,
) -> str:
    retries = max(1, int(retries))
    last_err: Exception | None = None
    for attempt in range(retries):
        _polite_wait()
        try:
            return ENAResponseText(
                _curl_get_once(url, timeout),
                attempts=attempt + 1,
                max_attempts=retries,
            )
        except urllib.error.HTTPError as exc:  # noqa: PERF203
            # 4xx on a bad query is terminal; 5xx / transient -> retry.
            if 400 <= exc.code < 500 and exc.code != 429:
                error_type, http_status = _http_error_type(exc)
                raise ENARequestError(
                    str(exc),
                    error_type=error_type,
                    endpoint=_endpoint_name(url),
                    attempts=attempt + 1,
                    max_attempts=retries,
                    retryable=True,
                    fallback_allowed=True,
                    http_status=http_status,
                ) from exc
            if not _http_failure_is_transient(exc):
                error_type, http_status = _http_error_type(exc)
                raise ENARequestError(
                    str(exc),
                    error_type=error_type,
                    endpoint=_endpoint_name(url),
                    attempts=attempt + 1,
                    max_attempts=retries,
                    retryable=False,
                    fallback_allowed=False,
                    http_status=http_status,
                ) from exc
            last_err = exc
        except (urllib.error.URLError, TimeoutError, OSError, subprocess.TimeoutExpired) as exc:
            if not _http_failure_is_transient(exc):
                error_type, http_status = _http_error_type(exc)
                raise ENARequestError(
                    str(exc),
                    error_type=error_type,
                    endpoint=_endpoint_name(url),
                    attempts=attempt + 1,
                    max_attempts=retries,
                    retryable=False,
                    fallback_allowed=False,
                    http_status=http_status,
                ) from exc
            last_err = exc
        if attempt + 1 < retries:
            time.sleep(0.6 * (attempt + 1))
    if last_err:
        error_type, http_status = _http_error_type(last_err)
        raise ENARequestError(
            str(last_err),
            error_type=error_type,
            endpoint=_endpoint_name(url),
            attempts=retries,
            max_attempts=retries,
            retryable=False,
            fallback_allowed=False,
            http_status=http_status,
        ) from last_err
    raise ENARequestError(
        "ENA request failed with no captured error",
        error_type="network_error",
        endpoint=_endpoint_name(url),
        attempts=retries,
        max_attempts=retries,
        retryable=False,
        fallback_allowed=False,
    )


def _source_sequence_type(description: str, mol_type: str) -> str:
    """Classify the molecule that ENA returned, never a title-implied feature.

    The FASTA endpoint returns the complete accession record.  A description
    containing "complete cds" is useful search evidence, but it does not prove
    that the fetched bases are the annotated CDS rather than (for example) the
    complete mRNA including UTRs.
    """

    mol = _normal(mol_type)
    if "mrna" in mol:
        return "mrna"
    if "genomic" in mol or "dna" in mol:
        return "genomic_dna"
    if "rna" in mol:
        return "rna"
    return mol or "nucleotide"


def _title_sequence_hint(description: str) -> str:
    """Return non-authoritative CDS evidence derived from the record title."""

    desc = _normal(description)
    if "partial cds" in desc:
        return "partial_cds"
    if "complete cds" in desc or "cds" in desc:
        return "cds_mentioned"
    return "none"


def _build_query(query: str, organism: str, exact: bool) -> str:
    q = (query or "").strip()
    # ENA free-text lives in the `description` field; wildcard unless exact.
    if exact:
        desc_clause = f'description="{q}"'
    else:
        desc_clause = f'description="*{q}*"'
    clause = desc_clause
    org = (organism or "").strip()
    if org:
        # tax_name matches the organism (and its subtree), robust to strain suffixes.
        clause = f'{desc_clause} AND tax_name("{org}")'
    return clause


def _build_accession_query(accessions: list[str]) -> str:
    normalized: list[str] = []
    for raw in accessions:
        accession = str(raw or "").strip()
        if not accession or not re.fullmatch(r"[A-Za-z0-9_.-]+", accession):
            raise ValueError(f"Invalid ENA accession: {raw!r}")
        if accession not in normalized:
            normalized.append(accession)
    if not normalized:
        raise ValueError("At least one ENA accession is required")
    return " OR ".join(f'accession="{accession}"' for accession in normalized)


def _resolve_target_search(
    query: str,
    organism: str,
    exact: bool,
    accessions: list[str],
) -> tuple[TargetIntentV1, str, str, list[str]]:
    """Resolve provider-neutral target intent into ENA search arguments.

    Lexical decomposition is intentionally disabled for exact and accession
    modes. For ordinary discovery, an explicit organism constraint and an
    organism embedded in the requested target must agree; silently overriding
    either one could select a sequence for the wrong biological source.
    """

    requested_target_raw = str(query or "").strip()
    explicit_organism = str(organism or "").strip()
    if accessions:
        try:
            intent = derive_target_intent(requested_target_raw)
        except ValueError:
            identity_term = ", ".join(accessions)
            intent = TargetIntentV1(
                requested_target_raw=identity_term or "unspecified",
                identity_term=identity_term or "unspecified",
                accession_terms=list(accessions),
            )
        if intent.accession_terms:
            requested_keys = {item.upper() for item in accessions}
            inferred_keys = {item.upper() for item in intent.accession_terms}
            if requested_keys != inferred_keys:
                raise ENAInputError(
                    "Conflicting accession constraints: the requested target "
                    f"declares {intent.accession_terms}, but --accession specifies "
                    f"{accessions}."
                )
        # Direct accession lookup intentionally applies no name or taxonomy
        # filter; reporting either as effective would misdescribe the request.
        effective_identity = intent.identity_term if requested_target_raw else ""
        return intent, effective_identity, "", list(accessions)

    try:
        intent = derive_target_intent(requested_target_raw)
    except ValueError as exc:
        raise ENAInputError("A non-empty ENA query is required") from exc

    # One explicitly labelled public accession is stronger than a generic
    # free-text/source-organism decomposition. Enter exact accession mode even
    # when the caller supplied only --query, while retaining the complete raw
    # request and the separate biological identity in target_intent.v1.
    if len(intent.accession_terms) == 1:
        return intent, intent.identity_term, "", list(intent.accession_terms)
    if exact:
        intent = TargetIntentV1(
            requested_target_raw=requested_target_raw or "unspecified",
            identity_term=requested_target_raw or "unspecified",
        )
        return intent, requested_target_raw, explicit_organism, []

    inferred_organism = str(intent.organism_term or "").strip()
    if (
        explicit_organism
        and inferred_organism
        and _normal(explicit_organism) != _normal(inferred_organism)
    ):
        raise ENAInputError(
            "Conflicting organism constraints: the requested target implies "
            f"'{inferred_organism}', but --organism specifies "
            f"'{explicit_organism}'. Clarify one organism before searching."
        )

    return (
        intent,
        intent.identity_term,
        explicit_organism or inferred_organism,
        [],
    )


def _lucene_phrase(value: str) -> str:
    """Quote user text for EBI Search's Lucene-compatible query syntax."""

    escaped = (
        str(value or "")
        .strip()
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("*", "\\*")
        .replace("?", "\\?")
    )
    return f'"{escaped}"'


def _build_ebi_search_query(query: str, organism: str) -> str:
    requested = str(query or "").strip()
    if not requested:
        raise ValueError("A non-empty ENA query is required")
    clause = f"description:{_lucene_phrase(requested)}"
    requested_organism = str(organism or "").strip()
    if requested_organism:
        # Organism names are indexed through EMBL descriptions/taxonomy xrefs.
        clause += f" AND {_lucene_phrase(requested_organism)}"
    return clause


def _first_ebi_field(fields: Any, name: str) -> str:
    if not isinstance(fields, dict):
        return ""
    values = fields.get(name)
    if isinstance(values, list) and values:
        return str(values[0] or "").strip()
    if isinstance(values, str):
        return values.strip()
    return ""


def _parse_json_object(raw: str, source: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError as exc:
        raise ValueError(f"{source} returned invalid JSON") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"{source} returned an unexpected payload")
    return parsed


def _ebi_taxonomy_names(
    taxon_ids: list[str],
) -> tuple[dict[str, str], dict[str, Any] | None]:
    normalized = [
        taxon_id
        for taxon_id in dict.fromkeys(str(item or "").strip() for item in taxon_ids)
        if re.fullmatch(r"\d+", taxon_id)
    ]
    if not normalized:
        return {}, None
    encoded_ids = urllib.parse.quote(",".join(normalized), safe=",")
    params = urllib.parse.urlencode({"format": "json", "fields": "name"})
    url = f"{EBI_SEARCH_BASE}/taxonomy/entry/{encoded_ids}?{params}"
    try:
        payload = _parse_json_object(
            _http_get(
                url,
                retries=METADATA_SEARCH_RETRIES,
                timeout=TAXONOMY_LOOKUP_TIMEOUT_SECONDS,
            ),
            "EBI Search taxonomy",
        )
    except (ENARequestError, ValueError) as exc:
        return {}, {
            "stage": "taxonomy_lookup",
            "backend": "ebi_search",
            **_exception_payload(exc),
        }

    names: dict[str, str] = {}
    for entry in payload.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        taxon_id = str(entry.get("id") or entry.get("acc") or "").strip()
        name = _first_ebi_field(entry.get("fields"), "name")
        if taxon_id and name:
            names[taxon_id] = name
    return names, None


def _ebi_browser_summaries(
    accessions: list[str],
) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None]:
    normalized = [
        accession
        for accession in dict.fromkeys(str(item or "").strip() for item in accessions)
        if accession
    ]
    if not normalized:
        return {}, None
    encoded = urllib.parse.quote(",".join(normalized), safe=",._-")
    url = f"{SUMMARY_BASE}/{encoded}"
    try:
        payload = _parse_json_object(
            _http_get(
                url,
                retries=METADATA_SEARCH_RETRIES,
                timeout=METADATA_SEARCH_TIMEOUT_SECONDS,
            ),
            "ENA Browser summary",
        )
    except (ENARequestError, ValueError) as exc:
        return {}, {
            "stage": "browser_summary",
            "backend": "ena_browser",
            **_exception_payload(exc),
        }

    summaries: dict[str, dict[str, Any]] = {}
    for summary in payload.get("summaries") or []:
        if not isinstance(summary, dict):
            continue
        accession = str(summary.get("accession") or "").strip()
        if accession:
            summaries[accession.upper()] = summary
    return summaries, None


def _ebi_search_metadata(
    *,
    query: str,
    organism: str,
    exact: bool,
    limit: int,
    accessions: list[str],
    request_diagnostics: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], int, list[dict[str, Any]], str]:
    """Search ENA's official EBI Search index, independent of Portal API."""

    requested_limit = max(1, int(limit), len(accessions))
    if accessions:
        encoded = urllib.parse.quote(",".join(accessions), safe=",._-")
        params = urllib.parse.urlencode(
            {"format": "json", "fields": _EBI_SEARCH_FIELDS}
        )
        url = f"{EBI_SEARCH_BASE}/embl/entry/{encoded}?{params}"
        search_term = ",".join(accessions)
    else:
        search_term = _build_ebi_search_query(query, organism)
        scan_limit = min(100, max(25, requested_limit * 5))
        params = urllib.parse.urlencode(
            {
                "query": search_term,
                "format": "json",
                "size": str(scan_limit),
                "fields": _EBI_SEARCH_FIELDS,
            }
        )
        url = f"{EBI_SEARCH_BASE}/embl?{params}"

    raw = _http_get(
        url,
        retries=METADATA_SEARCH_RETRIES,
        timeout=METADATA_SEARCH_TIMEOUT_SECONDS,
    )
    if request_diagnostics is not None:
        request_diagnostics.update(_response_attempt_payload(raw))
    payload = _parse_json_object(raw, "EBI Search")
    entries = [
        entry for entry in (payload.get("entries") or []) if isinstance(entry, dict)
    ]
    hit_count = int(payload.get("hitCount") or len(entries))
    entry_ids = [
        str(entry.get("id") or entry.get("acc") or "").strip() for entry in entries
    ]
    summaries, summary_warning = _ebi_browser_summaries(entry_ids)
    taxon_ids = []
    for entry in entries:
        entry_id = str(entry.get("id") or entry.get("acc") or "").strip()
        summary = summaries.get(entry_id.upper()) or {}
        taxon_ids.append(
            str(summary.get("taxon") or "").strip()
            or _first_ebi_field(entry.get("fields"), "TAXON")
        )
    taxonomy_names, taxonomy_warning = _ebi_taxonomy_names(taxon_ids)
    warnings = [
        warning for warning in (summary_warning, taxonomy_warning) if warning
    ]
    requested_by_base = {
        re.sub(r"\.\d+$", "", accession).upper(): accession
        for accession in accessions
    }

    rows: list[dict[str, Any]] = []
    for entry in entries:
        fields = entry.get("fields")
        entry_id = str(entry.get("id") or entry.get("acc") or "").strip()
        if not entry_id:
            continue
        entry_base = re.sub(r"\.\d+$", "", entry_id).upper()
        accession = requested_by_base.get(entry_base, entry_id)
        summary = summaries.get(entry_base) or {}
        description = str(summary.get("description") or "").strip()
        if not description:
            description = _first_ebi_field(fields, "description")
        if exact and not accessions and _normal(description) != _normal(query):
            continue
        taxon_id = str(summary.get("taxon") or "").strip()
        if not taxon_id:
            taxon_id = _first_ebi_field(fields, "TAXON")
        mol_type = str(summary.get("moleculeType") or "").strip()
        if not mol_type:
            mol_type = _first_ebi_field(fields, "molecule_type")
        rows.append(
            {
                "accession": accession,
                "description": description,
                "base_count": summary.get("sequenceLength") or 0,
                "scientific_name": taxonomy_names.get(taxon_id, ""),
                "mol_type": mol_type,
                "tax_id": taxon_id,
                "_metadata_source": "EBI Search",
            }
        )
    return rows, hit_count, warnings, search_term


def _embl_header_lines(raw: str, prefix: str) -> str:
    """Join continuation lines for a simple EMBL header field."""

    values: list[str] = []
    for line in str(raw or "").splitlines():
        if line.startswith(prefix):
            values.append(line[len(prefix) :].strip())
    return " ".join(value for value in values if value).strip()


def _exact_accession_metadata_fallback(
    *,
    accessions: list[str],
    requested_target: str,
) -> tuple[list[dict[str, Any]], dict[str, str], list[dict[str, Any]]]:
    """Recover exact-accession metadata without EBI Search's index.

    A selected accession is already an identity-bound input.  Requiring the
    EBI Search metadata index to be healthy at that point makes a transient
    index 5xx indistinguishable from a missing sequence.  The Browser summary
    endpoint is tried first; when it is unavailable, the exact EMBL flatfile
    itself supplies a verifiable accession/length and enough display metadata
    for the normal feature fetch path.  No broad query or guessed accession is
    introduced by this fallback.
    """

    normalized = [
        accession
        for accession in dict.fromkeys(str(item or "").strip() for item in accessions)
        if accession
    ]
    summaries, summary_warning = _ebi_browser_summaries(normalized)
    warnings = [summary_warning] if summary_warning else []
    rows: list[dict[str, Any]] = []
    embl_cache: dict[str, str] = {}
    for accession in normalized:
        summary = summaries.get(accession.upper()) or summaries.get(
            re.sub(r"\.\d+$", "", accession).upper()
        )
        if summary:
            rows.append(
                {
                    "accession": accession,
                    "description": str(
                        summary.get("description")
                        or summary.get("title")
                        or requested_target
                    ).strip(),
                    "base_count": summary.get("sequenceLength") or summary.get("length") or 0,
                    "scientific_name": str(
                        summary.get("scientificName")
                        or summary.get("scientific_name")
                        or ""
                    ).strip(),
                    "tax_id": str(summary.get("taxon") or summary.get("tax_id") or "").strip(),
                    "mol_type": str(
                        summary.get("moleculeType")
                        or summary.get("molecule_type")
                        or ""
                    ).strip(),
                    "_metadata_source": "ENA Browser summary (exact accession)",
                }
            )
            continue

        try:
            embl_text = _http_get(
                f"{EMBL_BASE}/{urllib.parse.quote(accession)}"
            )
            identity = _embl_record_identity(embl_text)
            if not _accession_matches(
                accession, str(identity.get("accession_version") or "")
            ):
                raise ValueError(
                    "ENA EMBL fallback response accession does not match the selected accession"
                )
            embl_cache[accession] = embl_text
            id_line = next(
                (line.strip() for line in embl_text.splitlines() if line.startswith("ID")),
                "",
            )
            mol_type = ""
            id_parts = [part.strip() for part in id_line.split(";")]
            if len(id_parts) >= 4:
                mol_type = id_parts[3]
            rows.append(
                {
                    "accession": accession,
                    "description": _embl_header_lines(embl_text, "DE") or requested_target,
                    "base_count": identity.get("declared_length") or 0,
                    "scientific_name": _embl_header_lines(embl_text, "OS"),
                    "tax_id": "",
                    "mol_type": mol_type,
                    "_metadata_source": "ENA Browser EMBL (exact accession)",
                }
            )
        except Exception as exc:  # noqa: BLE001
            warnings.append(
                {
                    "stage": "exact_accession_metadata_fallback",
                    "backend": "ena_browser",
                    "accession": accession,
                    **_exception_payload(exc),
                }
            )
    return rows, embl_cache, warnings


def _search_attempt(
    backend: str,
    status: str,
    *,
    term: str,
    result_count: int = 0,
    error: Exception | None = None,
    request_diagnostics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    attempt: dict[str, Any] = {
        "backend": backend,
        "status": status,
        "term": term,
        "result_count": result_count,
    }
    if request_diagnostics is not None:
        attempt.update(request_diagnostics)
    if error is not None:
        attempt.update(_exception_payload(error))
    return attempt


def _metadata_relevance_score(
    row: dict[str, Any],
    *,
    query: str,
    organism: str,
) -> tuple[int, int, str]:
    """Rank ENA metadata locally because the portal order is not relevance-based."""

    description = _normal(row.get("description"))
    requested = _normal(query)
    requested_organism = _normal(organism)
    scientific_name = _normal(row.get("scientific_name"))
    score = 0

    if requested:
        phrase_pattern = r"(?<![a-z0-9])" + re.escape(requested) + r"(?![a-z0-9])"
        if re.search(phrase_pattern, description):
            score += 180
        # The identity resolver treats a compact bare label and a suffixed
        # construct/variant as different names (for example TARGET versus
        # TARGET-CO). Give the same exactness semantics to metadata ranking:
        # an occurrence directly bound to an identity-bearing title word wins
        # over a mere token mention. The requested term itself is tokenized, so
        # an explicit TARGET-CO request still prefers TARGET-CO rather than the
        # bare parent label.
        description_tokens = tuple(re.findall(r"[a-z0-9]+", description))
        requested_tokens = tuple(re.findall(r"[a-z0-9]+", requested))
        if requested_tokens:
            width = len(requested_tokens)
            identity_words = {"cds", "gene", "mrna", "protein", "rna"}
            exact_label = description_tokens == requested_tokens
            for index in range(len(description_tokens) - width + 1):
                if description_tokens[index : index + width] != requested_tokens:
                    continue
                previous = description_tokens[index - 1] if index else ""
                previous_two = (
                    description_tokens[index - 2 : index]
                    if index >= 2
                    else ()
                )
                following = (
                    description_tokens[index + width]
                    if index + width < len(description_tokens)
                    else ""
                )
                if (
                    following in identity_words
                    or previous in identity_words
                    or previous_two in {("gene", "for"), ("mrna", "for")}
                ):
                    exact_label = True
                    break
            if exact_label:
                score += 140
        tokens = [token for token in re.split(r"[^a-z0-9]+", requested) if token]
        matched_tokens = sum(
            bool(re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", description))
            for token in tokens
        )
        if tokens:
            score += int(80 * matched_tokens / len(tokens))

    if "complete cds" in description:
        score += 70
    elif "complete sequence" in description:
        score += 20
    if re.search(r"(?<![a-z0-9])(mrna|gene|cds)(?![a-z0-9])", description):
        score += 25
    if requested_organism:
        score += 70 if requested_organism in scientific_name else -35

    penalties = {
        "vector": 150,
        "plasmid": 150,
        "fusion": 90,
        "chimeric": 90,
        "polyprotein": 110,
        "partial": 100,
        "gene trap": 100,
        "genomic survey": 80,
        "library": 50,
    }
    for marker, penalty in penalties.items():
        if marker in description or marker in scientific_name:
            score -= penalty

    try:
        length = int(row.get("base_count") or 0)
    except (TypeError, ValueError):
        length = 0
    # When title evidence is otherwise equal, a compact annotated record is a
    # safer gene/CDS candidate than a large construct carrying the same label.
    # Unknown lengths sort last without changing semantic relevance.
    length_tiebreak = -length if length > 0 else -(10**12)
    accession = str(row.get("accession") or "")
    return score, length_tiebreak, accession


def _exception_payload(exc: Exception) -> dict[str, Any]:
    if isinstance(
        exc,
        (
            ENARequestError,
            ENASearchBackendsError,
            ENAInputError,
            ENAExactCDSExportError,
        ),
    ):
        return {"error": str(exc), **exc.as_payload()}
    return {
        "error": str(exc),
        "error_type": "parse_or_content_error",
        "retryable": False,
        "fallback_allowed": False,
    }


def _record_from_portal(row: dict[str, Any]) -> dict[str, Any]:
    accession = str(row.get("accession") or "").strip()
    description = str(row.get("description") or "").strip()
    mol_type = str(row.get("mol_type") or "").strip()
    try:
        length = int(row.get("base_count") or 0)
    except (TypeError, ValueError):
        length = 0
    return {
        "nuccore_id": accession,  # ENA uses the accession as the stable id
        "accession": accession,
        "title": description,
        "organism": str(row.get("scientific_name") or "").strip(),
        "tax_id": str(row.get("tax_id") or "").strip(),
        "length": length,
        "biomol": mol_type,
        "moltype": mol_type,
        "source_database": "EBI ENA",
        "source_sequence_type": _source_sequence_type(description, mol_type),
        "record_role": "whole_record",
        "title_sequence_hint": _title_sequence_hint(description),
        "metadata_source": str(row.get("_metadata_source") or "ENA Portal API"),
    }


def _parse_fasta(text: str) -> tuple[str, str]:
    header = ""
    seq_parts: list[str] = []
    for line in text.splitlines():
        if line.startswith(">"):
            if header:
                break
            header = line[1:].strip()
        elif line.strip():
            seq_parts.append(line.strip())
    return header, "".join(seq_parts).upper()


def _positive_int(value: Any) -> int | None:
    try:
        parsed = int(str(value or "").strip())
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _sequence_sha256(sequence: str) -> str:
    normalized = re.sub(r"\s+", "", str(sequence or "")).upper()
    return hashlib.sha256(normalized.encode("ascii")).hexdigest()


def _embl_record_identity(text: str) -> dict[str, Any]:
    """Return accession/version and declared length from one EMBL flatfile.

    Exact CDS export must be bound to the record that supplied the feature
    coordinates.  The endpoint URL and search metadata alone are insufficient
    evidence if the returned flatfile identifies a different accession.
    """

    id_line = next(
        (line.strip() for line in text.splitlines() if line.startswith("ID")),
        "",
    )
    ac_line = next(
        (line.strip() for line in text.splitlines() if line.startswith("AC")),
        "",
    )
    sq_line = next(
        (line.strip() for line in text.splitlines() if line.startswith("SQ")),
        "",
    )
    id_match = re.match(r"^ID\s+([^;\s]+);", id_line)
    ac_match = re.match(r"^AC\s+([^;\s]+);", ac_line)
    if not id_match or not ac_match:
        raise ValueError("ENA EMBL response lacks verifiable ID/AC accession lines")

    id_accession = id_match.group(1).strip()
    ac_accession = ac_match.group(1).strip()
    id_base = re.sub(r"\.\d+$", "", id_accession)
    ac_base = re.sub(r"\.\d+$", "", ac_accession)
    if id_base.upper() != ac_base.upper():
        raise ValueError("ENA EMBL ID and AC accessions disagree")

    sv_match = re.search(r"(?:^|;)\s*SV\s+(\d+)\s*;", id_line)
    accession_version = id_accession
    if not re.search(r"\.\d+$", accession_version) and sv_match:
        accession_version = f"{id_base}.{sv_match.group(1)}"

    id_length_match = re.search(r";\s*(\d+)\s+BP\.\s*$", id_line)
    sq_length_match = re.search(r"^SQ\s+Sequence\s+(\d+)\s+BP;", sq_line)
    declared_lengths = {
        int(match.group(1))
        for match in (id_length_match, sq_length_match)
        if match is not None
    }
    if len(declared_lengths) > 1:
        raise ValueError("ENA EMBL ID and SQ sequence lengths disagree")

    return {
        "accession": id_base,
        "accession_version": accession_version,
        "declared_length": next(iter(declared_lengths), None),
    }


def _accession_matches(requested: str, observed: str) -> bool:
    requested_key = str(requested or "").strip().upper()
    observed_key = str(observed or "").strip().upper()
    if not requested_key or not observed_key:
        return False
    if re.search(r"\.\d+$", requested_key):
        return requested_key == observed_key
    return requested_key == re.sub(r"\.\d+$", "", observed_key)


def _split_insdc_top_level(value: str) -> list[str]:
    parts: list[str] = []
    start = 0
    depth = 0
    for index, char in enumerate(value):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                raise ValueError("unbalanced INSDC location")
        elif char == "," and depth == 0:
            parts.append(value[start:index])
            start = index + 1
    if depth != 0:
        raise ValueError("unbalanced INSDC location")
    parts.append(value[start:])
    if any(not part for part in parts):
        raise ValueError("empty INSDC location segment")
    return parts


def _insdc_location_strand(location: str) -> int | None:
    """Infer one unambiguous strand for supported INSDC location syntax."""

    expression = re.sub(r"[\s<>]", "", str(location or ""))
    if not expression:
        return None
    lowered = expression.lower()
    if lowered.startswith("complement(") and expression.endswith(")"):
        inner = _insdc_location_strand(expression[11:-1])
        return -inner if inner in (-1, 1) else None
    if (
        (lowered.startswith("join(") or lowered.startswith("order("))
        and expression.endswith(")")
    ):
        inner = expression[expression.index("(") + 1 : -1]
        try:
            parts = _split_insdc_top_level(inner)
        except ValueError:
            return None
        strands = {_insdc_location_strand(part) for part in parts}
        return next(iter(strands)) if len(strands) == 1 else None
    if re.fullmatch(r"\d+(?:\.\.\d+)?", expression):
        return 1
    return None


def _parse_embl_qualifiers(raw_values: list[str]) -> dict[str, list[str]]:
    qualifiers: dict[str, list[str]] = {}
    for raw in raw_values:
        value = raw.strip()
        if not value.startswith("/"):
            continue
        body = value[1:]
        if "=" in body:
            name, parsed_value = body.split("=", 1)
            parsed_value = parsed_value.strip()
            if len(parsed_value) >= 2 and parsed_value.startswith('"') and parsed_value.endswith('"'):
                parsed_value = parsed_value[1:-1]
        else:
            name, parsed_value = body, ""
        name = name.strip()
        if name:
            qualifiers.setdefault(name, []).append(parsed_value)
    return qualifiers


def _first_qualifier(qualifiers: dict[str, list[str]], name: str) -> str | None:
    values = qualifiers.get(name) or []
    return values[0] if values else None


def _parse_embl_record(text: str, accession: str) -> tuple[str, list[dict[str, Any]]]:
    """Parse one ENA EMBL flatfile's sequence and annotated CDS features."""

    raw_features: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    in_sequence = False
    sequence_parts: list[str] = []

    def flush() -> None:
        nonlocal current
        if current is not None:
            raw_features.append(current)
            current = None

    for raw_line in text.splitlines():
        if raw_line.startswith("SQ"):
            flush()
            in_sequence = True
            continue
        if raw_line.startswith("//"):
            flush()
            in_sequence = False
            break
        if in_sequence:
            sequence_parts.append(re.sub(r"[^A-Za-z]", "", raw_line).upper())
            continue
        if not raw_line.startswith("FT"):
            continue
        padded = raw_line + " " * max(0, 22 - len(raw_line))
        key = padded[5:21].strip()
        content = padded[21:].strip()
        if key:
            flush()
            current = {"key": key, "location": content, "qualifier_lines": []}
            continue
        if current is None or not content:
            continue
        qualifier_lines = current["qualifier_lines"]
        if content.startswith("/"):
            qualifier_lines.append(content)
        elif qualifier_lines:
            # Quoted product/translation qualifiers can span multiple FT lines.
            qualifier_lines[-1] += " " + content
        else:
            # Locations such as join(...) may wrap before qualifiers begin.
            current["location"] += content

    sequence = "".join(sequence_parts)
    features: list[dict[str, Any]] = []
    cds_index = 0
    for raw_feature in raw_features:
        if str(raw_feature.get("key") or "").upper() != "CDS":
            continue
        location = str(raw_feature.get("location") or "").strip()
        if not location:
            continue
        cds_index += 1
        qualifiers = _parse_embl_qualifiers(raw_feature.get("qualifier_lines") or [])
        codon_start_raw = _first_qualifier(qualifiers, "codon_start")
        codon_start: Any = _positive_int(codon_start_raw)
        if codon_start_raw is not None and codon_start is None:
            codon_start = codon_start_raw
        strand = _insdc_location_strand(location)
        features.append(
            {
                "feature_id": f"{accession}:CDS:{cds_index}",
                "feature_type": "CDS",
                "location": location,
                "strand": strand,
                "gene": _first_qualifier(qualifiers, "gene"),
                "product": _first_qualifier(qualifiers, "product"),
                "protein_id": _first_qualifier(qualifiers, "protein_id"),
                "codon_start": codon_start,
                "transl_table": _positive_int(_first_qualifier(qualifiers, "transl_table")),
                "partial": (
                    "<" in location
                    or ">" in location
                    or "partial" in qualifiers
                ),
                "pseudo": "pseudo" in qualifiers or "pseudogene" in qualifiers,
            }
        )
    return sequence, features


def search_ena(
    query: str,
    organism: str,
    exact: bool,
    limit: int,
    fetch_fasta: bool,
    *,
    accessions: list[str] | None = None,
    fetch_limit: int = DEFAULT_FETCH_LIMIT,
) -> dict[str, Any]:
    explicit_accessions = list(accessions or [])
    intent, effective_query, effective_organism, requested_accessions = (
        _resolve_target_search(
        query,
        organism,
        exact,
        explicit_accessions,
        )
    )
    effective_exact = bool(exact or requested_accessions)
    term = (
        _build_accession_query(requested_accessions)
        if requested_accessions
        else _build_query(effective_query, effective_organism, exact)
    )
    requested_limit = max(1, limit, len(requested_accessions))
    portal_limit = (
        requested_limit
        if requested_accessions
        else min(200, max(100, requested_limit * 5))
    )
    params = {
        "result": "sequence",
        "query": term,
        "fields": _FIELDS,
        "limit": str(portal_limit),
        "format": "json",
    }
    url = f"{PORTAL_SEARCH}?{urllib.parse.urlencode(params)}"
    search_attempts: list[dict[str, Any]] = []
    search_warnings: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    exact_embl_cache: dict[str, str] = {}
    portal_candidates_scanned = 0
    metadata_candidates_scanned = 0
    metadata_backend = "ena_portal"
    effective_term = term
    portal_request_diagnostics: dict[str, Any] = {}

    try:
        raw = _http_get(
            url,
            retries=METADATA_SEARCH_RETRIES,
            timeout=METADATA_SEARCH_TIMEOUT_SECONDS,
        )
        portal_request_diagnostics.update(_response_attempt_payload(raw))
        try:
            portal_rows = json.loads(raw) if raw.strip() else []
        except json.JSONDecodeError as exc:
            # Portal sometimes returns a plain-text query diagnostic.
            raise ValueError(f"ENA rejected the query ({raw.strip()[:120]})") from exc
        if not isinstance(portal_rows, list):
            raise ValueError("ENA Portal returned an unexpected payload")
        rows = [row for row in portal_rows if isinstance(row, dict)]
        portal_candidates_scanned = len(rows)
        metadata_candidates_scanned = len(rows)
        search_attempts.append(
            _search_attempt(
                "ena_portal",
                "success" if rows else "empty",
                term=term,
                result_count=len(rows),
                request_diagnostics=portal_request_diagnostics,
            )
        )
    except (ENARequestError, ValueError) as exc:
        search_attempts.append(
            _search_attempt(
                "ena_portal", "error", term=term, error=exc,
                request_diagnostics=portal_request_diagnostics,
            )
        )
        search_warnings.append(
            {
                "stage": "primary_metadata_search",
                "backend": "ena_portal",
                **_exception_payload(exc),
            }
        )

    if not rows:
        try:
            ebi_request_diagnostics: dict[str, Any] = {}
            rows, ebi_hit_count, ebi_warnings, ebi_term = _ebi_search_metadata(
                query=effective_query,
                organism=effective_organism,
                exact=effective_exact,
                limit=requested_limit,
                accessions=requested_accessions,
                request_diagnostics=ebi_request_diagnostics,
            )
            metadata_backend = "ebi_search"
            effective_term = ebi_term
            metadata_candidates_scanned = len(rows)
            search_warnings.extend(ebi_warnings)
            search_attempts.append(
                _search_attempt(
                    "ebi_search",
                    "success" if rows else "empty",
                    term=ebi_term,
                    result_count=ebi_hit_count,
                    request_diagnostics=ebi_request_diagnostics,
                )
            )
        except (ENARequestError, ValueError) as exc:
            ebi_term = (
                ",".join(requested_accessions)
                if requested_accessions
                else _build_ebi_search_query(effective_query, effective_organism)
            )
            search_attempts.append(
                _search_attempt(
                    "ebi_search", "error", term=ebi_term, error=exc,
                    request_diagnostics=ebi_request_diagnostics,
                )
            )
            if requested_accessions:
                (
                    exact_rows,
                    exact_embl_cache,
                    exact_warnings,
                ) = _exact_accession_metadata_fallback(
                    accessions=requested_accessions,
                    requested_target=str(query or "").strip() or effective_query,
                )
                search_warnings.extend(exact_warnings)
                if exact_rows:
                    rows = exact_rows
                    metadata_backend = "ena_browser_exact"
                    effective_term = ",".join(requested_accessions)
                    metadata_candidates_scanned = len(rows)
                    search_attempts.append(
                        _search_attempt(
                            "ena_browser_exact",
                            "success",
                            term=effective_term,
                            result_count=len(rows),
                        )
                    )
                else:
                    raise ENASearchBackendsError(
                        "Both official ENA metadata search backends failed",
                        search_attempts,
                        recovery_failures=exact_warnings,
                    ) from exc
            else:
                raise ENASearchBackendsError(
                    "Both official ENA metadata search backends failed",
                    search_attempts,
                ) from exc

    if not requested_accessions:
        rows = sorted(
            rows,
            key=lambda row: _metadata_relevance_score(
                row,
                query=effective_query,
                organism=effective_organism,
            ),
            reverse=True,
        )[:requested_limit]
    records = [
        _record_from_portal(r)
        for r in rows
        if isinstance(r, dict) and r.get("accession")
    ]
    # Preserve the deterministic metadata ordering as data, rather than asking
    # an executor to infer a preferred accession from title or apparent ORF
    # length. An exact user-supplied accession still occupies rank 1 in direct
    # accession mode.
    for rank, record in enumerate(records, start=1):
        record["metadata_rank"] = rank
        record["recommended_for_fetch"] = rank == 1

    fetch_failures: list[dict[str, Any]] = []
    fetched_count = 0
    annotated_count = 0
    fallback_fasta_count = 0
    effective_fetch_limit = max(1, int(fetch_limit))
    if (fetch_fasta or requested_accessions) and records:
        records_to_fetch = records[:effective_fetch_limit]
        for record in records_to_fetch:
            try:
                accession = urllib.parse.quote(record["accession"])
                embl_txt = exact_embl_cache.get(record["accession"]) or _http_get(
                    f"{EMBL_BASE}/{accession}"
                )
                embl_identity = _embl_record_identity(embl_txt)
                if not _accession_matches(
                    str(record["accession"]),
                    str(embl_identity["accession_version"]),
                ):
                    raise ValueError(
                        "ENA EMBL response accession does not match the requested record"
                    )
                sequence, features = _parse_embl_record(
                    embl_txt, str(record["accession"])
                )
                if not sequence:
                    raise ValueError("ENA EMBL response contained no sequence")
                record["sequence"] = sequence
                record["sequence_length"] = len(sequence)
                record["cds_features"] = features
                record["feature_annotation_source"] = "ENA EMBL"
                record["embl_accession"] = embl_identity["accession"]
                record["embl_accession_version"] = embl_identity[
                    "accession_version"
                ]
                record["embl_declared_length"] = embl_identity["declared_length"]
                fetched_count += 1
                if features:
                    annotated_count += 1
                else:
                    # Whole-record bytes without a verifiable CDS location are
                    # useful evidence, but they are not a design-ready CDS. The
                    # next recovery is the next ranked metadata accession, not
                    # selecting bases by apparent coding length.
                    fetch_failures.append(
                        {
                            "accession": record.get("accession"),
                            "stage": "cds_annotation",
                            "error": "ENA EMBL record contains no CDS feature",
                            "error_type": "cds_feature_missing",
                            "same_accession_retry_allowed": False,
                            "retryable": True,
                            "retry_scope": "next_ranked_metadata_accession",
                            "fallback_allowed": True,
                            "recommended_action": (
                                "fetch the next accession in metadata_rank order"
                            ),
                        }
                    )
            except Exception as embl_exc:
                # Preserve whole-record sequence evidence when the richer EMBL
                # view is temporarily unavailable, but never invent features.
                try:
                    fasta_txt = _http_get(
                        f"{FASTA_BASE}/{urllib.parse.quote(record['accession'])}"
                    )
                    header, sequence = _parse_fasta(fasta_txt)
                    if sequence:
                        record["fasta_header"] = header
                        record["sequence"] = sequence
                        record["sequence_length"] = len(sequence)
                        record["cds_features"] = []
                        fetched_count += 1
                        fallback_fasta_count += 1
                    else:
                        raise ValueError("ENA FASTA response contained no sequence")
                except Exception as fasta_exc:
                    # A single record failure must not drop the whole result set,
                    # but it must remain visible and must not be reported as a
                    # complete success.
                    fetch_failures.append(
                        {
                            "accession": record.get("accession"),
                            "stage": "embl_and_fasta",
                            "embl": _exception_payload(embl_exc),
                            "fasta": _exception_payload(fasta_exc),
                        }
                    )
                    continue
                fetch_failures.append(
                    {
                        "accession": record.get("accession"),
                        "stage": "embl_annotation",
                        "fallback": "fasta_sequence_only",
                        "embl": _exception_payload(embl_exc),
                    }
                )

        skipped_records = records[effective_fetch_limit:]
        if skipped_records:
            fetch_failures.append(
                {
                    "stage": "fetch_limit",
                    "error": (
                        f"Skipped {len(skipped_records)} records after the safe fetch "
                        f"limit of {effective_fetch_limit}; select accessions and rerun "
                        "with --accession."
                    ),
                    "accessions": [record.get("accession") for record in skipped_records],
                    "retryable": True,
                    "fallback_allowed": True,
                }
            )

    status = "partial" if fetch_failures else "success"

    return {
        "status": status,
        "provider": "ena",
        "database": "ena_sequence",
        "query": query,
        "requested_target_raw": intent.requested_target_raw,
        "identity_term": effective_query,
        "organism": organism,
        "effective_organism": effective_organism,
        "search_intent": intent.model_dump(mode="json"),
        "requested_accessions": requested_accessions,
        "exact": effective_exact,
        "term": term,
        "effective_term": effective_term,
        "metadata_backend": metadata_backend,
        "search_attempts": search_attempts,
        "search_warnings": search_warnings,
        "total_found": len(records),
        "portal_candidates_scanned": portal_candidates_scanned,
        "metadata_candidates_scanned": metadata_candidates_scanned,
        "records": records,
        "fetch_summary": {
            "requested": min(len(records), effective_fetch_limit) if fetch_fasta else 0,
            "fetched": fetched_count,
            "annotated": annotated_count,
            "fasta_fallback": fallback_fasta_count,
            "skipped": max(0, len(records) - effective_fetch_limit) if fetch_fasta else 0,
            "failures": fetch_failures,
        },
        "error": None,
    }


def _prepare_exact_cds_export(
    result: dict[str, Any],
    output_path: str,
) -> tuple[dict[str, Any], str]:
    """Select one provable complete CDS from one exact ENA accession.

    This is deliberately separate from ``--output-fasta``.  The latter remains
    a candidate/whole-record export, while this path is suitable for a
    standalone exact-CDS reference only after every coordinate and identity
    check below succeeds.
    """

    requested_accessions = [
        str(value or "").strip()
        for value in (result.get("requested_accessions") or [])
        if str(value or "").strip()
    ]
    if len(requested_accessions) != 1:
        raise ENAExactCDSExportError(
            "--output-cds-fasta requires exactly one requested accession",
            reason="single_exact_accession_required",
        )
    requested_accession = requested_accessions[0]

    records = [record for record in (result.get("records") or []) if isinstance(record, dict)]
    matching_records = [
        record
        for record in records
        if _accession_matches(
            requested_accession,
            str(record.get("embl_accession_version") or ""),
        )
    ]
    if len(matching_records) != 1:
        reason = (
            "exact_accession_not_found"
            if not matching_records
            else "ambiguous_exact_accession_records"
        )
        raise ENAExactCDSExportError(
            "Exact CDS export requires one EMBL-verified record matching the requested accession",
            reason=reason,
        )
    record = matching_records[0]
    if record.get("feature_annotation_source") != "ENA EMBL":
        raise ENAExactCDSExportError(
            "Exact CDS export requires ENA EMBL feature annotations",
            reason="unverified_feature_annotation_source",
        )

    parent_sequence = re.sub(
        r"\s+", "", str(record.get("sequence") or "")
    ).upper()
    if not parent_sequence or re.search(r"[^ACGTRYKMSWBDHVN]", parent_sequence):
        raise ENAExactCDSExportError(
            "Exact CDS export requires a complete IUPAC DNA parent sequence",
            reason="invalid_parent_sequence",
        )
    declared_length = _positive_int(record.get("embl_declared_length"))
    if declared_length is None or declared_length != len(parent_sequence):
        raise ENAExactCDSExportError(
            "ENA EMBL declared length does not match the fetched parent sequence",
            reason="parent_length_mismatch",
        )
    metadata_length = _positive_int(record.get("length"))
    if metadata_length is not None and metadata_length != len(parent_sequence):
        raise ENAExactCDSExportError(
            "ENA metadata length does not match the fetched parent sequence",
            reason="metadata_length_mismatch",
        )

    eligible: list[tuple[dict[str, Any], str, int, int]] = []
    for feature in record.get("cds_features") or []:
        if not isinstance(feature, dict):
            continue
        if str(feature.get("feature_type") or "").strip().upper() != "CDS":
            continue
        location = str(feature.get("location") or "").strip()
        inferred_strand = _insdc_location_strand(location)
        declared_strand = feature.get("strand")
        if inferred_strand not in (-1, 1) or declared_strand != inferred_strand:
            continue
        codon_start = feature.get("codon_start")
        if codon_start is None:
            codon_start = 1
        if codon_start != 1:
            continue
        if (
            bool(feature.get("partial"))
            or bool(feature.get("pseudo"))
            or "<" in location
            or ">" in location
        ):
            continue
        try:
            cds_sequence = extract_insdc_location(parent_sequence, location)
        except ValueError:
            continue
        cds_sequence = re.sub(r"\s+", "", cds_sequence).upper()
        if (
            not cds_sequence
            or len(cds_sequence) % 3 != 0
            or re.search(r"[^ACGTRYKMSWBDHVN]", cds_sequence)
        ):
            continue
        eligible.append((feature, cds_sequence, inferred_strand, codon_start))

    if len(eligible) != 1:
        reason = (
            "complete_cds_feature_not_found"
            if not eligible
            else "ambiguous_complete_cds_features"
        )
        raise ENAExactCDSExportError(
            "Exact CDS export requires one complete, non-pseudo CDS feature",
            reason=reason,
        )

    feature, cds_sequence, strand, codon_start = eligible[0]
    feature_id = str(feature.get("feature_id") or "").strip()
    location = str(feature.get("location") or "").strip()
    if not feature_id:
        raise ENAExactCDSExportError(
            "Exact CDS export requires a stable feature ID",
            reason="cds_feature_id_missing",
        )
    accession = str(record.get("embl_accession_version") or "").strip()
    evidence = {
        "accession": accession,
        "feature_id": feature_id,
        "location": location,
        "strand": strand,
        "codon_start": codon_start,
        "length": len(cds_sequence),
        "sha256": _sequence_sha256(cds_sequence),
        "sequence": cds_sequence,
        "output_path": output_path,
        "parent_length": len(parent_sequence),
        "parent_sha256": _sequence_sha256(parent_sequence),
    }
    return evidence, cds_sequence


def _render_fasta(header: str, sequence: str) -> str:
    lines = [f">{header}"]
    lines.extend(sequence[index : index + 80] for index in range(0, len(sequence), 80))
    return "\n".join(lines) + "\n"


def _atomic_write_text(path: str, content: str) -> None:
    target = os.path.abspath(path)
    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=f".{os.path.basename(target)}.",
        suffix=".tmp",
        dir=parent,
    )
    try:
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def _remove_stale_output(path: str) -> None:
    if not path:
        return
    try:
        os.unlink(os.path.abspath(path))
    except FileNotFoundError:
        pass


def _write_outputs(
    result: dict[str, Any],
    output: str,
    output_fasta: str,
    output_cds_fasta: str = "",
    exact_cds_sequence: str = "",
) -> dict[str, str]:
    files: dict[str, str] = {}
    if output_fasta:
        lines: list[str] = []
        for record in result.get("records", []):
            seq = record.get("sequence")
            if not seq:
                continue
            acc = record.get("accession") or "unknown"
            title = record.get("title") or ""
            lines.append(f">{acc} {title}".rstrip())
            for i in range(0, len(seq), 80):
                lines.append(seq[i : i + 80])
        content = "\n".join(lines) + ("\n" if lines else "")
        if lines:
            _atomic_write_text(output_fasta, content)
            files["fasta"] = output_fasta
        else:
            # No empty placeholder is evidence. Remove a prior FASTA so the
            # caller cannot mistake stale sequence bytes for this run.
            _remove_stale_output(output_fasta)
    if output_cds_fasta:
        exact_export = result.get("exact_cds_export")
        if exact_cds_sequence and isinstance(exact_export, dict):
            if exact_export.get("output_path") != output_cds_fasta:
                raise ENAExactCDSExportError(
                    "Exact CDS evidence output_path does not match --output-cds-fasta",
                    reason="reference_output_path_mismatch",
                )
            header = (
                f"{exact_export['accession']}|{exact_export['feature_id']}|exact_CDS "
                f"location={exact_export['location']} strand={exact_export['strand']} "
                f"codon_start={exact_export['codon_start']}"
            )
            content = _render_fasta(header, exact_cds_sequence)
            _atomic_write_text(output_cds_fasta, content)
            files["reference_fasta"] = output_cds_fasta
        else:
            _remove_stale_output(output_cds_fasta)
    if output:
        files["main"] = output
        result["output_files"] = dict(files)
        _atomic_write_text(
            output,
            json.dumps(result, ensure_ascii=False, indent=2) + "\n",
        )
    return files


def main() -> int:
    parser = argparse.ArgumentParser(description="Search EBI ENA nucleotide records")
    parser.add_argument("--query")
    parser.add_argument(
        "--accession",
        dest="accessions",
        action="append",
        help=(
            "Fetch a selected ENA accession; repeat for multiple accessions. "
            "When --query is also present, accession mode takes precedence and "
            "the query is retained only as requested-target provenance."
        ),
    )
    parser.add_argument("--organism", default="")
    parser.add_argument("--exact", action="store_true")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--fetch-fasta", action="store_true")
    parser.add_argument(
        "--fetch-limit",
        type=int,
        default=DEFAULT_FETCH_LIMIT,
        help=(
            "Maximum records fetched per call (default 5); list metadata first, "
            "then use --accession for selected records"
        ),
    )
    parser.add_argument("--output", default="")
    parser.add_argument("--output-fasta", default="")
    parser.add_argument(
        "--output-cds-fasta",
        default="",
        help=(
            "Write one EMBL-verified complete CDS from exactly one accession. "
            "Unlike --output-fasta, this never writes a whole accession record."
        ),
    )
    args = parser.parse_args()

    if not str(args.query or "").strip() and not args.accessions:
        error = {
            "status": "error",
            "provider": "ena",
            "database": "ena_sequence",
            "query": "",
            "requested_target_raw": "",
            "requested_accessions": [],
            "records": [],
            "error": "Provide --query, --accession, or both.",
            "error_type": "invalid_input",
            "decision_owner": "agent",
            "retryable": True,
            "fallback_allowed": False,
        }
        try:
            _write_outputs(
                error,
                args.output,
                args.output_fasta,
                args.output_cds_fasta,
            )
        except Exception as write_exc:  # noqa: BLE001
            error["output_error"] = str(write_exc)
        print(json.dumps(error, ensure_ascii=False))
        return 2

    try:
        result = search_ena(
            query=args.query or "",
            organism=args.organism,
            exact=args.exact,
            limit=args.limit,
            fetch_fasta=bool(
                args.fetch_fasta
                or args.output_fasta
                or args.output_cds_fasta
                or args.accessions
            ),
            accessions=args.accessions,
            fetch_limit=args.fetch_limit,
        )
    except Exception as exc:  # noqa: BLE001
        error = {
            "status": "error",
            "provider": "ena",
            "database": "ena_sequence",
            "query": args.query or "",
            "requested_target_raw": (
                args.query or ", ".join(args.accessions or [])
            ),
            "identity_term": None,
            "organism": args.organism,
            "effective_organism": None,
            "requested_accessions": list(args.accessions or []),
            "total_found": 0,
            "records": [],
            "error": str(exc),
            **_exception_payload(exc),
        }
        try:
            _write_outputs(
                error,
                args.output,
                args.output_fasta,
                args.output_cds_fasta,
            )
        except Exception as write_exc:  # noqa: BLE001
            error["output_error"] = str(write_exc)
        print(json.dumps(error, ensure_ascii=False))
        return 1

    exact_cds_sequence = ""
    if args.output_cds_fasta:
        try:
            exact_cds_export, exact_cds_sequence = _prepare_exact_cds_export(
                result,
                args.output_cds_fasta,
            )
            result["exact_cds_export"] = exact_cds_export
        except Exception as exc:  # noqa: BLE001
            error = {
                "status": "error",
                "provider": "ena",
                "database": "ena_sequence",
                "query": args.query or "",
                "requested_target_raw": result.get("requested_target_raw"),
                "identity_term": result.get("identity_term"),
                "organism": args.organism,
                "effective_organism": result.get("effective_organism"),
                "requested_accessions": result.get("requested_accessions") or [],
                "total_found": result.get("total_found", 0),
                "records": result.get("records") or [],
                "results_brief": [],
                "error": str(exc),
                **_exception_payload(exc),
            }
            try:
                _write_outputs(
                    error,
                    args.output,
                    args.output_fasta,
                    args.output_cds_fasta,
                )
            except Exception as write_exc:  # noqa: BLE001
                error["output_error"] = str(write_exc)
            print(json.dumps(error, ensure_ascii=False))
            return 1

    try:
        files = _write_outputs(
            result,
            args.output,
            args.output_fasta,
            args.output_cds_fasta,
            exact_cds_sequence,
        )
    except Exception as exc:  # noqa: BLE001
        error = {
            "status": "error",
            "provider": "ena",
            "database": "ena_sequence",
            "query": args.query or "",
            "requested_target_raw": result.get("requested_target_raw"),
            "identity_term": result.get("identity_term"),
            "organism": args.organism,
            "effective_organism": result.get("effective_organism"),
            "requested_accessions": list(args.accessions or []),
            "total_found": result.get("total_found", 0),
            "records": [],
            "error": str(exc),
            "error_type": "output_write_error",
            "retryable": False,
            "fallback_allowed": False,
        }
        print(json.dumps(error, ensure_ascii=False))
        return 1
    if files:
        result["output_files"] = files
        query_label = args.query or ", ".join(args.accessions or [])
        summary = {
            "status": result["status"],
            "provider": "ena",
            "database": "ena_sequence",
            "query": args.query or "",
            "summary": (
                f"Found {result['total_found']} ENA nucleotide records for "
                f"'{query_label}'"
            ),
            "total_found": result["total_found"],
            "requested_accessions": result.get("requested_accessions") or [],
            "requested_target_raw": result.get("requested_target_raw"),
            "identity_term": result.get("identity_term"),
            "effective_organism": result.get("effective_organism"),
            "metadata_backend": result.get("metadata_backend"),
            "effective_term": result.get("effective_term"),
            "search_attempts": result.get("search_attempts") or [],
            "search_warnings": result.get("search_warnings") or [],
            "output_files": files,
            "fetch_summary": result.get("fetch_summary"),
            "exact_cds_export": result.get("exact_cds_export"),
            "records": result.get("records") or [],
            "results_brief": [
                {
                    "accession": r["accession"],
                    "title": r["title"],
                    "organism": r["organism"],
                    "length": r["length"],
                    "source_database": r["source_database"],
                    "source_sequence_type": r["source_sequence_type"],
                    "cds_feature_count": len(r.get("cds_features") or []),
                    "metadata_rank": r.get("metadata_rank"),
                    "recommended_for_fetch": bool(r.get("recommended_for_fetch")),
                }
                for r in result["records"][:20]
            ],
            "error": result.get("error"),
        }
        print(json.dumps(summary, ensure_ascii=False))
    else:
        print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("status") in {"success", "partial"} else 1


if __name__ == "__main__":
    sys.exit(main())
