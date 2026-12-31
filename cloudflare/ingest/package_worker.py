"""Run after npm run dry. Package only the public Worker project and compiled module."""
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parent
BUILD = ROOT / ".build"


def main():
    version = json.loads((ROOT / "package.json").read_text())["version"]
    bundle = (BUILD / "index.js").read_text().split("//# sourceMappingURL=", 1)[0]
    license_text = (ROOT / "node_modules/image-size/LICENSE").read_text()
    module = BUILD / "worker.js"
    module.write_text("/*! image-size\n" + license_text + "\n*/\n" + bundle)
    output = BUILD / f"X_Media_Worker_v{version}.zip"
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as package:
        package.write(module, module.name)
        for name in (
            "README.md", "wrangler.jsonc", ".gitignore", "package.json", "package-lock.json",
            "package_worker.py", "src/index.mjs", "src/common.mjs", "src/metadata.mjs",
            "src/pack.mjs", "test/pack.test.mjs", "test/pack-bridge.mjs",
            "test/ingest.test.mjs", "test/bridge.mjs", "test/runtime.mjs",
        ):
            package.write(ROOT / name, name)
    with ZipFile(output) as package:
        if package.testzip() or package.read(module.name) != module.read_bytes():
            raise SystemExit("Archive verification failed")
    print(output.name)


if __name__ == "__main__":
    main()
