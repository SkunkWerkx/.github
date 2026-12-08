"""ci_retry.py: a run is re-run once, and only when the runners failed it."""
import base64
import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import ci_retry

# What GitHub left on the two measured jobs (the receipts are in ci_retry.INFRASTRUCTURE).
NOT_ACQUIRED = [
    {'annotation_level': 'failure', 'title': '',
     'message': 'The job was not acquired by Runner of type hosted even after multiple attempts'},
    {'annotation_level': 'notice', 'title': '',
     'message': 'Due to capacity constraints, jobs targeting macOS arm64 runners may experience longer queue times.'},
]
EXIT_101 = [{'annotation_level': 'failure', 'title': '', 'message': 'Process completed with exit code 101.'}]
CANCELLED_BY_HAND = [{'annotation_level': 'failure', 'title': '', 'message': 'The run was canceled by @someone.'},
                     {'annotation_level': 'failure', 'title': '', 'message': 'The operation was canceled.'}]
TAIL = ['forge', 'crate-pack', 'release-prepare', 'stage-release']


def run(**over):
    return {'id': 7, 'status': 'completed', 'conclusion': 'failure', 'run_attempt': 1,
            'path': '.github/workflows/ci.yml', 'head_sha': 'a' * 40, **over}


def job(name, conclusion='success', number=None):
    return {'id': number if number is not None else abs(hash(name)) % 10**9, 'name': name, 'conclusion': conclusion}


def board(*broken):
    """A board whose tail is skipped, with the given (name, conclusion) jobs broken and the
    verdict red because of them."""
    jobs = [job('changes'), job('board / leg (ubuntu-26.04, linux-x64)'), job('build-static / build-static-libs')]
    jobs += [job(name, conclusion) for name, conclusion in broken]
    jobs += [job(name, 'skipped') for name in TAIL]
    jobs.append(job('pr-board', 'failure' if broken else 'success'))
    return jobs


class Decide(unittest.TestCase):
    def decide(self, jobs, annotations, run_=None):
        return ci_retry.decide(run_ or run(), jobs, lambda j: annotations.get(j['name'], []), TAIL)

    def test_a_job_no_runner_took_is_rerun(self):
        jobs = board(('board / php (xcode-27, osx-arm64)', 'cancelled'))
        rerun, reason = self.decide(jobs, {'board / php (xcode-27, osx-arm64)': NOT_ACQUIRED})
        self.assertTrue(rerun, reason)
        self.assertIn('board / php (xcode-27, osx-arm64)', reason)

    def test_the_verdict_job_is_not_asked(self):
        # pr-board is red because the other job is; its own annotation is an exit code.
        jobs = board(('board / leg-osx-x64', 'cancelled'))
        rerun, _ = self.decide(jobs, {'board / leg-osx-x64': NOT_ACQUIRED, 'pr-board': EXIT_101})
        self.assertTrue(rerun)

    def test_a_real_failure_stays_red(self):
        jobs = board(('board / leg (xcode-27, osx-arm64)', 'failure'))
        rerun, reason = self.decide(jobs, {'board / leg (xcode-27, osx-arm64)': EXIT_101})
        self.assertFalse(rerun)
        self.assertIn('not the runners: board / leg (xcode-27, osx-arm64)', reason)

    def test_one_real_failure_among_runner_failures_stays_red(self):
        jobs = board(('board / php (xcode-27, osx-arm64)', 'cancelled'), ('core-checks / checks (x64)', 'failure'))
        rerun, reason = self.decide(jobs, {'board / php (xcode-27, osx-arm64)': NOT_ACQUIRED,
                                           'core-checks / checks (x64)': EXIT_101})
        self.assertFalse(rerun)
        self.assertIn('core-checks / checks (x64)', reason)
        self.assertNotIn('php', reason)

    def test_an_exit_code_beside_a_runner_message_is_real(self):
        jobs = board(('board / leg-musl (linux-musl-x64)', 'failure'))
        lost = [{'annotation_level': 'failure', 'message': 'The hosted runner lost communication with the server.'}]
        self.assertTrue(self.decide(jobs, {'board / leg-musl (linux-musl-x64)': lost})[0])
        self.assertFalse(self.decide(jobs, {'board / leg-musl (linux-musl-x64)': lost + EXIT_101})[0])

    def test_a_run_cancelled_by_hand_stays_cancelled(self):
        jobs = board(('board / leg (xcode-27, osx-arm64)', 'cancelled'))
        rerun, _ = self.decide(jobs, {'board / leg (xcode-27, osx-arm64)': CANCELLED_BY_HAND},
                               run(conclusion='cancelled'))
        self.assertFalse(rerun)

    def test_a_broken_job_without_annotations_stays_red(self):
        jobs = board(('test-android', 'failure'))
        self.assertFalse(self.decide(jobs, {})[0])

    def test_a_notice_alone_is_not_a_failure_message(self):
        jobs = board(('test-apple-mobile', 'cancelled'))
        notice = [{'annotation_level': 'notice', 'message': ci_retry.INFRASTRUCTURE[0]}]
        self.assertFalse(self.decide(jobs, {'test-apple-mobile': notice})[0])

    def test_a_timeout_is_the_jobs_own(self):
        jobs = board(('board / leg (windows-2025-vs2026, win-x64)', 'cancelled'))
        timed = [{'annotation_level': 'failure',
                  'message': 'The job has exceeded the maximum execution time of 1h15m0s'}]
        self.assertFalse(self.decide(jobs, {'board / leg (windows-2025-vs2026, win-x64)': timed})[0])

    def test_only_the_first_attempt(self):
        jobs = board(('board / php (xcode-27, osx-arm64)', 'cancelled'))
        rerun, reason = self.decide(jobs, {'board / php (xcode-27, osx-arm64)': NOT_ACQUIRED}, run(run_attempt=2))
        self.assertFalse(rerun)
        self.assertIn('attempt 2', reason)

    def test_a_green_or_running_run_is_left(self):
        jobs = board()
        self.assertFalse(self.decide(jobs, {}, run(conclusion='success'))[0])
        self.assertFalse(self.decide(jobs, {}, run(status='in_progress', conclusion=None))[0])

    def test_a_tail_that_ran_is_never_repeated(self):
        # A release dispatch whose packs ran and whose stage job then met no runner.
        jobs = [job('board / leg (ubuntu-26.04, linux-x64)'), job('forge'), job('crate-pack / pack'),
                job('release-prepare'), job('stage-release', 'cancelled'), job('pr-board', 'failure')]
        rerun, reason = self.decide(jobs, {'stage-release': NOT_ACQUIRED})
        self.assertFalse(rerun)
        self.assertIn('the release tail ran', reason)
        self.assertIn('crate-pack / pack', reason)

    def test_annotations_are_read_for_broken_jobs_only(self):
        jobs = board(('board / php (xcode-27, osx-arm64)', 'cancelled'))
        asked = []

        def annotations_of(j):
            asked.append(j['name'])
            return NOT_ACQUIRED
        ci_retry.decide(run(), jobs, annotations_of, TAIL)
        self.assertEqual(asked, ['board / php (xcode-27, osx-arm64)'])


