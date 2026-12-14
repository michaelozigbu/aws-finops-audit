from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Optional

RISK_ORDER = {"low": 0, "medium": 1, "high": 2}

RISK_LABELS = {
    "low": "Safe quick wins",
    "medium": "Needs a quick look",
    "high": "Plan carefully",
}

# Categories match the way we explain waste to founders and CFOs.
CATEGORIES = {
    "idle": "Idle & orphaned resources",
    "storage": "Storage upgrades",
    "compute": "Compute & databases",
    "network": "Network fees",
    "retention": "Retention & lifecycle",
}


@dataclass
class Finding:
    check: str
    category: str
    region: str
    resource_id: str
    summary: str
    recommendation: str
    monthly_savings: Optional[float]
    risk: str  # low | medium | high
    confidence: str  # high | medium | low (how sure we are about the dollar figure)
    resource_name: Optional[str] = None
    details: Dict[str, Any] = field(default_factory=dict)

    @property
    def annual_savings(self) -> Optional[float]:
        if self.monthly_savings is None:
            return None
        return self.monthly_savings * 12

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        if self.monthly_savings is not None:
            d["monthly_savings"] = round(self.monthly_savings, 2)
            d["annual_savings"] = round(self.monthly_savings * 12, 2)
        else:
            d["annual_savings"] = None
        return d
