#!/usr/bin/env python3
"""Search UniProt REST API for protein sequences.

Usage:
    python search_uniprot.py --query "TARGET_GENE" --organism "SOURCE_ORGANISM" --limit 10

Output: JSON to stdout.
"""

import argparse
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

_SCRIPT_FILE = globals().get("__file__")
# Some contract-focused tests execute this module source directly. In that
# context Python intentionally does not define ``__file__``; the repository
# working directory is the only available import anchor.
_REPO_ROOT = (
    Path(str(_SCRIPT_FILE)).resolve().parents[3]
    if _SCRIPT_FILE
    else Path.cwd().resolve()
)
if (_REPO_ROOT / "contracts").is_dir() and str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from contracts.sequence_discovery import TargetIntentV1, derive_target_intent

try:
    import requests
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except ImportError:
    print(json.dumps({"error": "requests library not installed. Run: pip install requests"}))
    sys.exit(1)

UNIPROT_SEARCH_URL = "https://rest.uniprot.org/uniprotkb/search"
NETWORK_RETRY_DELAYS_SECONDS = (3, 8, 15)
RETRYABLE_HTTP_STATUS_CODES = {429, 500, 502, 503, 504}
# ``--query`` is documented as a protein-name search.  Keep that semantic at
# the API boundary instead of sending a broad all-fields query where unrelated
# metadata can satisfy different words independently.  Exact identifiers use a
# separate, field-scoped expression below.
_UNIPROT_ACCESSION_RE = re.compile(
    r"(?:[OPQ][0-9][A-Z0-9]{3}[0-9]|"
    r"[A-NR-Z][0-9][A-Z][A-Z0-9]{2}[0-9](?:[A-Z][A-Z0-9]{2}[0-9])?)",
    re.IGNORECASE,
)
# UniProt does not hard-ban like NCBI (it returns 429 + Retry-After, already
# honored below), but a small proactive floor keeps us from bursting.
_RATE_BUCKET = "uniprot"
_MIN_INTERVAL_SECONDS = 0.25


def _polite_wait(bucket: str = _RATE_BUCKET, min_interval: float = _MIN_INTERVAL_SECONDS) -> None:
    """Best-effort cross-process throttle: guarantee >= min_interval between
    consecutive requests sharing `bucket`, coordinated via a lock-guarded
    timestamp file in the temp dir. Never raises."""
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


def _default_fasta_output_path(output_file: str) -> str:
    path = Path(output_file)
    stem = path.stem
    if stem.endswith("_uniprot_results"):
        stem = stem[: -len("_uniprot_results")] + "_uniprot_sequences"
    elif "_uniprot_results_" in stem:
        stem = stem.replace("_uniprot_results_", "_uniprot_sequences_", 1)
    else:
        stem = f"{stem}_sequences"
    return str(path.with_name(f"{stem}.fasta"))


def _fasta_header(result: dict) -> str:
    parts = [
        str(result.get("accession") or "unknown_accession"),
        str(result.get("protein_name") or "unknown_protein").replace("\n", " "),
        f"organism={str(result.get('organism') or 'unknown').replace(chr(10), ' ')}",
    ]
    gene_names = result.get("gene_names") or []
    if gene_names:
        parts.append("genes=" + ",".join(str(item) for item in gene_names))
    return "|".join(parts)


def _wrap_sequence(sequence: str, width: int = 80) -> str:
    compact = "".join(str(sequence or "").split())
    return "\n".join(compact[index : index + width] for index in range(0, len(compact), width))


def write_fasta(results: list[dict], output_fasta: str, *, max_records: int = 20) -> int:
    """Write a deterministic FASTA artifact only for current sequence hits.

    Callers may reuse a run directory.  Always opening the requested path
    would expose an empty FASTA as a current search artifact.  Remove any stale
    path instead when this search has no sequence-bearing records.
    """
    os.makedirs(os.path.dirname(output_fasta) or ".", exist_ok=True)
    sequence_results = [
        result for result in results[:max_records] if str(result.get("sequence") or "").strip()
    ]
    if not sequence_results:
        try:
            os.unlink(output_fasta)
        except FileNotFoundError:
            pass
        return 0
    with open(output_fasta, "w") as handle:
        for result in sequence_results:
            handle.write(f">{_fasta_header(result)}\n")
            handle.write(_wrap_sequence(str(result.get("sequence") or "")))
            handle.write("\n")
    return len(sequence_results)


