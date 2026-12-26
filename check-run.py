#!/usr/bin/env python3
"""Check every integer SPEC benchmark in a collected FireSim run directory."""

import argparse
import csv
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


WORKLOAD_DIR = Path(__file__).resolve().parent
CHECKER = WORKLOAD_DIR / 'check-results.py'
JOB = re.compile(r'^spec-(intrate|intspeed)-(test|train|ref)-(\d{3}\.[\w]+)-(\d{3}\.[\w]+_[rs])$')


def parse_job(name):
    match = JOB.fullmatch(name)
    if not match:
        raise ValueError(f'Unrecognized SPEC job name: {name}')
    suite, dataset, short_name, benchmark = match.groups()
    suffix = '_r' if suite == 'intrate' else '_s'
    if benchmark != short_name + suffix:
        raise ValueError(f'Benchmark name does not match its suite/job: {name}')
    return {'job': name, 'suite': suite, 'input': dataset, 'test': benchmark}


def find_manifest(run, explicit=None):
    if explicit:
        if not explicit.is_file():
            raise ValueError(f'Manifest does not exist: {explicit}')
        return explicit.resolve()
    match = re.search(r'(spec-(?:intrate|intspeed|all)-(?:test|train|ref)'
                      r'(?:-\d{3}\.[\w]+)?|spec-int-all)$', run.name)
    if not match:
        return None
    filename = match[1] + '.json'
    for directory in (WORKLOAD_DIR,
                      WORKLOAD_DIR.parent.parent / 'sims/firesim/deploy/workloads'):
        path = directory / filename
        if path.is_file():
            return path.resolve()
    return None


def discover_jobs(run, manifest, suite=None, dataset=None):
    names = {p.name for p in run.iterdir() if p.is_dir() and JOB.fullmatch(p.name)}
    if manifest:
        data = json.loads(manifest.read_text())
        workloads = data.get('workloads', [])
        expected = [job['name'] for job in workloads]
        if not expected or len(set(expected)) != len(expected):
            raise ValueError('Manifest must contain a nonempty list of uniquely named jobs')
        names.update(expected)
    jobs = [parse_job(name) for name in sorted(names)]
    return [job for job in jobs if (suite is None or job['suite'] == suite)
            and (dataset is None or job['input'] == dataset)]


def check_job(job, run, report_dir, spec_dir, timeout):
    result = dict(job, status='MISSING', passed=0, total=0, missing_comparisons=0,
                  copies=0, report=None, log=None)
    folder = run / job['job']
    output = folder / 'output'
    if not folder.is_dir():
        return dict(result, detail='Job directory is missing')
    if not output.is_dir():
        return dict(result, detail='Collected output directory is missing')
    if not any(output.iterdir()):
        return dict(result, detail='Collected output directory is empty')
    log = report_dir / (job['job'] + '.log')
    result['log'] = str(log)
    command = [sys.executable, str(CHECKER), '--test', job['test'], '--output', str(output),
               '--input', job['input'], '--spec-dir', str(spec_dir), '--timeout', str(timeout)]
    try:
        with log.open('w') as stream:
            completed = subprocess.run(command, stdout=stream, stderr=subprocess.STDOUT)
        result['returncode'] = completed.returncode
        text = log.read_text(errors='replace')
        # check-results.py prints the path to its machine-readable report.
        paths = [Path(line.removeprefix('Details: ')) for line in text.splitlines()
                 if line.startswith('Details: ')]
        if not paths:
            return dict(result, status='ERROR', detail=text.strip()[-2000:] or
                        f'Checker exited {completed.returncode} without a report')
        report = paths[-1].resolve()
        result['report'] = str(report)
        data = json.loads(report.read_text())
        copies = data.get('results', [])
        if data.get('test') != job['test'] or data.get('input') != job['input'] or not copies:
            raise ValueError('Checker report does not match the requested benchmark/input')
        result['copies'] = len(copies)
        for copy in copies:
            comparisons = copy['comparisons']
            passed = sum(check['status'] == 'PASS' for check in comparisons)
            if copy['passed'] != passed or copy['total'] != len(comparisons):
                raise ValueError('Inconsistent comparison counts in checker report')
            result['passed'] += passed
            result['total'] += len(comparisons)
            result['missing_comparisons'] += sum(c['status'] == 'MISSING' for c in comparisons)
        success = all(copy['status'] == 'PASS' and copy['passed'] == copy['total']
                      and copy['total'] > 0 for copy in copies)
        result['status'] = 'PASS' if success and completed.returncode == 0 else 'FAIL'
        if completed.returncode not in (0, 1):
            result.update(status='ERROR', detail=f'Checker exited {completed.returncode}; see log')
    except (OSError, ValueError, KeyError, TypeError) as exc:
        result.update(status='ERROR', detail=str(exc))
    return result


