"""Ranked sealers and the seed chain (chain/sealers.py, docs/pouw.md "Who seals").

Bootstrap validators make up the sealer set here (the work pool is empty for
the first COMMITTEE_SEED_MAX_AGE blocks). One sealing node holds a sealer
key the validators' addresses authorised.
"""

from __future__ import annotations

import copy
import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import chain.sealers as sealers
from chain import node as chain_node
from haruhi_wallet.store import WalletStore
from proto.signing import seal_message, sealer_auth_message, sealer_auth_ok, sign_with

from test_block_rate import _reset, tip_time, work
from test_blocks_without_jobs import _Peer

INTERVAL = chain_node.BLOCK_INTERVAL_S
BACKOFF = sealers.SEAL_BACKOFF_S


class _Env(unittest.TestCase):
    def setUp(self) -> None:
        _reset()
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.store = WalletStore(Path(self.tmp.name) / "w.json")
        self.boot = [self.store.create(f"boot{i}").address for i in range(3)]
        self.store.create("sealer")
        self.store.create("other")
        self.key = self.store.keypair("sealer")
        for target, name, value in ((chain_node, "AUTO_SEAL", False), (chain_node, "SEAL_EMPTY_BLOCKS", True),
                                    (chain_node, "SEALERS_FROM_HEIGHT", 1), (chain_node, "SEAL_CHAIN_LENGTH", 50),
                                    (sealers, "ANCHOR_DELAY_BLOCKS", 2)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {"BOOTSTRAP_VALIDATORS": ",".join(self.boot)})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self._forget_identity)
        self.addCleanup(_reset)

    @staticmethod
    def _forget_identity() -> None:
        chain_node._sealer_id, chain_node._sealer_loaded = None, False
        chain_node._seal_chain_cache.clear()
        chain_node._sealer_blocked_logged.clear()

    def auth(self, label: str, key=None) -> tuple[str, str]:
        key = key or self.key
        acct = self.store.get(label=label)
        return sign_with(self.store.keypair(label), sealer_auth_message(key.public_key_hex, acct.address))

    def seal_for(self, *labels: str, key=None, previous=None) -> None:
        chain_node.set_sealer_identity(key or self.key, {self.store.get(label=l).address: self.auth(l, key)
                                                         for l in labels}, previous)

    def ranks(self) -> dict[str, int]:
        prev = chain_node._blocks[-1]
        h = prev["height"] + 1
        pool = sealers.ranking_pool(chain_node._vwindow, h)
        return {a: sealers.rank_of(pool, sealers.draw_seed(prev), h, a) for a in pool}

    def seal(self, wait: int = 0) -> dict:
        block = chain_node.seal_block(now=tip_time() + INTERVAL + wait)
        assert block is not None
        return block

    def replays(self, blocks: list[dict] | None = None) -> int:
        blocks = list(chain_node._blocks if blocks is None else blocks)
        return chain_node._replay(blocks[1:], 0)[-1]["height"]


def reseal(block: dict, prev: dict, key, time: int | None = None, **changes) -> dict:
    """`block` with sealer fields (and its time) changed, hashed and signed again."""
    b = copy.deepcopy(block)
    b["sealer"].update(changes)
    if time is not None:
        b["time"] = time
    b["hash"] = chain_node._block_hash(b["height"], prev["hash"], b["pouw"]["work_root"],
                                       chain_node.tx_root(b["tx"]), int(b["time"]), b.get("salt", ""),
                                       sealers.sealer_digest(b["sealer"]))
    b["sealer_sig"] = sign_with(key, seal_message(b["hash"]))[1]
    return b


