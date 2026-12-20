"""Capacity market matching: model + RAM + budget."""

from __future__ import annotations

import time
import unittest
from pathlib import Path

from gateway.market import AUTO_MODEL, CapacityMarket, quote_atoms
from proto.capacity import CapacityOffer, ModelOffer

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "config" / "model_registry.json"


class MarketTests(unittest.TestCase):
    def setUp(self) -> None:
        self.market = CapacityMarket(registry_path=REGISTRY, miner_urls=[])
        self.market.offers.clear()

    def test_quote_math(self) -> None:
        self.assertEqual(quote_atoms(50_000, 256), 50_000)
        self.assertEqual(quote_atoms(50_000, 1000), 50_000)
        self.assertEqual(quote_atoms(50_000, 1001), 100_000)

    def test_cheapest_sufficient_wins(self) -> None:
        self.market.register_offer(
            CapacityOffer(
                miner_id="small",
                endpoint="http://small:8200",
                ram_gb=4,
                models=[ModelOffer(model_id="tinyllama-1.1b-q4", min_ram_gb=2)],
                price_atoms_per_1k_tokens=40_000,
            )
        )
        self.market.register_offer(
            CapacityOffer(
                miner_id="big",
                endpoint="http://big:8200",
                ram_gb=64,
                models=[ModelOffer(model_id="tinyllama-1.1b-q4", min_ram_gb=2)],
                price_atoms_per_1k_tokens=80_000,
            )
        )
        q = self.market.match("tinyllama-1.1b-q4", max_tokens=256)
        self.assertTrue(q.matched)
        self.assertEqual(q.miner_id, "small")
        self.assertEqual(q.quote_atoms, 40_000)

    def test_ram_gate_blocks_undersized_miner(self) -> None:
        self.market.register_offer(
            CapacityOffer(
                miner_id="tiny-box",
                endpoint="http://t:8200",
                ram_gb=4,
                models=[ModelOffer(model_id="pouw-cpu-8b", min_ram_gb=10)],
                price_atoms_per_1k_tokens=10_000,
            )
        )
        # Offer claims the model but machine RAM < registry min_ram_gb (10)
        q = self.market.match("pouw-cpu-8b", max_tokens=256, max_price_atoms=1_000_000)
        # Must not select the undersized miner, and must not fall back to anything else.
        self.assertFalse(q.matched)
        self.assertEqual(q.error, "no_capacity")
        self.assertNotEqual(q.miner_id, "tiny-box")

    def test_vram_counts_toward_the_ram_gate(self) -> None:
        # 4 GB RAM + 8 GB GPU holds the 8B (min 10 GB) split across both.
        self.market.register_offer(
            CapacityOffer(
                miner_id="gpu-box",
                endpoint="http://g:8200",
                ram_gb=4,
                vram_gb=8,
                models=[ModelOffer(model_id="pouw-cpu-8b", min_ram_gb=10)],
                price_atoms_per_1k_tokens=10_000,
            )
        )
        q = self.market.match("pouw-cpu-8b", max_tokens=256, max_price_atoms=1_000_000)
        self.assertTrue(q.matched, q.reason)
        self.assertEqual(q.miner_id, "gpu-box")

    def test_budget_rejects(self) -> None:
        self.market.register_offer(
            CapacityOffer(
                miner_id="pricey",
                endpoint="http://p:8200",
                ram_gb=32,
                models=[ModelOffer(model_id="tinyllama-1.1b-q4", min_ram_gb=2)],
                price_atoms_per_1k_tokens=500_000,
            )
        )
        q = self.market.match("tinyllama-1.1b-q4", max_tokens=256, max_price_atoms=1000)
        self.assertFalse(q.matched)
        self.assertEqual(q.error, "over_budget")
        self.assertEqual(q.quote_atoms, 500_000)  # tells the user what it would cost

    def test_prefers_more_ram_when_price_ties(self) -> None:
        self.market.register_offer(
            CapacityOffer(
                miner_id="a",
                endpoint="http://a:8200",
                ram_gb=8,
                models=[ModelOffer(model_id="tinyllama-1.1b-q4", min_ram_gb=2)],
                price_atoms_per_1k_tokens=50_000,
            )
        )
        self.market.register_offer(
            CapacityOffer(
                miner_id="b",
                endpoint="http://b:8200",
                ram_gb=64,
                models=[ModelOffer(model_id="tinyllama-1.1b-q4", min_ram_gb=2)],
                price_atoms_per_1k_tokens=50_000,
            )
        )
        q = self.market.match("tinyllama-1.1b-q4", 128)
        self.assertEqual(q.miner_id, "b")

    def test_assigned_jobs_rotate_over_equal_miners(self) -> None:
        for mid in ("a", "b", "c"):
            self.market.register_offer(offer(mid, "tinyllama-1.1b-q4", 50_000, ram=8))
        picked = [self.market.match("tinyllama-1.1b-q4", 128, assign=True).miner_id
                  for _ in range(6)]
        self.assertEqual(sorted(picked[:3]), ["a", "b", "c"])
        self.assertEqual(picked[3:], picked[:3])

    def test_quotes_do_not_move_the_rotation(self) -> None:
        for mid in ("a", "b"):
            self.market.register_offer(offer(mid, "tinyllama-1.1b-q4", 50_000, ram=8))
        first = self.market.match("tinyllama-1.1b-q4", 128).miner_id
        self.assertEqual(self.market.match("tinyllama-1.1b-q4", 128).miner_id, first)

    def test_quotes_below_the_burn_floor_tie(self) -> None:
        # Both quotes are under the floor, so both jobs would cost the floor:
        # the cheaper sticker price must not take every job.
        self.market.register_offer(offer("cheap", "tinyllama-1.1b-q4", 10_000, ram=8))
        self.market.register_offer(offer("pricier", "tinyllama-1.1b-q4", 20_000, ram=8))
        picked = {self.market.match("tinyllama-1.1b-q4", 128, floor_atoms=1_000_000,
                                    assign=True).miner_id for _ in range(2)}
        self.assertEqual(picked, {"cheap", "pricier"})

    def test_cheaper_still_wins_above_the_floor(self) -> None:
        self.market.register_offer(offer("cheap", "tinyllama-1.1b-q4", 10_000, ram=8))
        self.market.register_offer(offer("pricier", "tinyllama-1.1b-q4", 20_000, ram=8))
        for _ in range(3):
            q = self.market.match("tinyllama-1.1b-q4", 128, floor_atoms=1, assign=True)
            self.assertEqual(q.miner_id, "cheap")

    def test_idle_miner_beats_rotation(self) -> None:
        self.market.register_offer(offer("busy", "tinyllama-1.1b-q4", 50_000, ram=8,
                                         in_flight=2, parallel=2))
        self.market.register_offer(offer("idle", "tinyllama-1.1b-q4", 50_000, ram=8))
        self.market.match("tinyllama-1.1b-q4", 128, assign=True)  # idle served last
        self.assertEqual(self.market.match("tinyllama-1.1b-q4", 128).miner_id, "idle")


