# Uzhi-Decide (`Uzhi-AI/Uzhi-Decide-4B` / `Uzhi-AI/Uzhi-Decide-9B`)

This is an adapter submission for independent evaluation on JevBench, not a
scored leaderboard entry. No benchmark datasets or published results are
modified by this PR.

## Identity and reproducible deployment

- Model checkpoint (4B edge):
  [Uzhi-AI/Uzhi-Decide-4B](https://huggingface.co/Uzhi-AI/Uzhi-Decide-4B/tree/b30802881056092e9643596c8b4d9dfddc85c990),
  revision `b30802881056092e9643596c8b4d9dfddc85c990` (`8.8 GB` BF16, 2 safetensors shards).
  - `model.safetensors-00001-of-00002.safetensors`: SHA-256
    `4f5690759050a123e42d31cc854b0874e7bf38de5a0cb0e1a14c044e8cd00d86`
  - `model.safetensors-00002-of-00002.safetensors`: SHA-256
    `ef73099163882e5f9359ef189248b9bd9a8d2250f0ed0beb86c9ae6ca5659dce`
- Base backbone: [Qwen/Qwen3.5-4B](https://huggingface.co/Qwen/Qwen3.5-4B) (`Qwen3_5ForConditionalGeneration`).
- Companion 9B checkpoint (same adapter & prompt contract):
  [Uzhi-AI/Uzhi-Decide-9B](https://huggingface.co/Uzhi-AI/Uzhi-Decide-9B) (base `Qwen/Qwen3.5-9B`).
- License: **Apache-2.0** for model weights (`Uzhi-AI/Uzhi-Decide-4B` / `Uzhi-Decide-9B`);
  the adapter in this repository follows this repository's MIT license.
- Serving runtime: unmodified stock `vllm/vllm-openai:v0.17.1` (or newer vLLM with
  Qwen3.5 support) running strictly on the evaluator's own GPU so held-out inputs
  never leave the evaluator's environment. Zero custom vLLM plugins or intermediary
  servers are required.

```sh
docker run --rm --gpus device=0 --ipc=host --network=host \
  vllm/vllm-openai:v0.17.1 \
  --model Uzhi-AI/Uzhi-Decide-4B \
  --revision b30802881056092e9643596c8b4d9dfddc85c990 \
  --served-model-name Uzhi-AI/Uzhi-Decide-4B \
  --host 127.0.0.1 --port 8000 \
  --dtype bfloat16 \
  --language-model-only \
  --enable-prefix-caching \
  --max-logprobs 256 \
  --max-model-len 8192 \
  --trust-remote-code
```

*(Optional FP8 serving on compatible GPUs: add `--quantization fp8`. On smaller VRAM
budgets, `--gpu-memory-utilization 0.25 --max-num-seqs 64` fits in ~16 GB VRAM.)*

## Frozen mapping and scoring

Each task becomes one `POST /v1/completions` request (`max_tokens=1`,
`temperature=0.0`, `logprobs=min(256, max(128, K+8))`):

- **Input fields used**: only `state`, `question["type"]`, `question["instructions"]`,
  `question["criteria"]`, and `labels`. Task IDs, family labels, splits, groups,
  expected answers, and provenance are never included in the prompt.
- **Typed prompt format**:
  - `noul` preserves canonical `labels` (`["no", "yes"]`) with both `false`/`true`
    criteria mapped to `No — <false>` and `Yes — <true>`.
  - `choice` preserves exact `labels` order with each option's full description.
  - `score` uses the ordinal scoring system prompt and maps each ordered level to
    `Score <i>: <level text>`.
  - Includes Uzhi-Decide's 8 trained Qwen3.5 prefill-native latent thought registers
    inside `<think>...</think>` followed by a single-token option anchor readout
    (`A..Z, AA..JU`, 2–256 options).
- **Native probability distribution (`probs_source="native"`)**: conditional softmax
  over the declared option-anchor logits at `temperature=1.0` by default (zero
  post-hoc temperature fitting). No prose is generated, and no retries, candidate
  truncation, or distribution repair are performed.
- **Limits**: supports 2–256 options; tasks exceeding 256 options or the configured
  `--max-model-len` fail closed (`ok=False`) without truncation. (Across the
  231-item public split, max prompt length is 4,000 tokens, fitting comfortably
  within `--max-model-len 8192` or `16384`.)

From the benchmark checkout, with stock vLLM running locally:

```sh
python -m jevbench.cli run \
  --adapter uzhi_decide \
  --endpoint http://127.0.0.1:8000 \
  --key-env '' \
  --model Uzhi-AI/Uzhi-Decide-4B \
  --tasks datasets/public/easy.jsonl,datasets/public/original.jsonl,datasets/public/hard.jsonl \
  --cost-basis self_hosted_gpu --reserve-usd 0 --cap-usd 0 \
  --results ../private/uzhi-decide-4b/results.jsonl \
  --raw-dir ../private/uzhi-decide-4b/raw \
  --ledger ../private/uzhi-decide-4b/ledger.jsonl \
  --manifest ../private/uzhi-decide-4b/manifest.json
```

No provider tariff exists for self-hosted open weights: `price_input_per_m` and
`price_output_per_m` default to `None` so per-decision cost stays `null` (never `$0`).

## Contamination and verification disclosure

- **Public-split training / calibration**: `public_split_trained = false`,
  `public_split_calibrated = false`. All training and validation corpora were
  decontaminated with automated 8-gram filtering against JevBench Public-231
  (`0` overlaps), and the default adapter runs at raw `temperature=1.0`.
- **Verification scope**: offline unit tests (`tests/test_uzhi_decide_adapter.py`)
  and `jevbench.adapters.conformance.check_adapter()` pass with 0 violations and
  0 warnings. A full 231-item local smoke run via `jevbench.cli` against stock
  `vllm/vllm-openai:v0.17.1` (BF16, `Uzhi-AI/Uzhi-Decide-4B`) completed with
  231/231 valid, 100% strict-valid distributions and 0 errors; official open +
  sealed scoring is left to the benchmark maintainers.
