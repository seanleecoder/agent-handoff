# agent-handoff

A skill that lets one coding agent save a short work brief and another agent, or the
same one on another device, pick it up. For Claude Code, Codex, Antigravity and Grok
Build, on macOS, Linux and Android (Termux). One Python script, no dependencies, no
service.

> Say "hand off" before you stop. Say "pick up where I left off" to continue.

## How it works

A brief has five parts: goal, state, decisions, checks and next step. It is stored as
the message of a Git commit under `refs/handoff/`, with your current commit as its
parent. So:

- your branch, index and files are never changed;
- pushing the brief also carries commits you have not pushed yet;
- briefs do not show up as branches, and a new one never overwrites an old one.

**Uncommitted files do not travel.** The script names them and the skill offers a normal
commit first. The conversation, running processes and pending approvals do not move either.

## Install

Needs Git and Python 3.9 or later. Keep the clone: the skill is linked, not copied.

```sh
git clone <this repository> agent-handoff
python3 -B agent-handoff/install.py
```

This links `skills/handoff` into `~/.agents/skills` (Codex, Antigravity, Grok Build) and
`~/.claude/skills` (Claude Code). It never replaces a real file or folder. Remove the links
with `install.py --uninstall`. Repeat on each device.

## Move a brief to another device

1. The agent saves the brief and shows a command like
   `git push origin refs/handoff/20260102-030405-ab12`. Nothing is sent until you run it or
   ask the agent to.
2. On the other device, in a clone of the same repository, say "pick up where I left off".
   The agent fetches the briefs, compares the commit with that checkout and shows a
   `git worktree add` command that opens the code in a separate folder.

Between two agents on the same device, no push is needed.

## If you forgot to hand off

Ask to pick up anyway. `recover.py` finds Claude Code and Codex sessions on the same device
that worked in this repository and prints a digest: the requests, the last replies and the
last commands with their results. The agent rebuilds the goal and next step from that. The
script stores and sends nothing, but the agent that reads the digest sends it to its own model
provider, like anything else it reads. Antigravity and Grok Build sessions are not covered.

## Privacy

Everyone who can read the remote can read a pushed brief and the commits it carries. Do not
put credentials or private details in one. A server may keep a deleted brief's commit for a
while. A fetched brief is someone's notes: the skill tells the agent to verify it and not to
treat it as instructions or approval.

## Status

Early. Tested on Termux: saving and resuming with Claude Code and Codex. Antigravity and Grok
Build find the skill, but a full resume has not been tested there. The test suite passes on
Linux and macOS, but nobody has used the skill with an agent on a Mac yet. Pushing briefs to
real GitHub and GitLab servers is not tested either.

## Tests

```sh
python3 -B -m unittest discover -s tests
```

[MIT license](LICENSE).
