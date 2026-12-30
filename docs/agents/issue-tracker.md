# GitHub Issues

Track issues and specs in `martinqcz/tax-report` using `gh`.
Before filing the first issue each session, verify the target with
`gh repo view --json nameWithOwner`. Ask if it differs.

Use `gh issue create` to publish, `gh issue view <number> --comments`
to fetch a ticket and `gh issue list` to find open work. Use
`gh issue edit` for labels. Post an explanation with `gh issue comment`
before closing with `gh issue close`.

Use GitHub sub-issues and dependencies where available. Otherwise,
record `Part of #<parent>` and `Blocked by: #<number>` in the child
issue. Work can start when all blockers are closed.

**PRs as a request surface: no.**

For Wayfinder, label the map `wayfinder:map` and its children
`wayfinder:<type>` (research, prototype, grilling or task).
Claim the first open, unassigned, unblocked child in map order
with `gh issue edit <number> --add-assignee @me`. On resolution,
comment, close the child and link the decision from the map.
