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

from admin import settings
from llm.deepseek1214.runtime import (ROOT, FLARE, GIB, MODEL, REVISION, PORTS, configured_core, gpu_visibility,
                     artifact, export_args, lock, live_plan, require)
from llm.deepseek1214 import sources
from llm.deepseek1214.sources import UP, ENGINE, FLASH, RECIPES, PIN

REPO = "deepseek-ai/" + MODEL
ALIAS = MODEL.lower()
HUB = ROOT / ".cache/huggingface/hub"


def recipe(mode, src):
    sys.path[:0] = [str(src / mode), str(src / "engine")]
    from hyperflare_recipes.recipes.deepseek41.recipe import RECIPE
    from hyperflare_86kd.recipe import build_recipe
    from hyperflare_86kd.recipe_tp8 import build_tp8_recipe
    # Both original wrappers assume checkpoints[0]. Select the registered 1214 entry by identity.
    (ckpt,) = [c for c in RECIPE.checkpoints if c.repository == REPO and c.revision == REVISION]
    require(ckpt.alias == ALIAS and ckpt.architecture == "DeepseekV41ForCausalLM", "wrong checkpoint")
    require(int(mode[-1]) in RECIPE.ranks, "Missing native rank table before applying wrapper defaults")
    base = build_recipe() if mode == "tp4" else build_tp8_recipe()
    return replace(base, checkpoints=(replace(ckpt, served_model_name=MODEL),), served_model_name=MODEL)


def validate(mode, src, cfg):
    r = recipe(mode, src)
    from ignition.cli import parse_args
    from ignition.registry import resolve
    from ignition.cli.config import Configuration
    from ignition.cli.preparation import resolve_parameters
    rank = int(mode[-1])
    args = parse_args(export_args(mode, ",".join(map(str, range(rank))), cfg), recipes=(r,))
    selected = resolve(ALIAS, HUB, recipes=(r,))
    require(selected.checkpoint.repository == REPO and selected.checkpoint.revision == REVISION
            and rank in r.ranks and len(r.checkpoints) == 1, "recipe mismatch")
    params = resolve_parameters(selected, args, Configuration.load(None), world_size=rank)
    require(params.max_concurrency == settings.profile(mode, cfg).concurrency, "wrong concurrency")
    require(params.effective_dcp_degree(rank) == (4 if cfg[mode].get("dcp") else 1), "wrong DCP degree")
    require(params.row_shard_prefill and params.row_shard_attention == (rank == 8), "wrong row sharding")
    # Ignition maps the CLI choice "native" to an unset scale encoding.
    require(params.expert_scale_compression.encoding == (None if rank == 8 else "csf"), "wrong scale format")
    # Offline sizing is only a contract check with the documented SM120 fixture.
    # Never substitute these samples for live_plan() or the actual export.
    from ignition import planning
    from ignition.cli.preparation import explicit_flags_from_args
    devices = tuple(planning.Gpu(i, "RTX PRO 6000D", f"sample-{i}", 85500 << 20, 85000 << 20, (12, 0))
                    for i in range(rank))
    plan = planning.plan(r, selected.checkpoint, devices, selected=tuple(range(rank)),
                         parameters=params, explicit_flags=explicit_flags_from_args(args))
    require(plan.fits and plan.world_size == rank and plan.pages > 0, "SM120 fixture rejected")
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


def official_manifest():
    from huggingface_hub import HfApi
    info = HfApi(endpoint="https://huggingface.co").model_info(REPO, revision=REVISION, files_metadata=True)
    require(info.sha == REVISION and info.id == REPO, "unexpected repository or revision")
    files = {f.rfilename: dict(size=f.size, lfs=bool(f.lfs), digest=f.lfs.sha256 if f.lfs else f.blob_id)
             for f in info.siblings}
    return dict(repo=REPO, revision=REVISION, files=files)


def import_snapshot(source, snapshot, manifest):
    # Keep one copy on the model volume. Verify the actual files to be exported
    # before publishing the staging directory, and never overwrite a snapshot.
    require(manifest["revision"] == REVISION and manifest["repo"] == REPO, "wrong snapshot identity")
    files = manifest["files"]
    require({p.name for p in source.glob("*.safetensors")} == {p for p in files if p.endswith(".safetensors")},
            "missing or unexpected weight shards")
    for name in files:
        path = source / name
        require(name and not Path(name).is_absolute() and ".." not in Path(name).parts
                and path.is_file() and path.resolve() == path, "need regular local files inside import directory")
    if snapshot.exists():
        require(all((snapshot / name).is_file() and (snapshot / name).samefile(source / name)
                    for name in files), "existing snapshot differs, inspect it before import")
        verify_snapshot(snapshot, manifest)
        return
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=snapshot.parent) as tmp:
        staged = Path(tmp) / "snapshot"
        for name in files:
            dest = staged / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.link(source / name, dest, follow_symlinks=False)
        verify_snapshot(staged, manifest)
        staged.rename(snapshot)


