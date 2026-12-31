# Code stats

Code stats compares file-include and direct-call graphs between a merge-base and a PR head. CI discovers CMake targets through the File API and derives their source scopes from target metadata; `--cmake-target` selects targets by CMake name.

## Metrics

- **Files**: cyclomatic complexity `E − N + 2P` on the file-include graph.
- **Calls**: cyclomatic complexity `E − N + 2P` on the direct-call graph.

See the [metric definitions](../../docs/metrics.md). Metrics are review signals, not a composite score.

## CI

1. `code-stats-compile` configures the merge-base and PR head and uploads compile commands, File API metadata, and generated build files.
2. `code-stats-compute` analyzes those inputs with the trusted analyzer.
3. `code-stats-publish` validates the results and updates only the marked PR stats block.

Call analysis uses Tree-sitter with `clang -E` by default. Use `--libclang /path/to/libclang` for semantic libclang analysis; CI enables it with `CODE_STATS_USE_LIBCLANG=1`. Tree-sitter resolution is syntactic, so its call metrics are approximate.

## Local use

Run a report with CMake File API discovery:

```sh
python3 scripts/code-stats/report.py . \
  --base <base-sha> --head <head-sha> \
  --output-dir /tmp/code-stats \
  --cmake-artifact-dir /tmp/code-stats-cmake-input \
  --cmake-target ggml-base \
  --cmake-target llama
```

Add `--calls` for file and function metrics. The artifact directory must contain base and head CMake archives with File API reply data. Legacy `--targets` and single-target `--scope-dir`/`--scope-file` options remain available.

CI uses normalized CMake artifacts; local call analysis generates compile commands when needed.

## Tests

```sh
python3 -m unittest discover -s scripts/code-stats -v
```

Set `ANALYZE_LIBCLANG` to include optional libclang tests.
