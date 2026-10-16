"""manifest.schema.json 的守护：

1. 提交的 schema 文件 == 由 manifest.py 词汇生成的结果（词汇改了 schema 必须跟上）。
2. 差分：schema 与加载器对同一批清单的判断一致（需要 jsonschema；没装则跳过差分部分）。
   - 仓库里全部真实包：schema 通过、加载器通过。
   - 一组刻意写坏的清单：schema 拒绝、加载器也拒绝。
   schema 是子集（见 json_schema 文档）：只对“schema 能表达的错误”断言它拒绝。
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from exp_framework.experiment import manifest as mf  # noqa: E402

try:
    import jsonschema
except ImportError:                                      # pragma: no cover
    jsonschema = None

SUB = {"sampler": "samplers", "backend": "backends"}


class CommittedSchemaTest(unittest.TestCase):
    def test_committed_files_equal_generated(self):
        for kind, sub in SUB.items():
            with self.subTest(kind=kind):
                path = ROOT / sub / "manifest.schema.json"
                self.assertTrue(path.is_file(), f"{path} 缺失：运行 scripts/gen_manifest_schema.py")
                self.assertEqual(path.read_text(encoding="utf-8"), mf.schema_text(kind),
                                 "schema 与词汇不一致：运行 scripts/gen_manifest_schema.py")

    def test_every_package_points_at_an_existing_schema(self):
        for kind, sub in SUB.items():
            for f in sorted((ROOT / sub).glob(f"*/{kind}.json")):
                raw = json.loads(f.read_text(encoding="utf-8") or "{}")
                ref = raw.get("$schema")
                if ref is not None:
                    self.assertTrue((f.parent / ref).resolve().is_file(), f"{f}: $schema={ref}")

    def test_schema_is_deterministic_and_valid_json(self):
        for kind in SUB:
            self.assertEqual(mf.schema_text(kind), mf.schema_text(kind))
            json.loads(mf.schema_text(kind))


@unittest.skipIf(jsonschema is None, "未安装 jsonschema，跳过差分")
class DifferentialTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_schema_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def schema_ok(self, kind, raw):
        v = jsonschema.Draft7Validator(mf.json_schema(kind))
        return not list(v.iter_errors(raw))

    def loader_ok(self, kind, raw):
        d = self.tmp / "pkg"
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir()
        (d / "run.sh").write_text("#!/bin/sh\n")
        (d / "prep.sh").write_text("#!/bin/sh\n")
        (d / f"{kind}.json").write_text(json.dumps(raw))
        try:
            mf.load_manifest(d, kind)
            return True
        except mf.ManifestError:
            return False

    def test_all_real_packages_accepted_by_both(self):
        n = 0
        for kind, sub in SUB.items():
            for f in sorted((ROOT / sub).glob(f"*/{kind}.json")):
                raw = json.loads(f.read_text(encoding="utf-8") or "{}")
                with self.subTest(pkg=str(f.relative_to(ROOT))):
                    self.assertTrue(self.schema_ok(kind, raw), f"schema 拒绝了真实包 {f}")
                    mf.load_manifest(f.parent, kind)
                n += 1
        self.assertGreaterEqual(n, 11)

    GOOD = [
        ("sampler", {}),
        ("sampler", {"runs_on": "host", "entry": "run.sh"}),
        ("sampler", {"x-note": "free", "params": {"n": {"type": "integer", "default": 3}}}),
        ("sampler", {"params": {"keys": {"type": "array", "items": {"type": "string"}},
                                "interval_s": {"default": 2}},
                     "source": {"read": "/proc/vmstat", "output": "a.csv"}}),
        ("sampler", {"source": {"read": "/proc/x", "format": "rows", "labels": ["a"], "output": "a.csv"}}),
        ("sampler", {"source": [{"cmd": "echo hi", "stage": "start", "output": "s.txt"},
                                {"stream": "logcat", "output": "l.txt"}]}),
        ("backend", {}),
        ("backend", {"prepare": "prep.sh", "cleanup": "prep.sh", "runs_on": "device"}),
        ("backend", {"params": {"mode": {"type": "string", "enum": ["a", "b"], "flag": "-m"}}}),
        ("sampler", {"params": {"interval_s": 5, "quiet": False, "name": "x", "ratio": 0.5, "keys": ["a", "b"]}}),   # 简写
        ("backend", {"params": {"target": {"type": "string", "required": True}}}),
    ]
    BAD = [
        ("sampler", {"runs_onn": "host"}),
        ("sampler", {"runs_on": "cloud"}),
        ("sampler", {"schema": 2}),
        ("sampler", {"entry": "run.sh", "source": {"read": "/proc/x", "output": "a.csv"}}),
        ("sampler", {"source": {"read": "/proc/x"}}),                                   # 缺 output
        ("sampler", {"source": {"read": "/proc/x", "output": "d/a.csv"}}),              # output 含 /
        ("sampler", {"source": {"read": "/proc/x", "cmd": "x", "output": "a.csv"}}),    # 判别键两个
        ("sampler", {"source": {"cmd": "x", "output": "a.csv"}}),                       # cmd 缺 stage
        ("sampler", {"source": {"cmd": "x", "stage": "middle", "output": "a.csv"}}),
        ("sampler", {"source": {"read": "/proc/x", "format": "rows", "output": "a.csv"}}),  # rows 缺 labels
        ("sampler", {"source": []}),
        ("sampler", {"source": {"read": "/proc/x", "output": "a.csv", "bogus": 1}}),
        ("sampler", {"params": {"enabled": {"type": "boolean"}}}),
        ("sampler", {"params": {"n": {}}}),                                             # 无 type 无 default
        ("sampler", {"params": {"n": {"type": "float"}}}),
        ("sampler", {"params": {"n": {"type": "integer", "min": 1}}}),                  # min 暂不做
        ("sampler", {"params": {"n": {"type": "array", "items": {"type": "array"}}}}),
        ("sampler", {"params": {"n": {"type": "string", "flag": ""}}}),
        ("backend", {"source": {"read": "/proc/x", "output": "a.csv"}}),                # backend 无 source
        ("backend", {"prepare": ""}),
        ("backend", {"cleanups": "prep.sh"}),
        ("sampler", {"params": {"n": None}}),                                           # 简写不接受 null
        ("sampler", {"params": {"n": {"type": "integer", "required": "yes"}}}),         # required 必须是布尔
    ]

    def test_good_manifests_accepted_by_both(self):
        for kind, raw in self.GOOD:
            with self.subTest(raw=raw):
                self.assertTrue(self.schema_ok(kind, raw), "schema 误拒")
                self.assertTrue(self.loader_ok(kind, raw), "加载器误拒")

    def test_bad_manifests_rejected_by_both(self):
        for kind, raw in self.BAD:
            with self.subTest(kind=kind, raw=raw):
                self.assertFalse(self.schema_ok(kind, raw), "schema 漏放")
                self.assertFalse(self.loader_ok(kind, raw), "加载器漏放")


if __name__ == "__main__":
    unittest.main()
