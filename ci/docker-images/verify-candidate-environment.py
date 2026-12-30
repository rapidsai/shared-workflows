# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""Reject public substitutes for installed train-owned Conda packages, and unreviewed external components.

Ported from rapidsai/docker's release-test-build-system-enrollment branch
(context/scripts/verify-candidate-environment.py). The candidate build copies this file into the image build context
and runs it inside the image, where the receipts and conda metadata live at fixed paths.
"""

import json
from pathlib import Path
from urllib.parse import unquote, urlparse


def verify_environment(receipts, records):
    installed = {record["name"]: record for record in records}
    missing = set(receipts["required"]) - installed.keys()
    if missing:
        raise ValueError(f"candidate image lacks required packages: {sorted(missing)}")
    for name in set(receipts["owned_names"]) & installed.keys():
        record = installed[name]
        url = urlparse(record.get("url", ""))
        if url.scheme != "file" or url.netloc:
            raise ValueError(f"train-owned package came from a public source: {name}")
        try:
            relative = str(Path(unquote(url.path)).relative_to("/candidate-channel"))
        except ValueError as error:
            raise ValueError(f"train-owned package is outside the private channel: {name}") from error
        expected = receipts["packages"].get(relative)
        if not expected or expected["name"] != name or expected["sha256"] != record.get("sha256"):
            raise ValueError(f"installed package does not match the candidate bytes: {name}")
    # External components are not train-built: each must be its reviewed release from its published channel.
    for name, pin in receipts.get("external", {}).items():
        record = installed.get(name)
        if record is None:
            continue
        url = urlparse(record.get("url", ""))
        channel = url.path.lstrip("/").split("/", 1)[0] if url.scheme == "https" else None
        if url.netloc != "conda.anaconda.org" or channel != pin["channel"] or record.get("version") != pin["version"]:
            raise ValueError(
                f"external component {name} {record.get('version')} came from {record.get('url')!r}, "
                f"not its reviewed release {pin['version']} from {pin['channel']}"
            )


def main():
    receipts = json.loads(Path("/candidate-package-receipts.json").read_text())
    records = [json.loads(path.read_text()) for path in Path("/opt/conda/conda-meta").glob("*.json")]
    verify_environment(receipts, records)


if __name__ == "__main__":
    main()
