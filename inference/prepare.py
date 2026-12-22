"""One model, one verified snapshot, separate 4- and 8-rank exports."""
import argparse
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess as sp
import sys
import tempfile

import settings
from runtime import (ROOT, FLARE, GIB, MODEL, REVISION, PORTS, core, inventory,
                     lock, plan, require)
from sources import UP, ENGINE, FLASH, RECIPES, PIN

REPO = "deepseek-ai/" + MODEL
ALIAS = MODEL.lower()
HUB = ROOT / ".cache/huggingface/hub"
FILE = Path(__file__).resolve()


def recipe(mode, src):
    sys.path[:0] = [str(src / mode), str(src / "engine")]
    from hyperflare_recipes.recipes.deepseek41.recipe import RECIPE
    from hyperflare_86kd.recipe import build_recipe
    from hyperflare_86kd.recipe_tp8 import build_tp8_recipe
    # Both original wrappers assume checkpoints[0]. Select the registered 1214 entry by identity.
    (ckpt,) = [c for c in RECIPE.checkpoints if c.repository == REPO and c.revision == REVISION]
    require(ckpt.alias == ALIAS and ckpt.architecture == "DeepseekV41ForCausalLM", "wrong checkpoint")
    base = build_recipe() if mode == "tp4" else build_tp8_recipe()
    return replace(base, checkpoints=(replace(ckpt, served_model_name=MODEL),), served_model_name=MODEL)


def export_args(mode, gpus):
    eight = mode == "tp8"
    return ["export", ALIAS, "--gpus", gpus, "--max-concurrency", "32" if eight else "16",
            "--image-concurrency", "8" if eight else "4", "--prefill-chunk-size", "16384" if eight else "4096",
            "--mtp-draft-tokens", "7", "--speculative-token-capacity", "256" if eight else "128",
            "--speculative-graph-budget", "96" if eight else "64", "--mla-compute-mode", "bf16",
            "--expert-scale-compression", "native" if eight else "csf", "--draft-head-quantization", "nvfp4",
            "--markov-head-quantization", "fp8", "--vocabulary-parallel-sampling", "--autotune-effort", "default",
            "--row-shard-prefill", "--packed-prefill"] + (["--row-shard-attention"] if eight else [])


