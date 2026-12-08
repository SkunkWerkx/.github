"""Contracts for the composite actions: actionlint never reads an action.yml, so this is
the only lint they get, and the release actions' gates are what keeps a tag run from
publishing."""
import json
from pathlib import Path
import os
import re
import subprocess
import tempfile
import unittest

import yaml_lite
import workflow_steps

ACTIONS = Path(__file__).resolve().parents[1] / 'actions'
RELEASE_ACTIONS = ('release-identity', 'release-guard', 'pack-gems', 'pack-npm', 'pack-r', 'verify-wheels',
                   'release-gate', 'publish-nuget', 'publish-rubygems', 'publish-npm', 'publish-pypi',
                   'finalize-release', 'release-prepare', 'stage-release', 'tag-guard', 'tag-gate')
PREDICATE = 'https://github.com/SkunkWerkx/.github/predicates/release/v1'


class ActionFileTests(unittest.TestCase):
    def actions(self):
        paths = sorted(ACTIONS.glob('*/action.yml'))
        self.assertGreaterEqual(len(paths), len(RELEASE_ACTIONS) + 10)
        return paths

    def test_every_action_is_composite_with_a_shell_on_every_run_step(self):
        for path in self.actions():
            with self.subTest(action=path.parent.name):
                action = workflow_steps.workflow(path)
                self.assertEqual(action['runs']['using'], 'composite')
                self.assertTrue(action.get('description'))
                for step in action['runs']['steps']:
                    self.assertTrue(('run' in step) ^ ('uses' in step), step)
                    if 'run' in step:
                        self.assertIn('shell', step, f"{path.parent.name}: run step without shell: {step.get('name')}")
                for name, spec in action.get('inputs', {}).items():
                    self.assertIn('description', spec, name)
                    self.assertTrue(spec.get('required') is True or 'default' in spec, f'{name} needs required or default')

    def test_every_uses_is_sha_pinned_or_a_forge_local_action(self):
        for path in self.actions():
            for ref in re.findall(r'^\s*(?:- )?uses:\s*(\S+)', workflow_steps.text(path), re.M):
                with self.subTest(action=path.parent.name, ref=ref):
                    if ref.startswith('./'):
                        self.assertRegex(ref, r'^\./\.hyperforge/\.github/actions/[\w-]+$')
                        self.assertTrue((ACTIONS / ref.rsplit('/', 1)[1] / 'action.yml').exists(), ref)
                    else:
                        self.assertRegex(ref, r'^[\w.-]+/[\w./-]+@[0-9a-f]{40}$')

    def test_release_actions_exist_and_find_forge_scripts_through_action_path_or_identity(self):
        for name in RELEASE_ACTIONS:
            text = workflow_steps.text(ACTIONS / name / 'action.yml')
            with self.subTest(action=name):
                if name == 'release-identity':
                    self.assertIn('FORGE_SCRIPTS: ${{ github.action_path }}/../../scripts', text)
                    self.assertIn('>> "$GITHUB_ENV"', text)
                elif '$FORGE_SCRIPTS' in text:
                    self.assertTrue('uses: ./.hyperforge/.github/actions/release-identity' in text
                                    or 'FORGE_SCRIPTS: ${{ github.action_path }}/../../scripts' in text, name)
                self.assertNotIn('${{ secrets.', text, 'secrets are unavailable inside an action; take an input')
                self.assertNotIn('${{ vars.', text, 'vars are unavailable inside an action; take an input')

    def test_release_identity_defaults_to_the_running_release_workflow(self):
        text = workflow_steps.text(ACTIONS / 'release-identity' / 'action.yml')
        action = workflow_steps.workflow(ACTIONS / 'release-identity' / 'action.yml')
        self.assertEqual(action['inputs']['package_run_id']['default'], '${{ github.run_id }}')
        self.assertEqual(action['inputs']['package_workflow']['default'], '.github/workflows/release.yml')
        self.assertFalse(action['inputs']['package_run_id'].get('required', False))
        self.assertFalse(action['inputs']['package_workflow'].get('required', False))
        self.assertIn('echo "PACKAGE_RUN_ID=$PACKAGE_RUN_ID"', text)
        self.assertIn('echo "PACKAGE_WORKFLOW=$PACKAGE_WORKFLOW"', text)
        self.assertNotIn('PACKAGE_RUN_ID=$GITHUB_RUN_ID', text)


WORKFLOWS = ACTIONS.parent / 'workflows'
# A gate on one input's emptiness: `inputs.prepared_run_id == ''` and its `!=` complement
# between them cover every run, the fresh path and the recovery path.
EMPTINESS_GATE = re.compile(r"^(inputs\.[\w-]+) (==|!=) ''$")


def step_sequences():
    """(label, steps) for every composite action and every job of every reusable workflow."""
    for path in sorted(ACTIONS.glob('*/action.yml')):
        yield path.parent.name, workflow_steps.workflow(path)['runs']['steps']
    for path in sorted(WORKFLOWS.glob('*.yml')):
        for name, job in workflow_steps.workflow(path)['jobs'].items():
            if 'steps' in job:
                yield f'{path.name}:{name}', job['steps']


def written_files(run):
    """Files a run script writes by `--output` or a redirection, minus the runner's own."""
    files = set()
    for match in re.finditer(r'''(?:--output|>>?)\s+("?)([^\s"'|;&()]+)\1(?=[\s;|&)]|$)''', run):
        path = match[2]
        if not path.startswith(('$GITHUB_', '/dev/', '-')):
            files.add(path)
    return files


