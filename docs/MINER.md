# External miner guide (real GGUF)

> **Joining the public testnet?** Use [JOIN.md](JOIN.md): one Docker command, no port forwarding. This page covers running the miner by hand and its settings.

You mine Haruhi. Block work is LLM inference on your CPU.

## 1. Install

```powershell
$env:PYTHONPATH = "."
pip install -r requirements.txt
pip install huggingface_hub
# Prebuilt CPU wheel. On Windows it needs a CPU with AVX-512; without one, build it
# instead: see "Without Docker on Windows" in JOIN.md
pip install llama-cpp-python --extra-index-url https://abetlen.github.io/llama-cpp-python/whl/cpu
# Linux/macOS (or if the wheel index works): pip install -r requirements-gguf.txt
```

## 2. Download a GGUF (small demo model)

Default: TinyLlama 1.1B Chat Q4 (~670MB). Needs ~2–4GB RAM while running.

```powershell
python scripts/download_gguf.py --dir models
```

Larger models (8B–13B Q4) need **16–32GB RAM**. Point `--repo` / `--file` at any Hugging Face GGUF.

## 3. Run the miner

```powershell
$env:MODEL_PATH = (Resolve-Path models\tinyllama-1.1b-chat-v1.0.Q4_K_M.gguf)
$env:REQUIRE_GGUF = "1"          # fail if GGUF cannot load (no silent mock)
$env:MINER_ID = "miner-alice"
$env:MODEL_ID = "tinyllama-1.1b-q4"
$env:N_THREADS = "8"
$env:MINER_ADDRESS = (python -m wallet address --label miner)   # optional payout address
python -m miner.service
```

One-shot prompt (no HTTP):

```powershell
python -m miner.worker "Explain useful proof of work in one sentence."
```

Health: `GET http://127.0.0.1:8200/health` → `"backend": "llama"`, `"gguf_loaded": true`.

## 4. Docker

```powershell
docker build -f deploy/Dockerfile.miner -t pouw-miner .
docker run --rm -p 8200:8200 `
  -e MINER_ID=miner-alice `
  -e REQUIRE_GGUF=1 `
  -e MODEL_PATH=/models/tinyllama-1.1b-chat-v1.0.Q4_K_M.gguf `
  -e N_THREADS=4 `
  -v ${PWD}/models:/models `
  pouw-miner
```

## Env reference

| Env | Meaning |
|-----|---------|
| `MODEL_PATH` | Path to `.gguf` (enables llama.cpp) |
| `REQUIRE_GGUF` | `1` = error if model missing/unloadable |
| `MODEL_ID` | Advertised model id. Use the catalog id (e.g. `pouw-cpu-8b`) when your file is the one the catalog pins, so plain requests for that id reach you. Any other GGUF is fine too: give it any label, and payers reach it by hash, `sha256:<file hash>` (the miner hashes the file and declares it). A real GGUF miner refuses jobs for any other id. A mock miner only ever advertises `pouw-mock` |
| `MINER_ID` | Miner identity label |
| `MINER_ADDRESS` | `haruhi1…` payout address for coinbase |
| `N_CTX` | Context window **per job** (default 2048) |
| `N_PARALLEL` | Jobs generated at the same time (default 4). Each needs its own `N_CTX` of KV cache (8B at 2048: ~0.25 GB per slot). `1` = one at a time |
| `MAX_QUEUE` | Jobs allowed to wait on top of the running ones (default 4). Beyond that the miner answers 503 busy |
| `N_THREADS` | CPU threads for generating. Generation is limited by memory speed, so one per physical core is usually best; more can be slower |
| `N_THREADS_BATCH` | CPU threads for reading the prompt (default: `N_THREADS`). This part is limited by compute, so more threads help |
| `N_GPU_LAYERS` | Layers offloaded to a GPU (`0` = CPU only, the default). See "GPU offload" below |
| `VRAM_GB` | GPU memory you offload into. Advertised in your offer as `vram_gb` when `N_GPU_LAYERS` is above 0 |
| `GATEWAY_URL` / `CHAIN_URL` | Network endpoints |
| `EXPLORER_URL` | Block explorer the dashboard links your payout address to (default `https://haruhi.io/explorer`; `off` hides the link) |

Without `MODEL_PATH`, the miner uses **mock** inference (protocol tests only). That is not real mining.

## Hardware

| Model class | RAM ballpark |
|-------------|--------------|
| 1B Q4 (TinyLlama) | 2–4 GB |
| 8B Q4 | 8–16 GB |
| 13B Q4 | 16–32 GB |

## GPU offload (optional)

The network doesn't care what hardware runs a job: miners are paid per verified job, the same for CPU, GPU, or both. The reference setup is CPU and RAM, and the published Docker image is a CPU-only build.

To use an NVIDIA GPU, run the miner outside Docker with llama-cpp-python built for CUDA:

```bash
CMAKE_ARGS="-DGGML_CUDA=on" pip install --force-reinstall --no-cache-dir llama-cpp-python
N_GPU_LAYERS=99 VRAM_GB=12 MODEL_ID=pouw-cpu-8b python -m miner.launch --gateway https://gateway.haruhi.io
```

- `N_GPU_LAYERS=99` puts every layer on the GPU when the model fits in VRAM. If it doesn't, use a smaller number and the rest stays in RAM.
- RAM and VRAM count together toward a model's `min_ram_gb`.
- GPUs and CPUs don't produce bit-identical numbers. Today validators judge the answer, not the exact bytes, so honest GPU output is paid the same. When model spot checks are switched on ([spot-checks.md](spot-checks.md)), miners' logits are compared within a tolerance. Measured on one older NVIDIA card (2026-12-28), honest GPU output stayed inside it, for TinyLlama and for Qwen3-8B partly on the card. A modern card is still to be measured before the switch.

## Sharing a piece of a larger model

The person sets a limit. The app assigns the chapters. A share must be **more than 4 GB**, and 8 GB stays with the computer.

A computer with 4 GB or less is not offered a share and earns no coins for sharing. `GET /share` on the miner returns `earns_coins: false`.

## Rewards

Valid attested GGUF output earns a share of the block reward (decay, then a **0.5 coin tail**). Garbage or a failed quorum earns nothing.