def validate(mode, src):
    r = recipe(mode, src)
    from ignition.cli import parse_args
    from ignition.registry import resolve
    from ignition.cli.config import Configuration
    from ignition.cli.preparation import resolve_parameters
    rank = int(mode[-1])
    args = parse_args(export_args(mode, ",".join(map(str, range(rank)))), recipes=(r,))
    selected = resolve(ALIAS, HUB, recipes=(r,))
    require(selected.checkpoint.repository == REPO and selected.checkpoint.revision == REVISION
            and rank in r.ranks and len(r.checkpoints) == 1, "recipe mismatch")
    params = resolve_parameters(selected, args, Configuration.load(None))
    print(mode, selected.checkpoint.repository, selected.checkpoint.revision, params.max_concurrency)


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def verify_snapshot(snapshot, manifest):
    require(manifest["revision"] == REVISION and manifest["repo"] == REPO, "wrong snapshot identity")
    files = manifest["files"]
    require({"config.json", "model.safetensors.index.json"} <= files.keys(), "missing model metadata")
    for name, entry in files.items():
        require(".." not in Path(name).parts and not Path(name).is_absolute(), "invalid file path")
        path = snapshot / name
        size = entry["size"]
        require(path.is_file() and path.stat().st_size == size, f"wrong size: {name}")
        if entry["lfs"]:
            digest = sha(path)
        else:
            require(not name.endswith(".safetensors"), "missing LFS digest")
            digest = hashlib.sha1(f"blob {size}\0".encode())
            with path.open("rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    digest.update(chunk)
            digest = digest.hexdigest()
        require(digest == entry["digest"], f"digest mismatch: {name}")
    index = json.loads((snapshot / "model.safetensors.index.json").read_text())
    shards = set(index["weight_map"].values())
    require(shards and shards <= files.keys(), "unverified shards")
    require({p.name for p in snapshot.glob("*.safetensors")} == shards, "unexpected local weight files")
    require("DeepseekV41ForCausalLM" in json.loads((snapshot / "config.json").read_text())["architectures"],
            "unexpected architecture")
    print("Verified", snapshot, len(shards), "shards")


def download(offline=False):
    snapshot = HUB / ("models--" + REPO.replace("/", "--")) / "snapshots" / REVISION
    models = ROOT / "models"
    models.mkdir(exist_ok=True)
    record = models / (MODEL + ".json")
    if offline:
        verify_snapshot(snapshot, json.loads(record.read_text()))
        return
    from huggingface_hub import HfApi, snapshot_download
    endpoint = "https://huggingface.co"
    info = HfApi(endpoint=endpoint).model_info(REPO, revision=REVISION, files_metadata=True)
    require(info.sha == REVISION and info.id == REPO, "unexpected repository or revision")
    files = {f.rfilename: dict(size=f.size, lfs=bool(f.lfs), digest=f.lfs.sha256 if f.lfs else f.blob_id)
             for f in info.siblings}
    manifest = dict(repo=REPO, revision=REVISION, files=files)
    if not record.exists():
        require(shutil.disk_usage(ROOT).free > 550 * GIB, "allow 550 GiB for first download")
    path = snapshot_download(repo_id=REPO, revision=REVISION, cache_dir=HUB, endpoint=endpoint)
    require(Path(path) == snapshot, "unexpected cache path")
    verify_snapshot(snapshot, manifest)
    link = models / MODEL
    if not link.is_symlink():
        link.symlink_to(snapshot, target_is_directory=True)
    require(link.resolve() == snapshot.resolve(), "model link points elsewhere")
    tmp = record.with_suffix(".tmp")
    tmp.write_text(json.dumps(manifest, indent=2) + "\n")
    tmp.replace(record)


def run_cli(mode, argv):
    r = recipe(mode, ROOT / "src")
    from ignition.cli import main
    roots = (("hyperflare_86kd", UP / "hyperflare_86kd"),
             ("hyperflare_recipes", ROOT / "src" / mode / "hyperflare_recipes"))
    return main(argv, recipes=(r,), prog="ignition-1214", source_roots=roots)


def export(mode):
    out = core(mode)
    out.parent.mkdir(exist_ok=True)
    require(not out.exists() and not out.with_suffix(".json").exists(), "archive old artifact first")
    require(shutil.disk_usage(ROOT).free >= 1600 * GIB, "need 1600 GiB free after weights")
    instances = plan(mode, *inventory(), settings.load())
    sp.run([FLARE, "doctor"], check=True)
    sp.run([sys.executable, FILE.with_name("runtime.py"), "peers", mode], check=True)
    os.environ.update(HF_HUB_OFFLINE="1", HYPERFLARE_DISABLE_FUSED_MHC_ONESHOT="0" if mode == "tp8" else "1",
                      B12X_SM120_CONSUMER_PDL="1", B12X_MHC_PDL="1", B12X_SM120_DSMEM_SPLIT="1",
                      B12X_TC_GEMV_DSMEM_SPLIT="1")
    cli = [sys.executable, "-u", str(FILE), "_cli", mode]
    args = export_args(mode, instances[0].gpus)
    entries = []
    with sp.Popen(cli + args, stdout=sp.PIPE, text=True) as proc:
        for line in proc.stdout:
            print(line, end="", flush=True)
            if line.startswith("Exported cache entry: "):
                entries.append(Path(line.split(": ", 1)[1].strip()).resolve())
        require(proc.wait() == 0, "Ignition export failed")
    require(len(entries) == 1 and entries[0].exists()
            and entries[0].is_relative_to((ROOT / ".cache/flare/cores").resolve()),
            "expected exactly one local cache entry; inspect export output")
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        packed = Path(tmp) / out.name
        sp.run(cli + ["convert", str(entries[0]), "--form", "packed", "--output", str(packed)], check=True)
        require(packed.is_file() and packed.stat().st_size > 400 * GIB, "missing or undersized core")
        receipt = dict(model=MODEL, revision=REVISION, mode=mode, args=args, engine=ENGINE,
                       recipes=RECIPES, flash=FLASH, upstream=PIN, sha256=sha(packed),
                       bytes=packed.stat().st_size, mtime_ns=packed.stat().st_mtime_ns)
        packed.rename(out)
        out.with_suffix(".json").write_text(json.dumps(receipt, indent=2) + "\n")
        print("Core ready:", out, receipt["sha256"])


if __name__ == "__main__":
    if sys.argv[1:2] == ["_cli"]:
        raise SystemExit(run_cli(sys.argv[2], sys.argv[3:]))
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["validate", "download", "export", "verify"])
    ap.add_argument("mode", nargs="?", choices=PORTS)
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--src", type=Path, default=ROOT / "src", help="offline validation only")
    a = ap.parse_args()
    if a.action != "download" and not a.mode:
        ap.error("mode required")
    if a.action == "validate":
        validate(a.mode, a.src)
    else:
        require(Path.home() == ROOT and os.geteuid() != 0, "run as hf with HOME=/srv/hf/data")
        with lock():
            if a.action == "verify":
                from runtime import artifact
                artifact(a.mode)
                require(sha(core(a.mode)) == json.loads(core(a.mode).with_suffix(".json").read_text())["sha256"],
                        "core digest mismatch")
                print("Core SHA-256 OK")
            else:
                download(a.offline)
                if a.action == "export":
                    export(a.mode)
