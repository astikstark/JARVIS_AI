---
name: Feature request
about: Propose a new voice intent, local tool, safety rule, or HUD enhancement
title: "[Feature]: "
labels: enhancement
---

## Summary
Describe the feature or command capability you want to add.

## Safety & Latency Impact
- Does this introduce a destructive OS action requiring `SafetyGuard` confirmation?
- Does it belong in `FastRouter` (<50ms deterministic path) or LLM tool-calling?

## Acceptance Criteria
- [ ] Covered by deterministic unit tests in `tests/`
- [ ] `.env.example` / `CONTRIBUTING.md` updated if new env vars are added
