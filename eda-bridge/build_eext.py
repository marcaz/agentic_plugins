"""Pack extension/ into fc_eda_bridge.eext (a zip) next to this script."""
import json
import os
import re
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "extension")
OUT = os.path.join(HERE, "fc_eda_bridge.eext")
# Fixed metadata so rebuilding unchanged sources yields byte-identical archives.
FIXED_DATE = (1980, 1, 1, 0, 0, 0)
FILE_ATTR = 0o100666 << 16
DIR_ATTR = (0o40775 << 16) | 0x10


def entry(name, attr):
    info = zipfile.ZipInfo(name, FIXED_DATE)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 0
    info.external_attr = attr
    return info


def write_archive(out_path):
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, source in (("extension.json", "extension.json"), ("dist/", None), ("dist/index.js", os.path.join("dist", "index.js"))):
            if source is None:
                z.writestr(entry(name, DIR_ATTR), b"")
            else:
                with open(os.path.join(SRC, source), "rb") as handle:
                    z.writestr(entry(name, FILE_ATTR), handle.read())


def main(out_path=OUT):
    manifest = json.load(open(os.path.join(SRC, "extension.json"), encoding="utf-8"))
    # EasyEDA rejects the package otherwise ("UUID is not up to specification").
    if not re.fullmatch(r"[a-z0-9]{32}", manifest["uuid"]):
        raise SystemExit(f"uuid must be 32 lowercase letters/digits, got {len(manifest['uuid'])}: {manifest['uuid']}")
    with open(os.path.join(SRC, "dist", "index.js"), encoding="utf-8") as source:
        versions = re.findall(r'const VERSION = "([^"]+)"', source.read())
    if versions != [manifest["version"]]:
        raise SystemExit("extension and manifest versions differ")
    write_archive(out_path)
    print(f"wrote {out_path} (version {manifest['version']})")


if __name__ == "__main__":
    main()
