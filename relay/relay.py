#!/usr/bin/env python3
"""Pack unfinished work and its agent session on one device, unpack both on another.

    relay.py allow --scope personal          let this repository be packed
    relay.py scope work on                   switch a whole scope on or off
    relay.py status                          what is allowed on this device
    relay.py pack --harness claude --session ID --to FOLDER
    relay.py unpack FOLDER/PACK              new worktree plus a resumable session

There is no transport: nothing here uses the network. Moving a pack is a separate step
that each scope can be given its own rules for. Standard library only, Python 3.9+.
"""
import argparse
import contextlib
import datetime
import fcntl
import fnmatch
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills/handoff'))
from handoff import Problem, branch, commit_at, one_line, visible  # noqa: E402
from recover import SHELL_TOOLS, belongs, session_id, stores, transcripts  # noqa: E402

FORMAT = 4  # Of a pack.
RULES = 4  # Of the file that says what may be packed.
SCOPES = ('personal', 'work')
REF = 'refs/relay/'
SAVED = '%Y-%m-%dT%H:%M:%SZ'
PACK = re.compile(r'[0-9]{8}-[0-9]{6}-[0-9a-f]{4}')
UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
SHA = re.compile(r'[0-9a-f]{40}([0-9a-f]{24})?')
# The only files taken from the folder beside a Claude Code transcript.
BESIDE = ('subagents/*.jsonl', 'subagents/*.json', 'tool-results/*')
RESULTS = 'session/beside/tool-results/'  # Can be anything, also binary: never read or changed.
SECRET = ('.env', '.envrc', '.env.*', '*.env', '*.pem', '*.key', '*.p12', '*.pfx', '*.jks', '*.keystore', 'id_rsa*',
          'id_dsa*', 'id_ecdsa*', 'id_ed25519*', '.netrc', '.npmrc', '.pypirc', '.git-credentials', 'credentials',
          'credentials.*', 'secrets.*', 'auth.json', '*.tfvars', '*.kdbx')
PORTS = {'http': '80', 'https': '443', 'ssh': '22', 'git+ssh': '22', 'ssh+git': '22', 'git': '9418'}
HOST = r'(\[[0-9A-Fa-f:.%]+\]|[^/:@\[\]\s]+)(?::([0-9]+))?'
# Servers where a path is the same repository for every login, over HTTPS and SSH. "forges" in the rules adds more.
FORGES = ('github.com', 'gitlab.com', 'bitbucket.org', 'codeberg.org', 'git.sr.ht')
LFS = (b'version https://git-lfs.github.com/spec/', b'version https://hawser.github.com/spec/')
# An entry of "git worktree list". Before Git 2.36 it cannot separate names with NUL, so a line break is refused.
CHECKOUT = re.compile(r'worktree (/.*)\n(bare|HEAD [0-9a-f]+\n(?:detached|branch refs/.*))'
                      r'((?:\n(?!worktree|bare|HEAD|detached|branch)[a-z]+(?: .*)?)*)')
STRING = re.compile(rb'"[^"\\]*(?:\\.[^"\\]*)*"')
HARMLESS = ('*.example', '*.sample', '*.template', '*.pub')
LOCKS = []  # Of this run. Git gets them too, so a Git process that outlives this one still counts as running.


def raw(*args, index=None, ok=(0,), cwd=None, stdin=None):
    """Run git and return its bytes. Submodules are never followed: that could fetch from their remotes."""
    env = dict(os.environ, **({'GIT_INDEX_FILE': str(index)} if index else {}))
    done = subprocess.run(['git', '--no-optional-locks', '-c', 'core.quotePath=false', '-c', 'submodule.recurse=false',
                           '-c', 'fetch.recurseSubmodules=false', *map(str, args)], env=env, cwd=cwd,
                          input=(stdin or '').encode('utf-8', 'surrogateescape'), capture_output=True,
                          pass_fds=[lock.fileno() for lock in LOCKS])
    if done.returncode not in ok:
        raise Problem('git %s failed (exit %d): %s'
                      % (args[0], done.returncode, done.stderr.decode('utf-8', 'replace').strip()))
    return done.stdout


def git(*args, **options):
    return raw(*args, **options).decode('utf-8', 'surrogateescape')


def isolate():
    """Variables that point Git at another repository, index or object store would redirect every command here."""
    # Git translates even the reason of a lock. LC_ALL would also change how filters of the user read text.
    os.environ['LANGUAGE'] = 'C'
    plain = {name: value for name, value in os.environ.items() if not name.startswith('GIT_')}
    shown = subprocess.run(['git', '--version'], env=plain, capture_output=True, encoding='utf-8').stdout.strip()
    version = re.match(r'git version ([0-9]+)\.([0-9]+)', shown)
    if not version or (int(version[1]), int(version[2])) < (2, 31):  # The first with "git bundle create --stdin".
        raise Problem('Git 2.31 or later is needed; this is: %s' % (shown or 'unknown'))
    done = subprocess.run(['git', 'rev-parse', '--local-env-vars'], env=plain, capture_output=True, encoding='utf-8')
    if done.returncode:
        raise Problem('git rev-parse --local-env-vars failed: ' + done.stderr.strip())
    # GIT_PREFIX only says where an alias was started. GIT_CONFIG... holds ordinary settings.
    found = [name for name in done.stdout.split() + ['GIT_NAMESPACE']
             if name in os.environ and name != 'GIT_PREFIX' and not name.startswith('GIT_CONFIG')]
    if found:
        raise Problem('unset %s first: it points Git at another place' % ', '.join(found))
    # Also for the Git calls of the imported helpers: load nothing from a remote or an LFS server.
    os.environ.update(GIT_NO_LAZY_FETCH='1', GIT_LFS_SKIP_SMUDGE='1')


def some(paths):
    paths = [visible(path) for path in sorted(paths)]
    return ', '.join(paths[:20]) + (' and %d more' % (len(paths) - 20) if len(paths) > 20 else '')


# --- which repositories may be packed --------------------------------------

def config_path():
    return Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'agent-relay/repos.json'


def earlier(value, current):
    return type(value) is int and 0 < value < current