def offer(miner_id: str, model_id: str, price: int, ram: float = 64, **kw) -> CapacityOffer:
    return CapacityOffer(
        miner_id=miner_id,
        endpoint=f"http://{miner_id}:8200",
        ram_gb=ram,
        models=[ModelOffer(model_id=model_id)],
        price_atoms_per_1k_tokens=price,
        **kw,
    )


class NoSubstitutionTests(unittest.TestCase):
    """A user gets the model they pay for, or a clear refusal."""

    def setUp(self) -> None:
        self.market = CapacityMarket(registry_path=REGISTRY, miner_urls=[])

    def test_unserved_model_is_refused_even_with_other_miners_up(self) -> None:
        self.market.register_offer(offer("box8", "pouw-cpu-8b", 100_000))
        self.market.register_offer(offer("mock", "pouw-mock", 1_000), pinned=True)
        q = self.market.match("pouw-cpu-72b-sharded", 256, max_price_atoms=10**12)
        self.assertFalse(q.matched)
        self.assertEqual(q.error, "no_capacity")
        self.assertEqual(q.miner_id, "")

    def test_unknown_model_is_refused(self) -> None:
        self.market.register_offer(offer("x", "some-random-gguf", 1))
        q = self.market.match("some-random-gguf", 256)
        self.assertFalse(q.matched)
        self.assertEqual(q.error, "unknown_model")

    def test_stale_offer_is_not_live(self) -> None:
        self.market.offer_ttl_s = 60
        self.market.register_offer(offer("gone", "pouw-cpu-8b", 100_000, updated_at=time.time() - 600))
        self.assertEqual(self.market.match("pouw-cpu-8b", 256).error, "no_capacity")
        self.assertFalse(self.market.availability()["pouw-cpu-8b"]["available"])
        # A pinned (in-process) miner never goes stale.
        self.market.register_offer(offer("local", "pouw-cpu-8b", 100_000, updated_at=0), pinned=True)
        self.assertTrue(self.market.match("pouw-cpu-8b", 256).matched)

    def test_availability_counts_live_nodes(self) -> None:
        self.market.register_offer(offer("a", "pouw-cpu-8b", 120_000))
        self.market.register_offer(offer("b", "pouw-cpu-8b", 90_000))
        avail = self.market.availability()
        self.assertEqual(avail["pouw-cpu-8b"]["nodes"], 2)
        self.assertEqual(avail["pouw-cpu-8b"]["min_price_atoms_per_1k"], 90_000)
        self.assertFalse(avail["pouw-cpu-72b-sharded"]["available"])
        self.assertEqual(avail["pouw-cpu-72b-sharded"]["nodes"], 0)


class AutoModelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.market = CapacityMarket(registry_path=REGISTRY, miner_urls=[])
        self.market.register_offer(offer("b8", "pouw-cpu-8b", 100_000))
        self.market.register_offer(offer("b32", "pouw-cpu-32b-sharded", 400_000))

    def test_picks_largest_live_model(self) -> None:
        q = self.market.match(AUTO_MODEL, 256)
        self.assertTrue(q.matched)
        self.assertEqual(q.model_id, "pouw-cpu-32b-sharded")  # 72B is not live
        self.assertEqual(q.requested_model, AUTO_MODEL)

    def test_steps_down_to_fit_budget(self) -> None:
        q = self.market.match(AUTO_MODEL, 256, max_price_atoms=150_000)
        self.assertTrue(q.matched)
        self.assertEqual(q.model_id, "pouw-cpu-8b")

    def test_uses_72b_when_live_and_affordable(self) -> None:
        self.market.register_offer(offer("frontier", "pouw-cpu-72b-sharded", 800_000))
        self.assertEqual(self.market.match(AUTO_MODEL, 256).model_id, "pouw-cpu-72b-sharded")

    def test_all_over_budget_says_so(self) -> None:
        q = self.market.match(AUTO_MODEL, 256, max_price_atoms=10)
        self.assertFalse(q.matched)
        self.assertEqual(q.error, "over_budget")

    def test_never_picks_mock(self) -> None:
        m = CapacityMarket(registry_path=REGISTRY, miner_urls=[])
        m.register_offer(offer("mock", "pouw-mock", 1), pinned=True)
        q = m.match(AUTO_MODEL, 256)
        self.assertFalse(q.matched)
        self.assertEqual(q.error, "no_capacity")

PIN_8B = "d98cdcbd03e17ce47681435b5150e34c1417f50b5c0019dd560e4882c5745785"  # catalog pin of pouw-cpu-8b
FT_A = "aa" * 32
FT_B = "bb" * 32


def hashed(miner_id: str, label: str, digest: str | None, price: int = 50_000, ram: float = 64) -> CapacityOffer:
    return CapacityOffer(miner_id=miner_id, endpoint=f"http://{miner_id}:8200", ram_gb=ram,
                         models=[ModelOffer(model_id=label, gguf_sha256=digest)],
                         price_atoms_per_1k_tokens=price)


