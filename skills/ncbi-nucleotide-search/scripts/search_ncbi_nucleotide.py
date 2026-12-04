#!/usr/bin/env python3
"""Search NCBI Nucleotide/nuccore for sequence-bearing candidates.

This script intentionally returns candidate nucleotide records. It does not
choose a final construct or rewrite a coding sequence; downstream review must
decide whether a candidate is suitable for assembly.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


_SOURCE_FILE = globals().get("__file__")
_REPO_ROOT = (
    Path(str(_SOURCE_FILE)).resolve().parents[3]
    if isinstance(_SOURCE_FILE, str) and _SOURCE_FILE.strip()
    else Path.cwd().resolve()
)
if (_REPO_ROOT / "contracts").is_dir() and str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from contracts.sequence_discovery import derive_target_intent
from contracts.sequence_identity import extract_insdc_location


EUTILS_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
USER_AGENT = "AIO-Agent/1.0 (ncbi-nucleotide-search)"


class NcbiRateLimitError(RuntimeError):
    """NCBI redirected to its misuse page or returned an IP block page.

    This remains distinct from a generic request failure so the client can
    retry briefly, then return a structured ``fallback_allowed=true`` payload
    that directs the caller to an independent source such as ENA.
    """


class NcbiInputError(ValueError):
    """A deterministic caller constraint conflict that must fail closed."""


class NcbiExactCDSExportError(ValueError):
    """The requested exact-CDS export cannot be proven unambiguously."""

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


# NCBI blocks IPs that exceed 3 req/s without an API key (10 req/s with one) and
# hard-redirects offenders (302) to misuse.ncbi.nlm.nih.gov. Keep a conservative
# floor well under 3 req/s so we never trip that block even across concurrent
# sandbox invocations.
_RATE_BUCKET = "ncbi_eutils"
_MIN_INTERVAL_SECONDS = 0.4


def _polite_wait(bucket: str = _RATE_BUCKET, min_interval: float = _MIN_INTERVAL_SECONDS) -> None:
    """Best-effort cross-process throttle: guarantee >= min_interval between
    consecutive requests sharing `bucket`, coordinated via a lock-guarded
    timestamp file in the temp dir. Rate limiting must never break a request, so
    every failure path silently returns."""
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


def _request_json(
    endpoint: str,
    params: dict[str, Any],
    *,
    attempts: int = 3,
    timeout: int = 30,
) -> dict[str, Any]:
    last_error = ""
    rate_limited = False
    url = f"{EUTILS_BASE}/{endpoint}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(1, attempts + 1):
        try:
            _polite_wait()
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                final_url = resp.geturl()
                body = resp.read().decode("utf-8", "replace")
            if "misuse.ncbi.nlm.nih.gov" in final_url or body.lstrip().lower().startswith(("<!doctype", "<html")):
                raise NcbiRateLimitError(
                    "NCBI E-utilities returned a rate-limit/abuse page (this IP is temporarily "
                    "blocked by NCBI). Set NCBI_API_KEY + NCBI_EMAIL, slow the request rate, "
                    "retry later, or provide the sequence/accession directly."
                )
            return json.loads(body)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, NcbiRateLimitError) as exc:
            last_error = str(exc)
            if isinstance(exc, NcbiRateLimitError):
                rate_limited = True
            if attempt < attempts:
                # Rate-limit failures use a longer backoff because temporary IP
                # blocks can clear after a short delay.
                backoff = min(3 * attempt, 8) if isinstance(exc, NcbiRateLimitError) else min(2 * attempt, 5)
                time.sleep(backoff)
    if rate_limited:
        raise NcbiRateLimitError(last_error or "NCBI rate-limited")
    raise RuntimeError(last_error or "NCBI request failed")


def _request_text(
    endpoint: str,
    params: dict[str, Any],
    *,
    attempts: int = 3,
    timeout: int = 45,
) -> str:
    last_error = ""
    rate_limited = False
    url = f"{EUTILS_BASE}/{endpoint}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(1, attempts + 1):
        try:
            _polite_wait()
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                final_url = resp.geturl()
                text = resp.read().decode("utf-8", "replace")
            if "misuse.ncbi.nlm.nih.gov" in final_url or text.lstrip().lower().startswith(("<!doctype", "<html")):
                raise NcbiRateLimitError(
                    "NCBI E-utilities returned a rate-limit/abuse page (this IP is temporarily "
                    "blocked by NCBI). Set NCBI_API_KEY + NCBI_EMAIL, retry later, or provide "
                    "the sequence/accession directly."
                )
            return text
        except (urllib.error.URLError, TimeoutError, UnicodeDecodeError, NcbiRateLimitError) as exc:
            last_error = str(exc)
            if isinstance(exc, NcbiRateLimitError):
                rate_limited = True
            if attempt < attempts:
                backoff = min(3 * attempt, 8) if isinstance(exc, NcbiRateLimitError) else min(2 * attempt, 5)
                time.sleep(backoff)
    if rate_limited:
        raise NcbiRateLimitError(last_error or "NCBI rate-limited")
    raise RuntimeError(last_error or "NCBI request failed")


def _query_aliases(query: str) -> list[str]:
    """Preserve the requested identity term without target-specific rewrites.

    Provider-backed aliases belong in search metadata or the reviewed workflow,
    not in a live-code table for a few familiar targets.
    """

    q = query.strip()
    return [q] if q else []


def _build_term(query: str, organism: str, exact: bool) -> str:
    q = query.replace('"', "").strip()
    if exact:
        parts = [
            f'"{q}"[Accession]',
            f'"{q}"[All Fields]',
        ]
    else:
        parts = []
        for alias in _query_aliases(q):
            parts.extend([f'"{alias}"[Title]', f'"{alias}"[Gene Name]'])
    term = "(" + " OR ".join(parts) + ")"
    if organism:
        term = f"({term}) AND {organism}[Organism]"
    return term


def _validated_accession(value: Any) -> str:
    accession = str(value or "").strip()
    if not accession or re.fullmatch(r"[A-Za-z0-9_.-]+", accession) is None:
        raise NcbiInputError(f"Invalid NCBI Nucleotide accession: {value!r}")
    return accession


def _accession_matches(requested: str, observed: str) -> bool:
    """Match one exact accession, preserving an explicitly requested version."""

    requested_key = str(requested or "").strip().upper()
    observed_key = str(observed or "").strip().upper()
    if not requested_key or not observed_key:
        return False
    if re.search(r"\.\d+$", requested_key):
        return requested_key == observed_key
    return requested_key == re.sub(r"\.\d+$", "", observed_key)


def _build_accession_term(accession: str) -> str:
    return f'"{_validated_accession(accession)}"[Accession]'


def _resolve_accession_request(
    query: str,
    accessions: list[str],
) -> tuple[str, list[str]]:
    """Return immutable target provenance and a validated exact accession.

    A target may itself carry an explicitly labelled accession. When it does,
    the separately bound ``--accession`` must agree. A generic biological name
    remains independent provenance and is intentionally not used as an
    additional NCBI filter in direct-accession mode.
    """

    requested_target = str(query or "").strip()
    if not requested_target:
        raise NcbiInputError("A non-empty NCBI Nucleotide query is required")
    requested_accessions = [_validated_accession(item) for item in accessions]
    requested_accessions = list(dict.fromkeys(requested_accessions))
    if not requested_accessions:
        raise NcbiInputError("At least one NCBI Nucleotide accession is required")
    intent = derive_target_intent(requested_target)
    if intent.accession_terms:
        inferred = [item.upper() for item in intent.accession_terms]
        supplied = [item.upper() for item in requested_accessions]
        if inferred != supplied:
            raise NcbiInputError(
                "Conflicting accession constraints: the requested target "
                f"declares {intent.accession_terms}, but --accession specifies "
                f"{requested_accessions}."
            )
    return requested_target, requested_accessions


def _source_sequence_type(title: str, biomol: str, moltype: str) -> str:
    text = _normal(" ".join([title, biomol, moltype]))
    if any(token in text for token in ("cds", "coding sequence", "mrna", "transcript")):
        return "cds_candidate"
    if any(token in text for token in ("dna", "nucleotide", "genomic", "synthetic construct")):
        return "nucleotide"
    return "unknown"


def _title_sequence_hint(title: str) -> str:
    """Return non-authoritative CDS evidence without classifying fetched bases."""

    text = _normal(title)
    if "partial cds" in text or "partial coding sequence" in text:
        return "partial_cds"
    if "cds" in text or "coding sequence" in text:
        return "cds_mentioned"
    return "none"


def _record_from_summary(summary: dict[str, Any]) -> dict[str, Any]:
    title = str(summary.get("title") or "")
    accession = (
        summary.get("accessionversion")
        or summary.get("caption")
        or summary.get("uid")
        or ""
    )
    biomol = str(summary.get("biomol") or "")
    moltype = str(summary.get("moltype") or "")
    return {
        "nuccore_id": str(summary.get("uid") or ""),
        "accession": str(accession),
        "accession_version": str(accession),
        "title": title,
        "organism": str(summary.get("organism") or ""),
        "length": int(summary.get("slen") or 0),
        "biomol": biomol,
        "moltype": moltype,
        "source_database": "NCBI Nucleotide",
        "source_sequence_type": _source_sequence_type(title, biomol, moltype),
        # EFetch rettype=fasta returns the complete accession record.  The
        # title may mention a CDS, but no feature coordinates were extracted.
        "record_role": "whole_record",
        "title_sequence_hint": _title_sequence_hint(title),
    }


def _matches_exact(record: dict[str, Any], query: str) -> bool:
    q = _normal(query)
    fields = [
        record.get("accession"),
        record.get("nuccore_id"),
        record.get("title"),
    ]
    return any(_normal(value) == q or q in _normal(value).split() for value in fields if value)


def _matches_query(record: dict[str, Any], query: str) -> bool:
    text = _normal(" ".join([str(record.get("accession") or ""), str(record.get("title") or "")]))
    return any(_normal(alias) in text for alias in _query_aliases(query))


def _parse_fasta_records(text: str) -> list[dict[str, str]]:
    records: list[dict[str, str]] = []
    header = ""
    seq_parts: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(">"):
            if header:
                records.append({"header": header, "sequence": "".join(seq_parts)})
            header = line[1:].strip()
            seq_parts = []
        else:
            seq_parts.append(re.sub(r"\s+", "", line).upper())
    if header:
        records.append({"header": header, "sequence": "".join(seq_parts)})
    return records


def _fasta_header_accessions(header: str) -> set[str]:
    """Extract exact accession/UID tokens from common NCBI FASTA headers."""

    first_field = str(header or "").strip().split(None, 1)[0]
    tokens = {
        token.strip()
        for token in re.split(r"[|]", first_field)
        if token.strip()
    }
    if first_field:
        tokens.add(first_field)
    # Database labels are not record identities. Keep numeric UIDs and tokens
    # containing a digit (ordinary NCBI accessions/accession.version values).
    return {
        token
        for token in tokens
        if token.isdigit()
        or (
            any(char.isdigit() for char in token)
            and token.lower() not in {"gb", "ref", "emb", "dbj", "gi", "lcl"}
        )
    }


def _first_qualifier(qualifiers: dict[str, list[str]], name: str) -> str | None:
    values = qualifiers.get(name) or []
    return values[0] if values else None


def _positive_int(value: Any) -> int | None:
    try:
        parsed = int(str(value or "").strip())
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _cds_feature_from_xml(
    feature: ET.Element,
    *,
    accession: str,
    index: int,
) -> dict[str, Any] | None:
    if str(feature.findtext("GBFeature_key") or "").strip().upper() != "CDS":
        return None
    location = str(feature.findtext("GBFeature_location") or "").strip()
    if not location:
        return None
    qualifiers: dict[str, list[str]] = {}
    for qualifier in feature.findall("./GBFeature_quals/GBQualifier"):
        name = str(qualifier.findtext("GBQualifier_name") or "").strip()
        if not name:
            continue
        value = str(qualifier.findtext("GBQualifier_value") or "").strip()
        qualifiers.setdefault(name, []).append(value)
    partial = "<" in location or ">" in location or "partial" in qualifiers
    return {
        "feature_id": f"{accession}:CDS:{index}",
        "feature_type": "CDS",
        "location": location,
        "strand": -1 if location.lower().startswith("complement(") else 1,
        "gene": _first_qualifier(qualifiers, "gene"),
        "product": _first_qualifier(qualifiers, "product"),
        "protein_id": _first_qualifier(qualifiers, "protein_id"),
        "codon_start": _positive_int(_first_qualifier(qualifiers, "codon_start")),
        "transl_table": _positive_int(_first_qualifier(qualifiers, "transl_table")),
        "partial": partial,
        "pseudo": "pseudo" in qualifiers or "pseudogene" in qualifiers,
    }


def _parse_genbank_xml_records(text: str) -> list[dict[str, Any]]:
    """Parse NCBI EFetch GenBank XML without inferring CDS from titles."""

    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return []

    parsed: list[dict[str, Any]] = []
    for gbseq in root.findall(".//GBSeq"):
        accession_version = str(gbseq.findtext("GBSeq_accession-version") or "").strip()
        accession = str(gbseq.findtext("GBSeq_primary-accession") or "").strip()
        exact_accession = accession_version or accession
        declared_length = _positive_int(gbseq.findtext("GBSeq_length"))
        sequence = re.sub(
            r"\s+", "", str(gbseq.findtext("GBSeq_sequence") or "")
        ).upper()
        features: list[dict[str, Any]] = []
        for index, feature in enumerate(
            gbseq.findall("./GBSeq_feature-table/GBFeature"), start=1
        ):
            parsed_feature = _cds_feature_from_xml(
                feature,
                accession=exact_accession or "unknown",
                index=index,
            )
            if parsed_feature is not None:
                features.append(parsed_feature)
        parsed.append(
            {
                "accession": accession,
                "accession_version": accession_version,
                "declared_length": declared_length,
                "sequence": sequence,
                "sequence_length": len(sequence),
                "cds_features": features,
            }
        )
    return parsed


def _accession_keys(value: Any) -> set[str]:
    accession = str(value or "").strip()
    if not accession:
        return set()
    stable = accession.rsplit(".", 1)[0] if re.fullmatch(r".+\.\d+", accession) else accession
    return {accession, stable}


def _merge_genbank_fetch(records: list[dict[str, Any]], text: str) -> None:
    parsed = _parse_genbank_xml_records(text)
    if parsed:
        by_version: dict[str, list[dict[str, Any]]] = {}
        by_primary: dict[str, list[dict[str, Any]]] = {}
        by_stable: dict[str, list[dict[str, Any]]] = {}
        for item in parsed:
            version = str(item.get("accession_version") or "").strip()
            primary = str(item.get("accession") or "").strip()
            if version:
                by_version.setdefault(version, []).append(item)
            if primary:
                by_primary.setdefault(primary, []).append(item)
            for value in (version, primary):
                keys = _accession_keys(value)
                stable = min(keys, key=len) if keys else ""
                if stable and item not in by_stable.setdefault(stable, []):
                    by_stable[stable].append(item)

        for record in records:
            requested = str(
                record.get("accession_version") or record.get("accession") or ""
            ).strip()
            requested_is_versioned = bool(re.fullmatch(r".+\.\d+", requested))
            stable = (
                requested.rsplit(".", 1)[0] if requested_is_versioned else requested
            )
            if requested_is_versioned:
                matches = by_version.get(requested, [])
                conflict = "duplicate_exact_accession_version"
            else:
                matches = by_primary.get(requested, [])
                conflict = "ambiguous_exact_primary_accession"
                if not matches:
                    matches = by_stable.get(stable, [])
                    conflict = "ambiguous_stable_accession_versions"
            if len(matches) != 1:
                if matches:
                    record["feature_annotation_conflict"] = conflict
                continue
            fetched = matches[0]
            if not fetched:
                continue
            sequence = str(fetched.get("sequence") or "")
            if sequence:
                record["sequence"] = sequence
                record["sequence_length"] = len(sequence)
            record["cds_features"] = list(fetched.get("cds_features") or [])
            record["feature_annotation_source"] = "NCBI GenBank XML"
            record["genbank_accession"] = str(
                fetched.get("accession") or ""
            ).strip()
            record["genbank_accession_version"] = str(
                fetched.get("accession_version")
                or fetched.get("accession")
                or ""
            ).strip()
            record["genbank_declared_length"] = fetched.get("declared_length")
        return

    # Compatibility for old/mocked EFetch FASTA responses. It preserves whole
    # record sequence evidence but intentionally carries no CDS annotations.
    # Never zip by response order: EFetch can reorder records, and two versions
    # of one stable accession would then bind the wrong bytes.
    fasta_records = _parse_fasta_records(text)
    keyed_fasta = [
        (index, fasta, _fasta_header_accessions(fasta.get("header", "")))
        for index, fasta in enumerate(fasta_records)
    ]
    assigned: set[int] = set()
    for record in records:
        requested = str(
            record.get("accession_version") or record.get("accession") or ""
        ).strip()
        requested_is_versioned = bool(re.fullmatch(r".+\.\d+", requested))
        stable = (
            requested.rsplit(".", 1)[0] if requested_is_versioned else requested
        )
        matches = [
            item for item in keyed_fasta if requested and requested in item[2]
        ]
        if not matches:
            uid = str(record.get("nuccore_id") or "").strip()
            matches = [item for item in keyed_fasta if uid and uid in item[2]]
        if not matches and not requested_is_versioned and stable:
            matches = [
                item
                for item in keyed_fasta
                if any(
                    token == stable or token.rsplit(".", 1)[0] == stable
                    for token in item[2]
                )
            ]
        if len(matches) != 1 or matches[0][0] in assigned:
            record["fasta_binding_conflict"] = (
                "accession_not_found"
                if not matches
                else "ambiguous_or_reused_accession"
            )
            continue
        index, fasta, _keys = matches[0]
        assigned.add(index)
        record["fasta_header"] = fasta["header"]
        record["sequence"] = fasta["sequence"]
        record["sequence_length"] = len(fasta["sequence"])
        record["cds_features"] = []


def search_ncbi_nucleotide(
    query: str,
    *,
    organism: str = "",
    exact: bool = False,
    limit: int = 10,
    fetch_fasta: bool = False,
    accessions: list[str] | None = None,
) -> dict[str, Any]:
    api_key = os.getenv("NCBI_API_KEY", "").strip()
    email = os.getenv("NCBI_EMAIL", "").strip()
    requested_target = str(query or "").strip()
    if not requested_target:
        raise NcbiInputError("A non-empty NCBI Nucleotide query is required")
    requested_accessions: list[str] = []
    effective_organism = str(organism or "").strip()
    if accessions:
        requested_target, requested_accessions = _resolve_accession_request(
            requested_target,
            list(accessions),
        )
        # The accession is the complete provider identity constraint. Applying
        # a name or organism filter as well could turn the right accession into
        # a false no-match, so both remain provenance only in direct mode.
        effective_organism = ""
        term = " OR ".join(
            _build_accession_term(accession)
            for accession in requested_accessions
        )
    else:
        term = _build_term(requested_target, effective_organism, exact)
    effective_exact = bool(exact or requested_accessions)

    base_params: dict[str, Any] = {
        "db": "nuccore",
        "retmode": "json",
        "tool": "AIOAgent",
        "term": term,
        "retmax": max(1, min(int(limit), 50)),
    }
    if api_key:
        base_params["api_key"] = api_key
    if email:
        base_params["email"] = email

    search = _request_json("esearch.fcgi", base_params)
    ids = search.get("esearchresult", {}).get("idlist") or []
    if not ids:
        return {
            "status": "success",
            "provider": "ncbi",
            "database": "nuccore",
            "query": requested_target,
            "requested_target_raw": requested_target,
            "requested_accessions": requested_accessions,
            "organism": organism,
            "effective_organism": effective_organism,
            "exact": effective_exact,
            "term": term,
            "total_found": 0,
            "records": [],
            "error": None,
        }

    summary_params: dict[str, Any] = {
        "db": "nuccore",
        "retmode": "json",
        "tool": "AIOAgent",
        "id": ",".join(ids),
    }
    if api_key:
        summary_params["api_key"] = api_key
    if email:
        summary_params["email"] = email

    summary = _request_json("esummary.fcgi", summary_params)
    result = summary.get("result", {})
    records = [
        _record_from_summary(result[uid])
        for uid in result.get("uids", [])
        if isinstance(result.get(uid), dict)
    ]
    if requested_accessions:
        records = [
            record
            for record in records
            if any(
                _accession_matches(
                    requested_accession,
                    str(record.get("accession") or ""),
                )
                for requested_accession in requested_accessions
            )
        ]
    elif exact:
        records = [
            record for record in records if _matches_exact(record, requested_target)
        ]
    else:
        records = [
            record for record in records if _matches_query(record, requested_target)
        ]

    if (fetch_fasta or requested_accessions) and records:
        fetch_params: dict[str, Any] = {
            "db": "nuccore",
            "rettype": "gb",
            "retmode": "xml",
            "tool": "AIOAgent",
            "id": ",".join(record["nuccore_id"] for record in records),
        }
        if api_key:
            fetch_params["api_key"] = api_key
        if email:
            fetch_params["email"] = email
        _merge_genbank_fetch(
            records,
            _request_text("efetch.fcgi", fetch_params),
        )

    return {
        "status": "success",
        "provider": "ncbi",
        "database": "nuccore",
        "query": requested_target,
        "requested_target_raw": requested_target,
        "requested_accessions": requested_accessions,
        "organism": organism,
        "effective_organism": effective_organism,
        "exact": effective_exact,
        "term": term,
        "total_found": len(records),
        "records": records,
        "error": None,
    }


def _sequence_sha256(sequence: str) -> str:
    normalized = re.sub(r"\s+", "", str(sequence or "")).upper()
    return hashlib.sha256(normalized.encode("ascii")).hexdigest()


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


def _prepare_exact_cds_export(
    result: dict[str, Any],
    output_path: str,
) -> tuple[dict[str, Any], str]:
    """Prove and extract one complete CDS from one exact GenBank record."""

    requested_accessions = [
        str(value or "").strip()
        for value in (result.get("requested_accessions") or [])
        if str(value or "").strip()
    ]
    if len(requested_accessions) != 1:
        raise NcbiExactCDSExportError(
            "--output-cds-fasta requires exactly one requested accession",
            reason="single_exact_accession_required",
        )
    requested_accession = requested_accessions[0]
    requested_primary = re.sub(r"\.\d+$", "", requested_accession).upper()

    records = [
        record
        for record in (result.get("records") or [])
        if isinstance(record, dict)
    ]
    matching_records = [
        record
        for record in records
        if _accession_matches(
            requested_accession,
            str(record.get("accession") or ""),
        )
        and _accession_matches(
            requested_accession,
            str(record.get("genbank_accession_version") or ""),
        )
        and str(record.get("genbank_accession") or "").strip().upper()
        == requested_primary
    ]
    if len(matching_records) != 1:
        reason = (
            "exact_accession_not_found"
            if not matching_records
            else "ambiguous_exact_accession_records"
        )
        raise NcbiExactCDSExportError(
            "Exact CDS export requires one GenBank-verified record matching "
            "the requested accession",
            reason=reason,
        )
    record = matching_records[0]
    if record.get("feature_annotation_source") != "NCBI GenBank XML":
        raise NcbiExactCDSExportError(
            "Exact CDS export requires NCBI GenBank XML feature annotations",
            reason="unverified_feature_annotation_source",
        )

    parent_sequence = re.sub(
        r"\s+", "", str(record.get("sequence") or "")
    ).upper()
    if not parent_sequence or re.search(r"[^ACGTRYKMSWBDHVN]", parent_sequence):
        raise NcbiExactCDSExportError(
            "Exact CDS export requires a complete IUPAC DNA parent sequence",
            reason="invalid_parent_sequence",
        )
    declared_length = _positive_int(record.get("genbank_declared_length"))
    if declared_length is None or declared_length != len(parent_sequence):
        raise NcbiExactCDSExportError(
            "NCBI GenBank declared length does not match the fetched parent "
            "sequence",
            reason="parent_length_mismatch",
        )
    metadata_length = _positive_int(record.get("length"))
    if metadata_length is None or metadata_length != len(parent_sequence):
        raise NcbiExactCDSExportError(
            "NCBI summary length does not match the fetched parent sequence",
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
        codon_start = feature.get("codon_start")
        if codon_start is None:
            codon_start = 1
        if (
            inferred_strand not in (-1, 1)
            or declared_strand != inferred_strand
            or codon_start != 1
            or bool(feature.get("partial"))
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
        raise NcbiExactCDSExportError(
            "Exact CDS export requires one complete, non-pseudo CDS feature",
            reason=reason,
        )

    feature, cds_sequence, strand, codon_start = eligible[0]
    feature_id = str(feature.get("feature_id") or "").strip()
    location = str(feature.get("location") or "").strip()
    if not feature_id:
        raise NcbiExactCDSExportError(
            "Exact CDS export requires a stable feature ID",
            reason="cds_feature_id_missing",
        )
    accession = str(record.get("genbank_accession_version") or "").strip()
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


def _brief(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "accession": record.get("accession"),
        "title": record.get("title"),
        "organism": record.get("organism"),
        "length": record.get("length") or record.get("sequence_length"),
        "source_sequence_type": record.get("source_sequence_type"),
        "has_sequence": bool(record.get("sequence")),
        "cds_feature_count": len(record.get("cds_features") or []),
    }


def _render_fasta(header: str, sequence: str) -> str:
    lines = [f">{header}"]
    lines.extend(sequence[index : index + 80] for index in range(0, len(sequence), 80))
    return "\n".join(lines) + "\n"


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def _remove_stale_output(path: str | Path) -> None:
    if not str(path or "").strip():
        return
    Path(path).unlink(missing_ok=True)


def _write_fasta(records: list[dict[str, Any]], path: Path) -> int:
    lines: list[str] = []
    for record in records:
        sequence = str(record.get("sequence") or "")
        if not sequence:
            continue
        accession = record.get("accession") or record.get("nuccore_id") or "unknown"
        title = record.get("title") or "NCBI nucleotide candidate"
        lines.append(f">{accession} {title}")
        lines.extend(sequence[i : i + 80] for i in range(0, len(sequence), 80))
    if not lines:
        _remove_stale_output(path)
        return 0
    _atomic_write_text(path, "\n".join(lines) + "\n")
    return len([line for line in lines if line.startswith(">")])


def _write_exact_cds_fasta(
    evidence: dict[str, Any],
    sequence: str,
    path: Path,
) -> None:
    if str(evidence.get("output_path") or "") != str(path):
        raise NcbiExactCDSExportError(
            "Exact CDS evidence output_path does not match --output-cds-fasta",
            reason="reference_output_path_mismatch",
        )
    header = (
        f"{evidence['accession']}|{evidence['feature_id']}|exact_CDS "
        f"location={evidence['location']} strand={evidence['strand']} "
        f"codon_start={evidence['codon_start']}"
    )
    _atomic_write_text(path, _render_fasta(header, sequence))


def _write_outputs(
    result: dict[str, Any],
    *,
    output: str,
    output_fasta: str,
    output_cds_fasta: str,
    exact_cds_sequence: str = "",
) -> tuple[dict[str, str], int]:
    files: dict[str, str] = {}
    fasta_count = 0
    if output_fasta:
        fasta_count = _write_fasta(
            result.get("records") or [],
            Path(output_fasta),
        )
        if fasta_count:
            files["fasta"] = output_fasta
    if output_cds_fasta:
        exact_export = result.get("exact_cds_export")
        if exact_cds_sequence and isinstance(exact_export, dict):
            _write_exact_cds_fasta(
                exact_export,
                exact_cds_sequence,
                Path(output_cds_fasta),
            )
            files["reference_fasta"] = output_cds_fasta
        else:
            _remove_stale_output(output_cds_fasta)
    if output:
        files["main"] = output
        result["output_files"] = dict(files)
        _atomic_write_text(
            Path(output),
            json.dumps(result, ensure_ascii=False, indent=2) + "\n",
        )
    return files, fasta_count


def main() -> int:
    parser = argparse.ArgumentParser(description="Search NCBI Nucleotide records")
    parser.add_argument("--query", required=True)
    parser.add_argument(
        "--accession",
        dest="accessions",
        action="append",
        help=(
            "Fetch an exact NCBI Nucleotide accession; repeat only for "
            "programmatic batch use. When --query is also present, the "
            "accession controls lookup and query remains target provenance."
        ),
    )
    parser.add_argument("--organism", default="")
    parser.add_argument("--exact", action="store_true")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--fetch-fasta", action="store_true")
    parser.add_argument("--output", default="")
    parser.add_argument("--output-fasta", default="")
    parser.add_argument(
        "--output-cds-fasta",
        default="",
        help=(
            "Write one GenBank-verified complete CDS from exactly one "
            "requested accession. This never exports an unverified whole "
            "record as a CDS."
        ),
    )
    args = parser.parse_args()

    # A deployment-level IP block is non-retryable. Do not issue a request;
    # skip cleanly and direct the caller to ENA without spending retry budget.
    if os.getenv("NCBI_DISABLED", "").strip().lower() in ("1", "true", "yes"):
        payload = {
            "status": "skipped",
            "provider": "ncbi",
            "database": "nuccore",
            "query": args.query,
            "requested_target_raw": args.query,
            "requested_accessions": list(args.accessions or []),
            "organism": getattr(args, "organism", ""),
            "total_found": 0,
            "records": [],
            "error_type": "source_disabled",
            "error": (
                "NCBI is disabled in this deployment (IP-level block). Use "
                "ena-nucleotide-search (search_ena_nucleotide.py) for sequence-bearing "
                "candidates and uniprot-search for protein evidence. Do NOT retry NCBI."
            ),
            "retryable": False,
            "fallback_allowed": True,
        }
        try:
            files, _fasta_count = _write_outputs(
                payload,
                output=args.output,
                output_fasta=args.output_fasta,
                output_cds_fasta=args.output_cds_fasta,
            )
            if files:
                payload["output_files"] = files
        except Exception as write_exc:  # noqa: BLE001
            payload["output_error"] = str(write_exc)
        print(json.dumps(payload, ensure_ascii=False))
        return 0

    try:
        result = search_ncbi_nucleotide(
            args.query,
            organism=args.organism,
            exact=bool(args.exact),
            limit=args.limit,
            fetch_fasta=bool(
                args.fetch_fasta
                or args.output_fasta
                or args.output_cds_fasta
                or args.accessions
            ),
            accessions=args.accessions,
        )
    except Exception as exc:
        rate_limited = isinstance(exc, NcbiRateLimitError)
        invalid_input = isinstance(exc, NcbiInputError)
        payload = {
            "status": "error",
            "provider": "ncbi",
            "database": "nuccore",
            "query": args.query,
            "requested_target_raw": args.query,
            "requested_accessions": list(args.accessions or []),
            "organism": args.organism,
            "exact": bool(args.exact or args.accessions),
            "total_found": 0,
            "records": [],
            "error": str(exc),
            "error_type": "invalid_input" if invalid_input else "provider_error",
            "retryable": not invalid_input,
            # Rate limiting permits a provider fallback. The hint still requires
            # nucleotide evidence instead of a UniProt-only conclusion.
            "fallback_allowed": not invalid_input,
        }
        if rate_limited:
            payload["attempts"] = 3
            payload["max_attempts"] = 3
            payload["error_kind"] = "rate_limit"
            payload["hint"] = (
                "NCBI is rate-limiting this IP. Switch to an independent "
                "sequence-bearing source such as ena-nucleotide-search; do not "
                "fall back to a UniProt-only conclusion."
            )
        try:
            files, _fasta_count = _write_outputs(
                payload,
                output=args.output,
                output_fasta=args.output_fasta,
                output_cds_fasta=args.output_cds_fasta,
            )
            if files:
                payload["output_files"] = files
        except Exception as write_exc:  # noqa: BLE001
            payload["output_error"] = str(write_exc)
        print(json.dumps(payload, ensure_ascii=False))
        return 1

    exact_cds_sequence = ""
    if args.output_cds_fasta and int(result.get("total_found") or 0) > 0:
        try:
            exact_cds_export, exact_cds_sequence = _prepare_exact_cds_export(
                result,
                args.output_cds_fasta,
            )
            result["exact_cds_export"] = exact_cds_export
        except Exception as exc:  # noqa: BLE001
            reason = (
                exc.reason
                if isinstance(exc, NcbiExactCDSExportError)
                else "unexpected_exact_cds_export_error"
            )
            payload = {
                "status": "error",
                "provider": "ncbi",
                "database": "nuccore",
                "query": args.query,
                "requested_target_raw": result.get("requested_target_raw"),
                "requested_accessions": result.get("requested_accessions") or [],
                "organism": args.organism,
                "effective_organism": result.get("effective_organism"),
                "exact": True,
                "total_found": result.get("total_found", 0),
                "records": result.get("records") or [],
                "results_brief": [],
                "error": str(exc),
                "error_type": "exact_cds_export_error",
                "reason": reason,
                "retryable": False,
                "fallback_allowed": False,
            }
            try:
                files, _fasta_count = _write_outputs(
                    payload,
                    output=args.output,
                    output_fasta=args.output_fasta,
                    output_cds_fasta=args.output_cds_fasta,
                )
                if files:
                    payload["output_files"] = files
            except Exception as write_exc:  # noqa: BLE001
                payload["output_error"] = str(write_exc)
            print(json.dumps(payload, ensure_ascii=False))
            return 1

    try:
        output_files, fasta_count = _write_outputs(
            result,
            output=args.output,
            output_fasta=args.output_fasta,
            output_cds_fasta=args.output_cds_fasta,
            exact_cds_sequence=exact_cds_sequence,
        )
    except Exception as exc:  # noqa: BLE001
        _remove_stale_output(args.output_cds_fasta)
        payload = {
            "status": "error",
            "provider": "ncbi",
            "database": "nuccore",
            "query": args.query,
            "requested_target_raw": result.get("requested_target_raw"),
            "requested_accessions": result.get("requested_accessions") or [],
            "organism": args.organism,
            "total_found": result.get("total_found", 0),
            "records": [],
            "error": str(exc),
            "error_type": "output_write_error",
            "retryable": False,
            "fallback_allowed": False,
        }
        print(json.dumps(payload, ensure_ascii=False))
        return 1

    total = int(result.get("total_found") or 0)
    compact = {
        "status": result["status"],
        "provider": "ncbi",
        "database": "nuccore",
        "query": args.query,
        "requested_target_raw": result.get("requested_target_raw"),
        "requested_accessions": result.get("requested_accessions") or [],
        "total_found": total,
        "summary": f"Found {total} NCBI Nucleotide records for '{args.query}'",
        "output_files": output_files,
        "exact_cds_export": result.get("exact_cds_export"),
        "metrics": {
            "query": args.query,
            "organism": args.organism,
            "total_found": total,
            "exact": bool(args.exact or args.accessions),
            "fetch_fasta": bool(
                args.fetch_fasta
                or args.output_fasta
                or args.output_cds_fasta
                or args.accessions
            ),
            "fasta_records_written": fasta_count,
        },
        "results_brief": [_brief(record) for record in result.get("records", [])[:5]],
        "error": None,
    }
    print(json.dumps(compact, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
