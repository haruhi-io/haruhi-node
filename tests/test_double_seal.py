"""Double seals (chain/sealers.py, docs/pouw.md "Who seals"): a sealer that
signs two blocks at one height is banned from sealing, and loses its deposit
once bonds are on. Evidence is filed by any node that sees both blocks, and
a sealing node never signs a height twice itself."""

from __future__ import annotations

import copy
import io
from contextlib import redirect_stdout
from unittest import mock

import chain.sealers as sealers
from chain import node as chain_node
from chain.committee import dispute_id, normalize_dispute
from fastapi import HTTPException

from test_blocks_without_jobs import _Peer
from test_block_rate import tip_time
from test_sealers import INTERVAL, _Env


class _Twice(_Env):
    def setUp(self) -> None:
        super().setUp()
        self.seal_for("boot0", "boot1", "boot2")
        for _ in range(3):
            self.seal()
        self.common = list(chain_node._blocks)
        self.a, self.b = self.twice()

    def twice(self) -> tuple[list, list]:
        """Two chains, each one block past `common`, by the same sealer and address."""
        out = []
        for wait in (0, 1):
            chain_node._blocks[:] = self.common
            chain_node._rebuild_state_locked()
            chain_node._seal_guard["heights"].clear()  # a misbehaving sealer has no guard
            self.seal(wait=wait)
            out.append(list(chain_node._blocks))
        return out[0], out[1]

    def evidence(self) -> dict:
        prev = self.common[-1]["hash"]
        d = chain_node.double_seal_evidence(self.a[-1], self.b[-1], prev, prev)
        assert d is not None
        return d

    def check(self, d: dict) -> str:
        with chain_node._chain_lock:
            return chain_node._check_dispute(d, chain_node._blocks[-1]["height"] + 1)[0]


