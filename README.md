SPEC2026 Workload
=================

Requirements
------------

- SPEC2026 installed and have `SPEC_DIR` env. variable point to installation

Getting Started
---------------

When you first install this repository, you should update all submodules:

    git submodule update --init --recursive spec2026

After that you can use FireMarshal as normal and point to the `json` workload configs:

    # Assuming marshal is on your $PATH
    marshal build ./marshal-configs/spec26-intrate.json

Runtime Parallelism
-------------------

Set `SPEC26_INTRATE_COPIES` (SPECrate) and `SPEC26_INTSPEED_THREADS`
(SPECspeed) in `marshal-configs/spec26-settings.sh`. FireMarshal's normal
`marshal clean`, `marshal build`, and `marshal install` commands read this
file: it controls both the guest benchmark jobs and Speckle's generated command
scripts. For example, set both values to `1` for a single-hart image, then run:

    marshal clean ./marshal-configs/spec26-intrate.json
    marshal build ./marshal-configs/spec26-intrate.json

The SPEC compiler makefiles use all host CPUs by default (`-j$(nproc)`). Set
`SPEC_BUILD_NCPUS` before `marshal build` to limit host-side compiler
parallelism on a shared machine.

Collected Results
-----------------

Generated run scripts preserve the stdout/stderr redirections in Speckle's
`.cmd` files. Both intspeed & intrate wrappers save new files, nested output directories,
and input files modified after the run's capture marker under `/output`.
Unchanged inputs and executables are omitted. Files deleted by a benchmark
before it finishes cannot be collected.

For example, the first copy of `723.llvm_r` produces:

    output/
      723.llvm_r_0.csv
      723.llvm_r_0.out
      723.llvm_r_0.err
      723.llvm_r_0.exitcode
      723.llvm_r_0.collection-status
      723.llvm_r_0.files/
        transformsplus.bc.opts-S_-O3_-mcpu_pwr9.out
        transformsplus.bc.opts-S_-O3_-mcpu_pwr9.err
        transformsplus.bc.opts-S_-O3_-mcpu_pwr9.ll
        codegen.bc.opts-S_-O3_-mcpu_pwr9.out
        codegen.bc.opts-S_-O3_-mcpu_pwr9.err
        codegen.bc.opts-S_-O3_-mcpu_pwr9.ll
        command-status.csv
        commands.cmd
        run.sh
        collected-files.list0

Intspeed uses the same layout without a copy suffix, for example
`801.xz_s.files/`. A selected intspeed workload adds its workload index.
`collected-files.list0` contains NUL-separated relative filenames.

The top-level `.out`/`.err` files contain wrapper/run-script diagnostics;
the original per-command stdout/stderr files are inside `.files/`.
`command-status.csv` records each zero-based command index and exit code,
including every child in a parallel batch. An earlier failure is propagated
even if a later command succeeds. `.exitcode` records the timed script's exit
status and `.collection-status` records whether artifact collection succeeded.
Both should be zero before interpreting a result as a completed execution.
Result copying takes place after the timed command and counters stop, so it is
excluded from the CSV's guest elapsed/user/kernel times. Hard links avoid
duplicating large generated files on the guest filesystem.

The single-thread build helper refreshes scripts in completed overlays on
every build, without recompiling SPEC. Rebuild and install the relevant
FireMarshal workloads, then refresh FireSim's infrastructure before the next
run; already-built images do not acquire script changes automatically. The
existing `/output` setting in each workload JSON collects these artifacts.

Checking Results
----------------

Use `make check` with the full benchmark name and its collected `output`
directory. For example, from `software/spec2026`:

    make check TEST=801.xz_s \
      OUTPUT=/scratch/jfx/spec26-cy/sims/firesim/deploy/results-workload/2026-11-02--11-03-38-spec-intspeed-test/spec-intspeed-test-801.xz-801.xz_s/output

`TEST` accepts integer rate or speed benchmark names such as `714.cpython_r`
or `801.xz_s`. `OUTPUT` may also point directly to one benchmark's `.files`
directory. The checker infers `test`, `train`, or `ref` from the result path
and collected comparison commands. For a path without that information,
specify `INPUT=test`, `INPUT=train`, or `INPUT=ref`. The build target's default
`INPUT=ref` does not override this automatic detection.

Set `SPEC_DIR` to your installed SPEC CPU2026 tree if it is not at
`/scratch/spec26-out`:

    make check TEST=714.cpython_r OUTPUT=/path/to/output \
      INPUT=ref SPEC_DIR=/path/to/spec2026

All collected intrate copies are checked by default; add `COPY=0` to select
one. `check-results.py --help` documents the equivalent Python interface and
the per-command timeout option.

The checker runs SPEC's `pre-compare.cmd` where present, followed by every
`compare.cmd` comparison, preserving the supplied tolerances. It uses the
collected command files when available, otherwise the staged
`run_base_<size>_host-m64.0000` commands in the SPEC installation. Host-native
comparison executables must already be built/staged there. This target does
not build or rerun the timed benchmark workload.

Collected artifacts are staged through read-only input links in a fresh
`OUTPUT/validation/<benchmark>-<unique-id>/` directory. Checker-generated files
are written separately, leaving the original artifacts intact. This directory
contains a `results.json` report and a subdirectory per copy with `.cmp`,
`.mis`, and preprocessing diagnostics. Static helper scripts and reference
inputs come from SPEC's input directories; missing generated answers are
never replaced with results from host runs.

A successful check exits zero. Missing files, mismatches, preprocessing
errors, and recorded benchmark/collection failures return nonzero. Legacy
aggregate stdout can be recovered when its sequential command markers match
the Speckle command definitions; missing generated files still fail the check.
These are output correctness checks, not certification of a reportable SPEC
score.

To check every benchmark in a run, supply the run directory to `check-run.py`:

    python3 check-run.py \
      /scratch/jfx/spec26-cy/sims/firesim/deploy/results-workload/2026-11-02--11-03-38-spec-intspeed-test

The equivalent Make target is:

    make check-run RUN=/path/to/results-workload/run

The script supports both integer suites and all three input sizes, including
combined `spec-all-test`, `spec-all-train`, `spec-all-ref`, and `spec-int-all`
runs. It checks all copies through `check-results.py`, continues after failed
jobs, and returns nonzero if any job fails, has missing output, or cannot be
checked. Missing job directories are also detected when the run name identifies
one of the workload JSON manifests. For custom run names, use `--manifest` to
provide that expected job list; otherwise only discovered jobs are covered.

Optional `--suite intrate` / `--suite intspeed` and `--input test` / `train` /
`ref` filter a combined run. `--spec-dir` overrides the SPEC installation,
and `--timeout` sets the timeout per individual comparison command. No timed
benchmark workloads are rerun.

Each invocation writes `summary.json`, `summary.csv`, and per-job checker logs
under `RUN/validation/check-run-<unique-id>/`. The summaries link to each job's
detailed correctness report. Only comparisons available to the individual
checker contribute to its comparison counts; missing jobs remain explicit
failures even if all available comparisons pass.

From `software/spec2026`, run the checker and guest-script smoke tests using
host fixtures:

    python3 -m unittest discover -s tests -v


See https://firemarshal.readthedocs.io/en/latest/index.html for FireMarshal
documentation.