def load():
    """Work starts switched off: a repository can be listed there long before it is enabled."""
    path = config_path()
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {'format': RULES, 'scopes': {'personal': True, 'work': False}, 'repos': {}, 'hosts': {}, 'forges': []}
    except (ValueError, RecursionError) as error:
        raise Problem('cannot read %s: %s' % (path, error))
    if isinstance(value, dict) and earlier(value.get('format'), RULES):
        raise Problem('%s is from an earlier version, in which one name could stand for several repositories. Nothing '
                      'is allowed until you move it away as a backup (mv %s %s) and run allow again for each '
                      'repository. Then copy "hosts" and "forges" from the backup, and switch scopes on again'
                      % (path, shlex.quote(str(path)), shlex.quote(str(path) + '.old')))
    if (not isinstance(value, dict) or value.get('format') != RULES
            or not all(isinstance(value.get(key), dict) for key in ('repos', 'scopes', 'hosts'))
            or set(value['scopes']) != set(SCOPES)
            or not all(isinstance(on, bool) for on in value['scopes'].values())
            or not all(scope in SCOPES for scope in value['repos'].values())
            or not isinstance(value.setdefault('forges', []), list)
            or not all(isinstance(host, str) and re.fullmatch(HOST, host)
                       for host in [*value['hosts'].values(), *value['forges']])):
        raise Problem('%s has an unexpected shape; nothing is allowed until it is fixed' % path)
    return value


def store(value):
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle, temporary = tempfile.mkstemp(dir=path.parent)
    with os.fdopen(handle, 'w', encoding='utf-8') as stream:
        json.dump(value, stream, indent=2, sort_keys=True)
        stream.write('\n')
    os.replace(temporary, path)


def file_path(url):
    """The path in a file URL, as Git reads it, or None. Git ignores a host there, so such a URL is not taken."""
    path = unquote(url[len('file://'):], errors='surrogateescape')
    return path if url.startswith('file:///') and '\0' not in path else None


def identity(url, rules):
    """The same repository gets the same name on every device, and no two repositories share one.

    The hosts are this device's own names for SSH servers. They are looked up once, exactly as written.
    """
    standard = re.fullmatch(r'([a-z+]+)://(?:([^/]*)@)?%s/(.*)' % HOST.replace('[0-9]+', '[0-9]*'), url)
    short = None if '://' in url else (
        re.fullmatch(r'(?:([^/:\[]*)@)?(\[[^/\]]+\]|[^/:@\[\]]+):(?!:)(.+)', url))
    if standard and standard[1] in PORTS:
        scheme, login, host, port, path = standard.groups()
        # Git decodes these, but not HTTP, nor "host:path".
        path = '/' + (path if scheme.startswith('http') else unquote(path, errors='surrogateescape'))
    elif short:
        scheme, port, (login, host, path) = 'ssh', None, short.groups()
        inside = re.fullmatch(r'\[(?:([^\]]*)@)?([^\]:@]+)(?::([0-9]+))?\]', host)  # [login@host:port]:path
        if inside:
            login, host, port = inside[1] or login, inside[2], inside[3]
    elif file_path(url):
        return 'file:' + (file_path(url).rstrip('/') or '/')
    elif not re.match(r'[A-Za-z][A-Za-z0-9+.-]*:(//|:)', url):
        local = url
        if not os.path.isabs(url):
            # Git starts at the top of the checkout. In a bare repository there is none, and this fails.
            local = os.path.realpath(os.path.join(git('rev-parse', '--show-toplevel').rstrip('\n'), url))
        return 'file:' + (local.rstrip('/') or '/')
    else:
        raise Problem('this kind of remote URL is not supported')  # Not shown: it can hold a login.
    ssh = PORTS[scheme] == '22'
    known = rules['hosts'].get(host + (':' + port if port else '')) if ssh else None
    if known:
        host, port = re.fullmatch(HOST, known).groups()
    host = host.lower() + ('' if not port or port == PORTS[scheme] else ':' + port)
    # Only there, "x" and "x.git" are surely the same. Elsewhere they can be two folders.
    forge = host in FORGES or host in map(str.lower, rules['forges'])
    path = re.sub(r'(\.git)?/*$' if forge else '/+$', '', path)
    if forge:
        return '%s/%s' % (host, path.lstrip('/'))
    if not ssh:
        return '%s://%s%s' % (scheme, host, path)
    # Elsewhere, "host:x" is in the home folder of the login, and "host:/x" is not. Git takes "/~" for "~".
    path = path[1:] if path.startswith('/~') else path if path[:1] in ('/', '~') else '~/' + path
    owner = login.split(':')[0] + '@' if login and re.match('~(/|$)', path) else ''  # Never the password.
    return 'ssh://%s%s%s%s' % (owner, host, '' if path.startswith('/') else '/', path)


def this_repo(asked=None):
    """(name of the repository, its remote). It does not depend on the branch or on push settings."""
    remotes = [name for name in git('remote').split('\n') if name]
    if asked and asked not in remotes:
        raise Problem('no remote named %s' % asked)
    remote = asked or ('origin' if 'origin' in remotes else remotes[0] if len(remotes) == 1 else None)
    if not remote:
        raise Problem('no single remote identifies this repository; pass --remote NAME')
    return identity(git('remote', 'get-url', remote).rstrip('\n'), load()), remote


def permitted(repo):
    rules = load()
    scope = rules['repos'].get(repo)
    if scope is None:
        raise Problem('%s is not allowed; run: relay.py allow --scope personal|work' % repo)
    if not rules['scopes'][scope]:
        raise Problem('%s is listed as %s, and that scope is switched off on this device' % (repo, scope))
    return scope


def allow(args):
    repo, rules = this_repo(args.remote)[0], load()
    rules['repos'][repo] = args.scope
    store(rules)
    print('%s: %s (%s)' % (visible(repo), args.scope, 'on' if rules['scopes'][args.scope] else 'scope is off'))


def deny(args):
    repo, rules = this_repo(args.remote)[0], load()
    print('%s: %s' % (visible(repo), 'removed' if rules['repos'].pop(repo, None) else 'was not listed'))
    store(rules)


def scope(args):
    rules = load()
    rules['scopes'][args.scope] = args.state == 'on'
    store(rules)
    print('%s: %s' % (args.scope, args.state))


def status(args):
    rules = load()
    for name in SCOPES:
        print('%s: %s' % (name, 'on' if rules['scopes'][name] else 'off'))
        for repo in sorted(repo for repo, where in rules['repos'].items() if where == name):
            print('  ' + visible(repo))
    for name, host in sorted(rules['hosts'].items()):
        print('SSH host %s means %s' % (name, host))
    for host in sorted(rules['forges']):
        print('one name for HTTPS and SSH on %s' % host)


# --- pack ------------------------------------------------------------------

def looks_secret(path):
    name = path.rsplit('/', 1)[-1].lower()
    return any(fnmatch.fnmatch(name, rule) for rule in SECRET) and not any(fnmatch.fnmatch(name, r) for r in HARMLESS)


