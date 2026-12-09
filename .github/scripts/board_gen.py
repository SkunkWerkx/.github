"""hyper-board.yml, written from the workflows it replaces off a pull request.

A pull request runs one leg of what it touched, each binding its own job (hyper-core.yml, the
hyper-test-<binding>.yml family, hyper-build-wheels.yml's build-wheels). A board runs every binding
on every platform, and as one job per binding and platform that was 70 runners for 8 platforms:
the runners, not the minutes, were what a board could not get (macOS jobs dropped unallocated).
hyper-board.yml runs the same steps as one job per platform:

  leg          the five desktop RIDs: the core, then Go, Java, TypeScript, R, Python, C#, Swift,
               Ruby, then the RID's wheel
  leg-musl     the two musl RIDs: the core, then every binding with a musl story, then the wheel
  leg-osx-x64  the core for x86_64 under Rosetta, Java's JNI, the Node addon, the wheel
  go-big-endian  Go's s390x run, as it was

Nothing is written twice. This script reads each source job's steps as text and writes them into
the board's job in SOURCES order, changing only what one job for many needs:

  * the first three steps (the checkouts) are the job's, once;
  * a step's `id` and every `steps.<id>` that reads it take the source's tag (`java_companions`);
  * every step after the core's runs when the core stood, its source is switched on, the RID is
    one the source has, and no earlier step of its own source failed, so one binding's failure
    neither hides the next binding's result nor lets its own later steps run on a broken state;
  * a source job's `env` is each of its steps', and a step that took its shell from the runner's
    default names it;
  * an input two sources declare differently keeps the first's name, and the later source's is
    `<tag>_<name>` (WHEELS: python_freethreaded_version).

A fetch-companions `leg` stays the source's own (`hyper-test-java.yml:test:<rid>`): the board runs
that leg's steps, and companion_map already knows what that leg takes.

  board_gen.py            prints the workflow
  board_gen.py --write    writes .github/workflows/hyper-board.yml
  board_gen.py --check    exits 1 if the file is not what this prints (test_hyper_board runs it)
"""
import json
from pathlib import Path
import re
import sys

import workflow_steps

GITHUB = Path(__file__).resolve().parents[1]
WORKFLOWS = GITHUB / 'workflows'
BOARD = WORKFLOWS / 'hyper-board.yml'
BINDINGS = ('go', 'java', 'typescript', 'r', 'python', 'csharp', 'swift', 'ruby')
WHEELS = ('hyper-build-wheels.yml', 'build-wheels', 'wheels')


def _binding(name, job):
    return (f'hyper-test-{name}.yml', job, name)


# kind -> (the RIDs it runs, its sources in order: (workflow, job, tag)). The first source is the
# core: its job-level `if` is the board job's, and its steps run ungated.
SOURCES = {
    'leg': (('linux-x64', 'linux-arm64', 'osx-arm64', 'win-x64', 'win-arm64'),
            [('hyper-core.yml', 'core', 'core')] + [_binding(b, 'test') for b in BINDINGS] + [WHEELS]),
    'leg-musl': (('linux-musl-x64', 'linux-musl-arm64'),
                 [('hyper-core.yml', 'core-musl', 'core')]
                 + [_binding(b, 'test-musl') for b in ('go', 'java', 'typescript', 'python', 'csharp', 'ruby')] + [WHEELS]),
    'leg-osx-x64': (('osx-x64',),
                    [('hyper-core.yml', 'core-osx-x64', 'core'), _binding('java', 'test-osx-x64'),
                     _binding('typescript', 'test-osx-x64'), WHEELS]),
}
VERBATIM = (('hyper-test-go.yml', 'test-big-endian', 'go-big-endian'),)
TIMEOUTS = {'leg': 150, 'leg-musl': 120, 'leg-osx-x64': 60}
NAMES = {'leg': '${{ matrix.rid }}', 'leg-musl': '${{ matrix.rid }}', 'leg-osx-x64': 'osx-x64'}
SHARED = ('actions/checkout', 'Validate Forge workflow revision', 'Check out the executing Forge revision')
STATUS = re.compile(r'\b(always|failure|success|cancelled)\(\)')
READY = 'core_ready'