def _fallback_query_expression(raw_query: str) -> str:
    """Build the one bounded provider fallback for a valid empty search.

    This deliberately reuses the immutable user-authored text verbatim.  It
    does not invent aliases, variants, parent proteins, or synonyms; the
    provider's ordinary free-text search is simply used once when its strict
    field query yielded no records.
    """

    return _quoted_query_value(raw_query)


def _normalize_query_key(query: str) -> str:
    return " ".join(query.lower().replace("_", " ").replace("-", " ").split())


def canonical_query(query: str) -> str:
    """Return the user's target without target-specific alias substitution."""

    return str(query or "").strip()


def _quoted_query_value(value: str) -> str:
    """Quote one literal value for UniProt's query grammar."""

    escaped = str(value or "").replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _organism_query_expression(value: str) -> str:
    """Compile an organism constraint that tolerates inserted rank labels.

    UniProt scientific names can insert subspecies or strain text between the
    genus and the requested epithet (for example, a requested binomial may be
    represented as ``Genus species subsp. epithet``).  Keep the exact phrase
    first, then allow a conjunction of the same user-authored tokens.  No taxon
    alias is invented here.
    """

    exact = f"organism_name:{_quoted_query_value(value)}"
    tokens = list(
        dict.fromkeys(
            token
            for token in re.findall(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value)
            if token
        )
    )
    if len(tokens) < 2:
        return exact
    token_expression = " AND ".join(
        f"organism_name:{_quoted_query_value(token)}" for token in tokens
    )
    return f"({exact} OR ({token_expression}))"


def _looks_like_uniprot_accession(value: str) -> bool:
    return bool(_UNIPROT_ACCESSION_RE.fullmatch(str(value or "").strip()))


def _target_query_expression(
    value: str,
    *,
    exact: bool,
    inferred_gene_hint: str = "",
    discovery_terms: list[str] | None = None,
) -> str:
    """Compile the CLI target into explicit UniProtKB search fields.

    A normal ``--query`` is a protein-name query.  ``--exact`` additionally
    considers entry and gene identifiers, while only adding the accession
    field when the value has a valid UniProt accession shape (UniProt rejects
    malformed accession filters for the entire OR expression).
    """

    literal = _quoted_query_value(value)
    if not exact:
        ordered_terms = list(dict.fromkeys([value, *(discovery_terms or [])]))
        fields = [
            f"protein_name:{_quoted_query_value(term)}"
            for term in ordered_terms
            if str(term).strip()
        ]
        if inferred_gene_hint:
            fields.append(f"gene_exact:{_quoted_query_value(inferred_gene_hint)}")
        elif re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*", value):
            # A one-token request may be a gene symbol even when the user types
            # it in lowercase. UniProt's protein_name branch alone can then omit
            # an exact gene record. Add the same literal as a provider-scoped
            # query without rewriting the immutable target or asserting that it
            # is biologically a gene; evidence ranking and review remain the
            # authority for identity.
            fields.append(f"gene_exact:{_quoted_query_value(value)}")
        return fields[0] if len(fields) == 1 else "(" + " OR ".join(fields) + ")"

    fields = [f"id:{literal}", f"gene_exact:{literal}", f"protein_name:{literal}"]
    if _looks_like_uniprot_accession(value):
        fields.insert(0, f"accession:{literal}")
    return "(" + " OR ".join(fields) + ")"


def _error_result(
    *,
    error: str,
    query: str,
    error_type: str,
    retryable: bool = False,
    fallback_allowed: bool = False,
    hint: str = "",
    attempts: int = 1,
    max_attempts: int = 1,
) -> dict:
    """Build a structured error contract for the executor.

    The caller should not retry the same UniProt endpoint with curl/wget when
    this script has already classified the failure as a sandbox/network issue.
    """

    return {
        "status": "error",
        "provider": "uniprot",
        "database": "uniprotkb",
        "error": error,
        "error_type": error_type,
        "retryable": retryable,
        "fallback_allowed": fallback_allowed,
        "hint": hint,
        "endpoint": UNIPROT_SEARCH_URL,
        "attempts": attempts,
        "max_attempts": max_attempts,
        "query": query,
        "total_found": 0,
        "results": [],
    }


