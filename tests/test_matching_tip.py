"""The tip that matches the chain's own jobs, and what explorers read about them
(docs/DRAWN-JOBS.md, part 4)."""

from __future__ import annotations

import unittest
from unittest import mock

from chain import drawn
from chain import node as chain_node
from gateway import payer
from gateway.chain_client import ChainClient
from gateway.payer import min_charge_for
from test_drawn_jobs import CheckedEnv, seal, seal_to
from test_selfpay import GatewaySelfPayTests as _SelfPay


def batch(n: int, stakes: int) -> dict:
    return {"n": n, "root": "ab" * 32, "stakes": stakes}


class ExtraJobTests(unittest.TestCase):
    """What one more token would have earned: `each` is the miner's part of a pick."""

    def setUp(self) -> None:
        self.each = drawn.pick_atoms(0) * 95 // 100

    def worth(self, batches: dict, drawn_from: dict, paid: int, undecided: int = 0) -> int:
        picks = [(a, i) for a, k in drawn_from.items() for i in range(k)]
        return drawn.extra_job_atoms(0, batches, picks, paid, undecided)

    def test_many_equal_miners_get_nearly_the_average(self) -> None:
        b = {f"a{i}": batch(1000, 9) for i in range(20)}
        got = self.worth(b, {a: 6 for a in b}, 120)
        self.assertEqual(got, 120 * self.each * 95 // (100 * 20_000 * 64))

    def test_a_miner_alone_gains_nothing_from_more(self) -> None:
        self.assertEqual(self.worth({"a": batch(1000, 200)}, {"a": 120}, 120), 0)

    def test_a_used_up_deposit_and_a_stamp_do_not_count(self) -> None:
        b = {"a": batch(1000, 100), "b": batch(1000, 100)}
        plain = self.worth(b, {"a": 10, "b": 10}, 20)
        self.assertGreater(plain, 0)
        more = {**b, "full": batch(5, 5), "stamp": batch(10**6, 0)}
        self.assertEqual(self.worth(more, {"a": 10, "b": 10, "full": 5, "stamp": 1}, 26), plain)

    def test_nothing_paid_is_worth_nothing_and_undecided_counts_against(self) -> None:
        b = {"a": batch(1000, 100), "b": batch(1000, 100)}
        self.assertEqual(self.worth(b, {"a": 10, "b": 10}, 0, 20), 0)
        self.assertEqual(self.worth({}, {}, 0), 0)
        whole, half = self.worth(b, {"a": 10, "b": 10}, 20), self.worth(b, {"a": 10, "b": 10}, 10, 10)
        self.assertAlmostEqual(half, whole / 2, delta=1)

    def test_one_odd_round_moves_nothing(self) -> None:
        book = drawn.DrawnBook()
        self.assertEqual(book.token_atoms(), 0)
        book.settled = {r: {"extra_token_atoms": 10} for r in range(10, 15)}
        self.assertEqual(book.token_atoms(), 10)
        book.settled[14] = {"extra_token_atoms": 10**9}
        book.settled[13] = {"extra_token_atoms": 0}
        self.assertEqual(book.token_atoms(), 10)
        del book.settled[12], book.settled[11]  # missing rounds count as nothing
        self.assertEqual(book.token_atoms(), 0)

    def test_undoing_a_block_keeps_the_figures(self) -> None:
        book = drawn.DrawnBook()
        book.settled, book.minted_atoms, book.burned_atoms = {3: {"jobs": 1}}, 5, 6
        copied = book.copy()
        self.assertEqual(vars(copied), vars(book))
        copied.settled[4] = {}
        self.assertEqual(list(book.settled), [3])


class PriceTests(unittest.TestCase):
    def test_the_larger_tip_counts(self) -> None:
        self.assertEqual(min_charge_for(1000, 10), 11_000)
        self.assertEqual(min_charge_for(1000, 10, match_per_unit=99), 11_000)
        self.assertEqual(min_charge_for(1000, 10, match_per_unit=101), 11_010)

    def test_a_gateway_reads_it_from_its_node(self) -> None:
        c = ChainClient.__new__(ChainClient)
        for said, tip in (({}, 0), ({"matching_tip_atoms_per_unit": 7}, 7)):
            with mock.patch.object(ChainClient, "_get", lambda self, path, s=said: s):
                self.assertEqual(c.matching_tip(), tip)
                with mock.patch("gateway.chain_client.MATCH_DRAWN_PAY", False):
                    self.assertEqual(c.matching_tip(), 0)


class NodeTests(CheckedEnv):
    def tip(self) -> int:
        return chain_node.pending_work()["matching_tip_atoms_per_unit"]

    def test_the_node_states_the_difference(self) -> None:
        self.assertEqual(self.tip(), 0)
        h = chain_node._blocks[-1]["height"] + 1
        mints = chain_node.paid_reward_atoms(h) * 95 // (100 * chain_node.price_work(h))
        with mock.patch.object(drawn.DrawnBook, "token_atoms", lambda self: 3 * mints + 30):
            self.assertEqual(self.tip(), 2 * mints + 30)
            with mock.patch.object(chain_node, "listed_models", lambda height: {"tiny": ("text", 3)}):
                self.assertEqual(self.tip(), 10)  # a token of a heavier model is more units
        with mock.patch.object(drawn.DrawnBook, "token_atoms", lambda self: mints):
            self.assertEqual(self.tip(), 0)

    def test_explorers_can_follow_a_round(self) -> None:
        seal_to(15)
        self.hand_in("rich", 3)
        self.hand_in("cheat", 3, model="smaller")
        self.hand_in("poor", 0)
        b = chain_node._batch_pool[self.rich]
        txid = drawn.tx_id("drawn_batch", b)
        got = chain_node.get_tx(txid)
        self.assertEqual((got["status"], got["kind"], got["entry"]), ("pending", "drawn_batch", b))
        seal()
        self.assertEqual(chain_node.get_tx(txid)["status"], "confirmed")
        row = chain_node.drawn_rounds()["rounds"][0]
        self.assertEqual((row["round"], row["status"], row["batches"], row["with_deposit"], row["jobs"], row["picks"],
                          row["model_id"]), (0, "open", 3, 2, 15, 0, "tiny"))
        seal_to(5 + drawn.PICK_AT)
        self.assertEqual([chain_node.drawn_rounds()["rounds"][0][k] for k in ("status", "picks")], ["checking", 7])
        for r in self.reveals(0):
            self.send("drawn_reveal", r)
        pid, (kind, body) = next(iter(chain_node._proof_pool.items()))
        self.assertEqual((chain_node.get_tx(pid)["kind"], chain_node.get_tx(pid)["entry"]), (kind, body))
        seal_to(5 + drawn.SHEETS[0] - 1)
        o = self.check(0, self.boss)
        self.send("drawn_sheet", self.sheet("boss", o))
        seal_to(5 + drawn.OPENINGS[0] - 1)
        self.send("drawn_open", o)
        block = seal_to(5 + drawn.SETTLE_AT)
        entry = block["tx"][-1]["drawn_pay"]
        made = sum(x for _, x in entry["pay"])
        said = chain_node.drawn_rounds()
        row = next(r for r in said["rounds"] if r["round"] == 0)
        self.assertEqual({k: row[k] for k in ("status", "batches", "jobs", "picks", "paid", "failed", "silent",
                                              "undecided", "minted_atoms", "burned_atoms", "settle_height")},
                         {"status": "settled", "batches": 3, "jobs": 15, "picks": 7, "paid": 4, "failed": 3,
                          "silent": 0, "undecided": 0, "minted_atoms": made, "burned_atoms": 3 * self.unit,
                          "settle_height": block["height"]})
        self.assertEqual((said["minted_atoms"], said["burned_atoms"]), (made, 3 * self.unit))
        self.assertEqual(chain_node.supply()["chain_jobs"],
                         {"minted_atoms": made, "burned_deposit_atoms": 3 * self.unit})
        self.assertEqual(chain_node._block_summary(block)["drawn_round"],
                         {"round": 0, "paid": 4, "burned_atoms": 3 * self.unit, "minted_atoms": made})
        self.assertEqual(len(chain_node.drawn_rounds(limit=1)["rounds"]), 1)
        self.replays()

    def test_a_block_without_a_settled_round_says_so(self) -> None:
        self.assertIsNone(chain_node._block_summary(seal())["drawn_round"])


class GatewayTests(_SelfPay):
    """Only the tests below; the class gives a gateway on a chain in this process."""

    def test_a_quote_carries_the_matching_tip(self) -> None:
        usual = self.prepare().json()
        self.assertEqual(usual["price"]["matching_tip_per_unit"], 0)
        q = usual["price"]
        tip = 5 * q["burn_floor_per_unit"]
        list_price = self.price()
        with mock.patch.object(ChainClient, "matching_tip", lambda self: tip):
            got = self.prepare().json()
            limit = usual["price"]["total_atoms"]
            self.assertEqual(self.prepare(max_price_atoms=limit).status_code, 402)  # refused, not overcharged
            self.assertEqual(self.price() - list_price, 1000 * tip - 100 * q["burn_floor_per_unit"])
        self.assertEqual(got["price"]["matching_tip_per_unit"], tip)
        burned, paid = got["payment"]["fee_atoms"], got["payment"]["atoms"]
        self.assertEqual(burned, usual["payment"]["fee_atoms"])  # the burn stays; only the tip grows
        self.assertEqual(paid, q["work_units_max"] * tip)
        r = self.run_job(got["job_id"], self.signed(got))
        self.assertEqual(r.status_code, 200, r.text)

    def price(self) -> int:
        rows = {m["id"]: m["pouw"] for m in self.client.get("/v1/models").json()["data"]}
        return rows["pouw-mock"]["min_price_atoms_per_1k_tokens"]


for _name in [n for n in dir(_SelfPay) if n.startswith("test_")]:
    setattr(GatewayTests, _name, None)  # they run in test_selfpay
del _SelfPay


class OffTests(unittest.TestCase):
    def test_off_the_node_states_no_tip(self) -> None:
        self.assertEqual(chain_node.pending_work()["matching_tip_atoms_per_unit"], 0)
        self.assertEqual(chain_node.drawn_rounds()["rounds"], [])


if __name__ == "__main__":
    unittest.main()