def job_text(text, job):
    """The lines of one job's block, without its `  job:` line."""
    lines = text.split('\n')
    start = lines.index(f'  {job}:')
    end = next((i for i in range(start + 1, len(lines)) if re.match(r'^(  \S|\S)', lines[i])), len(lines))
    return lines[start + 1:end]


def step_blocks(lines):
    """A job's steps as text blocks, a step's leading comment with the step it documents."""
    at = lines.index('    steps:')
    body = lines[at + 1:]
    while body and not body[-1].strip():
        body.pop()
    blocks, current = [], []
    for line in body:
        if line.startswith('      - ') and any(x.startswith('      - ') for x in current):
            tail = []
            while current and (not current[-1].strip() or current[-1].lstrip().startswith('#') and current[-1].startswith('      #')):
                tail.insert(0, current.pop())
            blocks.append(current)
            current = tail
        current.append(line)
    blocks.append(current)
    return blocks


def rows_of(job, crate='{0}'):
    """A source job's release matrix rows, `{0}` where the crate's name goes."""
    matrix = (job.get('strategy') or {}).get('matrix')
    if matrix is None:
        return None
    include = matrix.get('include') if isinstance(matrix, dict) else matrix
    if isinstance(include, list):
        return [dict(row) for row in include]
    found = re.search(r"\|\| '(\[.*\])'", str(include))
    if not found:
        raise ValueError(f'a matrix this script cannot read: {include!r}')
    text = found[1]
    if 'format(' in str(include):
        text = text.replace('{{', '{').replace('}}', '}')
    return json.loads(text)


def inputs_of(text):
    """{name: its lines} for a workflow's workflow_call inputs, as written."""
    lines = text.split('\n')
    start = lines.index('    inputs:')
    out, name = {}, None
    for line in lines[start + 1:]:
        if line.strip() and not line.startswith('      '):
            break
        found = re.match(r'^      ([\w-]+):\s*$', line)
        if found:
            name = found[1]
            out[name] = []
        if name:
            out[name].append(line)
    for block in out.values():
        while block and not block[-1].strip():
            block.pop()
    return out


class Source:
    def __init__(self, workflow, job, tag):
        self.workflow, self.job_name, self.tag = workflow, job, tag
        self.text = (WORKFLOWS / workflow).read_text()
        self.data = workflow_steps.load(WORKFLOWS / workflow)
        self.job = self.data['jobs'][job]
        self.blocks = step_blocks(job_text(self.text, job))
        self.steps = self.job['steps']
        assert len(self.blocks) == len(self.steps), (workflow, job, len(self.blocks), len(self.steps))
        for step, name in zip(self.steps, SHARED):
            assert name in (step.get('name'), str(step.get('uses', '')).split('@')[0]), (workflow, job, name)
        self.rows = rows_of(self.job)
        self.inputs = (self.data['on']['workflow_call'].get('inputs') or {})
        self.renamed = {}

    def condition(self):
        return self.job.get('if')


def spec(declared):
    return ((declared or {}).get('type'), (declared or {}).get('default'))


def union_inputs(sources):
    """(the board's inputs as lines, per source its renames): first declaration wins; a later
    source that declares a name with another type or default gets `<tag>_<name>`."""
    seen, lines, done = {}, [], set()
    for source in sources:
        if source.workflow in done:
            source.renamed = next(s.renamed for s in sources if s.workflow == source.workflow and s is not source)
            continue
        done.add(source.workflow)
        written = inputs_of(source.text)
        for name, declared in source.inputs.items():
            if name not in seen:
                seen[name] = spec(declared)
                lines += written[name]
            elif seen[name] != spec(declared):
                new = f'{source.tag}_{name}'
                source.renamed[name] = new
                assert new not in seen, new
                seen[new] = spec(declared)
                lines += [f'      {new}:'] + written[name][1:]
    return lines


def rename_inputs(text, renamed):
    for old, new in renamed.items():
        text = re.sub(rf'(?<![\w.])inputs\.{re.escape(old)}(?![\w-])', f'inputs.{new}', text)
    return text


