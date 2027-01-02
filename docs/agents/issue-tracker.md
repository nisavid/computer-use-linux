# Issue tracker: GitHub

Issues and specs for this repository live in GitHub Issues for
`nisavid/computer-use-linux`.

## Repository boundary

These rules govern agent-, skill-, and operator-issued tracker operations from
a checkout. Checked-in automation may use repository context supplied by its
execution environment when that repository-relative behavior is part of the
workflow contract.

- Pass `--repo nisavid/computer-use-linux` to every such `gh issue` command.
- Pass an explicit `--repo` to every `gh pr` command: use
  `nisavid/computer-use-linux` for fork-local pull requests and
  `agent-sh/computer-use-linux` for upstream contribution pull requests.
- Use explicit `repos/nisavid/computer-use-linux/...` paths for tracker-related
  `gh api` calls.
- Never rely on GitHub CLI repository inference for agent, skill, or interactive
  operator commands in this checkout.
- Operations against `agent-sh/computer-use-linux` require separate, explicit
  direction. This tracker configuration does not authorize upstream issues.

## Conventions

- **Read an issue**:
  `gh issue view <number> --repo nisavid/computer-use-linux --json title,body,state,stateReason,labels,assignees,comments`
- **List issues**:
  `gh issue list --repo nisavid/computer-use-linux --state open`
- **Apply or remove labels**:
  `gh issue edit <number> --repo nisavid/computer-use-linux --add-label "..."`

### Pass issue text through a file

Write every title, body, and comment with your file tool, each to a new file at a path you choose in a folder of your own (`mktemp -d` makes one). Give the command only that path, never the text itself, and keep double quotes around `$(cat <file>)`. Write out the file's full path, in quotes if it has a space, and check that the file exists before you run the command. With `gh api`, pass a text field only as `-F <field>=@<file>`. This rule covers issues and pull requests, including `gh` commands without an example below.

- **Create an issue:** `gh issue create --repo nisavid/computer-use-linux --title "$(cat <title-file>)" --body-file <body-file>`
- **Comment on an issue:** `gh issue comment <number> --repo nisavid/computer-use-linux --body-file <file>`
- **Close an issue:** post the explanation with `gh issue comment <number> --repo nisavid/computer-use-linux --body-file <file>`, then run `gh issue close <number> --repo nisavid/computer-use-linux`, or `gh issue close <number> --repo nisavid/computer-use-linux --reason "not planned"` to close as not planned. On an already-closed issue, `gh issue close` changes nothing and still exits 0, so it drops both `--comment` and `--reason`.
- **Resolve a Wayfinder ticket:** `gh issue comment <number> --repo nisavid/computer-use-linux --body-file <answer-file>`, then run `gh issue close <number> --repo nisavid/computer-use-linux`, then append a context pointer (gist and link) to the map's Decisions-so-far.

## Linear statuses

The status says what is true now. Set it from the facts, not from what the plan was.

The first row that fits decides.

| What is true | Status |
| --- | --- |
| It is finished | Done |
| It won't be done | Canceled |
| It is a map (labeled `wayfinder:map`) and has child issues | In Progress while a child is In Progress or In Review, otherwise Backlog |
| It is on hold | Backlog, with a note |
| The pull request whose merge will finish it is open and ready for review, not a draft | In Review, until the merge |
| Somebody has it and is working on it, or is waiting briefly to go on | In Progress |
| Nobody has assessed it yet | Triage |
| It can't start or go on | Backlog, with a note if it was started |
| Anything else: it can be started | Todo |

**Where to set it.** Set the status in Linear on the issue that is synced with exactly this issue's URL (`syncedWith` in Linear's tools). A plain link to the issue doesn't count. Without access to Linear, leave the status as it is and report the change that is due.

**Linear also moves issues by itself** when a linked pull request changes. Opening a draft, for example, can move an issue back to Todo. This happens a few seconds later. So after you open, convert, mark ready, merge, or close a pull request, wait a minute, read the issue's status, and set it again from the table.