def step_text(step):
    def strings(node):
        if isinstance(node, dict):
            return [s for value in node.values() for s in strings(value)]
        if isinstance(node, list):
            return [s for value in node for s in strings(value)]
        return [node] if isinstance(node, str) else []
    return '\n'.join(strings({k: v for k, v in step.items() if k != 'if'}))


def conjuncts(condition):
    return {part.strip() for part in condition.split('&&')} if condition else set()


def written_on_every_path_the_reader_runs(writer_ifs, reader_if):
    if None in writer_ifs:
        return True
    if any(conjuncts(w) <= conjuncts(reader_if) for w in writer_ifs):
        return True
    gates = {EMPTINESS_GATE.match(w).groups() for w in writer_ifs if EMPTINESS_GATE.match(w)}
    return any((name, '==') in gates and (name, '!=') in gates for name, _ in gates)


class StepHandoffTests(unittest.TestCase):
    """A file one step writes and a later step reads must exist on every path the reader runs.
    The release gate once read release-checksums.txt on the publish dispatch, where only the
    tag run had written it, so the dispatch failed before any publisher ran."""

    def handoff_gaps(self, label, steps):
        gaps = []
        writers = {}
        for step in steps:
            condition = step.get('if')
            written = written_files(step.get('run', ''))
            for path, conditions in writers.items():
                if path in written:
                    continue
                if re.search(rf'(?<![\w/.-]){re.escape(path)}(?![\w.-])', step_text(step)) and \
                        not written_on_every_path_the_reader_runs(conditions, condition):
                    gaps.append(f"{label}: {step.get('name') or step.get('uses')} reads {path}, "
                                f"written only when {' or '.join(map(str, conditions))}")
            for path in written:
                writers.setdefault(path, []).append(condition)
        return gaps

    def test_no_step_reads_a_file_written_only_on_another_path(self):
        gaps = [gap for label, steps in step_sequences() for gap in self.handoff_gaps(label, steps)]
        self.assertEqual(gaps, [])

    def test_the_check_sees_a_file_written_on_one_path_and_read_on_both(self):
        gated = "inputs.prepared_run_id == ''"
        steps = [{'name': 'write', 'if': gated, 'run': 'tool checksums --output sums.txt'},
                 {'name': 'read', 'run': 'cat sums.txt'}]
        self.assertEqual(len(self.handoff_gaps('fixture', steps)), 1)
        steps.insert(1, {'name': 'rewrite', 'if': "inputs.prepared_run_id != ''",
                         'run': 'tool checksums --output sums.txt'})
        self.assertEqual(self.handoff_gaps('fixture', steps), [])
        same = [{'name': 'write', 'if': gated, 'run': 'echo > "$RUNNER_TEMP/a"'},
                {'name': 'attest', 'if': f'{gated} && inputs.publish', 'with': {'subject': '$RUNNER_TEMP/a'}}]
        self.assertEqual(self.handoff_gaps('fixture', same), [])