class Main(unittest.TestCase):
    def api(self, jobs, annotations, run_=None, script=b"TAIL = ['forge', 'stage-release']\n"):
        calls = []

        def api(repo, endpoint):
            calls.append(endpoint)
            if endpoint == 'actions/runs/7':
                return run_ or run()
            if endpoint.startswith('actions/runs/7/jobs?'):
                page = int(endpoint.rsplit('page=', 1)[1])
                size = ci_retry.companion_pin.JOBS_PER_PAGE
                return {'total_count': len(jobs), 'jobs': jobs[(page - 1) * size:page * size]}
            if endpoint.startswith('contents/.github/scripts/pr_board.py?ref='):
                return {'encoding': 'base64', 'content': base64.b64encode(script).decode()}
            if endpoint.startswith('check-runs/'):
                return annotations[int(endpoint.split('/')[1])]
            raise AssertionError(endpoint)
        return api, calls

    def main(self, api):
        with tempfile.TemporaryDirectory() as tmp:
            output = os.path.join(tmp, 'out')
            with patch.dict(os.environ, {'GITHUB_OUTPUT': output}), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(ci_retry.main(['--repo', 'o/r', '--run', '7'], api=api), 0)
            with open(output, encoding='utf-8') as handle:
                return dict(line.split('=', 1) for line in handle.read().splitlines()), out.getvalue()

    def test_writes_the_decision_and_pages_the_jobs(self):
        jobs = [job(f'board / leg ({n})', number=n) for n in range(120)]
        jobs += [job('board / php (xcode-27, osx-arm64)', 'cancelled', number=900), job('forge', 'skipped', number=901),
                 job('pr-board', 'failure', number=902)]
        api, calls = self.api(jobs, {900: NOT_ACQUIRED})
        written, printed = self.main(api)
        self.assertEqual(written['rerun'], 'true')
        self.assertIn('board / php (xcode-27, osx-arm64)', written['reason'])
        self.assertIn('rerun=true', printed)
        self.assertEqual(sum('/jobs?' in c for c in calls), 3)
        self.assertEqual([c for c in calls if c.startswith('check-runs/')], ['check-runs/900/annotations'])
        self.assertIn('contents/.github/scripts/pr_board.py?ref=' + 'a' * 40, calls)

    def test_another_workflows_run_is_refused(self):
        api, _ = self.api([], {}, run(path='.github/workflows/release.yml'))
        written, _ = self.main(api)
        self.assertEqual(written['rerun'], 'false')
        self.assertIn('release.yml', written['reason'])

    def test_an_unreadable_run_is_left_alone(self):
        def api(repo, endpoint):
            raise subprocess.CalledProcessError(1, ['gh', 'api'])
        written, _ = self.main(api)
        self.assertEqual(written['rerun'], 'false')
        self.assertIn('could not be read', written['reason'])

    def test_a_board_script_without_a_tail_is_left_alone(self):
        jobs = [job('board / php (xcode-27, osx-arm64)', 'cancelled', number=1), job('pr-board', 'failure', number=2)]
        api, _ = self.api(jobs, {1: NOT_ACQUIRED}, script=b'JOBS = []\n')
        self.assertEqual(self.main(api)[0]['rerun'], 'false')


if __name__ == '__main__':
    unittest.main()
