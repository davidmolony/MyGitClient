#!/usr/bin/env python3
"""gitgraph: a small local git client that runs in a browser window.

    python gitgraph.py [repo] [--no-window] [--stay] [--port=N]

Every action runs the system git (whatever `git` is on PATH) and is shown
verbatim in the page's terminal pane.
"""
import concurrent.futures
import hashlib
import http.server
import importlib.util
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
CONF = os.path.join(os.path.expanduser('~'), '.gitgraph.json')
TOKEN = secrets.token_hex(16)
NO_WINDOW = 0x08000000 if os.name == 'nt' else 0
NET_TIMEOUT = 300
LOCAL_TIMEOUT = 60
HASH = re.compile(r'^[0-9a-f]{40}([0-9a-f]{24})?$')


def make_env(read):
    e = dict(os.environ)
    e.update(GIT_TERMINAL_PROMPT='0', GIT_EDITOR='true', GIT_MERGE_AUTOEDIT='no', GIT_PAGER='cat',
             GIT_LITERAL_PATHSPECS='1', GIT_CONFIG_COUNT='2',
             GIT_CONFIG_KEY_0='core.quotepath', GIT_CONFIG_VALUE_0='false',
             GIT_CONFIG_KEY_1='color.ui', GIT_CONFIG_VALUE_1='false')
    if read:
        e['GIT_OPTIONAL_LOCKS'] = '0'
    return e


ENV_READ = make_env(True)
ENV_RUN = make_env(False)
ENV_CHECK = {k: v for k, v in ENV_READ.items() if k != 'GIT_LITERAL_PATHSPECS'}
ENV_TYPED = {k: v for k, v in ENV_RUN.items() if k != 'GIT_LITERAL_PATHSPECS'}


class Bad(Exception):
    pass


class CmdLog:
    def __init__(self):
        self.items, self.seq, self.lock = [], 0, threading.Lock()

    def add(self, **e):
        with self.lock:
            self.seq += 1
            e['id'] = e['seq'] = self.seq
            self.items.append(e)
            del self.items[:-500]
            return e

    def update(self, e, **kw):
        with self.lock:
            self.seq += 1
            e.update(kw)
            e['seq'] = self.seq

    def since(self, seq):
        with self.lock:
            return self.seq, [dict(e) for e in self.items if e['seq'] > seq]


LOG = CmdLog()
WRITE = threading.Lock()
POOL = concurrent.futures.ThreadPoolExecutor(8)
KNOWN = set()
LAST_REQUEST = time.time()
BYE_AT = None


def shown(argv):
    def q(a):
        if a and not re.search(r'[\s"\'`$&|;<>(){}*?#^%!,@]', a):
            return a
        return '"' + a.replace('"', '\\"') + '"'
    return ' '.join(q(a) for a in argv)


class Res:
    def __init__(self, code, out, err, cmd):
        self.code, self.out, self.err, self.cmd = code, out, err, cmd

    def d(self):
        return {'cmd': self.cmd, 'code': self.code, 'out': self.out[-20000:], 'err': self.err[-20000:]}


def git(repo, args, kind='read', timeout=LOCAL_TIMEOUT, input=None, env=None):
    argv = ['git'] + args
    cmd = shown(argv)
    e = LOG.add(kind=kind, repo=repo, cmd=cmd, running=True)
    t0 = time.time()
    try:
        p = subprocess.run(argv, cwd=repo, env=env or (ENV_RUN if kind == 'run' else ENV_READ),
                           input=None if input is None else input.encode('utf-8'),
                           stdin=subprocess.DEVNULL if input is None else None,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=timeout, creationflags=NO_WINDOW)
        code, out, err = p.returncode, p.stdout.decode('utf-8', 'replace'), p.stderr.decode('utf-8', 'replace')
    except subprocess.TimeoutExpired:
        code, out, err = -1, '', f'Stopped after {timeout} s without finishing.'
    except OSError as x:
        code, out, err = -1, '', f'Could not run git: {x}'
    if kind == 'run':
        shown_out = out[-20000:]
    elif kind == 'typed':
        shown_out = out[:20000] + (f'\n… {out.count(chr(10), 20000)} more lines' if len(out) > 20000 else '')
    elif kind == 'bg':
        shown_out = ''
    else:
        shown_out = out[:3000] + ('\n…' if len(out) > 3000 else '')
    LOG.update(e, running=False, code=code, dt=round(time.time() - t0, 2), out=shown_out, err=err[-20000:])
    return Res(code, out, err, cmd)


def load_conf():
    try:
        with open(CONF, encoding='utf-8') as f:
            c = json.load(f)
            c.setdefault('recent', [])
            c.setdefault('projects', list(c['recent']))
            return c
    except (OSError, ValueError):
        return {'recent': [], 'projects': []}


def save_conf(c):
    try:
        with open(CONF, 'w', encoding='utf-8') as f:
            json.dump(c, f, indent=1)
    except OSError:
        pass


CONFIG = load_conf()


def toplevel(path):
    path = os.path.abspath(os.path.expanduser(str(path).strip().strip('"')))
    if not os.path.isdir(path):
        raise Bad(f'No such folder: {path}')
    r = git(path, ['rev-parse', '--show-toplevel'])
    if r.code:
        raise Bad(f'Not a git repository: {path}')
    return os.path.normpath(r.out.strip())


def open_repo(path):
    top = toplevel(path)
    KNOWN.add(top)
    CONFIG['recent'] = ([top] + [p for p in CONFIG['recent'] if p != top])[:15]
    if top not in CONFIG['projects']:
        CONFIG['projects'].append(top)
    save_conf(CONFIG)
    return top


