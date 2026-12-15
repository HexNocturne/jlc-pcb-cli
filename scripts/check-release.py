"""Verify a single-root SHA256SUMS ZIP, optionally checking its source and 3D viewer."""

import argparse
import base64
import hashlib
import json
import math
import re
import stat
import struct
import sys
import zipfile
from pathlib import Path, PurePosixPath


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def safe(name):
    path = PurePosixPath(name)
    require(
        name
        and path.parts
        and str(path) == name
        and not path.is_absolute()
        and ".." not in path.parts
        and "\\" not in name
        and ":" not in name,
        f"unsafe member {name}",
    )
    return name


def sha(stream):
    h = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        h.update(chunk)
    return h.hexdigest()


def manifest(z):
    entries = {}
    seen = set()
    for entry in z.infolist():
        name = safe(entry.filename.rstrip("/"))
        require(name.casefold() not in seen, f"duplicate member {name}")
        seen.add(name.casefold())
        require(not stat.S_ISLNK(entry.external_attr >> 16), f"symlink {name}")
        if not entry.is_dir():
            entries[name] = entry
    roots = [n[:-10] for n in entries if n.split("/")[-1] == "SHA256SUMS"]
    require(len(roots) == 1, "expected one SHA256SUMS")
    prefix = roots[0]
    sums = {}
    for line in z.read(prefix + "SHA256SUMS").decode("utf-8-sig").splitlines():
        require(re.fullmatch(r"[0-9a-f]{64}  .+", line), "bad SHA256SUMS line")
        name = safe(line[66:])
        require(
            name not in sums and name != "SHA256SUMS", f"duplicate or recursive {name}"
        )
        sums[name] = line[:64]
    delta = ({prefix + k for k in sums} | {prefix + "SHA256SUMS"}) ^ entries.keys()
    require(sums and not delta, f"missing or unlisted ZIP files: {sorted(delta)}")
    for name, expected in sums.items():
        with z.open(prefix + name) as f:
            require(sha(f) == expected, f"SHA256 mismatch {name}")
    return prefix, sums


def walls(blob, name, axis):
    # Flat local triangulated substrate, with separate textured cover meshes.
    magic, version, size, length, kind = struct.unpack_from("<4s4I", blob)
    require(
        (magic, version, size, kind) == (b"glTF", 2, len(blob), 0x4E4F534A),
        "invalid GLB header",
    )
    doc = json.loads(blob[20 : 20 + length])
    n, kind = struct.unpack_from("<II", blob, 20 + length)
    data = memoryview(blob)[28 + length :]
    require(
        kind == 0x004E4942
        and n == len(data)
        and len(doc["buffers"]) == 1
        and "uri" not in doc["buffers"][0],
        "expected internal GLB buffer",
    )

    def accessor(index, position):
        require(type(index) is int and index >= 0, "invalid accessor")
        a = doc["accessors"][index]
        require(a["bufferView"] >= 0, "invalid view")
        view = doc["bufferViews"][a["bufferView"]]
        require(
            view.get("buffer", 0) == 0
            and "sparse" not in a
            and a["type"] == ("VEC3" if position else "SCALAR"),
            "unsupported accessor",
        )
        if position:
            require(a["componentType"] == 5126, "positions must be floats")
            fmt = struct.Struct("<fff")
        else:
            fmt = struct.Struct(
                {5121: "<B", 5123: "<H", 5125: "<I"}[a["componentType"]]
            )
        start = view.get("byteOffset", 0)
        offset = a.get("byteOffset", 0)
        stride = view.get("byteStride", fmt.size)
        count = a["count"]
        require(
            start >= 0
            and offset >= 0
            and count > 0
            and stride >= fmt.size
            and offset + stride * (count - 1) + fmt.size <= view["byteLength"]
            and start + view["byteLength"] <= doc["buffers"][0]["byteLength"] <= n,
            "invalid GLB buffer range",
        )
        for i in range(count):
            yield fmt.unpack_from(data, start + offset + stride * i)

    meshes = [m for m in doc["meshes"] if m.get("name") == name]
    require(len(meshes) == 1, f"expected one substrate {name}")
    caps = total = 0
    levels = set()
    for p in meshes[0]["primitives"]:
        require(
            p.get("mode", 4) == 4 and "extensions" not in p, "expected plain triangles"
        )
        vertices = [v[axis] for v in accessor(p["attributes"]["POSITION"], True)]
        require(all(map(math.isfinite, vertices)), "invalid elevation")
        indices = (
            [v[0] for v in accessor(p["indices"], False)]
            if "indices" in p
            else range(len(vertices))
        )
        require(len(indices) % 3 == 0, "partial triangle")
        for i in range(0, len(indices), 3):
            zs = [vertices[j] for j in indices[i : i + 3]]
            levels.update(zs)
            caps += min(zs) == max(zs)
            total += 1
    require(
        total and not caps,
        f"{name}: {caps} horizontal substrate faces, expected walls only",
    )
    require(len(levels) == 2, "expected two local substrate elevations")
    return total


