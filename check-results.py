#!/usr/bin/env python3
"""Check collected SPEC outputs using SPEC's supplied comparison commands."""

import argparse
import csv
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile


@dataclass
class Command:
    argv: list
    stdout: str
    stderr: str = ''
    stdin: str = ''


def relative_file(name):
    path = Path(name)
    if path.is_absolute() or '..' in path.parts:
        raise ValueError(f'Expected a relative result filename: {name}')
    return path


def read_commands(path):
    """Read specinvoke files without executing their saved environment or shell."""
    commands, directory = [], None
    for line in path.read_text().splitlines():
        if not line.strip() or line.startswith('#'):
            continue
        if line.startswith('-C '):
            directory = Path(shlex.split(line)[1])
            continue
        if line.startswith(('-E ', '-N ', '-T ')) or line == '-r':
            continue
        tokens = shlex.split(line)
        redirects = {}
        while tokens and tokens[0] in ('-k', '-o', '-e', '-i'):
            option = tokens.pop(0)
            if option != '-k':
                if not tokens:
                    raise ValueError(f'Missing {option} filename in {path.name}')
                redirects[option] = tokens.pop(0)
        stop = next((i for i, token in enumerate(tokens)
                     if token in ('>', '1>', '2>', '>>', '2>>', '<')), len(tokens))
        argv = tokens[:stop]
        if not argv or not redirects.get('-o'):
            raise ValueError(f'Unsupported SPEC comparison command in {path.name}')
        for name in redirects.values():
            relative_file(name)
        commands.append(Command(argv, redirects['-o'], redirects.get('-e', ''),
                                redirects.get('-i', '')))
    return commands, directory


def benchmark_sources(spec_dir, benchmark):
    """Speed benchmarks can inherit their inputs from a rate benchmark."""
    result, seen = [], set()
    current = spec_dir / 'benchspec/CPU' / benchmark
    while current.name not in seen:
        seen.add(current.name)
        result.insert(0, current)
        origin = current / 'Spec/origin'
        if not origin.is_file():
            break
        name = origin.read_text().strip()
        if not re.fullmatch(r'\d{3}\.[\w]+_[rs]', name):
            raise ValueError(f'Unrecognized SPEC origin: {origin}')
        current = current.parent / name
    return result


def link_tree(source, destination, exclude=()):
    """Use read-only inputs via links; all comparison writes are detached below."""
    for path in source.rglob('*'):
        relative = path.relative_to(source)
        if relative in exclude or path.is_dir():
            continue
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink() or target.is_file():
            target.unlink()
        target.symlink_to(path.resolve())


def infer_input(output, artifact, explicit):
    hints = set(re.findall(r'spec-(?:intrate|intspeed|all)-(test|train|ref)(?:-|/|$)',
                           str(output)))
    compare = artifact / 'compare.cmd' if artifact else None
    if compare and compare.is_file():
        hints.update('ref' if size.startswith('ref') else size for size in
                     re.findall(r'/data/(test|train|refrate|refspeed)/', compare.read_text()))
    if explicit != 'auto':
        if hints and hints != {explicit}:
            raise ValueError(f'INPUT={explicit} conflicts with collected input size: {sorted(hints)}')
        return explicit
    if len(hints) != 1:
        raise ValueError('Cannot infer one input size; set INPUT=test, train, or ref explicitly')
    return hints.pop()


def legacy_outputs(output, benchmark, suite):
    pattern = re.compile(re.escape(benchmark) + (r'_(\d+)\.out' if suite == 'intrate'
                                               else r'\.out'))
    return [(p.stem, None) for p in sorted(output.glob('*.out')) if pattern.fullmatch(p.name)]


def recover_stdout(log, command_file, work, benchmark):
    """Recover sequential legacy stdout only when every marker maps exactly."""
    definitions = {}
    for line in command_file.read_text().splitlines():
        if ' > ' not in line or line.lstrip().startswith('#'):
            continue
        command, redirect = line.split(' > ', 1)
        name = shlex.split(redirect)[0]
        if command in definitions:
            raise ValueError('Ambiguous legacy command markers; individual outputs are required')
        definitions[command] = name
    chunks = re.split(rb'(?m)^Running: \./([^\n]*)\n', log.read_bytes())
    if chunks[0] or len(chunks) < 3:
        raise ValueError('Cannot recover individual files from this aggregate stdout')
    recovered = []
    for marker, body in zip(chunks[1::2], chunks[2::2]):
        command = marker.decode()
        if command.endswith('&') or command not in definitions:
            raise ValueError('Unrecognized/parallel legacy output; individual files are required')
        name = relative_file(definitions[command])
        target = work / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink():
            target.unlink()
        target.write_bytes(body)
        recovered.append(str(name))
        if benchmark in ('734.vpr_r', '834.vpr_s') and name.suffix == '.out':
            metric_log = target.with_suffix('.log')
            if metric_log.is_symlink():
                metric_log.unlink()
            metric_log.write_bytes(body)
    return recovered