def add_projects(paths):
    if not isinstance(paths, list):
        raise Bad('No folders given.')
    def top_or_none(p):
        try:
            return toplevel(p)
        except Bad:
            return None
    tops = list(POOL.map(top_or_none, paths))
    for t in tops:
        if t and t not in CONFIG['projects']:
            CONFIG['projects'].append(t)
    save_conf(CONFIG)


def clone_name(url):
    return re.sub(r'\.git$', '', re.split(r'[/\\:]', url.rstrip('/\\'))[-1])


def clone(url, parent, name, submodules):
    url = str(url or '').strip()
    if not url or url.startswith('-') or any(c.isspace() for c in url):
        raise Bad('Paste the repository URL, for example https://github.com/owner/name.git')
    parent = str(parent or '').strip().strip('"') or os.path.join(os.path.expanduser('~'), 'Documents')
    parent = os.path.abspath(os.path.expanduser(parent))
    if not os.path.isdir(parent):
        raise Bad(f'No such folder: {parent}')
    name = str(name or '').strip() or clone_name(url)
    if not name or name in ('.', '..') or re.search(r'[\\/:*?"<>|]', name):
        raise Bad('Give a plain folder name for the clone.')
    dest = os.path.join(parent, name)
    if os.path.exists(dest) and (not os.path.isdir(dest) or os.listdir(dest)):
        raise Bad(f'{dest} already exists and is not empty.')
    argv = ['git', 'clone', '--progress'] + (['--recurse-submodules'] if submodules else []) + ['--', url, name]
    LOG.add(kind='note', repo=parent, text=f'Clone: download the whole repository with all its history into {dest}, '
            'check out its default branch, and name the source "origin" so fetch, pull and push know where to go.')
    e = LOG.add(kind='run', repo=parent, cmd=shown(argv), running=True)
    t0 = time.time()
    try:
        p = subprocess.Popen(argv, cwd=parent, env=ENV_RUN, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, creationflags=NO_WINDOW)
    except OSError as x:
        LOG.update(e, running=False, code=-1, dt=0, err=f'Could not run git: {x}')
        return {'ok': False, 'error': f'Could not run git: {x}'}
    out = []
    reader = threading.Thread(target=lambda: out.append(p.stdout.read()), daemon=True)
    reader.start()
    lines, cur, last = [], '', 0
    while True:
        chunk = p.stderr.read1(4096)
        if not chunk:
            break
        for ch in chunk.decode('utf-8', 'replace'):
            if ch == '\r':
                cur = ''
            elif ch == '\n':
                lines.append(cur)
                cur = ''
            else:
                cur += ch
        if time.time() - last > 0.3:
            last = time.time()
            LOG.update(e, err='\n'.join(lines[-200:] + [cur]))
        if time.time() - t0 > 3600:
            p.kill()
            lines.append('Stopped after an hour without finishing.')
            break
    code = p.wait()
    reader.join(5)
    LOG.update(e, running=False, code=code, dt=round(time.time() - t0, 2),
               out=b''.join(out).decode('utf-8', 'replace')[-20000:], err='\n'.join(lines[-200:] + ([cur] if cur else [])))
    if code:
        return {'ok': False, 'error': '\n'.join(lines[-15:])}
    return {'ok': True, 'repo': open_repo(dest)}


def forget_project(path):
    CONFIG['projects'] = [p for p in CONFIG['projects'] if p != path]
    CONFIG['recent'] = [p for p in CONFIG['recent'] if p != path]
    save_conf(CONFIG)


GITDIRS = {}


def gitdir(repo):
    if repo not in GITDIRS:
        GITDIRS[repo] = os.path.normpath(git(repo, ['rev-parse', '--absolute-git-dir']).out.strip())
    return GITDIRS[repo]


REFFMT = '%(refname)%00%(objectname)%00%(*objectname)%00%(upstream:short)%00%(upstream:track)%00%(HEAD)'


def parse_status(raw):
    head = branch = None
    files = []
    items = raw.split('\0')
    i = 0
    while i < len(items):
        s = items[i]
        i += 1
        if not s:
            continue
        if s.startswith('# branch.oid '):
            v = s[13:]
            head = None if v == '(initial)' else v
        elif s.startswith('# branch.head '):
            v = s[14:]
            branch = None if v == '(detached)' else v
        elif s[0] in '12u':
            n = {'1': 8, '2': 9, 'u': 10}[s[0]]
            p = s.split(' ', n)
            xy = p[1].replace('.', ' ')
            f = {'x': xy[0], 'y': xy[1], 'path': p[n]}
            if s[0] == '2':
                f['orig'] = items[i]
                i += 1
            if s[0] == 'u':
                f['conflict'] = True
            files.append(f)
        elif s[0] == '?':
            files.append({'x': '?', 'y': '?', 'path': s[2:]})
    return head, branch, files