def complete_clone():
    """A partial clone lacks objects that Git would load from the remote when needed. A sparse one hides files."""
    if ('true' in git('config', '--type=bool', '--get-regexp', r'^remote\..*\.promisor$', ok=(0, 1)).split()
            or git('config', '--get', 'extensions.partialClone', ok=(0, 1)).strip()):
        raise Problem('this is a partial clone, which works only with its remote; use a full clone')
    # Git skips changes outside its patterns without a word. A new worktree would get the patterns too.
    if 'true' in git('config', '--type=bool', '--get-all', 'core.sparseCheckout', ok=(0, 1)).split():
        raise Problem('this is a sparse checkout, where changes can get lost; use a full clone, or first run '
                      'git sparse-checkout disable')


def worktrees():
    """[(path, its other lines)] of all checkouts; the first is the main one."""
    found = [CHECKOUT.fullmatch(entry) for entry in git('worktree', 'list', '--porcelain').split('\n\n')[:-1]]
    if not found or not all(found):
        raise Problem('cannot read the list of worktrees; does one have a line break in its path?')
    return [(entry[1], (entry[2] + entry[3]).split('\n')) for entry in found]


def refuse_inside(root):
    """A pack holds the whole conversation, so it must not lie where "git add" or another pack would collect it."""
    for folder in (root, *root.parents):
        if os.path.lexists(folder / '.git'):
            raise Problem('choose a folder outside every Git repository; this one is in %s' % folder)


def refuse_unfinished(top):
    """Stop at states that a plain commit cannot carry."""
    if git('ls-files', '--unmerged', cwd=top):
        raise Problem('a merge is unfinished here; resolve or abort it first')
    running = [name for name in ('MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD')
               if git('rev-parse', '--verify', '--quiet', name, ok=(0, 1), cwd=top)]
    for name in ('rebase-merge', 'rebase-apply', 'sequencer'):
        try:
            os.lstat(Path(top, git('rev-parse', '--git-path', name, cwd=top).rstrip('\n')))
            running.append(name)
        except FileNotFoundError:
            pass
    if running:
        raise Problem('a merge, rebase, cherry-pick or revert is unfinished here (%s); finish or abort it first'
                      % ', '.join(running))
    rows, dirty = iter(git('status', '--porcelain=v2', '-z', '--untracked-files=normal', '--ignore-submodules=none',
                           cwd=top).split('\0')), []
    for row in rows:
        if row[:2] in ('1 ', '2 '):
            fields = row.split(' ', 8 if row[0] == '1' else 9)
            if row[0] == '2':
                next(rows)  # The name before the rename.
            if fields[2].startswith('S') and fields[2] != 'S...':
                dirty.append(fields[-1])
    if dirty:
        raise Problem('submodules with changes cannot be packed: ' + some(dirty))


def changes(text):
    """(path, mode, status) per entry of raw diff output with -z. A merge has one mode and status per parent."""
    rows = text.split('\0')
    for at in range(0, len(rows) - 1, 2):
        parents = len(rows[at]) - len(rows[at].lstrip(':'))
        facts = rows[at].lstrip(':').split()
        yield rows[at + 1], facts[:parents + 1], facts[-1]


def refuse_secrets(paths):
    risky = {path for path in paths if looks_secret(path)}
    if risky:
        raise Problem('these files look like secrets, so nothing was packed: %s. Ignore them in Git, '
                      'or commit them yourself if they are harmless' % some(risky))


def hidden_edits(top):
    """Files that may have changed, but are marked so that Git does not look. Works on a copy of the index."""
    marked = {row[2:] for row in git('ls-files', '-v', '-z', cwd=top).split('\0')
              if row and (row[0].islower() or row[0] == 'S')}
    if not marked:
        return set()
    with tempfile.TemporaryDirectory() as folder:
        index = Path(folder) / 'index'
        shutil.copy2(Path(top, git('rev-parse', '--git-path', 'index', cwd=top).rstrip('\n')), index)
        for mark in ('--no-assume-unchanged', '--no-skip-worktree'):
            git('update-index', mark, '-z', '--stdin', index=index, cwd=top,
                stdin=''.join(path + '\0' for path in marked))
        return marked & set(git('diff-files', '-z', '--name-only', '--ignore-submodules=none',
                                index=index, cwd=top).split('\0'))


def snapshot(base, top):
    """Commit what is staged, and on top of it every other non-ignored change. Index, branch and files stay."""
    # Before "git add", which copies every file it meets into Git's own data.
    new, gone = (git('ls-files', '-z', *which, cwd=top).split('\0')
                 for which in (['--others', '--modified', '--exclude-standard'], ['--deleted']))
    refuse_secrets(set(new) - set(gone))
    with tempfile.TemporaryDirectory() as folder:
        real, trees = Path(top, git('rev-parse', '--git-path', 'index', cwd=top).rstrip('\n')), []
        for add in (False, True):
            index = Path(folder) / ('index%d' % add)
            if real.exists():
                # Keep the timestamp: Git compares it with each file's to spot an edit made right
                # after the index was written. A newer copy would silently drop such an edit.
                shutil.copy2(real, index)
            if add:
                git('add', '--all', '--', ':/', index=index, cwd=top)
            trees.append(git('write-tree', index=index, cwd=top).strip())
    layers = [list(changes(git('diff-tree', '-r', '-z', '--raw', '--no-renames', '--ignore-submodules=none', old, new,
                            cwd=top)))
              for old, new in ((base + '^{tree}', trees[0]), trees)]
    changed = layers[0] + layers[1]
    refuse_secrets(path for path, _, status in changed if status != 'D')
    nested = {path for path, modes, _ in changed if '160000' in modes}
    if nested:
        raise Problem('changed submodules or nested repositories cannot be packed: ' + some(nested))
    staged = git('commit-tree', trees[0], '-p', base, '-m', 'relay: staged work').strip()
    commit = git('commit-tree', trees[1], '-p', staged, '-m', 'relay: unfinished work').strip()
    return staged, commit, len({path for path, _, _ in changed})


def ignored_files(staged, commit, cwd):
    """Files added with "git add -N --force" arrive, but an ignore rule then hides them from Git."""
    rows = git('diff-tree', '-r', '-z', '--raw', '--no-renames', '--ignore-submodules=none', staged, commit, cwd=cwd)
    added = [path for path, _, status in changes(rows) if status == 'A']
    hidden = git('check-ignore', '--no-index', '-z', '--stdin', stdin='\0'.join(added), ok=(0, 1), cwd=cwd)
    return list(filter(None, hidden.split('\0')))