class SealingTests(_Env):
    def test_a_node_with_no_sealer_key_seals_nothing(self) -> None:
        self.assertIsNone(chain_node.seal_block(now=tip_time() + INTERVAL))

    def test_the_first_block_registers_then_reveals_follow_the_delay(self) -> None:
        self.seal_for("boot0", "boot1", "boot2")
        first = self.seal()
        s = first["sealer"]
        self.assertEqual(s["rank"], 0)
        self.assertEqual(s["reveal"], "")
        self.assertEqual(s["reg"]["pubkey"], self.key.public_key_hex)
        blocks = [first] + [self.seal() for _ in range(5)]
        # The rank-0 address can differ per height; each one's reveals start
        # ANCHOR_DELAY_BLOCKS after its own registration.
        seen: dict[str, int] = {}
        for b in blocks:
            a, h = b["sealer"]["address"], b["height"]
            if b["sealer"]["reg"]:
                seen[a] = h
                continue
            due = h >= seen[a] + sealers.ANCHOR_DELAY_BLOCKS
            self.assertEqual(bool(b["sealer"]["reveal"]), due, (h, a))
        for prev, b in zip([chain_node._genesis] + blocks, blocks):
            self.assertEqual(b["sealer"]["seed"], sealers.next_seed(sealers.draw_seed(prev), b["sealer"]["reveal"]))
        self.assertEqual(self.replays(), blocks[-1]["height"])

    def test_draws_use_the_seed_not_the_hash(self) -> None:
        self.seal_for("boot0", "boot1", "boot2")
        b = self.seal()
        self.assertEqual(chain_node._vwindow.hash_at(b["height"]), b["sealer"]["seed"])
        self.assertNotEqual(b["sealer"]["seed"], b["hash"])

    def test_a_used_up_hash_chain_is_registered_again(self) -> None:
        chain_node.SEAL_CHAIN_LENGTH = 2
        self.seal_for("boot0", "boot1", "boot2")
        for _ in range(25):
            self.seal()
        epochs = {}
        for b in chain_node._blocks[1:]:
            if b["sealer"]["reg"]:
                epochs.setdefault(b["sealer"]["address"], []).append(b["sealer"]["reg"]["epoch"])
        self.assertTrue(any(e[:2] == [0, 1] for e in epochs.values()), epochs)
        self.assertEqual(self.replays(), 25)

    def test_a_restarted_node_carries_on_its_hash_chain(self) -> None:
        self.seal_for("boot0", "boot1", "boot2")
        for _ in range(6):
            self.seal()
        self._forget_identity()
        self.seal_for("boot0", "boot1", "boot2")  # same key, nothing remembered
        for _ in range(6):
            self.seal()
        regs = [b["sealer"]["address"] for b in chain_node._blocks[1:] if b["sealer"]["reg"]]
        self.assertEqual(len(regs), len(set(regs)), "an address registered again after the restart")
        self.assertEqual(self.replays(), 12)

    def _move_to_a_new_key(self, previous):
        boots = ("boot0", "boot1", "boot2")
        self.seal_for(*boots)
        regs: dict[str, int] = {}
        while len(regs) < 3 or chain_node._blocks[-1]["height"] < max(regs.values()) + sealers.ANCHOR_DELAY_BLOCKS:
            b = self.seal()  # until every address registered and its reveal is due
            if b["sealer"]["reg"]:
                regs[b["sealer"]["address"]] = b["height"]
            self.assertLess(b["height"], 200)
        self.store.create("sealer2")
        new = self.store.keypair("sealer2")
        self._forget_identity()
        self.seal_for(*boots, key=new, previous=previous)
        return new

    def test_a_node_moves_its_addresses_to_a_new_key_at_once(self) -> None:
        new = self._move_to_a_new_key([self.key])
        registered = {b["sealer"]["address"]: b["height"] for b in chain_node._blocks[1:] if b["sealer"]["reg"]}
        due_moves = 0
        for _ in range(15):
            b = self.seal()
            s, h = b["sealer"], b["height"]
            if s["reg"]:
                self.assertEqual(s["reg"]["pubkey"], new.public_key_hex)
                was_due = s["address"] in registered and h >= registered[s["address"]] + sealers.ANCHOR_DELAY_BLOCKS
                self.assertEqual(bool(s["reveal"]), was_due, "a due registration moves with the old key's reveal")
                due_moves += was_due
                registered[s["address"]] = h
        self.assertGreater(due_moves, 0)
        self.assertEqual(self.replays(), chain_node._blocks[-1]["height"])

    def test_without_the_old_key_a_move_waits_for_the_rotation_age(self) -> None:
        self._move_to_a_new_key(None)
        with redirect_stdout(io.StringIO()) as out:
            self.assertIsNone(chain_node.seal_block(now=tip_time() + INTERVAL + 10 * BACKOFF))
        self.assertIn("can't seal for", out.getvalue())

    def test_a_lower_rank_waits_its_back_off(self) -> None:
        ranks = self.ranks()
        label = next(f"boot{i}" for i, a in enumerate(self.boot) if ranks[a] == 2)
        self.seal_for(label)
        self.assertIsNone(chain_node.seal_block(now=tip_time() + INTERVAL + 2 * BACKOFF - 1))
        b = self.seal(wait=2 * BACKOFF)
        self.assertEqual(b["sealer"]["rank"], 2)
        self.assertEqual(self.replays(), 1)
        # The same block dated before its rank's slot is refused.
        early = reseal(b, chain_node._genesis, self.key, time=b["time"] - 1)
        self.assertEqual(self.replays([chain_node._genesis, early]), 0)

    def test_health_says_whether_this_node_can_seal(self) -> None:
        chain_node.AUTO_SEAL = True
        try:
            self.assertFalse(chain_node.health()["sealing"])
            self.seal_for("boot0")
            self.assertTrue(chain_node.health()["sealing"])
        finally:
            chain_node.AUTO_SEAL = False