def state(repo, kind):
    jobs = [POOL.submit(git, repo, ['for-each-ref', '--format=' + REFFMT,
                                    'refs/heads', 'refs/remotes', 'refs/tags', 'refs/stash'], kind),
            POOL.submit(git, repo, ['status', '--porcelain=v2', '--branch', '-z', '--untracked-files=all'], kind),
            POOL.submit(git, repo, ['remote'], kind)]
    refs_out, st, remotes = jobs[0].result().out, jobs[1].result(), jobs[2].result().out.split()
    head, branch, files = parse_status(st.out)
    refs, stash = [], False
    for line in refs_out.splitlines():
        f = line.split('\0')
        if len(f) != 6:
            continue
        name, obj, peeled, up, track, cur = f
        h = peeled or obj
        if name.startswith('refs/heads/'):
            a = re.search(r'ahead (\d+)', track)
            b = re.search(r'behind (\d+)', track)
            refs.append({'type': 'head', 'name': name[11:], 'h': h, 'upstream': up,
                         'ahead': int(a.group(1)) if a else 0, 'behind': int(b.group(1)) if b else 0,
                         'gone': 'gone' in track, 'current': cur == '*'})
        elif name.startswith('refs/remotes/'):
            if not name.endswith('/HEAD'):
                refs.append({'type': 'remote', 'name': name[13:], 'h': h})
        elif name.startswith('refs/tags/'):
            refs.append({'type': 'tag', 'name': name[10:], 'h': h})
        elif name == 'refs/stash':
            stash = True
    gd = gitdir(repo)
    op = None
    for n, fn in (('rebase', 'rebase-merge'), ('rebase', 'rebase-apply'), ('merge', 'MERGE_HEAD'),
                  ('cherry-pick', 'CHERRY_PICK_HEAD'), ('revert', 'REVERT_HEAD')):
        if os.path.exists(os.path.join(gd, fn)):
            op = n
            break
    refsig = hashlib.sha1(f'{refs_out}|{head}|{branch}'.encode()).hexdigest()
    sig = hashlib.sha1(f'{refsig}|{st.out}|{op}'.encode()).hexdigest()
    return {'repo': repo, 'head': head, 'branch': branch, 'files': files[:5000], 'nfiles': len(files),
            'refs': refs, 'remotes': remotes, 'stash': stash, 'op': op, 'refsig': refsig, 'sig': sig,
            'statusErr': st.err if st.code else '', 'git': GIT_VERSION}


def log(repo, limit, kind):
    fmt = '%x1e%H%x1f%P%x1f%an%x1f%ae%x1f%at%x1f%s'
    r = git(repo, ['log', '--exclude=refs/stash', '--all', '--date-order', f'-n{limit + 1}', '--format=' + fmt], kind)
    if r.code:
        return {'commits': [], 'more': False, 'err': r.err}
    cs = []
    for rec in r.out.split('\x1e')[1:]:
        f = rec.rstrip('\n').split('\x1f')
        if len(f) < 6:
            continue
        cs.append({'h': f[0], 'p': f[1].split(), 'an': f[2], 'ae': f[3], 'at': int(f[4] or 0), 's': f[5]})
    return {'commits': cs[:limit], 'more': len(cs) > limit}


def parse_ns(out):
    t = out.split('\0')
    files, i = [], 0
    while i < len(t):
        s = t[i]
        i += 1
        if not s:
            continue
        if s[0] in 'RC' and i + 1 < len(t):
            files.append({'s': s[0], 'orig': t[i], 'path': t[i + 1]})
            i += 2
        elif i < len(t):
            files.append({'s': s[0], 'path': t[i]})
            i += 1
    return files


def need_hash(h):
    if not HASH.match(h or ''):
        raise Bad('Not a commit hash.')


def commit(repo, h):
    need_hash(h)
    r = git(repo, ['show', '-s', '--format=%H%x1f%P%x1f%an%x1f%ae%x1f%aI%x1f%cn%x1f%ce%x1f%cI%x1f%B', h])
    if r.code:
        raise Bad(r.err.strip())
    f = r.out.split('\x1f')
    parents = f[1].split()
    if parents:
        ns = git(repo, ['diff', '--name-status', '-z', '-M', parents[0], h])
    else:
        ns = git(repo, ['diff-tree', '--root', '--no-commit-id', '-r', '--name-status', '-z', '-M', h])
    return {'h': f[0], 'p': parents, 'an': f[2], 'ae': f[3], 'ad': f[4], 'cn': f[5], 'ce': f[6],
            'cd': f[7], 'msg': f[8].rstrip(), 'files': parse_ns(ns.out)}


DIFF_MAX = 600000


def diff(repo, h, path, old):
    if not path:
        raise Bad('No file given.')
    paths = [path] + ([old] if old else [])
    if h == 'untracked':
        full = os.path.normpath(os.path.join(repo, path))
        if not full.startswith(repo + os.sep):
            raise Bad('Path outside the repository.')
        if os.path.isdir(full):
            return {'text': f'(untracked folder {path})'}
        try:
            with open(full, 'rb') as fh:
                data = fh.read(DIFF_MAX + 1)
        except OSError as x:
            return {'text': '', 'err': str(x)}
        if b'\0' in data[:8000]:
            return {'text': f'new file {path}\nBinary file ({os.path.getsize(full)} bytes)'}
        txt = data[:DIFF_MAX].decode('utf-8', 'replace')
        lines = txt.split('\n')
        if lines and lines[-1] == '':
            lines.pop()
        return {'text': f'new file {path} (untracked)\n' + '\n'.join('+' + ln for ln in lines),
                'trunc': len(data) > DIFF_MAX}
    if h == 'staged':
        args = ['diff', '--cached', '-M', '--'] + paths
    elif h == 'unstaged':
        args = ['diff', '--'] + paths
    else:
        need_hash(h)
        parents = git(repo, ['rev-list', '--parents', '-n1', h]).out.split()[1:]
        if parents:
            args = ['diff', '-M', parents[0], h, '--'] + paths
        else:
            args = ['show', '--format=', '-M', h, '--'] + paths
    r = git(repo, args)
    return {'text': r.out[:DIFF_MAX], 'trunc': len(r.out) > DIFF_MAX, 'err': r.err if r.code else ''}


def need_commit(repo, ref):
    if not isinstance(ref, str) or not ref or ref.startswith('-'):
        raise Bad('No commit given.')
    if git(repo, ['rev-parse', '--verify', '--quiet', ref + '^{commit}']).code:
        raise Bad(f'{ref} is not a commit.')


