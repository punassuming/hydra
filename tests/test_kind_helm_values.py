"""The release bot can normalize YAML quotes; preserve datastore image pins."""

import copy
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_kind_override_only_retags_local_hydra_images(tmp_path):
    chart = ROOT / "deploy/helm/hydra/values.yaml"
    original = yaml.safe_load(chart.read_text(encoding="utf-8"))
    release_values = tmp_path / "values.yaml"
    # Match the release bot's YAML round trip, where Mongo's tag is unquoted.
    release_values.write_text(yaml.safe_dump(original), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/kind_helm_values.py"), str(release_values)],
        check=True, capture_output=True, encoding="utf-8",
    )
    expected = copy.deepcopy(original)
    for key in ("scheduler", "ui", "domainSeed"):
        expected[key]["image"]["tag"] = "ci"
    for pool in expected["workers"]:
        pool["image"]["tag"] = "ci"
    assert yaml.safe_load(result.stdout) == expected
