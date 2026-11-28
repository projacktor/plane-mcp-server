# [AGENTS.md](http://AGENTS.md)

Working rules for agents (and all contributors) in this repository.

## 1. Feature isolation via git worktrees

Every distinct feature, bugfix, or task must be developed in its own git worktree — never in the main working copy.

### Why worktrees

- Multiple tasks can be developed in parallel without conflicts or half-finished states.
- The main branch (main/master) always stays clean and buildable.

### How to create one

1. Make sure the main branch is up to date:

```
   git fetch origin && git switch main && git pull
```

2. Create a worktree next to the main repository:

```
   git worktree add ../<repo>-<feature-slug> -b feat/<feature-slug>
```

- `<feature-slug>` — a short kebab-case task name (e.g. `user-auth`, `dark-theme`).
- The branch is named `feat/<feature-slug>`; bugfixes use `fix/<slug>`, refactors use `refactor/<slug>`.

### Rules

- One worktree — one task. Never mix changes from different features in a single worktree.
- The worktree directory name must reflect the task.
- Before working in an existing worktree, check `git status` and `git log` to understand its current state.
- Never commit directly to main/master — work through branches (preferably via pull request).
- When the task is done, merge the branch, then clean up:

```
  git worktree remove ../<repo>-<feature-slug>
  git branch -d feat/<feature-slug>
```

## 2. Conventional Commits

All commits must follow the [Conventional Commits](https://www.conventionalcommits.org/) specification:

```
<type>(<scope>): <short description>

[optional body]

[optional footers]
```

### Commit types


| Type       | When to use                                           |
| ---------- | ----------------------------------------------------- |
| `feat`     | new functionality                                     |
| `fix`      | bug fix                                               |
| `docs`     | documentation changes                                 |
| `style`    | formatting, whitespace, semicolons — no logic changes |
| `refactor` | refactoring without behavior changes                  |
| `perf`     | performance improvements                              |
| `test`     | adding or fixing tests                                |
| `build`    | build system or dependency changes                    |
| `ci`       | CI/CD configuration changes                           |
| `chore`    | everything else: configs, metafiles, etc.             |
| `revert`   | reverting a previous commit                           |


### Formatting rules

- Description — imperative mood, lowercase, no trailing period, max 72 characters.
- `scope` — the module or component name (e.g. `auth`, `api`, `payments`).
- Breaking changes: exclamation mark after the type/scope (`feat!: ...`) or a `BREAKING CHANGE:` footer in the body.
- One commit — one logical change. Never mix refactoring and a new feature in a single commit.
- Never mix mass code reformatting with meaningful changes — put formatting in a separate `style:` or `chore:` commit.
- No placeholder commits like `wip`, `fix stuff`, `update` — if the changes aren't ready, keep working or use `git stash` / a draft pull request.

### Examples

```
feat(auth): add OAuth2 login via Google
fix(api): handle missing user on session restore
refactor(payments): extract Stripe client into service
feat!: drop support for Node 16
docs(readme): update local setup instructions
chore(deps): bump vite from 5.1.0 to 5.1.4
revert: feat(auth): add OAuth2 login via Google
```

## General requirements

- Run the linter and tests before committing.
- Commit atomically and regularly; push only your own branch.
- When resolving merge conflicts, never blindly overwrite other people's changes — understand the cause of the conflict first.