def need_name(repo, name):
    if not isinstance(name, str) or not name or name.startswith('-') or \
            git(repo, ['check-ref-format', '--branch', name]).code:
        raise Bad(f'"{name}" is not a valid branch name (no spaces, no ~ ^ : ? * [ \\, not starting with -).')


def local_exists(repo, name):
    return git(repo, ['show-ref', '--verify', '--quiet', 'refs/heads/' + name]).code == 0


def need_local(repo, name):
    if not isinstance(name, str) or not name or name.startswith('-') or not local_exists(repo, name):
        raise Bad(f'No local branch called {name}.')


def need_paths(paths):
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p and '\0' not in p for p in paths):
        raise Bad('No files given.')
    return paths


def current_branch(repo):
    r = git(repo, ['symbolic-ref', '-q', '--short', 'HEAD'])
    return r.out.strip() if r.code == 0 else None


def short(ref):
    return ref[:7] if HASH.match(ref) else ref


def plan(repo, a):
    op = a.get('op')
    cur = current_branch(repo)
    if op == 'fetch':
        return ('Fetch: download new commits from every remote and move the origin/... labels. '
                'Your own branches and files are not touched. --prune drops labels of branches deleted on the remote.',
                [['fetch', '--all', '--prune']], True)
    if op == 'pull':
        if not cur:
            raise Bad('HEAD is detached; switch to a branch before pulling.')
        mode = a.get('mode', 'ff')
        args = {'ff': ['pull', '--ff-only'], 'merge': ['pull', '--no-rebase', '--no-edit'],
                'rebase': ['pull', '--rebase']}.get(mode)
        if not args:
            raise Bad('Unknown pull mode.')
        note = {'ff': f'Pull (fast-forward only): fetch, then move {cur} forward to its upstream. '
                      'Refuses rather than merging if you also have commits the remote does not.',
                'merge': f'Pull (merge): fetch, then merge the upstream into {cur}. '
                         'Makes a merge commit if both sides have new commits.',
                'rebase': f'Pull (rebase): fetch, then replay your local commits on {cur} on top of the upstream, '
                          'keeping history in one line.'}[mode]
        return note, [args], True
    if op == 'push':
        if not cur:
            raise Bad('HEAD is detached; switch to a branch before pushing.')
        if git(repo, ['rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{u}']).code == 0:
            return f"Push: send {cur}'s new commits to its upstream branch on the remote.", [['push']], True
        remotes = git(repo, ['remote']).out.split()
        rem = a.get('remote') or ('origin' if 'origin' in remotes else (remotes[0] if remotes else None))
        if rem not in remotes:
            raise Bad('This repository has no remote to push to.')
        return (f'Push: publish {cur} to {rem}. -u remembers {rem}/{cur} as its upstream, '
                'so later pull and push need no arguments.', [['push', '-u', rem, cur]], True)
    if op == 'switch':
        name = a.get('name')
        need_local(repo, name)
        return f'Switch: check out branch {name}; the files in the folder change to match it.', [['switch', name]], False
    if op == 'track':
        ref = a.get('ref') or ''
        remotes = git(repo, ['remote']).out.split()
        rem = next((r for r in sorted(remotes, key=len, reverse=True) if ref.startswith(r + '/')), None)
        if not rem:
            raise Bad(f'{ref} is not a remote branch.')
        local = ref[len(rem) + 1:]
        if local_exists(repo, local):
            return (f'Switch: a local {local} already exists, so switch to it. '
                    f'If it is behind {ref}, Pull afterwards.', [['switch', local]], False)
        need_name(repo, local)
        need_commit(repo, ref)
        return (f'Check out a remote branch: -c creates a local {local}, --track links it to {ref} '
                'so pull and push know where to go. This avoids a detached HEAD.',
                [['switch', '-c', local, '--track', ref]], False)
    if op == 'branch':
        name, start = (a.get('name') or '').strip(), a.get('start') or 'HEAD'
        need_name(repo, name)
        need_commit(repo, start)
        if a.get('checkout'):
            return (f'New branch {name} starting at {short(start)}; switch -c creates it and checks it out.',
                    [['switch', '-c', name, start]], False)
        return f'New branch {name} at {short(start)} (not checked out).', [['branch', name, start]], False
    if op == 'detach':
        h = a.get('ref')
        need_commit(repo, h)
        return ('Detached checkout: HEAD now points at a commit, not a branch. Fine for looking around; '
                'create a branch before committing here.', [['switch', '--detach', h]], False)
    if op == 'merge':
        ref = a.get('ref')
        if not cur:
            raise Bad('HEAD is detached; switch to a branch before merging.')
        need_commit(repo, ref)
        note = f'Merge {short(ref)} into {cur}: bring its commits into the current branch.'
        if a.get('noff'):
            note += ' --no-ff always records a merge commit, even when git could just move the branch forward.'
        return note, [['merge', '--no-edit'] + (['--no-ff'] if a.get('noff') else []) + [ref]], False
    if op == 'delete':
        name = a.get('name')
        need_local(repo, name)
        flag = '-D' if a.get('force') else '-d'
        return (f'Delete local branch {name}. -d refuses if its commits are not merged anywhere; -D deletes anyway. '
                'The remote copy, if any, is not touched.', [['branch', flag, name]], False)
    if op == 'stage':
        return 'Stage: put the current contents of these files into the next commit.', \
            [['add', '--'] + need_paths(a.get('paths'))], False
    if op == 'stage_all':
        return 'Stage everything: all changed, new and deleted files go into the next commit.', [['add', '-A']], False
    if op == 'unstage':
        return 'Unstage: take these files out of the next commit. Your edits stay in the files.', \
            [['restore', '--staged', '--'] + need_paths(a.get('paths'))], False
    if op == 'unstage_all':
        return 'Unstage everything. Your edits stay in the files.', [['restore', '--staged', '--', '.']], False
    if op == 'discard':
        return 'Discard: overwrite these files with their staged or last committed version. The edits are lost.', \
            [['restore', '--'] + need_paths(a.get('paths'))], False
    if op == 'commit':
        msg = (a.get('msg') or '').strip()
        if not msg:
            raise Bad('Write a commit message first.')
        where = cur or 'a detached HEAD'
        steps = ([['add', '-A']] if a.get('all') else []) + [['commit', '-m', msg]]
        return f'Commit: record the staged changes as a new commit on {where}.', steps, False
    if op == 'stash':
        return ('Stash: put all uncommitted changes (new files too) aside and leave the folder clean. '
                'Pop brings them back.', [['stash', 'push', '--include-untracked']], False)
    if op == 'pop':
        return 'Stash pop: bring back the most recent stash and drop it from the stash list.', [['stash', 'pop']], False
    if op == 'abort':
        kind = a.get('kind')
        if kind not in ('merge', 'rebase', 'cherry-pick', 'revert'):
            raise Bad('Nothing to abort.')
        return f'Abort the {kind}: go back to exactly how things were before it started.', [[kind, '--abort']], False
    if op == 'continue':
        kind = a.get('kind')
        if kind == 'merge':
            return 'Finish the merge: commit the resolved files as the merge commit.', [['commit', '--no-edit']], False
        if kind in ('rebase', 'cherry-pick', 'revert'):
            return f'Continue the {kind} with the resolved files.', [[kind, '--continue']], False
        raise Bad('Nothing to continue.')
    raise Bad(f'Unknown action {op}.')