class RuleTests(_Env):
    def setUp(self) -> None:
        super().setUp()
        self.seal_for("boot0", "boot1", "boot2")
        for _ in range(4):
            self.seal()
        for _ in range(20):  # who is rank 0 depends on the keys: seal until a block reveals
            if chain_node._blocks[-1]["sealer"]["reveal"]:
                break
            self.seal()
        self.good = list(chain_node._blocks)
        self.prev, self.last = self.good[-2], self.good[-1]
        assert self.last["sealer"]["reveal"], "the last block should carry a reveal"

    def refused(self, block: dict) -> bool:
        return self.replays(self.good[:-1] + [block]) == self.prev["height"]

    def test_the_good_chain_replays(self) -> None:
        self.assertFalse(self.refused(self.last))

    def test_a_claimed_rank_must_be_the_real_one(self) -> None:
        self.assertTrue(self.refused(reseal(self.last, self.prev, self.key, rank=self.last["sealer"]["rank"] + 1)))

    def test_a_wrong_reveal_is_refused(self) -> None:
        self.assertTrue(self.refused(reseal(self.last, self.prev, self.key, reveal="ab" * 32,
                                            seed=sealers.next_seed(sealers.draw_seed(self.prev), "ab" * 32))))

    def test_a_wrong_seed_is_refused(self) -> None:
        self.assertTrue(self.refused(reseal(self.last, self.prev, self.key, seed="00" * 32)))

    def test_another_key_cannot_sign(self) -> None:
        self.assertTrue(self.refused(reseal(self.last, self.prev, self.store.keypair("other"))))

    def test_a_missing_signature_is_refused(self) -> None:
        b = copy.deepcopy(self.last)
        b.pop("sealer_sig")
        self.assertTrue(self.refused(b))

    def test_a_block_without_sealer_fields_is_refused(self) -> None:
        b = copy.deepcopy(self.last)
        b.pop("sealer")
        self.assertTrue(self.refused(b))

    def test_an_address_outside_the_set_cannot_seal(self) -> None:
        other = self.store.get(label="other").address
        self.assertTrue(self.refused(reseal(self.last, self.prev, self.key, address=other)))

    def test_a_registration_needs_the_address_to_authorise_the_key(self) -> None:
        stranger = self.store.keypair("other")
        reg = {**self.good[1]["sealer"]["reg"], "pubkey": stranger.public_key_hex}
        b = reseal(self.good[1], self.good[0], stranger, reg=reg)
        self.assertEqual(self.replays([self.good[0], b]), 0)

    def test_sealer_fields_before_the_activation_height_are_refused(self) -> None:
        chain_node.SEALERS_FROM_HEIGHT = 10**12
        self.assertEqual(self.replays(self.good[:2]), 0)