def runtime_errors(output, stem, artifact):
    errors = []
    for suffix in ('.exitcode', '.collection-status'):
        path = output / (stem + suffix)
        if path.exists() and path.read_text().strip() != '0':
            errors.append(f'{path.name}: {path.read_text().strip()}')
    if artifact and (artifact / 'command-status.csv').exists():
        with (artifact / 'command-status.csv').open() as stream:
            rows = list(csv.DictReader(stream))
        if not rows or any(row.get('exit_code') != '0' for row in rows):
            errors.append('command-status.csv contains a failed or missing command status')
    timing = output / (stem + '.csv')
    if timing.exists() and re.search(r'Command (?:exited with non-zero|terminated by signal)',
                                     timing.read_text()):
        errors.append('The timing CSV reports a failed command')
    return errors


def execute(command, work, env, spec_dir, original_dir, old_spec, timeout, index, compare=False):
    def relocate(value):
        if old_spec and value.startswith(str(old_spec) + '/'):
            return str(spec_dir / Path(value).relative_to(old_spec))
        return value

    argv = [relocate(value) for value in command.argv]
    if not Path(argv[0]).is_absolute():
        argv[0] = str(Path(relocate(str(original_dir / argv[0]))).resolve())
    result = {'command': argv, 'output': command.stdout}
    if compare:
        actual = work / relative_file(argv[-1])
        if not actual.is_file():
            return dict(result, status='MISSING', detail=f'Missing output: {argv[-1]}')
    stdout_path = work / relative_file(command.stdout)
    stderr_path = work / relative_file(command.stderr or f'checker-{index}.stderr')
    # Never truncate collected files through staging links. This also prevents
    # stale .cmp/.mis files from influencing a repeated check.
    write_paths = [stdout_path, stderr_path]
    if compare:
        write_paths.append(work / (str(argv[-1]) + '.mis').replace('/', '_').replace('\\', '_'))
    for path in write_paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink() or path.is_file():
            path.unlink()
    stdin = None
    try:
        if command.stdin:
            stdin = (work / command.stdin).open('rb')
        with stdout_path.open('wb') as stdout, stderr_path.open('wb') as stderr:
            process = subprocess.run(argv, cwd=work, env=env, stdin=stdin,
                                     stdout=stdout, stderr=stderr, timeout=timeout)
        result.update(returncode=process.returncode,
                      status='PASS' if process.returncode == 0 else 'FAIL')
        if process.returncode:
            result['detail'] = (stderr_path.read_text(errors='replace') +
                                stdout_path.read_text(errors='replace'))[:2000]
    except (OSError, subprocess.TimeoutExpired) as exc:
        result.update(status='ERROR', detail=str(exc))
    finally:
        if stdin:
            stdin.close()
    return result