def need_pattern(p):
    if not isinstance(p, str) or not p.strip() or any(c in p for c in '\r\n\0') or p.strip().startswith('#'):
        raise Bad('Not a usable .gitignore pattern.')
    return p.strip()


def matching(repo, pattern, paths):
    if not paths:
        return []
    fd, tmp = tempfile.mkstemp(prefix='gitgraph-', suffix='.ignore')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(pattern + '\n')
        r = git(repo, ['-c', 'core.excludesFile=' + tmp, 'check-ignore', '--no-index', '-v', '-z', '--stdin'],
                input='\0'.join(paths) + '\0', env=ENV_CHECK)
    finally:
        os.remove(tmp)
    t = r.out.split('\0')
    mine = os.path.basename(tmp)
    return [t[i + 3] for i in range(0, len(t) - 3, 4)
            if os.path.basename(t[i].replace('/', os.sep)) == mine or t[i + 2] == pattern]


def untracked_paths(repo):
    out = git(repo, ['status', '--porcelain=v1', '-z', '--untracked-files=all']).out.split('\0')
    return [s[3:] for s in out if s.startswith('?? ')]


def tracked_paths(repo):
    return [p for p in git(repo, ['ls-files', '-z', '-c']).out.split('\0') if p]


def ignore_check(repo, pattern):
    pattern = need_pattern(pattern)
    ju, jt = POOL.submit(untracked_paths, repo), POOL.submit(tracked_paths, repo)
    u = matching(repo, pattern, ju.result())
    t = matching(repo, pattern, jt.result())
    gi = os.path.join(repo, '.gitignore')
    present = False
    if os.path.exists(gi):
        with open(gi, encoding='utf-8', errors='replace') as f:
            present = pattern in (ln.strip() for ln in f)
    return {'untracked': len(u), 'tracked': t[:200], 'ntracked': len(t), 'present': present}


def do_ignore(repo, a):
    pattern = need_pattern(a.get('pattern'))
    gi = os.path.join(repo, '.gitignore')
    old = ''
    if os.path.exists(gi):
        with open(gi, 'rb') as f:
            old = f.read().decode('utf-8', 'replace')
    results = []
    files = matching(repo, pattern, tracked_paths(repo)) if a.get('untrack') else []
    if pattern in (ln.strip() for ln in old.splitlines()):
        LOG.add(kind='note', repo=repo, text=f'{pattern} is already in .gitignore.')
    else:
        nl = '\r\n' if '\r\n' in old else '\n'
        add = ('' if not old or old.endswith(('\n', '\r')) else nl) + pattern + nl
        with open(gi, 'ab') as f:
            f.write(add.encode('utf-8'))
        LOG.add(kind='note', repo=repo, text=f'Ignore: added the line "{pattern}" to .gitignore{"" if old else " (new file)"}. '
                'Git stops listing matching untracked files. Commit .gitignore so the rule is kept.')
    if files:
        LOG.add(kind='note', repo=repo, text='Stop tracking: rm --cached removes the files from git but leaves them on disk. '
                'The removal shows as staged deletions; commit them.')
    for i in range(0, len(files), 100):
            r = git(repo, ['rm', '-r', '-q', '--cached', '--'] + files[i:i + 100], 'run')
            results.append(r.d())
            if r.code:
                return {'ok': False, 'results': results}
    return {'ok': True, 'results': results}


def explore(path, file=None):
    if path not in KNOWN and path not in CONFIG['projects']:
        raise Bad('Not a project in the list.')
    if not os.path.isdir(path):
        raise Bad(f'No such folder: {path}')
    if file:
        full = in_repo(path, file)
        args = ['explorer', '/select,' + full] if os.path.exists(full) else ['explorer', os.path.dirname(full)]
    else:
        args = ['explorer', path]
    subprocess.Popen(args)
    return {}


def in_repo(repo, f):
    if not isinstance(f, str) or not f or '\0' in f:
        raise Bad('Bad file name.')
    full = os.path.normpath(os.path.join(repo, f))
    if not full.startswith(repo + os.sep):
        raise Bad(f'{f} is outside the repository.')
    return full