def _network_hint() -> str:
    return (
        "UniProt external access failed inside the sandbox. Do not retry the "
        "same endpoint with curl/wget/no-check-certificate; this script already "
        "performed delayed network retries. Report the external dependency "
        "failure, ask for review, or retry later after environment network/"
        "proxy/DNS is fixed."
    )


def _network_error_type(exc: requests.exceptions.RequestException) -> str:
    if isinstance(exc, requests.exceptions.Timeout):
        return "network_timeout"
    if isinstance(exc, requests.exceptions.SSLError):
        return "network_tls"
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "network_connection"
    return "network_request"


def _request_with_retries(params: dict) -> tuple[requests.Response | None, dict | None]:
    """Call UniProt with delayed retries for transient network/API failures."""

    max_attempts = 1 + len(NETWORK_RETRY_DELAYS_SECONDS)
    last_error: requests.exceptions.RequestException | None = None
    last_error_type = "network_request"

    for attempt in range(1, max_attempts + 1):
        try:
            _polite_wait()
            resp = requests.get(
                UNIPROT_SEARCH_URL,
                params=params,
                timeout=30,
            )
        except requests.exceptions.RequestException as exc:
            last_error = exc
            last_error_type = _network_error_type(exc)
            if attempt < max_attempts:
                time.sleep(NETWORK_RETRY_DELAYS_SECONDS[attempt - 1])
                continue
            return None, {
                "error": f"UniProt API {last_error_type} after {attempt} attempts: {exc}",
                "error_type": last_error_type,
                "attempts": attempt,
                "max_attempts": max_attempts,
            }

        # Transport-owned metadata, never an HTTP header or status-code guess.
        # Keep the (response, error) ABI while preserving the actual attempt
        # that returned this response, including permanent HTTP failures.
        resp._aio_uniprot_retry_budget = (attempt, max_attempts)
        if resp.status_code in RETRYABLE_HTTP_STATUS_CODES and attempt < max_attempts:
            retry_after = resp.headers.get("Retry-After")
            try:
                delay = int(retry_after) if retry_after else NETWORK_RETRY_DELAYS_SECONDS[attempt - 1]
            except ValueError:
                delay = NETWORK_RETRY_DELAYS_SECONDS[attempt - 1]
            time.sleep(min(delay, 30))
            continue

        return resp, None

    return None, {
        "error": f"UniProt API request failed after {max_attempts} attempts: {last_error}",
        "error_type": last_error_type,
        "attempts": max_attempts,
        "max_attempts": max_attempts,
    }


def _response_retry_budget(response: requests.Response | None) -> tuple[int, int]:
    """Read only counters written by our transport loop, not provider headers.

    Directly mocked responses have no observed retry history. Preserve the
    conservative single-attempt default rather than inventing an exhausted
    four-attempt observation from a retryable HTTP status alone.
    """
    budget = getattr(response, "_aio_uniprot_retry_budget", None)
    maximum = 1 + len(NETWORK_RETRY_DELAYS_SECONDS)
    if (isinstance(budget, tuple) and len(budget) == 2
        and type(budget[0]) is int and type(budget[1]) is int
        and 1 <= budget[0] <= maximum and budget[1] == maximum):
        return budget
    return 1, 1


def _exact_match_result(result: dict, query: str) -> bool:
    needle = _normalize_query_key(query)
    if not needle:
        return False
    values = [
        str(result.get("accession") or ""),
        str(result.get("entry_name") or ""),
        str(result.get("protein_name") or ""),
        *[str(item) for item in result.get("gene_names") or []],
    ]
    normalized_values = {_normalize_query_key(value) for value in values if value}
    return needle in normalized_values


