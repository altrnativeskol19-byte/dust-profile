"""Verify the collection command on temporary fixtures without customer data."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


MARKER = "PRIVATE-PRODUCT-v987"
COLLECT = Path(__file__).with_name("collect.py")


def run(*arguments, status=0, input_data=None, message=None):
    process = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(COLLECT), *map(str, arguments)],
        input=input_data, capture_output=True, check=False,
    )
    assert process.returncode == status, (process.returncode, process.stderr)
    assert MARKER.encode() not in process.stdout + process.stderr
    if message is not None:
        assert message in process.stderr.decode("utf-8"), process.stderr


def report(path):
    data = path.read_text(encoding="ascii")
    assert MARKER not in data
    return json.loads(data)


def check(work):
    root = work / f"{MARKER} артефакты"
    root.mkdir()
    logs = root / ".rotated"
    logs.mkdir()
    empty = root / f".{MARKER}"
    empty.mkdir()
    for level in range(2, 9):
        empty /= f"{MARKER}-{level}"
        empty.mkdir()
    for i in range(25):
        suffix = "GZ" if i % 2 else "gz"
        (logs / f"{MARKER}-{i}.log.1.{suffix}").write_bytes(b"x" * 100)
        name = f"{MARKER}-{i}" if i % 2 else f"{MARKER}-{i}.custom-secret-format"
        (root / name).write_bytes(b"x" * 100)
    singleton = root / f"{MARKER}.pdf"
    singleton.write_bytes(b"synthetic")
    output = work / "report.json"
    run("--output", output, input_data=os.fsencode(root) + b"\n")
    body = report(output)
    assert set(body) == {"minimum_file_group", "coverage", "corpus"}, set(body)
    assert body["coverage"]["status"] == "completed_within_scope"
    corpus = body["corpus"]
    assert set(corpus) == {
        "status", "regular_file_entries", "logical_bytes", "subdirectories",
        "directory_depth_distribution", "file_size_distribution_bytes", "extensions",
    }
    assert corpus["regular_file_entries"] == [32, 64]
    assert corpus["logical_bytes"] == [4096, 8192]
    assert corpus["subdirectories"] == [8, 16]
    assert corpus["directory_depth_distribution"] == [
        {"value_range": [1, 2], "directories": [2, 4]},
        {"value_range": [2, 4], "directories": [2, 4]},
        {"value_range": [4, 8], "directories": [4, 8]},
        {"value_range": [8, None], "directories": [1, 2]},
    ]
    sizes = {tuple(row["value_range"]): row["files"] for row in corpus["file_size_distribution_bytes"]}
    assert sizes[(1, 16 * 1024)] == [32, 64]
    assert sizes[(0, 1)] == [0, 20]
    breakdown = corpus["extensions"]
    assert set(breakdown) == {".gz", ".custom-secret-format", ".pdf", "other_suffix"}
    assert breakdown[".gz"] == {"files": [16, 32], "logical_byte_share_percent": [25, 50]}
    assert breakdown[".custom-secret-format"] == {
        "files": [8, 16], "logical_byte_share_percent": [25, 50],
    }
    assert breakdown[".pdf"] == {"files": [1, 2], "logical_byte_share_percent": [0, 25]}
    assert breakdown["other_suffix"] == {"files": [8, 16], "logical_byte_share_percent": [0, 25]}
    print("PASS default report, directory depth, and all extensions without file names")
    run("--root", root, "--output", output, status=2)
    assert report(output) == body
    run("--root", root, "--output", root / "inside.json", status=2)
    assert not (root / "inside.json").exists()
    run("--root", work / MARKER, "--output", output, status=2,
        message="Исходный путь не найден.")
    run("--root", root, "--output", work / MARKER / "report.json", status=2,
        message="Папка для отчёта недоступна.")
    run("--unexpected", work / MARKER, status=2)
    small = work / "small.json"
    run("--root", singleton, "--output", small)
    assert report(small)["corpus"] == {
        "status": "below_reporting_threshold",
        "extensions": {".pdf": {"files": [1, 2], "logical_byte_share_percent": [75, 100]}},
    }
    assert singleton.read_bytes() == b"synthetic"
    print("PASS basic inventory, reporting thresholds and output protection")

    if sys.platform == "linux":
        sparse = root / f"{MARKER}.img"
        with sparse.open("wb") as stream:
            stream.truncate(500 * 1024**3)
        sparse.chmod(0)
        sparse_output = work / "sparse.json"
        run("--root", root, "--output", sparse_output)
        assert report(sparse_output)["corpus"]["logical_bytes"] == [256 * 1024**3, 512 * 1024**3]
        boundary = work / "boundary.json"
        (root / "outside").symlink_to(work, target_is_directory=True)
        os.mkfifo(root / "fifo")
        run("--root", root, "--output", boundary)
        boundary_report = report(boundary)
        assert boundary_report["coverage"]["links_or_reparse_points_skipped"]
        assert boundary_report["coverage"]["special_entries_skipped"]
        assert boundary_report["corpus"]["regular_file_entries"] == [32, 64]
        print("PASS metadata-only sparse 500 GiB, external symlink and FIFO")

        if os.geteuid() != 0:
            private = root / f"{MARKER}-blocked"
            private.mkdir()
            private.chmod(0)
            partial = work / "partial.json"
            try:
                run("--root", private, "--output", partial, status=2,
                    message="Не удалось начать обход выбранной папки.")
                run("--root", root, "--output", partial, status=3)
                assert report(partial)["coverage"]["status"] == "partial"
            finally:
                private.chmod(0o700)
            print("PASS inaccessible directory, generic diagnostics and partial status")

            read_only = work / "readonly"
            read_only.mkdir()
            read_only.chmod(0o500)
            try:
                run("--root", root, "--output", read_only / "report.json", status=2,
                    message="Не удалось записать отчёт.")
                assert not (read_only / "report.json").exists()
            finally:
                read_only.chmod(0o700)
            print("PASS report write failure is distinguished from source access")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="profile-check-") as directory:
        check(Path(directory))
