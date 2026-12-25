# Instructions for AI coding assistants (Claude Code and others)

## Authorship of commits and pull requests

- Every commit and pull request is signed by the owner, **Ruslanmv**:
  `Ruslan Magana Vsevolodovna <contact@ruslanmv.com>`
  as both author and committer. Set it before committing:
  `git config user.name "Ruslan Magana Vsevolodovna"` and
  `git config user.email "contact@ruslanmv.com"`.
- Including Claude is **not allowed**: no `Claude` author or committer, no
  `Co-Authored-By: Claude …` or `Claude-Session:` trailers, and no
  "Generated with Claude Code" (or similar) lines in commit messages or
  pull request titles and descriptions.
- Pass the identity on every commit: cloud sessions can reset it to Claude.
  Check it before pushing with `git log --format='%an <%ae> / %cn' -1`.
- `.claude/settings.json` turns Claude Code's attribution off, and
  `.github/workflows/commit-authors.yml` fails a pull request whose commits credit
  Claude. Do not remove or weaken either.
