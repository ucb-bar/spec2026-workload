"""Checker integration tests with a tiny, isolated SPEC-tool installation."""

import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest


WORKLOAD = Path(__file__).resolve().parents[1]


class CorrectnessCheckTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='spec check ')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.spec = self.root / 'SPEC installation'
        (self.spec / 'bin/harness').mkdir(parents=True)
        perl = self.spec / 'bin/specperl'
        perl.write_text('#!/usr/bin/env python3\nimport os,sys\n'
                        'os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n')
        perl.chmod(0o755)
        (self.spec / 'bin/harness/specdiff').write_text('''
import os,pathlib,sys
assert 'SPEC_SPECDIFF' not in os.environ, 'unexpected tolerance override'
args=sys.argv[1:]
expected=pathlib.Path(args[-2]).read_text()
actual=pathlib.Path(args[-1]).read_text()
try:
    tolerance=float(args[args.index('--abstol')+1])
    passed=abs(float(expected)-float(actual))<=tolerance
except (ValueError,IndexError):
    passed=expected==actual
if not passed:
    pathlib.Path(args[-1]+'.mis').write_text('answers differ')
    print('answers differ',file=sys.stderr)
print('specdiff run completed')
sys.exit(0 if passed else 1)
''')
        self.env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', SPEC_SPECDIFF='--abstol 99999')

    def prepare(self, benchmark='801.fixture_s', dataset='test', preprocessor=None):
        self.benchmark = benchmark
        suite = 'intrate' if benchmark.endswith('_r') else 'intspeed'
        self.output = self.root / f'spec-{suite}-{dataset}-fixture/output'
        self.output.mkdir(parents=True)
        self.cpu = self.spec / 'benchspec/CPU' / benchmark
        self.staged = self.cpu / 'run' / f'run_base_{dataset}_host-m64.0000'
        self.staged.mkdir(parents=True)
        expected = self.cpu / 'data' / dataset / 'output/result.out'
        expected.parent.mkdir(parents=True)
        expected.write_text('1.0\n' if preprocessor is None else 'ANSWER\n')
        compare = ('-r\n-C ' + shlex.quote(str(self.staged)) + '\n' +
                   # Saved environment must not be evaluated by the checker.
                   '-E SPEC_SPECDIFF --abstol 99999\n' +
                   '-k -o result.out.cmp ' + shlex.join([
                       str(self.spec / 'bin/specperl'), str(self.spec / 'bin/harness/specdiff'),
                       '-m', '-l', '10', '--abstol', '0.1', str(expected), 'result.out']) +
                   ' > result.out.cmp\n')
        (self.staged / 'compare.cmd').write_text(compare)
        if preprocessor is not None:
            helper = self.cpu / 'data/all/input/normalize.py'
            helper.parent.mkdir(parents=True)
            helper.write_text(preprocessor)
            (self.staged / 'pre-compare.cmd').write_text(
                '-C ' + shlex.quote(str(self.staged)) + '\n-o result.out -e preprocessing.err ' +
                shlex.join([str(self.spec / 'bin/specperl'), 'normalize.py', 'raw.dat']) +
                ' > result.out 2>> preprocessing.err\n')
        stem = benchmark + ('_0' if suite == 'intrate' else '')
        self.artifact = self.add_copy(stem)
        return self.artifact

    def add_copy(self, stem):
        artifact = self.output / (stem + '.files')
        artifact.mkdir()
        (artifact / 'compare.cmd').write_text((self.staged / 'compare.cmd').read_text())
        for suffix in ('.exitcode', '.collection-status'):
            (self.output / (stem + suffix)).write_text('0\n')
        (artifact / 'command-status.csv').write_text('command,exit_code\n0,0\n')
        return artifact

    def check(self, *extra, make=False):
        if make:
            command = ['make', 'check', f'TEST={self.benchmark}',
                       f'OUTPUT={self.output}', f'SPEC_DIR={self.spec}', *extra]
        else:
            command = ['python3', str(WORKLOAD / 'check-results.py'), '--test', self.benchmark,
                       '--output', str(self.output), '--spec-dir', str(self.spec), *extra]
        result = subprocess.run(command, cwd=WORKLOAD, env=self.env,
                                capture_output=True, text=True, timeout=15)
        detail = next((line[9:] for line in result.stdout.splitlines()
                       if line.startswith('Details: ')), None)
        report = json.loads(Path(detail).read_text()) if detail else None
        return result, report

    def test_make_infers_test_and_preserves_spec_tolerances(self):
        artifact = self.prepare()
        (artifact / 'result.out').write_text('1.04\n')
        result, report = self.check(make=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(report['input'], 'test')
        self.assertIn('--abstol', report['results'][0]['comparisons'][0]['command'])

    def test_mismatch_is_nonzero_with_miscompare_details(self):
        artifact = self.prepare()
        (artifact / 'result.out').write_text('9.0\n')
        result, report = self.check()
        self.assertEqual(result.returncode, 1)
        check = report['results'][0]
        self.assertEqual(check['status'], 'FAIL')
        self.assertTrue((Path(check['work_dir']) / 'result.out.mis').is_file())

    def test_missing_output_is_not_replaced_by_stale_host_answer(self):
        self.prepare()
        (self.staged / 'result.out').write_text('1.0\n')
        result, report = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(report['results'][0]['comparisons'][0]['status'], 'MISSING')

    def test_preprocessing_and_raw_artifacts_remain_unchanged(self):
        artifact = self.prepare(preprocessor=
                                'from pathlib import Path\nprint(Path("raw.dat").read_text().strip().upper())\n')
        (artifact / 'raw.dat').write_text('answer\n')
        (artifact / 'result.out').write_text('original collected file\n')
        result, report = self.check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(report['results'][0]['preprocessing'][0]['status'], 'PASS')
        self.assertEqual((artifact / 'result.out').read_text(), 'original collected file\n')

    def test_preprocessing_failure_cannot_pass_matching_outputs(self):
        self.prepare(preprocessor='print("ANSWER")\nraise SystemExit(7)\n')
        result, report = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(report['results'][0]['comparisons'][0]['status'], 'PASS')
        self.assertEqual(report['results'][0]['preprocessing'][0]['returncode'], 7)

    def test_failed_benchmark_status_cannot_pass_matching_outputs(self):
        artifact = self.prepare()
        (artifact / 'result.out').write_text('1.0\n')
        (artifact / 'command-status.csv').write_text('command,exit_code\n0,3\n')
        result, report = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertTrue(report['results'][0]['runtime_errors'])

    def test_rate_checks_all_copies_and_can_select_one(self):
        first = self.prepare('707.fixture_r', 'train')
        second = self.add_copy('707.fixture_r_1')
        (first / 'result.out').write_text('1.0\n')
        (second / 'result.out').write_text('9.0\n')
        result, report = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertEqual([r['status'] for r in report['results']], ['PASS', 'FAIL'])
        result, report = self.check('--copy', '0')
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(report['results']), 1)

    def test_explicit_input_conflict_is_an_error(self):
        self.prepare()
        result, report = self.check('INPUT=train', make=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('conflicts', result.stderr)
        self.assertIsNone(report)

    def test_wrong_benchmark_artifact_directory_is_rejected(self):
        self.prepare()
        other = self.output / '807.other_s.files'
        other.mkdir()
        result, report = self.check('--output', str(other))
        self.assertEqual(result.returncode, 2)
        self.assertIn('does not belong', result.stderr)
        self.assertIsNone(report)


if __name__ == '__main__':
    unittest.main()
