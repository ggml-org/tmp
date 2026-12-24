#!/usr/bin/env python3

import argparse
import concurrent.futures
import copy
import csv
import io
import json
import re
import shutil
import shlex
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import analyze_files

BEGIN = "<!-- CODE_STATS_BEGIN -->"
END = "<!-- CODE_STATS_END -->"
SCHEMA_VERSION = 3
TRACKED_METRICS = ("file_cyclomatic_complexity", "function_cyclomatic_complexity")
IDENTITY_FIELDS = ("role", "sha", "committed_at", "subject")
CSV_FIELDS = (*IDENTITY_FIELDS, *TRACKED_METRICS)
SOURCE_SUFFIXES = {".c", ".C", ".cc", ".cpp", ".cxx"}
CALL_CACHE_VERSION = 1
UNITY_BATCH_SIZE = 16
CMAKE_FORMAT = "code-stats-cmake-v1"
CMAKE_SOURCE_TOKEN = "@CODE_STATS_SOURCE@"
CMAKE_BUILD_TOKEN = "@CODE_STATS_BUILD@"


def git(repo, arguments, text=True):
    completed = subprocess.run(
        ["git", *arguments], cwd=repo, capture_output=True, text=text, check=True
    )
    return completed.stdout


def resolve(repo, revision):
    return git(repo, ["rev-parse", revision]).strip()


def commit_info(repo, commit):
    fields = git(repo, ["show", "-s", "--format=%H%x09%cI%x09%s", commit]).strip().split("\t", 2)
    return {"sha": fields[0], "committed_at": fields[1], "subject": fields[2]}


def collect_entries(repo, base, head):
    base = resolve(repo, base)
    head = resolve(repo, head)
    merge_base = git(repo, ["merge-base", base, head]).strip()
    entries = []
    if merge_base != head:
        entries.append({"role": "merge-base", **commit_info(repo, merge_base)})
    entries.append({"role": "pr-head", **commit_info(repo, head)})
    return {
        "base": base,
        "head": head,
        "merge_base": merge_base,
        "entries": entries,
    }


def metric_value(record, metric):
    if metric in record:
        return record[metric]
    if metric == "file_cyclomatic_complexity":
        return record["metrics"]["cyclomatic_complexity"]
    if metric == "function_cyclomatic_complexity":
        calls = record.get("call_metrics")
        return calls["cyclomatic_complexity"] if calls else None
    raise KeyError(metric)


def write_compile_commands(root, path, include_dirs, source_dirs, object_root):
    version_template = root / "src" / "llama-version.h.in"
    version_header = root / "src" / "llama-version.h"
    if version_template.is_file() and not version_header.exists():
        version_header.write_text(
            version_template.read_text()
            .replace("@LLAMA_VERSION@", "unknown")
            .replace("@LLAMA_BUILD_COMMIT@", "unknown")
        )
    entries = []
    include_dirs = include_dirs or (["include"] if (root / "include").is_dir() else [])
    for source_dir in source_dirs:
        for source in sorted((root / source_dir).rglob("*")):
            if not source.is_file() or source.suffix not in SOURCE_SUFFIXES:
                continue
            if ".code-stats-unity" in source.parts:
                continue
            relative = source.relative_to(root)
            standard = "c17" if source.suffix == ".c" else "c++17"
            compiler = "cc" if source.suffix == ".c" else "c++"
            arguments = [compiler, f"-std={standard}"]
            for include_dir in include_dirs:
                directory = root / include_dir
                if directory.is_dir():
                    arguments.append(f"-I{directory}")
            arguments.extend([
                "-c",
                str(relative),
                "-o",
                str(object_root / relative.with_suffix(".o")),
            ])
            entries.append({
                "directory": str(root),
                "file": str(relative),
                "command": shlex.join(arguments),
            })
    def is_model_entry(entry):
        parts = Path(entry["file"]).parts
        return len(parts) >= 3 and parts[0] == "src" and parts[1] == "models"

    model_entries = {}
    for entry in entries:
        if is_model_entry(entry):
            model_entries.setdefault(Path(entry["file"]).suffix, []).append(entry)
    if model_entries:
        entries = [entry for entry in entries if not is_model_entry(entry)]
        for suffix, group in model_entries.items():
            batches = []
            current = []
            current_symbols = set()
            for entry in group:
                text = (root / entry["file"]).read_text(encoding="utf-8", errors="replace")
                symbols = set(re.findall(r"(?m)^\s*static\s+[^;]{0,500}?\b([A-Za-z_]\w*)\s*\(", text))
                if current and current_symbols & symbols:
                    batches.append(current)
                    current = []
                    current_symbols = set()
                current.append(entry)
                current_symbols.update(symbols)
                if len(current) == UNITY_BATCH_SIZE:
                    batches.append(current)
                    current = []
                    current_symbols = set()
            if current:
                batches.append(current)
            for batch_index, batch in enumerate(batches):
                unity_relative = Path("src") / ".code-stats-unity" / f"unity_{batch_index}{suffix}"
                unity_path = root / unity_relative
                unity_path.parent.mkdir(parents=True, exist_ok=True)
                unity_path.write_text("".join(
                    f'#include "{(root / entry["file"]).resolve()}"\n'
                    for entry in batch
                ))
                arguments = shlex.split(batch[0]["command"])
                for index, argument in enumerate(arguments):
                    if argument == "-c":
                        arguments[index + 1] = unity_relative.as_posix()
                    elif argument == "-o":
                        arguments[index + 1] = str(object_root / unity_relative.with_suffix(".o"))
                entries.append({
                    "directory": batch[0]["directory"],
                    "file": unity_relative.as_posix(),
                    "command": shlex.join(arguments),
                })
    path.write_text(json.dumps(entries, indent=2) + "\n")


