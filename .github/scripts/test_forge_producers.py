"""Regression contracts for isolated Forge producers and immutable action sources."""
from pathlib import Path
import contextlib
import importlib.util
import io
import json
import os
import re
import subprocess
import tempfile
import unittest
import unittest.mock
import workflow_steps

WORKFLOWS = Path(__file__).resolve().parents[1] / 'workflows'


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f'{name}.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_workflow(name):
    """(text, parsed) of one Forge workflow."""
    import yaml_lite
    text = workflow_steps.text(WORKFLOWS / name)
    return text, workflow_steps.workflow(WORKFLOWS / name)


def step_named(name, step, job=None):
    """The one step called `step` in the workflow (in `job`, or in whichever job has it)."""
    jobs = load_workflow(name)[1]['jobs']
    found = [s for key, body in jobs.items() if job in (None, key)
             for s in body.get('steps', []) if s.get('name') == step]
    if len(found) != 1:
        raise AssertionError(f'{name}: {len(found)} steps named {step!r}')
    return found[0]


def shell_of(job, step):
    """The shell a `run` step gets: its own, or the job's `defaults.run.shell`. None is the
    runner's default, which differs by OS."""
    return step.get('shell') or ((job.get('defaults') or {}).get('run') or {}).get('shell')


class PieAcceptanceContracts(unittest.TestCase):
    """hyper-pie-acceptance.yml: PIE installs the released zips on every platform and minor, from
    a leg holding PHP and the pinned PIE only, then a fresh PHP checks the extension."""
    PATH = WORKFLOWS / 'hyper-pie-acceptance.yml'

    def setUp(self):
        import yaml_lite
        self.text = workflow_steps.text(self.PATH)
        self.workflow = workflow_steps.workflow(self.PATH)
        self.steps = self.workflow['jobs']['install']['steps']

    def test_macos_php_comes_from_a_trusted_tap(self):
        # Homebrew refuses to load a formula from a third-party tap until `brew trust` names
        # it, and `brew info`'s refusal is on stderr: HyperUuid's 1.1.0 preparation fell back
        # to the tap's current-minor `php` on every 8.3 and 8.4 macOS leg.
        tap = self.text.index('        brew tap shivammathur/php\n')
        trust = self.text.index('        brew trust shivammathur/php\n')
        probe = self.text.index('        formula="shivammathur/php/php@$MINOR$suffix"\n')
        self.assertTrue(tap < trust < probe, (tap, trust, probe))
        # ... and the probe's refusal, if it ever comes back, is in the log, not /dev/null.
        self.assertIn('if ! brew info --formula "$formula" >/dev/null; then', self.text)
        self.assertNotIn('brew info --formula "$formula" >/dev/null 2>&1', self.text)

    def step(self, name):
        return next(step for step in self.steps if step.get('name') == name)

    def test_called_and_dispatched_with_the_same_inputs(self):
        on = self.workflow['on']
        self.assertEqual(set(on), {'workflow_call', 'workflow_dispatch'})
        called, dispatched = on['workflow_call']['inputs'], on['workflow_dispatch']['inputs']
        self.assertEqual(list(called), ['package', 'extension', 'package_version', 'repository', 'minors', 'companions'])
        self.assertEqual(list(dispatched), list(called))
        for name in called:
            with self.subTest(input=name):
                self.assertEqual(dispatched[name], called[name])
        self.assertEqual(called['repository']['default'], '')
        self.assertIs(called['extension']['required'], True)
        self.assertNotIn('default', called['extension'])

    def test_minors_move_with_the_build_and_the_inventory(self):
        php_ext_package = load_script('php_ext_package')
        minors = ' '.join(php_ext_package.MINORS)
        import yaml_lite
        extension = workflow_steps.workflow(WORKFLOWS / 'hyper-build-php-extension.yml')['on']['workflow_call']['inputs']
        self.assertEqual(self.workflow['on']['workflow_call']['inputs']['minors']['default'], minors)
        self.assertEqual(extension['php_versions']['default'], minors)

    def test_every_platform_on_every_minor(self):
        run = next(s['run'] for s in self.workflow['jobs']['legs']['steps'] if s.get('id') == 'matrix')
        self.assertIn('php_ext_package.py jobs --mode release --versions "$MINORS" --floor \'\'', run)
        self.assertIn('^[0-9]+\\.[0-9]+\\.[0-9]+$', run)
        install = self.workflow['jobs']['install']
        self.assertEqual(install['strategy']['matrix'], '${{ fromJSON(needs.legs.outputs.matrix) }}')
        self.assertIs(install['strategy']['fail-fast'], False)

    def test_the_leg_holds_php_and_the_pinned_pie_only(self):
        fetch = self.step('Fetch PIE, and verify its checksum and attestation')
        self.assertIn('php_ext_package.py" pie-pin', fetch['run'])
        self.assertIn('gh attestation verify "$phar" --owner php', fetch['run'])
        self.assertNotRegex(self.text, r'[0-9a-f]{64}')
        # The legs check out the Forge only: nothing of the consumer's but its Release. The
        # companions job alone also reads the consumer's one file, .github/hyper.json.
        for name, job in self.workflow['jobs'].items():
            checkouts = [s for s in job['steps'] if s.get('uses', '').startswith('actions/checkout@')]
            paths = [c['with']['path'] for c in checkouts]
            self.assertEqual(paths, ['.hyperforge', 'consumer'] if name == 'companions' else ['.hyperforge'], name)
        self.assertNotIn('composer install', self.text)
        self.assertNotIn('cargo', self.text)
        self.assertIn('tools: none', self.text)

    def test_both_install_steps_run_the_leg_script_with_the_bare_version(self):
        for name in ('Install with PIE, then check from a fresh PHP',
                     'Install with PIE, then check from a fresh PHP (Alpine)'):
            with self.subTest(step=name):
                run = self.step(name)['run']
                self.assertRegex(run, r'pie_acceptance\.sh"? "\$[A-Za-z_]+" "\$[A-Za-z_]+" "?\$?/?[A-Za-z_.]+"? '
                                      r'"\$PACKAGE" "\$EXTENSION" "\$PACKAGE_VERSION" "\$REPOSITORY" "\$ENTRY_SHA256" "\$COMPANIONS"')
        self.assertIn('alpine:3.24', self.step('Install with PIE, then check from a fresh PHP (Alpine)')['run'])
        script = workflow_steps.text(WORKFLOWS.parent / 'scripts/pie_acceptance.sh')
        self.assertIn('release_tag="v$package_version"', script)
        self.assertIn('install --no-interaction "$@" "$package:$release_tag"', script)
        self.assertIn('repository:add "$@" vcs "$repository"', script)
        self.assertIn('"$target_php" "$here/pie_acceptance.php" "$extension" "$package_version" "$entry_sha256"', script)
        self.assertIn('-e EXTENSION ', self.step('Install with PIE, then check from a fresh PHP (Alpine)')['run'])
        self.assertIn('-e ENTRY_SHA256 ', self.step('Install with PIE, then check from a fresh PHP (Alpine)')['run'])
        self.assertIn('-e COMPANIONS ', self.step('Install with PIE, then check from a fresh PHP (Alpine)')['run'])
        self.assertEqual(self.workflow['jobs']['install']['env']['EXTENSION'], '${{ inputs.extension }}')

    def test_the_installed_file_is_the_release_zips_entry(self):
        # Before PIE runs, each leg downloads its own zip from the Release, verifies the release
        # attestation over it against a real release, and hands its entry's sha256 to the checks.
        fetch = self.step("Fetch this leg's zip from the Release, and verify it")
        run = fetch['run']
        self.assertIn('php_ext_package.py" asset --rid "$RID" --minor "$MINOR" --version "$tag" --extension "$EXTENSION"', run)
        self.assertIn('tag="v$PACKAGE_VERSION"', run)
        self.assertIn('gh release download "$tag" --repo "$release_repo" --pattern "$name"', run)
        self.assertIn('gh attestation verify "$zip" --repo "$release_repo" --source-ref "refs/tags/$tag"', run)
        self.assertIn('--predicate-type https://github.com/SkunkWerkx/.github/predicates/release/v1', run)
        self.assertIn('if [ -z "$REPOSITORY" ]; then', run)
        self.assertIn('release_repo=$GITHUB_REPOSITORY', run)
        self.assertIn('echo "ENTRY_SHA256=$sha256" >> "$GITHUB_ENV"', run)
        self.assertEqual(fetch['env']['GH_TOKEN'], '${{ github.token }}')
        names = [step.get('name') for step in self.steps]
        for install in ('Install with PIE, then check from a fresh PHP',
                        'Install with PIE, then check from a fresh PHP (Alpine)'):
            self.assertLess(names.index("Fetch this leg's zip from the Release, and verify it"), names.index(install))
        self.assertEqual(self.workflow['jobs']['install']['permissions']['attestations'], 'read')
        php = workflow_steps.text(WORKFLOWS.parent / 'scripts/pie_acceptance.php')
        self.assertIn("hash_file('sha256', $file) === $entrySha256", php)
        self.assertIn("ini_get('extension_dir')", php)

    def test_both_install_steps_authenticate_composer_to_github_without_logging_it(self):
        auth = '\'{"github-oauth":{"github.com":"${{ github.token }}"}}\''
        for name in ('Install with PIE, then check from a fresh PHP',
                     'Install with PIE, then check from a fresh PHP (Alpine)'):
            with self.subTest(step=name):
                self.assertEqual(self.step(name)['env']['COMPOSER_AUTH'], auth.strip("'"))
        self.assertIn('-e COMPOSER_AUTH ', self.step('Install with PIE, then check from a fresh PHP (Alpine)')['run'])
        self.assertEqual(self.text.count('COMPOSER_AUTH'), 3)
        self.assertNotRegex(self.text, r'(echo|printf|cat)[^\n]*COMPOSER_AUTH')
        script = workflow_steps.text(WORKFLOWS.parent / 'scripts/pie_acceptance.sh')
        self.assertNotIn('COMPOSER_AUTH', script)
        self.assertNotIn('set -x', script)

    def test_the_checks_are_the_corpus_vectors(self):
        php = workflow_steps.text(WORKFLOWS.parent / 'scripts/pie_acceptance.php')
        self.assertIn("const V5_EXPECT = '2ed6657d-e927-568b-95e1-2665a8aea6a2';", php)
        self.assertIn("const SQL_ORDER = '07060504-0908-0080-8000-017f22e279b0';", php)
        self.assertIn('phpversion($extension) === $version', php)
        self.assertNotIn('ini_set', php)
        # The extension is an argument; the API checks are keyed by it, and an extension with
        # none fails rather than passing on checks that aren't its own.
        self.assertNotIn("const EXTENSION", php)
        self.assertIn("if (!isset($checks[$extension])) {", php)
        for extension in ('hyperuuid', 'hypercast', 'hypertabular'):
            self.assertIn(f"$checks['{extension}'] = static function ()", php)
        # HyperCast's: corpus/integer.json's ok and malformed i32 lines.
        self.assertIn('{"type": "i32", "input": "(1,234)", "expect": "ok", "value": -1234}', php)
        self.assertIn('{"type": "i32", "input": "12.5", "expect": "malformed", "fault": [2, 1]}', php)
        # HyperTabular's: corpus/delimited.json's faulted-cell case, and its companion.
        self.assertIn('const TABULAR_INPUT = "a,b,c\\n12x4,256,x\\n -1,7,no\\n";', php)
        self.assertIn("extension_loaded('hypercast')", php)

    def test_each_leg_installs_into_a_php_of_its_thread_safety(self):
        # Both ways on every platform: setup-php's phpts, the tap's -zts formulae, and the
        # official php:<minor>-zts-alpine image on musl (Alpine packages no ZTS PHP).
        setup = next(step for step in self.steps if step.get('uses', '').startswith('shivammathur/setup-php'))
        self.assertEqual(setup['env']['phpts'], '${{ matrix.slots[0].ts }}')
        # A job is a platform; each slot writes its own MINOR and TS for the steps after it.
        self.assertNotIn('TS', self.workflow['jobs']['install']['env'])
        self.assertNotIn('MINOR', self.workflow['jobs']['install']['env'])
        self.assertIn("suffix=''; if [ \"$TS\" = zts ]; then suffix=-zts; fi", self.text)
        self.assertIn('formula=shivammathur/php/php$suffix', self.text)
        fetch = self.step("Fetch this leg's zip from the Release, and verify it")
        self.assertIn('--extension "$EXTENSION" --ts "$TS"', fetch['run'])
        alpine = self.step('Install with PIE, then check from a fresh PHP (Alpine)')['run']
        self.assertIn('"php:$MINOR-zts-alpine"', alpine)
        self.assertIn('if [ "$TS" = zts ]; then', alpine)
        install = self.workflow['jobs']['install']
        self.assertEqual(install['name'], '${{ matrix.rid }}')
        # The leg's PHP is checked to be what the leg names before PIE asks it for a name.
        check = self.step("The leg's PHP is its thread safety")
        self.assertIn('PHP_ZTS', check['run'])
        names = [step.get('name') for step in self.steps]
        self.assertLess(names.index("The leg's PHP is its thread safety"),
                        names.index('Install with PIE, then check from a fresh PHP'))

    def test_companions_install_first_on_every_leg(self):
        # HyperTabular's extension requires ext-hypercast: PIE installs each companion before the
        # package, as a consumer must, on both triggers and both install steps.
        for trigger in ('workflow_call', 'workflow_dispatch'):
            companions = self.workflow['on'][trigger]['inputs']['companions']
            self.assertEqual((companions['type'], companions['default']), ('string', ''))
        # The list is the consumer's block's, or the input when there is none (the companions job).
        self.assertEqual(self.workflow['jobs']['install']['env']['COMPANIONS'], '${{ needs.companions.outputs.companions }}')
        script = workflow_steps.text(WORKFLOWS.parent / 'scripts/pie_acceptance.sh')
        self.assertIn('companions=${9:-}', script)
        loop = script.index('for companion in $companions; do')
        self.assertIn('"$pie_php" "$phar" install --no-interaction "$@" "$companion"', script)
        self.assertLess(loop, script.index('install --no-interaction "$@" "$package:$release_tag"'))