def warn_ignored(hidden):
    if hidden:
        print('WARNING: ignored files, which Git does not show after unpacking: ' + some(hidden))


def tracking(remote):
    """Commits known from exactly this remote, as arguments that exclude them."""
    prefix = 'refs/remotes/%s/' % remote
    # With remotes "a" and "a/b", refs/remotes/a/b/ belongs to the second.
    others = tuple('refs/remotes/%s/' % name for name in git('remote').split('\n') if name.startswith(remote + '/'))
    found = set()
    for line in git('for-each-ref', '--format=%(objectname) %(objecttype) %(refname)', prefix[:-1]).split('\n'):
        commit, kind, ref = line.split(' ', 2) if line else ('', '', '')
        if kind == 'commit' and ref.startswith(prefix) and not ref.startswith(others):
            found.add('^' + commit)
    return sorted(found)


def pointers(blobs):
    """Those blobs that only point to a file on a Git LFS server."""
    rows = git('cat-file', '--batch-check=%(objectname) %(objecttype) %(objectsize)',
               stdin='\n'.join(blobs)).split('\n')
    if any(row.endswith(' missing') for row in rows):
        raise Problem('this clone lacks objects of its own history')
    small = [row.split()[0] for row in rows if ' blob ' in row and int(row.split()[2]) < 1024]
    stream, found = io.BytesIO(raw('cat-file', '--batch', stdin='\n'.join(small))), set()
    for head in iter(stream.readline, b''):
        name, _, size = head.split()
        data = stream.read(int(size) + 1)
        if data.startswith(LFS) and b'\noid sha256:' in data:
            found.add(name.decode())
    return found


def lfs_files(commit, only=None):
    """Files of a commit whose content is on a Git LFS server; with only, just those blobs."""
    blobs = {}
    for row in filter(None, git('ls-tree', '-r', '-l', '-z', '--full-tree', commit).split('\0')):
        facts, path = row.split('\t', 1)
        _, kind, blob, size = facts.split()
        if kind == 'blob' and int(size) < 1024:
            blobs[path] = blob
    found = pointers(set(blobs.values())) if only is None else only
    return {path for path, blob in blobs.items() if blob in found}


def lfs_notice(commit):
    found = lfs_files(commit)
    if found:
        print('NOTE: a pack has only the Git LFS pointers of these files; run "git lfs pull" where they are needed. '
              'Whether the server still has them was not checked: ' + some(found))


def refuse_unpushed_lfs(commit, known):
    """The content of a new LFS file is on this device only, and not in Git."""
    rows = git('rev-list', '--objects', '--stdin', stdin='\n'.join([commit, *known])).split('\n')
    found = pointers([row.split(' ')[0] for row in rows if row])
    if found and known:  # The list above leaves out only what is in the newest known commits.
        older = git('rev-list', '--objects', '--stdin', stdin='\n'.join(name[1:] for name in known))
        found -= {row.split(' ')[0] for row in older.split('\n')}
    if found:
        names = lfs_files(commit, found) or {row.split(' ', 1)[1] for row in rows if row.split(' ')[0] in found}
        raise Problem('these Git LFS files are new or changed, and a pack cannot carry their content: %s. '
                      'Commit and push them first' % some(names))


def warn_commits(commits):
    """Committing such things is taken as your decision, but they should not travel unnoticed."""
    rows = list(changes(git('diff-tree', '--stdin', '--no-commit-id', '--root', '-r', '-c', '-z', '--raw',
                            '--no-renames', '--ignore-submodules=none', stdin='\n'.join(commits) + '\n')))
    found = {path for path, modes, _ in rows if modes[-1] != '000000' and looks_secret(path)}
    if found:
        print('WARNING: committed files in this pack look like secrets, also if a later commit deletes them: '
              + some(found))
    found = {path for path, modes, _ in rows if modes[-1] == '160000'}
    if found:
        print('WARNING: commits in this pack use other commits of these submodules, which are not in the pack. Push '
              'them from the submodules, or the other device cannot get them: ' + some(found))


def session_shape(harness, ident):
    """The names that files of a session have inside a pack."""
    return {'claude': r'session/(main\.jsonl|beside/(subagents/[^/]+\.jsonl?|tool-results/(?!\.{1,2}$)[^/]+))',
            'codex': r'session/[0-9]{4}/[0-9]{2}/[0-9]{2}/rollout-[^/]+-%s(_%s)?\.jsonl' % (ident, UUID.pattern)
            }[harness]


def session_files(harness, ident):
    """[(path inside the pack, source)] for exactly one session, from an allowlist, its folder of extras, and
    what else is in there."""
    if not UUID.fullmatch(ident):
        raise Problem('not a full session ID: %s' % ident)
    shown = next(path for name, path, _ in stores() if name == harness)
    folder, closed = Path(os.path.realpath(shown)), []
    found = [path for path in transcripts(harness, folder, closed)
             if session_id(harness, path) == ident and not path.is_symlink()]
    if closed and (harness == 'codex' or not found):
        raise Problem('cannot search %s, so files of the session could be missing' % ', '.join(sorted(closed)))
    if not found:
        raise Problem('no %s session has the ID %s' % (harness, ident))
    found.sort(key=lambda path: path.name)
    if len(found) > (1 if harness == 'claude' else len({path.name for path in found})):
        raise Problem('several copies of the %s session %s exist; keep one' % (harness, ident))
    if harness == 'codex':
        files = [('session/' + path.relative_to(folder).as_posix(), path) for path in found]
        odd = [str(path) for name, path in files if not re.fullmatch(session_shape(harness, ident), name)]
        if odd:
            raise Problem('Codex keeps sessions as %s/YYYY/MM/DD/rollout-TIME-ID.jsonl. Move these back first: %s'
                          % (folder, some(odd)))
        return files, [], []
    main, = found
    files, beside, left = [('session/main.jsonl', main)], main.with_suffix(''), []
    if beside.is_symlink():
        raise Problem('%s is a link to another place' % beside)
    if beside.is_dir():
        for rule in BESIDE:
            files += [('session/beside/' + path.relative_to(beside).as_posix(), path)
                      for path in sorted(beside.glob(rule)) if path.is_file() and not path.is_symlink()
                      and not path.parent.is_symlink()]
        taken = {path for _, path in files}
        for place, folders, names in os.walk(beside, onerror=lambda error: left.append(Path(error.filename))):
            left += [path for path in map(Path(place).joinpath, folders + names)
                     if path not in taken and (path.is_symlink() or not path.is_dir())]
    # The transcript can name this folder by either spelling.
    return files, sorted({str(beside), os.path.abspath(shown / beside.relative_to(folder))}), [
        path.relative_to(beside).as_posix() for path in left]


