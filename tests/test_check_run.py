"""Suite-run discovery, coverage, and failure aggregation tests."""

from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock


WORKLOAD = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('check_run', WORKLOAD / 'check-run.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class CheckRunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='SPEC run check ')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.run = self.root / 'mixed run'
        self.run.mkdir()
        self.spec_dir = self.root / 'SPEC installation'
        (self.spec_dir / 'bin').mkdir(parents=True)
        (self.spec_dir / 'bin/specperl').touch()
        self.manifest = self.root / 'manifest.json'
        self.calls = []
        self.fail = set()
        self.crash = set()
        self.copies = 1

    def job_name(self, suite, dataset, benchmark=None):
        benchmark = benchmark or ('707.fixture_r' if suite == 'intrate' else '801.fixture_s')
        return f'spec-{suite}-{dataset}-{benchmark[:-2]}-{benchmark}'

    def add_job(self, name):
        output = self.run / name / 'output'
        output.mkdir(parents=True)
        (output / 'some-collected-file').touch()

    def write_manifest(self, names):
        self.manifest.write_text(json.dumps({'workloads': [{'name': name} for name in names]}))

    def child(self, command, stdout, stderr):
        self.calls.append(command)
        benchmark = command[command.index('--test') + 1]
        dataset = command[command.index('--input') + 1]
        output = Path(command[command.index('--output') + 1])
        if benchmark in self.crash:
            stdout.write('ERROR: checker configuration failed\n')
            return subprocess.CompletedProcess(command, 2)
        failed = benchmark in self.fail
        report = output / 'fixture-check.json'
        copies = [{'test': benchmark, 'input': dataset,
                   'status': 'FAIL' if failed else 'PASS', 'passed': 1 if failed else 2,
                   'total': 2, 'comparisons': [{'status': 'PASS'},
                                             {'status': 'FAIL' if failed else 'PASS'}]}
                  for _ in range(self.copies)]
        report.write_text(json.dumps({'test': benchmark, 'input': dataset, 'results': copies}))
        stdout.write(f'Details: {report}\n')
        return subprocess.CompletedProcess(command, 1 if failed else 0)

    def check(self, *extra, explicit_manifest=True):
        args = [str(self.run), '--spec-dir', str(self.spec_dir), *extra]
        if explicit_manifest:
            args += ['--manifest', str(self.manifest)]
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(runner.subprocess, 'run', side_effect=self.child):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = runner.main(args)
        path = next((line[9:] for line in stdout.getvalue().splitlines()
                     if line.startswith('Summary: ')), None)
        summary = json.loads(Path(path).read_text()) if path else None
        return code, summary, stdout.getvalue(), stderr.getvalue()

    def test_discovers_all_six_combinations_and_ignores_nested_validation(self):
        names = [self.job_name(suite, dataset) for suite in ('intrate', 'intspeed')
                 for dataset in ('test', 'train', 'ref')]
        self.write_manifest(names)
        for name in names:
            self.add_job(name)
        (self.run / '.monitoring-dir').mkdir()
        (self.run / 'validation' / names[0]).mkdir(parents=True)
        code, summary, _, _ = self.check()
        self.assertEqual(code, 0)
        self.assertEqual(len(self.calls), 6)
        self.assertEqual(summary['counts']['PASS'], 6)
        self.assertEqual(summary['comparisons'], {'passed': 12, 'total': 12, 'missing': 0})
        self.assertEqual({(r['suite'], r['input']) for r in summary['results']},
                         {(s, d) for s in ('intrate', 'intspeed') for d in ('test', 'train', 'ref')})

    def test_failure_does_not_skip_later_jobs(self):
        names = [self.job_name('intrate', 'test'), self.job_name('intspeed', 'test')]
        self.write_manifest(names)
        for name in names:
            self.add_job(name)
        self.fail.add('707.fixture_r')
        code, summary, _, _ = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(summary['counts'], {'PASS': 1, 'FAIL': 1, 'ERROR': 0, 'MISSING': 0})

    def test_manifest_detects_a_completely_missing_job_directory(self):
        names = [self.job_name('intrate', 'test'), self.job_name('intspeed', 'test')]
        self.write_manifest(names)
        self.add_job(names[0])
        code, summary, _, _ = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(summary['jobs'], 2)
        self.assertEqual(summary['counts']['MISSING'], 1)
        self.assertEqual(len(self.calls), 1)

    def test_checker_error_does_not_skip_later_jobs(self):
        names = [self.job_name('intrate', 'test'), self.job_name('intspeed', 'test')]
        self.write_manifest(names)
        for name in names:
            self.add_job(name)
        self.crash.add('707.fixture_r')
        code, summary, _, _ = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(summary['counts']['ERROR'], 1)
        self.assertEqual(summary['counts']['PASS'], 1)
        self.assertEqual(len(self.calls), 2)

    def test_suite_and_input_filters_apply_to_manifest_and_discovery(self):
        names = [self.job_name(suite, dataset) for suite in ('intrate', 'intspeed')
                 for dataset in ('test', 'train', 'ref')]
        self.write_manifest(names)
        for name in names:
            self.add_job(name)
        code, summary, _, _ = self.check('--suite', 'intspeed', '--input', 'ref')
        self.assertEqual(code, 0)
        self.assertEqual(summary['jobs'], 1)
        self.assertEqual(summary['results'][0]['suite'], 'intspeed')
        self.assertEqual(summary['results'][0]['input'], 'ref')

    def test_rate_copy_counts_are_aggregated(self):
        name = self.job_name('intrate', 'train')
        self.write_manifest([name])
        self.add_job(name)
        self.copies = 2
        code, summary, _, _ = self.check()
        self.assertEqual(code, 0)
        self.assertEqual(summary['results'][0]['copies'], 2)
        self.assertEqual(summary['comparisons']['passed'], 4)

    def test_standard_run_name_automatically_finds_workload_manifest(self):
        self.run = self.root / '2026-11-02--11-03-38-spec-intspeed-test'
        self.run.mkdir()
        names = [self.job_name('intspeed', 'test'),
                 self.job_name('intspeed', 'test', '807.other_s')]
        sources = self.root / 'workload configs'
        sources.mkdir()
        path = sources / 'spec-intspeed-test.json'
        path.write_text(json.dumps({'workloads': [{'name': name} for name in names]}))
        self.add_job(names[0])
        with mock.patch.object(runner, 'WORKLOAD_DIR', sources):
            code, summary, _, _ = self.check(explicit_manifest=False)
        self.assertEqual(code, 1)
        self.assertEqual(summary['manifest'], str(path))
        self.assertEqual(summary['counts']['MISSING'], 1)

    def test_empty_unknown_run_does_not_pass(self):
        code, summary, _, stderr = self.check(explicit_manifest=False)
        self.assertEqual(code, 2)
        self.assertIsNone(summary)
        self.assertIn('No matching', stderr)

    def test_make_default_does_not_filter_to_ref(self):
        command = ['make', '-n', 'check-run', f'RUN={self.run}']
        result = subprocess.run(command, cwd=WORKLOAD, capture_output=True, text=True, check=True)
        self.assertNotIn('--input', result.stdout)
        result = subprocess.run(command + ['INPUT=train'], cwd=WORKLOAD,
                                capture_output=True, text=True, check=True)
        self.assertIn('--input "train"', result.stdout)


if __name__ == '__main__':
    unittest.main()
