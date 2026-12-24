# AGENTS.md: agent-handoff

`skills/handoff/` is the whole installed skill: `SKILL.md` for the agent, `handoff.py` for the
Git work, `recover.py` for sessions that ended without a brief. `install.py` links that folder and nothing else.
`relay/relay.py` is a separate command, not part of the skill.

1. Run `python3 -B -m unittest discover -s tests` before committing. Zero tests is a failure.
2. `handoff.py` never pushes and never changes the branch, index or working tree.
3. `recover.py` only prints. It never writes, and never reads outside the two session folders,
   and marks all session text with `>`.
4. `relay.py` has no network code. A transport must follow the scope rules, so that work
   repositories can get stricter ones than personal ones. `pickup.py` is the transport: it sends only
   what `relay.py pack` made, plus a few notes to show. Both devices check the scope, right before a
   transfer and on arrival, and also before a session or a copy is listed or opened. The receiving device
   is asked before anything is sent, and no device is told the name of a repository it does not allow.
5. A failed Git command is an error, never an empty result.
6. Standard library only, and Python 3.9 syntax: that is what macOS ships as `/usr/bin/python3`.
7. Keep the README's Status section true. List only what was really tested.
