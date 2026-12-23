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
import datetime
import fnmatch
import hashlib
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

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills/handoff'))
from handoff import Problem, branch, commit_at, pick_remote  # noqa: E402
from recover import Session, belongs, session_id, stores, transcripts  # noqa: E402

FORMAT = 1
SCOPES = ('personal', 'work')
REF = 'refs/relay/'
PACK = re.compile(r'[0-9]{8}-[0-9]{6}-[0-9a-f]{4}')
UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
SHA = re.compile(r'[0-9a-f]{40}([0-9a-f]{24})?')
# The only files taken from the folder beside a Claude Code transcript.
BESIDE = ('subagents/*.jsonl', 'subagents/*.json', 'tool-results/*.txt')
SECRET = ('.env', '.env.*', '*.env', '*.pem', '*.key', '*.p12', '*.pfx', '*.jks', '*.keystore', 'id_rsa*', 'id_dsa*',
          'id_ecdsa*', 'id_ed25519*', '.netrc', '.npmrc', '.pypirc', '.git-credentials', 'credentials', 'credentials.*',
          'secrets.*', 'auth.json', '*.tfvars', '*.kdbx')
HARMLESS = ('*.example', '*.sample', '*.template', '*.pub')


def git(*args, index=None, ok=(0,), cwd=None):
    env = dict(os.environ, **({'GIT_INDEX_FILE': str(index)} if index else {}))
    done = subprocess.run(['git', '-c', 'core.quotePath=false', *map(str, args)], stdin=subprocess.DEVNULL, env=env,
                          cwd=cwd, capture_output=True, encoding='utf-8', errors='surrogateescape')
    if done.returncode not in ok:
        raise Problem('git %s failed (exit %d): %s' % (args[0], done.returncode, done.stderr.strip()))
    return done.stdout


# --- which repositories may be packed --------------------------------------

def config_path():
    return Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'agent-relay/repos.json'