def replace_cmake_tokens(value, source, build):
    if isinstance(value, str):
        return value.replace(CMAKE_SOURCE_TOKEN, str(source)).replace(CMAKE_BUILD_TOKEN, str(build))
    if isinstance(value, list):
        return [replace_cmake_tokens(item, source, build) for item in value]
    if isinstance(value, dict):
        return {
            replace_cmake_tokens(key, source, build): replace_cmake_tokens(item, source, build)
            for key, item in value.items()
        }
    return value


def materialize_cmake_archive(archive, root, temporary):
    if not archive.is_file():
        raise ValueError(f"missing CMake artifact: {archive}")
    destination = temporary / f"{root.name}-cmake-input"
    destination.mkdir()
    with tarfile.open(archive, "r:gz") as bundle:
        members = bundle.getmembers()
        total_size = 0
        for member in members:
            path = Path(member.name)
            if path.is_absolute() or ".." in path.parts or not (member.isfile() or member.isdir()):
                raise ValueError(f"unsafe CMake artifact member: {member.name}")
            total_size += member.size
            if total_size > 512 * 1024 * 1024:
                raise ValueError("CMake artifact is too large")
        bundle.extractall(destination, filter="data")
    format_data = json.loads((destination / "format.json").read_text())
    if format_data.get("format") != CMAKE_FORMAT:
        raise ValueError("unsupported CMake artifact format")
    build_source = destination / "build"
    if not build_source.is_dir():
        raise ValueError("CMake artifact has no build directory")
    build_root = temporary / f"{root.name}-cmake-build"
    shutil.copytree(build_source, build_root)
    for path in build_root.rglob("*"):
        if not path.is_file():
            continue
        data = path.read_bytes()
        if CMAKE_SOURCE_TOKEN.encode() not in data and CMAKE_BUILD_TOKEN.encode() not in data:
            continue
        try:
            text = data.decode()
        except UnicodeDecodeError:
            continue
        path.write_text(replace_cmake_tokens(text, root.absolute(), build_root.absolute()))
    entries = json.loads((destination / "compile_commands.json").read_text())
    entries = replace_cmake_tokens(entries, root.absolute(), build_root.absolute())
    output = temporary / f"{root.name}-compile-commands.json"
    output.write_text(json.dumps(entries, indent=2) + "\n")
    return output, build_root