def download(offline=False, source=None, trusted=None):
    snapshot = HUB / ("models--" + REPO.replace("/", "--")) / "snapshots" / REVISION
    models = ROOT / "models"
    models.mkdir(exist_ok=True)
    record = models / (MODEL + ".json")
    link = models / MODEL
    if offline and source is None:
        require(record.is_file(), "no verified manifest, use --import-dir for manually downloaded files")
        verify_snapshot(snapshot, json.loads(record.read_text()))
        return
    if source is not None:
        source = source.resolve(strict=True)
        require(source.is_dir() and source.is_relative_to(ROOT.resolve()) and not source.is_relative_to(HUB.resolve()),
                "import a regular directory under the model data directory, outside the Hub cache")
    if link.is_symlink():
        require(link.resolve() == snapshot.resolve(), "model link points elsewhere")
    elif link.exists():
        require(source == link.resolve(), "existing model directory, specify --import-dir with this directory")
    if source is not None:
        if trusted or offline:
            manifest_file = trusted or record
            require(manifest_file.is_file(), "offline import requires a trusted pinned --manifest")
            manifest = json.loads(manifest_file.read_text())
        else:
            manifest = official_manifest()
        import_snapshot(source, snapshot, manifest)
    else:
        if not record.exists():
            require(shutil.disk_usage(ROOT).free > 550 * GIB, "allow 550 GiB for first download")
        manifest = official_manifest()
        from huggingface_hub import snapshot_download
        path = snapshot_download(repo_id=REPO, revision=REVISION, cache_dir=HUB, endpoint="https://huggingface.co")
        require(Path(path) == snapshot, "unexpected cache path")
        verify_snapshot(snapshot, manifest)
    if not link.exists() and not link.is_symlink():
        link.symlink_to(snapshot, target_is_directory=True)
    settings.write_json(record, manifest, 0o600)


def run_cli(mode, argv):
    r = recipe(mode, ROOT / "src")
    from ignition.cli import main
    roots = (("hyperflare_86kd", UP / "hyperflare_86kd"),
             ("hyperflare_recipes", ROOT / "src" / mode / "hyperflare_recipes"))
    return main(argv, recipes=(r,), prog="ignition-1214", source_roots=roots)


def export(mode, cfg):
    spec = settings.profile(mode, cfg)
    out = configured_core(mode, cfg)
    out.parent.mkdir(exist_ok=True)
    require(not out.exists() and not out.with_suffix(".json").exists(), "archive old artifact first")
    require(shutil.disk_usage(ROOT).free >= 1600 * GIB, "need 1600 GiB free after weights")
    sources.prepare(ROOT / "src", verify=True)
    validate(mode, ROOT / "src", cfg)
    instances = live_plan(mode, cfg)
    sp.run([FLARE, "doctor"], check=True)
    override = ["--capacity", str(spec.concurrency)] if mode == "tp8" else []
    sp.run([sys.executable, "-B", "-m", "llm.deepseek1214.runtime", "peers", mode, *override], check=True)
    os.environ.update(CUDA_VISIBLE_DEVICES=gpu_visibility(), HF_HUB_OFFLINE="1",
                      HYPERFLARE_DISABLE_FUSED_MHC_ONESHOT="0" if mode == "tp8" else "1",
                      B12X_SM120_CONSUMER_PDL="1", B12X_MHC_PDL="1", B12X_SM120_DSMEM_SPLIT="1",
                      B12X_TC_GEMV_DSMEM_SPLIT="1")
    cli = [sys.executable, "-Bu", "-m", "llm.deepseek1214.prepare", "_cli", mode]
    args = export_args(mode, instances[0].gpus, cfg)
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
                       recipes=RECIPES, flash=FLASH, upstream=PIN, patches=sources.patch_ids(mode),
                       sha256=sha(packed),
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
    ap.add_argument("--import-dir", type=Path)
    ap.add_argument("--manifest", type=Path)
    ap.add_argument("--src", type=Path, default=ROOT / "src", help="offline validation only")
    ap.add_argument("--capacity", type=int, choices=settings.TP8)
    ap.add_argument("--dcp", action=argparse.BooleanOptionalAction)
    a = ap.parse_args()
    if a.dcp is not None and (a.action == "download" or a.mode != "tp4"):
        ap.error("--dcp/--no-dcp only applies to TP4 export, verify and validate")
    if (a.import_dir and a.action != "download") or (a.manifest and not a.import_dir):
        ap.error("--import-dir is for download only, --manifest requires --import-dir")
    if a.capacity is not None and (a.action == "download" or a.mode != "tp8"):
        ap.error("--capacity only applies to TP8 export, verify and validate")
    if a.action != "download" and not a.mode:
        ap.error("mode required")
    if a.action != "download":
        cfg = settings.for_capacity(a.mode, a.capacity, dcp=a.dcp)
    if a.action == "validate":
        validate(a.mode, a.src, cfg)
    else:
        require(Path.home() == ROOT and os.geteuid() != 0, "run as hf with HOME=/src/llm/deepseek1214/data")
        with lock():
            if a.action == "verify":
                artifact(a.mode, cfg)
                path = configured_core(a.mode, cfg)
                require(sha(path) == json.loads(path.with_suffix(".json").read_text())["sha256"],
                        "core digest mismatch")
                print("Core SHA-256 OK")
            else:
                download(a.offline, a.import_dir, a.manifest)
                if a.action == "export":
                    export(a.mode, cfg)