def check_one(benchmark, output, stem, artifact, spec_dir, dataset, root, timeout):
    suite = 'intrate' if benchmark.endswith('_r') else 'intspeed'
    size = ('refrate' if suite == 'intrate' else 'refspeed') if dataset == 'ref' else dataset
    staged = spec_dir / 'benchspec/CPU' / benchmark / 'run' / f'run_base_{size}_host-m64.0000'
    compare_file = artifact / 'compare.cmd' if artifact else staged / 'compare.cmd'
    if not compare_file.is_file():
        compare_file = staged / 'compare.cmd'
    if not compare_file.is_file():
        raise ValueError(f'Missing SPEC comparison commands: {compare_file}')
    comparisons, original_dir = read_commands(compare_file)
    if not comparisons:
        raise ValueError(f'No SPEC comparisons found in {compare_file}')
    pre_file = compare_file.parent / 'pre-compare.cmd'
    if not pre_file.exists() and compare_file.parent != staged:
        pre_file = staged / 'pre-compare.cmd'
    preprocess, _ = read_commands(pre_file) if pre_file.is_file() else ([], None)
    original_dir = original_dir or staged
    specperl = next((arg for c in comparisons for arg in c.argv if arg.endswith('/bin/specperl')), None)
    old_spec = Path(specperl).parent.parent if specperl else None
    work = root / stem
    work.mkdir()
    # Only SPEC input directories may fill in static helper scripts/reference
    # inputs. Never borrow generated answers from staged host run directories.
    excluded = {relative_file(c.argv[-1]) for c in comparisons}
    excluded.update(relative_file(c.stdout) for c in preprocess)
    for source in benchmark_sources(spec_dir, benchmark):
        for input_size in ('all', size):
            inputs = source / 'data' / input_size / 'input'
            if inputs.is_dir():
                link_tree(inputs, work, excluded)
    recovered = []
    if artifact:
        link_tree(artifact, work)
    else:
        command_file = Path(__file__).resolve().parent / 'speckle/commands' / suite / f'{benchmark}.{dataset}.cmd'
        recovered = recover_stdout(output / (stem + '.out'), command_file, work, benchmark)
    env = dict(os.environ, SPEC=str(spec_dir), SPEC_DIR=str(spec_dir), LC_ALL='C', LANG='C')
    env['SPECPERLLIB'] = ':'.join(str(spec_dir / path) for path in
                                 ('bin', 'bin/lib', 'bin/harness', 'bin/common'))
    env.pop('SPEC_SPECDIFF', None)
    errors = runtime_errors(output, stem, artifact)
    pre_results = [execute(c, work, env, spec_dir, original_dir, old_spec, timeout, i)
                   for i, c in enumerate(preprocess)]
    checks = [execute(c, work, env, spec_dir, original_dir, old_spec, timeout,
                      i + len(preprocess), compare=True) for i, c in enumerate(comparisons)]
    passed = sum(c['status'] == 'PASS' for c in checks)
    success = passed == len(checks) and not errors and all(c['status'] == 'PASS' for c in pre_results)
    return {'test': benchmark, 'input': dataset, 'source': str(artifact or output),
            'work_dir': str(work), 'status': 'PASS' if success else 'FAIL',
            'passed': passed, 'total': len(checks), 'runtime_errors': errors,
            'recovered_stdout': recovered, 'preprocessing': pre_results, 'comparisons': checks}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--test', required=True, help='Benchmark name, e.g. 801.xz_s or 714.cpython_r')
    parser.add_argument('--output', required=True, type=Path, help='Collected output/ or benchmark .files/ directory')
    parser.add_argument('--input', default='auto', choices=['auto', 'test', 'train', 'ref'])
    parser.add_argument('--spec-dir', type=Path, default=Path(os.environ.get('SPEC_DIR') or '/scratch/spec26-out'))
    parser.add_argument('--copy', type=int, help='Check one intrate copy; defaults to all collected copies')
    parser.add_argument('--timeout', type=float, default=300, help='Seconds allowed per checker command')
    args = parser.parse_args(argv)
    try:
        if not re.fullmatch(r'\d{3}\.[\w]+_[rs]', args.test):
            raise ValueError('TEST must be a full SPEC benchmark name, e.g. 801.xz_s')
        if args.copy is not None and (args.copy < 0 or not args.test.endswith('_r')):
            raise ValueError('COPY must be a nonnegative intrate copy number')
        if args.timeout <= 0:
            raise ValueError('Timeout must be positive')
        output, spec_dir = args.output.resolve(), args.spec_dir.resolve()
        if not output.is_dir():
            raise ValueError(f'Output directory does not exist: {output}')
        if not (spec_dir / 'bin/specperl').is_file():
            raise ValueError(f'SPEC_DIR has no bin/specperl: {spec_dir}')
        pattern = re.compile(re.escape(args.test) + r'(?:_\d+)?\.files')
        if output.name.endswith('.files'):
            if not pattern.fullmatch(output.name):
                raise ValueError(f'{output.name} does not belong to TEST={args.test}')
            artifacts = [output]
            output = output.parent
        else:
            artifacts = [p for p in sorted(output.glob('*.files'))
                         if p.is_dir() and pattern.fullmatch(p.name)]
        runs = [(p.name[:-6], p) for p in artifacts]
        if not runs:
            runs = legacy_outputs(output, args.test, 'intrate' if args.test.endswith('_r') else 'intspeed')
        if args.copy is not None:
            runs = [(stem, p) for stem, p in runs if stem == f'{args.test}_{args.copy}']
        if not runs:
            raise ValueError(f'No collected outputs for {args.test} in {output}')
        dataset = infer_input(output, runs[0][1], args.input)
        validation = output / 'validation'
        validation.mkdir(exist_ok=True)
        root = Path(tempfile.mkdtemp(prefix=args.test + '-', dir=validation))
        results = []
        for stem, artifact in runs:
            result = check_one(args.test, output, stem, artifact, spec_dir, dataset, root, args.timeout)
            results.append(result)
            print(f"{result['status']}: {stem} ({dataset}): {result['passed']}/{result['total']} SPEC comparisons passed")
            for error in result['runtime_errors']:
                print('  ' + error)
            for check in result['preprocessing'] + result['comparisons']:
                if check['status'] != 'PASS':
                    print(f"  {check['status']}: {check['output']}: {check.get('detail', '').strip()[:300]}")
        report = root / 'results.json'
        report.write_text(json.dumps({'test': args.test, 'input': dataset, 'results': results}, indent=2) + '\n')
        print(f'Details: {report}')
        return 0 if all(r['status'] == 'PASS' for r in results) else 1
    except (OSError, ValueError, csv.Error) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
