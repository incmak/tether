# Codex 0.177.3 typed model change

These screens came from a throwaway Codex 0.177.3 test tab (B1345). Tether typed
`/model [<slug>] [--reasoning=<level>]` into the empty box and read Codex's reply.
The working folder in each screen was changed to `~/src/example`.

- `idle-120`: the idle tab before a change.
- `high-120`: `• Model changed to gpt-6.2-sol high for this session only`.
- `max-120`: GPT-6.3-Astra at Max, typed with the slug.
- `ultra-120`: Ultra on the current model, typed without a slug.
- `error-120`: `/model gpt-6-luna --reasoning=ultra`. Codex answers with a `■` line and lists the levels Luna offers.
- `draft-120`: a draft in the box. Tether refused and kept the draft.
- `max-60`, `ultra-60`, `medium-60` (60 columns): GPT-6.1 Terra at Max, Ultra on that
  model, then GPT-6.2-Sol at Medium. The Luna error wraps onto a second row here.

After a change to Max or Ultra, Codex plays the `M A X` / `U L T R A` status
animation for about 2.5 s. The `settle-max-*` screens in `codex_0.177.3_model`
show it.