def check_links(folder, names):
    """A long Codex session continues in further files. Each names the file it builds on, and how much of it."""
    sizes = {UUID.findall(name)[-1]: (folder / name).stat().st_size for name in names}
    for name in names:
        try:
            with (folder / name).open('rb') as stream:
                link = (json.loads(stream.readline()).get('payload') or {}).get('history_base')
            if link is None:
                continue
            ident, end = link['thread_id'], link['end_byte_offset']
            if not isinstance(ident, str) or type(end) is not int or end < 0 or ident == UUID.findall(name)[-1]:
                raise ValueError('it does not say what it continues')
        except (ValueError, AttributeError, KeyError, TypeError, RecursionError) as error:
            raise Problem('%s: the first line is damaged (%s)' % (name, error))
        if ident not in sizes:
            raise Problem('the session builds on another one, which would be missing: ' + ident)
        if end > sizes[ident]:
            raise Problem('%s continues after byte %d of a file that has only %d' % (name, end, sizes[ident]))


def is_transcript(name):
    return name.endswith('.jsonl') and not name.startswith(RESULTS)


def state_folder():
    return Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state') / 'agent-relay'


# Which part of an installed session came with a pack. Written by unpack on this device, never read from a pack.

def origin_path(harness, ident):
    return state_folder() / ('%s-%s.json' % (harness, ident))


def origin(harness, ident, repo, top):
    """{file: {length, sha256}} of what unpack installed for exactly this worktree; {} if there is no such note."""
    try:
        note = json.loads(origin_path(harness, ident).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError):
        note = None
    expected = {'format': FORMAT, 'harness': harness, 'session': ident, 'repo': repo, 'worktree': os.path.realpath(top)}
    if not isinstance(note, dict) or not isinstance(note.get('files'), dict) \
            or {key: note.get(key) for key in expected} != expected:
        return {}
    return note['files']


def codex_folder(record, turn):
    """The folder that a Codex record names, or None. Program code in a call is not interpreted: for every command
    that ran, there is a record with the folder it really had."""
    data = record.get('payload')
    if not isinstance(data, dict):
        return None
    if record.get('type') in ('session_meta', 'turn_context'):
        return data.get('cwd')
    given, kind, item = None, data.get('type'), data.get('item')
    if kind == 'item_completed' and isinstance(item, dict) and item.get('type') == 'CommandExecution':
        place = item.get('cwd')
        return isinstance(place, str) and (file_path(place) or os.path.isabs(place) and place)  # False is an error.
    if kind == 'local_shell_call':
        given = data.get('action')
    elif kind in ('function_call', 'custom_tool_call') and data.get('name') in SHELL_TOOLS:
        try:
            given = json.loads(data.get('arguments', data.get('input')))
        except (TypeError, ValueError, RecursionError):
            pass  # Codex could not run that either.
    place = (given.get('workdir') or given.get('working_directory')) if isinstance(given, dict) else None
    return os.path.join(turn, place) if isinstance(place, str) else place


def check_session(harness, folder, names, top, imported):
    """Every folder the session worked in must be in this checkout: the pack holds the whole conversation."""
    root, known, inside, outside = {Path(os.path.realpath(top))}, {}, False, set()
    for name in filter(is_transcript, names):
        data, main = (folder / name).read_bytes(), not name.startswith('session/beside/')
        note, start, at, turn = imported.get(name), 0, 0, ''
        if isinstance(note, dict) and type(note.get('length')) is int and 0 < note['length'] <= len(data) \
                and hashlib.sha256(data[:note['length']]).hexdigest() == note.get('sha256'):
            start, inside = note['length'], inside or main
        for number, line in enumerate(data.split(b'\n'), 1):
            position, at = at, at + len(line) + 1
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except (ValueError, RecursionError):
                record = None
            if not isinstance(record, dict):
                raise Problem('line %d of %s is damaged; nothing was packed' % (number, name))
            place = record.get('cwd') if harness == 'claude' else codex_folder(record, turn)
            if record.get('type') in ('session_meta', 'turn_context') and isinstance(place, str):
                turn = place
            if place is None or position < start:
                continue
            if not isinstance(place, str):
                raise Problem('line %d of %s has no readable folder; nothing was packed' % (number, name))
            if place not in known:
                known[place] = belongs(place, root)
            if known[place]:
                inside = inside or main
            else:
                outside.add(place)
    if not inside:
        raise Problem('that session never worked in %s' % top)
    if outside:
        raise Problem('that session also worked outside %s, and a pack holds the whole conversation: %s'
                      % (top, some(outside)))


def copy(source, target, transcript):
    target.parent.mkdir(parents=True, exist_ok=True)
    data = source.read_bytes()
    if transcript and not data.endswith(b'\n'):
        end = data.rfind(b'\n') + 1
        try:
            whole = isinstance(json.loads(data[end:]), dict)
        except (ValueError, RecursionError):
            whole = False  # The agent is still writing the last record.
        # A whole one needs its line end: the resumed agent adds the next record right behind it.
        data = data + b'\n' if whole else data[:end]
    target.write_bytes(data)


# What a run makes for a short time is written down first, in a file that stays locked while the run lives. If the
# run is killed, the next one removes exactly that. Nothing is ever found by its name or age.

def folder_id(path):
    """Tells a folder from another one that has its name later, such as the empty one of a removed card."""
    info = os.stat(path)
    return [info.st_dev, info.st_ino]


def remove_temporary(record):
    """Remove the ref and the folder that a record names. Fails unless both are certainly gone."""
    where, ref, partial = record['git'], record['ref'], record['partial']
    if not os.path.isabs(where) or not ref.startswith(REF) or (partial is not None and not (
            os.path.isabs(partial) and os.path.basename(partial).startswith('.partial-'))):
        raise ValueError('it names something else')

    def drop_ref():
        found = git('for-each-ref', ref, cwd=where)
        if found:
            git('update-ref', '-d', ref, cwd=where)
        return found

    def drop_partial():
        with os.scandir(os.path.dirname(partial)) as entries:
            found = [entry for entry in entries if entry.name == os.path.basename(partial)]
        if found and (found[0].is_symlink() or not found[0].is_dir()):
            raise Problem('%s is not a folder' % partial)
        if found:
            shutil.rmtree(partial)
        return found
    kept, steps = [], [(where, record.get('git_id'), drop_ref)]
    if partial is not None:
        steps.append((os.path.dirname(partial), record.get('partial_id'), drop_partial))
    for folder, known, drop in steps:
        try:
            if known not in (None, folder_id(folder)):
                raise Problem('%s is not the same folder as before' % folder)
            if not drop() and known is None:
                raise Problem('nothing was found in %s, and an earlier version did not note which folder that was'
                              % folder)
        except (Problem, OSError) as error:
            kept.append(str(error))
    if kept:
        raise Problem('; '.join(kept))


