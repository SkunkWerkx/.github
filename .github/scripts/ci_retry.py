"""Decide whether a failed CI run is re-run once: only when GitHub's runners failed it.

A board fails for two unlike reasons. The code broke, which a person reads; or GitHub never
handed a job its runner, which nobody can fix and a second attempt usually clears. This decides
which one a completed run of a consumer's ci.yml was, and says `rerun=true` only when every
job that did not pass was the runners' doing.

A run is re-run when all of these hold:

  * it is the run's first attempt, so a second infrastructure failure stays red;
  * every job that failed, was cancelled or timed out, other than the board's verdict job
    (red because another job is), carries one of INFRASTRUCTURE's annotations and none of
    REAL's: a job that ran a step and exited non-zero is the code's, whatever else it says;
  * no job of the release tail (TAIL, read from the consumer's own pr_board.py at the run's
    commit, never executed) did anything: the tail attests, preserves and pushes the staging
    commit, and none of that is repeated by a machine.

Only failed jobs are re-run, never the whole run: a run's later attempt resolves the Forge
again, and the jobs that passed must keep the revision they ran at.

  ci_retry.py --repo <owner/name> --run <id>     prints the decision; with GITHUB_OUTPUT set,
                                                 writes `rerun` and `reason` there
"""
import argparse
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import companion_pin  # noqa: E402
import release_guard  # noqa: E402

# What GitHub says of a job its runners failed. The first is measured: HyperCast run
# 47903266724 (2026-12-07, `test-php / osx-arm64 PHP 8.4 zts`) and HyperUuid run 44338792176
# (2026-11-18, `build-wheels (macos-latest, osx-x64)`), each cancelled with no runner and no
# step. The other two are GitHub's wording for a runner lost mid-job, not yet seen here.
INFRASTRUCTURE = (
    'The job was not acquired by Runner of type hosted even after multiple attempts',
    'lost communication with the server',
    'The runner has received a shutdown signal',
)
# What a job says when the failure is its own.
REAL = (
    'Process completed with exit code',
    'has exceeded the maximum execution time',
)
BROKEN = ('failure', 'cancelled', 'timed_out')
VERDICT_JOB = 'pr-board'


def jobs_of(repo, run_id, api):
    """Every job of the run's latest attempt: id, name, conclusion."""
    jobs, page = [], 1
    while True:
        got = api(repo, f'actions/runs/{run_id}/jobs?per_page={companion_pin.JOBS_PER_PAGE}&page={page}')
        jobs += [{'id': j['id'], 'name': j['name'], 'conclusion': j['conclusion']} for j in got['jobs']]
        if not got['jobs'] or len(jobs) >= got['total_count']:
            return jobs
        page += 1


def failure_messages(annotations):
    return [str(a.get('message') or '') for a in annotations if a.get('annotation_level') == 'failure']


def infrastructure(annotations):
    """Whether a broken job's annotations say the runners failed it, and nothing else did."""
    messages = failure_messages(annotations)
    if any(real in message for message in messages for real in REAL):
        return False
    return any(known in message for message in messages for known in INFRASTRUCTURE)


def decide(run, jobs, annotations_of, tail, verdict_job=VERDICT_JOB):
    """(rerun, reason). `annotations_of(job)` is read only for the jobs that broke."""
    if run.get('status') != 'completed':
        return False, f'run {run.get("id")} is {run.get("status")}, not completed'
    if run.get('conclusion') not in ('failure', 'cancelled', 'timed_out'):
        return False, f'run {run.get("id")} concluded {run.get("conclusion")}'
    if run.get('run_attempt') != 1:
        return False, f'run {run.get("id")} is attempt {run.get("run_attempt")}: one re-run only'
    worked = sorted(j['name'] for j in jobs
                    if companion_pin.caller(j['name']) in tail and j['conclusion'] != 'skipped')
    if worked:
        return False, 'the release tail ran: ' + ', '.join(worked)
    broken = [j for j in jobs if j['conclusion'] in BROKEN and companion_pin.caller(j['name']) != verdict_job]
    if not broken:
        return False, 'no job broke but the verdict'
    real = sorted(j['name'] for j in broken if not infrastructure(annotations_of(j)))
    if real:
        return False, 'not the runners: ' + ', '.join(real)
    return True, 'the runners failed ' + ', '.join(sorted(j['name'] for j in broken))


def read(repo, run_id, api=release_guard.api):
    run = api(repo, f'actions/runs/{run_id}')
    if run.get('path') != companion_pin.WORKFLOW:
        raise ValueError(f'run {run_id} is {run.get("path")}, not {companion_pin.WORKFLOW}')
    jobs = jobs_of(repo, run_id, api)
    tail = companion_pin.read_tail(api(repo, f'contents/{companion_pin.BOARD_SCRIPT}?ref={run["head_sha"]}'))
    return run, jobs, tail


def main(argv=None, api=release_guard.api):
    parser = argparse.ArgumentParser(description=__doc__.split('\n', 1)[0])
    parser.add_argument('--repo', required=True)
    parser.add_argument('--run', required=True, type=int)
    args = parser.parse_args(argv)
    try:
        run, jobs, tail = read(args.repo, args.run, api)
        rerun, reason = decide(run, jobs, lambda job: api(args.repo, f'check-runs/{job["id"]}/annotations'), tail)
    except (ValueError, KeyError, subprocess.CalledProcessError) as error:
        # Unreadable is not infrastructure: the run stays as it is.
        rerun, reason = False, f'could not be read: {error}'
    print(f'rerun={str(rerun).lower()}: {reason}')
    output = os.environ.get('GITHUB_OUTPUT')
    if output:
        with open(output, 'a', encoding='utf-8') as handle:
            handle.write(f'rerun={str(rerun).lower()}\nreason={reason}\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
