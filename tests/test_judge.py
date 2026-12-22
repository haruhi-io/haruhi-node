"""Validators that catch filler, not correct answers."""

from __future__ import annotations

import unittest

from miner.worker import MinerWorker
from proto.schemas import InferenceJob, JobResult, prompt_from_messages
from validator.judge import JudgeValidator

# (prompt, answer). The gateway sends prompts as "user: ..." lines.
CORRECT = [
    ("What is the capital of France? Answer in one word.", "Paris."),
    ("Name a color.", "Red."),
    ("What is 17 times 23? Show the steps briefly.", "17 × 23 = 17 × 20 + 17 × 3 = 340 + 51 = 391"),
    ("Write a haiku about a paper boat.", "Folded dreams set sail\nacross the puddle's bright sky\nrain carries them home"),
    ("Translate 'good morning' into Spanish, French and Japanese.",
     "Spanish: Buenos días\nFrench: Bonjour\nJapanese: おはようございます"),
    ("用中文回答：天空为什么是蓝色的？", "因为大气中的分子对蓝光的散射比红光更强。"),
    ("Suggest a name for a friendly houseplant.", "Sprout"),
    ("Give three creative names for a cafe inspired by a night train.",
     "1. The Sleeper Car\n2. Midnight Express Espresso\n3. Last Stop Brews"),
    ("Write a one-line slogan featuring a tiny robot.", "Small bolts, big heart!"),
    # Live testnet case: a short creative answer that shares no word with the prompt.
    ("Write a two-sentence story about a migrating bird.",
     "Each autumn the old swallow followed the coastline south, trusting stars she had never named. "
     "When spring returned, she found her mud nest under the same barn eaves, as if the year had only "
     "been a long breath held between two summers, and the farmer's daughter waved hello from the "
     "orchard gate while apple blossoms drifted across the warm wooden beams like slow pink snow."),
    ("Is water wet? Yes or no.", "Yes"),
    ("Write a Python function that returns the n-th Fibonacci number iteratively.",
     "def fib(n):\n    a, b = 0, 1\n    for _ in range(n):\n        a, b = b, a + b\n    return a"),
    ("Why is the sky blue? Answer in two sentences.",
     "Sunlight scatters off air molecules, and shorter blue wavelengths scatter much more than red ones. "
     "So blue light reaches our eyes from every direction of the sky."),
    ("Explain proof of useful work for AI mining in a paragraph.",
     "Proof of useful work replaces pointless hashing with real computation that someone wants. Miners "
     "run AI inference jobs such as answering prompts, validators check the answers, and blocks record "
     "the verified work. Rewards are split by the work each miner did, so the energy spent produces "
     "answers people asked for instead of discarded hashes. The hard part is verification: checking an "
     "answer must be much cheaper than producing it, or the scheme collapses."),
]

# Answers that reuse the prompt's own words without echoing it (2026-12-13: a
# faithful email summary was rejected as an echo on the live testnet).
EMAIL_PROMPT = (
    "Summarize this email in 3 bullet points, then say what I need to do.\n\n"
    "Hi team,\nQuick update on the Hamilton account. Their procurement lead, Dana, confirmed they want "
    "to move ahead with the 12-month plan, but legal on their side needs our updated data-processing "
    "addendum before they can sign. Our legal team says the new version won't be ready until next "
    "Wednesday. Meanwhile, Dana asked whether we can start onboarding on a trial basis from Monday so "
    "their staff aren't idle; I said I'd check. Also, the invoice for the pilot (INV-2231, $4,800) is "
    "still unpaid and 21 days overdue. Can whoever owns billing chase it before Friday? Finally, the "
    "kickoff call is pencilled in for Thursday 10am their time (Eastern); please confirm if that works."
    "\nThanks, Priya")
EMAIL_BODY = EMAIL_PROMPT.split("\n\n", 1)[1]
EMAIL_SUMMARY = (
    "- The Hamilton account wants to move ahead with the 12-month plan, but their legal team needs our "
    "updated data-processing addendum before they can sign; our legal team says it won't be ready until "
    "next Wednesday.\n- Dana asked whether we can start onboarding on a trial basis from Monday so their "
    "staff aren't idle.\n- The invoice for the pilot (INV-2231, $4,800) is still unpaid and 21 days "
    "overdue, and the kickoff call is pencilled in for Thursday 10am Eastern.\n\nWhat you need to do: "
    "check if we can start trial onboarding from Monday, chase the overdue invoice before Friday, and "
    "confirm the Thursday 10am kickoff call.")
CLAUSE_PROMPT = (
    "What exactly does this clause say about notice? Clause 9: Either party may terminate this agreement "
    "by giving thirty days written notice to the other party, provided that all outstanding invoices are "
    "settled first. Termination does not affect accrued rights.")
CLAUSE_QUOTE = (
    "It says either party may terminate this agreement by giving thirty days written notice to the other "
    "party, provided that all outstanding invoices are settled first.")
CORRECT += [(EMAIL_PROMPT, EMAIL_SUMMARY), (CLAUSE_PROMPT, CLAUSE_QUOTE)]