def load():
    """Work starts switched off: a repository can be listed there long before it is enabled."""
    try:
        value = json.loads(config_path().read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {'format': FORMAT, 'scopes': {'personal': True, 'work': False}, 'repos': {}}
    except ValueError as error:
        raise Problem('cannot read %s: %s' % (config_path(), error))
    if (not isinstance(value, dict) or value.get('format') != FORMAT or not isinstance(value.get('repos'), dict)
            or set(value.get('scopes') or ()) != set(SCOPES)
            or not all(isinstance(on, bool) for on in value['scopes'].values())
            or not all(scope in SCOPES for scope in value['repos'].values())):
        raise Problem('%s has an unexpected shape; nothing is allowed until it is fixed' % config_path())
    return value


def store(value):
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle, temporary = tempfile.mkstemp(dir=path.parent)
    with os.fdopen(handle, 'w', encoding='utf-8') as stream:
        json.dump(value, stream, indent=2, sort_keys=True)
        stream.write('\n')
    os.replace(temporary, path)


def identity(url):
    """The same repository gets the same name on every device; logins in the URL are dropped."""
    match = re.fullmatch(r'(?:https?|ssh|git)://(?:[^@/]*@)?([^/:]+)(?::[0-9]+)?/(.+)', url) \
        or re.fullmatch(r'(?:[^@/]+@)?([^/:]+):(?!/)(.+)', url)
    place = '%s/%s' % (match[1].lower(), match[2]) if match else 'file:' + url
    return re.sub(r'(\.git)?/*$', '', place)


def this_repo(remote=None):
    name = pick_remote(remote, sending=False)  # It only names the repository; nothing is sent there.
    if not name:
        raise Problem('no single remote identifies this repository; pass --remote NAME')
    return identity(git('remote', 'get-url', name).strip())


def permitted(repo):
    rules = load()
    scope = rules['repos'].get(repo)
    if scope is None:
        raise Problem('%s is not allowed; run: relay.py allow --scope personal|work' % repo)
    if not rules['scopes'][scope]:
        raise Problem('%s is listed as %s, and that scope is switched off on this device' % (repo, scope))
    return scope


def allow(args):
    repo, rules = this_repo(args.remote), load()
    rules['repos'][repo] = args.scope
    store(rules)
    print('%s: %s (%s)' % (repo, args.scope, 'on' if rules['scopes'][args.scope] else 'scope is off'))


def deny(args):
    repo, rules = this_repo(args.remote), load()
    print('%s: %s' % (repo, 'removed' if rules['repos'].pop(repo, None) else 'was not listed'))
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
            print('  ' + repo)


# --- pack ------------------------------------------------------------------

def looks_secret(path):
    name = path.rsplit('/', 1)[-1].lower()
    return any(fnmatch.fnmatch(name, rule) for rule in SECRET) and not any(fnmatch.fnmatch(name, r) for r in HARMLESS)


def snapshot(base):
    """Commit HEAD plus every non-ignored change, without touching the index, branch or files."""
    if git('ls-files', '--unmerged'):
        raise Problem('a merge is unfinished here; resolve or abort it first')
    top = git('rev-parse', '--show-toplevel').rstrip('\n')
    with tempfile.TemporaryDirectory() as folder:
        index = Path(folder) / 'index'
        real = Path(top, git('rev-parse', '--git-path', 'index', cwd=top).rstrip('\n'))
        if real.exists():
            # Keep the timestamp: Git compares it with each file's to spot an edit made right
            # after the index was written. A newer copy would silently drop such an edit.
            shutil.copy2(real, index)
        git('add', '--all', '--', ':/', index=index, cwd=top)
        rows = git('diff-index', '--cached', '--raw', '--no-renames', '-z', base, index=index, cwd=top).split('\0')
        changed = [(rows[at].split(), rows[at + 1]) for at in range(0, len(rows) - 1, 2)]
        risky = [path for facts, path in changed if facts[4] != 'D' and looks_secret(path)]
        if risky:
            raise Problem('these files look like secrets, so nothing was packed: %s. Ignore them in Git, '
                          'or commit them yourself if they are harmless' % ', '.join(sorted(risky)))
        nested = [path for facts, path in changed if facts[1] == '160000']
        if nested:
            raise Problem('changed submodules or nested repositories cannot be packed: ' + ', '.join(sorted(nested)))
        tree = git('write-tree', index=index, cwd=top).strip()
    return git('commit-tree', tree, '-p', base, '-m', 'relay: unfinished work').strip(), len(changed)


def session_files(harness, ident):
    """The transcripts of exactly one session, and [(path inside the pack, source)] from an allowlist."""
    if not UUID.fullmatch(ident):
        raise Problem('not a full session ID: %s' % ident)
    folder = next(Path(os.path.realpath(path)) for name, path, _ in stores() if name == harness)
    closed = []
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
        # A long session continues in further files. Each names the file it builds on, and how much of it.
        missing = {base(path) for path in found} - {None} - {UUID.findall(path.name)[-1] for path in found}
        if missing:
            raise Problem('the session builds on another one, which would be missing: ' + ', '.join(sorted(missing)))
        return found, [('session/' + path.relative_to(folder).as_posix(), path) for path in found]
    main, = found
    files = [('session/main.jsonl', main)]
    beside = main.with_suffix('')
    if beside.is_dir():
        for rule in BESIDE:
            files += [('session/beside/' + path.relative_to(beside).as_posix(), path)
                      for path in sorted(beside.glob(rule)) if path.is_file() and not path.is_symlink()
                      and not path.parent.is_symlink()]
    return found, files


def base(path):
    """The ID of the file that a Codex transcript continues, or None."""
    with path.open(encoding='utf-8', errors='replace') as stream:
        try:
            return json.loads(stream.readline())['payload']['history_base']['thread_id']
        except (ValueError, KeyError, TypeError):
            return None


def copy(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    data = source.read_bytes()
    if source.suffix == '.jsonl' and not data.endswith(b'\n'):
        data = data[:data.rfind(b'\n') + 1]  # The agent is still writing the last record.
    target.write_bytes(data)


def pack(args):
    repo = this_repo(args.remote)
    allowed = permitted(repo)
    transcript, files = session_files(args.harness, args.session)
    top = git('rev-parse', '--show-toplevel').rstrip('\n')
    # Only this checkout: the unfinished work of another one would not be in the pack.
    if not any(belongs(folder, {Path(os.path.realpath(top))}) for folder in Session(args.harness, transcript).folders):
        raise Problem('that session never worked in %s' % top)
    base = commit_at('HEAD')
    if not base:
        raise Problem('this repository has no commit yet; make one first')
    commit, changed = snapshot(base)
    now = datetime.datetime.now(datetime.timezone.utc)
    ident = '%s-%s' % (now.strftime('%Y%m%d-%H%M%S'), secrets.token_hex(2))
    root = Path(args.to).expanduser().resolve()
    if root == Path(top) or Path(top) in root.parents:
        raise Problem('choose a folder outside the repository')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    # A hidden name until complete, so a half-written pack is never picked up.
    partial = Path(tempfile.mkdtemp(prefix='.partial-', dir=root))
    try:
        git('update-ref', REF + ident, commit, '0' * len(commit))
        try:
            git('bundle', 'create', partial / 'code.bundle', REF + ident, '--not', '--remotes')
        finally:
            git('update-ref', '-d', REF + ident)
        for name, source in files:
            copy(source, partial / name)
        listed = {path.relative_to(partial).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                  for path in sorted(partial.rglob('*')) if path.is_file()}
        manifest = {'format': FORMAT, 'id': ident, 'repo': repo, 'scope': allowed, 'harness': args.harness,
                    'session': args.session, 'branch': branch(), 'base': base, 'commit': commit,
                    'saved': now.strftime('%Y-%m-%dT%H:%M:%SZ'), 'files': listed}
        (partial / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
        for path in partial.rglob('*'):
            path.chmod(0o700 if path.is_dir() else 0o600)
        partial.rename(root / ident)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    print('packed %s: %d uncommitted file(s), %d session file(s)\n%s' % (ident, changed, len(files), root / ident))


# --- unpack ----------------------------------------------------------------

def read_pack(folder):
    """A pack comes from elsewhere: check every name and byte before using any of it."""
    try:
        manifest = json.loads((folder / 'manifest.json').read_text(encoding='utf-8'))
        ok = (manifest['format'] == FORMAT and PACK.fullmatch(manifest['id']) and UUID.fullmatch(manifest['session'])
              and SHA.fullmatch(manifest['base']) and SHA.fullmatch(manifest['commit'])
              and manifest['harness'] in ('claude', 'codex') and isinstance(manifest['repo'], str)
              and isinstance(manifest['files'], dict))
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise Problem('not a readable pack: %s (%s)' % (folder, error))
    if not ok:
        raise Problem('not a pack this version understands: %s' % folder)
    ident = manifest['session']
    shape = {'claude': r'session/(main\.jsonl|beside/(subagents/[^/]+\.jsonl?|tool-results/[^/]+\.txt))',
             'codex': r'session/[0-9]{4}/[0-9]{2}/[0-9]{2}/rollout-[^/]+-%s(_%s)?\.jsonl' % (ident, UUID.pattern)
             }[manifest['harness']]
    for path in folder.rglob('*'):
        name = path.relative_to(folder).as_posix()
        if path.is_symlink() or (path.is_file() and name != 'manifest.json' and name not in manifest['files']):
            raise Problem('unexpected entry in the pack: %s' % name)
    names = [name for name in manifest['files'] if name != 'code.bundle']
    mains = [name for name in names if not name.startswith('session/beside/')]
    if 'code.bundle' not in manifest['files'] or not mains or not all(re.fullmatch(shape, name) for name in names):
        raise Problem('the pack lists files it should not have, or lacks some')
    for name, digest in manifest['files'].items():
        path = folder / name
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise Problem('the pack is damaged: %s' % name)
    return manifest


def place(folder, manifest, worktree):
    """Install the session under new IDs, so it can never collide with the original."""
    old = manifest['session']
    names = [name for name in manifest['files'] if name != 'code.bundle']
    # The files of a Codex session refer to each other by ID and position, so the length must stay the same.
    fresh = {ident: ident[:-12] + secrets.token_hex(6)
             for ident in {old}.union(*(UUID.findall(name) for name in names if manifest['harness'] == 'codex'))}

    def renamed(text):
        return UUID.sub(lambda found: fresh.get(found[0], found[0]), text)
    new = fresh[old]
    store_folder = next(path for name, path, _ in stores() if name == manifest['harness'])
    if manifest['harness'] == 'claude':
        project = store_folder / re.sub('[^A-Za-z0-9]', '-', str(worktree))
        targets = {name: project / (new + '.jsonl') if name == 'session/main.jsonl' else
                   project / new / renamed(name[len('session/beside/'):]) for name in names}
    else:
        targets = {name: store_folder / renamed(name[len('session/'):]) for name in names}
    for name, target in targets.items():
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(target, 'xb', opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
            data = (folder / name).read_bytes()
            for ident in fresh:
                data = data.replace(ident.encode(), fresh[ident].encode())
            stream.write(data)
    return new


def unpack(args):
    folder = Path(args.pack).expanduser().resolve()
    manifest = read_pack(folder)
    repo = this_repo(args.remote)
    if manifest['repo'] != repo:
        raise Problem('this pack is for %s, but this repository is %s' % (manifest['repo'], repo))
    permitted(repo)
    ident, ref = manifest['id'], REF + manifest['id']
    # The main checkout names the folder, also when run from a linked worktree.
    top = Path(git('worktree', 'list', '--porcelain').split('\n', 1)[0][len('worktree '):])
    worktree, name = top.parent / ('%s-relay-%s' % (top.name, ident)), 'relay-' + ident
    if worktree.exists() or git('for-each-ref', 'refs/heads/' + name):
        raise Problem('already unpacked: %s' % worktree)
    bundle = folder / 'code.bundle'
    try:
        git('bundle', 'verify', '--quiet', bundle)
    except Problem as error:
        raise Problem('this clone lacks commits the pack builds on; run git fetch, then retry (%s)' % error)
    git('fetch', '--quiet', '--no-tags', '--no-write-fetch-head', bundle, '%s:%s' % (ref, ref))
    try:
        commit = git('rev-parse', ref).strip()
        if commit != manifest['commit'] or git('rev-parse', ref + '^').strip() != manifest['base']:
            raise Problem('the code in the pack does not match its manifest')
        git('worktree', 'add', '--quiet', '-b', name, worktree, commit)
        # Back to the original commit, leaving the unfinished work uncommitted as it was.
        git('reset', '--quiet', manifest['base'], cwd=worktree)
    finally:
        git('update-ref', '-d', ref)
    new = place(folder, manifest, worktree)
    age = time.time() - datetime.datetime.strptime(manifest['saved'] + '+0000', '%Y-%m-%dT%H:%M:%SZ%z').timestamp()
    print('unpacked %s, saved %d minute(s) ago on branch %s' % (ident, age // 60, manifest['branch'] or '(detached)'))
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
    sub.set_defaults(run=pack)
    sub = commands.add_parser('unpack', help='open a pack in a new worktree')
    sub.add_argument('pack')
    sub.add_argument('--remote')
    sub.set_defaults(run=unpack)
    args = parser.parse_args(argv)
    try:
        args.run(args)
    except (Problem, OSError) as error:
        print('relay: %s' % error, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