def write_summary(folder, run, manifest, results, args):
    counts = {status: sum(r['status'] == status for r in results)
              for status in ('PASS', 'FAIL', 'ERROR', 'MISSING')}
    passed = sum(r['passed'] for r in results)
    total = sum(r['total'] for r in results)
    summary = {'run': str(run), 'checked_at': datetime.now(timezone.utc).isoformat(),
               'manifest': str(manifest) if manifest else None,
               'coverage': 'manifest and discovered jobs' if manifest else 'discovered jobs only',
               'filters': {'suite': args.suite, 'input': args.input},
               'status': 'PASS' if counts['PASS'] == len(results) else 'FAIL',
               'counts': counts, 'jobs': len(results),
               'comparisons': {'passed': passed, 'total': total,
                               'missing': sum(r['missing_comparisons'] for r in results)},
               'results': results}
    report = folder / 'summary.json'
    report.write_text(json.dumps(summary, indent=2) + '\n')
    columns = ['job', 'suite', 'input', 'test', 'status', 'copies', 'passed', 'total',
               'missing_comparisons', 'report', 'log', 'detail']
    with (folder / 'summary.csv').open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(results)
    return summary, report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run', type=Path, help='FireSim results-workload/<run> directory')
    parser.add_argument('--suite', choices=['intrate', 'intspeed'], help='Only check this suite')
    parser.add_argument('--input', choices=['test', 'train', 'ref'], help='Only check this input size')
    parser.add_argument('--spec-dir', type=Path, default=Path(os.environ.get('SPEC_DIR') or '/scratch/spec26-out'))
    parser.add_argument('--manifest', type=Path, help='Override the automatically discovered workload JSON')
    parser.add_argument('--report-dir', type=Path, help='Parent directory for summaries/logs; defaults to RUN/validation')
    parser.add_argument('--timeout', type=float, default=300, help='Seconds allowed per SPEC checker command')
    args = parser.parse_args(argv)
    try:
        run, spec_dir = args.run.resolve(), args.spec_dir.resolve()
        if not run.is_dir():
            raise ValueError(f'Run directory does not exist: {run}')
        if not (spec_dir / 'bin/specperl').is_file():
            raise ValueError(f'SPEC_DIR has no bin/specperl: {spec_dir}')
        if args.timeout <= 0:
            raise ValueError('Timeout must be positive')
        manifest = find_manifest(run, args.manifest)
        jobs = discover_jobs(run, manifest, args.suite, args.input)
        if not jobs:
            raise ValueError('No matching integer SPEC jobs found in this run or its manifest')
        parent = (args.report_dir or run / 'validation').resolve()
        parent.mkdir(parents=True, exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix='check-run-', dir=parent))
        print(f'Checking {len(jobs)} jobs in {run}', flush=True)
        if not manifest:
            print('No workload manifest found; coverage is limited to discovered job directories.', flush=True)
        results = []
        for job in jobs:
            print(f"Checking {job['suite']}/{job['input']} {job['test']}...", flush=True)
            result = check_job(job, run, folder, spec_dir, args.timeout)
            results.append(result)
            print(f"  {result['status']}: {result['passed']}/{result['total']} comparisons passed" +
                  (f"; {result['detail']}" if result.get('detail') else '') +
                  (f"; log: {result['log']}" if result['status'] != 'PASS' and result.get('log') else ''),
                  flush=True)
        summary, report = write_summary(folder, run, manifest, results, args)
        counts = summary['counts']
        print(f"\nJobs: {counts['PASS']} passed, {counts['FAIL']} failed, "
              f"{counts['ERROR']} errors, {counts['MISSING']} missing.")
        print(f"SPEC comparisons: {summary['comparisons']['passed']}/{summary['comparisons']['total']} passed.")
        print(f'Summary: {report}\nCSV: {folder / "summary.csv"}')
        return 0 if summary['status'] == 'PASS' else 1
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