class PhpExtensionContracts(unittest.TestCase):
    """hyper-build-php-extension.yml builds, tests and packs the PIE zips; nothing else builds
    PHP, and the ext-ffi suites are gone."""
    PATH = WORKFLOWS / 'hyper-build-php-extension.yml'
    MUSL = WORKFLOWS.parent / 'scripts/php_ext_musl.sh'

    def setUp(self):
        import yaml_lite
        self.text = workflow_steps.text(self.PATH)
        self.workflow = workflow_steps.workflow(self.PATH)
        self.jobs = self.workflow['jobs']
        self.steps = self.jobs['build']['steps']

    def step(self, name):
        return next(step for step in self.steps if step.get('name') == name)

    def test_macos_php_comes_from_a_trusted_tap(self):
        # Homebrew refuses to load a formula from a third-party tap until `brew trust` names
        # it, and `brew info`'s refusal is on stderr: HyperUuid's 1.1.0 preparation fell back
        # to the tap's current-minor `php` on every 8.3 and 8.4 macOS leg.
        tap = self.text.index('        brew tap shivammathur/php\n')
        trust = self.text.index('        brew trust shivammathur/php\n')
        probe = self.text.index('        formula="shivammathur/php/php@$MINOR$suffix"\n')
        self.assertTrue(tap < trust < probe, (tap, trust, probe))
        # ... and the probe's refusal, if it ever comes back, is in the log, not /dev/null.
        self.assertIn('if ! brew info --formula "$formula" >/dev/null; then', self.text)
        self.assertNotIn('brew info --formula "$formula" >/dev/null 2>&1', self.text)

    def test_no_leg_builds_a_php_runtime(self):
        # The osx-x64 leg compiled PHP from php.net's source under Rosetta on every uncached run
        # (HyperUuid run 41188206120: 15 minutes stalled at link, then cancelled). The rule since
        # 2026-10-31: a leg takes the runtime its platform packages, or there is no leg.
        for needle in ('php_macos_x86_64', 'osx-x64', 'x86_64-apple-darwin', 'Rosetta'):
            with self.subTest(needle=needle):
                self.assertNotIn(needle, self.text)
                self.assertNotIn(needle, workflow_steps.text(WORKFLOWS / 'hyper-pie-acceptance.yml'))
        self.assertFalse((WORKFLOWS.parent / 'scripts/php_macos_x86_64.sh').exists())

    def test_inputs(self):
        inputs = self.workflow['on']['workflow_call']['inputs']
        self.assertEqual(set(inputs), {'crate', 'mode', 'php_versions', 'php_floor_version', 'attest_native',
                                       'php_companions', 'lint'})
        self.assertEqual(inputs['php_versions']['default'], '8.3 8.4 8.5')
        self.assertEqual(inputs['php_companions']['type'], 'string')
        self.assertEqual(inputs['php_companions']['default'], '')
        self.assertEqual(inputs['mode']['default'], 'release')

    def test_each_leg_builds_against_a_php_of_its_thread_safety(self):
        # A job is a platform; each of its slots writes its own MINOR and TS for the steps after it.
        self.assertNotIn('TS', self.jobs['build']['env'])
        self.assertNotIn('MINOR', self.jobs['build']['env'])
        self.assertEqual(self.jobs['build']['name'], '${{ matrix.rid }}')
        slot = next(step for step in self.steps if step.get('name') == 'This slot')
        self.assertEqual(slot['env'], {'SLOT_MINOR': '${{ matrix.slots[0].minor }}', 'SLOT_TS': '${{ matrix.slots[0].ts }}',
                                       'SLOT_ARTIFACT': '${{ matrix.slots[0].artifact }}'})
        self.assertIn('echo "TS=$SLOT_TS"', slot['run'])
        self.assertIn('echo "MINOR=$SLOT_MINOR"', slot['run'])
        self.assertIn('rm -rf rust/target/php php-ext', slot['run'])
        setup = next(step for step in self.steps if step.get('uses', '').startswith('shivammathur/setup-php'))
        self.assertEqual(setup['env']['phpts'], '${{ matrix.slots[0].ts }}')
        self.assertIn("suffix=''; if [ \"$TS\" = zts ]; then suffix=-zts; fi", self.text)
        self.assertIn('formula=shivammathur/php/php$suffix', self.text)
        musl = self.step('Build, load-check, test and pack on Alpine')
        self.assertTrue(musl['run'].rstrip("'").endswith('"$PIE_PHAR" "php-dist/$ARTIFACT" "$TS"'), musl['run'])
        fetch = self.step('Fetch the companions')
        self.assertEqual(fetch['with']['leg'],
                         'hyper-build-php-extension.yml:build:${{ matrix.rid }}:minor=${{ matrix.slots[0].minor }}:ts=${{ matrix.slots[0].ts }}')
        # A PHP of the other mode would build, load and pack a zip named for it under this leg's
        # artifact; the leg fails first, before the build.
        check = self.step("The leg's PHP is its thread safety")
        self.assertEqual(check['if'], "matrix.kind != 'musl'")
        self.assertIn('PHP_ZTS', check['run'])
        names = [step.get('name') for step in self.steps]
        self.assertLess(names.index("The leg's PHP is its thread safety"), names.index('Build the extension'))
        script = workflow_steps.text(self.MUSL)
        self.assertIn('ts=${8:-nts}', script)
        self.assertIn('"php:$minor-zts-alpine"', script)
        self.assertIn('PHP_ZTS', script)

    def test_a_pull_requests_php_leg_takes_setup_phps_zts(self):
        # The image's PHP is NTS: it can't serve a ZTS leg, so no leg special-cases it.
        self.assertNotIn('pr_legs', self.workflow['on']['workflow_call']['inputs'])
        setup = next(step for step in self.steps if step.get('uses', '').startswith('shivammathur/setup-php'))
        self.assertEqual(setup['if'], "matrix.kind == 'glibc' || matrix.kind == 'windows'")
        self.assertNotIn("The image's PHP is the leg's minor", [step.get('name') for step in self.steps])

    def test_version_job_reads_the_crate_version_at_the_commit_and_derives_the_tag(self):
        version = self.jobs['version']
        self.assertEqual(set(version['outputs']), {'package_version', 'release_tag', 'matrix', 'env_prefix'})
        run = next(step['run'] for step in version['steps'] if step.get('id') == 'version')
        self.assertIn('cargo metadata --no-deps --format-version 1', run)
        self.assertIn('.packages[] | select(.name == $crate) | .version', run)
        self.assertIn("^[0-9]+\\.[0-9]+\\.[0-9]+$", run)
        self.assertIn('release_tag=v$package_version', run)
        matrix = next(step['run'] for step in version['steps'] if step.get('id') == 'matrix')
        self.assertIn('php_ext_package.py" jobs --mode "$MODE" --versions "$PHP_VERSIONS" --floor "$PHP_FLOOR_VERSION"', matrix)
        build = self.jobs['build']
        self.assertEqual(build['needs'], 'version')
        self.assertEqual(build['strategy']['matrix'], '${{ fromJSON(needs.version.outputs.matrix) }}')
        self.assertIs(build['strategy']['fail-fast'], False)

    def test_the_tag_reaches_only_the_packer_and_the_bare_version_only_the_load_check(self):
        texts = (self.text, workflow_steps.text(self.MUSL))
        for text in texts:
            text = text.replace('\\\n', ' ')  # shell line continuations
            packs = re.findall(r'php_ext_package\.py"? pack[^\n]*', text)
            self.assertTrue(packs)
            for call in packs:
                self.assertIn('--version "$RELEASE_TAG"', call)
            for call in re.findall(r'php_ext_load_check\.php"? [^\n]*', text):
                self.assertTrue(call.rstrip().endswith('"$CRATE" "$PACKAGE_VERSION"'), call)
        self.assertEqual(set(re.findall(r'RELEASE_TAG: (.*)', self.text)), {'${{ needs.version.outputs.release_tag }}'})
        self.assertEqual(set(re.findall(r'PACKAGE_VERSION: (.*)', self.text)),
                         {'${{ needs.version.outputs.package_version }}'})
        # release_tag is written once, as "v" + package_version, and read only as the job output.
        rest = self.text
        for known in ('needs.version.outputs.release_tag', 'steps.version.outputs.release_tag',
                      'release_tag=v$package_version', '      release_tag:', '`release_tag`'):
            rest = rest.replace(known, '')
        self.assertNotIn('release_tag', rest)
        check = workflow_steps.text(WORKFLOWS.parent / 'scripts/php_ext_load_check.php')
        self.assertIn('phpversion($crate)', check)
        self.assertIn('!== $want', check)

    def test_rustc_bootstrap_is_set_once_on_the_windows_build_step(self):
        code = '\n'.join(line for line in self.text.splitlines() if not line.lstrip().startswith('#'))
        self.assertEqual(code.count('RUSTC_BOOTSTRAP'), 1)
        steps = [step for step in self.steps if 'RUSTC_BOOTSTRAP' in (step.get('env') or {})]
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]['env']['RUSTC_BOOTSTRAP'], '1')
        self.assertEqual(steps[0]['if'], "runner.os == 'Windows'")
        self.assertIn('abi_vectorcall', self.text)
        self.assertIn('rust-lang/rust#124485', self.text)
        # hyper-build-wasm.yml's one build-std step is the only other (WasmToolchainContracts).
        others = [p for p in sorted(WORKFLOWS.glob('*.yml')) if p.name not in (self.PATH.name, 'hyper-build-wasm.yml')]
        self.assertGreater(len(others), 20)
        for other in others:
            self.assertNotIn('RUSTC_BOOTSTRAP', workflow_steps.text(other), other.name)
        self.assertNotIn('RUSTC_BOOTSTRAP', workflow_steps.text(self.MUSL))

    def test_phpunit_runs_on_every_leg(self):
        test = self.step('Test the extension (composer test)')
        self.assertEqual(test['if'], "matrix.kind != 'musl'")
        self.assertIn('tools/run-tests.php', test['run'])
        self.assertIn('export "${ENV_PREFIX}_PHP_EXTENSION=$EXTENSION"', test['run'])
        self.assertIn('if [ "$STUBS" = true ]; then export "${ENV_PREFIX}_CHECK_STUBS=1"; fi', test['run'])
        self.assertEqual(test['env']['STUBS'], '${{ matrix.slots[0].stubs }}')
        self.assertEqual(self.jobs['build']['env']['ENV_PREFIX'], '${{ needs.version.outputs.env_prefix }}')
        musl = workflow_steps.text(self.MUSL)
        self.assertIn('php tools/run-tests.php', musl)
        self.assertEqual(self.step('Build, load-check, test and pack on Alpine')['if'], "matrix.kind == 'musl'")

    DERIVE = "printf '%s' \"$CRATE\" | tr '[:lower:]-' '[:upper:]_'"

    def test_no_crate_name_is_hard_coded_in_the_suite_variables(self):
        for path in (self.PATH, self.MUSL):
            with self.subTest(path=path.name):
                self.assertNotIn('HYPERUUID_', workflow_steps.text(path))

    def test_the_suite_variable_prefix_is_derived_from_the_crate_the_same_way_in_both(self):
        version = next(s for s in self.jobs['version']['steps'] if s.get('id') == 'version')
        self.assertIn(f'env_prefix=$({self.DERIVE})', version['run'])
        self.assertEqual(self.jobs['version']['outputs']['env_prefix'],
                         '${{ steps.version.outputs.env_prefix }}')
        musl = workflow_steps.text(self.MUSL)
        self.assertIn('env_prefix=$(' + self.DERIVE.replace('$CRATE', '$crate') + ')', musl)
        self.assertIn('-e "${env_prefix}_PHP_EXTENSION=/ext/$crate.so"', musl)
        for crate, prefix in (('hyperuuid', 'HYPERUUID'), ('hypercast', 'HYPERCAST'),
                              ('hyper-tabular', 'HYPER_TABULAR')):
            with self.subTest(crate=crate):
                out = subprocess.run(['bash', '-c', self.DERIVE], env={'CRATE': crate, 'PATH': os.environ['PATH']},
                                     capture_output=True, text=True, check=True).stdout
                self.assertEqual(out, prefix)

    def test_each_leg_loads_packs_and_uploads_its_zip_and_release_attests_it(self):
        load = self.step('Load-check the extension, and record the ABI it is pinned to')
        self.assertEqual(load['if'], "matrix.kind != 'musl'")
        self.assertIn('-d "extension=$EXTENSION"', load['run'])
        upload = next(step for step in self.steps if str(step.get('uses', '')).startswith('actions/upload-artifact@'))
        # The literal name php_ext_package.artifact_name gives the leg: companion_map resolves
        # upload names by plain lookup, and NTS keeps the name existing pins carry.
        self.assertEqual(upload['with']['name'], '${{ matrix.slots[0].artifact }}')
        # Its own directory: a job packs a zip per slot, and each upload and attestation takes one.
        self.assertEqual(upload['with']['path'], 'php-dist/${{ matrix.slots[0].artifact }}/*.zip')
        attest = next(step for step in self.steps if str(step.get('uses', '')).startswith('actions/attest-build-provenance@'))
        self.assertIn("inputs.attest_native && github.event.inputs.purpose == 'release'", attest['if'])
        self.assertEqual(attest['with']['subject-path'], 'php-dist/${{ matrix.slots[0].artifact }}/*.zip')
        glibc = self.step('glibc floor — nothing newer than GLIBC_2.34 is referenced')
        self.assertEqual(glibc['if'], "inputs.mode != 'pr' && matrix.kind == 'glibc'")

    def test_pie_acceptance_runs_as_root_where_pie_would_refuse_to_prompt(self):
        # v1.1.0's replay: the six glibc legs died in PIE with "PIE needed to elevate privileges
        # with /usr/bin/sudo, but you are running in a non-interactive terminal". PIE's rule
        # (src/File/Sudo.php) is: extension_dir not writable, not root, no terminal -> refuse.
        # Under exactly that condition the script re-runs itself as root before any PIE call,
        # so PIE's per-user repositories, cache and ini writes all happen as one user.
        script = workflow_steps.text(WORKFLOWS.parent / 'scripts/pie_acceptance.sh')
        guard = ('if [ "$(id -u)" != 0 ] && [ ! -t 0 ] '
                 '&& [ ! -w "$("$target_php" -r \'echo ini_get("extension_dir");\')" ]; then')
        self.assertIn(guard, script)
        self.assertIn('exec sudo -n -E "$0" "$@"', script)
        self.assertLess(script.index(guard), script.index('"$pie_php" "$phar"'))
        self.assertLess(script.index(guard), script.index('\nset --\n'))
        self.assertNotIn('sudo', script[script.index('"$pie_php" "$phar"'):])

    def test_pie_comes_from_the_packer_pin_checked_by_hash_and_attestation_before_any_pack(self):
        fetch = self.step('Fetch PIE, and verify its checksum and attestation')
        self.assertIn('php_ext_package.py" pie-pin', fetch['run'])
        self.assertIn('gh attestation verify "$phar" --owner php', fetch['run'])
        self.assertEqual(fetch['env']['GH_TOKEN'], '${{ github.token }}')
        self.assertNotRegex(self.text, r'[0-9a-f]{64}')
        names = [step.get('name') for step in self.steps]
        self.assertLess(names.index('Fetch PIE, and verify its checksum and attestation'),
                        names.index('Build, load-check, test and pack on Alpine'))
        self.assertLess(names.index('Fetch PIE, and verify its checksum and attestation'),
                        names.index('Pack the PIE zip'))

    def test_the_build_is_the_crate_php_ext_alias(self):
        for name in ('Build the extension', 'Build the extension (Windows)'):
            self.assertIn('cargo php-ext', self.step(name)['run'], name)
        self.assertIn('cargo php-ext', workflow_steps.text(self.MUSL))
        # `--features php` is clippy's only (below); every build of the crate is the alias. A
        # companion's build is php_ext_companions.py's, against the companion's own manifest.
        self.assertEqual(self.text.count('--features php'), 1)
        self.assertNotIn('--features php', workflow_steps.text(self.MUSL))
        self.assertNotIn('cargo rustc', self.text)
        self.assertNotIn('cargo rustc', workflow_steps.text(self.MUSL))

    def test_clippy_runs_over_the_php_feature_on_the_stub_leg(self):
        # hyper-core.yml's clippy lints every other feature set but can't build this one (PHP headers and
        # libclang); the stub leg has both.
        clippy = self.step('Clippy over the extension (the php feature)')
        self.assertEqual(clippy['if'], "inputs.mode != 'pr' && matrix.slots[0].stubs == 'true'")
        self.assertEqual(clippy['working-directory'], 'rust')
        self.assertEqual(clippy['run'], 'cargo clippy --features php -- -D warnings')
        toolchain = next(step for step in self.steps
                         if str(step.get('uses', '')).startswith('dtolnay/rust-toolchain@'))
        self.assertEqual(toolchain['with']['components'], "${{ matrix.stubs && 'clippy' || '' }}")
        names = [step.get('name') for step in self.steps]
        self.assertLess(names.index('Stub generator prerequisites (cargo-php, libclang)'),
                        names.index('Clippy over the extension (the php feature)'))
        self.assertLess(names.index('Point bindgen at one system LLVM, not at Swift\'s clang'),
                        names.index('Clippy over the extension (the php feature)'))

    def test_the_packer_is_told_the_crate_as_the_extension(self):
        for text in (self.text, workflow_steps.text(self.MUSL)):
            text = text.replace('\\\n', ' ')
            packs = re.findall(r'php_ext_package\.py"? pack[^\n]*', text)
            self.assertTrue(packs)
            for call in packs:
                self.assertIn('--extension "$CRATE"', call)
        for name in ('php_ext_package.py', 'pie_asset_names.php', 'pie_acceptance.sh'):
            self.assertNotIn("'hyperuuid'", workflow_steps.text(WORKFLOWS.parent / 'scripts' / name), name)
        # The allocator scan leaves the extension's sources out, file and directory, where it runs.
        for name in ('hyper-core-checks.yml', 'hyper-core-proofs.yml'):
            with self.subTest(workflow=name):
                scan = step_named(name, 'assert the core links no allocator')['run']
                self.assertNotIn('--exclude=php_ext.rs;', scan)
                self.assertIn('--exclude=php_ext.rs --exclude-dir=php_ext', scan)

    def test_no_other_workflow_runs_a_php_suite(self):
        # PHP is built, loaded and tested here alone: no core or binding workflow, and no musl
        # suite, sets PHP up or runs the retired ext-ffi suites.
        suite = workflow_steps.text(WORKFLOWS.parent / 'actions/musl-suite/suite-musl.sh')
        others = [p for p in sorted(WORKFLOWS.glob('hyper-core*.yml')) + sorted(WORKFLOWS.glob('hyper-test-*.yml'))]
        self.assertEqual(len(others), 12)
        for name, text in [(p.name, workflow_steps.text(p)) for p in others] + [('suite-musl.sh', suite)]:
            for gone in ('ext-ffi', 'ffi.enable', 'phpunit', 'setup-php', 'php/src/native', '--features php'):
                with self.subTest(file=name, gone=gone):
                    self.assertNotIn(gone, text)
        self.assertNotIn('\n  php)', suite)


