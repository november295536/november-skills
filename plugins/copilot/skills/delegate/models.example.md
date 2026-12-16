# Model picks

As of 2026-12. The plugin ships these picks as the template `models.example.md`, which plugin updates replace. A copy
at `~/.config/copilot-delegate/models.md` is the user's own: it wins over the template, plugin updates never touch it,
and it is edited in place.
`copilot-delegate models` shows what the account can use right now.

## Quality-first picks per task

| Task | Best overall | Best non-Anthropic |
|---|---|---|
| Code review / bug finding | `gpt-6.2-astra` | `gpt-6.2-astra` (then `gpt-6.2-sol`) |
| Multi-file implementation | `claude-opus-5.5` | `gpt-6.2-astra` ≈ `gpt-6.2-sol` |
| Debugging / root cause | `gpt-6.2-sol` | `gpt-6.2-sol` |
| Architecture / spec critique | `claude-opus-5.5` | `gpt-6.2-astra` ≈ `gemini-4-neon` |
| Long-context reading | `gpt-6.2-astra` | `gpt-6.2-astra` (`gemini-4-neon` as second view) |
| Web research / fact-checking | `gpt-6.2-astra` | `gpt-6.2-astra` |
| Math / algorithms | `gpt-6.2-astra` | `gpt-6.2-astra` |
| Frontend / UI | `claude-sonnet-5.5` | `gemini-4-neon` |
| Prose / translation | `claude-opus-5.5` | `gemini-4-carbon` |
| Terminal / DevOps | `claude-opus-5.5` | `gpt-6.2-astra` |

Gemini is not an implementation pick: it is slow and can time out. Not recommended: `gemini-4-argon` and
`gemini-4-hydrogen` (weaker than Carbon/Neon on coding), `mai-code-2` / `mai-code-2-flash` (no independent
evaluation yet). GPT-6.2 code-review picks rest on the previous generation's MacroscopeBench result.

## Reviewers, one per family

- GPT: `gpt-6.2-astra` (alt `gpt-6.2-sol`)
- Claude: `claude-opus-5.5` — never a Sonnet or Haiku model for a formal review
- Gemini: `gemini-4-neon` (`--effort high`; alt `gemini-4-carbon --effort high`)
- optional fourth vendor: `grok-4.7`

Review timings (2026-10-01 to 2026-12-01): `gpt-6.2-astra` median ~5 min, p90 ~8 min; `claude-opus-5.5` median ~9
min, p90 ~25 min; `gemini-4-neon --effort high` ~7–9 min; `gemini-4-carbon` median ~14 min, p90 ~28 min. Wait 30
minutes before stopping a Neon run and 45–60 for Carbon.

Effort: `xhigh` suits reviews and long outputs; `max` can return an empty answer (seen with `claude-opus-5.5`).