class RegistrationTests(RuleTests):
    """Registering again while a reveal is due (review finding: a second way to pick the seed)."""

    def again(self, reveal: str = "", epoch_step: int = 1) -> dict:
        a = self.last["sealer"]["address"]
        first = next(b for b in self.good[1:] if b["sealer"]["address"] == a and b["sealer"]["reg"])
        reg = {**first["sealer"]["reg"], "anchor": "11" * 32, "epoch": first["sealer"]["reg"]["epoch"] + epoch_step}
        return reseal(self.last, self.prev, self.key, reg=reg, reveal=reveal,
                      seed=sealers.next_seed(sealers.draw_seed(self.prev), reveal))

    def test_registering_instead_of_a_due_reveal_is_refused(self) -> None:
        self.assertTrue(self.refused(self.again()))

    def test_registering_with_the_due_reveal_is_accepted(self) -> None:
        self.assertFalse(self.refused(self.again(reveal=self.last["sealer"]["reveal"])))

    def test_the_epoch_must_go_up(self) -> None:
        self.assertTrue(self.refused(self.again(reveal=self.last["sealer"]["reveal"], epoch_step=0)))

    def test_a_replaced_key_cannot_register_again(self) -> None:
        a = self.last["sealer"]["address"]
        vw = chain_node.ValidatorWindow()
        for blk in self.good[:-1]:  # the window as of the block before the last
            vw.push_block(blk)
        block = self.again(reveal=self.last["sealer"]["reveal"])
        self.assertEqual(sealers.check_sealer(block, self.prev, vw, INTERVAL), "")
        vw.sealers.keys[a] = [(0, self.key.public_key_hex), (1, "a-newer-key")]  # ours was replaced
        self.assertIn("replaced", sealers.check_sealer(block, self.prev, vw, INTERVAL))

    def test_an_old_registration_can_be_replaced_without_its_reveal(self) -> None:
        with mock.patch.object(sealers, "SEAL_ROTATE_AFTER_BLOCKS", 1):
            self.assertFalse(self.refused(self.again()))


class FutureTests(RuleTests):
    def test_a_sealed_block_may_be_only_seconds_ahead(self) -> None:
        now = self.last["time"] - chain_node.SEALED_FUTURE_S - 1
        self.assertTrue(chain_node._dated_too_late(self.last, now))
        self.assertFalse(chain_node._dated_too_late(self.last, now + 1))
        unsealed = {"height": 0, "time": self.last["time"]}
        self.assertFalse(chain_node._dated_too_late(unsealed, now))


