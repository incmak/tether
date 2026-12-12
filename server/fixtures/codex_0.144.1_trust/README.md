# Codex 0.144.1 trust prompt (synthesised)

Not a live capture. `trust-70.txt` is Codex's own insta snapshot of the card at tag `rust-v0.144.1`
(`codex-rs/tui/src/onboarding/snapshots/codex_tui__onboarding__trust_directory__tests__renders_snapshot_for_git_repo.snap`),
without its header. Tether did not run an old Codex against a real `CODEX_HOME` to capture it.

On this card "1" and "y" grant trust at once, and Enter confirms the highlighted row ("Yes, continue" first).
Tether cannot verify this card, so every raw key, typed text and generic approval refuses on it
(`choice_state.codex_trust_like`, B1170 review r2).
