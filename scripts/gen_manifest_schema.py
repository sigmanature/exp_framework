#!/usr/bin/env python3
"""由 manifest.py 的词汇生成 samplers/manifest.schema.json、backends/manifest.schema.json。

词汇（experiment/manifest.py）是唯一来源；tests/test_manifest_schema.py 守护
“提交的 schema == 生成结果”。改了词汇后运行本脚本即可。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from exp_framework.experiment.manifest import schema_text  # noqa: E402

for kind, sub in (("sampler", "samplers"), ("backend", "backends")):
    out = ROOT / sub / "manifest.schema.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(schema_text(kind), encoding="utf-8")
    print(f"写入 {out.relative_to(ROOT)}")
