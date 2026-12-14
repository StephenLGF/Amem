from __future__ import annotations
"""Pure, reversible dedup recommendations. No storage or model dependencies."""
from dataclasses import dataclass
from math import isfinite

@dataclass(frozen=True)
class Claim:
    id: str
    project: str
    subject: str
    predicate: str
    object: str
    polarity: str
    state: str
    scope: str
    as_of: str
    source_path: str
    source_kind: str
    source_sha256: str
    # An exact shared evidence identity, independently verified before calling.
    evidence_id: str = ""

    def semantic_key(self):
        return (self.project, self.subject, self.predicate, self.object,
                self.polarity, self.state, self.scope, self.as_of)

@dataclass(frozen=True)
class Recommendation:
    action: str
    canonical_id: str | None = None
    alias_id: str | None = None
    reason: str = ""

_RANK = {"original": 0, "independent": 1, "summary": 2}
_UNKNOWN = {"unknown", "unassigned", "unspecified", "?", "未知", "未确认"}

def _valid_field(value: str) -> bool:
    return bool(value.strip()) and value.strip().casefold() not in _UNKNOWN

def recommend(left: Claim, right: Claim, similarity: float) -> Recommendation:
    """Suggest an alias only for exact claims citing the same known evidence."""
    if not isfinite(similarity) or not 0 <= similarity <= 1:
        raise ValueError("similarity must be finite and in [0, 1]")
    if not left.id or not right.id or left.id == right.id:
        raise ValueError("two distinct stable claim IDs required")
    a, b = left.semantic_key(), right.semantic_key()
    if not all(_valid_field(x) for x in a+b):
        return Recommendation("review" if similarity > .90 else "keep", reason="incomplete_claim")
    if a != b:
        # Changed polarity, state, time, scope, or object never aliases.
        return Recommendation("review" if similarity > .90 else "keep", reason="different_claim")
    for c in (left, right):
        if c.source_kind not in _RANK or not _valid_field(c.source_path):
            return Recommendation("review", reason="unverified_provenance")
        if len(c.source_sha256) != 64 or any(ch not in "0123456789abcdef" for ch in c.source_sha256):
            return Recommendation("review", reason="unverified_fingerprint")
    if not _valid_field(left.evidence_id) or left.evidence_id != right.evidence_id:
        return Recommendation("review", reason="different_or_unverified_evidence")
    if "independent" in (left.source_kind, right.source_kind):
        return Recommendation("review", reason="independent_support_preserved")
    if left.source_kind == right.source_kind == "summary":
        return Recommendation("review", reason="direct_source_not_present")
    first, second = sorted((left, right), key=lambda c: (_RANK[c.source_kind], c.source_path, c.id))
    return Recommendation("suggest_alias", first.id, second.id, "same_claim_and_evidence")
