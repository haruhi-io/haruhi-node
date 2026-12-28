"""Model registry + capacity offers + matcher (capacity market v1).

Rule: a user gets the model they pay for, or a clear refusal. There is no
fallback to "whatever the local miner has". `pouw-auto` picks the largest
model that is live right now and fits the user's budget, and the quote names
the model that will actually run.

The registry is the default catalog, not a gate. A model is named either by
its catalog `model_id` or, for any weights at all, by `sha256:<file hash>`.
Catalogued models keep their catalog work weight; uncatalogued ones count 1
(a miner's own size claim can't be trusted for rewards). `MODEL_REGISTRY`
points a gateway at another catalog file.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import httpx

from proto.capacity import CapacityOffer, ModelInfo, Quote, hash_model_id, model_hash_of
from proto.units import hrh

AUTO_MODEL = "pouw-auto"
OFFER_TTL_S = float(os.getenv("OFFER_TTL_S", "300"))
PULL_OFFER_TTL_S = float(os.getenv("PULL_OFFER_TTL_S", "60"))


def quote_atoms(price_per_1k: int, max_tokens: int) -> int:
    return int(math.ceil(max(1, max_tokens) / 1000.0) * price_per_1k)


@dataclass(frozen=True)
class ModelSpec:
    """What the gateway knows about a requested model id."""
    model_id: str
    catalogued: bool
    pin: str | None  # the exact file hash the id stands for, if any
    work_weight: int
    min_ram_gb: float


def size_rank(info: ModelInfo) -> float:
    """Parameter count in billions from `size_class` ("72b" -> 72). Mock -> -1."""
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*b\s*$", info.size_class.lower())
    return float(m.group(1)) if m else -1.0


class CapacityMarket:
    def __init__(
        self,
        registry_path: str | Path | None = None,
        miner_urls: list[str] | None = None,
        offer_ttl_s: float | None = None,
    ) -> None:
        self.registry_path = Path(
            registry_path
            or os.getenv("MODEL_REGISTRY", "config/model_registry.json")
        )
        env_miners = os.getenv("MINER_URLS", "") or os.getenv("MINER_URL", "")
        self.miner_urls = miner_urls if miner_urls is not None else [
            u.strip() for u in env_miners.split(",") if u.strip()
        ]
        self.offer_ttl_s = OFFER_TTL_S if offer_ttl_s is None else offer_ttl_s
        self.models: dict[str, ModelInfo] = {}
        self.offers: dict[str, CapacityOffer] = {}
        # The chain's own model list (MODEL_LIST), id -> weight; None: it takes any model.
        self.listed: dict[str, int] | None = None
        self.pinned: set[str] = set()  # in-process miners: never go stale
        # Order in which miners were last handed a job, for rotating equal offers.
        self._last_assigned: dict[str, int] = {}
        self._assign_seq = 0
        self.reload_registry()

    # ------------------------------------------------------------ registry

    def reload_registry(self) -> None:
        self.models.clear()
        if not self.registry_path.exists():
            return
        raw = json.loads(self.registry_path.read_text(encoding="utf-8"))
        for m in raw.get("models", []):
            info = ModelInfo.model_validate(m)
            self.models[info.model_id] = info

    def list_models(self) -> list[ModelInfo]:
        return list(self.models.values())

    def get_model(self, model_id: str) -> ModelInfo | None:
        return self.models.get(model_id)

    def catalog_pins(self) -> dict[str, str]:
        """file hash -> catalog model_id, for catalog entries that pin one."""
        return {m.gguf_sha256.lower(): mid for mid, m in self.models.items() if m.gguf_sha256}

    def spec(self, model_id: str) -> ModelSpec | None:
        """How `model_id` is matched and weighted, or None if it names nothing.

        A catalog id keeps its catalog pin and work weight. `sha256:<hex>`
        names exactly that file: if the catalog pins the same hash it gets that
        entry's weight and RAM floor, otherwise weight 1 and no floor.

        Where the chain has a model list, an id that isn't on it names nothing
        (its work would be refused), and the chain's weight counts."""
        spec = self._spec(model_id)
        if spec is None or self.listed is None:
            return spec
        weight = self.listed.get(model_id)
        return None if weight is None else replace(spec, work_weight=weight)

    def _spec(self, model_id: str) -> ModelSpec | None:
        info = self.models.get(model_id)
        if info is not None:
            return ModelSpec(model_id, True, (info.gguf_sha256 or "").lower() or None,
                             info.work_weight, info.min_ram_gb)
        digest = model_hash_of(model_id)
        if digest is None:
            return None
        known = self.models.get(self.catalog_pins().get(digest, ""))
        if known is not None:
            return ModelSpec(model_id, True, digest, known.work_weight, known.min_ram_gb)
        return ModelSpec(model_id, False, digest, 1, 0.0)

    # -------------------------------------------------------------- offers

    def refresh_offers(self, timeout: float = 5.0) -> list[CapacityOffer]:
        found: list[CapacityOffer] = []
        if not self.miner_urls:
            return found
        with httpx.Client(timeout=timeout) as client:
            for url in self.miner_urls:
                try:
                    resp = client.get(f"{url.rstrip('/')}/capacity")
                    resp.raise_for_status()
                    offer = CapacityOffer.model_validate(resp.json())
                    if not offer.endpoint:
                        offer.endpoint = url.rstrip("/")
                    offer.updated_at = time.time()
                    self.offers[offer.miner_id] = offer
                    found.append(offer)
                except Exception:  # noqa: BLE001
                    continue
        return found

    def register_offer(self, offer: CapacityOffer, pinned: bool = False) -> None:
        self.offers[offer.miner_id] = offer
        if pinned:
            self.pinned.add(offer.miner_id)
        else:
            self.pinned.discard(offer.miner_id)

    def live_offers(self) -> list[CapacityOffer]:
        now = time.time()
        return [
            o for o in self.offers.values()
            if o.miner_id in self.pinned or now - o.updated_at <= self._ttl(o)
        ]

    def _ttl(self, offer: CapacityOffer) -> float:
        # Pull miners heartbeat on every poll (seconds apart), so a short gap
        # means they are gone; push miners are refreshed less often.
        if offer.endpoint.startswith("pull:"):
            return min(self.offer_ttl_s, PULL_OFFER_TTL_S)
        return self.offer_ttl_s

    def _serving(self, model_id: str, require_payout: bool = False,
                 require_sealing: bool = False, miner_address: str = "") -> list[CapacityOffer]:
        spec = self.spec(model_id)
        if spec is None:
            return []
        return [
            o for o in self.live_offers()
            if o.supports(model_id, spec.min_ram_gb, spec.pin) and not o.full
            and (o.payout_address or not require_payout)
            and ((o.enc_pubkey and o.node_pubkey) or not require_sealing)
            and (o.payout_address == miner_address or not miner_address)
        ]

    # -------------------------------------------------------- availability

    def availability(self) -> dict[str, dict[str, Any]]:
        """Per model: is it live, on how many nodes, from what price. Every
        catalog entry (live or not), then every uncatalogued file a live miner
        declares, as `sha256:<hex>` with the names miners gave it."""
        out: dict[str, dict[str, Any]] = {}
        for mid, info in self.models.items():
            serving = self._serving(mid)
            prices = [o.price_atoms_per_1k_tokens for o in serving]
            out[mid] = {
                "available": bool(serving),
                "catalogued": True,
                "nodes": len(serving),
                "min_price_atoms_per_1k": min(prices) if prices else None,
                "suggested_price_atoms_per_1k": info.suggested_price_atoms_per_1k,
            }
        for mid, names in self.uncatalogued_live().items():
            serving = self._serving(mid)
            prices = [o.price_atoms_per_1k_tokens for o in serving]
            out[mid] = {
                "available": bool(serving),
                "catalogued": False,
                "nodes": len(serving),
                "min_price_atoms_per_1k": min(prices) if prices else None,
                "suggested_price_atoms_per_1k": None,
                "names": names,
            }
        return out

    def uncatalogued_live(self) -> dict[str, list[str]]:
        """`sha256:<hex>` -> names miners gave it, for every file a live miner
        declares that the catalog does not pin."""
        pins = self.catalog_pins()
        listed = self.listed
        out: dict[str, set[str]] = {}
        for o in self.live_offers():
            for m in o.models:
                if (m.gguf_sha256 and m.gguf_sha256 not in pins
                        and (listed is None or hash_model_id(m.gguf_sha256) in listed)):
                    out.setdefault(hash_model_id(m.gguf_sha256), set()).add(m.model_id)
        return {k: sorted(v) for k, v in sorted(out.items())}

    # ------------------------------------------------------------ matching

    def _refuse(self, requested: str, model_id: str, max_tokens: int, error: str, reason: str,
                price: int = 0) -> Quote:
        return Quote(
            model_id=model_id,
            requested_model=requested,
            max_tokens=max_tokens,
            miner_id="",
            endpoint="",
            price_atoms_per_1k_tokens=price,
            quote_atoms=quote_atoms(price, max_tokens) if price else 0,
            ram_gb=0,
            matched=False,
            error=error,
            reason=reason,
        )

    def _match_one(self, model_id: str, max_tokens: int, max_price_atoms: int | None,
                   requested: str, floor_atoms: int = 0, require_payout: bool = False,
                   require_sealing: bool = False, miner_address: str = "") -> Quote:
        spec = self.spec(model_id)
        if spec is None and self.listed is not None and self._spec(model_id) is not None:
            return self._refuse(requested, model_id, max_tokens, "unknown_model",
                                f"{model_id!r} is not on this network's model list, so the chain "
                                "wouldn't record the job")
        if spec is None:
            return self._refuse(requested, model_id, max_tokens, "unknown_model",
                                f"{model_id!r} is not in this gateway's catalog; to ask for any other "
                                "weights, name them by file hash: sha256:<64 hex>")
        serving = self._serving(model_id, require_payout, require_sealing, miner_address)
        if not serving:
            extra = " with a payout address (needed to pay a miner directly)" if require_payout else ""
            if miner_address:
                extra = f" from the miner you chose ({miner_address})"
            if require_sealing:
                extra += " that can open sealed prompts"
            return self._refuse(requested, model_id, max_tokens, "no_capacity",
                                f"no live node is serving {model_id!r}{extra} right now")
        # floor_atoms is the floor for a weight-1 token; a bigger model's
        # tokens are worth more work units, so its floor is that many times higher.
        weight = spec.work_weight
        floor_atoms = floor_atoms * weight
        priced = sorted(
            ((quote_atoms(o.price_atoms_per_1k_tokens, max_tokens), o) for o in serving),
            # Cheapest by what the job will really cost: a quote below the
            # chain's burn floor is raised to it, so those offers tie. Among
            # ties: the least loaded miner (jobs per parallel slot), then the
            # one handed a job longest ago (so a steady trickle rotates over
            # every miner instead of always hitting one), then more RAM.
            key=lambda t: (
                max(t[0], floor_atoms),
                t[1].load,
                self._last_assigned.get(t[1].miner_id, 0),
                -t[1].ram_gb,
                t[1].miner_id,
            ),
        )
        q, offer = priced[0]
        # What the job will really cost: the quote, raised to the floor. Checked
        # here so pouw-auto steps down to a smaller model instead of failing.
        cost = max(q, floor_atoms)
        if max_price_atoms is not None and cost > max_price_atoms:
            return self._refuse(
                requested, model_id, max_tokens, "over_budget",
                f"the cheapest live quote for {model_id!r} is {hrh(cost)}; your budget is {hrh(max_price_atoms)}",
                price=offer.price_atoms_per_1k_tokens,
            )
        return Quote(
            model_id=model_id,
            requested_model=requested,
            max_tokens=max_tokens,
            miner_id=offer.miner_id,
            endpoint=offer.endpoint,
            price_atoms_per_1k_tokens=offer.price_atoms_per_1k_tokens,
            quote_atoms=q,
            ram_gb=offer.ram_gb,
            matched=True,
            reason="cheapest live offer",
            work_weight=weight,
            payout_address=offer.payout_address,
            node_pubkey=offer.node_pubkey,
            enc_pubkey=offer.enc_pubkey,
            enc_sig=offer.enc_sig,
        )

    def match(
        self,
        model_id: str,
        max_tokens: int,
        max_price_atoms: int | None = None,
        floor_atoms: int = 0,
        assign: bool = False,
        require_payout: bool = False,
        require_sealing: bool = False,
        miner_address: str = "",
        job_kind: str = "text",
        tools: bool = False,
    ) -> Quote:
        """Pick a miner. `floor_atoms` is the least any job can cost (the chain's
        burn floor). `assign=True` means the job is really being sent, so the
        chosen miner moves to the back of the rotation; quotes leave it alone.
        `require_payout` skips miners with no payout address (self-pay).
        `job_kind` and `tools` narrow what pouw-auto may pick: a model of that
        kind, and one that can call tools."""
        q = self._match(model_id, max_tokens, max_price_atoms, floor_atoms, require_payout, require_sealing,
                        miner_address, job_kind, tools)
        if assign and q.matched:
            self._assign_seq += 1
            self._last_assigned[q.miner_id] = self._assign_seq
        return q

    def _match(self, model_id: str, max_tokens: int, max_price_atoms: int | None,
               floor_atoms: int, require_payout: bool = False, require_sealing: bool = False,
               miner_address: str = "", job_kind: str = "text", tools: bool = False) -> Quote:
        if model_id != AUTO_MODEL:
            return self._match_one(model_id, max_tokens, max_price_atoms, model_id, floor_atoms,
                                   require_payout, require_sealing, miner_address)

        # pouw-auto: largest live real model within budget. Never the mock backend.
        ladder = sorted(
            (m for m in self.models.values()
             if size_rank(m) > 0 and m.job_kind == job_kind and (m.tool_format or not tools)),
            key=lambda m: (-size_rank(m), m.model_id),
        )
        first_refusal: Quote | None = None
        for info in ladder:
            q = self._match_one(info.model_id, max_tokens, max_price_atoms, AUTO_MODEL, floor_atoms,
                                require_payout, require_sealing, miner_address)
            if q.matched:
                q.reason = f"pouw-auto: largest live model within budget ({info.model_id})"
                return q
            if q.error == "over_budget" and first_refusal is None:
                first_refusal = q
        if first_refusal is not None:
            first_refusal.reason = "pouw-auto: every live model is over budget. " + first_refusal.reason
            return first_refusal
        return self._refuse(AUTO_MODEL, AUTO_MODEL, max_tokens, "no_capacity",
                            "pouw-auto: no real model is being served right now")

    def network_stats(self) -> dict[str, Any]:
        offers = self.live_offers()
        total_ram = sum(o.ram_gb for o in offers)
        model_coverage: dict[str, int] = {}
        for o in offers:
            for m in o.models:
                model_coverage[m.model_id] = model_coverage.get(m.model_id, 0) + 1
        return {
            "miners": len(offers),
            "total_ram_gb": total_ram,
            "models_available": model_coverage,
            "registry_size": len(self.models),
        }