def merged_rows(rids, sources, kind):
    """One row per RID with every source's fields, and per source the RIDs it has no row for."""
    rows = {rid: {'rid': rid} for rid in rids}
    missing = {}
    for source in sources:
        if source.rows is None:
            continue
        have = {row['rid']: row for row in source.rows if row.get('rid') in rids}
        missing[id(source)] = [rid for rid in rids if rid not in have]
        for rid, row in have.items():
            for key, value in row.items():
                if rows[rid].setdefault(key, value) != value:
                    raise ValueError(f'{kind} {rid}: {key} is {rows[rid][key]!r} and, in {source.workflow}:{source.job_name}, {value!r}')
    # A field only another kind's row carries (the osx-x64 wheel's python_arch) is empty here, as
    # a matrix value a row lacks is in the source.
    for source in sources:
        for row in source.rows or []:
            for key in row:
                for rid in rids:
                    rows[rid].setdefault(key, '')
    return [rows[rid] for rid in rids], missing


def matrix_value(value):
    if isinstance(value, str) and '{0}' in value:
        return '${{ format(\'' + value + '\', inputs.crate) }}'
    return value


def unwrap(expression):
    expression = expression.strip()
    found = re.fullmatch(r'\$\{\{(.*)\}\}', expression, re.S)
    return (found[1] if found else expression).strip()


def read_if(block):
    """(the step's `if` as one expression or None, the block without it)."""
    for i, line in enumerate(block):
        found = re.match(r'^        if:\s*(.*)$', line)
        if not found:
            continue
        value, j = found[1], i + 1
        if value in ('>-', '>', '|', '|-'):
            parts = []
            while j < len(block) and (block[j].startswith('          ') or not block[j].strip()):
                parts.append(block[j].strip())
                j += 1
            value = ' '.join(p for p in parts if p)
        return unwrap(value), block[:i] + block[j:]
    return None, block


def first_line(block):
    return next(i for i, line in enumerate(block) if line.startswith('      - '))


def gate(source, kind, gated, rids_missing, job_env, needs_shell):
    """The source's step blocks, rewritten for the board's job."""
    ids = [step.get('id') for step in source.steps]
    own = [i for i in ids if i]
    out, earlier = [], []
    for index, (block, step) in enumerate(zip(source.blocks, source.steps)):
        if index < len(SHARED) and gated:
            continue
        block = list(block)
        text = '\n'.join(block)
        for name in own:
            text = re.sub(rf'(?<![\w.])steps\.{re.escape(name)}(?![\w-])', f'steps.{source.tag}_{name}', text)
            text = re.sub(rf'^        id: {re.escape(name)}$', f'        id: {source.tag}_{name}', text, flags=re.M)
        text = rename_inputs(text, source.renamed)
        block = text.split('\n')
        if index < len(SHARED):
            out.append(block)
            continue
        step_id = f'{source.tag}_{step["id"]}' if step.get('id') else f'{source.tag}_{index}'
        at = first_line(block)
        if not step.get('id'):
            block.insert(at + 1, f'        id: {step_id}')
        if gated:
            own_if, block = read_if(block)
            for name in own:
                own_if = own_if and re.sub(rf'(?<![\w.])steps\.{re.escape(name)}(?![\w-])', f'steps.{source.tag}_{name}', own_if)
            parts = ['!cancelled()', f"steps.{READY}.outcome == 'success'"]
            if source.condition():
                parts.append(f'({rename_inputs(unwrap(str(source.condition())), source.renamed)})')
            parts += [f"matrix.rid != '{rid}'" for rid in rids_missing]
            if earlier and not (own_if and STATUS.search(own_if)):
                slots = ' '.join('{%d}' % n for n in range(len(earlier)))
                parts.append(f"!contains(format('{slots}', {', '.join(f'steps.{e}.outcome' for e in earlier)}), 'failure')")
            if own_if:
                parts.append(f'({own_if})')
            at = first_line(block)
            where = next(i for i, line in enumerate(block) if line.startswith('        id: '))
            block.insert(max(at, where) + 1, '        if: ${{ ' + ' && '.join(parts) + ' }}')
        if job_env:
            have = next((i for i, line in enumerate(block) if line == '        env:'), None)
            wanted = [(k, v) for k, v in job_env.items() if not any(re.match(rf'^          {re.escape(k)}:', x) for x in block)]
            lines = [f'          {k}: {rename_inputs(str(v), source.renamed)}' for k, v in wanted]
            if have is None:
                where = next(i for i, line in enumerate(block) if line.startswith('        id: '))
                block[where + 1:where + 1] = ['        env:'] + lines
            else:
                block[have + 1:have + 1] = lines
        if needs_shell and 'run' in step and 'shell' not in step:
            where = next(i for i, line in enumerate(block) if re.match(r'^      (- |  )run:', line))
            if block[where].startswith('      - run:'):
                raise ValueError(f'{source.workflow}:{source.job_name}: a step that starts with run:')
            block.insert(where, '        shell: bash -e {0}')
        earlier.append(step_id)
        out.append(block)
    return out


