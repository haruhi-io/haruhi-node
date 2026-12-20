# Architecture

```
User wallet (signs each job's payment)
   │  HTTP: /v1/jobs, then /v1/jobs/{id}/run (answers in OpenAI chat format)
   ▼
Gateway (router; holds no coins)
   │                    │
   ▼                    ▼
Miner (llama.cpp/mock)  Validators (judge × N)
   │                    │
   └──────── Attestation ─┘
               │
               ▼
        Chain node (PoUW coinbase)
               │ ZMQ / RPC
               ▼
        Ingest → OpenSearch → Explorer
```

## Repositories layout

See root `README.md`. Python packages under `PYTHONPATH=.` implement Phases 0–3. C++ under `chain/src` and `chain/include` is this project's own rule library, for speed later.