class ReleaseGateTests(unittest.TestCase):
    def steps(self, name):
        return workflow_steps.workflow(ACTIONS / name / 'action.yml')['runs']['steps']

    def test_gate_attests_every_file_from_the_inventory_with_the_release_predicate(self):
        steps = {s.get('name'): s for s in self.steps('release-gate')}
        create = steps['Verify every final package and create the source/run inventory']
        self.assertIn('release_guard.py" paths', create['run'])
        self.assertIn('create --natives', create['run'])
        self.assertIn('checksums --output release-checksums.txt', create['run'])
        attest = steps['Attest every release file from the tag']
        self.assertTrue(attest['uses'].startswith('actions/attest@'))
        self.assertEqual(attest['with']['subject-checksums'], 'release-checksums.txt')
        self.assertEqual(attest['with']['predicate-type'], PREDICATE)
        self.assertEqual(attest['with']['predicate-path'], 'release-packages/inventory.json')
        self.assertEqual(attest['if'], "inputs.prepared_run_id == ''")
        self.assertEqual(steps['Attest the complete package inventory']['if'], "inputs.prepared_run_id == ''")
        verify = steps['Revalidate complete preserved bytes and every provenance source']
        # Both paths: per-file build provenance is create's job on a fresh run and each
        # publisher's, just before its upload, on a recovery run.
        self.assertIn('verify --inventory-only --workspace .', verify['run'])
        self.assertNotIn('if', verify)
        self.assertNotIn('env', verify)
        names = [s.get('name') for s in self.steps('release-gate')]
        self.assertLess(names.index('Attest every release file from the tag'), names.index('Revalidate complete preserved bytes and every provenance source'))
        self.assertLess(names.index('Revalidate complete preserved bytes and every provenance source'), names.index('Preserve the complete verified release inputs'))
        # The recovery path downloads release-packages alone; the summary's checksums come
        # from the revalidated inventory there.
        relist = steps['List the release attestation subjects from the preserved inventory']
        self.assertEqual(relist['if'], "inputs.prepared_run_id != ''")
        self.assertIn('checksums --output release-checksums.txt', relist['run'])
        self.assertLess(names.index('Revalidate complete preserved bytes and every provenance source'),
                        names.index('List the release attestation subjects from the preserved inventory'))
        self.assertLess(names.index('List the release attestation subjects from the preserved inventory'),
                        names.index('Summarize the release'))

    def test_every_registry_mutation_is_gated_on_publish_and_pending(self):
        mutations = {'publish-nuget': ['Publish the preserved package and symbols', 'Record accepted package and symbols',
                                       'Attest successful NuGet receipt', 'Attest the finalized served package',
                                       'Attest the finalized served package from the tag'],
                     'publish-rubygems': ['Publish only missing preserved gems'],
                     'publish-npm': ['Publish only missing preserved npm packages']}
        waits = {'publish-nuget': ['Verify the finalized repository-signed package'],
                 'publish-rubygems': ['Verify every public gem matches the prepared bytes'],
                 'publish-npm': ['Verify every public npm package matches the prepared bytes']}
        for action, names in mutations.items():
            steps = {s.get('name'): s for s in self.steps(action)}
            for name in names:
                with self.subTest(action=action, step=name):
                    self.assertEqual(steps[name]['if'], "steps.pending.outputs.pending == 'true' && inputs.publish == 'true'")
            for name in waits[action]:
                with self.subTest(action=action, step=name):
                    self.assertEqual(steps[name]['if'], "inputs.publish == 'true'")
            first = next(s for s in self.steps(action) if 'release_inventory.py' in s.get('run', ''))
            self.assertIn('verify --registry', first['run'])
            self.assertIn('--workspace .', first['run'])
        # The OIDC exchanges prove registration on the tag run, so they wait on pending only.
        nuget = {s.get('name'): s for s in self.steps('publish-nuget')}
        self.assertEqual(nuget['NuGet login (OIDC)']['if'], "steps.pending.outputs.pending == 'true'")
        rubygems = next(s for s in self.steps('publish-rubygems') if s.get('uses', '').startswith('rubygems/configure-rubygems-credentials@'))
        self.assertEqual(rubygems['if'], "steps.pending.outputs.pending == 'true'")
        finalized = nuget['Attest the finalized served package from the tag']
        self.assertEqual(finalized['with']['predicate-type'], PREDICATE)
        self.assertEqual(finalized['with']['predicate-path'], 'release-packages/inventory.json')

    def test_release_prepare_builds_attests_and_preserves_without_the_release_attestation(self):
        # The release train's act one: ci.yml at A builds the inventory, attests it and preserves
        # release-packages in its own run. The release attestation over every file is the tag's.
        text = workflow_steps.text(ACTIONS / 'release-prepare' / 'action.yml')
        steps = workflow_steps.workflow(ACTIONS / 'release-prepare' / 'action.yml')['runs']['steps']
        identity = next(s for s in steps if s.get('uses', '').endswith('actions/release-identity'))
        self.assertEqual(identity['with']['package_workflow'], '.github/workflows/ci.yml')
        self.assertEqual(identity['with']['package_run_id'], '${{ inputs.ci_run_id }}')
        names = [s.get('name') or s.get('uses') for s in steps]
        self.assertIn('Verify every final package and create the source/run inventory', names)
        self.assertIn('Attest the complete package inventory', names)
        self.assertNotIn('actions/attest@', text)                      # the release attestation is the tag's
        self.assertNotIn('prepared_run_id', text)                      # nothing to recover here
        for name in ('nuget-org-package', 'ruby-packages', 'pypi-packages', 'crate-package', 'maven-central-package',
                     'npm-packages', 'cran-packages', 'swift-release-assets', 'c-packages'):
            self.assertIn(f'name: {name}\n', text)
        self.assertIn('pattern: php-ext-*', text)
        self.assertNotIn('run-id:', text)                               # every artifact is this run's
        upload = next(s for s in steps if s.get('uses', '').startswith('actions/upload-artifact'))
        self.assertEqual(upload['with']['name'], 'release-packages')
        self.assertEqual(str(upload['with']['retention-days']), '90')
        self.assertIn('release_inventory.py" create', text)
        self.assertIn('release_inventory.py" checksums --output release-checksums.txt', text)

    def test_stage_release_commits_package_swift_alone_with_the_three_trailers(self):
        # The train's B: the run's own attested zips are written into Package.swift and committed
        # on master with the trailers tag-guard reads back. No wait, no other run's artifacts.
        text = workflow_steps.text(ACTIONS / 'stage-release' / 'action.yml')
        for needle in ('release_guard.py" master', 'name: swift-release-assets', '--signer-repo SkunkWerkx/.github',
                       'swift_release.py" stage --assets', 'git add Package.swift', 'release_guard.py" index',
                       'Release-Source-SHA: $SOURCE_SHA', 'Release-CI-Run-ID: $RUN_ID', 'Release-Forge-SHA: $FORGE_SHA',
                       'git push origin HEAD:master', 'SWIFT_REMOTE" = true'):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)
        self.assertNotIn('STATIC_TREES', text)     # the Forge stages no committed native tree
        self.assertNotIn('run-id:', text)
        self.assertNotIn('RUN_WAIT_SECONDS', text)  # the run is this one; nothing to wait for

    def test_tag_guard_takes_no_overrides_and_binds_the_ci_run_as_the_package_run(self):
        action = workflow_steps.workflow(ACTIONS / 'tag-guard' / 'action.yml')
        self.assertEqual(set(action['inputs']), {'forge_sha', 'token'})
        self.assertEqual(set(action['outputs']), {'run_id', 'source_sha', 'version', 'packing_forge_sha'})
        text = workflow_steps.text(ACTIONS / 'tag-guard' / 'action.yml')
        self.assertIn('release_guard.py" tag', text)
        self.assertIn('package_workflow: .github/workflows/ci.yml', text)
        self.assertIn('release_inventory.py" run', text)
        self.assertNotIn('download-artifact', text)   # the guard reads git and the API; the gate downloads

    def test_tag_gate_verifies_the_preserved_run_before_attesting_from_the_tag_and_never_packs(self):
        text = workflow_steps.text(ACTIONS / 'tag-gate' / 'action.yml')
        steps = workflow_steps.workflow(ACTIONS / 'tag-gate' / 'action.yml')['runs']['steps']
        order = [text.index(n) for n in ('name: release-packages', 'release_inventory.py" prepared --workspace .',
                                         'release_guard.py" swift-assets', 'release_guard.py" forge-ancestry',
                                         'checksums --output release-checksums.txt', 'uses: actions/attest@',
                                         'release_inventory.py" verify --inventory-only')]
        self.assertEqual(order, sorted(order))        # every per-file provenance, B's manifest and the Forge agreement before signing
        self.assertNotIn('prepared --inventory-only', text)
        self.assertIn('SWIFT_ASSETS: release-packages/github', text)
        self.assertIn('PACKED_FORGE_SHA: ${{ inputs.packing_forge_sha }}', text)
        download = next(s for s in steps if s.get('with', {}).get('name') == 'release-packages' and 'download' in s['uses'])
        self.assertEqual(download['with']['run-id'], '${{ inputs.ci_run_id }}')
        attest = next(s for s in steps if s.get('uses', '').startswith('actions/attest@'))
        self.assertEqual(attest['if'], "inputs.attest == 'true'")
        self.assertEqual(attest['with']['predicate-type'], PREDICATE)
        self.assertEqual(attest['with']['predicate-path'], 'release-packages/inventory.json')
        self.assertNotIn('attest-build-provenance', text)       # the inventory was attested at A
        self.assertNotIn('release_inventory.py" create', text)
        uploads = text[text.index('upload-artifact'):]
        for name in ('release-packages', 'verified-crate-package', 'verified-maven-central-package'):
            self.assertIn(f'name: {name}\n', uploads)

    def test_gate_takes_npm_and_cran_packages_only_when_asked(self):
        # Off by default: HyperCast and HyperTabular ship neither, and their gates must not
        # change. On, each lands under its inventory group on the fresh path only.
        action = workflow_steps.workflow(ACTIONS / 'release-gate' / 'action.yml')
        for flag, artifact, group in (('npm_packages', 'npm-packages', 'npm'),
                                      ('cran_packages', 'cran-packages', 'cran')):
            with self.subTest(artifact=artifact):
                self.assertEqual(action['inputs'][flag]['default'], 'false')
                self.assertTrue(action['inputs'][flag]['description'])
                download = [s for s in action['runs']['steps']
                            if s.get('uses', '').startswith('actions/download-artifact@')
                            and s.get('with', {}).get('name') == artifact]
                self.assertEqual(len(download), 1)
                self.assertEqual(download[0]['with']['path'], f'release-packages/{group}')
                self.assertEqual(download[0]['if'], f"inputs.prepared_run_id == '' && inputs.{flag} == 'true'")
        names = [s.get('name') or s.get('with', {}).get('name') for s in action['runs']['steps']]
        verify = names.index('Verify every final package and create the source/run inventory')
        self.assertLess(names.index('npm-packages'), verify)
        self.assertLess(names.index('cran-packages'), verify)


    def test_gate_takes_the_php_zips_from_the_ci_run_into_the_php_group(self):
        # Every php-ext-<rid>-<minor> artifact of the ci.yml run at A, merged flat into
        # release-packages/php on the fresh path, before the inventory is created (which checks
        # their provenance and the exact name set); a recovery run has them in release-packages.
        steps = self.steps('release-gate')
        download = [s for s in steps if s.get('uses', '').startswith('actions/download-artifact@')
                    and s.get('with', {}).get('pattern') == 'php-ext-*']
        self.assertEqual(len(download), 1)
        self.assertEqual(download[0]['if'], "inputs.prepared_run_id == ''")
        self.assertEqual(download[0]['with']['path'], 'release-packages/php')
        self.assertIs(download[0]['with']['merge-multiple'], True)
        self.assertEqual(download[0]['with']['run-id'], '${{ inputs.ci_run_id }}')
        self.assertEqual(download[0]['with']['github-token'], '${{ inputs.token }}')
        self.assertLess(steps.index(download[0]),
                        [s.get('name') for s in steps].index('Verify every final package and create the source/run inventory'))

    def test_pypi_action_prepares_and_leaves_the_upload_to_the_caller(self):
        # pypa/gh-action-pypi-publish nested in a composite action looks for its image at
        # ghcr.io/<consumer>:<tag> (actions/runner#2473): both v1.0.0 uploads failed that way.
        action = workflow_steps.workflow(ACTIONS / 'publish-pypi' / 'action.yml')
        steps = action['runs']['steps']
        self.assertFalse([s for s in steps if 'pypa/' in s.get('uses', '')])
        self.assertNotIn('publish', action['inputs'])
        self.assertEqual(action['outputs']['pending']['value'], '${{ steps.pending.outputs.pending }}')
        runs = [s['run'] for s in steps if 'run' in s]
        self.assertIn('verify --registry pypi --workspace .', runs[0])
        self.assertIn('registry-plan --registry pypi --output pending-pypi', runs[-1])
        self.assertEqual(steps[-1].get('id'), 'pending')

    def test_finalizer_writes_notes_from_the_changelog(self):
        steps = {s.get('name'): s for s in self.steps('finalize-release')}
        self.assertIn('release_notes.py', steps['Write the release notes from the CHANGELOG']['run'])
        self.assertIn('finalize --notes', steps['Create or validate the Go tag and GitHub Release at B']['run'])
        self.assertIn('verify --inventory-only --workspace .', steps['Verify the final release inventory']['run'])

    def test_publishers_keep_their_registered_identity_and_gate_on_publish(self):
        workflows = ACTIONS.parent / 'workflows'
        for name, step in (('hyper-publish-crate.yml', 'Publish the preserved crate request'),
                           ('hyper-publish-maven.yml', 'Publish the preserved Central bundle')):
            text = workflow_steps.text(workflows / name)
            with self.subTest(workflow=name):
                self.assertRegex(text, r'      publish:\n(?:        .*\n)*?        type: boolean\n        default: true')
                tail = text.split(f'      - name: {step}\n', 1)[1]
                self.assertRegex(tail.splitlines()[0], r"^        if: inputs\.publish == true")
                self.assertIn('\njobs:\n  publish:\n', text)