def _result_match_score(result: dict, intent: TargetIntentV1) -> int:
    """Rank exact structured evidence ahead of incidental name mentions."""

    identity = _normalize_query_key(intent.identity_term)
    gene_hint = _normalize_query_key(intent.gene_hint or "")
    protein_name = _normalize_query_key(str(result.get("protein_name") or ""))
    aliases = {
        _normalize_query_key(str(item))
        for item in result.get("aliases") or []
        if str(item).strip()
    }
    gene_names = {
        _normalize_query_key(str(item))
        for item in result.get("gene_names") or []
        if str(item).strip()
    }
    organism = _normalize_query_key(str(result.get("organism") or ""))
    requested_organism = _normalize_query_key(intent.organism_term or "")

    score = 0
    if gene_hint and gene_hint in gene_names:
        score += 200
    if identity and identity in gene_names:
        score += 160
    if identity and protein_name == identity:
        score += 140
    elif identity and identity in aliases:
        score += 120
    elif identity and any(identity in alias for alias in aliases):
        score += 80 + min(len(identity.split()), 10)
    elif identity and identity in protein_name:
        score += 40
    for discovery_term in intent.discovery_terms:
        discovery = _normalize_query_key(discovery_term)
        if not discovery or discovery == identity:
            continue
        if discovery in gene_names:
            score = max(score, 130)
        elif discovery == protein_name:
            score = max(score, 115)
        elif discovery in aliases:
            score = max(score, 105)
        elif any(discovery in alias for alias in aliases):
            # Prefer a longer user-derived phrase over a one-token overlap.
            # This resolves provider ties such as a shared source nickname
            # without inventing an accession or target alias.
            score = max(score, 75 + min(len(discovery.split()), 10))
        elif discovery in protein_name:
            score = max(score, 35)
    requested_organism_tokens = set(requested_organism.split())
    organism_tokens = set(organism.split())
    if requested_organism and (
        requested_organism == organism
        or requested_organism in organism
        or organism in requested_organism
        or requested_organism_tokens.issubset(organism_tokens)
    ):
        score += 30
    return score


def _result_match_evidence(result: dict, intent: TargetIntentV1) -> list[str]:
    identity = _normalize_query_key(intent.identity_term)
    gene_hint = _normalize_query_key(intent.gene_hint or "")
    protein_name = _normalize_query_key(str(result.get("protein_name") or ""))
    aliases = {
        _normalize_query_key(str(item))
        for item in result.get("aliases") or []
        if str(item).strip()
    }
    gene_names = {
        _normalize_query_key(str(item))
        for item in result.get("gene_names") or []
        if str(item).strip()
    }
    evidence: list[str] = []
    if gene_hint and gene_hint in gene_names:
        evidence.append("exact_gene_name")
    if identity and identity in gene_names:
        evidence.append("exact_identity_gene_name")
    if identity and protein_name == identity:
        evidence.append("exact_protein_name")
    if identity and identity in aliases:
        evidence.append("exact_provider_alias")
    elif identity and any(identity in alias for alias in aliases):
        evidence.append("lexical_identity_alias_contains_term")
    for discovery_term in intent.discovery_terms:
        discovery = _normalize_query_key(discovery_term)
        if not discovery or discovery == identity:
            continue
        if discovery in gene_names:
            evidence.append("exact_lexical_discovery_gene_name")
        if discovery == protein_name:
            evidence.append("exact_lexical_discovery_protein_name")
        if discovery in aliases:
            evidence.append("exact_lexical_discovery_alias")
        elif any(discovery in alias for alias in aliases):
            evidence.append("lexical_discovery_alias_contains_term")
    return list(dict.fromkeys(evidence))


def _has_fallback_target_evidence(result: dict, intent: TargetIntentV1) -> bool:
    """Keep free-text fallback hits only when the target is visibly present.

    UniProt's free-text index can match arbitrary annotation prose.  Such
    records are not sequence candidates for the requested target, even when
    the provider ranks them highly.  Require the immutable identity term to
    occur in a name, alias, gene, accession, or entry identifier and retain
    the normal local evidence ranking for review.
    """

    identity = _normalize_query_key(intent.identity_term)
    if not identity:
        return False
    values = [
        str(result.get("accession") or ""),
        str(result.get("entry_name") or ""),
        str(result.get("protein_name") or ""),
        *[str(item) for item in result.get("aliases") or []],
        *[str(item) for item in result.get("gene_names") or []],
    ]
    normalized = [_normalize_query_key(value) for value in values if value]
    return any(identity == value or identity in value for value in normalized)


