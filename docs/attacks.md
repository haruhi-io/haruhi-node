# Attack cases (Phase 0 exit criteria)

| Case | Expected |
|------|----------|
| Honest mock/llama output | Quorum accept; reward settled |
| Garbage short output (`aaaa`) | Quorum reject; no mint |
| Tampered `output_hash` | Validator reject |
| Job replay on second block | Consensus reject |
| Wrong coinbase subsidy | Consensus reject |
| Missing attestation after activation | Consensus reject |

Covered by `tests/test_pouw_spike.py` and `tests/test_consensus.py`.