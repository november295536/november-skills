# Model research for Copilot CLI (2026-10-01)

Effort column: `xhigh` — reconciled 2026-10-01, because `max` returned an empty answer for claude-opus-5.5 (design fact 11).
Source: web research run on 2026-10-01 (vals.ai, macroscope, arena.ai, vellum, vendor pages, GitHub docs).
Quality only; price ignored. Re-check when Copilot's model list changes (`copilot-delegate models`).

| Task | Best overall | Best non-Anthropic | Effort | Evidence |
|---|---|---|---|---|
| Code review / bug finding | gpt-6-astra | gpt-6-astra (then gpt-5.6-sol) | xhigh | MacroscopeBench 2026-09-22: Astra 78.0 (91.7% precision), 5.6 Sol 77.8, Opus 5 69.9; Opus 5.5 / Sonnet 5.5 / 6.1 Sol not tested |
| Agentic multi-file implementation | claude-opus-5.5 (sonnet-5.5 close) | gpt-6-astra ≈ gpt-6.1-sol | xhigh | Terminal-Bench 4.0 (Vals): Opus 5.5 65.15, Sonnet 5.5 64.14, Astra 59.60, 6.1 Sol 55.05; DeepSWE: 6.1 Sol 75.2 vs Astra 74.8 |
| Debugging / root cause | gpt-6.1-sol (proxy only) | gpt-6.1-sol | xhigh | Vals SRE Bench #2 (50.76) vs Opus 5.5 #4 (33.59); no direct RCA benchmark |
| Architecture / design / spec critique | claude-opus-5.5 | gpt-6-astra | xhigh | HLE 67.7 vs 57.2; GDPval-AA 1846 vs 1542 (proxies) |
| Large-context reading | gpt-6-astra | gpt-6-astra | xhigh | MRCR v2 8-needle 512K–1M: 96.3%; no Claude 5.x figure found |
| Web research / fact-checking | gpt-6-astra (browsing) / claude-opus-5.5 (tool reasoning) | gpt-6-astra | xhigh | BrowseComp Astra 91.5; HLE w/ tools Opus 5.5 67.7 |
| Math / algorithmic | gpt-6-astra | gpt-6-astra | xhigh | IOI 100%; FrontierMath T4 97.6; formal proofs: Claude 100% ProofBench |
| Frontend / UI | claude-sonnet-5.5 | gpt-6.1-sol | high | Vibe Code Bench: Sonnet 5.5 92.39, Opus 5.5 90.29, 6.1 Sol 88.93 |
| Prose / editing / translation | claude-opus-5.5 | gemini-3.8-flash | high | Arena Text: opus-5.5 1504, gemini-3.8-flash 1494; zh-TW evidence weak (n=12, versions unknown) |
| Terminal / shell / DevOps | claude-opus-5.5 | gpt-6-astra (gpt-6.1-sol for ops/SRE) | xhigh | Terminal-Bench 4.0 as above; Grok 4.7 28.8, Gemini 3.8 Flash 19.2 |

Different-vendor second opinion for a Claude caller: gpt-6-astra (review, math, long context), gpt-6.1-sol
(agentic, debugging), gemini-3.8-flash (prose), grok-4.7 (third vendor view).

Context windows: Opus 5.5 / Sonnet 5.5 1M (128K out); gpt-6-astra 1M; gpt-6.1-sol 1.05M (128K out);
gemini-3.8-flash 1,048,576 in / 66K out; grok-4.7 500K; mai-code-1.1-flash 256K.
Suffixes: GPT tiers Astra > Sol (flagship) > Terra (everyday) > Luna (fast); Gemini Flash = workhorse tier.

Unverified: no code-review score for Opus 5.5 / Sonnet 5.5 / 6.1 Sol / Grok 4.7; no long-context score for
Claude 5.x or Gemini 3.8 Flash; SRE Bench definition; how Copilot's `--reasoning-effort` maps per vendor and
whether `none` is rejected or clamped for Astra / 6.1 Sol; Copilot's per-model context caps.

Key sources: docs.github.com/en/copilot/reference/ai-models/model-comparison · vals.ai benchmarks (vals_index,
terminal-bench-4, vibe-code, ioi, proof_bench) · macroscope.com/content/ai-code-review-benchmark-best-models ·
arena.ai/leaderboard/text · anthropic.com/claude-opus-5-5 · vellum.ai GPT-6.1 Sol / GPT-6 Astra posts ·
github.blog/changelog/2026-09-29-gpt-6-1-sol-in-github-copilot
