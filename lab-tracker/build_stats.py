#!/usr/bin/env python3
"""Build lab-tracker/stats.json, the data behind the Lab Tracker page.

Run from the repo root:   python3 lab-tracker/build_stats.py

It reads two things:
  1. git history of this repo (every non-merge commit on main, plus the commits
     of the unmerged pull requests listed in UNMERGED_PRS below);
  2. lab-tracker/prompts.json: one entry per chat message Peter sent about an app
     (word count, characters, attached files, whether it asked a question).
     Only counts are stored, never the text. Claude exports it from the project's
     chat and threads; to refresh it, ask Claude in the project to "re-export the
     lab tracker prompts" and then re-run this script.

Token numbers are ESTIMATES. Nobody logged real usage, so they come from the
size of each change with the model below (constants are at the top so they can
be tuned). The page shows the same method under "How these are counted".
"""
import json, os, re, subprocess, sys
from collections import defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, 'lab-tracker', 'stats.json')
PROMPTS = os.path.join(ROOT, 'lab-tracker', 'prompts.json')

# ---- token model (all estimates) -------------------------------------------------
CHARS_PER_TOKEN = 3.5   # code and prose average roughly 3-4 characters per token
OUTPUT_FACTOR = 1.6     # drafts that were rewritten, reasoning, replies and PR text on top of the final diff
READ_CAP = 60000        # most a round reads of the files it changes (big files are read in parts)
BASE_STEPS = 12         # tool calls in a small round of work (read notes, edit, test, push)
STEPS_PER_1K = 1.0      # extra tool calls per 1,000 tokens written
BASE_CONTEXT = 30000    # instructions, tools, memory and design notes present on every call
# Every tool call sends the whole conversation again, so
#   input  = steps x (BASE_CONTEXT + files read + half of what was written)
#   output = written x OUTPUT_FACTOR
# Most of that input is cache-hit re-reading, which is cheap but still counted here.

UNMERGED_PRS = []       # open pull requests with real work not on main yet (e.g. [57] before it merged)
SKIP = re.compile(r'(\.(png|jpg|jpeg|wasm|wad|zip|pyc)$)|(^doom/websockets-doom\.js$)|(^doom/COPYING$)')
LAB_WIDE_MIN_APPS = 4   # a commit touching this many app pages is launcher-wide work
LAB_SUBJECT = re.compile(r'^(Rename the launcher|Add an Artifacts homepage|Launcher:)')  # and so are these

EXTRA_APPS = {
    'ray-garden-td': {'name': 'Ray Garden for TouchDesigner', 'accent': '#ffb340', 'ground': '#0a0c10',
                      'blurb': 'A GLSL port of Ray Garden for TouchDesigner that loads setup codes.'},
    'lab': {'name': 'The Lab itself', 'accent': '#c8c8d0', 'ground': '#1b1b1e',
            'blurb': 'The launcher, renames, offline cache, README, design rules and other housekeeping.'},
}

# Where each app came from, when it was not started inside this project.
ORIGIN = {
    'ray-garden': 'Started as Spectrum Bench in an earlier claude.ai chat (Oct 17); prompts from before the project are not counted.',
    'resonant-ink': 'Built in an earlier claude.ai chat (Oct 17); no prompts from it are counted.',
    'grainfall': 'Built in an earlier chat and brought in as an export (Oct 18).',
    'xy-scope': 'Built in an earlier chat ("Castle X-Y Scope") and brought in Oct 18.',
    'drift-pad': 'Started from a project setup card (Oct 18).',
    'gravity-wells': 'Started from a project setup card (Oct 18).',
}


def git(*args):
    return subprocess.run(['git', '-C', ROOT] + list(args), capture_output=True, text=True, check=True).stdout


def read_apps():
    src = open(os.path.join(ROOT, 'index.html'), encoding='utf-8').read()
    block = src[src.index('const APPS'):]
    block = block[:block.index('];')]
    apps = {}
    for m in re.finditer(r'\{(.*?)\n\s*\}', block, re.S):
        body = m.group(1)
        def f(k):
            mm = re.search(k + r":\s*'((?:[^'\\]|\\.)*)'", body)
            return mm.group(1).replace("\\'", "'") if mm else None
        href = f('href')
        if not href:
            continue
        key = href[:-5]
        apps[key] = {'name': f('name'), 'href': href, 'accent': f('accent') or '#9aa', 'ground': f('ground') or '#0a0a0c',
                     'blurb': f('blurb')}
    # page file names that differ from the app's key
    alias = {'spectrum-bench': 'ray-garden'}
    out = {}
    for k, v in apps.items():
        out[alias.get(k, k)] = v
    for k, v in EXTRA_APPS.items():
        out.setdefault(k, dict(v))
    # the TouchDesigner port follows whatever the optics bench is called on the launcher
    if 'ray-garden' in apps or 'spectrum-bench' in apps:
        out['ray-garden-td']['name'] = out['ray-garden']['name'] + ' for TouchDesigner'
    return out


