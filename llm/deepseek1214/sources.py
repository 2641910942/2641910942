"""Fetch immutable dependencies in a separate build directory. Never reset a checkout."""
import argparse
import hashlib
import os
import tempfile
from pathlib import Path
import subprocess as sp

from llm.deepseek1214 import DATA

HERE = Path(__file__).resolve().parent
UP = HERE / "upstream"
PIN = "ad77e8e28bba2f11c418becb9e89009a6d82ab3e"
ENGINE = "bf94837e48acaba844eea1718be6f32c2115d4c2"  # NVIDIA v0.7.11
RECIPES = "2bbdfb347d726d26f37083049ef38ed71ca7cbae"
FLASH = "ac3f26c2aca85d3553d4d68346f24525eb4e7981"
RECIPES_PROJECT = "local-inference-lab/hyperflare-blackwell-recipes"
SOURCES = {
    "engine": ("NVIDIA/hyperflare-inference", ENGINE, ()),
    "flashinfer": ("local-inference-lab/flashinfer", FLASH, ("flashinfer",)),
    "tp4": (RECIPES_PROJECT, RECIPES, ("mhc",)),
    "tp8": (RECIPES_PROJECT, RECIPES, ("mhc", "tp8")),
}


def patches(component):
    return tuple(HERE / "patches" / (name + ".patch") for name in SOURCES[component][2])


def patch_ids(mode):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for component in ("flashinfer", mode) for p in patches(component)}


def git(path, *args):
    return sp.check_output(["git", "-c", f"safe.directory={path.resolve()}", "-C", str(path), *args], text=True).strip()


def prepare(base, submodules=True, *, verify=False):
    if git(UP, "rev-parse", "HEAD") != PIN or git(UP, "status", "--porcelain"):
        raise SystemExit("Unexpected deployment submodule. Check git submodule status and local edits.")
    for name, (project, sha, _) in SOURCES.items():
        path = base / name
        if not path.exists() and not verify:
            path.mkdir(parents=True)
            git(path, "init", "-q")
            git(path, "remote", "add", "origin", f"https://github.com/{project}.git")
            git(path, "fetch", "--depth=1", "origin", sha)
            git(path, "checkout", "--detach", "-q", sha)
        if git(path, "rev-parse", "HEAD") != sha:
            raise SystemExit(f"{path}: wrong revision, use a new build directory")
        if name == "flashinfer" and submodules and not verify:
            git(path, "submodule", "update", "--init", "--recursive", "--jobs=4")
        # Compute the exact desired tree in an isolated index, including on re-runs.
        with tempfile.TemporaryDirectory() as scratch:
            env = dict(os.environ, GIT_INDEX_FILE=str(Path(scratch) / "index"))
            def index(*args, path=path, env=env):
                return sp.check_output(["git", *args], cwd=path, env=env, text=True).strip()
            index("read-tree", "HEAD")
            files = patches(name)
            if files:
                index("apply", "--cached", *files)
                if not verify and not git(path, "status", "--porcelain"):
                    git(path, "apply", "--check", *files)
                    git(path, "apply", *files)
                for changed in index("diff", "--cached", "--name-only", "HEAD").splitlines():
                    if changed.endswith(".py"):
                        compile((path / changed).read_bytes(), changed, "exec")
            if index("diff", "--name-only") or index("ls-files", "--others", "--exclude-standard"):
                raise SystemExit(f"{path}: unexpected local edits, inspect before rebuilding")
            print(name, sha, "tree", index("write-tree"), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path, nargs="?", default=DATA / "src")
    parser.add_argument("--audit-only", action="store_true", help="skip large CUDA submodules")
    args = parser.parse_args()
    prepare(args.directory, not args.audit_only)