ECHO_PROMPT = "Explain how a lighthouse keeper spends a stormy night in three short sentences."
FILLER = [
    ("Explain decentralization.", "", "empty answer"),
    ("Explain decentralization.", "   \n  ", "empty answer"),
    ("Explain decentralization.", "aaaa", "character garbage"),
    ("Explain decentralization.", "!!!!!!!!", "empty answer"),
    (ECHO_PROMPT, ECHO_PROMPT, "echoes the prompt"),
    (ECHO_PROMPT, "Explain how a lighthouse keeper spends a stormy night", "echoes the prompt"),
    (EMAIL_PROMPT, EMAIL_BODY, "echoes the prompt"),
    (EMAIL_PROMPT, "Summary: " + EMAIL_BODY, "echoes the prompt"),
    ("Describe a thunderstorm.", " ".join(["the storm is loud and"] * 20), "repetitive"),
    ("Summarize the water cycle in two sentences.",
     "Bananas grow in tropical places, and farmers ship them worldwide by boat. Many varieties exist, "
     "though one dominates grocery shelves today. Plantations face a fungus that spreads through soil, "
     "so growers rotate land and test new strains. Prices rise when storms hit Central America, and "
     "importers hedge with contracts months ahead. Ripening rooms use ethylene gas to time the yellow "
     "color for stores, keeping fruit fresh across long supply chains every single week. Exporters "
     "in Ecuador and the Philippines compete on shipping time, since a banana cut green must reach "
     "Europe within about a fortnight. Farmers bag each bunch in blue plastic to keep insects away and "
     "warm the fruit evenly. Workers carry bunches on cables to packing sheds, where they wash, cut and "
     "sort them into hands before boxing. Inspectors reject fruit with scars, and the rejects become "
     "puree for baby food and ice cream. Wages, fuel and freight decide whether a farm survives a bad "
     "year, and small growers often sell through cooperatives that negotiate with the big buyers.",
     "off-topic"),
]


def run(validator: JudgeValidator, prompt: str, answer: str, job_id: str = "j"):
    job = InferenceJob(job_id=job_id, model_id="m",
                       prompt=prompt_from_messages([{"role": "user", "content": prompt}]))
    res = JobResult.from_output(job_id=job_id, miner_id="x", model_id="m", output_text=answer,
                                tokens_generated=max(1, len(answer.split())), latency_ms=1.0)
    return validator.evaluate(job, res)


class CorrectAnswersPassTests(unittest.TestCase):
    def test_every_correct_answer_passes(self) -> None:
        v = JudgeValidator()
        for prompt, answer in CORRECT:
            with self.subTest(prompt=prompt):
                vote = run(v, prompt, answer)
                self.assertTrue(vote.accept, f"{answer!r}: {vote.reason}")

    def test_mock_miner_output_passes(self) -> None:
        job = InferenceJob(model_id="pouw-mock", prompt="user: Explain proof of useful work.")
        result = MinerWorker(miner_id="m", model_id="pouw-mock", model_path="", require_gguf=False).run_job(job)
        self.assertTrue(JudgeValidator().evaluate(job, result).accept)

    def test_same_prompt_same_answer_is_fine(self) -> None:
        v = JudgeValidator()
        long = CORRECT[-1]
        self.assertTrue(run(v, *long, job_id="a").accept)
        self.assertTrue(run(v, *long, job_id="b").accept)  # the job generator repeats prompts


class FillerFailsTests(unittest.TestCase):
    def test_every_filler_fails(self) -> None:
        v = JudgeValidator()
        for prompt, answer, why in FILLER:
            with self.subTest(answer=answer[:30]):
                vote = run(v, prompt, answer)
                self.assertFalse(vote.accept, f"{answer[:40]!r} passed: {vote.reason}")
                self.assertIn(why, vote.reason)

    def test_canned_answer_for_a_different_prompt_fails(self) -> None:
        v = JudgeValidator()
        canned = CORRECT[-1][1]
        self.assertTrue(run(v, CORRECT[-1][0], canned, job_id="a").accept)
        vote = run(v, "Describe a quiet bakery at dawn in a paragraph.", canned, job_id="b")
        self.assertFalse(vote.accept)
        self.assertIn("different prompt", vote.reason)

    def test_hash_and_job_mismatch_fail(self) -> None:
        job = InferenceJob(job_id="j", model_id="m", prompt="user: Hello.")
        res = JobResult.from_output(job_id="j", miner_id="x", model_id="m", output_text="Hi there!",
                                    tokens_generated=2, latency_ms=1.0)
        res.output_hash = "0" * 64
        self.assertIn("output_hash", JudgeValidator().evaluate(job, res).reason)
        res2 = JobResult.from_output(job_id="other", miner_id="x", model_id="m", output_text="Hi there!",
                                     tokens_generated=2, latency_ms=1.0)
        self.assertIn("job_id", JudgeValidator().evaluate(job, res2).reason)


if __name__ == "__main__":
    unittest.main()