def blockers(repo, files, against):
    if not isinstance(files, list) or not files:
        raise Bad('No files given.')
    need_commit(repo, against)
    out = []
    for f in files[:500]:
        full = in_repo(repo, f)
        if not os.path.isfile(full):
            out.append({'path': f, 'state': 'gone'})
            continue
        r = git(repo, ['show', f'{against}:{f}'])
        if r.code:
            out.append({'path': f, 'state': 'different'})
            continue
        with open(full, 'rb') as fh:
            disk = fh.read().decode('utf-8', 'replace').replace('\r\n', '\n')
        out.append({'path': f, 'state': 'same' if disk == r.out.replace('\r\n', '\n') else 'different'})
    return {'files': out, 'backup': os.path.join(gitdir(repo), 'gitgraph-moved')}


def clear_blockers(repo, a):
    found = blockers(repo, a.get('files'), a.get('against'))['files']
    src = short(a['against'])
    if src == '@{u}':
        src = git(repo, ['rev-parse', '--abbrev-ref', '@{u}']).out.strip() or src
    stamp = os.path.join(gitdir(repo), 'gitgraph-moved', time.strftime('%Y%m%d-%H%M%S'))
    gone, moved = [], []
    for f in found:
        full = in_repo(repo, f['path'])
        if f['state'] == 'same':
            os.remove(full)
            gone.append(f['path'])
        elif f['state'] == 'different':
            dest = os.path.join(stamp, f['path'].replace('/', os.sep))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.move(full, dest)
            moved.append(f['path'])
    if gone:
        LOG.add(kind='note', repo=repo, text=f'Deleted {len(gone)} untracked file(s) identical to the versions in '
                f'{src}: ' + ', '.join(gone))
    if moved:
        LOG.add(kind='note', repo=repo, text=f'Moved {len(moved)} untracked file(s) that differ from {src} to '
                f'{stamp}: ' + ', '.join(moved))
    return {'ok': True, 'results': [], 'moved': stamp if moved else None}


NEEDS_TERMINAL = {'gui', 'citool', 'gitk', 'difftool', 'mergetool', 'instaweb', 'help', 'web--browse'}
INTERACTIVE = {'-i': {'rebase', 'add', 'clean'}, '--interactive': {'rebase', 'add', 'clean', 'commit'},
               '-p': {'add', 'checkout', 'reset', 'restore', 'stash', 'commit'},
               '--patch': {'add', 'checkout', 'reset', 'restore', 'stash', 'commit'}}


def split_line(line):
    args, cur, quote, has = [], '', None, False
    for ch in line:
        if quote:
            if ch == quote:
                quote = None
            else:
                cur += ch
        elif ch in '"\'':
            quote, has = ch, True
        elif ch.isspace():
            if cur or has:
                args.append(cur)
            cur, has = '', False
        else:
            cur += ch
    if quote:
        raise Bad('Unclosed quote.')
    if cur or has:
        args.append(cur)
    return args


def typed(repo, a):
    args = split_line(str(a.get('line') or ''))
    if args and args[0].lower() in ('git', 'git.exe'):
        args = args[1:]
    if not args:
        raise Bad('Type a git command, for example: status')
    sub = next((x for x in args if not x.startswith('-')), '')
    if sub in NEEDS_TERMINAL or '--help' in args:
        raise Bad(f'git {sub or args[0]} opens its own window or a browser; run it from a real terminal. '
                  'For a short usage summary type: ' + (sub or 'status') + ' -h')
    bad = next((x for x in args if sub in INTERACTIVE.get(x, ())), None)
    if bad:
        raise Bad(f'git {sub} {bad} asks questions as it goes, which needs a real terminal.')
    r = git(repo, args, 'typed', NET_TIMEOUT, env=ENV_TYPED)
    return {'ok': r.code == 0, 'results': [r.d()]}


def run(repo, a):
    if not WRITE.acquire(blocking=False):
        return {'ok': False, 'error': 'Another git command is still running.'}
    try:
        special = {'ignore': do_ignore, 'clear_blockers': clear_blockers, 'typed': typed}.get(a.get('op'))
        if special:
            try:
                return special(repo, a)
            except (Bad, OSError) as e:
                return {'ok': False, 'error': str(e)}
        try:
            note, steps, net = plan(repo, a)
        except Bad as e:
            return {'ok': False, 'error': str(e)}
        LOG.add(kind='note', repo=repo, text=note)
        results = []
        for s in steps:
            r = git(repo, s, 'run', NET_TIMEOUT if net else LOCAL_TIMEOUT)
            results.append(r.d())
            if r.code:
                return {'ok': False, 'results': results}
        return {'ok': True, 'results': results}
    finally:
        WRITE.release()


def list_dirs(path, repo):
    home = os.path.expanduser('~')
    docs = os.path.join(home, 'Documents')
    if not path:
        path = os.path.dirname(repo) if repo in KNOWN else (docs if os.path.isdir(docs) else home)
    path = os.path.abspath(os.path.expanduser(path.strip().strip('"')))
    if not os.path.isdir(path):
        raise Bad(f'No such folder: {path}')
    dirs = []
    try:
        with os.scandir(path) as it:
            for e in it:
                try:
                    if not e.is_dir() or e.name.startswith(('.', '$')):
                        continue
                    if getattr(e, 'is_junction', lambda: False)() or e.is_symlink():
                        continue
                    if getattr(e.stat(), 'st_file_attributes', 0) & 6:
                        continue
                    dirs.append({'name': e.name, 'repo': os.path.exists(os.path.join(e.path, '.git'))})
                except OSError:
                    continue
    except OSError as x:
        raise Bad(f'Cannot read {path}: {x.strerror}')
    dirs.sort(key=lambda d: d['name'].lower())
    parent = os.path.dirname(path)
    places = [[n, p] for n, p in (('Documents', docs), ('Desktop', os.path.join(home, 'Desktop')), ('Home', home))
              if os.path.isdir(p)]
    drives = os.listdrives() if hasattr(os, 'listdrives') else []
    return {'path': path, 'parent': None if parent == path else parent, 'dirs': dirs,
            'repo': os.path.exists(os.path.join(path, '.git')), 'places': places, 'drives': drives}