class NpmAndCranActionTests(unittest.TestCase):
    def action(self, name):
        return workflow_steps.workflow(ACTIONS / name / 'action.yml')

    def steps(self, name):
        return self.action(name)['runs']['steps']

    def uses(self, name, prefix):
        return [s for s in self.steps(name) if s.get('uses', '').startswith(prefix)]

    def test_pack_npm_verifies_every_addon_then_packs_ten_tarballs_through_npm_package_py(self):
        action = self.action('pack-npm')
        self.assertEqual(action['inputs']['bun_version']['default'], 'latest')
        # Bun installs and packs (npm_package.py), and the consumers' pack-npm jobs set up no
        # toolchain of their own: without this step packing dies on a missing bun. Node is
        # publish-npm's alone, for `npm publish`.
        self.assertNotIn('node_version', action['inputs'])
        self.assertEqual(self.uses('pack-npm', 'actions/setup-node@'), [])
        steps = self.steps('pack-npm')
        setup_bun = self.uses('pack-npm', 'oven-sh/setup-bun@')
        self.assertEqual(len(setup_bun), 1)
        self.assertEqual(setup_bun[0]['with']['bun-version'], '${{ inputs.bun_version }}')
        pack = next(s for s in steps if 'npm_package.py' in s.get('run', ''))
        self.assertLess(steps.index(setup_bun[0]), steps.index(pack))
        for name in ('run_id', 'source_sha', 'token'):
            self.assertIs(action['inputs'][name]['required'], True)
        download = self.uses('pack-npm', 'actions/download-artifact@')
        self.assertEqual([d['with']['pattern'] for d in download], ['node-*'])
        self.assertEqual(download[0]['with']['path'], 'artifacts/node')
        self.assertEqual(download[0]['with']['run-id'], '${{ inputs.run_id }}')
        runs = '\n'.join(s.get('run', '') for s in self.steps('pack-npm'))
        verify = next(s for s in self.steps('pack-npm') if 'gh attestation verify' in s.get('run', ''))
        self.assertIn('artifacts/node/node-*/*', verify['run'])
        self.assertIn('--signer-repo SkunkWerkx/.github', verify['run'])
        self.assertIn('--source-digest "$SOURCE_SHA"', verify['run'])
        # One pack body, npm_package.py, shared with the consumers' CI: it stages a copy, so
        # the injected dependencies never touch the committed package.json, pins the WASI package's
        # runtime from the lockfile and checks every tarball. The action never passes the
        # developer-only flag, and napi's prepublish would publish and rewrite on its own.
        self.assertIn('npm_package.py" pack --package typescript --artifacts artifacts/node --out npm-packages', runs)
        self.assertNotIn('--allow-missing-natives', runs)
        self.assertNotIn('npm pkg set', runs)
        self.assertNotIn('create-npm-dirs', runs)
        self.assertNotIn('prepublish', runs)
        self.assertNotIn('npm publish', runs)
        self.assertRegex(runs, r"grep -q optionalDependencies typescript/package\.json")
        self.assertRegex(runs, r"grep -q '\"dependencies\"' typescript/package\.json")
        self.assertIn('git diff --exit-code -- typescript', runs)
        names = [s.get('name') or s.get('uses') for s in self.steps('pack-npm')]
        attest = self.uses('pack-npm', 'actions/attest-build-provenance@')
        upload = self.uses('pack-npm', 'actions/upload-artifact@')
        self.assertEqual(len(attest), 1)
        self.assertEqual(len(upload), 1)
        self.assertEqual(attest[0]['with']['subject-path'], upload[0]['with']['path'])
        self.assertTrue(attest[0]['with']['subject-path'].endswith('*.tgz'))
        self.assertEqual(upload[0]['with']['name'], 'npm-packages')
        self.assertEqual(upload[0]['with']['retention-days'], 90)
        self.assertEqual(upload[0]['with']['if-no-files-found'], 'error')
        self.assertLess(names.index(attest[0]['name']), names.index(upload[0]['uses']))
        self.assertIn('ten', action['description'])

    def test_pack_r_stages_verifies_builds_and_attests_the_source_tarball(self):
        action = self.action('pack-r')
        self.assertEqual(action['inputs']['r_version']['default'], 'release')
        self.assertNotIn('run_id', action['inputs'])
        setup = self.uses('pack-r', 'r-lib/actions/setup-r@')
        self.assertEqual(len(setup), 1)
        self.assertEqual(setup[0]['uses'], 'r-lib/actions/setup-r@f9a764fea8d5c63df6ef9a5c7795bf7deb5d7e05')
        self.assertEqual(setup[0]['with']['use-public-rspm'], True)
        self.assertEqual(setup[0]['with']['r-version'], '${{ inputs.r_version }}')
        self.assertEqual(len(self.uses('pack-r', 'dtolnay/rust-toolchain@')), 1)
        runs = '\n'.join(s.get('run', '') for s in self.steps('pack-r'))
        self.assertIn('bash r/tools/vendor.sh\n', runs)
        self.assertIn('bash r/tools/vendor.sh --verify', runs)
        self.assertLess(runs.index('bash r/tools/vendor.sh\n'), runs.index('bash r/tools/vendor.sh --verify'))
        # vendor.sh regenerates inst/AUTHORS from the vendored crates: a stale committed copy
        # fails the pack rather than shipping, and it is checked before R CMD build packs it.
        authors = 'git diff --exit-code -- r/inst/AUTHORS'
        self.assertIn(authors, runs)
        self.assertLess(runs.index('bash r/tools/vendor.sh\n'), runs.index(authors))
        self.assertLess(runs.index(authors), runs.index('R CMD build'))
        self.assertIn('R CMD build', runs)
        # Every file under tests/testthat/corpus/, at any depth (directory entries end in /),
        # counted against r_corpus's length from hyper.json, never a hard-coded count.
        self.assertIn('eval "$(python3 "$FORGE_SCRIPTS/hyper_config.py" shell)"', runs)
        self.assertIn("corpus=$(tar tzf \"$tarball\" | grep -c 'tests/testthat/corpus/.*[^/]$' || true)", runs)
        self.assertIn('[ "$corpus" = "$R_CORPUS_COUNT" ] || {', runs)
        self.assertNotRegex(runs, r'\[ "\$corpus" = "?[0-9]')
        self.assertLess(runs.index('hyper_config.py" shell'), runs.index('$R_CORPUS_COUNT'))
        self.assertIn('r_source_tarball(Path(sys.argv[1]), sys.argv[2], sys.argv[3], hyper_config.load().r_corpus)', runs)
        attest = self.uses('pack-r', 'actions/attest-build-provenance@')
        upload = self.uses('pack-r', 'actions/upload-artifact@')
        self.assertEqual(attest[0]['with']['subject-path'], upload[0]['with']['path'])
        self.assertTrue(upload[0]['with']['path'].endswith('.tar.gz'))
        self.assertEqual(upload[0]['with']['name'], 'cran-packages')
        self.assertEqual(upload[0]['with']['retention-days'], 90)
        self.assertEqual(upload[0]['with']['if-no-files-found'], 'error')

    def test_publish_npm_trusts_the_job_oidc_token_and_confirms_bytes(self):
        action = self.action('publish-npm')
        for name in ('version', 'source_sha', 'ci_run_id', 'forge_sha', 'token'):
            self.assertIs(action['inputs'][name]['required'], True)
        self.assertEqual(action['inputs']['publish']['default'], 'true')
        self.assertEqual(action['inputs']['publication_run_id']['default'], '')
        self.assertEqual(action['inputs']['node_version']['default'], '26')
        steps = {s.get('name') or s.get('uses'): s for s in self.steps('publish-npm')}
        node = self.uses('publish-npm', 'actions/setup-node@')
        self.assertEqual(node[0]['with']['registry-url'], 'https://registry.npmjs.org')
        plan = steps['Reconcile existing npm packages by exact public bytes']
        self.assertEqual(plan['id'], 'pending')
        self.assertIn('registry-plan --registry npm --output pending-npm', plan['run'])
        self.assertIn('registry-confirm --registry npm',
                      steps['Verify every public npm package matches the prepared bytes']['run'])
        # npm exchanges the OIDC token itself; there is no credentials action to call.
        self.assertFalse([s for s in self.steps('publish-npm') if 'credentials' in s.get('uses', '')])
        self.assertNotIn('NODE_AUTH_TOKEN', workflow_steps.text(ACTIONS / 'publish-npm' / 'action.yml'))

    def publish_order(self, present):
        run = next(s for s in self.steps('publish-npm')
                   if s.get('name') == 'Publish only missing preserved npm packages')['run']
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / 'bin').mkdir()
            stub = work / 'bin' / 'npm'
            stub.write_text('#!/bin/sh\necho "$*" >> "$NPM_LOG"\n')
            stub.chmod(0o755)
            (work / 'pending-npm').mkdir()
            for name in present:
                (work / 'pending-npm' / name).write_bytes(b'')
            result = subprocess.run(['bash', '-c', run], cwd=work, capture_output=True, text=True,
                                    env={**os.environ, 'PATH': f"{work / 'bin'}:{os.environ['PATH']}",
                                         'NPM_LOG': str(work / 'log'), 'CRATE': 'hyperuuid',
                                         'VERSION': '1.2.3'})
            log = workflow_steps.text(work / 'log').splitlines() if (work / 'log').exists() else []
            return result.returncode, log

    def test_publish_npm_pushes_every_platform_package_before_the_root(self):
        # registry-plan copies the pending tarballs into one flat directory; a bare *.tgz glob
        # could publish the root before a platform package its optionalDependencies name.
        suffixes = ['win32-arm64-msvc', 'darwin-arm64', 'linux-x64-gnu', 'linux-arm64-musl',
                    'linux-x64-musl', 'linux-arm64-gnu', 'darwin-x64', 'win32-x64-msvc']
        platforms = [f'skunkwerkx-hyperuuid-{s}-1.2.3.tgz' for s in suffixes]
        code, log = self.publish_order(['skunkwerkx-hyperuuid-1.2.3.tgz', *platforms])
        self.assertEqual(code, 0)
        self.assertEqual(len(log), 9)
        self.assertEqual(log[-1], 'publish ./pending-npm/skunkwerkx-hyperuuid-1.2.3.tgz --access public')
        self.assertEqual(sorted(log[:-1]), sorted(f'publish ./pending-npm/{p} --access public' for p in platforms))

        # A half-published first release: only what is missing, platform first.
        code, log = self.publish_order(['skunkwerkx-hyperuuid-1.2.3.tgz', platforms[3]])
        self.assertEqual((code, log), (0, [f'publish ./pending-npm/{platforms[3]} --access public',
                                           'publish ./pending-npm/skunkwerkx-hyperuuid-1.2.3.tgz --access public']))
        code, log = self.publish_order(platforms[:2])
        self.assertEqual((code, len(log)), (0, 2))
        # Anything else in the plan is not a package this release ships: nothing is pushed.
        code, log = self.publish_order(['skunkwerkx-hyperuuid-1.2.3.tgz', 'stray-1.2.3.tgz'])
        self.assertNotEqual(code, 0)
        self.assertEqual(log, [])

    def test_publish_npm_hands_npm_a_path_it_reads_as_a_file(self):
        # v1.1.0's tag run: `npm publish pending-npm/<name>.tgz` is an `<owner>/<repo>` GitHub
        # shorthand to npm, which ran `git ls-remote ssh://git@github.com/pending-npm/...` and
        # died with code 128 before the first upload. A `./` prefix is what makes it a file.
        code, log = self.publish_order(['skunkwerkx-hyperuuid-1.2.3.tgz', 'skunkwerkx-hyperuuid-linux-x64-gnu-1.2.3.tgz'])
        self.assertEqual(code, 0)
        for line in log:
            self.assertRegex(line, r'^publish \./pending-npm/[^ /]+\.tgz --access public$')

