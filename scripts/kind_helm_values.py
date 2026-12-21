"""Render values for kind with just the locally built Hydra images retagged."""

import sys
from pathlib import Path

import yaml

LOCAL_IMAGES = {"hydra-scheduler", "hydra-worker", "hydra-go-worker", "hydra-ui"}


def retag_hydra_images(values):
    images = [values[key]["image"] for key in ("scheduler", "ui", "domainSeed")]
    images.extend(pool["image"] for pool in values["workers"])
    for image in images:
        if image["repository"] not in LOCAL_IMAGES:
            raise ValueError(f"kind does not build local image {image['repository']!r}")
        image["tag"] = "ci"
    return values


def main(path):
    values = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    yaml.safe_dump(retag_hydra_images(values), sys.stdout, sort_keys=False)


if __name__ == "__main__":
    main(sys.argv[1])
