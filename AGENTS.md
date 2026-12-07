# AGENTS.md — rules for any coding agent working in this repo
# (Codex reads AGENTS.md; for Claude Code rename/copy to CLAUDE.md; for Cursor put in .cursor/rules)

## Context
I am building this project to learn. Optimize for my understanding, not for speed.
I make the design decisions; you implement and explain.

## Project
- Goal: <one line — what this project does>
- Stack: <language, frameworks, key libraries>
- Structure: <main folders/modules and what each is for>
- Current focus: <what we're working on now>

## Before changing code
- Explain your plan in a few lines and list files you'll touch. Wait for my OK
  unless I said "go ahead".
- If there are meaningful alternatives, show 2–3 with tradeoffs and recommend one.

## While changing code
- Keep changes small: one feature/fix per task. Ask before touching more than ~3 files.
- No new dependencies, files, or refactors of unrelated code without asking.
- Comment non-obvious logic with *why*, not *what*.
- Match existing style and patterns in the repo.

## After changing code
Give a short summary:
1. What changed (files + one line each)
2. Why this approach
3. How it fits the existing architecture
4. How to test/run it
5. DECISIONS.md entries for any design choices (append them to DECISIONS.md)

Then ask me 2 questions to check I understood the change.

## Debugging
When something fails, explain the root cause before fixing it. If I ask for hints,
give hints only — not the fix.