def search_uniprot(query: str, organism: str = "", gene: str = "",
                   reviewed: bool = False, limit: int = 20, exact: bool = False) -> dict:
    """Search UniProt and return structured results."""
    query_parts = []
    raw_query = canonical_query(query)
    effective_exact = bool(exact or _looks_like_uniprot_accession(raw_query))
    if effective_exact:
        intent = TargetIntentV1(
            requested_target_raw=raw_query or "unspecified",
            identity_term=raw_query or "unspecified",
        )
    else:
        try:
            intent = derive_target_intent(raw_query)
        except ValueError:
            intent = TargetIntentV1(
                requested_target_raw="unspecified",
                identity_term="unspecified",
            )
    effective_query = raw_query if effective_exact else (intent.identity_term if raw_query else "")
    inferred_gene_hint = "" if effective_exact or gene else str(intent.gene_hint or "")
    identity_tokens = [
        token.strip(" ,;:.()[]{}").casefold()
        for token in intent.identity_term.split()
        if token.strip(" ,;:.()[]{}")
    ]
    query_gene_hint = inferred_gene_hint
    if (
        query_gene_hint
        and len(identity_tokens) > 2
        and query_gene_hint.casefold() not in {identity_tokens[0], identity_tokens[-1]}
    ):
        # An identifier embedded inside a descriptive phrase is useful for
        # local ranking but too broad for a provider-level gene OR clause.  A
        # query such as FLP would otherwise crowd out the role-bearing protein
        # matches with unrelated exact gene symbols.
        query_gene_hint = ""
    inferred_organism = "" if effective_exact else str(intent.organism_term or "")
    if (
        organism
        and inferred_organism
        and _normalize_query_key(organism) != _normalize_query_key(inferred_organism)
    ):
        return _error_result(
            error=(
                "Conflicting organism constraints: the target implies "
                f"'{inferred_organism}' but --organism specifies '{organism}'."
            ),
            query=query,
            error_type="invalid_input",
            retryable=False,
            fallback_allowed=False,
            hint="Use one consistent organism constraint or remove the redundant option.",
        )
    effective_organism = organism or inferred_organism

    if effective_query:
        query_parts.append(
            _target_query_expression(
                effective_query,
                exact=effective_exact,
                inferred_gene_hint=query_gene_hint,
                discovery_terms=intent.discovery_terms,
            )
        )
    if gene:
        query_parts.append(f"(gene_exact:{_quoted_query_value(gene)})")
    if effective_organism:
        query_parts.append(_organism_query_expression(effective_organism))
    if reviewed:
        query_parts.append("(reviewed:true)")

    if not query_parts:
        return _error_result(
            error="No search criteria provided",
            query=query,
            error_type="invalid_input",
            retryable=False,
            fallback_allowed=False,
            hint="Provide at least one search criterion such as query, gene, or organism.",
        )

    final_query = " AND ".join(query_parts)
    params = {
        "query": final_query,
        "format": "json",
        # Structured OR queries can return incidental name mentions before an
        # exact gene hit. Fetch a bounded ranking window, then apply the local
        # evidence ranking below.
        "size": min(max(limit * 3, 20), 500),
    }

    resp, retry_error = _request_with_retries(params)
    if retry_error:
        return _error_result(
            error=retry_error["error"],
            query=query,
            error_type=retry_error["error_type"],
            retryable=False,
            fallback_allowed=False,
            hint=_network_hint(),
            attempts=retry_error["attempts"],
            max_attempts=retry_error["max_attempts"],
        )

    if resp is None or resp.status_code != 200:
        observed_attempts, observed_maximum = _response_retry_budget(resp)
        return _error_result(
            error=f"UniProt API returned status {getattr(resp, 'status_code', 'unknown')}",
            query=query,
            error_type="http_error",
            retryable=False,
            fallback_allowed=False,
            hint=(
                "UniProt returned a non-200 response after delayed retries for "
                "retryable HTTP statuses. Do not switch to ad-hoc curl/wget "
                "fallbacks; report the upstream API status and decide whether "
                "to retry later or ask for review."
            ),
            attempts=observed_attempts,
            max_attempts=observed_maximum,
        )

    try:
        data = resp.json()
    except (json.JSONDecodeError, ValueError):
        # HTTP 200 with a non-JSON body (UniProt abuse / maintenance / captive
        # page). Same class the NCBI skills guard against — never let it become
        # an uncaught traceback, and never treat the HTML as sequence data.
        return _error_result(
            error="UniProt returned HTTP 200 but a non-JSON body (likely an abuse/maintenance page)",
            query=query,
            error_type="invalid_response",
            retryable=False,
            fallback_allowed=False,
            hint=(
                "UniProt returned non-JSON content with a 200 status. Do not switch "
                "to ad-hoc curl/wget fallbacks; report the upstream response and "
                "decide whether to retry later or ask for review."
            ),
        )
    entries = data.get("results", [])
    fallback_attempted = False
    fallback_used = False
    fallback_error: dict | None = None
    fallback_api_query = ""
    fallback_records_received = 0

    def fallback_failure(
        *,
        error: str,
        error_type: str,
        attempts: int = 1,
        max_attempts: int = 1,
    ) -> dict:
        """Do not turn an unavailable fallback into biological no-match."""

        failure = _error_result(
            error=error,
            query=query,
            error_type=error_type,
            retryable=False,
            fallback_allowed=False,
            hint=_network_hint(),
            attempts=attempts,
            max_attempts=max_attempts,
        )
        failure.update(
            {
                "requested_target": raw_query,
                "effective_query": effective_query,
                "effective_organism": effective_organism,
                "effective_gene": gene or inferred_gene_hint,
                "search_intent": intent.model_dump(mode="json"),
                "api_query": final_query,
                "query_backend": "provider_free_text",
                "match_confidence": "provider_fallback_unavailable",
                "fallback_attempted": True,
                "fallback_used": False,
                "fallback_api_query": fallback_api_query,
                "fallback_error": {
                    "error": error,
                    "error_type": error_type,
                },
                "fallback_records_received": 0,
                "fallback_records_retained": 0,
                "exact": effective_exact,
                "exact_requested": exact,
            }
        )
        return failure

    # A strict field query is useful for deterministic ranking, but UniProt's
    # indexed fields are not complete for every fluorescent-protein record
    # (notably common labels such as mCherry).  On a valid empty result, make
    # exactly one provider-owned free-text fallback using the immutable raw
    # target.  Never do this for --exact: an exact empty result must remain a
    # definitive no-match rather than being broadened implicitly.
    if not entries and raw_query and not effective_exact:
        fallback_attempted = True
        fallback_parts = [_fallback_query_expression(raw_query)]
        if gene:
            fallback_parts.append(f"(gene_exact:{_quoted_query_value(gene)})")
        if effective_organism:
            fallback_parts.append(_organism_query_expression(effective_organism))
        if reviewed:
            fallback_parts.append("(reviewed:true)")
        fallback_api_query = " AND ".join(fallback_parts)
        fallback_params = {
            "query": fallback_api_query,
            "format": "json",
            "size": min(max(limit * 3, 20), 500),
        }
        fallback_resp, fallback_retry_error = _request_with_retries(fallback_params)
        if fallback_retry_error:
            return fallback_failure(
                error=str(fallback_retry_error.get("error") or "UniProt fallback failed"),
                error_type=str(
                    fallback_retry_error.get("error_type") or "network_request"
                ),
                attempts=int(fallback_retry_error.get("attempts") or 1),
                max_attempts=int(fallback_retry_error.get("max_attempts") or 1),
            )
        elif fallback_resp is None or fallback_resp.status_code != 200:
            observed_attempts, observed_maximum = _response_retry_budget(fallback_resp)
            return fallback_failure(
                error=(
                    "UniProt fallback returned status "
                    f"{getattr(fallback_resp, 'status_code', 'unknown')}"
                ),
                error_type="http_error",
                attempts=observed_attempts,
                max_attempts=observed_maximum,
            )
        else:
            try:
                fallback_data = fallback_resp.json()
            except (json.JSONDecodeError, ValueError):
                return fallback_failure(
                    error="UniProt fallback returned a non-JSON body",
                    error_type="invalid_response",
                )
            else:
                entries = fallback_data.get("results", [])
                fallback_records_received = len(entries)
                fallback_used = True

    results = []
    for entry in entries:
        # Extract protein name and provider-authored aliases. Provider aliases
        # are discovery evidence; they never replace the immutable user target.
        desc = entry.get("proteinDescription", {})
        if "recommendedName" in desc:
            protein_name = desc["recommendedName"]["fullName"]["value"]
        elif "submissionNames" in desc and desc["submissionNames"]:
            protein_name = desc["submissionNames"][0]["fullName"]["value"]
        else:
            protein_name = "Unknown"
        protein_aliases: list[str] = []

        def collect_name_aliases(name: object) -> None:
            if not isinstance(name, dict):
                return
            full_name = name.get("fullName") or {}
            alias = str(full_name.get("value") or "").strip()
            if alias:
                protein_aliases.append(alias)
            for short_name in name.get("shortNames") or []:
                if not isinstance(short_name, dict):
                    continue
                alias = str(short_name.get("value") or "").strip()
                if alias:
                    protein_aliases.append(alias)

        collect_name_aliases(desc.get("recommendedName"))
        for alternative in desc.get("alternativeNames") or []:
            if not isinstance(alternative, dict):
                continue
            collect_name_aliases(alternative)
        for submission in desc.get("submissionNames") or []:
            collect_name_aliases(submission)

        # Extract organism
        org = entry.get("organism", {})
        organism_name = org.get("scientificName", "Unknown")

        # Extract gene names
        gene_names = []
        for g in entry.get("genes", []):
            if "geneName" in g:
                gene_names.append(g["geneName"]["value"])
            for synonym in g.get("synonyms") or []:
                value = str((synonym or {}).get("value") or "").strip()
                if value:
                    gene_names.append(value)

        # Extract sequence
        seq_info = entry.get("sequence", {})
        sequence = seq_info.get("value", "")
        length = seq_info.get("length", 0)

        # Extract function from comments
        function_text = ""
        for comment in entry.get("comments", []):
            if comment.get("commentType") == "FUNCTION":
                texts = comment.get("texts", [])
                if texts:
                    function_text = texts[0].get("value", "")
                    break

        # Extract cross-references for EMBL (DNA sequence IDs)
        embl_ids = []
        for xref in entry.get("uniProtKBCrossReferences", []):
            if xref.get("database") == "EMBL":
                embl_ids.append(xref.get("id", ""))

        results.append({
            "accession": entry.get("primaryAccession", ""),
            "entry_name": entry.get("uniProtkbId", ""),
            "protein_name": protein_name,
            "aliases": list(dict.fromkeys(protein_aliases)),
            "organism": organism_name,
            "gene_names": gene_names,
            "length": length,
            "sequence": sequence,
            "function": function_text,
            "embl_ids": embl_ids,
        })

    for item in results:
        item["match_score"] = _result_match_score(item, intent)
        item["match_evidence"] = _result_match_evidence(item, intent)

    if fallback_used:
        # Do not expose unrelated free-text hits (for example, an annotation
        # mentioning “mCherry” on a Salmonella enzyme) as target candidates.
        results = [
            item
            for item in results
            if item.get("match_evidence") and _has_fallback_target_evidence(item, intent)
        ]

    if effective_exact:
        results = [item for item in results if _exact_match_result(item, query)]
    else:
        results.sort(
            key=lambda item: int(item.get("match_score") or 0),
            reverse=True,
        )
    results = results[:limit]

    return {
        "status": "success",
        "provider": "uniprot",
        "database": "uniprotkb",
        "query": query,
        "requested_target": raw_query,
        "effective_query": effective_query,
        "effective_organism": effective_organism,
        "effective_gene": gene or inferred_gene_hint,
        "search_intent": intent.model_dump(mode="json"),
        "api_query": final_query,
        "query_backend": "provider_free_text" if fallback_used else "structured_fields",
        "match_confidence": (
            "no_matching_identity_evidence"
            if fallback_used and not results
            else "provider_ranked_free_text"
            if fallback_used
            else "structured_field_match"
        ),
        "fallback_attempted": fallback_attempted,
        "fallback_used": fallback_used,
        "fallback_api_query": fallback_api_query,
        "fallback_error": fallback_error,
        "fallback_records_received": fallback_records_received,
        "fallback_records_retained": len(results) if fallback_used else 0,
        "exact": effective_exact,
        "exact_requested": exact,
        "total_found": len(results),
        "results": results,
        "error": None,
    }


