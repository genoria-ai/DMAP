#!/usr/bin/env python3
"""Search NCBI Gene via E-utilities.

This script is intentionally narrow: it returns gene-level identity candidates
and does not invent nucleotide sequence records. Downstream design steps must
resolve sequence-bearing RefSeq/GenBank records explicitly before optimization.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


EUTILS_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
USER_AGENT = "AIO-Agent/1.0 (ncbi-gene-search)"


class NcbiRateLimitError(RuntimeError):
    """NCBI redirected to its misuse page or returned an IP block page."""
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


def _split_aliases(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value)
    return [item.strip() for item in text.replace(";", ",").split(",") if item.strip()]


def _request_json(
    endpoint: str,
    params: dict[str, Any],
    *,
    attempts: int = 3,
    timeout: int = 30,
) -> dict[str, Any]:
    last_error: str = ""
    rate_limited = False
    url = f"{EUTILS_BASE}/{endpoint}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(1, attempts + 1):
        try:
            _polite_wait()
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                final_url = resp.geturl()
                body = resp.read().decode("utf-8", "replace")
            stripped = body.lstrip().lower()
            if "misuse.ncbi.nlm.nih.gov" in final_url or stripped.startswith(("<!doctype", "<html")):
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
                backoff = min(3 * attempt, 8) if isinstance(exc, NcbiRateLimitError) else min(2 * attempt, 5)
                time.sleep(backoff)
    if rate_limited:
        raise NcbiRateLimitError(last_error or "NCBI rate-limited")
    raise RuntimeError(last_error or "NCBI request failed")


def _build_term(query: str, organism: str, exact: bool) -> str:
    q = query.replace('"', "").strip()
    if exact:
        parts = [
            f'"{q}"[Gene Name]',
            f'"{q}"[All Fields]',
            f'"{q}"[Accession]',
        ]
        term = "(" + " OR ".join(parts) + ")"
    else:
        term = f"{q}[All Fields]"
    if organism:
        term = f"({term}) AND {organism}[Organism]"
    return term


def _record_from_summary(summary: dict[str, Any]) -> dict[str, Any]:
    organism = summary.get("organism")
    if isinstance(organism, dict):
        organism_name = organism.get("scientificname") or organism.get("commonname") or ""
        tax_id = organism.get("taxid")
    else:
        organism_name = str(organism or "")
        tax_id = None

    return {
        "gene_id": str(summary.get("uid") or ""),
        "symbol": summary.get("name") or summary.get("nomenclaturesymbol") or "",
        "description": summary.get("description") or "",
        "organism": organism_name,
        "tax_id": tax_id,
        "aliases": _split_aliases(summary.get("otheraliases")),
        "other_designations": _split_aliases(summary.get("otherdesignations")),
        "chromosome": summary.get("chromosome") or "",
        "map_location": summary.get("maplocation") or "",
        "nomenclature_symbol": summary.get("nomenclaturesymbol") or "",
        "nomenclature_name": summary.get("nomenclaturename") or "",
        "status": summary.get("status") or "",
        "source_database": "NCBI Gene",
    }


def _matches_exact(record: dict[str, Any], query: str) -> bool:
    q = _normal(query)
    fields = [
        record.get("gene_id"),
        record.get("symbol"),
        record.get("nomenclature_symbol"),
        record.get("description"),
        record.get("nomenclature_name"),
        *record.get("aliases", []),
    ]
    return any(_normal(value) == q for value in fields if value)


def search_ncbi_gene(
    query: str,
    *,
    organism: str = "",
    exact: bool = False,
    limit: int = 20,
) -> dict[str, Any]:
    api_key = os.getenv("NCBI_API_KEY", "").strip()
    email = os.getenv("NCBI_EMAIL", "").strip()
    term = _build_term(query, organism, exact)

    base_params: dict[str, Any] = {
        "db": "gene",
        "retmode": "json",
        "tool": "AIOAgent",
        "term": term,
        "retmax": max(1, min(int(limit), 100)),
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
            "database": "gene",
            "query": query,
            "organism": organism,
            "exact": exact,
            "term": term,
            "total_found": 0,
            "records": [],
            "error": None,
        }

    summary_params: dict[str, Any] = {
        "db": "gene",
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
    if exact:
        records = [record for record in records if _matches_exact(record, query)]

    return {
        "status": "success",
        "provider": "ncbi",
        "database": "gene",
        "query": query,
        "organism": organism,
        "exact": exact,
        "term": term,
        "total_found": len(records),
        "records": records,
        "error": None,
    }


def _brief(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "gene_id": record.get("gene_id"),
        "symbol": record.get("symbol"),
        "description": record.get("description"),
        "organism": record.get("organism"),
        "aliases": record.get("aliases", [])[:5],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Search NCBI Gene records")
    parser.add_argument("--query", required=True)
    parser.add_argument("--organism", default="")
    parser.add_argument("--exact", action="store_true")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--output", default="")
    args = parser.parse_args()

    # A deployment-level IP block is non-retryable. Skip the unavailable source
    # cleanly and direct the caller to independent evidence providers.
    if os.getenv("NCBI_DISABLED", "").strip().lower() in ("1", "true", "yes"):
        print(json.dumps({
            "status": "skipped",
            "provider": "ncbi",
            "database": "gene",
            "query": args.query,
            "organism": getattr(args, "organism", ""),
            "error_type": "source_disabled",
            "error": (
                "NCBI is disabled in this deployment (IP-level block). Use "
                "uniprot-search for gene/protein identity and ena-nucleotide-search "
                "for sequence records. Do NOT retry NCBI."
            ),
            "retryable": False,
            "fallback_allowed": True,
        }, ensure_ascii=False))
        return 0

    try:
        result = search_ncbi_gene(
            args.query,
            organism=args.organism,
            exact=args.exact,
            limit=args.limit,
        )
    except Exception as exc:
        rate_limited = isinstance(exc, NcbiRateLimitError)
        payload = {
            "status": "error",
            "provider": "ncbi",
            "database": "gene",
            "query": args.query,
            "organism": args.organism,
            "exact": bool(args.exact),
            "error": str(exc),
            "retryable": True,
            # Rate limiting permits a provider fallback. The hint still requires
            # independent evidence instead of a UniProt-only conclusion.
            "fallback_allowed": True,
            "attempts": 3,
            "max_attempts": 3,
        }
        if rate_limited:
            payload["error_kind"] = "rate_limit"
            payload["hint"] = (
                "NCBI is rate-limiting this IP. Use independent sources such as "
                "uniprot-search or ena-nucleotide-search; do not rely on a "
                "single-source conclusion."
            )
        print(json.dumps(payload, ensure_ascii=False))
        return 1

    output_files: dict[str, str] = {}
    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        output_files["main"] = str(output_path)

    total = int(result.get("total_found") or 0)
    mode = "exact " if args.exact else ""
    summary = f"Found {total} {mode}NCBI Gene records for '{args.query}'"
    compact = {
        "status": result["status"],
        "provider": "ncbi",
        "database": "gene",
        "query": args.query,
        "total_found": total,
        "summary": summary,
        "output_files": output_files,
        "metrics": {
            "query": args.query,
            "organism": args.organism,
            "total_found": total,
            "exact": bool(args.exact),
        },
        "results_brief": [_brief(record) for record in result.get("records", [])[:5]],
        "error": None,
    }
    print(json.dumps(compact, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
