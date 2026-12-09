"""hyper-board.yml is what board_gen.py writes from the per-binding workflows, and a board job
runs each source job's steps, gated so one binding's failure stays its own."""
from pathlib import Path
import re
import unittest

import board_gen
import workflow_steps

BOARD = board_gen.BOARD
DESKTOP = ['ubuntu-26.04', 'ubuntu-26.04-arm', 'xcode-27', 'windows-2025-vs2026', 'windows-11-vs2026-arm']


class BoardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = workflow_steps.load(BOARD)
        cls.jobs = cls.raw['jobs']

    def test_the_file_is_what_the_generator_writes(self):
        self.assertEqual(BOARD.read_text(), board_gen.generate(),
                         'run python3 .github/scripts/board_gen.py --write')

    def test_one_job_per_platform_on_the_explicit_labels(self):
        self.assertEqual(list(self.jobs), ['leg', 'leg-musl', 'leg-osx-x64', 'go-big-endian'])
        rows = {kind: self.jobs[kind]['strategy']['matrix']['include'] for kind in board_gen.SOURCES}
        self.assertEqual([row['rid'] for row in rows['leg']],
                         ['linux-x64', 'linux-arm64', 'osx-arm64', 'win-x64', 'win-arm64'])
        self.assertEqual([row['os'] for row in rows['leg']], DESKTOP)
        self.assertEqual([(row['rid'], row['os']) for row in rows['leg-musl']],
                         [('linux-musl-x64', 'ubuntu-26.04'), ('linux-musl-arm64', 'ubuntu-26.04-arm')])
        self.assertEqual([(row['rid'], row['os']) for row in rows['leg-osx-x64']], [('osx-x64', 'xcode-27')])
        for kind in board_gen.SOURCES:
            self.assertEqual(self.jobs[kind]['runs-on'], '${{ matrix.os }}')
            self.assertEqual(self.jobs[kind]['timeout-minutes'], board_gen.TIMEOUTS[kind])
        self.assertNotIn('-latest', BOARD.read_text())

    def test_a_job_runs_every_step_of_every_source_once(self):
        for kind, (_rids, listed) in board_gen.SOURCES.items():
            names = [step.get('name') or step.get('uses') for step in self.jobs[kind]['steps']]
            want = []
            for n, (workflow, job, _tag) in enumerate(listed):
                steps = workflow_steps.load(board_gen.WORKFLOWS / workflow)['jobs'][job]['steps']
                want += [step.get('name') or step.get('uses') for step in steps[(3 if n else 0):]]
                if n == 0:
                    want.append('The core stands')
            with self.subTest(kind=kind):
                self.assertEqual(names, want + ['Disk left'])

    def test_every_step_after_the_core_waits_on_it_and_on_its_own_source(self):
        for kind in board_gen.SOURCES:
            steps = self.jobs[kind]['steps']
            ready = next(i for i, step in enumerate(steps) if step.get('id') == board_gen.READY)
            self.assertNotIn('if', steps[ready])
            ids = [step.get('id') for step in steps]
            self.assertEqual(len([i for i in ids if i]), len(set(i for i in ids if i)), 'an id twice')
            for step in steps[ready + 1:-1]:
                with self.subTest(kind=kind, step=step.get('name') or step.get('uses')):
                    condition = step['if']
                    self.assertTrue(condition.startswith("${{ !cancelled() && steps.core_ready.outcome == 'success'"), condition)
                    tag = step['id'].split('_')[0]
                    # The steps it waits on are its own source's, each one that exists and stands earlier.
                    for waited in re.findall(r'steps\.([\w-]+)\.outcome', condition):
                        if waited == board_gen.READY:
                            continue
                        self.assertEqual(waited.split('_')[0], tag)
                        self.assertLess(ids.index(waited), ids.index(step['id']))
                    for read in re.findall(r'steps\.([\w-]+)\.', str(step)):
                        self.assertIn(read, ids, 'reads a step the job does not have')

    def test_a_source_without_a_platform_is_skipped_there(self):
        # R has no Windows ARM64 leg.
        steps = [s for s in self.jobs['leg']['steps'] if str(s.get('id', '')).startswith('r_')]
        self.assertTrue(steps)
        for step in steps:
            self.assertIn("matrix.rid != 'win-arm64'", step['if'])
        other = next(s for s in self.jobs['leg']['steps'] if str(s.get('id', '')).startswith('python_'))
        self.assertNotIn("matrix.rid !=", other['if'])

    def test_a_fetch_names_the_source_leg(self):
        # The board runs a binding's leg; companion_map knows that leg and no board job.
        legs = set()
        for kind in board_gen.SOURCES:
            for step in workflow_steps.flatten(self.jobs[kind]['steps']):
                if str(step.get('uses', '')).endswith('/fetch-companions'):
                    legs.add(step['with']['leg'].split(':')[0])
        self.assertNotIn('hyper-board.yml', legs)
        self.assertLessEqual({'hyper-core.yml', 'hyper-test-java.yml', 'hyper-test-ruby.yml'}, legs)

    def test_the_inputs_are_the_sources_and_a_clash_takes_the_sources_tag(self):
        inputs = self.raw['on']['workflow_call']['inputs']
        for kind, (_rids, listed) in board_gen.SOURCES.items():
            for workflow, _job, tag in listed:
                declared = workflow_steps.load(board_gen.WORKFLOWS / workflow)['on']['workflow_call']['inputs']
                for name, spec in declared.items():
                    same = inputs.get(name, {})
                    if (same.get('type'), same.get('default')) != (spec.get('type'), spec.get('default')):
                        name = f'{tag}_{name}'
                    self.assertEqual((inputs[name].get('type'), inputs[name].get('default')),
                                     (spec.get('type'), spec.get('default')), name)
        self.assertEqual(inputs['wheels_python_freethreaded_version']['default'], '')
        self.assertEqual(inputs['python_freethreaded_version']['default'], '3.15t')
        text = BOARD.read_text()
        self.assertIn('FT_PYTHON: ${{ inputs.wheels_python_freethreaded_version }}', text)
        self.assertNotIn('FT_PYTHON: ${{ inputs.python_freethreaded_version }}', text)

    def test_the_wheels_are_built_in_one_place(self):
        wheels = workflow_steps.load(board_gen.WORKFLOWS / 'hyper-build-wheels.yml')
        self.assertEqual(wheels['jobs']['build-wheels']['if'], "inputs.mode != 'pr' && inputs.native_wheels")
        self.assertIs(wheels['on']['workflow_call']['inputs']['native_wheels']['default'], True)


if __name__ == '__main__':
    unittest.main()
