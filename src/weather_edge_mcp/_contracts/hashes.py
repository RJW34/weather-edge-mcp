"""Evidence hashes carried across boundaries (WP-02): strategy, config, rules, dataset, order, policy.

Every artifact that changes a decision has a canonical SHA-256 recorded next to the decision, so a
replay/shadow/live comparison (WP-08) can prove the same policy and the same market semantics were used.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .errors import ContractError

_SHA = re.compile(r"^[0-9a-f]{64}$")


def canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")


def sha256_json(obj: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(obj)).hexdigest()


def sha256_file(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def check_sha(value: Any, *, field_name: str) -> str:
    if value is None or value == "":
        raise ContractError("hash_missing", field_name)
    if not isinstance(value, str) or not _SHA.match(value):
        raise ContractError("hash_invalid", f"{field_name}={value!r}")
    return value


@dataclass(frozen=True)
class EvidenceHashes:
    """Hashes that travel with an order proposal, a fill record, or an evaluation result."""
    strategy_sha256: str | None = None
    config_sha256: str | None = None
    contract_rules_sha256: str | None = None
    dataset_sha256: str | None = None
    policy_sha256: str | None = None
    order_intent_sha256: str | None = None
    extra: Mapping[str, str] = field(default_factory=dict)

    def require(self, *names: str) -> "EvidenceHashes":
        """Refuse when any named hash is missing/invalid (e.g. an executor requiring strategy+policy)."""
        for n in names:
            check_sha(getattr(self, n, None) if hasattr(self, n) else self.extra.get(n), field_name=n)
        return self

    def to_dict(self) -> dict[str, str | None]:
        d = {k: getattr(self, k) for k in ("strategy_sha256", "config_sha256", "contract_rules_sha256", "dataset_sha256", "policy_sha256", "order_intent_sha256")}
        d.update(self.extra)
        return d

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "EvidenceHashes":
        known = {"strategy_sha256", "config_sha256", "contract_rules_sha256", "dataset_sha256", "policy_sha256", "order_intent_sha256"}
        vals: dict[str, str | None] = {}
        for k in known:
            v = raw.get(k)
            vals[k] = None if v in (None, "") else check_sha(v, field_name=k)
        extra = {k: check_sha(v, field_name=k) for k, v in raw.items() if k not in known and v not in (None, "")}
        return cls(**vals, extra=extra)