class PhpCompanionContracts(unittest.TestCase):
    """`php_companions`: the suite loads each named dependency's own PHP extension, built by
    php_ext_companions.py from the registry source of the version Cargo.lock pins, beside the
    crate's; the crate's build, its zip and the one RUSTC_BOOTSTRAP step are untouched."""
    PATH = WORKFLOWS / 'hyper-build-php-extension.yml'
    MUSL = WORKFLOWS.parent / 'scripts/php_ext_musl.sh'
    SCRIPT = WORKFLOWS.parent / 'scripts/php_ext_companions.py'
    INDEX = 'registry+https://github.com/rust-lang/crates.io-index'

    def setUp(self):
        import yaml_lite
        self.text = workflow_steps.text(self.PATH)
        self.workflow = workflow_steps.workflow(self.PATH)
        self.steps = self.workflow['jobs']['build']['steps']
        self.companions = load_script('php_ext_companions')

    def step(self, name):
        return next(step for step in self.steps if step.get('name') == name)

    def package(self, name='hypercast', version='1.0.0', source=INDEX, kinds=('rlib',)):
        return {'name': name, 'version': version, 'source': source,
                'manifest_path': f'/registry/{name}-{version}/Cargo.toml',
                'targets': [{'name': f'{name}_tests', 'kind': ['test']},
                            {'name': name.replace('-', '_'), 'kind': list(kinds)}]}

    def test_empty_by_default_and_every_leg_gates_on_it(self):
        self.assertEqual(self.workflow['on']['workflow_call']['inputs']['php_companions']['default'], '')
        # The list the legs build is the block's or the input's (hyper_config.py), set once into
        # COMPANIONS by a step (test_companion_workflows.py pins that step and the skip).
        self.assertNotIn('COMPANIONS', self.workflow['jobs']['build']['env'])
        unix = self.step('Build the companion extensions')
        self.assertTrue(unix['if'].startswith("steps.companions.outputs.companions != '' && "))
        self.assertTrue(unix['if'].endswith("&& (matrix.kind == 'glibc' || matrix.kind == 'macos')"))
        windows = self.step('Build the extension (Windows)')['run']
        self.assertIn('if ($env:COMPANIONS) {\n  python "../$env:FORGE_SCRIPTS/php_ext_companions.py"', windows)
        musl = workflow_steps.text(self.MUSL)
        self.assertIn('if [ -n "$COMPANIONS" ]; then\n      apk add --no-cache python3 >/dev/null\n'
                      '      python3 /forge/.github/scripts/php_ext_companions.py', musl)
        self.assertIn('for companion in ${COMPANIONS:-}; do', musl)
        # ... and an empty list builds nothing, without so much as reading the lock.
        with unittest.mock.patch.object(self.companions.subprocess, 'run', side_effect=AssertionError('ran')):
            with tempfile.TemporaryDirectory() as tmp:
                self.assertEqual(self.companions.main(['--companions', ' ', '--out', f'{tmp}/out',
                                                       '--target-root', tmp, '--env-file', f'{tmp}/env']), 0)
                self.assertEqual(os.listdir(tmp), [])

    def test_every_leg_runs_the_one_script_from_the_crate_rust_dir(self):
        unix = self.step('Build the companion extensions')
        self.assertEqual(unix['working-directory'], 'rust')
        self.assertEqual(unix['run'], 'python3 "../$FORGE_SCRIPTS/php_ext_companions.py" --companions "$COMPANIONS" '
                                      '--out ../php-ext --target-root "$RUNNER_TEMP/$ARTIFACT" --env-file "$GITHUB_ENV"')
        windows = self.step('Build the extension (Windows)')
        self.assertEqual(windows['working-directory'], 'rust')
        self.assertIn('--companions $env:COMPANIONS --out ../php-ext --target-root "$env:RUNNER_TEMP/$env:ARTIFACT" '
                      '--env-file $env:GITHUB_ENV\n  if ($LASTEXITCODE) { exit $LASTEXITCODE }', windows['run'])
        # The companion builds after the crate's own, in the step that holds the toolset and the
        # bootstrap variable: no second step carries it (the RUSTC_BOOTSTRAP contract above).
        self.assertLess(windows['run'].index('cargo php-ext'), windows['run'].index('php_ext_companions.py'))
        self.assertEqual(windows['env']['RUSTC_BOOTSTRAP'], '1')
        self.assertNotIn('RUSTC_BOOTSTRAP', workflow_steps.text(self.SCRIPT))
        names = [step.get('name') for step in self.steps]
        self.assertLess(names.index('Build the extension'), names.index('Build the companion extensions'))
        self.assertLess(names.index('Build the companion extensions'), names.index('Test the extension (composer test)'))
        self.assertEqual(sum('php_ext_companions.py' in str(step.get('run', '')) for step in self.steps), 2)
        musl = workflow_steps.text(self.MUSL)
        self.assertIn('-v "$build_dir:/out" -v "$forge_root:/forge:ro"', musl)
        self.assertLess(musl.index('    cargo php-ext\n'), musl.index('python3 /forge/.github/scripts/php_ext_companions.py'))
        self.assertIn('--out /out --target-root /companions', musl)

    def test_a_companion_builds_from_the_locked_registry_version_only(self):
        pick = self.companions.locked_package
        crates_io = self.package()
        self.assertIs(pick({'packages': [self.package('hypertabular', source=None), crates_io]}, 'hypercast'), crates_io)
        sparse = self.package(source='sparse+https://index.crates.io/')
        self.assertIs(pick({'packages': [sparse]}, 'hypercast'), sparse)
        refusals = {
            'a path': [self.package(source=None)],
            'git': [self.package(source='git+https://github.com/SkunkWerkx/HyperCast#abc')],
            'absent': [self.package('hyperuuid')],
            'two versions': [self.package(), self.package(version='0.9.0')],
            'registry and path': [self.package(), self.package(version='1.1.0', source=None)],
        }
        for case, packages in refusals.items():
            with self.subTest(case=case), self.assertRaises(SystemExit) as refused:
                pick({'packages': packages}, 'hypercast')
            self.assertTrue(str(refused.exception.code).startswith('::error::'), case)
        command = self.companions.build_command(crates_io, '/t/companion-hypercast')
        self.assertEqual(command[:3], ['cargo', 'rustc', '--locked'])
        self.assertEqual(command[command.index('--manifest-path') + 1], '/registry/hypercast-1.0.0/Cargo.toml')
        self.assertEqual(command[command.index('--target-dir') + 1], '/t/companion-hypercast')
        # The flags of the crates' own alias, `rustc --release --crate-type cdylib --features php`.
        joined = ' '.join(command)
        for flags in ('--release', '--crate-type cdylib', '--features php', '--lib'):
            self.assertIn(flags, joined)

    def test_the_suite_variable_is_named_as_the_crate_one(self):
        derive = PhpExtensionContracts.DERIVE
        for crate in ('hypercast', 'hyper-cast', 'hyperuuid'):
            with self.subTest(crate=crate):
                prefix = subprocess.run(['bash', '-c', derive], env={'CRATE': crate, 'PATH': os.environ['PATH']},
                                        capture_output=True, text=True, check=True).stdout
                self.assertEqual(self.companions.env_name(crate), f'{prefix}_PHP_EXTENSION')
        musl = workflow_steps.text(self.MUSL)
        self.assertIn('companion_env+=(-e "$(' + derive.replace('$CRATE', '$companion') + ')'
                      '_PHP_EXTENSION=/ext/$companion.so")', musl)
        self.assertIn('"${companion_env[@]}"', musl)
        for platform, lib, staged in (('linux', 'libhyper_cast.so', 'hyper-cast.so'),
                                      ('darwin', 'libhyper_cast.dylib', 'hyper-cast.so'),
                                      ('win32', 'hyper_cast.dll', 'hyper-cast.dll')):
            with self.subTest(platform=platform):
                self.assertEqual(self.companions.library_name(self.package('hyper-cast'), platform), lib)
                self.assertEqual(self.companions.staged_name('hyper-cast', platform), staged)

    def test_main_builds_stages_and_exports_each_companion(self):
        metadata = {'packages': [self.package('hypertabular', source=None), self.package()]}
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            if command[:2] == ['cargo', 'metadata']:
                self.assertEqual(command, ['cargo', 'metadata', '--locked', '--format-version', '1'])
                return subprocess.CompletedProcess(command, 0, stdout=json.dumps(metadata))
            release = Path(command[command.index('--target-dir') + 1]) / 'release'
            release.mkdir(parents=True)
            (release / self.companions.library_name(self.package())).write_bytes(b'ext')
            return subprocess.CompletedProcess(command, 0)

        with tempfile.TemporaryDirectory() as tmp, \
                unittest.mock.patch.object(self.companions.subprocess, 'run', side_effect=run), \
                contextlib.redirect_stdout(io.StringIO()):
            env = Path(tmp, 'env')
            env.write_text('EXTENSION=/crate.so\n')
            self.companions.main(['--companions', 'hypercast', '--out', f'{tmp}/php-ext',
                                  '--target-root', f'{tmp}/temp', '--env-file', str(env)])
            staged = Path(tmp, 'php-ext', self.companions.staged_name('hypercast')).resolve()
            self.assertEqual(staged.read_bytes(), b'ext')
            self.assertEqual(workflow_steps.text(env), f'EXTENSION=/crate.so\nHYPERCAST_PHP_EXTENSION={staged.as_posix()}\n')
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][calls[1].index('--target-dir') + 1],
                             str(Path(tmp, 'temp', 'companion-hypercast').resolve()))