class EvidenceTests(_Twice):
    def test_two_blocks_one_height_one_sealer_is_proven(self) -> None:
        err, slashed = chain_node._check_dispute(self.evidence(), self.a[-1]["height"] + 1)
        self.assertEqual(err, "")
        self.assertEqual(slashed, [self.a[-1]["sealer"]["address"]])

    def test_the_same_block_twice_proves_nothing(self) -> None:
        d = self.evidence()
        d["headers"][1] = copy.deepcopy(d["headers"][0])
        self.assertIn("one block", self.check(d))

    def test_both_headers_must_be_at_one_height(self) -> None:
        d = self.evidence()
        d["headers"][1]["height"] += 1
        self.assertTrue(self.check(d))

    def test_two_honest_blocks_at_next_heights_prove_nothing(self) -> None:
        chain_node._blocks[:] = self.a
        chain_node._rebuild_state_locked()
        self._forget_identity()
        offender = self.a[-1]["sealer"]["address"]
        label = f"boot{self.boot.index(offender)}"
        self.seal_for(label)
        nxt = self.seal(wait=self.ranks_before_seal(offender) * sealers.SEAL_BACKOFF_S)
        prev = self.a[-1]
        d = chain_node.double_seal_evidence(prev, nxt, self.common[-1]["hash"], prev["hash"])
        self.assertIsNone(d)  # not even proposed: different heights
        forged = {**self.evidence(), "headers": [
            chain_node.header_of(prev, self.common[-1]["hash"], chain_node.tx_root(prev["tx"])),
            chain_node.header_of(nxt, prev["hash"], chain_node.tx_root(nxt["tx"]))]}
        self.assertRegex(self.check(forged), "one height|follow this chain")

    def ranks_before_seal(self, address: str) -> int:
        return self.ranks()[address]

    def test_blocks_from_another_chain_prove_nothing(self) -> None:
        """A reset keeps genesis and the sealer keys: an old-chain block must not count."""
        d = self.evidence()
        d["headers"][1]["prev"] = "ab" * 32
        self.assertIn("follow this chain", self.check(d))

    def test_a_signature_by_another_key_proves_nothing(self) -> None:
        from proto.signing import seal_message, sign_with

        d = self.evidence()
        h = d["headers"][1]
        h["sealer_sig"] = sign_with(self.store.keypair("other"), seal_message(chain_node._header_hash(h)))[1]
        self.assertIn("not signed by the sealer key in force", self.check(d))

    def test_a_retired_key_cannot_frame_its_address(self) -> None:
        """After an address moves to a new key, its old key can't sign two blocks against it."""
        offender = self.a[-1]["sealer"]["address"]
        with chain_node._chain_lock:
            book = chain_node._vwindow.sealers
            # The key the block was signed with: the one it registers, if the
            # rank draw made this its address's first block, else the one before.
            reg = self.a[-1]["sealer"].get("reg")
            old_key = reg["pubkey"] if reg else book.key_at(offender, self.a[-1]["height"])
            self.assertIsNotNone(old_key)
            book.keys[offender] = [(0, old_key), (1, "new-key")]  # replaced at height 1
        # Refused either way: a header that registers the old key, or one signed by it.
        self.assertRegex(self.check(self.evidence()), "not signed by the sealer key in force|had replaced")

    def test_a_key_registered_in_the_second_block_still_counts(self) -> None:
        """The second block may register a fresh key: each header is checked under its own."""
        from proto.signing import seal_message, sealer_auth_message, sign_with

        fresh = self.store.keypair("other")
        offender = self.a[-1]["sealer"]["address"]
        label = f"boot{self.boot.index(offender)}"
        auth_pub, auth_sig = sign_with(self.store.keypair(label), sealer_auth_message(fresh.public_key_hex, offender))
        d = self.evidence()
        h = d["headers"][1]
        h["sealer"] = {**h["sealer"], "reg": {"pubkey": fresh.public_key_hex, "auth_pubkey": auth_pub,
                                               "auth_sig": auth_sig, "anchor": "22" * 32, "n": 5, "epoch": 9}}
        h["sealer_sig"] = sign_with(fresh, seal_message(chain_node._header_hash(h)))[1]
        self.assertEqual(self.check(d), "")

    def test_a_tampered_header_proves_nothing(self) -> None:
        d = self.evidence()
        d["headers"][1]["time"] += 5  # its hash changes, so the signature no longer fits
        self.assertIn("signed", self.check(d))

    def test_too_old_an_offence_is_refused(self) -> None:
        with mock.patch.object(chain_node, "DISPUTE_WINDOW_BLOCKS", 0):
            self.assertIn("window", self.check(self.evidence()))

    def test_header_order_does_not_change_the_dispute(self) -> None:
        d = self.evidence()
        flipped = {**d, "headers": list(reversed(d["headers"]))}
        self.assertEqual(normalize_dispute(d), normalize_dispute(flipped))
        self.assertEqual(dispute_id(normalize_dispute(d)), dispute_id(normalize_dispute(flipped)))


class SettledTests(_Twice):
    def settle(self) -> dict:
        chain_node._blocks[:] = self.a
        chain_node._rebuild_state_locked()
        chain_node.submit_dispute(self.evidence())
        with redirect_stdout(io.StringIO()):
            block = self.seal()
        assert any(t.get("dispute") for t in block["tx"]), "the dispute should be in the block"
        return block

    def test_the_sealer_is_banned_from_the_sealer_set(self) -> None:
        offender = self.a[-1]["sealer"]["address"]
        block = self.settle()
        h = block["height"] + 1
        self.assertTrue(chain_node._vwindow.sealers.is_banned(offender, h))
        self.assertNotIn(offender, sealers.ranking_pool(chain_node._vwindow, h))
        self.assertFalse(chain_node._vwindow.sealers.is_banned(offender, h + sealers.SEALER_BAN_BLOCKS))
        for _ in range(3):  # the chain goes on without it
            self.assertNotEqual(self.seal()["sealer"]["address"], offender)
        self.assertEqual(self.replays(), chain_node._blocks[-1]["height"])

    def test_a_dispute_settles_once(self) -> None:
        self.settle()
        with self.assertRaises(HTTPException):
            chain_node.submit_dispute(self.evidence())

    def test_a_deposit_is_burned_whole(self) -> None:
        offender = self.a[-1]["sealer"]["address"]
        chain_node._bonds[offender] = 10_000
        with chain_node._chain_lock:
            d = {**normalize_dispute(self.evidence()), "slashed": [offender]}
            chain_node._apply_dispute_locked(d, chain_node._blocks[-1]["height"] + 1)
        self.assertNotIn(offender, chain_node._bonds)
        self.assertFalse([u for u in chain_node._unbonding if u["address"] == offender])


