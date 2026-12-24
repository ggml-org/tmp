# Code stats, minimally

The CI report tracks `libggml-base`, `libllama`, `libcommon`, and `tools/server`. Their file and call scopes are defined in [targets.json](targets.json). Use `--targets scripts/code-stats/targets.json` to select the same targets locally, or the existing `--scope-dir` and `--scope-file` options for a single target.

## CI reporting

`code-stats-compute` runs on PR open, reopen, and synchronization using the trusted default-branch analyzer. It analyzes only the merge-base and PR head, without executing PR build files. `code-stats-publish` validates the artifact, publishes immutable CSV/JSON links, and updates only the marked stats block in the PR description.

Public repositories must explicitly allow `pull_request_target` for `.github/workflows/code-stats-compute.yml` in the Actions event policy. The compute workflow has read-only permissions; the publisher runs separately after a successful compute run and skips stale head or base revisions.

CI reuses call graphs when the base and head have identical relevant Git trees. Individual translation units are analyzed by 16 workers on the HF CPU performance runner by default; set `CODE_STATS_CALL_JOBS` to change that count. Graph-level workers use `CODE_STATS_JOBS` and are disabled when per-file workers are active to avoid nested pools. The PR report computes only the tracked cyclomatic metrics, avoiding unused all-pairs reachability calculations.

Model sources are grouped into batches of 16 unity translation units to avoid reparsing the same large headers independently for every model file. Included source locations are preserved for call-graph extraction.

## CMake compile inputs

The `code-stats-compile` workflow runs on `pull_request` with a read-only token and no secrets. It configures both the merge-base and PR head, then uploads versioned artifacts containing normalized compile commands and CMake-generated build files. The trusted `pull_request_target` compute workflow waits for the matching successful compile run, safely extracts the artifacts, relocates paths, and analyzes them with a fixed trusted compiler. CMake Unity entries are included explicitly while source locations remain scoped to the requested target.

The manual compile-command generator remains available for local analyzer tests and fallback use; CI compute requires the CMake artifact directory.

## Parser backends

Call analysis defaults to Tree-sitter. The backend runs `clang -E` with the compile-command arguments, maps preprocessor line markers back to source locations, and parses the preprocessed translation units with Tree-sitter. Pass `--libclang /path/to/libclang` to explicitly select the semantic libclang backend instead. CI enables that alternative only when the `CODE_STATS_USE_LIBCLANG` repository variable is `1`.

Tree-sitter call resolution is syntactic rather than semantic. Unqualified calls use a fallback only when exactly one function with that name exists; ambiguous matches are left unresolved, so Tree-sitter metrics are approximations and can differ from libclang metrics.

## Idea

An implementation has structure: files include files, functions call functions, and components reference types and symbols. Represent that structure as a **directed graph**, then compare graphs before and after a change.

The goal is to review **code stats**: complexity, structural changes, unnecessary coupling, cycles, broad transitive impact, and unclear ownership. This is not a measure of correctness, performance, or beauty.

Use this loop:

1. Choose a graph and keep its scope fixed.
2. Snapshot the base and head.
3. Compare a few metrics.
4. Inspect added/removed edges and decide whether the structure is intentional.

There is deliberately **no composite score**. Feature growth can legitimately add nodes and edges; metrics identify review candidates, not verdicts.

## Graphs

| Graph | Meaning | Cost |
| --- | --- | --- |
| `files` | Internal C/C++ include dependencies | Fast; use on every PR |
| `calls` | Direct calls between defined project functions | Slower; requires a compilation database and Tree-sitter or libclang |
| Active includes, symbols/types | Other compiler-derived views | Future extractors can reuse the same metrics |

## Tracked metrics

PR reports track only:

- **File cyclomatic complexity**: `E − N + 2P` on the project file-include graph.
- **Function cyclomatic complexity**: `E − N + 2P` on the direct project call graph.

See the [metric definitions](../../docs/metrics.md) for nodes, edges, weakly connected components, scope, and examples. Lower-level graph diagnostics remain available for debugging but are not tracked in PR reports.

## C and C++ file graphs

The script discovers `.c`, `.h`, `.cc`, `.cpp`, `.cxx`, `.hpp`, `.hh`, and `.hxx` files. It uses only the Python standard library.

For a C project:

```sh
python3 scripts/code-stats/analyze_files.py snapshot /path/to/c-project \
  --output /tmp/c-base.json
python3 scripts/code-stats/analyze_files.py snapshot /path/to/c-project-head \
  --output /tmp/c-head.json
python3 scripts/code-stats/analyze_files.py compare /tmp/c-base.json /tmp/c-head.json \
  --output /tmp/c-comparison.json
```

For a C++ project, use the same commands:

```sh
python3 scripts/code-stats/analyze_files.py snapshot /path/to/cpp-project \
  --output /tmp/cpp-base.json
python3 scripts/code-stats/analyze_files.py snapshot /path/to/cpp-project-head \
  --output /tmp/cpp-head.json
python3 scripts/code-stats/analyze_files.py compare /tmp/cpp-base.json /tmp/cpp-head.json
```

Use `--include-dir PATH` for project-specific header locations and `--include-tests` to include tests. By default, VCS, build, vendor, and test directories are excluded. Base and head must use the same scope.

Use `--scope-dir PATH` to limit the graph to a directory and `--scope-file PATH` to add an individual file. These options can be repeated and are recorded in the snapshot scope so incompatible comparisons are rejected.

## Optional precise C/C++ call graphs

Generate a compilation database, then extract direct calls with libclang:

```sh
cmake -S /path/to/cpp-project -B /path/to/build \
  -DCMAKE_EXPORT_COMPILE_COMMANDS=ON
python3 scripts/code-stats/analyze_calls.py /path/to/cpp-project \
  --compile-commands /path/to/build/compile_commands.json \
  --libclang /path/to/libclang.so \
  --output /tmp/cpp-calls.json
```

This needs the optional `libclang` Python bindings. Use `--system-include PATH` if system-header detection is insufficient. Compare two call snapshots with the same `analyze_files.py compare` command and equivalent build settings.

## Extend without redesigning

An extractor emits `kind`, `root`, `scope`, and `graph: {nodes, edges}`. Nodes can be names or `{id, name}` objects; edges are `[from, to]`. The existing metrics and comparison work for any such graph. New metrics belong in `graph_metrics` and `SUMMARY_METRICS`, but adding one does not automatically add it to the two-metric PR report.

Run the focused tests:

```sh
python3 -m unittest discover -s scripts/code-stats -v
```

Set `ANALYZE_LIBCLANG` to also run the optional C and C++ libclang tests.
