"""Keep operator policies out of isolated fixtures, without a production bypass."""
import os
import runpy
import sys
import unittest
from pathlib import Path

from worker import source_registry


def main():
    source_registry.CONFIG = Path(os.environ["ARCHIVE_INTENT_DIR"]) / "sources.json"
    source_registry.installed.cache_clear()
    if len(sys.argv) > 1:
        module = {"--queue": "benchmark_queue", "--readers": "benchmark_readers"}[sys.argv.pop(1)]
        runpy.run_module(module, run_name="__main__")
    else:
        unittest.main(module=None, argv=["unittest", "discover", "-s", "tests", "-v"])


if __name__ == "__main__":
    main()