class ProducerContracts(unittest.TestCase):
    def test_timing_model_waits_for_both_android_architectures(self):
        path = Path(__file__).with_name('ci_timing.py')
        self.assertTrue(path.exists())
        spec = importlib.util.spec_from_file_location('ci_timing', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        def entry(name, start, end):
            return {'name': name, 'startedAt': f'2026-10-21T00:{start}:00Z',
                    'completedAt': f'2026-10-21T00:{end}:00Z', 'conclusion': 'success'}
        run = {'conclusion': 'success', 'startedAt': '2026-10-21T00:00:00Z', 'jobs': [
            entry('build-static / build-static-libs', '00', '02'),
            entry('build-android / build-native-android (android-arm64, aarch64)', '00', '01'),
            entry('build-android / build-native-android (android-x64, x86_64)', '03', '04'),
            entry('test-android', '10', '16'),
            entry('test-apple-mobile', '10', '30')]}
        result = {row['job']: row for row in module.summarize(run)}
        self.assertEqual(result['test-android']['artifact_ready_seconds'], 240)
        self.assertEqual(result['test-android']['observed_wait_seconds'], 360)
        self.assertEqual(result['test-android']['modeled_finish_seconds'], 600)
        self.assertEqual(result['test-apple-mobile']['artifact_ready_seconds'], 120)
        self.assertEqual(result['test-apple-mobile']['modeled_finish_seconds'], 1320)

    def test_wasi_suite_runs_under_a_pinned_checksummed_wasmtime_with_the_repository_mounted(self):
        _, workflow = load_workflow('hyper-core-checks.yml')
        self.assertIs(workflow['on']['workflow_call']['inputs']['wasi_tests']['default'], True)
        steps = {step.get('name'): step for step in workflow['jobs']['checks']['steps']}
        install = next(step for name, step in steps.items() if name and name.startswith('Install wasmtime '))
        for step in (install, steps['cargo test for wasm32-wasip1 under wasmtime']):
            self.assertEqual(step['if'], "inputs.wasi_tests && matrix.arch == 'x64'")
        version = install['env']['WASMTIME_VERSION']
        self.assertRegex(version, r'^\d+\.\d+\.\d+$')
        self.assertEqual(install['name'], f'Install wasmtime {version}')
        self.assertRegex(install['env']['WASMTIME_SHA256'], r'^[0-9a-f]{64}$')
        self.assertIn('sha256sum -c -', install['run'])
        self.assertIn('releases/download/v$WASMTIME_VERSION/', install['run'])
        run = steps['cargo test for wasm32-wasip1 under wasmtime']['run']
        self.assertIn('--dir $GITHUB_WORKSPACE --dir $target', run)
        self.assertIn('cargo test --target wasm32-wasip1', run)

    def test_every_composite_job_checks_out_the_executing_forge_revision(self):
        calling = 0
        for path in sorted(WORKFLOWS.glob('hyper-*.yml')):
            name = path.name
            self.assertNotRegex(workflow_steps.text(path), r'uses: SkunkWerkx/\.github/\.github/actions/')
            # The workflow's own text: the jobs are split by their keys, which an action's
            # text (workflow_steps.text appends it) would add to.
            jobs = re.split(r'\n  [\w-]+:\n', path.read_text().split('\njobs:\n', 1)[1])
            for body in jobs:
                if 'uses: ./.hyperforge/.github/actions/' not in body:
                    continue
                calling += 1
                with self.subTest(workflow=name):
                    self.assertIn('ref: ${{ job.workflow_sha }}', body)
                    self.assertIn('path: .hyperforge', body)
                    self.assertLess(body.index('ref: ${{ job.workflow_sha }}'),
                                    body.index('uses: ./.hyperforge/.github/actions/'))
        self.assertGreater(calling, 30)

    def test_every_third_party_action_is_pinned_to_a_commit(self):
        # A tag can be moved after the fact; a commit cannot. The trailing comment is the
        # version Dependabot reads and rewrites when it bumps the pin.
        uses = re.compile(r'^\s*(?:- )?uses:\s*(\S+)(.*)$', re.M)
        for path in sorted(WORKFLOWS.parent.glob('**/*.yml')):
            for ref, comment in uses.findall(workflow_steps.text(path)):
                if ref.startswith('./'):
                    continue
                with self.subTest(path=path.name, ref=ref):
                    self.assertRegex(ref, r'^[\w.-]+/[\w./-]+@[0-9a-f]{40}$')
                    self.assertRegex(comment, r'^ # \S+$')

    def test_missing_or_mutable_forge_revision_fails_before_checkout(self):
        # Every job that validates the revision does so before it checks the Forge out, and the
        # guard is one script: a full commit SHA or nothing.
        marker = '- name: Validate Forge workflow revision\n'
        scripts, validating = set(), 0
        for path in sorted(WORKFLOWS.glob('hyper-*.yml')):
            jobs = re.split(r'\n  [\w-]+:\n', path.read_text().split('\njobs:\n', 1)[1])
            for body in jobs:
                if marker not in body:
                    continue
                validating += 1
                with self.subTest(workflow=path.name):
                    self.assertEqual(body.count(marker), 1)
                    self.assertLess(body.index(marker), body.index('ref: ${{ job.workflow_sha }}'))
                    block = body.split(marker, 1)[1].split('        run: |\n', 1)[1]
                    lines = []
                    for line in block.splitlines():
                        if line and not line.startswith('          '):
                            break
                        lines.append(line[10:])
                    scripts.add('\n'.join(lines).strip())
        self.assertGreater(validating, 30)
        self.assertEqual(len(scripts), 1, scripts)
        for name in ('hyper-core.yml', 'hyper-core-checks.yml', 'hyper-test-csharp.yml', 'hyper-test-java.yml',
                     'hyper-test-typescript.yml', 'hyper-test-ruby.yml', 'hyper-test-python.yml',
                     'hyper-test-r.yml', 'hyper-test-swift.yml', 'hyper-test-go.yml'):
            self.assertIn(marker, workflow_steps.text(WORKFLOWS / name), name)
        script = scripts.pop()
        for sha, wanted in (('a' * 40, 0), ('', 1), ('master', 1), ('a' * 39, 1)):
            result = subprocess.run(['bash', '-c', script],
                                    env={**os.environ, 'FORGE_WORKFLOW_SHA': sha},
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, wanted, (sha, result.stderr))

    def test_packers_and_publishers_require_the_forge_revision_before_checking_it_out(self):
        # The reusable packers and publishers check the Forge out by job.workflow_sha; an
        # empty or moved value there would run whatever master holds, so each refuses first.
        guard = '      - name: Require the exact executing Forge revision\n'
        checkout = '      - name: Check out the exact executing Forge revision\n'
        for name in ('hyper-pack-crate.yml', 'hyper-pack-maven.yml', 'hyper-pack-nuget.yml',
                     'hyper-publish-crate.yml', 'hyper-publish-maven.yml'):
            text = workflow_steps.text(WORKFLOWS / name)
            with self.subTest(workflow=name):
                self.assertEqual(text.count(checkout), 1)
                self.assertEqual(text.count(guard), 1)
                self.assertLess(text.index(guard), text.index(checkout))
                block = text.split(guard, 1)[1].split('\n\n', 1)[0]
                self.assertIn('FORGE_SHA: ${{ job.workflow_sha }}', block)
                self.assertIn('FORGE_REPOSITORY: ${{ job.workflow_repository }}', block)
                self.assertIn('[[ "$FORGE_SHA" =~ ^[0-9a-f]{40}$ ]]', block)
                self.assertIn('[ "$FORGE_REPOSITORY" = SkunkWerkx/.github ]', block)

    def test_extracted_producers_keep_packaging_artifact_contracts(self):
        static = WORKFLOWS / 'hyper-build-static.yml'
        android = WORKFLOWS / 'hyper-build-android.yml'
        self.assertTrue(static.exists())
        self.assertTrue(android.exists())
        self.assertIn('upload: "true"', workflow_steps.text(static))
        text = workflow_steps.text(android)
        for value in ('android-arm64', 'android-x64', 'max-page-size=16384',
                      'name: native-${{ matrix.rid }}', 'actions/attest-build-provenance@'):
            self.assertIn(value, text)


class PrepareReleaseContracts(unittest.TestCase):
    def setUp(self):
        self.text = workflow_steps.text(WORKFLOWS / 'hyper-prepare-release.yml')

    def test_node_is_set_up_only_when_a_typescript_package_exists(self):
        self.assertRegex(self.text, r"(?s)- uses: actions/setup-node@[0-9a-f]{40} # v[\d.]+\n"
                         r"\s+if: hashFiles\('typescript/package.json'\) != ''\n"
                         r"\s+with:\n\s+node-version: '26'")
        self.assertLess(self.text.index('actions/setup-node@'),
                        self.text.index('Bump every committed manifest'))

    def test_npm_lock_is_regenerated_only_when_package_json_exists(self):
        self.assertIn('if [ -f typescript/bun.lock ]; then\n            (cd typescript && bun install --lockfile-only --ignore-scripts)\n'
                      '          elif [ -f typescript/package.json ]; then\n'
                      '            (cd typescript && npm install --package-lock-only --ignore-scripts)', self.text)

    def test_r_wrapper_lock_is_neither_staged_nor_regenerated_nor_committed(self):
        # r/tools/vendor.sh --stage derives r/src/rust/Cargo.lock from rust/Cargo.lock
        # wherever the R package is built; it is gitignored, so prepare-release has nothing
        # to regenerate there and nothing to commit. The header names why; no step touches it.
        import yaml_lite
        steps = workflow_steps.workflow(WORKFLOWS / 'hyper-prepare-release.yml')['jobs']['prepare-release']['steps']
        runs = '\n'.join(s.get('run', '') for s in steps)
        self.assertNotIn('vendor.sh', runs)
        self.assertNotIn('r/src/rust', runs)
        self.assertIn('never committed', self.text.split('\non:', 1)[0])

    def test_companion_loop_names_the_four_crate_dirs(self):
        # java/jni path-depends on the core and carries its own lockfile; HyperUuid's 1.1.0
        # preparation left it at 1.0.0 and lint-java's `cargo clippy --locked` refused it.
        self.assertIn('for companion in rust/fuzz rust/browser-test typescript java/jni; do',
                      self.text)

    def test_commit_step_adds_the_new_locks_under_the_existence_guard(self):
        self.assertIn('for lock in rust/fuzz/Cargo.lock rust/browser-test/Cargo.lock '
                      'typescript/bun.lock typescript/package-lock.json typescript/Cargo.lock java/jni/Cargo.lock; do\n'
                      '            if [ -f "$lock" ]; then git add "$lock"; fi', self.text)

    def test_napi_wrappers_are_rebuilt_after_the_bump_and_committed(self):
        # napi bakes package.json's version into binding.js's version-mismatch check, so a
        # bump without a rebuild fails every Node leg's wrapper guard on the release-mode run.
        import yaml_lite
        steps = workflow_steps.workflow(WORKFLOWS / 'hyper-prepare-release.yml')['jobs']['prepare-release']['steps']
        names = [s.get('name', '') for s in steps]
        bump = names.index('Bump every committed manifest to the version')
        commit = names.index('Commit and push if anything actually changed')
        build = [i for i, s in enumerate(steps)
                 if 'bun install --frozen-lockfile --ignore-scripts' in s.get('run', '') and 'bun run --bun build' in s.get('run', '')]
        self.assertEqual(len(build), 1)
        step = steps[build[0]]
        self.assertEqual(step['if'], "hashFiles('typescript/package.json') != ''")
        self.assertLess(bump, build[0])
        self.assertLess(build[0], commit)
        add = 'if [ -f typescript/package.json ]; then git add typescript/binding.js typescript/binding.d.ts; fi'
        self.assertIn(add, steps[commit]['run'])
        self.assertLess(steps[commit]['run'].index(add),
                        steps[commit]['run'].index('git diff --cached --quiet'))
        self.assertNotIn('.node', steps[commit]['run'])


class GoTranslatedCoreContracts(unittest.TestCase):
    """The Go binding carries the core as committed Go source translated by wasm2go: no cgo,
    no committed archive, one suite step per leg, and its wasm suites and core-freshness check
    in the jobs that own those toolchains."""
    @classmethod
    def setUpClass(cls):
        import yaml_lite
        cls.go_text = workflow_steps.text(WORKFLOWS / 'hyper-test-go.yml')
        cls.go = workflow_steps.workflow(WORKFLOWS / 'hyper-test-go.yml')
        cls.wasm_text = workflow_steps.text(WORKFLOWS / 'hyper-build-wasm.yml')
        cls.wasm = workflow_steps.workflow(WORKFLOWS / 'hyper-build-wasm.yml')
        cls.prepare_text = workflow_steps.text(WORKFLOWS / 'hyper-prepare-release.yml')
        cls.prepare = workflow_steps.workflow(WORKFLOWS / 'hyper-prepare-release.yml')

    @staticmethod
    def describe(step):
        return ' '.join(str(step.get(k, '')) for k in ('name', 'uses', 'run', 'working-directory', 'with', 'env'))

    def test_go_runs_without_cgo_on_the_desktop_legs_and_alpine(self):
        steps = self.go['jobs']['test']['steps']
        # The suite is the one `go test` no linter tier gates.
        go = [i for i, s in enumerate(steps) if s.get('working-directory') == 'go' and 'go test' in s.get('run', '')
              and 'if' not in s]
        self.assertEqual(len(go), 1, 'one Go test step on the desktop legs')
        step = steps[go[0]]
        self.assertEqual(step['name'], 'Test Go bindings, the translated core')
        self.assertEqual(step['env']['CGO_ENABLED'], '0')
        setup = [i for i, s in enumerate(steps) if 'actions/setup-go@' in s.get('uses', '')]
        self.assertEqual(len(setup), 1)
        self.assertLess(setup[0], go[0])
        self.assertNotIn('if', steps[setup[0]])
        self.assertEqual(steps[setup[0]]['with']['go-version-file'], '${{ inputs.go_version_file }}')
        self.assertEqual(self.go['on']['workflow_call']['inputs']['go_version_file']['default'], 'go/go.mod')
        self.assertNotIn('llvm-mingw', self.go_text)
        # On Alpine the suite runs once, on the floor image go.mod names, with CGO_ENABLED=0 and
        # no C toolchain: nothing links, so the run proves the OS source and the CPU-feature read
        # on musl.
        musl = self.go['jobs']['test-musl']['steps']
        go_musl = [i for i, s in enumerate(musl) if str(s.get('with', {}).get('binding')) == 'go']
        self.assertEqual(len(go_musl), 1)
        self.assertEqual(musl[go_musl[0]]['with']['image'], '${{ steps.images.outputs.go }}')
        self.assertEqual([i for i, s in enumerate(musl) if 'on Alpine' in s.get('name', '')], go_musl)
        images = next(i for i, s in enumerate(musl) if s.get('id') == 'images')
        self.assertLess(images, go_musl[0])
        self.assertEqual(musl[images]['env']['GO_MOD'], '${{ inputs.go_version_file }}')
        self.assertIn('minor=$(sed -n \'s/^go \\([0-9]*\\.[0-9]*\\).*/\\1/p\' "$GO_MOD")', musl[images]['run'])
        self.assertIn('echo "go=golang:$minor-alpine" >> "$GITHUB_OUTPUT"', musl[images]['run'])
        self.assertNotIn('build-base', self.go_text)
        self.assertNotIn('go/staticlib', self.go_text)
        self.assertNotIn('CGO_ENABLED: "1"', self.go_text)

    def test_go_wasm_suite_runs_three_runtimes_and_the_browser_page(self):
        inputs = self.wasm['on']['workflow_call']['inputs']
        self.assertIs(inputs['go_wasm_suite']['type'] == 'boolean' and inputs['go_wasm_suite']['default'], False)
        self.assertEqual(inputs['go_tinygo_smoke']['default'], '')
        self.assertNotIn('test-go-tinygo', self.wasm['jobs'])
        job = self.wasm['jobs']['test-go-wasm']
        self.assertEqual(job['if'], "inputs.go_wasm_suite || inputs.go_tinygo_smoke != ''")
        text = ' '.join(self.describe(s) for s in job['steps'])
        for needle in ('tinygo test -target=wasip1 -c', 'wasmtime run --dir', '_CORPUS=', '_CRATE_VERSION=',
                       '"$GITHUB_WORKSPACE::/repo"', 'GOOS=js GOARCH=wasm go test', 'GOOS=wasip1 GOARCH=wasm go test',
                       'internal/exhaustiontest', 'sha256sum -c -', 'go_js_wasm_exec', 'env -i PATH='):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)
        self.assertNotIn('static-libs', text)
        self.assertNotIn('go/staticlib', self.wasm_text)
        names = [s.get('name', '') for s in job['steps']]
        control = next(s for s in job['steps'] if 'without --dir' in s.get('name', ''))
        self.assertIn('not found', control['run'])
        suite = [s for s in job['steps'] if 'if: ' not in s and s.get('run') and 'GOOS=' in s['run']]
        self.assertTrue(all('if' not in s or 'go_wasm_suite' in s['if'] for s in suite))
        browser = next(s for s in job['steps'] if 'headless Chrome' in s.get('name', ''))
        self.assertEqual(browser['if'], "inputs.go_tinygo_smoke != ''")
        self.assertIn('tinygo build -target=wasm', browser['run'])
        self.assertEqual(names.index(browser['name']), len(names) - 1)
        setup_go = next(s for s in job['steps'] if 'actions/setup-go@' in s.get('uses', ''))
        self.assertEqual(setup_go['with']['go-version-file'], 'go/go.mod')
        wasmtime = next(s for s in job['steps'] if s.get('name', '').startswith('Install wasmtime '))
        self.assertRegex(wasmtime['env']['WASMTIME_SHA256'], r'^[0-9a-f]{64}$')

    def test_node_wasi_job_builds_tests_packs_and_attests_first(self):
        inputs = self.wasm['on']['workflow_call']['inputs']
        self.assertEqual(inputs['node_wasi']['type'], 'boolean')
        self.assertIs(inputs['node_wasi']['default'], False)
        self.assertEqual(inputs['node_version']['default'], '26')
        self.assertEqual(list(self.wasm['jobs'])[0], 'build-node-wasi', 'the newest code fails first')
        job = self.wasm['jobs']['build-node-wasi']
        self.assertEqual(job['if'], 'inputs.node_wasi')
        self.assertEqual(job['env'], {'CRATE': '${{ inputs.crate }}'}, 'no crate name is spelled out in the Forge')
        self.assertNotIn('hyperuuid', str(job))
        steps = job['steps']
        names = [s.get('name') or s.get('uses') for s in steps]
        self.assertLess(names.index('Validate Forge workflow revision'), names.index('Check out the executing Forge revision'))
        toolchain = next(s for s in steps if str(s.get('uses', '')).startswith('dtolnay/rust-toolchain@'))
        self.assertEqual(toolchain['with'], {'targets': 'wasm32-wasip1'})
        node = next(s for s in steps if str(s.get('uses', '')).startswith('actions/setup-node@'))
        self.assertEqual(node['with']['node-version'], '${{ inputs.node_version }}')
        text = '\n'.join(self.describe(s) for s in steps)
        for needle in ('bun run build:wasi',
                       'git diff --exit-code -- typescript/index.js typescript/index.d.ts typescript/binding.js typescript/binding.d.ts',
                       'ls -l "typescript/$CRATE.wasm32-wasip1.wasm"', 'NAPI_RS_FORCE_WASI=error bun run test', 'bun run typecheck',
                       'cp "typescript/$CRATE.wasm32-wasip1.wasm" typescript/"$CRATE".wasip1* node-wasm32-wasip1/',
                       'npm_package.py" pack-wasi --package typescript --artifact node-wasm32-wasip1 --out npm-wasi',
                       'typescript/browser-smoke', 'npm install --no-save', 'python3 -m http.server 8092 --bind 127.0.0.1',
                       'timeout 120 google-chrome --headless=new --no-sandbox --disable-gpu --virtual-time-budget=60000',
                       '--dump-dom', 'node typescript/browser-smoke/check-dom.mjs', 'dom.html'):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)
        browser = next(s for s in steps if 'check-dom.mjs' in s.get('run', ''))
        self.assertIn('set -euo pipefail', browser['run'])
        self.assertNotIn('|| true', browser['run'])
        self.assertNotIn('playwright', text.lower())
        self.assertNotIn('wasi-sdk', text.lower())
        self.assertNotIn('.debug.wasm', text)
        attest = next(s for s in steps if str(s.get('uses', '')).startswith('actions/attest-build-provenance@'))
        archive = next(s for s in self.wasm['jobs']['build-wasm']['steps'] if s.get('name') == 'Attest the static library')
        self.assertEqual(attest['if'], archive['if'])
        self.assertEqual(attest['with']['subject-path'], 'node-wasm32-wasip1/*')
        upload = next(s for s in steps if str(s.get('uses', '')).startswith('actions/upload-artifact@'))
        self.assertEqual(upload['with']['name'], 'node-wasm32-wasip1')
        self.assertEqual(upload['with']['path'], 'node-wasm32-wasip1/')
        self.assertEqual(upload['with']['if-no-files-found'], 'error')
        self.assertLess(names.index(attest.get('name') or attest['uses']), names.index(upload.get('name') or upload['uses']))

    def test_lint_go_sweeps_checks_the_core_and_races(self):
        steps = self.go['jobs']['test']['steps']
        text = ' '.join(self.describe(s) for s in steps)
        self.assertNotIn('check_go_archives', text)
        sweep = next(s for s in steps if s.get('name') == 'Cross-compile sweep')
        self.assertIn('go vet ./...', sweep['run'])
        for pair in ('js wasm', 'wasip1 wasm', 'linux amd64', 'windows arm64', 'darwin arm64', 'android arm64',
                     'linux 386', 'freebsd amd64'):
            with self.subTest(pair=pair):
                self.assertIn(pair, sweep['run'])
        for absent in ('ios arm64', 'android amd64'):
            with self.subTest(absent=absent):
                self.assertNotIn(absent, sweep['run'])
        self.assertIn('CGO_ENABLED=0', sweep['run'])
        self.assertIn('go vet -tags purego ./...', sweep['run'])
        core = next(s for s in steps if s.get('name') == 'The committed core is current')
        self.assertIn('rust-toolchain.toml', core['run'])
        self.assertIn('rustup toolchain install', core['run'])
        self.assertIn('--target wasm32-wasip1', core['run'])
        self.assertIn('_CHECK_CORE=1', core['run'])
        self.assertIn("-run '^(TestCoreIsCurrent|TestRegenerationCarriesTheCrateVersion)$'", core['run'])
        race = next(s for s in steps if s.get('name') == 'Race')
        self.assertIn('go test -race', race['run'])
        self.assertIn('internal/wasm2go', text)
        self.assertIn('revive', text)
        self.assertIn('gofmt', text)

    def test_prepare_release_regenerates_the_go_core(self):
        steps = self.prepare['jobs']['prepare-release']['steps']
        names = [s.get('name', '') for s in steps]
        napi = names.index('Regenerate the napi-rs wrappers at the version')
        regen = names.index('Regenerate the Go core at the version')
        commit = names.index('Commit and push if anything actually changed')
        self.assertLess(napi, regen)
        self.assertLess(regen, commit)
        step = steps[regen]
        self.assertEqual(step['if'], "hashFiles('go/internal/wasm2go/go.mod') != ''")
        self.assertIn('rustup toolchain install', step['run'])
        self.assertIn('go/internal/wasm2go/rust-toolchain.toml', step['run'])
        self.assertIn('(cd go && go generate)', step['run'])
        setup = steps[regen - 1]
        self.assertIn('actions/setup-go@', setup['uses'])
        self.assertEqual(setup['if'], step['if'])
        self.assertEqual(setup['with']['go-version-file'], 'go/go.mod')
        add = 'if [ -f go/internal/wasm2go/go.mod ]; then git add go/internal/core/core.go; fi'
        self.assertIn(add, steps[commit]['run'])
        self.assertLess(steps[commit]['run'].index(add), steps[commit]['run'].index('git diff --cached --quiet'))


