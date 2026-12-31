import io
import json
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import analyze_files
import cmake_targets
import report


def reply_members():
    codemodel = {
        "paths": {"source": "@CODE_STATS_SOURCE@", "build": "@CODE_STATS_BUILD@"},
        "configurations": [{"targets": [{"name": "demo", "jsonFile": "target.json"}]}],
    }
    target = {
        "name": "demo",
        "paths": {"source": "src"},
        "sources": [
            {"path": "src/a.cpp"},
            {"path": "@CODE_STATS_SOURCE@/include/a.h"},
            {"path": "@CODE_STATS_BUILD@/generated/ui.h"},
            {"path": "src/ignored.txt"},
        ],
        "compileGroups": [
            {
                "includes": [
                    {"path": "@CODE_STATS_SOURCE@/src"},
                    {"path": "@CODE_STATS_SOURCE@/include"},
                    {"path": "@CODE_STATS_SOURCE@/src/../include"},
                    {"path": "@CODE_STATS_BUILD@/generated"},
                ]
            }
        ],
    }
    index = {"objects": [{"kind": "codemodel", "jsonFile": "codemodel.json"}]}
    return {
        "index-test.json": json.dumps(index).encode(),
        "codemodel.json": json.dumps(codemodel).encode(),
        "target.json": json.dumps(target).encode(),
    }


class CMakeTargetTest(unittest.TestCase):
    def test_parse_reply(self):
        targets = cmake_targets.parse_cmake_reply(reply_members())
        target = targets["demo"]
        self.assertEqual(target["scope_files"], ["include/a.h", "src/a.cpp"])
        self.assertEqual(target["seed_files"], target["scope_files"])
        self.assertEqual(target["include_dirs"], ["include", "src"])
        self.assertEqual(target["call_source_dirs"], ["src"])

    def test_load_normalized_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary) / "cmake.tar.gz"
            with tarfile.open(archive, "w:gz") as bundle:
                for name, data in reply_members().items():
                    info = tarfile.TarInfo(f"build/.cmake/api/v1/reply/{name}")
                    info.size = len(data)
                    bundle.addfile(info, io.BytesIO(data))
            targets = cmake_targets.load_cmake_targets(archive, ["demo"])
            self.assertEqual(targets["demo"]["scope_files"], ["include/a.h", "src/a.cpp"])

    def test_seed_files_include_recursive_dependencies(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "src").mkdir()
            (root / "include/nested").mkdir(parents=True)
            (root / "src/a.cpp").write_text('#include "a.h"\n#include "nested/b.h"\n')
            (root / "src/a.h").write_text("#pragma once\n")
            (root / "src/other.cpp").write_text("int other;\n")
            (root / "include/nested/b.h").write_text('#include "c.h"\n')
            (root / "include/nested/c.h").write_text("#pragma once\n")
            snapshot = analyze_files.create_file_snapshot(
                root,
                include_dirs=["include"],
                scope_files=["src/a.cpp"],
                seed_files=["src/a.cpp"],
            )
            self.assertEqual(
                snapshot["graph"]["nodes"],
                ["include/nested/b.h", "include/nested/c.h", "src/a.cpp", "src/a.h"],
            )
            self.assertIn(["src/a.cpp", "include/nested/b.h"], snapshot["graph"]["edges"])
            self.assertIn(["include/nested/b.h", "include/nested/c.h"], snapshot["graph"]["edges"])

    def test_role_config_selection(self):
        analysis = report.Analysis(
            Path("."),
            Path("."),
            [],
            False,
            role_configs={
                "base": {"include_dirs": ["base"]},
                "head": {"include_dirs": ["head"]},
            },
        )
        self.assertEqual(analysis.config_for({"role": "merge-base"})["include_dirs"], ["base"])
        self.assertEqual(analysis.config_for({"role": "pr-head"})["include_dirs"], ["head"])


if __name__ == "__main__":
    unittest.main()
