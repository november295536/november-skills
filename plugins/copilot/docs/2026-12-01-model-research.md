# Model research for Copilot CLI (2026-12-01)

Supersedes `2026-10-01-model-research.md` (which still names gpt-6-astra / gpt-6.1-sol / gemini-3.8-flash).
Source: web research on 2026-12-01 against `copilot-delegate models --refresh` the same day. Quality first; price
ignored. Re-check when the model list changes.

## Entitled models (2026-12-01)

Claude: opus-5.5 (15x), sonnet-5.5, sonnet-5, haiku-5.5, haiku-4.5 · GPT: 6.2-astra, 6.2-sol, 6.1-sol, 6.1-terra,
6-astra, 6-sol, 6-luna, 5.6-sol, 5.6-luna, 5.3-codex · Gemini: 4-carbon, 4-neon, 4-argon, 4-hydrogen, 3.8-flash (14x)
· Grok: 4.7, 4.6 · MAI: code-2, code-2-flash, code-1.1-flash. `claude-fable-5-2` was announced for Copilot on
2026-11-09 but is not entitled on this account.

New since 2026-10-01: gpt-6.2-astra/sol (GA 2026-11-17), gemini-4-carbon, gemini-4-hydrogen (2026-11-13),
gemini-4-neon (GA 2026-11-18), gemini-4-argon, mai-code-2 / mai-code-2-flash (2026-11-17).

## Findings

| Topic | Finding | Evidence |
|---|---|---|
| Gemini pick | gemini-4-neon replaces gemini-4-carbon as the default Gemini pick (except prose) | AA Coding Agent Index: Neon 59 vs Carbon 55 vs Hydrogen 52; task time Neon xhigh ~21 min vs Carbon high ~36 min (AA); Google claims 3x faster and fewer unrequested edits (vendor claim) |
| Gemini effort | Google API: Neon up to xhigh. **In Copilot Neon tops out at `high`**: `xhigh` refused ("Reasoning effort \"xhigh\" is not supported"), `high` works (local test 2026-12-01). Carbon: up to high | DataCamp, ComputingForgeeks; local smoke test |
| Argon / Hydrogen | Not recommended: weaker on coding | Terminal-Bench 4.0: Carbon 63.1, Argon 57.6, Hydrogen 54.0 (one source; others differ) |
| Implementation | Opus 5.5 stays best overall; GPT-6.2 stays best non-Anthropic | Bito coding: Opus 5.5 85.0, Astra 77.5, Sol 76.5; AA Coding Agent Index: Opus 58, 6.2 Sol 50 |
| Code review | gpt-6.2-astra kept, but no 6.2 code-review score exists; pick rests on gpt-6-astra MacroscopeBench (2026-09) | Kodus (balanced mode): 6.1 Sol precision 62.7 vs Opus 5.5 52.6 (Opus recall 42.2) |
| MAI Code 2 | Not recommended: no independent evaluation found; Copilot categorises it `low` | GitHub changelog only |
| Prose | gemini-4-carbon kept as non-Anthropic prose pick; no Neon writing evaluation found | — |

## Unverified

The AA speed figure used Neon xhigh, unavailable in Copilot; Neon review wall-clock in our own runs (update the waits in `skills/delegate/models.example.md` once measured); any
GPT-6.2 code-review benchmark; Gemini 4 prose / zh-TW quality.

## Sources

github.blog/changelog: 2026-11-18-gemini-4-neon-in-github-copilot · 2026-11-17-mai-code-2-and-mai-code-2-flash-in-github-copilot
· 2026-11-17-openais-gpt-6-2-astra-and-gpt-6-2-sol-now-available · 2026-11-16-github-copilot-weekly-releases-november-9 ·
bito.ai/blog/gemini-4-neon-vs-carbon-hydrogen · bito.ai/blog/gpt-6-2-sol-astra-vs-claude-opus-fable-gpt-6-1-sol ·
valyu.ai/blogs/gemini-4-neon-vs-carbon-vs-hydrogen-vs-argon · respan.ai/articles/gemini-4-hydrogen-vs-argon-vs-carbon ·
datacamp.com/blog/gemini-4-neon · datacamp.com/blog/gpt-6-2-sol-vs-claude-opus-5-5 · computingforgeeks.com/?p=191964 ·
interestingengineering.com/ai-robotics/google-gemini-4-neon-faster-coding-research · kodus.io/en/best-llms-for-code-review