class TypeScriptAndRContracts(unittest.TestCase):
    """hyper-test-typescript.yml (napi-rs) and hyper-test-r.yml: each binding's inputs, and its
    steps on the desktop legs, on osx-x64 and on Alpine, behind the job's own toggle."""
    PURPOSE = "github.event.inputs.purpose == 'release'"
    WRAPPERS = ('git diff --exit-code -- typescript/index.js typescript/index.d.ts '
                'typescript/binding.js typescript/binding.d.ts')

    @classmethod
    def setUpClass(cls):
        cls.text, cls.workflow = load_workflow('hyper-test-typescript.yml')
        cls.inputs = cls.workflow['on']['workflow_call']['inputs']
        cls.jobs = cls.workflow['jobs']
        cls.r_text, cls.r = load_workflow('hyper-test-r.yml')
        cls.suite = workflow_steps.text(WORKFLOWS.parent / 'actions' / 'musl-suite' / 'suite-musl.sh')

    def steps(self, job):
        return self.jobs[job]['steps']

    @staticmethod
    def describe(step):
        return ' '.join(str(step.get(k, '')) for k in ('name', 'uses', 'run', 'working-directory', 'with'))

    def test_inputs_exist_with_their_defaults(self):
        # Each binding's own workflow runs it unless the caller turns it off.
        r_inputs = self.r['on']['workflow_call']['inputs']
        wanted = ((self.inputs, {'node': True, 'node_version': '26', 'node_floor_versions': '22 24',
                                 'bun_version': 'latest'}),
                  (r_inputs, {'r': True, 'r_version': 'release', 'r_floor_version': 'oldrel'}))
        for inputs, defaults in wanted:
            for name, default in defaults.items():
                with self.subTest(input=name):
                    self.assertIn(name, inputs)
                    self.assertIs(inputs[name]['required'], False)
                    self.assertEqual(inputs[name]['default'], default)
                    self.assertIn('description', inputs[name])
            self.assertNotIn('eight languages', inputs['mode']['description'])
        self.assertEqual(self.inputs['node']['type'], 'boolean')
        self.assertEqual(r_inputs['r']['type'], 'boolean')

    def test_every_node_job_carries_the_binding_guard(self):
        self.assertEqual(self.jobs['test']['if'], 'inputs.node')
        for job in ('test-musl', 'test-osx-x64'):
            self.assertEqual(self.jobs[job]['if'], "inputs.node && inputs.mode != 'pr'", job)
        self.assertEqual(set(self.jobs), {'test', 'test-musl', 'test-osx-x64'})
        steps = self.steps('test')
        node = [s for s in steps if re.search(r'setup-node|setup-bun|typescript|node-\$\{\{', self.describe(s))]
        self.assertGreaterEqual(len(node), 5)
        # Node and Bun come before the build, which installs with Bun; the suites, the upload
        # and the attestation follow it.
        build = next(i for i, s in enumerate(steps) if s.get('id') == 'node_addon')
        for step in node:
            with self.subTest(step=step.get('name') or step.get('uses')):
                if re.search('setup-(node|bun)', step.get('uses', '')):
                    self.assertLess(steps.index(step), build)
                elif re.search(r'bun run test|upload-artifact|attest-build-provenance', self.describe(step)):
                    self.assertGreater(steps.index(step), build)
        # Bun the package manager runs on every leg; Bun's runtime skips Windows ARM64.
        setup = [s for s in node if 'setup-bun' in self.describe(s)]
        self.assertEqual(len(setup), 1)
        self.assertNotIn('if', setup[0])
        suite = [s for s in node if 'test:bun' in self.describe(s)]
        self.assertEqual(len(suite), 1)
        self.assertIn("matrix.rid != 'win-arm64'", suite[0]['if'])
        upload = next(s for s in node if s.get('uses', '').startswith('actions/upload-artifact@'))
        self.assertEqual(upload['with']['name'], 'node-${{ matrix.rid }}')
        self.assertEqual(upload['with']['path'], 'typescript/*.node')
        self.assertEqual(upload['if'], "inputs.mode != 'pr'")
        attest = next(s for s in node if s.get('uses', '').startswith('actions/attest-build-provenance@'))
        self.assertIn(self.PURPOSE, attest['if'])
        self.assertIn('inputs.attest_native', attest['if'])

    def test_every_r_step_runs_behind_the_binding_guard_and_never_on_win_arm64(self):
        import companion_map
        job = self.r['jobs']['test']
        self.assertEqual(job['if'], 'inputs.r')
        self.assertEqual(list(self.r['jobs']), ['test'])
        for mode in ('pr', 'release'):
            self.assertNotIn('win-arm64', [row['rid'] for row in companion_map.matrix_rows(job, mode)])
        r = [s for s in job['steps'] if re.search(r'r-lib/actions|vendor\.sh|\bR\b', self.describe(s))]
        self.assertGreaterEqual(len(r), 4)
        check = [s for s in r if s.get('uses', '').startswith('r-lib/actions/check-r-package@')]
        self.assertEqual(len(check), 2)
        for step in check:
            self.assertEqual(step['with']['working-directory'], 'r')
            self.assertEqual(step['with']['args'], 'c("--no-manual", "--as-cran")')
            self.assertEqual(step['with']['error-on'], '"note"')
        floor = [s for s in r if 'r_floor_version' in str(s.get('if', ''))]
        self.assertGreaterEqual(len(floor), 2)
        for step in floor:
            self.assertIn("matrix.rid == 'linux-x64'", step['if'])
            self.assertIn('inputs.r_floor_version != inputs.r_version', step['if'])
        self.assertIn('bash r/tools/vendor.sh\n', self.r_text)
        self.assertIn('R on Windows ARM64 is experimental', self.r_text)

    def test_the_wrapper_guard_follows_every_napi_build(self):
        builds = 0
        for job in self.jobs.values():
            for step in job.get('steps', []):
                run = step.get('run', '')
                for match in re.finditer(r'bun run --bun build|napi build', run):
                    builds += 1
                    self.assertIn(self.WRAPPERS, run[match.end():], run)
        self.assertEqual(builds, 2)
        # Without --bun the CLI's `node` shebang takes the leg's Node.
        self.assertNotRegex(self.text, r'bun run build\b|bunx napi')
        for napi in re.findall(r'napi build[^\n]*', self.text):
            self.assertIn('--js binding.js --dts binding.d.ts', napi)

    def test_osx_x64_cross_builds_the_addon_and_tests_it_under_rosetta(self):
        steps = self.steps('test-osx-x64')
        text = '\n'.join(self.describe(s) for s in steps)
        self.assertIn('bunx --bun napi build --release --platform --target x86_64-apple-darwin '
                      '--js binding.js --dts binding.d.ts', text)
        self.assertIn('lipo -archs', text.split('napi build', 1)[1])
        x64 = [s for s in steps if s.get('uses', '').startswith('actions/setup-node@')
               and s.get('with', {}).get('architecture') == 'x64']
        self.assertEqual(len(x64), 1)
        names = [s.get('with', {}).get('name') for s in steps]
        self.assertIn('node-osx-x64', names)
        self.assertIn('inputs.node', self.jobs['test-osx-x64']['if'])

    def test_musl_job_runs_the_node_suite_and_its_floors(self):
        steps = self.steps('test-musl')
        suite = [s for s in steps if s.get('with', {}).get('binding') == 'node']
        self.assertEqual(len(suite), 1)
        self.assertEqual(suite[0]['with']['image'], 'node:${{ inputs.node_version }}-alpine')
        self.assertIn('inputs.node', self.jobs['test-musl']['if'])
        upload = next(s for s in steps if s.get('with', {}).get('name') == 'node-${{ matrix.rid }}')
        self.assertEqual(upload['with']['path'], 'out-musl/*.node')
        floors = next(s for s in steps if 'NODE_FLOOR_VERSIONS' in s.get('env', {}))
        self.assertEqual(floors['if'], "inputs.node_floor_versions != ''")
        self.assertIn('suite-musl.sh', floors['run'])
        self.assertLess(steps.index(suite[0]), steps.index(upload))
        self.assertLess(steps.index(upload), steps.index(floors))

    def test_suite_musl_has_a_node_arm_that_guards_the_wrappers(self):
        self.assertRegex(self.suite, r'(?m)^# <binding> is one of: .*\bnode\b')
        arm = self.suite.split('\n  node)\n', 1)[1].split('\n    ;;\n', 1)[0]
        self.assertIn('node:${NODE_VERSION:-26}-alpine', arm)
        self.assertIn('-C target-feature=-crt-static -L native=/unwind', arm)
        # The install, then the pinned companion's proof (a no-op without one), then the build and suite.
        self.assertIn('else npm ci; fi; } || exit 1\n      companion_npm /src /work /forge /work/typescript origin --installed\n'
                      '      bun run --bun build && bun run test || exit 1', arm)
        self.assertIn('bun install --frozen-lockfile', arm)
        after = arm.split('bun run --bun build', 1)[1]
        self.assertIn('for wrapper in index.js index.d.ts binding.js binding.d.ts; do\n'
                      '        cmp "$wrapper" "/src/typescript/$wrapper" || '
                      '{ echo "::error::napi build rewrote typescript/$wrapper"; exit 1; }\n'
                      '      done', after)
        self.assertIn('readelf -d', arm)
        self.assertNeededGateIsExact(arm)
        self.assertIn('oven/bun:alpine', arm)
        self.assertIn('bun run test:bun', arm)

    def assertNeededGateIsExact(self, script):
        # The count as well as the name: "libc.musl-"*".so.1 " alone also matches
        # "libc.musl-aarch64.so.1 libgcc_s.so.1 ".
        self.assertIn('set -- $needed\n', script)
        self.assertRegex(script, r'case "\$#:\$\{1:-\}" in\n\s+"1:libc\.musl-"\*"\.so\.1"\) ;;\n'
                                 r'\s+\*\) echo "::error::')
        self.assertNotIn('"libc.musl-"*".so.1 ")', script)

    def test_build_musl_needed_gate_counts_as_well_as_names(self):
        self.assertNeededGateIsExact(
            workflow_steps.text(WORKFLOWS.parent / 'actions' / 'musl-native' / 'build-musl.sh'))

    def test_linux_gnu_addon_glibc_floor_is_printed_and_never_fails(self):
        steps = self.steps('test')
        step = next(s for s in steps
                    if 'GLIBC_' in str(s.get('run', '')) and '.node' in str(s.get('run', '')))
        self.assertIn("runner.os == 'Linux'", step['if'])
        self.assertGreater(steps.index(step), next(i for i, s in enumerate(steps) if s.get('id') == 'node_addon'))
        self.assertIn('::group::', step['run'])
        self.assertNotIn('exit 1', step['run'])
        self.assertIs(step.get('continue-on-error'), True)


