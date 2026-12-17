@AGENTS.md

Claude-specific: path-scoped rules are in `.claude/rules/` (the PHP client, the worker, the MCP server),
`/check` runs what CI runs, and the post-edit hook reports a PHP file without `declare(strict_types=1)` or
with tabs, and a worker module that imports a model dependency at top level: fix it before moving on.
The pre-call hook (`push-guard.sh`) reads every Bash and PowerShell command and refuses a push that
would land on `main` or a tag in the spellings it can read (a bare `git push` on `main`, `HEAD`,
aliases, shells within shells), a force push, `git tag`, `gh release`, `gh pr merge --auto` or
`--admin`, and writes through `gh api` to releases, refs, branches, file contents, merges or rulesets; a
command it cannot read that mentions one of those is refused too. So is a push after a `git config` write
or a checkout of `main` in the same command, and a command that names a `GIT_` variable or, beside git, a
home variable other than to read it. A guard that fails or runs out of time blocks the command. It does
not open script files or other programs, so it is a second layer: the ruleset on `main` is the guard.
Those are the owner's steps: hand over the command, do not look for another spelling.
Permissions in `.claude/settings.json` allow the exact compose commands CI runs and read-only git and gh,
ask before `gh workflow run`, `gh pr create`, `gh pr merge` and the model `fetcher`, and deny pushes to
`main`, force pushes and reading `.env`. Your own notes go in `CLAUDE.local.md` (ignored).
Multi-step work: the user-level `/autonomous-delivery` skill and its `delivery-reviewer` agent follow
this file's rules.