def warn_kept(path, error):
    print('WARNING: what %s names was not completely removed; the next run tries again. If its place is gone for good, '
          'delete that file: %s' % (visible(str(path)), visible(str(error))))


@contextlib.contextmanager
def recorded(ref, partial=None):
    name = secrets.token_hex(8)
    path, early = (state_folder() / 'running' / (start + name + end) for start, end in (('', '.json'), ('.', '')))
    where = os.path.realpath(git('rev-parse', '--path-format=absolute', '--git-common-dir').rstrip('\n'))
    record = {'git': where, 'git_id': folder_id(where), 'ref': ref, 'partial': partial and str(partial),
              'partial_id': partial and folder_id(partial.parent)}
    write_new(early, json.dumps(record).encode(), [])
    with early.open('r+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        early.rename(path)  # Other runs see it only now, locked.
        LOCKS.append(lock)
        try:
            yield
        finally:
            try:
                remove_temporary(record)
                path.unlink()
            except (Problem, OSError) as error:
                warn_kept(path, error)
            LOCKS.remove(lock)


def clear_leftovers():
    folder = state_folder() / 'running'
    try:
        names = sorted(name for name in os.listdir(folder) if name.endswith('.json') and not name.startswith('.'))
    except FileNotFoundError:
        return
    for path in map(folder.joinpath, names):
        try:
            lock = path.open('r+')
        except FileNotFoundError:
            continue  # That run has just finished.
        with lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue  # That run is still working.
            if not os.fstat(lock.fileno()).st_nlink:
                continue  # It has just finished.
            try:
                remove_temporary(json.load(lock))
                path.unlink()
                print('removed the temporary files of a run that was killed')
            except (Problem, OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                warn_kept(path, error)


def digest(path):
    """A bundle can be larger than the memory of a phone."""
    found = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            found.update(block)
    return found.hexdigest()


def pack(args):
    clear_leftovers()
    complete_clone()
    repo, remote = this_repo(args.remote)
    allowed = permitted(repo)
    files, beside, left = session_files(args.harness, args.session)
    top = git('rev-parse', '--show-toplevel').rstrip('\n')
    base = commit_at('HEAD')
    if not base:
        raise Problem('this repository has no commit yet; make one first')
    refuse_unfinished(top)
    now = datetime.datetime.now(datetime.timezone.utc)
    ident = '%s-%s' % (now.strftime('%Y%m%d-%H%M%S'), secrets.token_hex(2))
    root = Path(args.to).expanduser().resolve()
    refuse_inside(root)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    # A hidden name until complete, so a half-written pack is never picked up.
    partial = root / ('.partial-%s-%s' % (ident, secrets.token_hex(4)))
    with recorded(REF + ident, partial):
        partial.mkdir(mode=0o700)
        for name, source in files:
            copy(source, partial / name, is_transcript(name))
        names = [name for name, _ in files]
        if args.harness == 'codex':
            check_links(partial, names)
        check_session(args.harness, partial, names, top, origin(args.harness, args.session, repo, top))
        hidden = hidden_edits(top)
        staged, commit, changed = snapshot(base, top)
        known = tracking(remote)
        refuse_unpushed_lfs(commit, known)
        without = [] if args.full_history else known
        commits = git('rev-list', '--stdin', stdin='\n'.join([commit, *without])).split()
        shallow = Path(top, git('rev-parse', '--git-path', 'shallow', cwd=top).rstrip('\n'))
        if shallow.exists() and set(shallow.read_text().split()) & set(commits):
            raise Problem('this shallow clone lacks history the pack needs; run git fetch --unshallow first')
        git('update-ref', REF + ident, commit, '0' * len(commit))
        try:
            git('bundle', 'create', '--quiet', partial / 'code.bundle', '--stdin',
                stdin='\n'.join([REF + ident, *without]) + '\n')
        finally:
            git('update-ref', '-d', REF + ident)
        listed = {path.relative_to(partial).as_posix(): digest(path)
                  for path in sorted(partial.rglob('*')) if path.is_file()}
        manifest = {'format': FORMAT, 'id': ident, 'repo': repo, 'scope': allowed, 'harness': args.harness,
                    'session': args.session, 'beside': beside, 'branch': branch(), 'base': base, 'staged': staged,
                    'commit': commit, 'saved': now.strftime(SAVED), 'files': listed}
        (partial / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
        for path in partial.rglob('*'):
            path.chmod(0o700 if path.is_dir() else 0o600)
        warn_commits(commits)
        if hidden:
            print('WARNING: changes to these files are not in the pack, because Git was told to overlook them '
                  '(assume-unchanged or skip-worktree): ' + some(hidden))
        warn_ignored(ignored_files(staged, commit, top))
        lfs_notice(commit)
        if left:
            print('NOTE: not packed, from the folder of the session: ' + some(left))
        if without:
            print('NOTE: commits already known from %s are not in the pack. If the other device cannot fetch them, for '
                  'example after a branch was deleted there, pack again with --full-history.' % remote)
        else:
            print('WARNING: the pack has the whole history of this branch, %d commit(s), readable to whoever gets it.'
                  % len(commits))
        partial.rename(root / ident)
    print('packed %s: %d uncommitted file(s), %d session file(s)\n%s' % (ident, changed, len(files), root / ident))


# --- unpack ----------------------------------------------------------------

def read_pack(folder):
    """A pack comes from elsewhere: check every name and byte before using any of it."""
    try:
        manifest = json.loads((folder / 'manifest.json').read_text(encoding='utf-8'))
        if earlier(manifest['format'], FORMAT):
            raise Problem('this pack is from an earlier version; pack the work again with this one')
        ident, saved = manifest['session'], datetime.datetime.strptime(manifest['saved'], SAVED)
        ok = (manifest['format'] == FORMAT and PACK.fullmatch(manifest['id']) and UUID.fullmatch(ident)
              and all(SHA.fullmatch(manifest[key]) for key in ('base', 'staged', 'commit'))
              and manifest['scope'] in SCOPES and manifest['harness'] in ('claude', 'codex')
              and saved.strftime(SAVED) == manifest['saved']
              and all(isinstance(manifest[key], str) for key in ('repo', 'branch'))
              and isinstance(manifest['files'], dict)
              and isinstance(manifest['beside'], list) and bool(manifest['beside']) == (manifest['harness'] == 'claude')
              and all(os.path.normpath(path) == path and path.startswith('/') and path.endswith('/' + ident)
                      for path in manifest['beside']))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
        raise Problem('not a readable pack: %s (%s: %s)' % (folder, type(error).__name__, error))
    if not ok:
        raise Problem('not a pack this version understands: %s' % folder)
    shape = session_shape(manifest['harness'], ident)
    for path in folder.rglob('*'):
        name = path.relative_to(folder).as_posix()
        if path.is_symlink() or (not path.is_dir() and name != 'manifest.json' and name not in manifest['files']):
            raise Problem('unexpected entry in the pack: %s' % name)
    names = [name for name in manifest['files'] if name != 'code.bundle']
    mains = [name for name in names if not name.startswith('session/beside/')]
    if 'code.bundle' not in manifest['files'] or not mains or not all(re.fullmatch(shape, name) for name in names):
        raise Problem('the pack lists files it should not have, or lacks some')
    for name, expected in manifest['files'].items():
        path = folder / name
        if not path.is_file() or digest(path) != expected:
            raise Problem('the pack is damaged: %s' % name)
    if manifest['harness'] == 'codex':
        check_links(folder, names)
    return manifest, saved


def moved(data, beside, new_place, results):
    """Claude Code names its saved tool results by full path. Change only those that are in the pack."""
    path = re.compile(r'(?<![A-Za-z0-9_.-])(?:%s)/tool-results/(%s)(?![A-Za-z0-9_-]|\.[A-Za-z0-9])' % (
        '|'.join(map(re.escape, beside)), '|'.join(map(re.escape, sorted(results, key=len, reverse=True)))))

    def token(found):
        if b'tool-results' not in found[0] and b'\\u' not in found[0]:
            return found[0]
        old = json.loads(found[0])
        if not any(start + '/tool-results/' in old for start in beside):
            return found[0]  # Much faster than the pattern, and true for nearly every text.
        new = path.sub(lambda match: '%s/tool-results/%s' % (new_place, results[match[1]]), old)
        return found[0] if new == old else json.dumps(new).encode()
    return STRING.sub(token, data)


def write_new(path, data, undo):
    """Create a file and its missing folders. Each is noted for undo as soon as it exists."""
    missing = [folder for folder in (path.parent, *path.parent.parents) if not folder.exists()]
    for folder in reversed(missing):
        folder.mkdir(mode=0o700)
        undo.append(folder.rmdir)
    with open(path, 'xb', opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
        undo.append(path.unlink)
        stream.write(data)


def project_name(worktree):
    """The folder in which Claude Code looks for the sessions of a checkout."""
    # It counts in UTF-16, where an emoji is two characters.
    name = ''.join(char if re.match('[A-Za-z0-9]', char) else '-' * (1 + (ord(char) > 0xffff))
                   for char in str(worktree))
    if len(name) > 200:
        raise Problem('the new worktree would have such a long path that Claude Code cannot find the session there; '
                      'unpack in a clone with a shorter path: %s' % worktree)
    return name


def place(folder, manifest, worktree, undo):
    """Install the session under new IDs, so it can never collide with the original."""
    old, harness = manifest['session'], manifest['harness']
    names = [name for name in manifest['files'] if name != 'code.bundle']
    # The files of a Codex session refer to each other by ID and position, so the length must stay the same.
    fresh = {ident: ident[:-12] + secrets.token_hex(6)
             for ident in {old}.union(*(UUID.findall(name) for name in names if harness == 'codex'))}

    def renamed(text):
        return UUID.sub(lambda found: fresh.get(found[0], found[0]), text)
    new, notes, results = fresh[old], {}, {}
    store_folder = next(path for name, path, _ in stores() if name == harness)
    if harness == 'claude':
        project = store_folder / project_name(worktree)
        results = {Path(name).name: renamed(Path(name).name) for name in names if name.startswith(RESULTS)}
    for name in names:
        data = (folder / name).read_bytes()
        if harness == 'codex':
            target = store_folder / renamed(name[len('session/'):])
        else:
            target = project / (new + '.jsonl' if name == 'session/main.jsonl' else
                                new + '/' + renamed(name[len('session/beside/'):]))
        if not name.startswith(RESULTS):
            data = moved(data, manifest['beside'], project / new, results) if results else data
            for ident in fresh:
                data = data.replace(ident.encode(), fresh[ident].encode())
        write_new(target, data, undo)
        notes[renamed(name)] = {'length': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
    # Lets this worktree be packed again, although the conversation so far names folders of the other device.
    note = {'format': FORMAT, 'harness': harness, 'session': new, 'repo': manifest['repo'],
            'worktree': os.path.realpath(worktree), 'files': notes}
    write_new(origin_path(harness, new), (json.dumps(note, indent=2) + '\n').encode(), undo)
    return new


def main_checkout():
    """The folder beside which the new worktree goes. Never one inside Git's own data."""
    if git('rev-parse', '--show-superproject-working-tree').strip():
        raise Problem('this is a submodule; unpack in a separate clone of it')
    path, facts = worktrees()[0]
    top = Path(path)
    here = [os.path.realpath(git('rev-parse', name).rstrip('\n')) for name in ('--git-dir', '--git-common-dir')]
    if facts != ['bare']:
        if here[0] == here[1]:
            top = Path(git('rev-parse', '--show-toplevel').rstrip('\n'))  # The list can name a separate Git folder.
        elif os.path.realpath(git('rev-parse', '--show-toplevel', ok=(0, 128), cwd=top).rstrip('\n') or '/') \
                != os.path.realpath(top):
            raise Problem('cannot tell where the main checkout is; unpack in a separate clone')
    parent = Path(os.path.realpath(top.parent))
    if Path(here[1]) in (parent, *parent.parents):
        raise Problem('the new worktree would be inside Git\'s own folder; unpack in a separate clone')
    return top


def taken(worktree, name):
    if os.path.lexists(worktree) or git('for-each-ref', 'refs/heads/' + name) or str(worktree) in dict(worktrees()):
        raise Problem('already unpacked: %s. To unpack it again, first remove that worktree and the branch %s with Git'
                      % (worktree, name))


def claim(worktree, name, commit):
    """Two runs can come this far with the same pack. Git lets only one of them make the branch."""
    try:
        git('update-ref', 'refs/heads/' + name, commit, '0' * len(commit))
    except Problem:
        taken(worktree, name)
        raise


def release(worktree, name, commits, started):
    """Undo claim() and, if it was started, "git worktree add". Only what is certainly from this run."""
    ref = 'refs/heads/' + name
    at = git('rev-parse', '--verify', '--quiet', ref, ok=(0, 1)).strip()
    if at and at not in commits:
        raise Problem('the branch %s has other commits' % name)
    facts = dict(worktrees()).get(str(worktree)) if started else None
    if facts:
        # Git locks a new worktree until it is complete. One that was stopped very early has no branch yet.
        lock = [fact for fact in facts if fact.split(' ')[0] == 'locked']
        halfway = lock == ['locked initializing']
        early = halfway and facts[:2] == ['HEAD ' + '0' * len(commits[0]), 'detached']
        if 'branch ' + ref not in facts and not early:
            raise Problem('the worktree at %s is not from this run' % worktree)
        if lock and not halfway:
            raise Problem('the worktree at %s was locked meanwhile' % worktree)
        git('worktree', 'remove', '--force', *(['--force'] if halfway else []), worktree)
    elif started and os.path.lexists(worktree):
        os.rmdir(worktree)  # Works only when it is empty.
    if at:
        git('update-ref', '-d', ref, at)


def unpack(args):
    clear_leftovers()
    complete_clone()
    folder = Path(args.pack).expanduser().resolve()
    manifest, saved = read_pack(folder)
    repo, _ = this_repo(args.remote)
    if manifest['repo'] != repo:
        raise Problem('this pack is for %s, but this repository is %s. If both are the same, list an SSH alias '
                      'under "hosts", or a server like GitHub under "forges", in %s'
                      % (manifest['repo'], repo, config_path()))
    allowed = permitted(repo)
    if manifest['scope'] != allowed:
        raise Problem('this pack was made as %s, but %s is listed as %s on this device. Run allow with the right scope '
                      'on the device that is wrong; if that is the other one, pack again there'
                      % (manifest['scope'], repo, allowed))
    ident, top = manifest['id'], main_checkout()
    worktree, name = top.parent / ('%s-relay-%s' % (top.name, ident)), 'relay-' + ident
    taken(worktree, name)
    if manifest['harness'] == 'claude':
        project_name(worktree)  # Fails for a path that is too long.
    bundle, ref, undo = folder / 'code.bundle', '%sincoming-%s-%s' % (REF, ident, secrets.token_hex(4)), []
    base, staged, commit = chain = [manifest[key] for key in ('base', 'staged', 'commit')]
    try:
        git('bundle', 'verify', '--quiet', bundle)
    except Problem as error:
        raise Problem('this clone lacks commits the pack builds on; run git fetch, then retry. If they are gone from '
                      'the remote, pack again with --full-history (%s)' % error)
    try:
        with recorded(ref):
            git('fetch', '--quiet', '--no-tags', '--no-write-fetch-head', '--no-recurse-submodules',
                '--no-auto-maintenance', bundle, '%s:%s' % (REF + ident, ref))
            if (git('rev-parse', ref).strip() != commit or git('rev-list', '--parents', '--max-count=2', commit).split()
                    != [commit, staged, staged, base]):
                raise Problem('the code in the pack does not match its manifest')
            lfs_notice(commit)
            claim(worktree, name, commit)
            undo.append(lambda: release(worktree, name, chain, started=False))
            if os.path.lexists(worktree) or str(worktree) in dict(worktrees()):
                raise Problem('something else was made at %s meanwhile' % worktree)
            undo[-1] = lambda: release(worktree, name, chain, started=True)
            git('worktree', 'add', '--quiet', worktree, name)
            # Back to the original commit: first the index as it was, then the branch. The files stay.
            git('reset', '--quiet', '--mixed', staged, cwd=worktree)
            git('reset', '--quiet', '--soft', base, cwd=worktree)
            hidden = ignored_files(staged, commit, worktree)
            new = place(folder, manifest, worktree, undo)
    except BaseException as error:
        left = []
        for step in reversed(undo):
            try:
                step()
            except (Problem, OSError) as problem:
                left.append(str(problem))
        if left:
            raise Problem('%s\nCleaning up failed too: %s\nLook at what is there, and whether something still works '
                          'in it:\n  git worktree list --porcelain\nThen remove what is left of this pack:\n'
                          '  git worktree remove --force %s\n  git branch -D %s\nIf the list says "locked '
                          'initializing" for it, --force is needed twice.'
                          % (error, '; '.join(left), shlex.quote(str(worktree)), name))
        raise
    age = datetime.datetime.now(datetime.timezone.utc) - saved.replace(tzinfo=datetime.timezone.utc)
    warn_ignored(hidden)
    print('unpacked %s, saved %d minute(s) ago on branch %s'
          % (ident, age.total_seconds() // 60, one_line(manifest['branch']) or '(detached)'))
    print('Not included: work after that time, ignored files, running processes and pending approvals.')
    where = shlex.quote(str(worktree))
    print('Continue with:\n  ' + ('cd %s && claude --resume %s' % (where, new) if manifest['harness'] == 'claude'
                                  else 'codex resume -C %s %s' % (where, new)))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    commands = parser.add_subparsers(dest='command', required=True)
    for run, text in ((allow, 'let this repository be packed and unpacked here'), (deny, 'stop allowing it')):
        sub = commands.add_parser(run.__name__, help=text)
        sub.add_argument('--remote')
        sub.set_defaults(run=run)
        if run is allow:
            sub.add_argument('--scope', required=True, choices=SCOPES)
    sub = commands.add_parser('scope', help='switch a whole scope on or off on this device')
    sub.add_argument('scope', choices=SCOPES)
    sub.add_argument('state', choices=('on', 'off'))
    sub.set_defaults(run=scope)
    commands.add_parser('status', help='show what is allowed on this device').set_defaults(run=status)
    sub = commands.add_parser('pack', help='pack unfinished work and one session')
    sub.add_argument('--harness', required=True, choices=('claude', 'codex'))
    sub.add_argument('--session', required=True)
    sub.add_argument('--to', required=True, metavar='FOLDER')
    sub.add_argument('--remote')
    sub.add_argument('--full-history', action='store_true',
                     help='also pack the commits the remote is believed to have')
    sub.set_defaults(run=pack)
    sub = commands.add_parser('unpack', help='open a pack in a new worktree')
    sub.add_argument('pack')
    sub.add_argument('--remote')
    sub.set_defaults(run=unpack)
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding='utf-8', errors='backslashreplace')
    try:
        isolate()
        args.run(args)
    except (Problem, OSError) as error:
        print('relay: ' + '\n'.join(map(visible, str(error).split('\n'))), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
