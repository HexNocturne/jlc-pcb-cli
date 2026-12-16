"""Exercise release drift, stale viewers and redundant substrate faces offline."""

import base64
import hashlib
import json
import struct
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

checker = Path(__file__).resolve().parents[1] / "scripts/check-release.py"


def glb(cap=False):
    positions = struct.pack("<12f", 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1)
    indices = struct.pack("<3H", 0, 1, 2 if cap else 3)
    data = positions + indices + b"\0\0"
    doc = {
        "asset": {"version": "2.0"},
        "buffers": [{"byteLength": len(data)}],
        "bufferViews": [
            {"buffer": 0, "byteLength": len(positions)},
            {"buffer": 0, "byteOffset": len(positions), "byteLength": len(indices)},
        ],
        "accessors": [
            {"bufferView": 0, "type": "VEC3", "componentType": 5126, "count": 4},
            {"bufferView": 1, "type": "SCALAR", "componentType": 5123, "count": 3},
        ],
        "meshes": [
            {
                "name": "core",
                "primitives": [{"attributes": {"POSITION": 0}, "indices": 1}],
            }
        ],
    }
    meta = json.dumps(doc).encode()
    meta += b" " * (-len(meta) % 4)
    return (
        struct.pack(
            "<4sIII4s", b"glTF", 2, 28 + len(meta) + len(data), len(meta), b"JSON"
        )
        + meta
        + struct.pack("<I4s", len(data), b"BIN\0")
        + data
    )


def viewer(blob):
    return b'window.encoded="' + base64.b64encode(blob) + b'"'


def pack(files, extra=None, name="release.zip"):
    sums = "".join(
        hashlib.sha256(v).hexdigest() + "  " + k + "\n" for k, v in files.items()
    )
    with zipfile.ZipFile(work / name, "w") as z:
        for k, v in {**files, **(extra or {}), "SHA256SUMS": sums.encode()}.items():
            z.writestr("board/" + k, v)
    return sums


def test(code, needle, *args):
    result = subprocess.run(
        [
            sys.executable,
            str(checker),
            "release.zip",
            "--glb",
            "model.glb",
            "--substrate",
            "core",
            "--viewer",
            "preview.html",
            *args,
        ],
        check=False,
        cwd=work,
        capture_output=True,
        text=True,
    )
    assert result.returncode == code and needle in result.stdout + result.stderr, result
    print(needle, code)


with tempfile.TemporaryDirectory() as tmp:
    work = Path(tmp)
    files = {"model.glb": glb(), "preview.html": viewer(glb()), "board.pcb": b"rev A"}
    for k, v in files.items():
        (work / k).write_bytes(v)
    (work / "SHA256SUMS").write_text(pack(files), encoding="utf-8")
    test(0, "wallTriangles", "--root", ".")
    (work / "board.pcb").write_bytes(b"rev B")
    test(1, "board.pcb", "--root", ".")
    old = dict(files, **{"model.glb": glb(True), "preview.html": viewer(glb(True))})
    pack(old)
    test(1, "horizontal substrate")
    pack(dict(files, **{"preview.html": viewer(glb(True))}))
    test(1, "stale embedded")
    pack(old, name="old.zip")
    pack(files)
    baseline = [
        "--baseline",
        "old.zip",
        "--allow-change",
        "model.glb",
        "--allow-change",
        "preview.html",
    ]
    test(0, "changed", *baseline)
    pack(dict(files, **{"board.pcb": b"rev B"}))
    test(1, "unexpected changes", *baseline)
    for fault, text in [
        ({"board.pcb": b"tampered"}, "SHA256 mismatch"),
        ({"other": b""}, "unlisted"),
        ({"BOARD.pcb": b""}, "duplicate"),
        ({"../escape": b""}, "unsafe"),
    ]:
        pack(files, fault)
        test(1, text)


# Git-only allowlists must not waive a mismatch of a file in the archive.
with tempfile.TemporaryDirectory() as tmp:
    work = Path(tmp)

    def git(*args):
        subprocess.run(["git", *args], cwd=work, check=True, capture_output=True)

    git("init", "-q")
    (work / ".gitattributes").write_text("* -text\n")
    sums = pack(files)
    test(1, "ZIP root", "--flat")
    with zipfile.ZipFile(work / "release.zip", "w") as z:
        for k, v in {**files, "SHA256SUMS": sums.encode()}.items():
            (work / k).write_bytes(v)
            z.writestr(k, v)
    test(0, "verifiedFiles", "--flat")
    test(1, "needs --git-index", "--repo-only", "x")
    git("add", ".")
    test(1, ".gitattributes", "--git-index", ".")
    check = ["--git-index", ".", "--repo-only", ".gitattributes"]
    test(0, "matchedIndexFiles", *check)
    test(1, "cannot exempt", *check, "--repo-only", "board.pcb")
    (work / "board.pcb").write_bytes(b"changed")
    git("add", "board.pcb")
    (work / "board.pcb").write_bytes(files["board.pcb"])
    test(1, "index content differs: board.pcb", *check, "--root", ".")
    git("add", "board.pcb")
    (work / "old").mkdir()
    (work / "old/board.pcb").write_bytes(b"stale")
    git("add", "old")
    test(1, "old/board.pcb", *check)
    git("rm", "--cached", "old/board.pcb")
    git("rm", "--cached", "release.zip")
    test(1, "missing from index: ['release.zip']", *check)