class FilingTests(_Twice):
    def test_a_sync_that_meets_the_second_block_files_the_evidence(self) -> None:
        chain_node._blocks[:] = self.a
        chain_node._rebuild_state_locked()
        with redirect_stdout(io.StringIO()):
            chain_node._sync_from("http://peer", _Peer(self.b))
        offender = self.a[-1]["sealer"]["address"]
        with chain_node._chain_lock:
            self.assertTrue(chain_node._seal_disputed_locked(offender, self.a[-1]["height"]))

    def test_polling_fetches_a_same_sealer_fork_until_it_is_disputed(self) -> None:
        class Summaries:
            def __init__(self, chain):
                self.chain = chain

            def get(self, url, params=None, timeout=None):
                from test_follower import _Resp

                picked = self.chain[-int(params["limit"]):]
                return _Resp({"blocks": [chain_node._block_summary(b) for b in reversed(picked)]})

        low, high = sorted((self.a, self.b), key=lambda c: c[-1]["hash"])
        chain_node._blocks[:] = low  # their fork has the higher hash: only the evidence is worth it
        chain_node._rebuild_state_locked()
        self.assertTrue(chain_node._rank_fork_wins("http://peer", Summaries(high)))
        with redirect_stdout(io.StringIO()):
            chain_node._sync_from("http://peer", _Peer(high))
        self.assertFalse(chain_node._rank_fork_wins("http://peer", Summaries(high)))


class GuardTests(_Env):
    def test_a_node_never_signs_a_height_twice(self) -> None:
        self.seal_for("boot0")
        self.seal(wait=self.ranks()[self.boot[0]] * sealers.SEAL_BACKOFF_S)
        wait = self.ranks()[self.boot[0]] * sealers.SEAL_BACKOFF_S
        self.seal(wait=wait)
        common = chain_node._blocks[:-1]
        chain_node._blocks[:] = common  # as if a reorg took our block 2 away
        chain_node._rebuild_state_locked()
        self.assertIsNone(chain_node.seal_block(now=tip_time() + INTERVAL + wait + 1))

    def test_a_guard_from_before_a_reset_does_not_stop_block_1(self) -> None:
        self.seal_for("boot0", "boot1", "boot2")
        for _ in range(3):
            self.seal()
        chain_node._blocks[:] = chain_node._blocks[:1]  # a reset: genesis only, the guard file kept
        chain_node._rebuild_state_locked()
        self.assertIsNotNone(chain_node.seal_block(now=tip_time() + INTERVAL))

    def test_the_guard_survives_a_restart_and_ignores_another_chain(self) -> None:
        path = str(self.store.path)
        with mock.patch.object(chain_node, "SEALER_WALLET", path), \
                mock.patch.object(chain_node, "SEALER_AUTH", ""), redirect_stdout(io.StringIO()):
            pub, sig = self.auth("boot0")
            chain_node.SEALER_AUTH = f"{pub}:{sig}"
            self._forget_identity()
            chain_node._sealer_identity()
            wait = self.ranks()[self.boot[0]] * sealers.SEAL_BACKOFF_S
            block = self.seal(wait=wait)
            self._forget_identity()
            chain_node._sealer_identity()  # restarted: the guard comes back from its file
            with chain_node._chain_lock:
                self.assertTrue(chain_node._signed_before_locked(block["sealer"]["address"], block["height"]))
                chain_node._blocks[1] = {**chain_node._blocks[1], "hash": "ff" * 32}  # another chain
                self.assertFalse(chain_node._signed_before_locked(block["sealer"]["address"], block["height"]))


class LastResortTests(_Env):
    def test_bans_alone_never_empty_the_sealer_set(self) -> None:
        h = chain_node._blocks[-1]["height"] + 1
        for a in self.boot:
            chain_node._vwindow.sealers.banned[a] = h + 100
        self.assertEqual(set(sealers.ranking_pool(chain_node._vwindow, h)), set(self.boot))
        chain_node._vwindow.sealers.banned[self.boot[0]] = 0  # one allowed again: the ban holds for the rest
        self.assertEqual(set(sealers.ranking_pool(chain_node._vwindow, h)), {self.boot[0]})