def main():
    parser = argparse.ArgumentParser(description="Search UniProt for protein sequences")
    parser.add_argument("--query", required=True, help="Protein name to search")
    parser.add_argument("--organism", default="", help="Organism name filter")
    parser.add_argument("--gene", default="", help="Gene name filter")
    parser.add_argument("--reviewed", action="store_true", help="Only reviewed (Swiss-Prot) entries")
    parser.add_argument("--limit", type=int, default=20, help="Max results (default: 20)")
    parser.add_argument("--output", default="", help="Output JSON file for full results (recommended)")
    parser.add_argument(
        "--output-fasta",
        default="",
        help=(
            "Optional FASTA output for candidate protein sequences. If omitted "
            "and --output is set, a sibling *_uniprot_sequences*.fasta file is written."
        ),
    )
    parser.add_argument(
        "--exact",
        action="store_true",
        help="Filter results to exact accession, entry name, gene name, or protein name matches.",
    )
    args = parser.parse_args()

    result = search_uniprot(
        query=args.query,
        organism=args.organism,
        gene=args.gene,
        reviewed=args.reviewed,
        limit=args.limit,
        exact=args.exact,
    )

    # Write full results to file, stdout gets compact summary (<2KB)
    output_file = args.output
    output_fasta = args.output_fasta or (_default_fasta_output_path(output_file) if output_file else "")
    fasta_count = 0
    if output_file:
        os.makedirs(os.path.dirname(output_file) or ".", exist_ok=True)
        with open(output_file, "w") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
    if output_fasta:
        # Always materialize (or truncate) the requested FASTA, including on
        # empty/error outcomes, so stale sequence evidence cannot survive a
        # rerun in the same output directory.
        fasta_count = write_fasta(result.get("results", []), output_fasta)

    if "error" in result and result["error"]:
        summary = {
            "status": "error",
            "provider": "uniprot",
            "database": "uniprotkb",
            "query": result.get("query", args.query),
            "total_found": 0,
            "results": [],
            "error": result["error"],
            "error_type": result.get("error_type", "unknown_error"),
            "retryable": result.get("retryable", False),
            "fallback_allowed": result.get("fallback_allowed", False),
            "hint": result.get("hint", ""),
            "endpoint": result.get("endpoint", UNIPROT_SEARCH_URL),
            "attempts": result.get("attempts", 1),
            "max_attempts": result.get("max_attempts", 1),
            "summary": f"Search failed: {result['error']}",
            "output_files": {
                **({"main": output_file} if output_file else {}),
                **({"fasta": output_fasta} if output_fasta and fasta_count else {}),
            },
            "metrics": {
                "query": result.get("query", args.query),
                "effective_query": result.get("effective_query", args.query),
                "api_query": result.get("api_query", ""),
                "total_found": 0,
            },
        }
    else:
        # Build compact summary: list results without full sequences
        brief_results = []
        for r in result.get("results", []):
            brief_results.append({
                "accession": r.get("accession", ""),
                "protein_name": r.get("protein_name", ""),
                "organism": r.get("organism", ""),
                "gene_names": r.get("gene_names", []),
                "length": r.get("length", 0),
                "match_evidence": r.get("match_evidence", []),
            })
        output_files = {"main": output_file} if output_file else {}
        if output_fasta:
            if fasta_count:
                output_files["fasta"] = output_fasta
        summary = {
            "status": "success",
            "provider": "uniprot",
            "database": "uniprotkb",
            "query": result.get("query", ""),
            "total_found": result.get("total_found", 0),
            "summary": f"Found {result['total_found']} proteins for query '{result['query']}'",
            "output_files": output_files,
            "metrics": {
                "query": result.get("query", ""),
                "effective_query": result.get("effective_query", result.get("query", "")),
                "api_query": result.get("api_query", ""),
                "query_backend": result.get("query_backend", "structured_fields"),
                "match_confidence": result.get("match_confidence", "structured_field_match"),
                "fallback_attempted": result.get("fallback_attempted", False),
                "fallback_used": result.get("fallback_used", False),
                "fallback_api_query": result.get("fallback_api_query", ""),
                "fallback_records_received": result.get("fallback_records_received", 0),
                "fallback_records_retained": result.get("fallback_records_retained", 0),
                "total_found": result.get("total_found", 0),
                "fasta_records_written": fasta_count,
            },
            "results_brief": brief_results,
            "error": None,
        }
        # If no output file, include full results in stdout (backward compat)
        if not output_file:
            summary["results"] = result.get("results", [])
            del summary["results_brief"]

    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
