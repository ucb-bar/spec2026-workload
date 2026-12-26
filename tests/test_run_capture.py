"""Host smoke tests for generated guest scripts; no SPEC/FireSim run needed."""

import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SPECKLE = Path(__file__).resolve().parents[1] / 'speckle'
module_spec = importlib.util.spec_from_file_location('generator', SPECKLE / 'generate_run_scripts.py')
generator = importlib.util.module_from_spec(module_spec)
module_spec.loader.exec_module(generator)


class RunCaptureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.output = self.root / 'output'
        self.env = dict(os.environ, HOME=str(self.root), SPEC_OUTPUT_DIR=str(self.output))
        for name in ['intspeed.sh', 'intrate.sh', 'collect-results.sh']:
            shutil.copy2(SPECKLE / 'spec26-run-scripts' / name, self.root / name)
        # Keep the rate wrapper's polling logic, using a short host sleep.
        bindir = self.root / 'bin'
        bindir.mkdir()
        sleep = bindir / 'sleep'
        sleep.write_text('#!/bin/bash\n/bin/sleep 0.01\n')
        sleep.chmod(0o755)
        self.env['PATH'] = str(bindir) + os.pathsep + self.env['PATH']

    def prepare(self, commands, worker):
        self.benchmark = self.root / 'fixture'
        self.benchmark.mkdir()
        command_file = self.root / 'fixture.cmd'
        command_file.write_text(commands)
        executable = self.benchmark / 'worker'
        executable.write_text('#!/bin/bash\n' + worker)
        executable.chmod(0o755)
        (self.benchmark / 'input').write_text('unchanged input')
        generator.generate(command_file, self.benchmark)
        return command_file

    def run_wrapper(self, wrapper, *args):
        return subprocess.run(['bash', str(self.root / wrapper), 'fixture', *args],
                              cwd=self.root, env=self.env, capture_output=True, text=True, timeout=15)

    def test_serial_failure_still_preserves_all_outputs(self):
        self.prepare("worker first > 'first out' 2>> first.err\n"
                     "worker second > second.out 2>> second.err\n", '''
mkdir -p nested
printf '\\001\\002\\000\\377' > 'nested/binary file'
printf old > old-timestamp-output
touch -r input old-timestamp-output
printf changed > input
printf '%s\\n' "$1"
printf 'stderr %s\\n' "$1" >&2
if [ "$1" = first ]; then exit 7; fi
''')
        result = self.run_wrapper('intspeed.sh')
        self.assertEqual(result.returncode, 7, result.stderr)
        artifacts = self.output / 'fixture.files'
        self.assertEqual((artifacts / 'first out').read_text(), 'first\n')
        self.assertEqual((artifacts / 'second.out').read_text(), 'second\n')
        self.assertEqual((artifacts / 'first.err').read_text(), 'stderr first\n')
        self.assertEqual((artifacts / 'nested/binary file').read_bytes(), b'\x01\x02\x00\xff')
        self.assertEqual((artifacts / 'input').read_text(), 'changed')
        self.assertTrue((artifacts / 'old-timestamp-output').exists())
        self.assertFalse((artifacts / 'worker').exists())
        self.assertEqual((artifacts / 'command-status.csv').read_text(),
                         'command,exit_code\n0,7\n1,0\n')
        self.assertEqual((self.output / 'fixture.exitcode').read_text(), '7\n')
        self.assertEqual((self.output / 'fixture.collection-status').read_text(), '0\n')

    def test_parallel_workload_waits_and_reports_each_failure(self):
        self.prepare('worker fail > fail.out 2>> fail.err &\n'
                     'worker ok > ok.out 2>> ok.err &\nwait\n', '''
if [ "$1" = fail ]; then printf failure; exit 9; fi
/bin/sleep 0.05
printf finished > delayed.dat
printf success
''')
        result = self.run_wrapper('intspeed.sh', '--workload', '0')
        self.assertEqual(result.returncode, 9, result.stderr)
        artifacts = self.output / 'fixture_0.files'
        self.assertEqual((artifacts / 'delayed.dat').read_text(), 'finished')
        self.assertEqual((artifacts / 'ok.out').read_text(), 'success')
        self.assertEqual((artifacts / 'command-status.csv').read_text(),
                         'command,exit_code\n0,9\n1,0\n')

    def test_rate_copies_have_independent_collections(self):
        self.prepare('worker > result.out 2>> result.err\n', '''
mkdir -p nested
printf '%s\\n' "${PWD##*/}" > nested/copy.dat
printf completed
''')
        result = self.run_wrapper('intrate.sh', '--copies', '2')
        self.assertEqual(result.returncode, 0, result.stderr)
        for copy in range(2):
            artifacts = self.output / f'fixture_{copy}.files'
            self.assertEqual((artifacts / 'nested/copy.dat').read_text(), f'copy-{copy}\n')
            self.assertEqual((artifacts / 'result.out').read_text(), 'completed')
            self.assertFalse((artifacts / 'input').exists())
            self.assertEqual((self.output / f'fixture_{copy}.exitcode').read_text(), '0\n')

    def test_collection_failure_is_reported(self):
        self.prepare('worker > result.out 2>> result.err\n', 'printf completed\n')
        self.output.mkdir()
        (self.output / 'fixture.files').mkdir()
        result = self.run_wrapper('intspeed.sh')
        self.assertEqual(result.returncode, 1)
        self.assertEqual((self.output / 'fixture.exitcode').read_text(), '0\n')
        self.assertEqual((self.output / 'fixture.collection-status').read_text(), '1\n')

    def test_cached_script_refresh_does_not_touch_unchanged_files(self):
        command_file = self.prepare('worker > result.out 2>> result.err\n', 'exit 0\n')
        path = self.benchmark / 'run.sh'
        before = path.stat().st_mtime_ns
        generator.generate(command_file, self.benchmark)
        self.assertEqual(path.stat().st_mtime_ns, before)


if __name__ == '__main__':
    unittest.main()
