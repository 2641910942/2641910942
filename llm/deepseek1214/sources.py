"""Fetch immutable dependencies in a separate build directory. Never reset a checkout."""
import argparse
import os
import tempfile
from pathlib import Path
import subprocess as sp

from llm.deepseek1214 import DATA

HERE = Path(__file__).resolve().parent
UP = HERE / "upstream"
PIN = "ad77e8e28bba2f11c418becb9e89009a6d82ab3e"
ENGINE = "9ab3c99d46c7ab5f585c9d1eba0ff50608822040"
RECIPES = "0146d3703b2678a3870f3854683129c92b7af907"
FLASH = "9c1dd0ac88f26a2f74b3438ecb57a5540439ac6f"
SOURCES = {
    "engine": ("NVIDIA/hyperflare-inference", ENGINE, None),
    "flashinfer": ("local-inference-lab/flashinfer", FLASH, "flashinfer-pcie-sm120"),
    "tp4": ("local-inference-lab/hyperflare-recipes", RECIPES, "hyperflare-recipes-sm120-pcie"),
    "tp8": ("local-inference-lab/hyperflare-recipes", RECIPES, "hyperflare-recipes-tp8-n64"),
}


def git(path, *args):
    return sp.check_output(["git", "-c", f"safe.directory={path.resolve()}", "-C", str(path), *args], text=True).strip()


def prepare(base, submodules=True):
    if git(UP, "rev-parse", "HEAD") != PIN or git(UP, "status", "--porcelain"):
        raise SystemExit("Unexpected deployment submodule. Check git submodule status and local edits.")
    for name, (project, sha, patch) in SOURCES.items():
        path = base / name
        if not path.exists():
            path.mkdir(parents=True)
            git(path, "init", "-q")
            git(path, "remote", "add", "origin", f"https://github.com/{project}.git")
            git(path, "fetch", "--depth=1", "origin", sha)
            git(path, "checkout", "--detach", "-q", sha)
        if git(path, "rev-parse", "HEAD") != sha:
            raise SystemExit(f"{path}: wrong revision, use a new build directory")
        if name == "flashinfer" and submodules:
            git(path, "submodule", "update", "--init", "--recursive", "--jobs=4")
        # Compute the exact desired tree in an isolated index, including on re-runs.
        with tempfile.TemporaryDirectory() as scratch:
            env = dict(os.environ, GIT_INDEX_FILE=str(Path(scratch) / "index"))
            def index(*args, path=path, env=env):
                return sp.check_output(["git", *args], cwd=path, env=env, text=True).strip()
            index("read-tree", "HEAD")
            if patch:
                flags = []
                if name == "tp4":
                    dense = (path / "hyperflare_recipes/components/dense_epilogues.py").read_text()
                    if "benchmark_call=_benchmark_call" not in dense:
                        raise SystemExit("Missing upstream dense_epilogues fix")
                    flags = ["--include=hyperflare_recipes/components/mhc_overlap.py"]
                file = str(UP / "deploy/patches" / (patch + ".patch"))
                index("apply", "--cached", *flags, file)
                if not git(path, "status", "--porcelain"):
                    git(path, "apply", "--check", *flags, file)
                    git(path, "apply", *flags, file)
            if index("diff", "--name-only") or index("ls-files", "--others", "--exclude-standard"):
                raise SystemExit(f"{path}: unexpected local edits, inspect before rebuilding")
            print(name, sha, "tree", index("write-tree"), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path, nargs="?", default=DATA / "src")
    parser.add_argument("--audit-only", action="store_true", help="skip large CUDA submodules")
    args = parser.parse_args()
    prepare(args.directory, not args.audit_only)
