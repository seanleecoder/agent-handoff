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

`relay.py` needs Git 2.31 or later.

- **There is no transport yet.** Nothing here uses the network; a pack is a private folder.
  Your own Git hooks and filters still run, and the script cannot see what they do.
- Unpacking makes a new worktree and gives the session copy a new ID. The original session and
  both existing checkouts stay as they are.
- Staged changes arrive staged, all others unstaged. Ignored files stay behind.
- Codex keeps a long session in several files. All of them are packed, and it is an error if one
  is missing or incomplete, or if the session continues another one.
- From the folder of a Claude Code session, the subagents and all saved tool results are packed.
  `pack` names whatever else is in there and stays behind.
- The session must have worked only in this checkout, because a pack holds the whole
  conversation. One that also worked elsewhere is refused, even if that repository is allowed. For
  Codex this includes every command that it recorded as run in another folder, also a temporary
  one. What a command read elsewhere, for example with `cat /other/file`, is not noticed.
  A session that came with a pack can be packed again: `unpack` notes in
  `~/.local/state/agent-relay` which part of it came from the other device.
- `pack` refuses an output folder inside any Git checkout, where the conversation could be
  committed or end up in another pack.
- Claude Code finds a session by the path of its checkout. If the new worktree's path is too long
  for that (over 200 characters), `unpack` refuses; use a clone with a shorter path.

**When you update from an earlier version.** Its lists and packs are refused, because one name in
them could stand for two repositories, such as `/srv/x` and `/srv/x.git`.

1. Unpack packs you still need with the version that made them, or keep the original checkout and
   session and pack again. Do not delete either before the new pack has arrived. Work that was
   unpacked by an earlier version cannot be packed again if its session names the other device.
2. On each device, move `~/.config/agent-relay/repos.json` away as a backup, and run `allow` again
   for each repository.
3. Copy `hosts` and `forges` from the backup, not `repos`. If you use the `work` scope, switch it
   on again.

**What may be packed.** Only repositories you allow, each as `personal` or `work`. The `work` scope
is off until you run `relay.py scope work on` on that device. A repository is known by the address
of its remote: `origin`, else the only one, else the one you name with `--remote`. `allow` prints
that name. On GitHub, GitLab.com, Bitbucket, Codeberg and SourceHut it is the same for HTTPS and
SSH. Add two things by hand to `~/.config/agent-relay/repos.json`, so that both devices use the
same name: under `hosts` your SSH aliases from `~/.ssh/config`, and under `forges` your own
servers that work like GitHub, for example a company's GitLab:

```json
"hosts": {"github-work": "github.com", "box": "git.example.org:2222"},
"forges": ["gitlab.example.org"]
```

On any other SSH server, `alice@host:notes`, `bob@host:notes` and `host:/notes` are different
repositories, and each needs its own `allow`. Also `x` and `x.git`, or the same path over HTTP,
HTTPS and `git://`, are the same only on the servers named above and under `forges`. Elsewhere, use
the same address on both devices.

Both devices must list the repository with the same scope, or `unpack` refuses the pack.

**Commits.** A pack has the commits that this clone does not know from the remote. If the other
device cannot fetch the rest, for example because a branch was deleted, use
`pack --full-history`. That pack is larger and shows the whole history to whoever gets it.

**What stops a pack.** An unfinished merge, rebase, cherry-pick or revert; submodules with changes;
Git LFS files whose content is not known to be pushed; sparse checkouts, also when unpacking;
partial clones, and shallow ones that lack needed history; and uncommitted files whose names look
like secrets. If such a file is already committed, you get a warning. File contents and the
transcript are not scanned, so treat a pack as private. You also get a warning, and the pack is
made, for two things it lacks: commits of submodules that the packed commits newly use, which you
have to push from the submodule; and changes to files that you marked `assume-unchanged` or
`skip-worktree` in Git. For LFS files that are already pushed, the other device gets pointers: run
`git lfs pull` there.

**If unpacking fails,** it removes what it made, and you can try again. If it is killed, the
worktree `NAME-relay-PACK` and the branch `relay-PACK` can stay behind. First look with
`git worktree list --porcelain` and in the folder itself: they could also be from a run that
succeeded, or is still working. If nothing in there is needed, remove them with
`git worktree remove --force` and `git branch -D`. If the list says `locked initializing`, Git was
stopped halfway and needs `--force` twice; do not do that with any other lock. A copy of the
session can stay behind too; it does no harm. Submodules are refused: unpack in a separate clone.

**If a run is killed,** two more things can stay behind until the next `pack` or `unpack` on that
device removes them. A Git ref below `refs/relay/` holds the unfinished work, and
`git push --mirror` would publish it. While packing, a hidden folder `.partial-…` beside your
packs holds the conversation. To remove them yourself, use `git update-ref -d REF` and delete the
folder. The files in `~/.local/state/agent-relay/running` name both. If the place is not there, such
as a removed SD card, or is not the same one as before, the file stays and each run warns, until
the place is back. If it is gone for good, delete that file.

## One command for two devices (proof of concept)

`relay/pickup.py` lists the agent sessions of both devices and opens the one you choose. It needs
`tmux` on both, and `ssh` between them. **It has only run between two simulated devices on one
phone, with a stand-in for `ssh`.** Try it that way, without any network or server:

```sh
python3 -B poc/two_devices.py up          # makes ~/pickup-poc with a "laptop" and a "phone"
~/pickup-poc/laptop/pickup new claude     # work with the agent, then leave with Ctrl-b d
~/pickup-poc/phone/pickup                 # the same session, seen from the phone
touch ~/pickup-poc/laptop/off             # the laptop is asleep; the phone now offers the last copy
python3 -B poc/two_devices.py down        # ends the agents
```

- **The other device is on:** you get the live session, also to answer a waiting approval.
- **It is off:** you get the copy made after the last turn, as a new session in a new worktree. The
  original stays as it is. If you continue both, you have two sessions; nothing merges them.
- **Which repositories:** run `pickup.py add --scope personal` in each one, on both devices. Sessions
  of any other repository stay on their device: they are not listed, opened or copied from the other
  one. Before a copy is sent, the other device is asked whether it allows that repository. If only one
  device allows a repository, the other one is not sent its name, only how many sessions are not
  shown. The devices compare codes that are new for each question. This is no protection against a
  device you do not trust: with such a code it could test names that it guesses.
  After you take a permission back, copies you already have are hidden too, until they expire. A
  connection that is already open stays open. This limits only `pickup.py`: whoever can use `ssh` can
  still do anything there.
- **Which remote** identifies the repository is what you name with `add --remote`, else the default
  of `relay.py`. Worktrees use the setting of their main checkout.
- Copies are made for Claude Code and Codex. Antigravity and Grok Build sessions can only be opened
  live.
- The hooks for this are given to each agent as it starts, so only sessions started with
  `pickup.py new` are listed and copied. For Codex this replaces your own `notify` setting in those
  sessions. No settings file is changed.
- **Some options of the agents are refused** by `pickup.py new`. `--settings`, `--safe-mode` and
  `--bare` of Claude Code and `-c notify=...` of Codex would turn these hooks off. `-C` of Codex,
  `--cwd` of Grok Build, `--project` of Antigravity and `--worktree` of Claude Code would make the agent
  work in another place than the one that is shared: make that worktree first and start there.
- **`resume`, `fork` and `agents` of Codex are refused too,** even for a conversation of the same
  repository, because they can show one from another. If a prompt is just such a word, put `--` before
  it. This is about how an agent is started. What you open inside a running agent, the other device sees
  too.
- **Opening a copy again** goes to the agent that already runs in its worktree, also after `/clear`. If
  you started another one there yourself, end that one first.
- **`tmux` with a socket of its own** (`tmux -L` or `-S`): the other device looks only at the default
  one. `pickup.py` warns you, and `env -u TMUX` in front of the command starts the session there.
- **Interrupted turns** of Claude Code are copied too and marked as incomplete. This needs version
  2.1.335 or later: tried with 2.1.334, it reported nothing after Esc, so update it. A turn whose end
  no agent reports makes no copy until the next turn ends: an interrupted one in Codex, or a crash.
- **A copy is also marked as incomplete** if your next turn began before it was made, because it can
  have half-made changes. The next copy replaces it.
- **Warnings:** if a copy lacks something, such as ignored files, the list says so on both devices.
  You see it again before the session opens.
- **A copy that cannot be sent waits,** and is sent by `pickup.py sync` or replaced by the one of the
  next turn. The permission is checked again before each try. After `setup` with another device or
  connection, waiting copies are held back until you send each with `pickup.py sync --rebind ID`.
- The receiving device keeps the newest copy of each session, and one you opened. `pickup.py`
  removes them 14 days after they arrived, the next time it runs. Worktrees and sessions made from
  them stay. Which copy is newer is a number that the sending device counts up, not the time, so a
  clock that was set back does no harm. If its folder `~/.local/state/agent-relay` is lost, it goes on
  from the time of day.

For two real devices, run this on each, with the names swapped. Both need the same version, so update
them together. Otherwise they say so and share nothing. Agents that were already running go on, but
restart them to get every fix:

```sh
python3 -B relay/pickup.py setup --name phone --peer laptop --remote "python3 -I -B PATH/pickup.py"
python3 -B relay/pickup.py add --scope personal      # in each repository
```

`--peer` is the name of the other device in `~/.ssh/config`, and `PATH` is where it has this folder.
`ssh` starts the command without your shell profile. If the other device sets `XDG_CONFIG_HOME`,
`XDG_STATE_HOME`, `TMUX_TMPDIR`, `CLAUDE_CONFIG_DIR` or `CODEX_HOME` there, put them in front, for
example `--remote "env TMUX_TMPDIR=/some/folder python3 -I -B PATH/pickup.py"`. `setup` prints the
right command for the device it runs on.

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

`relay.py` was tested on Termux: Claude Code and Codex sessions were packed in one clone, unpacked
in another and resumed, with an earlier version. With this version, Codex resumed an unpacked
copy of a real session offline. Its tests also pass with Git 2.31.0, the oldest version it accepts.
Not tested: two real devices, a real Git LFS server.

## Tests

```sh
python3 -B -m unittest discover -s tests
```

CI runs them on Linux. GitHub often has no macOS runner free, so before a release start the
`macos` workflow by hand, or run them on a Mac with `/usr/bin/python3`.

[MIT license](LICENSE).