def git_version():
    try:
        p = subprocess.run(['git', '--version'], capture_output=True, creationflags=NO_WINDOW)
        return p.stdout.decode().strip().replace('git version ', '')
    except OSError:
        return None


GIT_VERSION = git_version()
PORT = 47811
START_REPO = None


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype='application/json'):
        b = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype + '; charset=utf-8')
        self.send_header('Content-Length', str(len(b)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(b)

    def guard(self, token=True):
        global LAST_REQUEST
        LAST_REQUEST = time.time()
        if self.headers.get('Host') not in (f'127.0.0.1:{PORT}', f'localhost:{PORT}'):
            self.send(403, {'error': 'bad host'})
            return False
        if token and not secrets.compare_digest(self.headers.get('X-Token', ''), TOKEN):
            self.send(403, {'error': 'bad token'})
            return False
        return True

    def parts(self):
        u = urllib.parse.urlsplit(self.path)
        return u.path, {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}

    def do_GET(self):
        path, q = self.parts()
        if path == '/':
            if not self.guard(False):
                return
            boot = {'token': TOKEN, 'repo': None, 'error': None, 'git': GIT_VERSION}
            want = q.get('repo') or START_REPO or (CONFIG['recent'][0] if CONFIG['recent'] else None)
            if want:
                try:
                    boot['repo'] = open_repo(want)
                except Bad as e:
                    boot['error'] = str(e)
            with open(os.path.join(HERE, 'gitgraph.html'), encoding='utf-8') as f:
                page = f.read().replace('__BOOT__', json.dumps(boot).replace('</', '<\\/'))
            return self.send(200, page.encode(), 'text/html')
        if path == '/favicon.ico':
            if self.guard(False):
                with open(os.path.join(HERE, 'gitgraph.ico'), 'rb') as f:
                    self.send(200, f.read(), 'image/x-icon')
            return
        if not self.guard():
            return
        self.dispatch(path, q, {})

    def do_POST(self):
        global BYE_AT
        path, q = self.parts()
        if path == '/api/bye':
            if self.guard(False) and secrets.compare_digest(q.get('t', ''), TOKEN):
                BYE_AT = time.time()
                self.send(200, {})
            return
        if not self.guard():
            return
        n = int(self.headers.get('Content-Length') or 0)
        try:
            body = json.loads(self.rfile.read(n) or b'{}')
        except ValueError:
            return self.send(400, {'error': 'bad json'})
        self.dispatch(path, q, body)

    def dispatch(self, path, q, body):
        try:
            if path == '/api/ping':
                out = {}
            elif path == '/api/repos':
                out = {'recent': CONFIG['recent'], 'projects': CONFIG['projects'],
                       'missing': [p for p in CONFIG['projects'] if not os.path.isdir(p)]}
            elif path == '/api/open':
                out = {'repo': open_repo(body.get('path', ''))}
            elif path == '/api/add':
                add_projects(body.get('paths'))
                out = {'projects': CONFIG['projects']}
            elif path == '/api/forget':
                forget_project(body.get('path'))
                out = {'projects': CONFIG['projects']}
            elif path == '/api/clone':
                out = clone(body.get('url'), body.get('parent'), body.get('name'), body.get('submodules'))
            elif path == '/api/explore':
                out = explore(body.get('path'), body.get('file'))
            elif path == '/api/dirs':
                out = list_dirs(q.get('path'), q.get('repo'))
            elif path == '/api/cmdlog':
                seq, items = LOG.since(int(q.get('since') or 0))
                out = {'seq': seq, 'items': items}
            else:
                repo = q.get('repo') or body.get('repo')
                if repo not in KNOWN:
                    raise Bad('Open the repository first.')
                kind = 'bg' if q.get('bg') else 'read'
                if path == '/api/state':
                    out = state(repo, kind)
                elif path == '/api/log':
                    out = log(repo, max(1, min(int(q.get('limit') or 1500), 100000)), kind)
                elif path == '/api/commit':
                    out = commit(repo, q.get('h'))
                elif path == '/api/diff':
                    out = diff(repo, q.get('h'), q.get('path'), q.get('old'))
                elif path == '/api/blockers':
                    out = blockers(repo, body.get('files'), body.get('against'))
                elif path == '/api/ignorecheck':
                    out = ignore_check(repo, q.get('pattern'))
                elif path == '/api/run':
                    out = run(repo, body)
                else:
                    return self.send(404, {'error': 'not found'})
        except Bad as e:
            out = {'error': str(e)}
        except Exception:
            out = {'error': traceback.format_exc()}
        self.send(200, out)


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False


DATA = os.path.join(os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'), 'gitgraph')
APP_ID = 'gitgraph.app'
SHORTCUT = os.path.join(os.environ.get('APPDATA', ''), 'Microsoft', 'Windows', 'Start Menu', 'Programs', 'gitgraph.lnk')
ICON = os.path.join(HERE, 'gitgraph.ico')


def relaunch_command():
    exe = sys.executable
    if exe.lower().endswith('python.exe'):
        exe = exe[:-10] + 'pythonw.exe'
    return f'"{exe}" "{os.path.join(HERE, "gitgraph.py")}"'


def set_shell_props(target, props):
    import ctypes
    import uuid
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [('b', ctypes.c_ubyte * 16)]

    class PKEY(ctypes.Structure):
        _fields_ = [('fmtid', GUID), ('pid', wintypes.DWORD)]

    class PROPVARIANT(ctypes.Structure):
        _fields_ = [('vt', ctypes.c_ushort), ('r', ctypes.c_ushort * 3), ('p', ctypes.c_void_p), ('p2', ctypes.c_void_p)]

    def guid(s):
        g = GUID()
        ctypes.memmove(g.b, uuid.UUID(s).bytes_le, 16)
        return g

    shell32, ole32 = ctypes.windll.shell32, ctypes.windll.ole32
    ole32.CoInitialize(None)
    iid = guid('886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99')
    store = ctypes.c_void_p()
    if isinstance(target, int):
        fn = shell32.SHGetPropertyStoreForWindow
        fn.argtypes = [wintypes.HWND, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
        hr = fn(target, ctypes.byref(iid), ctypes.byref(store))
    else:
        fn = shell32.SHGetPropertyStoreFromParsingName
        fn.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
        hr = fn(target, None, 2, ctypes.byref(iid), ctypes.byref(store))
    if hr or not store:
        return False
    vtbl = ctypes.cast(store, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    set_value = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(PKEY), ctypes.POINTER(PROPVARIANT))(vtbl[6])
    commit = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(vtbl[7])
    release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[2])
    ok = True
    for pid, value in props:
        buf = ctypes.create_unicode_buffer(value)
        pv = PROPVARIANT(vt=31, p=ctypes.cast(buf, ctypes.c_void_p))
        ok &= set_value(store, ctypes.byref(PKEY(guid('9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3'), pid)), ctypes.byref(pv)) == 0
    ok &= commit(store) == 0
    release(store)
    return ok


def window_props(hwnd):
    return set_shell_props(hwnd, [(2, relaunch_command()), (3, ICON), (4, 'gitgraph'), (5, APP_ID)])


def install_shortcut():
    ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:GG_LNK);$s.TargetPath=$env:GG_EXE;"
          "$s.Arguments=$env:GG_ARGS;$s.WorkingDirectory=$env:GG_DIR;$s.IconLocation=$env:GG_ICON;"
          "$s.Description='gitgraph git client';$s.Save()")
    exe, args = relaunch_command().split('" "', 1)
    env = dict(os.environ, GG_LNK=SHORTCUT, GG_EXE=exe.strip('"'), GG_ARGS='"' + args, GG_DIR=HERE, GG_ICON=ICON + ',0')
    subprocess.run(['powershell', '-NoProfile', '-Command', ps], env=env, creationflags=NO_WINDOW, check=True)
    return set_shell_props(SHORTCUT, [(5, APP_ID)])


def run_app_window(url):
    try:
        import webview
    except ImportError:
        return False
    win = webview.create_window('gitgraph', url, width=1500, height=950, min_size=(900, 600),
                                background_color='#1d2027', text_select=True)

    def set_icon():
        try:
            import clr
            clr.AddReference('System.Drawing')
            from System import Action
            from System.Drawing import Icon
            win.events.shown.wait(15)
            form = win.native
            form.Invoke(Action(lambda: setattr(form, 'Icon', Icon(ICON))))
            window_props(int(form.Handle.ToInt64()))
        except Exception:
            pass

    webview.start(set_icon, private_mode=False, storage_path=os.path.join(DATA, 'webview'))
    return True


def open_browser_window(url):
    pf = [os.environ.get(k, '') for k in ('ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA')]
    cands = [os.path.join(p, 'Google', 'Chrome', 'Application', 'chrome.exe') for p in pf if p] + \
            [os.path.join(p, 'Microsoft', 'Edge', 'Application', 'msedge.exe') for p in pf if p]
    for exe in cands:
        if os.path.exists(exe):
            subprocess.Popen([exe, f'--app={url}', '--window-size=1500,950', '--no-first-run',
                              '--disable-extensions', '--user-data-dir=' + os.path.join(DATA, 'browser')],
                             creationflags=NO_WINDOW)
            return
    webbrowser.open(url)


def watchdog():
    while True:
        time.sleep(1)
        now = time.time()
        if BYE_AT and now - BYE_AT > 5 and LAST_REQUEST <= BYE_AT + 0.5:
            os._exit(0)
        if now - LAST_REQUEST > 900:
            os._exit(0)


def main():
    global PORT, START_REPO
    args = sys.argv[1:]
    flags = [a for a in args if a.startswith('--')]
    pos = [a for a in args if not a.startswith('--')]
    for f in flags:
        if f.startswith('--port='):
            PORT = int(f[7:])
    if pos:
        START_REPO = pos[0]
    url = f'http://127.0.0.1:{PORT}/'
    if pos:
        url += '?repo=' + urllib.parse.quote(os.path.abspath(pos[0]))
    if '--install' in flags:
        print('Start Menu shortcut', 'ready' if install_shortcut() else 'created, but its app ID could not be set')
        return
    if os.name == 'nt':
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
        except Exception:
            pass
    window = '--no-window' not in flags
    browser = '--browser' in flags
    try:
        srv = Server(('127.0.0.1', PORT), Handler)
    except OSError:
        if window and (browser or not run_app_window(url)):
            open_browser_window(url)
        return
    print(f'gitgraph on {url}', flush=True)
    if window and not browser and importlib.util.find_spec('webview'):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        run_app_window(url)
        os._exit(0)
    if '--stay' not in flags:
        threading.Thread(target=watchdog, daemon=True).start()
    if window:
        threading.Timer(0.2, open_browser_window, [url]).start()
    srv.serve_forever()


if __name__ == '__main__':
    main()