def verify(
    archive,
    root=None,
    baseline=None,
    allow=(),
    glb=None,
    viewer=None,
    substrate=None,
    axis="z",
):
    report = {}
    with zipfile.ZipFile(archive) as z:
        prefix, sums = manifest(z)
        report["verifiedFiles"] = len(sums)
        if glb:
            require(glb in sums, f"missing {glb}")
            blob = z.read(prefix + glb)
            require(blob[:4] == b"glTF", "not GLB")
            if viewer:
                require(viewer in sums, f"missing {viewer}")
                html = z.read(prefix + viewer)
                matches = re.findall(
                    rb"""(?:window\.encoded\s*=\s*["']|data:model/gltf-binary;base64,)([A-Za-z0-9+/=]+)["']""",
                    html,
                )
                require(
                    len(matches) == 1
                    and base64.b64decode(matches[0], validate=True) == blob,
                    "missing, ambiguous or stale embedded GLB",
                )
                report["embeddedGLB"] = viewer
            if substrate:
                report["wallTriangles"] = walls(blob, substrate, "xyz".index(axis))
        else:
            require(not viewer and not substrate, "viewer and substrate need --glb")
        if root:
            root = root.resolve()
            different = []
            for name, expected in {
                **sums,
                "SHA256SUMS": sha_of_manifest(z, prefix),
            }.items():
                f = root / name
                if not f.is_file() or f.resolve() != f:
                    different.append(name)
                    continue
                with f.open("rb") as fp:
                    if sha(fp) != expected:
                        different.append(name)
            require(not different, f"working files differ: {different}")
            report["matchedWorkingFiles"] = len(sums) + 1
    if baseline:
        with zipfile.ZipFile(baseline) as old:
            _, before = manifest(old)
        changed = {
            k for k in before.keys() | sums.keys() if before.get(k) != sums.get(k)
        }
        unexpected = changed - set(allow)
        require(not unexpected, f"unexpected changes: {sorted(unexpected)}")
        report["changed"] = sorted(changed)
    else:
        require(not allow, "--allow-change needs --baseline")
    return report


def sha_of_manifest(z, prefix):
    return hashlib.sha256(z.read(prefix + "SHA256SUMS")).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--allow-change", action="append", dest="allow", default=[])
    parser.add_argument("--glb")
    parser.add_argument("--viewer")
    parser.add_argument("--substrate")
    parser.add_argument("--axis", choices=list("xyz"), default="z")
    try:
        report = verify(**vars(parser.parse_args()))
    except (
        OSError,
        RuntimeError,
        zipfile.BadZipFile,
        KeyError,
        ValueError,
        TypeError,
        IndexError,
        AttributeError,
        struct.error,
        OverflowError,
    ) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