def tree_id(repo, sha, directory):
    completed = subprocess.run(
        ["git", "rev-parse", "--verify", f"{sha}:{directory}"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    return completed.stdout.strip() if completed.returncode == 0 else None


def call_scope_key(
    repo,
    sha,
    include_dirs,
    call_source_dirs,
    libclang,
    scope_dirs=(),
    scope_files=(),
    cmake=False,
):
    effective_include_dirs = include_dirs
    if not effective_include_dirs and tree_id(repo, sha, "include"):
        effective_include_dirs = ["include"]
    directories = sorted(
        set(effective_include_dirs)
        | set(call_source_dirs)
        | set(scope_dirs)
        | set(scope_files)
        | {"src"}
    )
    trees = tuple((directory, tree_id(repo, sha, directory)) for directory in directories)
    cmake_trees = ()
    if cmake:
        cmake_trees = tuple(
            (directory, tree_id(repo, sha, directory))
            for directory in ("CMakeLists.txt", "CMakePresets.json", "cmake")
        )
    return (
        CALL_CACHE_VERSION,
        libclang,
        tuple(effective_include_dirs),
        tuple(call_source_dirs),
        tuple(scope_dirs),
        tuple(scope_files),
        trees,
        cmake_trees,
    )


class Analysis:
    def __init__(
        self,
        repo,
        temporary,
        include_dirs,
        include_tests,
        libclang=None,
        call_source_dirs=("src",),
        scope_dirs=(),
        scope_files=(),
        call_jobs=1,
        cmake_artifact_dir=None,
        calls_enabled=None,
    ):
        self.repo = repo
        self.temporary = temporary
        self.include_dirs = include_dirs
        self.include_tests = include_tests
        self.libclang = libclang
        self.calls_enabled = bool(libclang) if calls_enabled is None else calls_enabled
        self.backend = "libclang" if libclang else "tree-sitter"
        self.call_source_dirs = call_source_dirs
        self.scope_dirs = scope_dirs
        self.scope_files = scope_files
        self.call_jobs = call_jobs
        self.cmake_artifact_dir = (
            Path(cmake_artifact_dir) if cmake_artifact_dir is not None else None
        )
        self.cache = {}
        self.call_cache = {}
        self.call_cache_hits = 0

    def analyze_file(self, entry):
        sha = entry["sha"]
        if sha in self.cache:
            return self.cache[sha]
        root = self.temporary / sha
        root.mkdir()
        archive = git(self.repo, ["archive", sha], text=False)
        with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
            bundle.extractall(root, filter="data")
        snapshot = analyze_files.create_file_snapshot(
            root,
            include_dirs=self.include_dirs,
            include_tests=self.include_tests,
            scope_dirs=self.scope_dirs,
            scope_files=self.scope_files,
        )
        record = {
            **entry,
            "root": root,
            "snapshot": snapshot,
            "metrics": analyze_files.graph_metrics(snapshot["graph"], detailed=False),
            "unresolved": snapshot["unresolved_quoted_includes"],
        }
        self.cache[sha] = record
        return record

    def analyze_call(self, entry, record):
        if not self.calls_enabled or "call_metrics" in record:
            return record
        sha = entry["sha"]
        root = record["root"]
        import analyze_calls
        key = call_scope_key(
            self.repo,
            sha,
            self.include_dirs,
            self.call_source_dirs,
            self.backend,
            self.scope_dirs,
            self.scope_files,
            cmake=self.cmake_artifact_dir is not None,
        )
        if key in self.call_cache:
            self.call_cache_hits += 1
            cached_snapshot, cached_metrics = self.call_cache[key]
            call_snapshot = copy.deepcopy(cached_snapshot)
            call_metrics = dict(cached_metrics)
        else:
            cmake_build_root = None
            if self.cmake_artifact_dir is not None:
                role = "head" if entry["role"] == "pr-head" else "base"
                compile_commands, cmake_build_root = materialize_cmake_archive(
                    self.cmake_artifact_dir / f"code-stats-cmake-{role}.tar.gz",
                    root,
                    self.temporary,
                )
            else:
                compile_commands = self.temporary / f"{sha}-compile-commands.json"
                write_compile_commands(
                    root,
                    compile_commands,
                    self.include_dirs,
                    self.call_source_dirs,
                    self.temporary / "objects" / sha,
                )
            if self.libclang:
                call_snapshot = analyze_calls.create_call_snapshot(
                    root,
                    compile_commands,
                    self.libclang,
                    scope_dirs=self.scope_dirs,
                    scope_files=self.scope_files,
                    jobs=self.call_jobs,
                    cmake_build_root=cmake_build_root,
                    trusted_compiler=self.cmake_artifact_dir is not None,
                )
            else:
                import analyze_tree_sitter
                call_snapshot = analyze_tree_sitter.create_call_snapshot(
                    root,
                    compile_commands,
                    scope_dirs=self.scope_dirs,
                    scope_files=self.scope_files,
                    jobs=self.call_jobs,
                    cmake_build_root=cmake_build_root,
                )
            call_metrics = analyze_files.graph_metrics(call_snapshot["graph"], detailed=False)
            self.call_cache[key] = (copy.deepcopy(call_snapshot), dict(call_metrics))
        call_snapshot["root"] = str(root)
        record["call_snapshot"] = call_snapshot
        record["call_metrics"] = call_metrics
        return record

    def analyze(self, entry):
        cached = self.cache.get(entry["sha"])
        if cached is not None and (not self.calls_enabled or "call_metrics" in cached):
            return cached
        record = self.analyze_file(entry)
        return self.analyze_call(entry, record)


def analyze_call_worker(
    repo,
    temporary,
    include_dirs,
    include_tests,
    libclang,
    call_source_dirs,
    scope_dirs,
    scope_files,
    call_jobs,
    cmake_artifact_dir,
    calls_enabled,
    entry,
):
    worker_root = Path(temporary) / "workers" / entry["sha"]
    worker_root.mkdir(parents=True, exist_ok=True)
    analysis = Analysis(
        repo,
        worker_root,
        include_dirs,
        include_tests,
        libclang,
        call_source_dirs,
        scope_dirs=scope_dirs,
        scope_files=scope_files,
        call_jobs=call_jobs,
        cmake_artifact_dir=cmake_artifact_dir,
        calls_enabled=calls_enabled,
    )
    return analysis.analyze(entry)


def analyze_entries(analysis, entries, jobs):
    if not analysis.calls_enabled or jobs == 1 or analysis.call_jobs > 1:
        return [analysis.analyze(entry) for entry in entries]
    records = [analysis.analyze_file(entry) for entry in entries]
    keys = [
        call_scope_key(
            analysis.repo,
            entry["sha"],
            analysis.include_dirs,
            analysis.call_source_dirs,
            analysis.libclang,
            analysis.scope_dirs,
            analysis.scope_files,
            cmake=analysis.cmake_artifact_dir is not None,
        )
        for entry in entries
    ]
    unique = {}
    for entry, key in zip(entries, keys):
        unique.setdefault(key, entry)
    if len(unique) == 1:
        return [analysis.analyze(entry) for entry in entries]
    with concurrent.futures.ProcessPoolExecutor(max_workers=jobs) as executor:
        futures = {
            key: executor.submit(
                analyze_call_worker,
                analysis.repo,
                analysis.temporary,
                analysis.include_dirs,
                analysis.include_tests,
                analysis.libclang,
                analysis.call_source_dirs,
                analysis.scope_dirs,
                analysis.scope_files,
                analysis.call_jobs,
                analysis.cmake_artifact_dir,
                analysis.calls_enabled,
                entry,
            )
            for key, entry in unique.items()
        }
        worker_records = {key: future.result() for key, future in futures.items()}
    for record, key in zip(records, keys):
        worker = worker_records[key]
        call_snapshot = copy.deepcopy(worker["call_snapshot"])
        call_snapshot["root"] = str(record["root"])
        record["call_snapshot"] = call_snapshot
        record["call_metrics"] = dict(worker["call_metrics"])
    analysis.call_cache = {
        key: (record["call_snapshot"], record["call_metrics"])
        for key, record in worker_records.items()
    }
    analysis.call_cache_hits = len(records) - len(unique)
    return records


def display(value):
    if value is None:
        return "n/a"
    return f"{value:.3f}" if isinstance(value, float) else str(value)


def delta_cell(comparison, metric):
    before = comparison["base"][metric]
    after = comparison["head"][metric]
    delta = comparison["delta"][metric]
    if before is None or after is None or delta is None:
        return "n/a"
    return f"{display(before)} → {display(after)} ({delta:+})"


def artifact_url(base, path):
    return f"{base.rstrip('/')}/{path}" if base else path


def commit_link(sha, template):
    if template:
        return f"[`{sha[:7]}`]({template.format(commit=sha)})"
    return f"`{sha[:7]}`"


def definition_url(base, anchor):
    return f"{base.split('#', 1)[0]}#{anchor}"


def public_record(record):
    return {
        **{key: record[key] for key in IDENTITY_FIELDS},
        **{metric: metric_value(record, metric) for metric in TRACKED_METRICS},
    }


def compare_records(before, after):
    old = {metric: metric_value(before, metric) for metric in TRACKED_METRICS}
    new = {metric: metric_value(after, metric) for metric in TRACKED_METRICS}
    return {
        "base": old,
        "head": new,
        "delta": {
            metric: None if old[metric] is None or new[metric] is None else new[metric] - old[metric]
            for metric in TRACKED_METRICS
        },
    }


def comparison_row(label, comparison):
    return (
        f"| {label} | "
        + " | ".join(delta_cell(comparison, metric) for metric in TRACKED_METRICS)
        + " |"
    )


def write_report(
    path, metadata, records, artifact_base, run_url, commit_url, metrics_doc_url, target="project"
):
    if not records:
        raise ValueError("report requires at least one entry")
    head = records[-1]
    merge_base = next(
        (record for record in records if record["sha"] == metadata["merge_base"] and record["role"] != "pr-head"),
        None,
    )
    if merge_base is None and head["sha"] == metadata["merge_base"]:
        merge_base = head
    if merge_base is None:
        raise ValueError("merge-base is missing")
    comparison = compare_records(merge_base, head)
    lines = [
        BEGIN,
        f"## Code stats: {target}",
        "",
        f"{target} merge-base {commit_link(metadata['merge_base'], commit_url)} → PR head {commit_link(metadata['head'], commit_url)}. Only these states are analyzed; metrics are review signals, not a composite quality score.",
        "",
        "| Comparison | File cyclomatic[^file-cyclomatic] | Function cyclomatic[^function-cyclomatic] |",
        "| --- | ---: | ---: |",
        comparison_row("Merge-base → PR head", comparison),
        "",
        f"[CSV]({artifact_url(artifact_base, 'metrics.csv')}) · "
        f"[JSON]({artifact_url(artifact_base, 'metrics.json')})"
        + (f" · [Workflow run]({run_url})" if run_url else ""),
        "",
        f"[^file-cyclomatic]: [File cyclomatic complexity definition]({definition_url(metrics_doc_url, 'file-cyclomatic-complexity')})",
        f"[^function-cyclomatic]: [Function cyclomatic complexity definition]({definition_url(metrics_doc_url, 'function-cyclomatic-complexity')})",
        "",
        END,
    ]
    path.write_text("\n".join(lines) + "\n")


def write_csv(path, entries):
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for entry in entries:
            writer.writerow({
                **{key: entry[key] for key in IDENTITY_FIELDS},
                **{metric: metric_value(entry, metric) for metric in TRACKED_METRICS},
            })


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Report merge-base and PR-head cyclomatic complexity")
    parser.add_argument("repo", type=Path)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--include-dir", action="append", default=[])
    parser.add_argument("--include-tests", action="store_true")
    parser.add_argument("--scope-dir", action="append", default=[])
    parser.add_argument("--scope-file", action="append", default=[])
    parser.add_argument("--calls", action="store_true")
    parser.add_argument("--libclang")
    parser.add_argument("--call-source-dir", action="append", default=[])
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument("--call-jobs", type=int, default=1)
    parser.add_argument("--cmake-artifact-dir", type=Path)
    parser.add_argument("--target-name", default="project")
    parser.add_argument("--artifact-base-url", default="")
    parser.add_argument("--run-url", default="")
    parser.add_argument("--commit-url", default="")
    parser.add_argument("--metrics-doc-url", default="docs/metrics.md")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        if args.libclang and not args.calls:
            args.calls = True
        if args.cmake_artifact_dir and not args.calls:
            raise ValueError("--cmake-artifact-dir requires --calls")
        if not 1 <= args.jobs <= 16:
            raise ValueError("--jobs must be between 1 and 16")
        if not 1 <= args.call_jobs <= 32:
            raise ValueError("--call-jobs must be between 1 and 32")
        if not args.metrics_doc_url:
            raise ValueError("--metrics-doc-url must not be empty")
        repo = args.repo.resolve()
        metadata = collect_entries(repo, args.base, args.head)
        args.output_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="code-stats-report-") as temporary:
            analysis = Analysis(
                repo,
                Path(temporary),
                args.include_dir,
                args.include_tests,
                args.libclang if args.calls else None,
                args.call_source_dir or ["src"],
                scope_dirs=args.scope_dir,
                scope_files=args.scope_file,
                call_jobs=args.call_jobs,
                cmake_artifact_dir=args.cmake_artifact_dir,
                calls_enabled=args.calls,
            )
            records = analyze_entries(analysis, metadata["entries"], args.jobs)
            public = [public_record(record) for record in records]
            write_report(
                args.output_dir / "report.md",
                metadata,
                records,
                args.artifact_base_url,
                args.run_url,
                args.commit_url,
                args.metrics_doc_url,
                target=args.target_name,
            )
        output = {
            "schema_version": SCHEMA_VERSION,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "base": metadata["base"],
            "head": metadata["head"],
            "merge_base": metadata["merge_base"],
            "entries": public,
        }
        args.output_dir.joinpath("metrics.json").write_text(json.dumps(output, indent=2, sort_keys=True) + "\n")
        write_csv(args.output_dir / "metrics.csv", public)
        state_word = "state" if len(records) == 1 else "states"
        print(f"Analyzed {len(records)} {state_word} (merge-base and PR head); report: {args.output_dir / 'report.md'}")
        return 0
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, tarfile.TarError) as error:
        print(f"history_report: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
