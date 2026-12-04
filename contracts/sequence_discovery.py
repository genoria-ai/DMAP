"""Provider-neutral vocabulary for sequence target discovery.

The intent parser performs only auditable lexical decomposition. It does not
resolve aliases, choose accessions, or turn an engineered variant into a parent
sequence. Those decisions remain evidence and review boundaries.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class SequenceDiscoveryModel(BaseModel):
    """Strict base model for discovery artifacts."""

    model_config = ConfigDict(extra="forbid")


class IntentTransform(SequenceDiscoveryModel):
    kind: Literal[
        "request_wrapper",
        "assembly_design_wrapper",
        "workflow_scope_suffix",
        "exact_accession_clause",
        "source_organism_clause",
        "leading_organism",
        "wild_type_qualifier",
        "structural_qualifier",
        "gene_hint",
        "molecular_role_hint",
    ]
    source_text: str = Field(min_length=1)
    derived_value: str = Field(min_length=1)
    provenance: Literal["lexical_transform"] = "lexical_transform"


class TargetIntentV1(SequenceDiscoveryModel):
    """Immutable request plus bounded fields used to query sequence sources."""

    schema_version: Literal["target_intent.v1"] = "target_intent.v1"
    requested_target_raw: str = Field(min_length=1)
    identity_term: str = Field(min_length=1)
    organism_term: str | None = None
    accession_terms: list[str] = Field(default_factory=list)
    gene_hint: str | None = None
    qualifiers: list[str] = Field(default_factory=list)
    discovery_terms: list[str] = Field(default_factory=list)
    transforms: list[IntentTransform] = Field(default_factory=list)

    @field_validator(
        "requested_target_raw",
        "identity_term",
        "organism_term",
        "gene_hint",
        mode="before",
    )
    @classmethod
    def strip_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


_COMMON_ORGANISM_PREFIXES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^human\s+", re.IGNORECASE), "Homo sapiens"),
    (re.compile(r"^(?:mouse|murine)\s+", re.IGNORECASE), "Mus musculus"),
    (re.compile(r"^rat\s+", re.IGNORECASE), "Rattus norvegicus"),
    (re.compile(r"^e\.?\s*coli\s+", re.IGNORECASE), "Escherichia coli"),
    (
        re.compile(r"^s\.?\s*cerevisiae\s+", re.IGNORECASE),
        "Saccharomyces cerevisiae",
    ),
)

_MOLECULAR_ROLE_WORDS = {
    "endonuclease",
    "enzyme",
    "factor",
    "integrase",
    "kinase",
    "beta-lactamase",
    "lactamase",
    "luciferase",
    "nuclease",
    "phosphatase",
    "polymerase",
    "protease",
    "protein",
    "recombinase",
    "receptor",
    "repressor",
    "synthase",
    "transcription",
}

_NON_TAXONOMIC_LEADING_WORDS = {
    "cellular",
    "enhanced",
    "fluorescent",
    "green",
    "human",
    "murine",
    "native",
    "recombinant",
    "secreted",
    "tumor",
    "wild-type",
}

_LATIN_EPITHET_ENDING_RE = re.compile(
    r"(?:a|ae|arum|ense|ensis|es|i|ia|iae|iana|ianum|ica|icus|ii|is|orum|osa|osus|um|us)$",
    re.IGNORECASE,
)

_VIRAL_CONTEXT_RE = re.compile(
    r"(?:\bviral\b|\b(?:bacterio)?phage\b|\b[A-Za-z0-9_.-]*virus\b)",
    re.IGNORECASE,
)

_EXPLICIT_ACCESSION_CLAUSE_RE = re.compile(
    r"^(?P<identity>.+?)\s+"
    r"(?:(?:from|using|with)\s+)"
    r"(?P<label>"
    r"(?:(?:the|an)\s+)?"
    r"(?:(?:exact|public)\s+)*"
    r"(?:(?:CDS|coding\s+sequence|DNA|nucleotide)\s+)?"
    r"accession(?:\s+(?:number|id))?"
    r")\s*[:#]?\s*"
    r"(?P<accession>[A-Za-z][A-Za-z0-9_]*\d[A-Za-z0-9_]*(?:\.\d+)?)"
    r"(?=\s|$|[,;:])"
    r"(?P<suffix>.*)$",
    re.IGNORECASE,
)

# Planner wording may attach the same explicitly labelled source in parentheses.
# Only source metadata is decomposed: mutation/variant parentheses and unlabelled
# identifiers must stay part of the biological name. Keep the original request
# and exact accession in the intent so every provider sees the same constraint.
_PARENTHETICAL_ACCESSION_CLAUSE_RE = re.compile(
    r"^(?P<identity>.+?)\s*\(\s*"
    r"(?P<label>"
    r"(?:(?:exact|public)\s+)*"
    r"(?:(?:CDS|coding\s+sequence|DNA|nucleotide)\s+)?"
    r"accession(?:\s+(?:number|id))?"
    r")\s*[:#]?\s*"
    r"(?P<accession>[A-Za-z][A-Za-z0-9_]*\d[A-Za-z0-9_]*(?:\.\d+)?)"
    r"\s*\)(?P<suffix>.*)$",
    re.IGNORECASE,
)

# A request may be an accession by itself after the Planner has already
# separated the biological name into structured context (for example the
# follow-up search command ``--query EU056360.1``).  Treat only the strongly
# accession-shaped, numeric identifiers as exact source constraints.  This is
# deliberately narrower than a generic identifier so names such as ``GFP1``,
# ``XYZ123``, and ``TEM-1`` remain ordinary biological targets.
_BARE_ACCESSION_RE = re.compile(
    # A bare token is inherently ambiguous (``XYZ123`` is a perfectly valid
    # gene label).  Require the accession-sized numeric body used by INSDC
    # records; short alphanumeric gene names remain ordinary search targets
    # unless the user explicitly labels them as an accession.
    r"^[A-Za-z]{1,5}_?\d{5,}(?:\.\d+)?$",
    re.IGNORECASE,
)

# Providers and the Planner commonly render an exact source as a trailing
# accession after a biological name, e.g. ``Renilla luciferase CDS
# M63501.1``.  The accession is still a lexical constraint, not an identity
# lookup: require both an explicit CDS/DNA/nucleotide/accession marker and the
# strongly accession-shaped (versioned) token.  Removing that marker from the
# identity preserves the biological target while avoiding false positives such
# as an unlabelled ``Renilla luciferase M63501.1`` phrase or ``TEM-1``.
_TRAILING_VERSIONED_ACCESSION_RE = re.compile(
    r"^(?P<identity>.+?)\s+"
    r"(?P<source_kind>(?:CDS|coding\s+sequence|DNA|nucleotide)"
    r"(?:\s+accession(?:\s+(?:number|id))?)?|"
    r"accession(?:\s+(?:number|id))?)\s+"
    r"(?P<accession>[A-Za-z]{1,5}_?\d{3,}\.\d+)"
    r"(?=\s|$|[,;:])"
    r"(?P<suffix>.*)$",
    re.IGNORECASE,
)

# Full AlphaTool requests commonly continue after the exact accession, for
# example ``... accession EU056360.1 into an expression vector``.  The
# biological identity ends at the accession, but arbitrary prose must not be
# silently discarded: only the small set of workflow connectors below is
# treated as a deliverable suffix.  If the tail does not begin with one of
# these connectors, the accession clause remains unmatched and the caller
# keeps the original phrase intact (fail closed for biological names).
_EXPLICIT_ACCESSION_SUFFIX_RE = re.compile(
    r"^\s*(?:[,;:]\s*)?(?:"
    r"assembly[- ]design\s+only\b"
    r"|into\s+(?:an?\s+)?(?:expression\s+)?vector\b"
    r"(?:\s+and\s+(?:produce|generate)\s+(?:the\s+)?complete\s+"
    r"AlphaTool\s+offline\s+(?:export|bundle))?"
    r"|for\s+(?:an?\s+)?(?:expression\s+)?vector\b"
    r"|to\s+clone\b"
    r"|and\s+produce\b"
    r"|and\s+generate\b"
    r"|with\s+(?:an?\s+)?(?:expression\s+)?vector\b"
    r")",
    re.IGNORECASE,
)

_REQUEST_WRAPPER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"^(?:please\s+)?(?:find|fetch|retrieve|get|look\s+up|search\s+for)\s+"
        r"(?:the\s+)?(?:gene|cds|coding\s+sequence)?\s*"
        r"(?P<quote>['\"`])"
        r"(?P<identity>[A-Za-z][A-Za-z0-9_.-]*)"
        r"(?P=quote)\s*"
        r"(?:DNA\s+sequence|protein\s+sequence|coding\s+sequence|sequence|CDS)?$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:please\s+)?(?:find|fetch|retrieve|get|look\s+up|search\s+for)\s+"
        r"(?:the\s+)?(?P<identity>.+?)\s+"
        r"(?:DNA\s+sequence|protein\s+sequence|coding\s+sequence|sequence|CDS)$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:please\s+)?(?:find|fetch|retrieve|get|look\s+up|search\s+for)\s+"
        r"(?:the\s+)?(?P<identity>.+)$",
        re.IGNORECASE,
    ),
)

_ASSEMBLY_DESIGN_WRAPPER_RE = re.compile(
    r"^(?:please\s+)?assemble\s+(?:the\s+)?(?P<identity>.+)$",
    re.IGNORECASE,
)

_WORKFLOW_SCOPE_SUFFIX_RE = re.compile(
    r"^(?P<identity>.+?)"
    r"(?:\s*[,;:]\s*|\s+[\N{EM DASH}\N{EN DASH}-]\s+|\s+for\s+|\s+\()"
    r"(?P<scope>(?:gene[- ]assembly\s+design|assembly[- ]design)\s+only)"
    r"\)?$",
    re.IGNORECASE,
)

_EXPLICIT_MULTI_TARGET_SEPARATOR_RE = re.compile(
    r"(?:"
    r"\s+(?:and/or|and|or)\s+"
    r"|\s*[,;/]\s*"
    r"|\s+\+\s+"
    r"|\r?\n\s*(?:[-*]\s*)?"
    r")",
    re.IGNORECASE,
)


def has_explicit_multiple_sequence_targets(requested_target: str) -> bool:
    """Detect explicit multi-target syntax without resolving target identity.

    This is intentionally conservative and is used only to prevent a read-only
    single-query shortcut. A positive result keeps the request on the reviewed
    Planner path; it never chooses targets or changes scientific meaning.
    """

    raw = str(requested_target or "").strip()
    if not raw:
        return False
    # Normalize only the bounded lexical wrappers before looking for a
    # separator.  Otherwise a natural single-target request such as
    # ``assemble GFP, assembly design only`` is misclassified because the
    # deliverable suffix itself starts with a comma.  The derived intent keeps
    # the original request intact while exposing the target phrase on which
    # cardinality should be checked.
    try:
        candidate = derive_target_intent(raw).identity_term
    except ValueError:
        candidate = raw
    if _EXPLICIT_MULTI_TARGET_SEPARATOR_RE.search(candidate):
        return True
    # ``_clean_phrase`` intentionally folds whitespace, so retain the one
    # multi-target form whose meaning depends on a line break (a bullet/list
    # request) from the raw input.
    return bool(re.search(r"\r?\n\s*(?:[-*]\s*)?", raw))


def _clean_phrase(value: str) -> str:
    return " ".join(str(value or "").strip(" \t\r\n,;:.!?").split())


def _strip_request_wrapper(
    value: str,
    *,
    transforms: list[IntentTransform],
) -> str:
    """Remove a lexical lookup wrapper while preserving the raw request."""

    for pattern in _REQUEST_WRAPPER_PATTERNS:
        match = pattern.fullmatch(value)
        if not match:
            continue
        derived = _clean_phrase(match.group("identity"))
        if not derived:
            continue
        transforms.append(
            IntentTransform(
                kind="request_wrapper",
                source_text=match.group(0),
                derived_value=derived,
            )
        )
        return derived
    return value


def _strip_assembly_design_wrapper(
    value: str,
    *,
    transforms: list[IntentTransform],
) -> str:
    """Remove the bounded ``assemble <target>`` request wrapper.

    This is kept separate from read-only lookup wrappers so an assembly request
    can never accidentally activate the standalone sequence-search shortcut.
    The complete original phrase remains in ``requested_target_raw``.
    """

    match = _ASSEMBLY_DESIGN_WRAPPER_RE.fullmatch(value)
    if not match:
        return value
    identity = _clean_phrase(match.group("identity"))
    if not identity:
        return value
    transforms.append(
        IntentTransform(
            kind="assembly_design_wrapper",
            source_text=match.group(0),
            derived_value=identity,
        )
    )
    return identity


def _extract_explicit_accession_clause(
    value: str,
    *,
    transforms: list[IntentTransform],
) -> tuple[str, list[str]]:
    """Split one explicitly labelled accession from its biological target.

    The accession label is required. Version-like tokens elsewhere in a target
    remain untouched, so this is lexical decomposition rather than database or
    alias inference.
    """

    match = (
        _EXPLICIT_ACCESSION_CLAUSE_RE.fullmatch(value)
        or _PARENTHETICAL_ACCESSION_CLAUSE_RE.fullmatch(value)
    )
    if not match:
        return value, []
    identity = _clean_phrase(match.group("identity"))
    accession = match.group("accession").strip()
    if not identity or not accession:
        return value, []
    suffix = str(match.group("suffix") or "")
    # The suffix is part of the immutable target-binding clause.  ``match``
    # would accept a valid connector followed by arbitrary contradictory
    # prose (for example ``into a vector but use p53 instead``) and silently
    # discard that prose.  Require the complete suffix to be in the narrow
    # declared grammar so ambiguous requests remain ordinary unresolved text.
    if suffix and not _EXPLICIT_ACCESSION_SUFFIX_RE.fullmatch(suffix):
        return value, []
    transforms.append(
        IntentTransform(
            kind="exact_accession_clause",
            source_text=f"{match.group('label')} {accession}",
            derived_value=f"{identity}|{accession}",
        )
    )
    if suffix.strip():
        transforms.append(
            IntentTransform(
                kind="workflow_scope_suffix",
                source_text=suffix.strip(" \t\r\n,;:"),
                derived_value=identity,
            )
        )
    return identity, [accession]


def _extract_trailing_versioned_accession_clause(
    value: str,
    *,
    transforms: list[IntentTransform],
) -> tuple[str, list[str]]:
    """Split a terminal versioned INSDC-style accession from a target.

    This is deliberately narrower than a generic ``name + number`` parser.
    Only a versioned accession-shaped token is accepted, and the optional
    source-kind marker makes the common ``<target> CDS <accession>`` form
    auditable without treating arbitrary mutation labels as accessions.
    """

    # Never reinterpret malformed or variant parentheses as source metadata.
    # This keeps the parser fail-closed when an LLM emits an incomplete card.
    if value.count("(") != value.count(")") or value.count("[") != value.count("]"):
        return value, []
    match = _TRAILING_VERSIONED_ACCESSION_RE.fullmatch(value)
    if not match:
        return value, []
    identity = _clean_phrase(match.group("identity"))
    source_kind = _clean_phrase(match.group("source_kind") or "")
    accession = str(match.group("accession") or "").strip()
    if not identity or not accession:
        return value, []
    suffix = str(match.group("suffix") or "")
    if suffix and not _EXPLICIT_ACCESSION_SUFFIX_RE.fullmatch(suffix):
        return value, []
    # A source-kind marker is only meaningful when it is the final lexical
    # qualifier immediately before the accession; the regex already enforces
    # that boundary.  Preserve its spelling in provenance for review/debug.
    marker = f"{source_kind} " if source_kind else ""
    transforms.append(
        IntentTransform(
            kind="exact_accession_clause",
            source_text=f"{marker}{accession}" if marker else accession,
            derived_value=f"{identity}|{accession}",
        )
    )
    if suffix.strip():
        transforms.append(
            IntentTransform(
                kind="workflow_scope_suffix",
                source_text=suffix.strip(" \t\r\n,;:"),
                derived_value=identity,
            )
        )
    return identity, [accession]


def _strip_workflow_scope_suffix(
    value: str,
    *,
    transforms: list[IntentTransform],
) -> str:
    """Remove one explicit assembly-deliverable suffix from a target phrase.

    The suffix grammar is deliberately narrow and terminal.  It records only
    that the trailing words describe the requested software deliverable; it
    does not choose a workflow scope, assembly method, vector, or biological
    identity.  A phrase without one of the declared separators remains intact.
    """

    match = _WORKFLOW_SCOPE_SUFFIX_RE.fullmatch(value)
    if not match:
        return value
    identity = _clean_phrase(match.group("identity"))
    scope = _clean_phrase(match.group("scope"))
    if not identity or not scope:
        return value
    transforms.append(
        IntentTransform(
            kind="workflow_scope_suffix",
            source_text=scope,
            derived_value=identity,
        )
    )
    return identity


def _looks_like_identifier(value: str) -> bool:
    token = value.strip(" ,;:.()[]{}")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*", token):
        return False
    if any(char.isdigit() for char in token):
        return True
    if token.isupper():
        return True
    if any(char.isupper() for char in token[1:]):
        return True
    return len(token) <= 4 and token[:1].isupper()


def _strip_qualifiers(
    value: str,
    *,
    qualifiers: list[str],
    transforms: list[IntentTransform],
) -> str:
    phrase = value
    while True:
        before = phrase
        wild_type = re.match(
            r"^(?:wild[- ]?type|wildtype|native)\s+",
            phrase,
            flags=re.IGNORECASE,
        )
        attached_wt = re.match(r"^wt(?=[A-Z0-9])", phrase)
        if wild_type or attached_wt:
            match = wild_type or attached_wt
            assert match is not None
            source = match.group(0).strip()
            phrase = phrase[match.end() :].strip()
            if "wild_type" not in qualifiers:
                qualifiers.append("wild_type")
            transforms.append(
                IntentTransform(
                    kind="wild_type_qualifier",
                    source_text=source,
                    derived_value=phrase,
                )
            )

        structural = re.match(
            r"^(?:full[- ]length|canonical)\s+",
            phrase,
            flags=re.IGNORECASE,
        )
        if structural:
            source = structural.group(0).strip()
            qualifier = source.lower().replace("-", "_").replace(" ", "_")
            phrase = phrase[structural.end() :].strip()
            if qualifier not in qualifiers:
                qualifiers.append(qualifier)
            transforms.append(
                IntentTransform(
                    kind="structural_qualifier",
                    source_text=source,
                    derived_value=phrase,
                )
            )
        if phrase == before:
            return phrase


def _strip_trailing_qualifiers(
    value: str,
    *,
    qualifiers: list[str],
    transforms: list[IntentTransform],
) -> str:
    phrase = value
    trailing = re.search(
        r"\s+(?P<qualifiers>"
        r"(?:(?:full[- ]length|canonical)\s+)?(?:CDS|coding\s+sequence)"
        r"|full[- ]length|canonical"
        r")$",
        phrase,
        flags=re.IGNORECASE,
    )
    if not trailing:
        return phrase

    source = trailing.group("qualifiers").strip()
    lowered = source.casefold().replace("-", " ")
    ordered: list[str] = []
    if "full length" in lowered:
        ordered.append("full_length")
    if "canonical" in lowered:
        ordered.append("canonical")
    if re.search(r"\b(?:cds|coding\s+sequence)\b", lowered, re.IGNORECASE):
        ordered.append("coding_sequence")
    for qualifier in ordered:
        if qualifier not in qualifiers:
            qualifiers.append(qualifier)
    phrase = phrase[: trailing.start()].strip()
    transforms.append(
        IntentTransform(
            kind="structural_qualifier",
            source_text=source,
            derived_value=phrase,
        )
    )
    return phrase


def _supports_conservative_binomial_split(match: re.Match[str]) -> bool:
    """Accept only a lexically strong leading taxon expression.

    Title-cased protein phrases are indistinguishable from binomials by casing
    alone. Requiring a Latin-like species epithet plus a strong gene/protein
    identifier in the remaining phrase avoids converting ordinary names such
    as ``Tumor protein p53`` into fabricated organism filters.
    """

    organism_tokens = match.group("organism").split()
    remainder_tokens = match.group("identity").split()
    if len(organism_tokens) != 2 or not remainder_tokens:
        return False
    genus, species = organism_tokens
    if genus.casefold() in _NON_TAXONOMIC_LEADING_WORDS:
        return False
    if species.casefold() in _MOLECULAR_ROLE_WORDS:
        return False
    if not _LATIN_EPITHET_ENDING_RE.search(species):
        return False
    first_identity = remainder_tokens[0].strip(" ,;:.()[]{}")
    return _looks_like_identifier(first_identity) and (
        first_identity.isupper()
        or any(char.isupper() for char in first_identity[1:])
        or (
            first_identity[:1].isupper()
            and any(char.isdigit() for char in first_identity)
        )
    )


def _leading_common_organism_is_safe(
    remainder: str,
    canonical_organism: str,
) -> bool:
    """Avoid treating a host adjective inside a viral name as source taxon."""

    if canonical_organism in {
        "Homo sapiens",
        "Mus musculus",
        "Rattus norvegicus",
    } and _VIRAL_CONTEXT_RE.search(remainder):
        return False
    return True


def derive_target_intent(requested_target: str) -> TargetIntentV1:
    """Derive a bounded search intent without semantic alias substitution."""

    raw = str(requested_target or "").strip()
    if not raw:
        raise ValueError("requested_target must not be blank")

    identity = _clean_phrase(raw)
    organism: str | None = None
    gene_hint: str | None = None
    qualifiers: list[str] = []
    transforms: list[IntentTransform] = []

    identity = _strip_request_wrapper(identity, transforms=transforms)
    identity = _strip_assembly_design_wrapper(identity, transforms=transforms)
    identity = _strip_workflow_scope_suffix(identity, transforms=transforms)
    identity, accession_terms = _extract_explicit_accession_clause(
        identity,
        transforms=transforms,
    )
    if not accession_terms:
        identity, accession_terms = _extract_trailing_versioned_accession_clause(
            identity,
            transforms=transforms,
        )
    if not accession_terms and _BARE_ACCESSION_RE.fullmatch(identity):
        accession_terms = [identity]
        transforms.append(
            IntentTransform(
                kind="exact_accession_clause",
                source_text=identity,
                derived_value=f"{identity}|{identity}",
            )
        )

    # If an accession-shaped clause was present but failed its complete
    # suffix grammar, keep the whole residual phrase unresolved.  In
    # particular, do not reinterpret ``from exact public CDS accession ...``
    # as an organism clause after the exact binding was rejected.
    has_unvalidated_accession_clause = bool(
        not accession_terms
        and re.search(
            r"\b(?:accession|CDS|coding\s+sequence|DNA|nucleotide)\b"
            r".*\b[A-Za-z]{1,5}_?\d{3,}\.\d+\b",
            identity,
            flags=re.IGNORECASE,
        )
    )
    source_match = None if has_unvalidated_accession_clause else re.fullmatch(
        r"(?P<identity>.+?)\s+from\s+(?P<organism>[^,;]+)",
        identity,
        flags=re.IGNORECASE,
    )
    if source_match:
        identity = _clean_phrase(source_match.group("identity"))
        organism = _clean_phrase(source_match.group("organism"))
        transforms.append(
            IntentTransform(
                kind="source_organism_clause",
                source_text=source_match.group(0),
                derived_value=f"{identity}|{organism}",
            )
        )

    identity = _strip_qualifiers(
        identity,
        qualifiers=qualifiers,
        transforms=transforms,
    )

    if organism is None:
        for pattern, canonical_organism in _COMMON_ORGANISM_PREFIXES:
            match = pattern.match(identity)
            if not match:
                continue
            remainder = identity[match.end() :].strip()
            if not _leading_common_organism_is_safe(
                remainder,
                canonical_organism,
            ):
                continue
            source = match.group(0).strip()
            identity = remainder
            organism = canonical_organism
            transforms.append(
                IntentTransform(
                    kind="leading_organism",
                    source_text=source,
                    derived_value=canonical_organism,
                )
            )
            break

    if organism is None:
        binomial = re.fullmatch(
            r"(?P<organism>(?:[A-Z][a-z]+|[A-Z]\.)\s+[a-z][a-z.-]+)\s+"
            r"(?P<identity>.+)",
            identity,
        )
        if binomial and _supports_conservative_binomial_split(binomial):
            organism = _clean_phrase(binomial.group("organism"))
            identity = _clean_phrase(binomial.group("identity"))
            transforms.append(
                IntentTransform(
                    kind="leading_organism",
                    source_text=binomial.group("organism"),
                    derived_value=organism,
                )
            )

    identity = _strip_qualifiers(
        identity,
        qualifiers=qualifiers,
        transforms=transforms,
    )
    identity = _strip_trailing_qualifiers(
        identity,
        qualifiers=qualifiers,
        transforms=transforms,
    )

    words = identity.split()
    if len(words) == 1 and _looks_like_identifier(words[0]):
        gene_hint = words[0]
    elif words:
        first = words[0].strip(" ,;:.()[]{}")
        last = words[-1].strip(" ,;:.()[]{}")
        role_words = {word.casefold().strip(" ,;:.()[]{}") for word in words[1:]}
        if _looks_like_identifier(first) and role_words & _MOLECULAR_ROLE_WORDS:
            gene_hint = first
        elif _looks_like_identifier(last):
            gene_hint = last
        else:
            # A descriptive context may precede the actual identifier, for
            # example "yeast FLP recombinase".  Preserve the complete user
            # phrase, but expose a unique internal identifier when a molecular
            # role follows it.  This is lexical decomposition, not alias
            # resolution or target-specific substitution.
            internal_identifiers = [
                token.strip(" ,;:.()[]{}")
                for index, token in enumerate(words[1:-1], start=1)
                if _looks_like_identifier(token)
                and any(
                    later.casefold().strip(" ,;:.()[]{}")
                    in _MOLECULAR_ROLE_WORDS
                    for later in words[index + 1 :]
                )
            ]
            if len(internal_identifiers) == 1:
                gene_hint = internal_identifiers[0]
    if gene_hint:
        transforms.append(
            IntentTransform(
                kind="gene_hint",
                source_text=gene_hint,
                derived_value=gene_hint,
            )
        )

    discovery_terms = [identity]
    if organism and len(words) > 1:
        role = words[-1].casefold().strip(" ,;:.()[]{}")
        if role in _MOLECULAR_ROLE_WORDS:
            discovery_terms.append(words[-1])
            transforms.append(
                IntentTransform(
                    kind="molecular_role_hint",
                    source_text=identity,
                    derived_value=words[-1],
                )
            )
    if (
        len(words) > 1
        and gene_hint == words[0].strip(" ,;:.()[]{}")
        and any(
            word.casefold().strip(" ,;:.()[]{}") in _MOLECULAR_ROLE_WORDS
            for word in words[1:]
        )
    ):
        discovery_terms.append(words[0])
        transforms.append(
            IntentTransform(
                kind="molecular_role_hint",
                source_text=identity,
                derived_value=words[0],
            )
        )
        reordered = " ".join([*words[1:], words[0]])
        discovery_terms.append(reordered)
        transforms.append(
            IntentTransform(
                kind="molecular_role_hint",
                source_text=identity,
                derived_value=reordered,
            )
        )
    if gene_hint and gene_hint not in {
        words[0].strip(" ,;:.()[]{}") if words else "",
        words[-1].strip(" ,;:.()[]{}") if words else "",
    }:
        identifier_index = next(
            (
                index
                for index, token in enumerate(words)
                if token.strip(" ,;:.()[]{}") == gene_hint
            ),
            None,
        )
        if identifier_index is not None:
            contextual_suffix = " ".join(words[identifier_index:])
            discovery_terms.append(contextual_suffix)
            transforms.append(
                IntentTransform(
                    kind="molecular_role_hint",
                    source_text=identity,
                    derived_value=contextual_suffix,
                )
            )
            trailing_roles = words[identifier_index + 1 :]
            if trailing_roles:
                reordered_context = " ".join([*trailing_roles, gene_hint])
                discovery_terms.append(reordered_context)
                transforms.append(
                    IntentTransform(
                        kind="molecular_role_hint",
                        source_text=identity,
                        derived_value=reordered_context,
                    )
                )
    if (
        len(words) >= 3
        and gene_hint == words[0].strip(" ,;:.()[]{}")
        and words[-1].casefold().strip(" ,;:.()[]{}") in _MOLECULAR_ROLE_WORDS
        and any(
            word.casefold().strip(" ,;:.()[]{}") in {"dna", "rna"}
            for word in words[1:-1]
        )
    ):
        role_hint = f"{words[0]} {words[-1]}"
        discovery_terms.append(role_hint)
        transforms.append(
            IntentTransform(
                kind="molecular_role_hint",
                source_text=identity,
                derived_value=role_hint,
            )
        )

    return TargetIntentV1(
        requested_target_raw=raw,
        identity_term=identity,
        organism_term=organism,
        accession_terms=accession_terms,
        gene_hint=gene_hint,
        qualifiers=qualifiers,
        discovery_terms=list(dict.fromkeys(discovery_terms)),
        transforms=transforms,
    )
