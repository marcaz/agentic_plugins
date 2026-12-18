"""Pack extension/ into fc_eda_bridge.eext (a zip) next to this script."""
import json
import os
import re
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "extension")
OUT = os.path.join(HERE, "fc_eda_bridge.eext")


def main():
    manifest = json.load(open(os.path.join(SRC, "extension.json"), encoding="utf-8"))
    # EasyEDA rejects the package otherwise ("UUID is not up to specification").
    if not re.fullmatch(r"[a-z0-9]{32}", manifest["uuid"]):
        raise SystemExit(f"uuid must be 32 lowercase letters/digits, got {len(manifest['uuid'])}: {manifest['uuid']}")
    with open(os.path.join(SRC, "dist", "index.js"), encoding="utf-8") as source:
        versions = re.findall(r'const VERSION = "([^"]+)"', source.read())
    if versions != [manifest["version"]]:
        raise SystemExit("extension and manifest versions differ")
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(os.path.join(SRC, "extension.json"), "extension.json")
        z.writestr("dist/", "")
        z.write(os.path.join(SRC, "dist", "index.js"), "dist/index.js")
    print(f"wrote {OUT} (version {manifest['version']})")


if __name__ == "__main__":
    main()