class ForkChoiceTests(_Env):
    """Two blocks at one height, by sealers of different rank."""

    def fork(self, local_rank: int, remote_rank: int, local_extra: int = 0) -> tuple[list, list]:
        self.seal_for("boot0", "boot1", "boot2")
        self.seal()
        common = list(chain_node._blocks)
        ranks = self.ranks()
        by_rank = {r: f"boot{i}" for i, a in enumerate(self.boot) for r in [ranks[a]]}

        def build(rank: int, extra: int) -> list:
            chain_node._blocks[:] = common
            chain_node._rebuild_state_locked()
            self._forget_identity()
            self.seal_for(by_rank[rank])
            self.seal(wait=rank * BACKOFF)
            self.seal_for("boot0", "boot1", "boot2")
            for _ in range(extra):
                self.seal()
            return list(chain_node._blocks)

        remote = build(remote_rank, 0)
        local = build(local_rank, local_extra)
        return local, remote

    def test_the_lower_rank_wins_a_same_work_fork(self) -> None:
        local, remote = self.fork(local_rank=1, remote_rank=0)
        done = chain_node._sync_from("http://peer", _Peer(remote))
        self.assertTrue(done["synced"], done)
        self.assertEqual(chain_node._blocks[-1]["hash"], remote[-1]["hash"])

    def test_a_higher_rank_does_not(self) -> None:
        local, remote = self.fork(local_rank=0, remote_rank=1)
        self.assertFalse(chain_node._sync_from("http://peer", _Peer(remote))["synced"])
        self.assertEqual(chain_node._blocks[-1]["hash"], local[-1]["hash"])

    def test_two_blocks_of_one_sealer_settle_on_the_lower_hash(self) -> None:
        self.seal_for("boot0", "boot1", "boot2")
        self.seal()
        common = list(chain_node._blocks)
        blocks = []
        for wait in (0, 1):  # the same sealer, twice: different times, so different hashes
            chain_node._blocks[:] = common
            chain_node._rebuild_state_locked()
            chain_node._seal_guard["heights"].clear()  # a misbehaving sealer has no guard
            self.seal(wait=wait)
            blocks.append(list(chain_node._blocks))
        low, high = sorted(blocks, key=lambda c: c[-1]["hash"])
        for local, remote, wins in ((high, low, True), (low, high, False)):
            chain_node._blocks[:] = local
            chain_node._rebuild_state_locked()
            self.assertEqual(chain_node._sync_from("http://peer", _Peer(remote))["synced"], wins)
            self.assertEqual(chain_node._blocks[-1]["hash"], low[-1]["hash"])

    def test_a_malformed_sealer_field_does_not_crash_fork_choice(self) -> None:
        self.assertEqual(chain_node._first_rank([{}, {"sealer": "x", "hash": "h"}], 0), (float("inf"), "h"))

    def test_polling_fetches_a_same_height_fork_only_if_it_wins(self) -> None:
        local, remote = self.fork(local_rank=1, remote_rank=0)

        class Summaries:
            def __init__(self, chain):
                self.chain = chain

            def get(self, url, params=None, timeout=None):
                from test_follower import _Resp

                picked = self.chain[-int(params["limit"]):]
                return _Resp({"blocks": [chain_node._block_summary(b) for b in reversed(picked)]})

        self.assertTrue(chain_node._rank_fork_wins("http://peer", Summaries(remote)))
        chain_node._blocks[:] = remote
        chain_node._rebuild_state_locked()
        self.assertFalse(chain_node._rank_fork_wins("http://peer", Summaries(local)))

    def test_rank_settles_only_a_short_fork(self) -> None:
        local, remote = self.fork(local_rank=1, remote_rank=0, local_extra=sealers.RANK_REORG_BLOCKS)
        self.assertFalse(chain_node._sync_from("http://peer", _Peer(remote))["synced"])
        self.assertEqual(chain_node._blocks[-1]["hash"], local[-1]["hash"])


class SettingsTests(_Env):
    def test_sealer_rules_are_compared_consensus_settings(self) -> None:
        mine = chain_node.consensus_settings()
        for name in ("SEALERS_FROM_HEIGHT", "SEAL_BACKOFF_S", "ANCHOR_DELAY_BLOCKS", "RANK_REORG_BLOCKS",
                     "SEAL_ROTATE_AFTER_BLOCKS", "SEALER_BAN_BLOCKS"):
            self.assertIn(name, mine)

    def test_the_wallet_prints_a_working_authorisation(self) -> None:
        from wallet import cli

        out = io.StringIO()
        with redirect_stdout(out):
            cli.cmd_authorize_sealer(SimpleNamespace(wallet=str(self.store.path), label="boot0",
                                                     sealer_key=self.key.public_key_hex))
        line = next(x for x in out.getvalue().splitlines() if x.startswith("SEALER_AUTH="))
        pub, _, sig = line.split("=", 1)[1].partition(":")
        self.assertTrue(sealer_auth_ok(self.key.public_key_hex, self.boot[0], pub, sig))

    def test_a_node_loads_its_key_and_authorisations(self) -> None:
        pub, sig = self.auth("boot1")
        bad_pub, bad_sig = self.auth("boot2", key=self.store.keypair("other"))
        with mock.patch.object(chain_node, "SEALER_WALLET", str(self.store.path)), \
                mock.patch.object(chain_node, "SEALER_AUTH", f"{pub}:{sig},{bad_pub}:{bad_sig}"), \
                redirect_stdout(io.StringIO()):
            self._forget_identity()
            key, auths = chain_node._sealer_identity()
        self.assertEqual(key.public_key_hex, self.key.public_key_hex)
        self.assertEqual(set(auths), {self.boot[1], self.store.get(label="sealer").address})


if __name__ == "__main__":
    unittest.main()
