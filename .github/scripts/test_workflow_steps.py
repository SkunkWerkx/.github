"""workflow_steps.py, and the rules a suite action keeps so that reading through it is sound.

`flatten` shows a job's steps in the calling job's words, a string boolean of the action as the
workflow's boolean. That is only true while every action compares its booleans to 'true', takes
only what its callers pass, and reads no context a composite lacks; the rules here hold that.
"""
from pathlib import Path
import re
import tempfile
import textwrap
import unittest

import workflow_steps as ws

SPAN = re.compile(r'\$\{\{(.*?)\}\}', re.S)
NAME = re.compile(r'(?<![\w.])inputs\.([\w-]+)')
# A composite action has no `matrix`, `secrets`, `vars` or `needs`; `strategy` is the job's.
ABSENT = re.compile(r'(?<![\w.])(matrix|secrets|vars|needs|strategy)\.')


def conditions_and_values(value, key=None):
    """(expression, whether it is a condition) for every expression in a step: the `if:`, bare
    or wrapped, is a condition; each `${{ }}` elsewhere is a value."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield from conditions_and_values(v, k)
    elif isinstance(value, list):
        for v in value:
            yield from conditions_and_values(v)
    elif isinstance(value, str):
        if key == 'if' and '${{' not in value:
            yield value, True
        else:
            yield from ((span, key == 'if') for span in SPAN.findall(value))


def expressions(value):
    return [expression for expression, _condition in conditions_and_values(value)]


def calls():
    """(workflow name, workflow data, job name, the calling step, the action's data) for every
    call of a spliced action, from a workflow's job or from another spliced action."""
    for path in sorted(ws.WORKFLOWS.glob('*.yml')):
        data = ws.load(path)
        for job_name, job in (data.get('jobs') or {}).items():
            for step in job.get('steps') or []:
                if ws.spliced(step):
                    yield path.name, data, job_name, step, ws.action(ws.local_name(step))


def boolean_inputs_of(name):
    """An action's inputs that carry a boolean: by a 'true'/'false' default, or because a
    workflow passes its own boolean input there."""
    found = {k for k, v in (ws.action(name).get('inputs') or {}).items() if (v or {}).get('default') in ('true', 'false')}
    for _workflow, data, _job, step, _action in calls():
        if ws.local_name(step) != name:
            continue
        booleans = ws.boolean_inputs(data)
        for key, value in (step.get('with') or {}).items():
            passed = re.fullmatch(r'\$\{\{ (inputs\.[\w-]+) \}\}', str(value))
            if passed and passed.group(1) in booleans:
                found.add(key)
    return found


def bare_booleans(name, steps=None, booleans=None):
    """(step, expression) where a boolean input is read as a truth value: always true in a
    composite, where 'false' is a non-empty string."""
    booleans = boolean_inputs_of(name) if booleans is None else booleans
    steps = ws.action(name)['runs']['steps'] if steps is None else steps
    out = []
    for step in steps:
        for expression, condition in conditions_and_values(step):
            if not condition and re.fullmatch(r'\s*inputs\.[\w-]+\s*', expression):
                continue  # a value passed on whole, as the string it is
            for match in NAME.finditer(expression):
                if match.group(1) in booleans and not re.match(r" (==|!=) '(true|false)'", expression[match.end():]):
                    out.append((step.get('name') or step.get('uses'), expression.strip()))
    return out


class Resolve(unittest.TestCase):
    GIVEN = {'rid': '${{ matrix.rid }}', 'crate': '${{ inputs.crate }}', 'lint': '${{ inputs.lint }}',
             'leg': 'hyper-test-x.yml:test:${{ matrix.rid }}', 'computed': "${{ inputs.a && matrix.b == 'c' }}",
             'literal': 'go', 'empty': ''}
    BOOLEANS = frozenset({'inputs.lint'})

    def resolve(self, value, **kw):
        return ws.resolve(value, self.GIVEN, booleans=self.BOOLEANS, **kw)

    def test_a_whole_input_becomes_what_the_call_passed(self):
        self.assertEqual(self.resolve('${{ inputs.leg }}'), 'hyper-test-x.yml:test:${{ matrix.rid }}')
        self.assertEqual(self.resolve('native-${{ inputs.rid }}'), 'native-${{ matrix.rid }}')
        self.assertEqual(self.resolve('cp "lib${{ inputs.crate }}.so" x'), 'cp "lib${{ inputs.crate }}.so" x')
        self.assertEqual(self.resolve('${{ inputs.literal }}'), 'go')
        self.assertEqual(self.resolve('${{ inputs.empty }}'), '')

    def test_an_input_the_call_left_out_stays_as_written(self):
        self.assertEqual(self.resolve('${{ inputs.unknown }}'), '${{ inputs.unknown }}')
        self.assertEqual(self.resolve("inputs.unknown == 'x'", expression=True), "inputs.unknown == 'x'")

    def test_an_if_reads_in_the_callers_names(self):
        step = self.resolve({'if': "inputs.lint == 'true' && inputs.rid == 'linux-x64'", 'run': 'true'})
        self.assertEqual(step['if'], "inputs.lint && matrix.rid == 'linux-x64'")
        step = self.resolve({'if': "${{ inputs.mode != 'pr' && inputs.lint != 'true' }}"})
        self.assertEqual(step['if'], "${{ inputs.mode != 'pr' && !inputs.lint }}")

    def test_only_a_callers_boolean_loses_its_comparison(self):
        # `rid` is not a boolean of the caller's, whatever it is compared to.
        self.assertEqual(self.resolve("inputs.rid == 'true'", expression=True), "matrix.rid == 'true'")
        self.assertEqual(ws.resolve("inputs.lint == 'true'", self.GIVEN, expression=True), "inputs.lint == 'true'")

    def test_a_computed_or_literal_value_is_not_renamed_inside_an_expression(self):
        self.assertEqual(self.resolve("inputs.computed == 'true'", expression=True), "inputs.computed == 'true'")
        self.assertEqual(self.resolve("inputs.literal == 'go'", expression=True), "inputs.literal == 'go'")

    def test_a_run_is_text_outside_its_expressions(self):
        run = 'echo inputs.rid ${{ inputs.rid == \'x\' && inputs.crate || \'\' }}'
        self.assertEqual(self.resolve({'run': run})['run'], "echo inputs.rid ${{ matrix.rid == 'x' && inputs.crate || '' }}")

    def test_the_event_input_is_not_an_action_input(self):
        text = "github.event.inputs.purpose == 'release' && inputs.lint == 'true'"
        self.assertEqual(self.resolve(text, expression=True), "github.event.inputs.purpose == 'release' && inputs.lint")


class Flatten(unittest.TestCase):
    def tree(self, tmp, **actions):
        for name, text in actions.items():
            (Path(tmp) / name).mkdir()
            (Path(tmp) / name / 'action.yml').write_text(textwrap.dedent(text))
        return Path(tmp)

    def test_a_suite_is_spliced_where_it_is_called_and_a_leaf_action_is_one_step(self):
        with tempfile.TemporaryDirectory() as tmp:
            actions = self.tree(tmp, **{'suite-a': '''\
                inputs:
                  rid:
                    required: true
                  flag:
                    required: false
                    default: 'false'
                runs:
                  using: composite
                  steps:
                    - name: one
                      if: inputs.flag == 'true' && inputs.rid == 'x'
                      shell: bash
                      run: echo ${{ inputs.rid }}
                    - name: inner
                      uses: ./.hyperforge/.github/actions/suite-b
                      with:
                        rid: ${{ inputs.rid }}
                    - name: leaf
                      uses: ./.hyperforge/.github/actions/musl-suite
                      with:
                        rid: ${{ inputs.rid }}
                ''', 'suite-b': '''\
                inputs:
                  rid:
                    required: true
                runs:
                  using: composite
                  steps:
                    - name: two
                      shell: bash
                      run: echo ${{ inputs.rid }}
                '''})
            steps = [{'name': 'before', 'run': 'true'},
                     {'name': 'call', 'uses': ws.LOCAL_ACTION + 'suite-a',
                      'with': {'rid': '${{ matrix.rid }}', 'flag': '${{ inputs.flag }}'}},
                     {'name': 'after', 'run': 'true'}]
            flat = ws.flatten(steps, actions, frozenset({'inputs.flag'}))
            self.assertEqual([s['name'] for s in flat], ['before', 'one', 'two', 'leaf', 'after'])
            self.assertEqual(flat[1]['if'], "inputs.flag && matrix.rid == 'x'")
            self.assertEqual(flat[1]['run'], 'echo ${{ matrix.rid }}')
            self.assertEqual(flat[2]['run'], 'echo ${{ matrix.rid }}')
            self.assertEqual(flat[3]['with'], {'rid': '${{ matrix.rid }}'})
            chains = [[c['name'] for c in chain] for _step, chain in ws.expand(steps, actions=actions)]
            self.assertEqual(chains, [[], ['call'], ['call', 'inner'], ['call'], []])

    def test_an_input_the_call_leaves_out_takes_the_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            actions = self.tree(tmp, **{'suite-a': '''\
                inputs:
                  mode:
                    required: false
                    default: 'release'
                runs:
                  using: composite
                  steps:
                    - name: one
                      shell: bash
                      run: echo ${{ inputs.mode }}
                '''})
            flat = ws.flatten([{'uses': ws.LOCAL_ACTION + 'suite-a'}], actions)
            self.assertEqual(flat[0]['run'], 'echo release')

    def test_a_suite_that_calls_itself_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            actions = self.tree(tmp, **{'suite-a': '''\
                runs:
                  using: composite
                  steps:
                    - uses: ./.hyperforge/.github/actions/suite-a
                '''})
            with self.assertRaises(AssertionError):
                ws.flatten([{'uses': ws.LOCAL_ACTION + 'suite-a'}], actions)

    def test_text_appends_each_suite_once(self):
        text = ws.text(ws.WORKFLOWS / 'hyper-test-python.yml')
        own = (ws.WORKFLOWS / 'hyper-test-python.yml').read_text()
        self.assertTrue(text.startswith(own))
        self.assertEqual(text.count('name: "Suite: Python"'), 1)
        self.assertEqual(ws.text(ws.ACTIONS / 'suite-python' / 'action.yml'),
                         (ws.ACTIONS / 'suite-python' / 'action.yml').read_text())


class SuiteActionRules(unittest.TestCase):
    def test_the_suites_are_the_ones_the_workflows_call(self):
        called = {ws.local_name(step) for _w, _d, _j, step, _a in calls()}
        self.assertEqual(sorted(called), ws.spliced_actions())
        self.assertEqual(ws.spliced_actions(), ['php-ext-leg', 'pie-install'] + [f'suite-{n}' for n in (
            'core', 'csharp', 'go', 'java', 'python', 'r', 'ruby', 'swift', 'typescript')])

    def test_every_call_passes_what_the_suite_declares_and_nothing_else(self):
        # GitHub only warns of an input an action doesn't declare, and gives a missing one ''.
        for workflow, _data, job, step, action in calls():
            with self.subTest(call=f'{workflow}:{job}:{ws.local_name(step)}'):
                declared = action.get('inputs') or {}
                passed = set(step.get('with') or {})
                self.assertEqual(passed - set(declared), set(), 'not an input of the action')
                required = {k for k, v in declared.items() if (v or {}).get('required') is True}
                self.assertEqual(required - passed, set(), 'required, not passed')
                for name, spec in declared.items():
                    self.assertTrue((spec or {}).get('required') is True or 'default' in (spec or {}), name)

    def test_every_input_a_suite_reads_is_declared(self):
        for name in ws.spliced_actions():
            with self.subTest(action=name):
                action = ws.action(name)
                read = {m.group(1) for step in action['runs']['steps'] for e in expressions(step) for m in NAME.finditer(e)}
                self.assertEqual(read - set(action.get('inputs') or {}), set())
                # And every declared one is read: an unread input is a caller's switch that switches nothing.
                self.assertEqual(set(action.get('inputs') or {}) - read, set())

    def test_a_boolean_is_compared_to_true_never_read_as_one(self):
        checked = 0
        for name in ws.spliced_actions():
            with self.subTest(action=name):
                checked += len(boolean_inputs_of(name))
                self.assertEqual(bare_booleans(name), [])
        self.assertGreater(checked, 15)

    def test_the_boolean_rule_sees_a_bare_boolean(self):
        # The control: the forms a moved step could be left in.
        steps = [{'name': 'a', 'if': 'inputs.lint && inputs.rid == \'x\'', 'run': 'true'},
                 {'name': 'b', 'if': '${{ !inputs.lint }}', 'run': 'true'},
                 {'name': 'c', 'run': "echo ${{ inputs.lint && 'x' || 'y' }}"},
                 {'name': 'd', 'if': 'inputs.lint', 'run': 'true'},
                 {'name': 'e', 'if': '${{ inputs.lint }}', 'uses': 'x/y@z'},
                 {'name': 'ok', 'if': "inputs.lint == 'true' && inputs.rid == 'x'", 'run': 'echo ${{ inputs.lint }}'},
                 {'name': 'ok2', 'if': "${{ inputs.lint != 'true' }}", 'with': {'lint': '${{ inputs.lint }}'}}]
        self.assertEqual([step for step, _ in bare_booleans('x', steps, {'lint'})], ['a', 'b', 'c', 'd', 'e'])

    def test_a_workflows_boolean_marks_the_input_it_is_passed_to(self):
        # `magnus` has a 'true' default; `lint` is known boolean from either side.
        self.assertLessEqual({'lint', 'magnus', 'attest_native'}, boolean_inputs_of('suite-ruby'))
        self.assertNotIn('rid', boolean_inputs_of('suite-ruby'))

    def test_no_suite_reads_a_context_a_composite_lacks(self):
        for name in ws.spliced_actions():
            with self.subTest(action=name):
                for step in ws.action(name)['runs']['steps']:
                    for expression in expressions(step):
                        self.assertIsNone(ABSENT.search(expression), expression)
                    self.assertNotIn('timeout-minutes', step)
        self.assertIsNotNone(ABSENT.search("matrix.rid == 'x'"))
        self.assertIsNone(ABSENT.search("github.event.inputs.purpose == 'release' && steps.matrix.outputs.x"))

    def test_each_suite_fetches_the_companions_once_as_the_caller_names_the_pass(self):
        fetch = ws.LOCAL_ACTION + 'fetch-companions'
        for name in ws.spliced_actions():
            with self.subTest(action=name):
                fetches = [s for s in ws.action(name)['runs']['steps'] if s.get('uses') == fetch]
                if name == 'pie-install':
                    self.assertEqual(fetches, [])  # installs a Release; resolves no companion source
                    continue
                self.assertEqual(len(fetches), 1)
                self.assertEqual(fetches[0]['with']['leg'], '${{ inputs.leg }}')
                if name == 'php-ext-leg':
                    continue  # one caller, one ecosystem set: the leg's own
                # The pass's ecosystems are the caller's; Go adds Rust on the leg that lints.
                self.assertTrue(fetches[0]['with']['ecosystems'].rstrip(' }').endswith('inputs.ecosystems'))

    def test_a_workflow_loads_flat_and_an_action_as_written(self):
        job = ws.workflow(ws.WORKFLOWS / 'hyper-test-python.yml')['jobs']['test']
        self.assertFalse([s for s in job['steps'] if ws.spliced(s)])
        self.assertIn('Test Python bindings', [s.get('name') for s in job['steps']])
        raw = ws.load(ws.WORKFLOWS / 'hyper-test-python.yml')['jobs']['test']
        self.assertEqual(len([s for s in raw['steps'] if ws.spliced(s)]), 1)
        action = ws.workflow(ws.ACTIONS / 'suite-python' / 'action.yml')
        self.assertIn("inputs.lint == 'true'", action['runs']['steps'][3]['if'])


if __name__ == '__main__':
    unittest.main()