class UncataloguedModelTests(unittest.TestCase):
    """Any weights can be served and asked for by file hash; the catalog is a default."""

    def setUp(self) -> None:
        self.market = CapacityMarket(registry_path=REGISTRY, miner_urls=[])

    def test_hash_id_matches_the_declared_file(self) -> None:
        self.market.register_offer(hashed("a", "my-finetune", FT_A))
        q = self.market.match("sha256:" + FT_A, 256)
        self.assertTrue(q.matched, q.reason)
        self.assertEqual((q.miner_id, q.model_id), ("a", "sha256:" + FT_A))
        self.assertEqual(q.work_weight, 1)  # uncatalogued: weight 1, whatever the miner claims

    def test_same_name_other_hash_is_never_a_substitute(self) -> None:
        self.market.register_offer(hashed("a", "my-finetune", FT_A, price=90_000))
        self.market.register_offer(hashed("b", "my-finetune", FT_B, price=10_000))
        self.assertEqual(self.market.match("sha256:" + FT_A, 256).miner_id, "a")
        self.assertEqual(self.market.match("sha256:" + FT_B, 256).miner_id, "b")
        self.assertEqual(self.market.match("sha256:" + "cc" * 32, 256).error, "no_capacity")

    def test_uncatalogued_name_alone_is_refused_with_a_hint(self) -> None:
        self.market.register_offer(hashed("a", "my-finetune", FT_A))
        q = self.market.match("my-finetune", 256)
        self.assertEqual(q.error, "unknown_model")
        self.assertIn("sha256:", q.reason)
        for bad in ("sha256:xyz", "sha256:" + "AA" * 32, "sha256:" + "a" * 63):
            self.assertEqual(self.market.match(bad, 256).error, "unknown_model", bad)

    def test_catalog_id_refuses_a_miner_with_another_build(self) -> None:
        self.market.register_offer(hashed("wrong", "pouw-cpu-8b", FT_A, price=1))
        self.assertEqual(self.market.match("pouw-cpu-8b", 256).error, "no_capacity")
        self.market.register_offer(hashed("right", "pouw-cpu-8b", PIN_8B, price=100_000))
        q = self.market.match("pouw-cpu-8b", 256)
        self.assertEqual((q.miner_id, q.work_weight), ("right", 3))
        # The other build is still reachable, by its own hash, at weight 1.
        q = self.market.match("sha256:" + FT_A, 256)
        self.assertEqual((q.miner_id, q.work_weight), ("wrong", 1))

    def test_hash_of_a_catalog_pin_keeps_the_catalog_weight(self) -> None:
        self.market.register_offer(hashed("right", "pouw-cpu-8b", PIN_8B))
        q = self.market.match("sha256:" + PIN_8B, 256)
        self.assertTrue(q.matched, q.reason)
        self.assertEqual(q.work_weight, 3)

    def test_hash_id_needs_a_declared_hash(self) -> None:
        self.market.register_offer(hashed("silent", "pouw-cpu-8b", None))
        self.assertTrue(self.market.match("pouw-cpu-8b", 256).matched)  # trusted on the catalog name
        self.assertEqual(self.market.match("sha256:" + PIN_8B, 256).error, "no_capacity")

    def test_availability_marks_catalogued(self) -> None:
        self.market.register_offer(hashed("a", "my-finetune", FT_A))
        self.market.register_offer(hashed("b", "other-label", FT_A))
        self.market.register_offer(hashed("c", "pouw-cpu-8b", PIN_8B))
        avail = self.market.availability()
        self.assertTrue(avail["pouw-cpu-8b"]["catalogued"])
        row = avail["sha256:" + FT_A]
        self.assertFalse(row["catalogued"])
        self.assertEqual((row["nodes"], row["names"]), (2, ["my-finetune", "other-label"]))
        self.assertNotIn("sha256:" + PIN_8B, avail)  # a catalog pin shows under its catalog id

    def test_auto_never_picks_an_uncatalogued_model(self) -> None:
        self.market.register_offer(hashed("a", "huge-405b", FT_A, price=1))
        self.assertEqual(self.market.match(AUTO_MODEL, 256).error, "no_capacity")

    def test_bad_declared_hash_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            ModelOffer(model_id="x", gguf_sha256="not-a-hash")
        self.assertEqual(ModelOffer(model_id="x", gguf_sha256="AB" * 32).gguf_sha256, "ab" * 32)

    def test_operator_catalog_replaces_the_shipped_one(self) -> None:
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            reg = Path(tmp) / "mine.json"
            reg.write_text(json.dumps({"models": [
                {"model_id": "my-finetune", "size_class": "7b", "work_weight": 2, "gguf_sha256": FT_A}]}))
            m = CapacityMarket(registry_path=reg, miner_urls=[])
            m.register_offer(hashed("a", "my-finetune", FT_A))
            q = m.match("my-finetune", 256)
            self.assertEqual((q.matched, q.work_weight), (True, 2))
            self.assertEqual(m.match("pouw-cpu-8b", 256).error, "unknown_model")

class MinerDeclaresHashTests(unittest.TestCase):
    """The miner hashes the file it loaded and offers it under `sha256:<hash>` too."""

    def test_offer_declares_the_file_hash(self) -> None:
        import hashlib
        import tempfile
        from unittest import mock

        from miner import capacity

        with tempfile.TemporaryDirectory() as tmp:
            gguf = Path(tmp) / "my-finetune.gguf"
            gguf.write_bytes(b"weights" * 1000)
            digest = hashlib.sha256(gguf.read_bytes()).hexdigest()
            ids = capacity.served_model_ids("my-finetune", str(gguf), "llama")
            self.assertEqual(ids, ["my-finetune", "sha256:" + digest])
            self.assertEqual(Path(str(gguf) + ".sha256").read_text().strip(), digest)  # stamp kept
            with mock.patch.dict("os.environ", {"MINER_RAM_GB": "8"}):
                offer = capacity.build_capacity_offer(miner_id="m", model_id="my-finetune",
                                                      model_path=str(gguf), backend="llama")
            self.assertEqual([(m.model_id, m.gguf_sha256) for m in offer.models], [("my-finetune", digest)])
            self.assertTrue(offer.supports("sha256:" + digest, 0))
            # A mock miner declares no file and no hash.
            self.assertEqual(capacity.served_model_ids("x", str(gguf), "mock"), ["pouw-mock"])
            self.assertIsNone(capacity.model_file_sha256(str(Path(tmp) / "missing.gguf")))


if __name__ == "__main__":
    unittest.main()
