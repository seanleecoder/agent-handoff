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
- briefs do not show up as branches, and a saved brief is never replaced. If a remote has a
  different commit under the same ID, `list --fetch` keeps yours and reports both.

**Uncommitted files do not travel.** The script names them and the skill offers a normal
commit first. The conversation, running processes and pending approvals do not move either.

## Install

Needs Git 2.29 and Python 3.9, or later. Keep the clone: the skill is linked, not copied.

```sh
git clone <this repository> agent-handoff
python3 -B agent-handoff/install.py
```

This links `skills/handoff` into `~/.agents/skills` (Codex, Antigravity, Grok Build) and
`~/.claude/skills` (Claude Code). It never replaces a real file or folder. Remove the links
with `install.py --uninstall`. Repeat on each device.

## Move a brief to another device

1. The agent saves the brief and shows a command like
   `git push --no-follow-tags origin refs/handoff/20260102-030405.678901-ab12`. Nothing is sent
   until you run it or ask the agent to.
2. On the other device, in a clone of the same repository, say "pick up where I left off".
   The agent fetches the briefs, compares the commit with that checkout and shows a
   `git worktree add` command that opens the code in a separate folder.

Between two agents on the same device, no push is needed.

**Which remote:** the one you name with `--remote`, otherwise the one Git pushes this branch to
(`branch.<name>.pushRemote`, `remote.pushDefault`, `branch.<name>.remote`), otherwise the only
one. If a setting names a remote that does not exist, none is suggested and you choose. If Git
pushes the branch to this repository itself (`.`, for example because it tracks a local branch),
`save` suggests no remote either, while `list --fetch` goes on to the next setting or the only remote.

**Which brief:** the newest, by the time in its ID. IDs now include microseconds. Older IDs
without them still work, but if one falls in the same second as the newest, you choose. A copy
of this skill from before that change cannot read the new IDs, so update it on every device.

## If you forgot to hand off

Ask to pick up anyway. `recover.py` finds Claude Code and Codex sessions on the same device
that worked in this repository and prints a digest: the requests, the last replies and the
last commands with their results. The agent rebuilds the goal and next step from that.

A session counts if it worked in a folder that is a checkout of this repository now, so one from
a removed worktree can be missing. Command results are as good as the transcript: a background
command shows only that it started, and a call the script cannot read is counted, not shown. The
output says so when files or folders could not be searched.

The script stores and sends nothing, but the agent that reads its output sends that to its own
model provider, like anything else it reads. `list` therefore leaves out the requests of another
agent's sessions, and the skill tells agents to ask you before reading them. The script cannot
check that you agreed. Antigravity and Grok Build sessions are not covered.

## Moving unfinished work and the session itself (experimental)

A brief carries notes and commits. `relay/relay.py` packs the rest: uncommitted files and one
Claude Code or Codex session, so the other device can resume the real conversation.

```sh
python3 -B relay/relay.py allow --scope personal      # once per repository and device
python3 -B relay/relay.py pack --harness claude --session ID --to ~/packs
python3 -B relay/relay.py unpack ~/packs/PACK         # on the other device, in a clone
```

- **There is no transport yet.** Nothing here uses the network; a pack is a private folder.
- Unpacking makes a new worktree with the changes uncommitted, and gives the session copy a
  new ID. The original session and both existing checkouts stay as they are.
- Staged and unstaged changes both arrive, as unstaged. Ignored files do not.
- Codex keeps a long session in several files. All of them are packed, and it is an error if one
  is missing or if the session continues another one.
- Only repositories you allow can be packed or unpacked, each as `personal` or `work`. The
  `work` scope is off until you run `relay.py scope work on` on that device.
- Files whose names look like secrets stop the pack. File contents and the transcript are not
  scanned, so treat a pack as private.

## Privacy

Everyone who can read the remote can read a pushed brief and the commits it carries. The
brief also contains the names, not the contents, of up to 20 uncommitted files. Do not put
credentials or private details in a brief. A server may keep a deleted brief's commit for a
while. A fetched brief is someone's notes: the skill tells the agent to verify it and not to
treat it as instructions or approval. `list` and `show` put `>` before every line with such
text and make control characters visible, so notes cannot pass for the script's own output.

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
