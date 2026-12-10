#!/usr/bin/env python3
# Added for the sealed build: prints a test summary and a per-reason skip report as the last
# output of the test job, aggregated from every module's surefire/failsafe XML reports.
# Generic assumption messages ("assumption is not true", ...) are expanded with the assume*()
# condition found in the test's source (the test method, the helpers it calls, or the class's
# @BeforeAll/@BeforeEach setup) so every skip carries its actual reason.
import collections
import glob
import os
import re
import sys
import xml.etree.ElementTree as ET

GENERIC = re.compile(r'^(Assumption failed: assumption is not (true|false)|assumption was not met due to: ?'
                     r'|Not expected|no reason given)$')
ASSUME = re.compile(r'\bassume(That|True|False)?\s*\(')
DECL = re.compile(r'^\s*(?:@\w+(?:\([^)]*\))?\s+)*(?:(?:public|protected|private|static|final|synchronized|abstract)\s+)*'
                  r'(?:<[^>]+>\s+)?[\w.<>\[\]?, ]+?\s+(\w+)\s*\([^;]*$')
CALL = re.compile(r'\b([a-z]\w*)\s*\(')
KEYWORDS = {'if', 'for', 'while', 'switch', 'catch', 'synchronized', 'return', 'new', 'super', 'this'}

files = {}          # class simple name -> [paths]
decls = collections.defaultdict(list)   # method name -> [(path, line index)]
lines_of = {}
for p in glob.glob('**/src/*/java/**/*.java', recursive=True):
    files.setdefault(os.path.basename(p)[:-5], []).append(p)
    lines = open(p, encoding='utf-8', errors='replace').read().splitlines()
    lines_of[p] = lines
    for i, l in enumerate(lines):
        m = DECL.match(l)
        if m and m.group(1) not in KEYWORDS:
            decls[m.group(1)].append((p, i))


def body_at(path, i):
    lines, depth, out, started = lines_of[path], 0, [], False
    for l in lines[i:]:
        out.append(l)
        depth += l.count('{') - l.count('}')
        started = started or '{' in l
        if started and depth <= 0:
            break
    return out


def find_method(chain, name):
    """Declaration of `name`, preferring the test class and its superclasses."""
    cands = decls.get(name, [])
    for p in chain + [c[0] for c in cands[:1]]:
        overloads = [body_at(path, i) for path, i in cands if path == p]
        if overloads:
            return p, [l for o in overloads for l in o]
    return None, None


def class_chain(cls):
    chain, seen = [], set()
    while cls and cls not in seen and len(chain) < 5:
        seen.add(cls)
        paths = files.get(cls)
        if not paths:
            break
        chain.append(paths[0])
        m = re.search(r'\bclass\s+' + re.escape(cls) + r'\b[^{]*?\bextends\s+([\w.]+)', '\n'.join(lines_of[paths[0]]))
        cls = m.group(1).split('.')[-1] if m else None
    return chain


def assume_lines(body):
    found = []
    for j, l in enumerate(body):
        s = l.strip()
        if s.startswith('import ') or s.startswith('//') or s.startswith('*'):
            continue
        if ASSUME.search(s) and not DECL.match(l):
            found.append(s.rstrip(';{ '))
        elif 'TestAbortedException(' in s:
            comments = [c.strip().lstrip('/').strip() for c in body[max(0, j - 4):j] if c.strip().startswith('//')]
            found.append(' '.join(comments) or s)
    return list(dict.fromkeys(found))


memo = {}


def explain(classname, method):
    cls = classname.split('.')[-1].split('$')[0]
    key = (cls, method)
    if key in memo:
        return memo[key]
    chain = class_chain(cls)
    result = None
    path, body = find_method(chain, method) if method != classname else (None, None)
    if body:
        result = assume_lines(body) or None
        frontier, seen = [body], {method}
        for _ in range(2):
            if result:
                break
            nxt = []
            for b in frontier:
                for callee in dict.fromkeys(CALL.findall('\n'.join(b[1:]))):
                    if callee in seen or callee in KEYWORDS:
                        continue
                    seen.add(callee)
                    _, sub = find_method(chain, callee)
                    if not sub:
                        continue
                    found = assume_lines(sub)
                    if found:
                        result = ['%s(): %s' % (callee, x) for x in found]
                        break
                    nxt.append(sub)
                if result:
                    break
            frontier = nxt
    if not result:
        # Class-level assumptions (@BeforeAll / @BeforeEach / static setup) in the class or a superclass.
        for p in chain:
            found = assume_lines(lines_of[p])
            if found:
                result = ['class %s setup: %s' % (os.path.basename(p)[:-5], x) for x in found[:3]]
                break
    memo[key] = ('source condition: ' + ' && '.join(result)) if result else None
    return memo[key]


tot = collections.Counter()
skipped = collections.defaultdict(collections.OrderedDict)
for f in glob.glob('**/target/*-reports/TEST-*.xml', recursive=True):
    try:
        root = ET.parse(f).getroot()
    except ET.ParseError:
        continue
    for tc in root.iter('testcase'):
        tot['run'] += 1
        if tc.find('failure') is not None:
            tot['failures'] += 1
        elif tc.find('error') is not None:
            tot['errors'] += 1
        elif tc.find('skipped') is not None:
            tot['skipped'] += 1
            sk = tc.find('skipped')
            reason = (sk.get('message') or (sk.text or '').strip() or 'no reason given').splitlines()[0].strip()
            cls = tc.get('classname', '')
            method = re.split(r'[{(\[]', tc.get('name', ''))[0]
            if GENERIC.match(reason):
                reason = '%s; %s' % (reason, explain(cls, method) or 'condition not found in source')
            reason = reason[:300]
            name = cls.split('.')[-1] + ('' if method == cls else '.' + method)
            skipped[reason][name] = skipped[reason].get(name, 0) + 1

print('=== Skipped tests by reason (one line per reason; xN = skipped test invocations) ===')
notes = os.environ.get('SKIP_NOTES', '').strip()
if notes:
    print('Environment notes: ' + notes)
for reason, names in sorted(skipped.items(), key=lambda kv: -sum(kv[1].values())):
    items = ['%s%s' % (n, '' if c == 1 else ' (x%d)' % c) for n, c in names.items()]
    shown = ', '.join(items[:5]) + (' ... (+%d more methods)' % (len(items) - 5) if len(items) > 5 else '')
    print('SKIPPED x%d [%s]: %s' % (sum(names.values()), reason, shown))
passed = tot['run'] - tot['failures'] - tot['errors'] - tot['skipped']
print('=== Test summary (all modules, surefire+failsafe XML reports) ===')
print('Tests run: %d, Passed: %d, Failures: %d, Errors: %d, Skipped: %d'
      % (tot['run'], passed, tot['failures'], tot['errors'], tot['skipped']))
sys.stdout.flush()