class VerifyWheelsTests(unittest.TestCase):
    """The step that holds the preparation run's wheels and sdist to what hyper.json expects."""
    def step(self):
        action = workflow_steps.workflow(ACTIONS / 'verify-wheels/action.yml')
        return action, next(s for s in action['runs']['steps'] if s.get('name', '').startswith('Verify the wheels'))

    def run_step(self, files, sdist):
        action, step = self.step()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / '.github').mkdir()
        config = {'crate': 'hypercast', 'project': 'HyperCast',
                  'exports': {'sources': ['x'], 'patterns': ['x'], 'prefixes': ['hypercast_']}}
        if sdist is not None:
            config['sdist'] = sdist
        (root / '.github/hyper.json').write_text(json.dumps(config))
        (root / 'rust').mkdir()
        (root / 'rust/Cargo.toml').write_text('[package]\nversion = "0.10.0"\n')
        (root / 'dist').mkdir()
        for name in files:
            (root / 'dist' / name).write_bytes(b'x')
        (root / 'bin').mkdir()
        log = root / 'gh.log'
        (root / 'bin/gh').write_text('#!/bin/sh\necho "$@" >> "$GH_LOG"\nexit 0\n')
        (root / 'bin/gh').chmod(0o755)
        env = {**os.environ, 'PATH': f"{root / 'bin'}:{os.environ['PATH']}", 'GH_LOG': str(log),
               'FORGE_SCRIPTS': str(Path(__file__).resolve().parent), 'GH_TOKEN': 't',
               'SOURCE_SHA': 'a' * 40, 'RUN_ID': '1', 'GITHUB_REPOSITORY': 'SkunkWerkx/HyperCast'}
        result = subprocess.run(['bash', '-c', step['run']], cwd=root, env=env, capture_output=True, text=True)
        logged = workflow_steps.text(log).splitlines() if log.exists() else []
        return result, logged

    def wheels(self, count=17):
        return [f'hypercast-0.10.0-abi{i}-none-platform.whl' for i in range(count)]

    def test_verify_wheels_counts_names_and_verifies_the_sdist(self):
        result, logged = self.run_step(self.wheels() + ['hypercast-0.10.0.tar.gz'], True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(logged), 18)
        self.assertTrue(any('hypercast-0.10.0.tar.gz' in line for line in logged))
        result, logged = self.run_step(self.wheels(), None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(logged), 17)
        for label, files, sdist in (
                ('sdist with the key off', self.wheels() + ['hypercast-0.10.0.tar.gz'], None),
                ('sdist with the key false', self.wheels() + ['hypercast-0.10.0.tar.gz'], False),
                ('key on, no sdist', self.wheels(), True),
                ('stale sdist', self.wheels() + ['hypercast-0.9.0.tar.gz'], True),
                ('two sdists', self.wheels() + ['hypercast-0.10.0.tar.gz', 'hypercast-0.10.0-1.tar.gz'], True)):
            with self.subTest(label):
                result, _ = self.run_step(files, sdist)
                self.assertNotEqual(result.returncode, 0, label)
        action, _ = self.step()
        upload = next(s for s in action['runs']['steps'] if 'upload-artifact' in s.get('uses', ''))
        self.assertIn('dist/*.whl', upload['with']['path'])
        self.assertIn('dist/*.tar.gz', upload['with']['path'])


