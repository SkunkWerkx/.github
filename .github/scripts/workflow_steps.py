"""The steps a job runs, for the tests that read them.

A binding's steps live in one local action (`suite-<name>`, SPLICED) that two workflows call:
the binding's own, one leg on a pull request, and the board's, every binding on a leg. A test
that read `jobs.<job>.steps` would see one `uses:` there, so `flatten` puts the action's steps
back where the call is, each `${{ inputs.x }}` replaced by what the call passed (or the input's
default), and does the same for a spliced action another one calls. What comes back reads as
the job did when the steps were its own: a fetch's `leg` names the calling workflow and its
`matrix.rid`, a script's `${{ inputs.crate }}` is the workflow's.

An input the call passes by one name of its own (`rid: ${{ matrix.rid }}`) reads as that name
wherever the action uses it, inside an `if:` too. What stays the action's is what a composite
changes: a boolean input is a string there, so `inputs.lint` of the workflow is `inputs.lint ==
'true'` of the action, and a test reads those words.

`php-ext-leg` and `pie-install` are spliced too, though one job calls each once per zip its
platform ships (a slot):
the first call's steps stand where it is, in that slot's words (`matrix.slots[0].minor`), and
each later call stays the one step it is, so a step is found once and a count is the job's.

Every other local action (fetch-companions, musl-suite, static-libs) is one step of a job and
stays one step here.
"""
from pathlib import Path
import copy
import re

import yaml_lite

GITHUB = Path(__file__).resolve().parents[1]
WORKFLOWS = GITHUB / 'workflows'
ACTIONS = GITHUB / 'actions'
LOCAL_ACTION = './.hyperforge/.github/actions/'
# The actions that are a job's steps, moved: by prefix, and by name where the name was taken.
SPLICED_PREFIX = 'suite-'
SPLICED_NAMES = frozenset({'php-ext-leg', 'pie-install'})
INPUT = re.compile(r'\$\{\{ inputs\.([\w-]+) \}\}')
SPAN = re.compile(r'\$\{\{(.*?)\}\}', re.S)
NAME = re.compile(r'(?<![\w.])inputs\.([\w-]+)')
TRUTH = re.compile(r"(?<![\w.])((?:matrix|inputs)\.[\w-]+) (==|!=) 'true'")
PATH = re.compile(r'\$\{\{ ((?:matrix|inputs|steps)\.[\w.\[\]-]+) \}\}')
_cache = {}


def load(path):
    """A workflow or action file, parsed once per content."""
    text = Path(path).read_text()
    key = (str(path), text)
    if key not in _cache:
        _cache[key] = yaml_lite.load(text)
    return copy.deepcopy(_cache[key])


def local_name(step):
    """The local action a step calls, by directory name, or None."""
    uses = str(step.get('uses', ''))
    return uses[len(LOCAL_ACTION):] if uses.startswith(LOCAL_ACTION) else None


def spliced(step):
    name = local_name(step)
    return name is not None and (name.startswith(SPLICED_PREFIX) or name in SPLICED_NAMES)


def spliced_actions():
    """Every spliced action that exists, by name."""
    return sorted(p.parent.name for p in ACTIONS.glob('*/action.yml')
                  if p.parent.name.startswith(SPLICED_PREFIX) or p.parent.name in SPLICED_NAMES)


def action(name, actions=ACTIONS):
    return load(Path(actions) / name / 'action.yml')


def resolve(value, given, expression=False, booleans=frozenset()):
    """`value` as the calling job would write it. Each whole `${{ inputs.x }}` becomes
    `given[x]`. Inside a longer expression (an `if:`, or a `${{ }}` that holds more than the
    one name) `inputs.x` becomes the caller's own name for it when the call passed exactly one
    (`${{ matrix.rid }}`, `${{ inputs.crate }}`); a literal or a computed value is left as the
    action wrote it, as is an input the call left out and the action gave no default."""
    if isinstance(value, str):
        value = INPUT.sub(lambda m: _text(given[m.group(1)]) if m.group(1) in given else m.group(0), value)
        if expression and '${{' not in value:
            return _rename(value, given, booleans)
        return SPAN.sub(lambda m: '${{' + _rename(m.group(1), given, booleans) + '}}', value)
    if isinstance(value, dict):
        return {k: resolve(v, given, k == 'if', booleans) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve(v, given, booleans=booleans) for v in value]
    return value