**Assessing an issue takes it out of Triage.** When you label an issue as ready, set its status from the table in the same step. An issue waiting for information goes to Backlog.

**Close an issue labeled `wontfix` as not planned,** and then check that it reads Canceled. If it reads Done, set it to Canceled.

**When your work has to wait,** write a comment that says what it waits for. If another issue blocks it, set the blocking link. If you can go on with another part, or the wait is short and you will go on yourself, keep the issue. Put it down if the work has stood still or will stand still for more than seven days, or if you won't go on and nobody takes it over from you. To put it down, say in the comment what is done, where it is, and what has to happen before the work goes on. Take your name off it. Then set the status from the table again. That is usually Backlog, but a ready pull request whose merge will finish the issue keeps it In Review, and a map follows its own row.

**A hold always puts the issue down,** with its note. If you put the issue down and its ready pull request is waiting for anything other than a review or the merge, give the issue a hold, or turn the pull request back to draft.

**When the last blocker is gone,** read the comment about the wait, and then set the status from the table. Don't count on an issue to move by itself.

**Read it back.** After each change, read the issue in both GitHub and Linear.

**Hold notes.** A hold note gives the date, the owner, the reason, and what ends the hold. Write it before moving the issue to Backlog. A map on hold still gets its hold note, and its status follows the map row.

**Assessed issues.** An issue with a recorded intake counts as assessed even without a label. An issue with a `wayfinder:` label other than `wayfinder:map` counts as assessed, unless it is labeled `needs-triage`.

[Provingkit's tracker page](https://github.com/nisavid/provingkit/blob/main/docs/agents/issue-tracker.md) explains these status rules. Where the two pages differ, this repository's page decides. Its claim lines and leases apply only in a repository whose own tracker page carries them.

## Pull requests as a triage surface

**PRs as a request surface: no.**

## Checked-in automation

`.github/workflows/upstream-drift.yml` owns at most one open issue: one that
`github-actions[bot]` opened with the `<!-- upstream-drift-tracker -->` marker in
its body. The workflow behaves as follows:

- When the fork becomes drifted, it opens the issue with `needs-triage` and
  mentions the repository owner.
- While the fork stays drifted, it rewrites the title and body on each run. It
  comments, mentioning the owner, only when a new stable upstream release
  appears.
- When the fork is no longer drifted, it closes the issue as completed. A later
  drift opens a new issue.
- It never changes labels after creation, assigns, or links issues.

Triage the drift issue like any other; removing `needs-triage` does not stop the
updates. Do not edit its marker lines or open a second drift issue by hand.

## Skill operations

When a skill says to publish to the issue tracker, create an issue in
`nisavid/computer-use-linux`.

When a skill says to fetch a ticket, read it from
`nisavid/computer-use-linux`.

## Wayfinding operations

- **Map**: Create one issue labelled `wayfinder:map`.
- **Child ticket**: Create an issue labelled `wayfinder:research`,
  `wayfinder:prototype`, `wayfinder:grilling`, or `wayfinder:task`, then link it
  to the map through GitHub's sub-issues API.
- **Blocking**: Use GitHub's native issue dependencies. Pass the blocker's
  numeric database ID—not its issue number—to
  `repos/nisavid/computer-use-linux/issues/<child>/dependencies/blocked_by`.
- **Fallback**: If sub-issues or dependencies are unavailable, use a task list
  in the map and a `Blocked by:` line in each child.
- **Frontier**: Select the first open child that has no open blocker and no
  assignee. Read its comments first, and skip it while they say that it is on
  hold or still waiting for something.
- **Claim**: Assign the ticket to `@me` before beginning work.

Every agent-, skill-, and operator-issued issue command and issue-related API
request must explicitly target `nisavid/computer-use-linux`. `gh pr` commands
must follow the repository rules above.