class PrepareMavenPackageJniTests(unittest.TestCase):
    """The JNI libraries are staged and checked in the jar only when `jni` is 'true'."""

    def test_prepare_maven_package_stages_and_checks_jni(self):
        action = workflow_steps.workflow(ACTIONS / 'prepare-maven-package' / 'action.yml')
        self.assertEqual(action['inputs']['jni']['default'], 'false')
        self.assertIs(action['inputs']['jni']['required'], False)
        steps = action['runs']['steps']
        guard = "inputs.jni == 'true'"
        download = [s for s in steps if s.get('uses', '').startswith('actions/download-artifact@')]
        self.assertEqual([d['with']['pattern'] for d in download], ['native-*', 'jni-*'])
        self.assertNotIn('if', download[0])
        self.assertEqual(download[1]['if'], guard)
        self.assertEqual(download[1]['with']['path'], 'artifacts')
        stage = next(s for s in steps if s.get('name', '').startswith('Stage native/'))
        self.assertEqual(stage['env']['JNI'], '${{ inputs.jni }}')
        self.assertIn('JNI_LIB_NAMES', stage['run'])
        self.assertIn('artifacts/jni-$rid/${JNI_LIB_NAMES[$rid]}', stage['run'])
        self.assertIn('::error::', stage['run'].split('JNI_LIB_NAMES', 1)[1])
        check = next(s for s in steps if 'Multi-Release: true' in s.get('run', ''))
        self.assertEqual(check['if'], guard)
        self.assertIn('unzip -l', check['run'])
        self.assertIn('META-INF/MANIFEST.MF', check['run'])
        self.assertLess(steps.index(next(s for s in steps if 'publishMavenPublication' in s.get('run', ''))),
                        steps.index(check))
        for name in ('hyper-pack-maven.yml', 'hyper-publish-maven.yml'):
            text = workflow_steps.text(ACTIONS.parent / 'workflows' / name)
            workflow = workflow_steps.workflow(ACTIONS.parent / 'workflows' / name)
            with self.subTest(workflow=name):
                spec = workflow['on']['workflow_call']['inputs']['java_jni']
                self.assertIs(spec['default'], False)
                self.assertEqual(spec['type'], 'boolean')
                self.assertIn('description', spec)
                calls = [s for j in workflow['jobs'].values() for s in j['steps']
                         if s.get('uses', '').endswith('actions/prepare-maven-package')]
                self.assertTrue(calls)
                for call in calls:
                    self.assertEqual(call['with']['jni'], '${{ inputs.java_jni }}')