class BindingLintContracts(unittest.TestCase):
    NODE_LINT = ('Install the dev dependencies', 'bun run lint', 'cargo fmt --check', 'cargo clippy')
    R_LINT = ('Install the package for lintr', 'lintr', 'cargo fmt --check', 'clang-format --dry-run')

    @staticmethod
    def named(workflow, job, names):
        return [step_named(workflow, name, job) for name in names]

    def test_every_run_step_names_its_shell(self):
        # Each names its shell, or takes the one its job's `defaults.run.shell` names: the
        # runner's default differs by OS.
        typescript = load_workflow('hyper-test-typescript.yml')[1]['jobs']
        r = load_workflow('hyper-test-r.yml')[1]['jobs']
        steps = ([(typescript['test'], s) for s in self.named('hyper-test-typescript.yml', 'test', self.NODE_LINT)]
                 + [(r['test'], s) for s in self.named('hyper-test-r.yml', 'test', self.R_LINT)]
                 + [(typescript['test-osx-x64'], s) for s in typescript['test-osx-x64']['steps']])
        runs = [(job, s) for job, s in steps if 'run' in s]
        self.assertGreaterEqual(len(runs), 8)
        for job, step in runs:
            with self.subTest(run=step['run'][:40]):
                self.assertTrue(shell_of(job, step))

    def test_node_and_r_lints_are_off_by_default_and_guarded(self):
        for name, names in (('hyper-test-typescript.yml', self.NODE_LINT), ('hyper-test-r.yml', self.R_LINT)):
            with self.subTest(workflow=name):
                lint = load_workflow(name)[1]['on']['workflow_call']['inputs']['lint']
                self.assertIs(lint['default'], False)
                self.assertEqual(lint['type'], 'boolean')
                for step in self.named(name, 'test', names):
                    self.assertTrue(step['if'].startswith("inputs.lint && matrix.rid == 'linux-x64'"), step['name'])
        node = ' '.join(str(s) for s in self.named('hyper-test-typescript.yml', 'test', self.NODE_LINT))
        for value in ('bun install --frozen-lockfile', 'bun run lint', 'cargo fmt --check',
                      'cargo clippy --release -- -D warnings'):
            self.assertIn(value, node)
        r_steps = load_workflow('hyper-test-r.yml')[1]['jobs']['test']['steps']
        r = ' '.join(str(s) for s in r_steps)
        for value in ('r-lib/actions/setup-r@', 'lintr::lint_package("r")',
                      'lintr::lint_dir("r/bench")', 'lintr::lint_dir("r/tools")',
                      'cargo fmt --check --manifest-path r/src/rust/Cargo.toml',
                      'clang-format --dry-run -Werror r/src/*.c r/src/*.h'):
            self.assertIn(value, r)
        # lintr's object_usage linter needs the package installed, or every exported name
        # lints as unknown: the install step precedes the lint step and the lint step reads
        # the scratch library.
        runs = [s.get('run', '') for s in r_steps]
        install = next(i for i, run in enumerate(runs) if 'R CMD INSTALL --library=' in run)
        lint = next(i for i, run in enumerate(runs) if 'lintr::lint_package' in run)
        self.assertLess(install, lint)
        self.assertEqual(r_steps[lint]['env']['R_LIBS'], '${{ runner.temp }}/rlib')

    def test_big_endian_leg_is_off_by_default_and_guards_itself(self):
        _, workflow = load_workflow('hyper-core-checks.yml')
        inputs = workflow['on']['workflow_call']['inputs']
        self.assertEqual(inputs['big_endian']['default'], '')
        self.assertEqual(inputs['big_endian']['type'], 'string')
        all_steps = workflow['jobs']['checks']['steps']
        steps = [s for s in all_steps if 'inputs.big_endian' in str(s.get('if', ''))]
        self.assertEqual([s['name'] for s in steps],
                         ['Only a gnu Linux target', 'Install qemu-user and the cross toolchain',
                          'cargo test on the big-endian target',
                          'Negative control, a corrupted corpus vector must fail conformance'])
        for step in steps:
            self.assertEqual(step['if'], "inputs.big_endian != '' && matrix.arch == 'x64'", step['name'])
        blob = ' '.join(str(s) for s in steps)
        for value in ('--locked', 'grep -qx', 'FAILED', 'qemu-user', 'libc6-dev-', '-cross', '-L /usr/',
                      'cargo test --locked --release --target'):
            self.assertIn(value, blob)
        for step in (s for s in steps if 'run' in s):
            with self.subTest(run=step['run'][:40]):
                self.assertEqual(shell_of(workflow['jobs']['checks'], step), 'bash')
        guard = next(s['run'] for s in steps if 'arch=' in s.get('run', ''))
        for target, code in (('s390x-unknown-linux-gnu', 0),
                             ('s390x-unknown-linux-musl', 1),
                             ('x86_64-pc-windows-msvc', 1)):
            with self.subTest(target=target):
                done = subprocess.run(
                    ['bash', '-c', guard], capture_output=True, text=True,
                    env={'PATH': os.environ['PATH'], 'TARGET': target,
                         'GITHUB_ENV': os.devnull})
                self.assertEqual(done.returncode, code, done.stdout + done.stderr)


