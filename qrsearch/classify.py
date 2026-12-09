"""Decide whether an award offer is priced at saver level.

Qatar Privilege Club (2026) sells Qatar-operated awards in tiers:

* **Off-Peak** and **Peak** - saver pricing (peak is roughly 20-35% higher),
  plus occasional **Privilege Deals** (up to 25% off saver);
* **Flexi** (formerly "Q2") - always twice the off-peak price, released when
  saver space is gone.

Order of evidence:

1. ``label`` - the fare's own label/fare family names a tier;
2. ``pair``  - the same itinerary is offered at two prices about 2x apart:
   the lower one is saver;
3. ``price`` - compared with the route's saver baseline (lowest saver price
   seen for that origin/destination/cabin): <= ``saver_max_ratio`` x baseline
   is saver, >= ``flexi_min_ratio`` x baseline is flexi.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable

from .config import ClassifyConfig
from .models import AwardOffer

Baseline = Callable[[str, str, str], int | None]


class Classifier:
    def __init__(self, cfg: ClassifyConfig):
        self.cfg = cfg
        self.saver_re = [re.compile(p, re.I) for p in cfg.saver_patterns]
        self.flexi_re = [re.compile(p, re.I) for p in cfg.flexi_patterns]

    def label_tier(self, label: str | None) -> str | None:
        """Tier named by a label; the first " / " part that names one wins."""
        if not label:
            return None
        for part in label.split(" / "):
            if any(r.search(part) for r in self.flexi_re):
                return "flexi"
            if any(r.search(part) for r in self.saver_re):
                return "saver"
        return None

    def ratio_tier(self, avios: int, baseline: int | None) -> str | None:
        if not baseline or not avios:
            return None
        ratio = avios / baseline
        if ratio <= self.cfg.saver_max_ratio:
            return "saver"
        if ratio >= self.cfg.flexi_min_ratio:
            return "flexi"
        return None

    def classify(self, offers: list[AwardOffer], baseline: Baseline | None = None) -> list[AwardOffer]:
        for o in offers:
            tier = self.label_tier(o.fare_label)
            if tier:
                o.tier, o.tier_source = tier, "label"

        # Same itinerary + cabin at two price points ~2x apart.
        groups: dict[tuple, list[AwardOffer]] = defaultdict(list)
        for o in offers:
            if o.tier == "unknown" and o.avios:
                groups[(o.itinerary_key(), o.cabin)].append(o)
        for group in groups.values():
            low, high = min(o.avios for o in group), max(o.avios for o in group)
            if high >= low * 1.7:
                for o in group:
                    o.tier = "saver" if o.avios <= low * self.cfg.saver_max_ratio else "flexi"
                    o.tier_source = "pair"

        # Price relative to a saver baseline: labelled savers in this response first, then history.
        local: dict[tuple, int] = {}
        for o in offers:
            if o.tier == "saver" and o.tier_source in ("label", "pair") and o.avios:
                key = (o.origin, o.destination, o.cabin)
                local[key] = min(local.get(key, o.avios), o.avios)
        for o in offers:
            if o.tier != "unknown" or not o.avios:
                continue
            key = (o.origin, o.destination, o.cabin)
            base = local.get(key)
            if base is None and baseline is not None:
                base = baseline(o.origin, o.destination, o.cabin)
            tier = self.ratio_tier(o.avios, base)
            if tier:
                o.tier, o.tier_source = tier, "price"
        return offers