class MuslNativeTests(unittest.TestCase):
    """`core: "false"` builds nothing but the JNI shim: a consumer's hyper-test-java.yml musl
    leg takes the core from hyper-core.yml's `native-<rid>` and must not produce a second."""

    def test_musl_native_core_false_builds_only_the_jni_shim(self):
        action = workflow_steps.workflow(ACTIONS / 'musl-native/action.yml')
        self.assertEqual(action['inputs']['core']['default'], 'true')
        steps = action['runs']['steps']
        build = next(s for s in steps if 'build-musl.sh' in (s.get('run') or ''))
        self.assertEqual(build['env']['CORE'], '${{ inputs.core }}')
        uploads = [s for s in steps if s.get('uses', '').startswith('actions/upload-artifact')]
        core_upload = next(s for s in uploads if s['with']['name'] == 'native-${{ inputs.rid }}')
        self.assertIn("inputs.core == 'true'", core_upload['if'])
        core_attest = next(s for s in steps if s.get('name', '').startswith('Attest native build provenance'))
        self.assertIn("inputs.core == 'true'", core_attest['if'])
        jni_upload = next(s for s in uploads if s['with']['name'] == 'jni-${{ inputs.rid }}')
        self.assertNotIn('inputs.core', jni_upload['if'])
        script = workflow_steps.text(ACTIONS / 'musl-native/build-musl.sh')
        self.assertIn('core=${CORE:-true}', script)
        self.assertIn('if [ "$CORE" = true ]', script)