class SdistContracts(unittest.TestCase):
    """The optional Python sdist: built and proven at its floor, then the interpreters with
    no wheel are tried against it without blocking the run."""

    @classmethod
    def setUpClass(cls):
        import yaml_lite
        cls.text = workflow_steps.text(WORKFLOWS / 'hyper-build-wheels.yml')
        cls.jobs = workflow_steps.workflow(WORKFLOWS / 'hyper-build-wheels.yml')['jobs']

    @staticmethod
    def blob(job):
        return '\n'.join(
            str(s.get('run', '')) + ' ' + ' '.join(f'{k}: {v}' for k, v in (s.get('with') or {}).items())
            for s in job['steps'])

    def test_sdist_jobs_shape(self):
        jobs = self.jobs
        pin = jobs['build-wheels']['steps'][0]['uses']
        self.assertTrue(pin.startswith('actions/checkout@'))
        for name in ('build-sdist', 'sdist-fallthrough'):
            with self.subTest(job=name):
                first = jobs[name]['steps'][0]
                self.assertEqual(first['uses'], pin)
                self.assertNotIn('with', first)
        config = jobs['sdist-config']
        self.assertIn('sdist', config['outputs'])
        runs = [str(s.get('run', '')) for s in config['steps']]
        validate = next(i for i, s in enumerate(config['steps']) if s.get('name') == 'Validate Forge workflow revision')
        forge = next(i for i, s in enumerate(config['steps']) if s.get('with', {}).get('path') == '.hyperforge')
        self.assertLess(validate, forge)
        self.assertEqual(config['steps'][forge]['with']['ref'], '${{ job.workflow_sha }}')
        self.assertTrue(any('hyper_config.py shell' in r and 'sdist=$SDIST' in r for r in runs))

        build = jobs['build-sdist']
        self.assertEqual(build['needs'], 'sdist-config')
        self.assertEqual(build['if'], "needs.sdist-config.outputs.sdist == 'true'")
        self.assertNotIn('inputs.mode', build['if'])
        for value in ('command: sdist', 'twine check --strict', 'manylinux2014_x86_64',
                      'cp311-cp311', 'python:3.11-alpine', 'requires rustc', '/v/bin/python -I -c'):
            self.assertIn(value, self.blob(build), value)
        self.assertIsNone(re.search(r'(?<![/\w])python -I', self.blob(build)))
        attest = next(s for s in build['steps'] if 'attest-build-provenance' in str(s.get('uses', '')))
        wheels_attest = next(s for s in jobs['build-wheels']['steps']
                             if 'attest-build-provenance' in str(s.get('uses', '')))
        self.assertEqual(attest['if'], wheels_attest['if'])
        self.assertEqual(attest['with']['subject-path'], 'python/dist/*.tar.gz')
        upload = next(s for s in build['steps'] if 'upload-artifact' in str(s.get('uses', '')))
        self.assertEqual(upload['with']['name'], 'pypi-wheels-sdist')
        self.assertEqual(upload['with']['if-no-files-found'], 'error')
        self.assertNotIn('if', upload)

        fall = jobs['sdist-fallthrough']
        self.assertIs(fall['continue-on-error'], True)
        self.assertEqual(fall['needs'], 'build-sdist')
        self.assertEqual(fall['strategy']['matrix']['python'], ['3.14t', 'pypy3.11'])
        for value in ('GITHUB_STEP_SUMMARY', 'cp -rL python/tests "$RUNNER_TEMP/suite/tests"',
                      'mkdir -p "$RUNNER_TEMP/suite"', '"$RUNNER_TEMP/v/bin/pip" install pytest mypy',
                      '"$RUNNER_TEMP/v/bin/python" -m pytest -rs', '_is_gil_enabled', '__file__'):
            self.assertIn(value, self.blob(fall), value)
        self.assertIsNone(re.search(r'(?<![/\w])python -I', self.blob(fall)))

        for name in ('sdist-config', 'build-sdist', 'sdist-fallthrough'):
            for step in jobs[name]['steps']:
                if 'run' in step:
                    with self.subTest(job=name, step=step.get('name')):
                        self.assertIn('shell', step)

        order = [m.start() for m in (re.search(rf'^  {j}:', self.text, re.M)
                                      for j in ('sdist-config', 'build-sdist', 'sdist-fallthrough', 'build-wheels'))]
        self.assertEqual(order, sorted(order))


class CsharpFrameworkContracts(unittest.TestCase):
    """csharp_aot_frameworks and csharp_extra_runtime: inert when empty, and the C# test step
    takes an absolute project path so a multi-targeted project loads."""

    @classmethod
    def setUpClass(cls):
        cls.text, cls.workflow = load_workflow('hyper-test-csharp.yml')
        cls.inputs = cls.workflow['on']['workflow_call']['inputs']
        cls.steps = cls.workflow['jobs']['test']['steps']
        cls.musl_dir = WORKFLOWS.parent / 'actions' / 'musl-suite'
        cls.suite = workflow_steps.text(cls.musl_dir / 'suite-musl.sh')
        cls.action = workflow_steps.text(cls.musl_dir / 'action.yml')

    def step(self, needle):
        found = [s for jb in self.workflow['jobs'].values() for s in jb.get('steps', [])
                 if needle in str(s.get('name', ''))]
        self.assertEqual(len(found), 1, needle)
        return found[0]

    def test_framework_inputs_default_empty(self):
        for name in ('csharp_aot_frameworks', 'csharp_extra_runtime'):
            with self.subTest(input=name):
                self.assertIn(name, self.inputs)
                self.assertIs(self.inputs[name]['required'], False)
                self.assertEqual(self.inputs[name]['default'], '')
                self.assertEqual(self.inputs[name]['type'], 'string')
                self.assertIn('description', self.inputs[name])
        self.assertIn('one `-f` publish and one run each', self.inputs['csharp_aot_frameworks']['description'])
        self.assertIn('the older target frameworks of a multi-targeted test project',
                      self.inputs['csharp_extra_runtime']['description'])

    def test_setup_dotnet_adds_the_extra_runtime_only_when_asked(self):
        steps = [s for s in self.steps if 'actions/setup-dotnet' in str(s.get('uses', ''))]
        self.assertEqual(len(steps), 1)
        with_ = steps[0]['with']
        self.assertEqual(with_['global-json-file'], 'global.json')
        self.assertEqual(
            with_['dotnet-version'],
            "${{ inputs.mode != 'pr' && inputs.csharp_extra_runtime != '' && format('{0}.x', inputs.csharp_extra_runtime) || '' }}")

    def test_aot_steps_loop_over_frameworks(self):
        publish = self.step('Native AOT publish (zero trim warnings required)')['run']
        self.assertIn('${{ inputs.csharp_aot_frameworks }}', publish)
        self.assertIn('-f "$tfm"', publish)
        self.assertIn('aot-out/$tfm', publish)
        self.assertIn('out=aot-out\n', publish)  # the empty list keeps today's single publish
        self.assertIn('-o "$out"', publish)
        self.assertIn('tee -a aot-publish.log', publish)
        self.assertIn('ls "$out" |', publish)
        run = self.step('Run the AOT-published binary')['run']
        self.assertIn('${{ inputs.csharp_aot_frameworks }}', run)
        self.assertIn('aot-out/$tfm/$name', run)
        self.assertIn('exe="aot-out/$name"', run)

    def test_csharp_test_step_uses_an_absolute_project_path(self):
        step = self.step('Test C# bindings')
        self.assertEqual(shell_of(self.workflow['jobs']['test'], step), 'bash')
        self.assertEqual(step['env']['CSHARP_TEST_PROJECT'], '${{ inputs.csharp_test_project }}')
        self.assertIn('--project "$GITHUB_WORKSPACE/$CSHARP_TEST_PROJECT"', step['run'])
        self.assertNotIn('inputs.', step['run'])
        # the musl suite does the same, from /work
        self.assertIn('dotnet test --project "/work/$TEST_PROJECT"', self.suite)

    def test_musl_suite_passes_both_inputs(self):
        step = self.step('C# on Alpine')
        self.assertEqual(step['with']['csharp_aot_frameworks'], '${{ inputs.csharp_aot_frameworks }}')
        self.assertEqual(step['with']['csharp_extra_runtime'], '${{ inputs.csharp_extra_runtime }}')
        for name in ('csharp_aot_frameworks', 'csharp_extra_runtime'):
            self.assertIn(f'  {name}:', self.action)
        self.assertIn('CSHARP_AOT_FRAMEWORKS: ${{ inputs.csharp_aot_frameworks }}', self.action)
        self.assertIn('CSHARP_EXTRA_RUNTIME: ${{ inputs.csharp_extra_runtime }}', self.action)
        self.assertIn('extra_mounts=()', self.suite)
        self.assertIn('for tfm in ${AOT_FRAMEWORKS:--}', self.suite)
        self.assertIn('/work/aot-out/$tfm', self.suite)
        self.assertIn('/extra-runtime', self.suite)
        self.assertIn('mcr.microsoft.com/dotnet/runtime:${CSHARP_EXTRA_RUNTIME}-alpine', self.suite)