def app_of(path, apps):
    if path.startswith('touchdesigner/'):
        return 'ray-garden-td'
    if path.startswith('lab-tracker/') or path == 'lab-tracker.html':
        return 'lab-tracker'
    if path.startswith('spectrum-bench'):
        return 'ray-garden'
    if path.startswith('resonant-ink'):
        return 'resonant-ink'
    if path.startswith('doom'):
        return 'doom'
    if path.startswith('dab'):
        return 'dab'
    if path.endswith('.html') and path[:-5] in apps:
        return path[:-5]
    return None  # shared: index.html, sw.js, README.md, CLAUDE.md, manifests, icons


def commits():
    refs = ['main']
    for n in UNMERGED_PRS:
        ref = 'refs/remotes/origin/pr/%d' % n
        try:
            git('fetch', '-q', 'origin', 'refs/pull/%d/head:%s' % (n, ref))
        except subprocess.CalledProcessError:
            pass
        try:
            git('rev-parse', '--verify', '-q', ref)
            refs.append('main..' + ref)
        except subprocess.CalledProcessError:
            print('warning: could not fetch PR %d' % n, file=sys.stderr)
    seen, out = set(), []
    for r in refs:
        for line in git('log', '--no-merges', '--format=%H%x09%ad%x09%s', '--date=short', *r.split()).splitlines():
            h, d, s = line.split('\t', 2)
            if h not in seen:
                seen.add(h)
                out.append((h, d, s, r != 'main'))
    return out


def pr_numbers():
    """Map commit -> PR number from squash subjects '(#N)' and merge commits."""
    m = {}
    for line in git('log', '--merges', '--format=%H %P%x09%s', 'main').splitlines():
        head, subj = line.split('\t', 1)
        parts = head.split()
        mm = re.search(r'#(\d+)', subj)
        if not mm or len(parts) < 3:
            continue
        for h in git('rev-list', '%s..%s' % (parts[1], parts[2])).split():
            m.setdefault(h, int(mm.group(1)))
    return m


def diff_stats(h):
    """Per file: added characters, added and removed lines, size before the change."""
    files = {}
    parent = git('rev-list', '--parents', '-n1', h).split()[1:2]
    out = git('show', '--format=', '--unified=0', '--no-color', '--no-renames', h)
    cur = None
    for line in out.splitlines():
        if line.startswith('diff --git'):
            cur = line.split(' b/', 1)[1]
            files[cur] = {'add_chars': 0, 'add': 0, 'del': 0, 'binary': False}
        elif cur is None:
            continue
        elif line.startswith('Binary files'):
            files[cur]['binary'] = True
        elif line.startswith('+') and not line.startswith('+++'):
            files[cur]['add'] += 1
            files[cur]['add_chars'] += len(line) - 1
        elif line.startswith('-') and not line.startswith('---'):
            files[cur]['del'] += 1
    for p, f in files.items():
        f['before'] = 0
        if parent:
            try:
                f['before'] = int(git('cat-file', '-s', '%s:%s' % (parent[0], p)).strip())
            except subprocess.CalledProcessError:
                pass
    return files