class InlineContainerScriptTests(unittest.TestCase):
    """A script handed to a container as `sh -euc '...'` is one single-quoted string: an
    apostrophe in one of its comments ends the string, and the host shell then runs whatever
    follows (a backticked `cargo cdylib` ran on the runner and failed both musl core legs of
    HyperUuid's board, 2026-12-08)."""

    OPENS = re.compile(r"\b(?:sh|bash) -[a-z]*c '\s*$")

    @classmethod
    def comments(cls, text):
        """(line number, line) for each comment line inside an inline container script."""
        inside = False
        for number, line in enumerate(text.splitlines(), 1):
            if not inside:
                inside = bool(cls.OPENS.search(line))
            elif line.lstrip().startswith('#'):
                yield number, line
            elif line.count("'") % 2:
                inside = False

    def test_no_comment_in_an_inline_container_script_ends_its_string(self):
        root = ACTIONS.parent
        files = [f for f in sorted(root.rglob('*')) if f.suffix in ('.sh', '.yml')]
        seen = 0
        for path in files:
            for number, line in self.comments(path.read_text()):
                seen += 1
                with self.subTest(file=str(path.relative_to(root)), line=number):
                    self.assertNotIn("'", line)
                    self.assertNotIn('`', line)
        self.assertGreaterEqual(seen, 5)

    def test_the_rule_sees_an_apostrophe(self):
        text = 'docker run "$image" sh -euc \'\n    # fine\n    # the crate\'s own\n    cargo test\n\'\n# it\'s outside\n'
        self.assertEqual([n for n, line in self.comments(text) if "'" in line], [3])


class MuslSuiteTests(unittest.TestCase):
    """suite-musl.sh demands the musl core for every binding that loads it; Go's translated
    core loads nothing, so a consumer's hyper-test-go.yml musl leg runs it with no library dir."""

    def run_suite(self, binding, lib_dir):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'repo/rust').mkdir(parents=True)
            (root / 'repo/rust/Cargo.toml').write_text('[package]\n')
            (root / 'bin').mkdir()
            fake = root / 'bin/docker'
            fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$DOCKER_LOG"\n')
            fake.chmod(0o755)
            env = {**os.environ, 'PATH': f"{root / 'bin'}:{os.environ['PATH']}", 'DOCKER_LOG': str(root / 'docker.log')}
            run = subprocess.run(['bash', str(ACTIONS / 'musl-suite/suite-musl.sh'), binding, 'crate', 'linux-musl-x64',
                                  str(root / 'repo'), str(root / lib_dir)], env=env, capture_output=True, text=True)
            log = workflow_steps.text(root / 'docker.log') if (root / 'docker.log').exists() else ''
            return run, log

    def test_go_runs_without_a_musl_library(self):
        run, log = self.run_suite('go', 'missing')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('golang:1.26-alpine', log)
        self.assertIn('CGO_ENABLED=0 go test', log)

    def test_the_other_bindings_still_demand_the_library(self):
        run, log = self.run_suite('python', 'missing')
        self.assertEqual(run.returncode, 1)
        self.assertIn('run build-musl.sh first', run.stdout + run.stderr)
        self.assertEqual(log, '')


if __name__ == '__main__':
    unittest.main()