def _rename(expression, given, booleans):
    def sub(match):
        passed = PATH.fullmatch(_text(given.get(match.group(1), '')))
        return passed.group(1) if passed else match.group(0)
    renamed = NAME.sub(sub, expression)

    def truth(match):
        if match.group(1) not in booleans:
            return match.group(0)
        return match.group(1) if match.group(2) == '==' else '!' + match.group(1)
    return TRUTH.sub(truth, renamed)


def _text(value):
    """What an input's value reads as in an expression's place: GitHub passes every input of a
    composite action as a string."""
    if isinstance(value, bool):
        return 'true' if value else 'false'
    return '' if value is None else str(value)


def given_to(call, data, outer=None):
    """What a call gives an action's inputs: the action's defaults, then the call's `with`, each
    read through the inputs the caller itself was given."""
    given = {k: (v or {}).get('default', '') for k, v in (data.get('inputs') or {}).items()}
    given.update(call.get('with') or {})
    return {k: resolve(v, outer) if outer is not None else v for k, v in given.items()}


def expand(steps, outer=None, chain=(), actions=ACTIONS, booleans=frozenset()):
    """(step, chain) for every step a job runs: `chain` is the spliced calls the step is inside,
    outermost first, () for a step of the job's own. A spliced call is not itself yielded, but
    for a second call of the same action in one list of steps, which is (php-ext-leg's slots)."""
    seen = set()
    for step in steps or []:
        step = resolve(step, outer, booleans=booleans) if outer is not None else step
        if not spliced(step) or local_name(step) in seen:
            yield step, chain
            continue
        name = local_name(step)
        seen.add(name)
        assert name not in [local_name(c) for c in chain], f'{name} calls itself'
        data = action(name, actions)
        yield from expand(data['runs'].get('steps') or [], given_to(step, data), chain + (step,), actions, booleans)


def flatten(steps, actions=ACTIONS, booleans=frozenset()):
    """The steps a job runs, spliced actions' steps in the place of their calls. `actions` is
    the directory the actions are read from: the Forge's own, or a copy's; `booleans`, the
    calling workflow's boolean inputs (`boolean_inputs`)."""
    return [step for step, _chain in expand(steps, actions=actions, booleans=booleans)]


def boolean_inputs(data):
    """A workflow's boolean inputs as an expression names them: `inputs.lint`."""
    on = data.get('on') if isinstance(data, dict) else None
    inputs = ((on.get('workflow_call') or {}) if isinstance(on, dict) else {}).get('inputs') or {}
    return frozenset(f'inputs.{k}' for k, v in inputs.items() if (v or {}).get('type') == 'boolean')


def job(workflow, name):
    """One job of a Forge workflow, its steps flattened."""
    return jobs(workflow)[name]


def jobs(workflow):
    """Every job of a Forge workflow by name, steps flattened."""
    return workflow_(WORKFLOWS / workflow).get('jobs') or {}


def workflow(path, encoding=None):
    """A workflow file with every job's steps flattened; any other YAML file (an action's own
    action.yml) as it is written. What the tests load a file with, so a step is found wherever
    its job keeps it."""
    data = load(path)
    if isinstance(data, dict) and isinstance(data.get('jobs'), dict):
        booleans = boolean_inputs(data)
        for value in data['jobs'].values():
            if isinstance(value, dict) and 'steps' in value:
                value['steps'] = flatten(value['steps'], booleans=booleans)
    return data


workflow_ = workflow


def text(path, encoding=None, errors=None):
    """A workflow's text followed by the text of every spliced action its jobs call: what a
    test that searches a workflow for a string searches. The actions' text is as written, so
    an expression there names `inputs.x` where the workflow's own step named `matrix.x`."""
    path = Path(path)
    own = path.read_text(encoding=encoding, errors=errors)
    if path.parent != WORKFLOWS or path.suffix != '.yml':
        return own
    data = load(path)
    if not (isinstance(data, dict) and isinstance(data.get('jobs'), dict)):
        return own
    seen = []

    def walk(steps_):
        for step in steps_ or []:
            if spliced(step) and local_name(step) not in seen:
                seen.append(local_name(step))
                walk(action(local_name(step))['runs'].get('steps'))
    for value in data['jobs'].values():
        if isinstance(value, dict):
            walk(value.get('steps'))
    return own + ''.join('\n' + (ACTIONS / name / 'action.yml').read_text() for name in seen)


def steps(workflow, name):
    return job(workflow, name)['steps']


def index(job_steps, name):
    """Where the step of that name is; a name two steps share is a test's mistake."""
    found = [i for i, step in enumerate(job_steps) if step.get('name') == name]
    assert len(found) == 1, f'{name!r}: {len(found)} steps'
    return found[0]


def named(job_steps, name):
    return job_steps[index(job_steps, name)]