def job_lines(kind):
    rids, listed = SOURCES[kind]
    sources = [Source(*entry) for entry in listed]
    return kind, rids, sources


def generate():
    kinds = [job_lines(kind) for kind in SOURCES]
    every = [source for _kind, _rids, sources in kinds for source in sources]
    inputs = union_inputs(every)
    out = [
        'name: "HyperForge — the board: every binding on a platform, one job per platform"',
        '',
        '# WRITTEN BY .github/scripts/board_gen.py from hyper-core.yml, the hyper-test-<binding>.yml',
        "# family and hyper-build-wheels.yml's build-wheels job: change those, then run",
        '#',
        '#     python3 .github/scripts/board_gen.py --write',
        '#',
        '# test_hyper_board.py fails while this file is not what the script prints. board_gen.py has',
        '# what the board is, which steps go where and what it changes in them; the steps themselves',
        '# are documented where they are written.',
        'on:',
        '  workflow_call:',
        '    inputs:',
    ] + inputs + ['', 'jobs:']
    for kind, rids, sources in kinds:
        core = sources[0]
        rows, missing = merged_rows(rids, sources, kind)
        out.append(f'  {kind}:')
        if core.condition():
            out.append(f'    if: {core.condition()}')
        out.append(f'    name: {NAMES[kind]}')
        out += ['    strategy:', '      fail-fast: false', '      matrix:', '        include:']
        for row in rows:
            first = True
            for key, value in row.items():
                out.append(f'          {"- " if first else "  "}{key}: {json.dumps(matrix_value(value))}')
                first = False
        out += ['    runs-on: ${{ matrix.os }}', f'    timeout-minutes: {TIMEOUTS[kind]}',
                '    defaults:', '      run:', '        shell: bash', '    steps:']
        for n, source in enumerate(sources):
            blocks = gate(source, kind, gated=n > 0, rids_missing=missing.get(id(source), []),
                          job_env=source.job.get('env') or {}, needs_shell=not source.job.get('defaults'))
            out.append(f'      # ---- {source.workflow}: {source.job_name} ----')
            for block in blocks:
                out += block
                out.append('')
            if n == 0:
                out += ['      # Every step below waits on this one: without the core no binding has anything to load.',
                        "      - name: The core stands", f'        id: {READY}',
                        '        run: echo "the core built and passed on ${{ matrix.rid }}"', '']
        out += ['      - name: Disk left', '        if: always()', '        run: df -h . || true', '']
    for workflow, job, name in VERBATIM:
        out.append(f'  {name}:')
        body = job_text((WORKFLOWS / workflow).read_text(), job)
        while body and not body[-1].strip():
            body.pop()
        out += body + ['']
    return '\n'.join(out).rstrip('\n') + '\n'


def main(argv):
    text = generate()
    if '--write' in argv:
        BOARD.write_text(text)
    elif '--check' in argv:
        if not BOARD.is_file() or BOARD.read_text() != text:
            print('hyper-board.yml is not what board_gen.py writes: run board_gen.py --write', file=sys.stderr)
            return 1
    else:
        sys.stdout.write(text)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