def main():
    apps = read_apps()
    prmap = pr_numbers()
    A = defaultdict(lambda: {'commits': 0, 'prs': set(), 'add_lines': 0, 'del_lines': 0, 'written': 0.0,
                             'input': 0.0, 'output': 0.0, 'first': None, 'last': None, 'unmerged': 0})
    daily = defaultdict(lambda: defaultdict(float))
    rounds = []
    for h, date, subj, unmerged in commits():
        files = {p: f for p, f in diff_stats(h).items() if not f['binary'] and not SKIP.search(p)}
        if not files:
            continue
        own = defaultdict(lambda: {'chars': 0, 'add': 0, 'del': 0, 'before': 0})
        shared = {'chars': 0, 'add': 0, 'del': 0, 'before': 0}
        for p, f in files.items():
            a = app_of(p, apps)
            t = own[a] if a else shared
            t['chars'] += f['add_chars']; t['add'] += f['add']; t['del'] += f['del']; t['before'] += f['before']
        if len(own) >= LAB_WIDE_MIN_APPS or not own or LAB_SUBJECT.search(subj):
            for a, t in list(own.items()):
                for k in shared: shared[k] += t[k]
            own = {'lab': shared}
        else:
            tot = sum(t['chars'] + t['add'] + t['del'] for t in own.values()) or 1
            for a, t in own.items():
                share = (t['chars'] + t['add'] + t['del']) / tot
                for k in shared: t[k] += shared[k] * share
        for a, t in own.items():
            written = t['chars'] / CHARS_PER_TOKEN
            read = min(t['before'] / CHARS_PER_TOKEN, READ_CAP)
            steps = BASE_STEPS + STEPS_PER_1K * written / 1000
            inp = steps * (BASE_CONTEXT + read + written / 2)
            outp = written * OUTPUT_FACTOR
            s = A[a]
            s['commits'] += 1
            s['unmerged'] += int(unmerged)
            if h in prmap: s['prs'].add(prmap[h])
            for n in re.findall(r'\(#(\d+)\)', subj): s['prs'].add(int(n))
            s['add_lines'] += round(t['add']); s['del_lines'] += round(t['del'])
            s['written'] += written; s['input'] += inp; s['output'] += outp
            s['first'] = min(s['first'] or date, date); s['last'] = max(s['last'] or date, date)
            daily[date][a] += inp + outp
            rounds.append({'date': date, 'app': a, 'tokens': round(inp + outp), 'title': subj[:90], 'unmerged': unmerged})

    P = defaultdict(lambda: {'messages': 0, 'words': 0, 'chars': 0, 'files': 0, 'questions': 0, 'longest': 0, 'sizes': []})
    pdoc = json.load(open(PROMPTS, encoding='utf-8'))
    for m in pdoc['messages']:
        p = P[m['app']]
        p['messages'] += 1; p['words'] += m['words']; p['chars'] += m['chars']; p['files'] += m['files']
        p['questions'] += m['question']; p['longest'] = max(p['longest'], m['words']); p['sizes'].append(m['words'])

    out_apps = []
    for key in list(apps) + [k for k in list(A) + list(P) if k not in apps]:
        meta = apps.get(key, {'name': key.replace('-', ' ').title(), 'accent': '#9aa', 'ground': '#0a0a0c'})
        s, p = A.get(key), P.get(key)
        if not s and not p:
            continue
        size = 0
        if meta.get('href') and os.path.exists(os.path.join(ROOT, meta['href'])):
            size = os.path.getsize(os.path.join(ROOT, meta['href']))
        tok = round(s['input'] + s['output']) if s else 0
        words = p['words'] if p else 0
        out_apps.append({
            'key': key, 'name': meta['name'], 'href': meta.get('href'), 'accent': meta['accent'], 'ground': meta['ground'],
            'origin': ORIGIN.get(key),
            'tokens': tok, 'input': round(s['input']) if s else 0, 'output': round(s['output']) if s else 0,
            'written': round(s['written']) if s else 0,
            'commits': s['commits'] if s else 0, 'unmerged': s['unmerged'] if s else 0,
            'prs': sorted(s['prs']) if s else [],
            'added': s['add_lines'] if s else 0, 'removed': s['del_lines'] if s else 0,
            'first': s['first'] if s else None, 'last': s['last'] if s else None, 'page_bytes': size,
            'messages': p['messages'] if p else 0, 'words': words, 'files': p['files'] if p else 0,
            'questions': p['questions'] if p else 0, 'longest': p['longest'] if p else 0,
            'avg_words': round(words / p['messages'], 1) if p and p['messages'] else 0,
            'prompt_sizes': p['sizes'] if p else [],
            'tokens_per_word': round(tok / words) if words else None,
        })
    out_apps.sort(key=lambda a: -a['tokens'])
    totals = {k: sum(a[k] for a in out_apps) for k in ('tokens', 'input', 'output', 'written', 'commits', 'added', 'removed', 'messages', 'words', 'files')}
    totals['apps'] = len([a for a in out_apps if a['href']])
    totals['prs'] = len({n for a in out_apps for n in a['prs']})
    doc = {
        'generated': git('log', '-1', '--format=%ad', '--date=short', 'main').strip(),
        'prompts_exported': pdoc.get('exported'),
        'model': {'chars_per_token': CHARS_PER_TOKEN, 'output_factor': OUTPUT_FACTOR, 'read_cap': READ_CAP,
                  'base_steps': BASE_STEPS, 'steps_per_1k': STEPS_PER_1K, 'base_context': BASE_CONTEXT,
                  'unmerged_prs': UNMERGED_PRS, 'lab_wide_min_apps': LAB_WIDE_MIN_APPS},
        'totals': totals,
        'apps': out_apps,
        'daily': [{'date': d, 'apps': {k: round(v) for k, v in sorted(daily[d].items())}} for d in sorted(daily)],
        'rounds': sorted(rounds, key=lambda r: r['date']),
    }
    with open(OUT, 'w', encoding='utf-8') as fh:
        json.dump(doc, fh, separators=(',', ':'))
    print('wrote %s: %d apps, %s estimated tokens, %d prompts' % (os.path.relpath(OUT, ROOT), len(out_apps),
          format(totals['tokens'], ','), totals['messages']))


if __name__ == '__main__':
    main()
