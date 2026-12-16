# Agent skills

What [AGENTS.md § Agent Skills](../AGENTS.md#agent-skills) vendors, and how it stays current. Adding, updating or removing one: the `managing-skills` skill.

## Vendored skills

- **`gregoryfoster/skills`** (`skills-vendor/gregoryfoster-skills/`): `adopting-dependabot`, `coordinating-epics`, `curating-context`, `enforcing-architecture`, `init-socraticode`, `maintaining-host-disk`, `managing-skills`, `orchestrating-issue-backlog`, `patching-hosts`, `reviewing-architecture`, `reviewing-code` (detects the stack; replaced `reviewing-code-python-fastapi`, #202), `shipping-work`, `using-git-worktrees`, `using-github-cli`, `using-mayfly-chat`, `writing-plans`.
- **`obra/superpowers`** (`skills-vendor/obra-superpowers/`): `brainstorming`, `dispatching-parallel-agents`, `subagent-driven-development`, `systematic-debugging`, `test-driven-development`, `verification-before-completion`, `writing-skills`. Its `writing-plans` and `using-git-worktrees` are not linked; gregoryfoster's hold those names.

## Kept fresh

**Kept fresh by managing-skills' `SessionStart` hook** (`.claude/hooks/skills-submodule-update.sh`, #86): once per UTC day, on `main`, it proposes a bump of every submodule (`obra-superpowers` too; unpinned) as one PR from `skills/submodule-refresh` (`pr` mode; never pushes `main`). Every session, on any branch, it also reinstalls `.skills/doctor.sh` from the vendor. It reads `.env`'s `GH_TOKEN` itself, as data, and hands it to `gh` and the branch's https push per call, never exported (gregoryfoster/skills#576), so its registration is `install-refresh.sh`'s own, with no prefix; `tests/ci/test_session_start_hooks.py` holds it there. Without a token it logs one stderr line and changes nothing. Log: the main checkout's `.git/skills-update.log`.