class JniContracts(unittest.TestCase):
    """java_jni: off by default, ahead of the FFM steps in every job of hyper-test-java.yml, and
    the FFM Java steps step aside for it."""
    PURPOSE = "github.event.inputs.purpose == 'release'"

    @classmethod
    def setUpClass(cls):
        cls.text, cls.workflow = load_workflow('hyper-test-java.yml')
        cls.inputs = cls.workflow['on']['workflow_call']['inputs']
        cls.jobs = cls.workflow['jobs']
        cls.maven = [load_workflow(n)[1] for n in ('hyper-pack-maven.yml', 'hyper-publish-maven.yml')]

    def steps(self, job):
        return self.jobs[job]['steps']

    @staticmethod
    def index(steps, predicate):
        return next(i for i, s in enumerate(steps) if predicate(s))

    @staticmethod
    def ffm(step):
        return '!inputs.java_jni' in str(step.get('if', ''))

    def test_jni_inputs_default_off(self):
        for name, default, kind in (('java_jni', False, 'boolean'), ('jdk_floor_version', '', 'string'),
                                    ('lint', False, 'boolean')):
            with self.subTest(input=name):
                spec = self.inputs
                self.assertIn(name, spec)
                self.assertIs(spec[name]['required'], False)
                self.assertEqual(spec[name]['default'], default)
                self.assertEqual(spec[name]['type'], kind)
                self.assertTrue(spec[name]['description'])
        for workflow in self.maven:
            self.assertIs(workflow['on']['workflow_call']['inputs']['java_jni']['default'], False)

    def test_jni_steps_lead_the_ffm_steps_in_every_job(self):
        def jni(s):
            return 'inputs.java_jni' in str(s.get('if', '')).replace('!inputs.java_jni', '')
        for job in ('test', 'test-musl'):
            with self.subTest(job=job):
                steps = self.steps(job)
                last_jni = max(i for i, s in enumerate(steps) if jni(s))
                self.assertLess(last_jni, self.index(steps, self.ffm))
        self.assertEqual(self.jobs['test-osx-x64']['if'], "inputs.java && inputs.java_jni && inputs.mode != 'pr'")
        self.assertFalse([s for s in self.steps('test-osx-x64') if self.ffm(s)])
        steps = self.steps('test-musl')
        self.assertEqual(self.jobs['test-musl']['if'], "inputs.java && inputs.mode != 'pr'")
        suite = self.index(steps, lambda s: s.get('with', {}).get('binding') == 'java-jni')
        native = self.index(steps, lambda s: s.get('uses', '').endswith('actions/musl-native'))
        self.assertGreater(suite, native)
        self.assertEqual(steps[suite]['with']['image'], 'eclipse-temurin:${{ inputs.jdk_version }}-jdk-alpine')
        self.assertEqual(steps[suite]['with']['jdk_floor_version'], '${{ inputs.jdk_floor_version }}')
        self.assertEqual(steps[suite]['if'], 'inputs.java_jni')
        self.assertEqual(steps[native]['if'], 'inputs.java_jni')
        self.assertEqual(steps[native]['with']['jni'], 'true')

    def test_ffm_java_steps_step_aside_for_jni(self):
        old = []
        for job in ('test', 'test-musl'):
            for s in self.steps(job):
                name = str(s.get('name', ''))
                if name.startswith(('Place native lib for Java', 'Test Java bindings', 'Java on Alpine')):
                    old.append(s)
        self.assertEqual(len(old), 3, old)
        for s in old:
            with self.subTest(step=s.get('name') or s.get('uses')):
                self.assertIn('!inputs.java_jni', s['if'])
                self.assertNotIn('steps.jdk_floor', str(s))
        # The floor JDK is the JNI suite's alone; the primary JDK serves both.
        for job in ('test', 'test-musl'):
            setups = [s for s in self.steps(job) if s.get('uses', '').startswith('actions/setup-java@')]
            self.assertEqual([s.get('if') for s in setups if s.get('id') != 'jdk_floor'], [None], job)
            for s in setups:
                if s.get('id') == 'jdk_floor':
                    self.assertEqual(s['if'], 'inputs.java_jni')

    def test_jni_attestations_follow_the_cores_condition(self):
        core = step_named('hyper-core.yml', 'Attest native build provenance', 'core')['if']
        self.assertEqual(core, f'inputs.attest_native && {self.PURPOSE}')
        found = 0
        for job in ('test', 'test-osx-x64'):
            for s in self.steps(job):
                if s.get('uses', '').startswith('actions/attest-build-provenance@') and 'jni' in str(s.get('with', '')):
                    found += 1
                    self.assertEqual(s['if'], f'inputs.java_jni && {core}', s)
        self.assertEqual(found, 2)
        action = workflow_steps.text(WORKFLOWS.parent / 'actions' / 'musl-native' / 'action.yml')
        import yaml_lite
        steps = workflow_steps.workflow(WORKFLOWS.parent / 'actions' / 'musl-native' / 'action.yml')['runs']['steps']
        attest = [s for s in steps if s.get('uses', '').startswith('actions/attest-build-provenance@') and 'jni' in str(s.get('with', ''))]
        self.assertEqual(len(attest), 1)
        self.assertIn("inputs.attest == 'true'", attest[0]['if'])
        self.assertIn("inputs.jni == 'true'", attest[0]['if'])
        shim = next(s for s in self.steps('test-musl') if s.get('uses', '').endswith('actions/musl-native'))
        self.assertEqual(shim['with']['attest'], "${{ inputs.attest_native && " + self.PURPOSE + " }}")

    def test_jni_build_steps_carry_the_gradle_floor_and_the_export_check(self):
        text = '\n'.join(str(s) for s in self.steps('test'))
        for value in ('cargo build --release --locked --lib', 'GLIBC_2.34', 'nm -D --defined-only', 'JNI_OnLoad',
                      'core_exports()', './gradlew $TASKS --console=plain',
                      '-Dorg.gradle.java.installations.auto-detect=false', 'jni-${{ matrix.rid }}'):
            self.assertIn(value, text)
        # A pull request runs the corpus on the primary JDK; the floor, the parity and the javadoc
        # are the board's and a release's.
        suite = step_named('hyper-test-java.yml', 'Test Java (JNI) on the primary JDK and the floor', 'test')
        self.assertEqual(suite['env']['TASKS'],
                         "${{ inputs.mode == 'pr' && 'test' || 'test testFloor checkSuiteParity javadoc' }}")
        self.assertEqual(suite['env']['JDK_FLOOR_PATH'], '${{ steps.jdk_floor.outputs.path }}')
        osx = '\n'.join(str(s) for s in self.steps('test-osx-x64'))
        for value in ('--target x86_64-apple-darwin', 'lipo -archs', 'os.arch = x86_64', 'jni-osx-x64',
                      './gradlew test testFloor checkSuiteParity javadoc'):
            self.assertIn(value, osx)

    def test_the_jni_crate_runs_the_std_tests_and_the_no_std_build(self):
        names = ('cargo fmt --check (java/jni)', 'cargo clippy (java/jni)', 'cargo test (java/jni)',
                 'The release build links libc and nothing else',
                 "JNI_OnLoad plus the core's exports, and nothing else",
                 'No panic path survives in a release build of every native')
        runs = [step_named('hyper-test-java.yml', name, 'test') for name in names]
        blob = '\n'.join(s['run'] for s in runs)
        for value in ('cargo fmt --check', 'cargo clippy --release --locked --all-targets -- -D warnings',
                      'cargo test --locked', 'cargo build --release --locked --lib', 'readelf -d', 'libc.so.6',
                      'CARGO_PROFILE_RELEASE_PANIC=unwind cargo build --release --locked --example no_panic --features no-panic',
                      'nm -D --defined-only', 'JNI_OnLoad', "hyper_config.load('../..').core_exports()"):
            self.assertIn(value, blob)
        for s in runs:
            with self.subTest(run=s['run'][:40]):
                self.assertEqual(shell_of(self.jobs['test'], s), 'bash')
                self.assertEqual(s['working-directory'], 'java/jni')
                self.assertIn("inputs.java_jni && matrix.rid == 'linux-x64'", s['if'])
        self.assertEqual(self.jobs['test']['if'], 'inputs.java')
        toolchain = next(s for s in self.steps('test') if s.get('uses', '').startswith('dtolnay/rust-toolchain@'))
        self.assertEqual(toolchain['with']['components'],
                         "${{ inputs.lint && matrix.rid == 'linux-x64' && 'rustfmt, clippy' || '' }}")


class WasmToolchainContracts(unittest.TestCase):
    """hyper-build-wasm.yml builds the archive with build-std on stable, guards it, and links it
    on .NET 10 and 11."""

    @classmethod
    def setUpClass(cls):
        import yaml_lite
        cls.workflow = workflow_steps.workflow(WORKFLOWS / 'hyper-build-wasm.yml')

    def steps(self, job):
        return {step.get('name'): step for step in self.workflow['jobs'][job]['steps']}

    def test_build_checks_out_the_executing_forge_for_the_guard(self):
        names = list(self.steps('build-wasm'))
        self.assertLess(names.index('Validate Forge workflow revision'), names.index('Check out the executing Forge revision'))
        self.assertNotIn('outputs', self.workflow['jobs']['build-wasm'])

    def test_build_runs_build_std_on_stable_for_one_step(self):
        steps = self.steps('build-wasm')
        install = next(step for step in self.workflow['jobs']['build-wasm']['steps']
                       if str(step.get('uses', '')).startswith('dtolnay/rust-toolchain@'))
        self.assertNotIn('toolchain', install['with'])
        self.assertEqual(install['with']['components'], 'rust-src')
        self.assertEqual(install['with']['targets'], 'wasm32-unknown-emscripten')
        build = steps['Build as a wasm32-unknown-emscripten static library']
        self.assertIn('cargo wasm-staticlib', build['run'])
        self.assertNotIn('cargo +', build['run'])
        self.assertEqual(build['env'], {'RUSTC_BOOTSTRAP': '1'})
        others = [step.get('name') for job in self.workflow['jobs'].values() for step in job['steps']
                  if 'RUSTC_BOOTSTRAP' in str(step) and step is not build]
        self.assertEqual(others, [])

    def test_guard_runs_on_every_toolchain(self):
        steps = self.steps('build-wasm')
        names = list(steps)
        guard = steps['The static library carries no exception handling and no feature .NET rejects']
        self.assertNotIn('if', guard)
        self.assertIn('python3 "$GITHUB_WORKSPACE/.hyperforge/.github/scripts/wasm_archive_guard.py"', guard['run'])
        self.assertIn('--llvm-bin "$EMSDK/upstream/bin"', guard['run'])
        self.assertLess(names.index('The static library carries no copy of Rust\'s standard library'),
                        names.index('The static library carries no exception handling and no feature .NET rejects'))
        self.assertLess(names.index('The static library carries no exception handling and no feature .NET rejects'),
                        names.index('Attest the static library'))

    def test_blazor_adds_dotnet_10_on_every_toolchain(self):
        steps = self.steps('test-blazor')
        sdks = steps['The .NET SDKs']
        self.assertEqual(sdks['with']['global-json-file'], 'global.json')
        self.assertEqual(sdks['with']['dotnet-version'], '10.0.x')
        self.assertNotIn('The .NET 10 runtime', steps)
        workload = steps['wasm-tools-net10 workload']
        self.assertNotIn('if', workload)
        self.assertEqual(workload['run'], 'dotnet workload install wasm-tools-net10')
        self.assertNotIn('if', steps['wasm-tools workload'])


class WasmArchiveGateTests(unittest.TestCase):
    """`archive` (default true) switches the browser-wasm archive build off: a consumer's PR
    board passes `core || ci || csharp`, so a TypeScript- or Go-only pull request runs the WASI
    and Go wasm jobs here without the build-std archive; the Blazor check needs the archive and
    skips with it."""

    def test_archive_input_gates_the_archive_job(self):
        import yaml_lite
        workflow = workflow_steps.workflow(WORKFLOWS / 'hyper-build-wasm.yml')
        archive = workflow['on']['workflow_call']['inputs']['archive']
        self.assertEqual(archive['type'], 'boolean')
        self.assertIs(archive['default'], True)
        self.assertEqual(workflow['jobs']['build-wasm']['if'], 'inputs.archive')
        blazor = workflow['jobs']['test-blazor']
        self.assertEqual(blazor['needs'], 'build-wasm')
        self.assertNotIn('always()', blazor['if'])
        for name, job in workflow['jobs'].items():
            if name not in ('build-wasm', 'test-blazor'):
                self.assertNotEqual(job.get('needs'), 'build-wasm', name)


if __name__ == '__main__':
    unittest.main()
