# ---
# jupyter:
#   kernelspec:
#     display_name: Python 3
#     language: python
#     name: python3
# ---

# %% [markdown]
# # Checkout manifests: where every machine has each box
#
# Placement records (`_checkout`) are machine-local on purpose, so on its own a
# machine knows only its own checkouts. To give `boxyard list` a fleet-wide
# view, each machine publishes a manifest of its checkouts to every rclone
# storage location it uses:
#
# ```
# {store_path}/machines/{machine_name}.json
# ```
#
# One file per machine per storage location, covering that location's boxes.
# Only the machine a manifest names ever writes it, so there is nothing to
# merge and no write-ownership gate: a machine may list a box another machine
# owns. Checkouts are deliberately NOT recorded in the shared `boxmeta.toml`.
# They change on every `include`, `exclude`, `relocate`, `new` and `rename`,
# from any machine, and in boxmeta each of those would be a concurrent META
# edit, the case META divergence already makes painful.
#
# **Writing.** A machine publishes after every command that changes a
# placement here, and on every `sync-missing-meta` pass as a repair path. The
# snapshot is built and uploaded under one per-machine lock, so two concurrent
# commands cannot publish an older snapshot over a newer one. A publish
# uploads only when the `boxes` list differs from this machine's copy in the
# local cache, so an idle pass costs no write. A failed publish never undoes
# the command that triggered it: it prints a warning, doctor's
# `checkout-manifest` check reports the mismatch, and the next pass repairs it.
# With no `machine_name` configured nothing is published.
#
# **Reading.** `sync-missing-meta` mirrors each storage location's `machines/`
# directory into `{boxyard_data_path}/machine_manifests/{storage_location}/`
# with one `rclone sync`. `boxyard list` reads that cache. This machine's own
# entry always comes from its live placement records, never from the cache.
# Other machines' entries are as fresh as their last publish, which is why
# each carries `published_at_utc`: a manifest says where a machine HAD a box
# when it last published, not that the path exists right now.

# %%
#|default_exp _checkout_manifest

# %%
#|hide
from nblite import nbl_export, show_doc; nbl_export();

# %%
#|export
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
import json
import subprocess
import sys
import tempfile

from filelock import FileLock, Timeout
from pydantic import ValidationError

from boxyard import const
from boxyard.config import Config, StorageType
from boxyard._models import BoxMeta

# %% [markdown]
# ## The manifest format

# %%
#|export
MANIFEST_SCHEMA_VERSION = 1
PUBLISH_LOCK_TIMEOUT = 120.0
RCLONE_MANIFEST_TIMEOUT = 300.0


class ManifestEntry(const.StrictModel):
    """One box this machine has checked out, at its authoritative root."""

    box_id: str
    index_name: str
    checkout_root: str
    local_path: str
    state: Literal["included", "relocating"]
    root_available: bool


class CheckoutManifest(const.StrictModel):
    """`{store_path}/machines/{machine_name}.json`: one machine's checkouts."""

    schema_version: int = MANIFEST_SCHEMA_VERSION
    machine_name: str
    published_at_utc: datetime
    boxes: list[ManifestEntry]


class CheckoutManifestError(RuntimeError):
    """A manifest could not be published or fetched. Never undoes a command."""

# %% [markdown]
# ## Paths

# %%
#|export
def remote_manifests_dir(config: Config, storage_location: str) -> str:
    store_path = config.storage_locations[storage_location].store_path
    return (store_path / const.REMOTE_MACHINES_REL_PATH).as_posix()


def remote_manifest_path(config: Config, storage_location: str, machine_name: str) -> str:
    return f"{remote_manifests_dir(config, storage_location)}/{machine_name}.json"


def cached_manifests_dir(config: Config, storage_location: str) -> Path:
    return config.machine_manifests_path / storage_location


def cached_manifest_path(config: Config, storage_location: str, machine_name: str) -> Path:
    return cached_manifests_dir(config, storage_location) / f"{machine_name}.json"


def publish_lock_path(config: Config) -> Path:
    return config.boxyard_data_path / "locks" / "checkout_manifest.lock"


def manifest_storage_locations(config: Config) -> list[str]:
    """Storage locations that carry manifests: every rclone one.

    A LOCAL storage location lives on this machine only, so no other machine
    could read a manifest published there.
    """
    return sorted(
        name
        for name, sl in config.storage_locations.items()
        if sl.storage_type == StorageType.RCLONE
    )

# %% [markdown]
# ## Building this machine's snapshot
#
# Built from the same placement records `boxyard list` reads, so the published
# manifest and this machine's live entry in `list` always agree. Included and
# relocating boxes are listed at their authoritative root, including those on
# a guarded root that is not mounted (`root_available: false`). Excluded boxes
# are left out. So is a box whose recorded checkout is missing, or whose
# placement names a checkout root that is not configured; for those the
# snapshot carries a warning, because the machine believes it has the box and
# cannot show where.

# %%
#|export
def checkout_entry(
    config: Config,
    box_meta: BoxMeta,
    root_status_cache: dict | None = None,
) -> tuple[ManifestEntry | None, str | None]:
    """This machine's manifest entry for one box, and a warning if it has none
    but should.

    Returns `(entry, None)` for a box checked out here, `(None, None)` for an
    excluded one, and `(None, warning)` for a box the placement says is here
    that cannot be listed.
    """
    from boxyard._checkout import (
        PlacementState,
        get_checkout_root_status,
        load_placement,
    )

    placement = load_placement(config, box_meta)
    if placement.state == PlacementState.EXCLUDED:
        return None, None
    root_name = placement.authoritative_root
    root = config.configured_checkout_roots.get(root_name)
    if root is None:
        return None, (
            f"'{box_meta.index_name}' is placed in checkout root '{root_name}', "
            f"which is not configured here, so it is left out of the checkout manifest"
        )
    if root_status_cache is None:
        root_status_cache = {}
    if root_name not in root_status_cache:
        root_status_cache[root_name] = get_checkout_root_status(config, root_name)
    root_status = root_status_cache[root_name]
    path = root.path / box_meta.index_name
    if root_status.available and not path.is_dir():
        return None, (
            f"'{box_meta.index_name}' is recorded as {placement.state.value} in "
            f"checkout root '{root_name}', but '{path}' does not exist, so it is "
            f"left out of the checkout manifest. See `boxyard doctor` "
            f"(checkout-placement)."
        )
    return ManifestEntry(
        box_id=box_meta.box_id,
        index_name=box_meta.index_name,
        checkout_root=root_name,
        local_path=path.as_posix(),
        state=placement.state.value,
        root_available=root_status.available,
    ), None


def registered_box_metas(config: Config, storage_location: str) -> list[BoxMeta]:
    """Every box registered here for `storage_location`, read from disk.

    From disk rather than the `boxyard_meta.json` cache: the commands that
    publish have just changed the registrations, and the cache may lag them.
    """
    sl_dir = config.local_store_path / storage_location
    if not sl_dir.is_dir():
        return []
    return [
        BoxMeta.load(config, storage_location, entry.name)
        for entry in sorted(sl_dir.iterdir(), key=lambda p: p.name)
        if (entry / const.BOX_METAFILE_REL_PATH).is_file()
    ]


def build_entries(config: Config, storage_location: str) -> tuple[list[ManifestEntry], list[str]]:
    """This machine's checkouts for one storage location, sorted by box id,
    plus the warnings for boxes that should be listed and cannot be."""
    cache: dict = {}
    entries: list[ManifestEntry] = []
    warnings: list[str] = []
    for box_meta in registered_box_metas(config, storage_location):
        entry, warning = checkout_entry(config, box_meta, cache)
        if entry is not None:
            entries.append(entry)
        if warning is not None:
            warnings.append(warning)
    entries.sort(key=lambda e: (e.box_id, e.index_name))
    return entries, warnings

# %% [markdown]
# ## Reading the local cache

# %%
#|export
def _entries_payload(entries: list[ManifestEntry]) -> list[dict]:
    return [e.model_dump(mode="json") for e in entries]


def load_cached_manifest(path: Path) -> CheckoutManifest:
    """Parse one cached manifest. Raises if it is unreadable or malformed."""
    manifest = CheckoutManifest.model_validate_json(path.read_text(encoding="utf-8"))
    if manifest.schema_version != MANIFEST_SCHEMA_VERSION:
        raise ValueError(
            f"schema_version {manifest.schema_version} is not supported by this "
            f"boxyard (expected {MANIFEST_SCHEMA_VERSION}); upgrade boxyard"
        )
    if manifest.machine_name != path.stem:
        raise ValueError(
            f"it names machine '{manifest.machine_name}' but is stored as '{path.name}'"
        )
    return manifest


def own_cached_entries(config: Config, storage_location: str) -> list[dict] | None:
    """`boxes` of this machine's manifest as last published or fetched, or
    None if there is no usable copy."""
    path = cached_manifest_path(config, storage_location, config.machine_name)
    if not path.is_file():
        return None
    try:
        return _entries_payload(load_cached_manifest(path).boxes)
    except (OSError, ValueError, ValidationError):
        return None


def cached_machine_names(config: Config, storage_location: str) -> list[str]:
    directory = cached_manifests_dir(config, storage_location)
    if not directory.is_dir():
        return []
    return sorted(p.stem for p in directory.glob("*.json") if p.is_file())


def read_other_checkouts(
    config: Config,
    warn=None,
) -> dict[tuple[str, str], list[dict]]:
    """Other machines' checkouts from the local cache, keyed by
    `(storage_location, box_id)`.

    Ignores this machine's own manifest (its entry comes from live placement
    records), manifests from machines outside `known_machines` when that is
    set, and manifests that do not parse (each reported through `warn`).
    Entries for ids not in the catalog are the caller's to drop: it is the one
    that knows the catalog.
    """
    known = set(config.known_machines) if config.known_machines is not None else None
    result: dict[tuple[str, str], list[dict]] = {}
    for sl_name in manifest_storage_locations(config):
        for machine in cached_machine_names(config, sl_name):
            if machine == config.machine_name:
                continue
            if known is not None and machine not in known:
                continue
            path = cached_manifest_path(config, sl_name, machine)
            try:
                manifest = load_cached_manifest(path)
            except (OSError, ValueError, ValidationError) as e:
                if warn is not None:
                    warn(f"Ignoring checkout manifest '{path}': {e}")
                continue
            published = manifest.published_at_utc.astimezone(timezone.utc)
            for entry in manifest.boxes:
                result.setdefault((sl_name, entry.box_id), []).append({
                    "machine": machine,
                    "local_path": entry.local_path,
                    "checkout_root": entry.checkout_root,
                    "state": entry.state,
                    "root_available": entry.root_available,
                    "published_at_utc": published.isoformat().replace("+00:00", "Z"),
                })
    return result


def live_checkout(config: Config, box_meta: BoxMeta, root_status_cache: dict | None = None) -> dict | None:
    """This machine's entry for `boxyard list`, from its live placement."""
    if config.machine_name is None:
        return None
    entry, _ = checkout_entry(config, box_meta, root_status_cache)
    if entry is None:
        return None
    return {
        "machine": config.machine_name,
        "local_path": entry.local_path,
        "checkout_root": entry.checkout_root,
        "state": entry.state,
        "root_available": entry.root_available,
        # Read live, so it was never published: there is no publish time.
        "published_at_utc": None,
    }

# %% [markdown]
# ## rclone
#
# Called synchronously: publishing runs at the end of commands, some of which
# (`new`, `relocate`) are synchronous and are themselves called from inside
# running event loops, where `asyncio.run` is not allowed.

# %%
#|export
def _rclone(config: Config, *args: str) -> subprocess.CompletedProcess:
    from boxyard._utils.rclone import get_rclone_binary

    cmd = [get_rclone_binary(), "--config", str(config.rclone_config_path), *args]
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=RCLONE_MANIFEST_TIMEOUT
        )
    except subprocess.TimeoutExpired as e:
        raise CheckoutManifestError(
            f"`{' '.join(cmd)}` timed out after {RCLONE_MANIFEST_TIMEOUT:.0f}s"
        ) from e


def _rclone_error(proc: subprocess.CompletedProcess) -> str:
    text = (proc.stderr or proc.stdout or "").strip()
    return text.splitlines()[-1] if text else f"rclone exited {proc.returncode}"


def _atomic_write_text(path: Path, text: str) -> None:
    from boxyard._checkout import _atomic_json_write

    _atomic_json_write(path, json.loads(text))


def fetch_manifests(config: Config, storage_location: str) -> None:
    """Mirror `{store_path}/machines/` into the local cache with one
    `rclone sync`. Raises `CheckoutManifestError` if the remote cannot be read.

    A missing `machines/` directory means no machine has published yet, and
    empties the cache. The caller must hold the publish lock: the sync deletes
    cached files the remote does not have, including this machine's own copy.
    """
    directory = cached_manifests_dir(config, storage_location)
    directory.mkdir(parents=True, exist_ok=True)
    source = f"{storage_location}:{remote_manifests_dir(config, storage_location)}"
    proc = _rclone(
        config, "sync", source, str(directory), "--include", "/*.json",
    )
    if proc.returncode == 0:
        return
    if proc.returncode == 3:  # rclone: directory not found
        probe = _rclone(
            config, "lsjson", "--dirs-only", "--max-depth", "1",
            f"{storage_location}:{config.storage_locations[storage_location].store_path.as_posix()}",
        )
        if probe.returncode in (0, 3):
            for path in directory.glob("*.json"):
                path.unlink()
            return
        proc = probe
    raise CheckoutManifestError(
        f"could not fetch checkout manifests from '{source}': {_rclone_error(proc)}"
    )


def _upload_manifest(config: Config, storage_location: str, manifest: CheckoutManifest) -> None:
    text = manifest.model_dump_json(indent=2) + "\n"
    with tempfile.TemporaryDirectory(prefix="boxyard-manifest-") as tmp:
        local = Path(tmp) / f"{manifest.machine_name}.json"
        local.write_text(text, encoding="utf-8")
        destination = (
            f"{storage_location}:"
            f"{remote_manifest_path(config, storage_location, manifest.machine_name)}"
        )
        # rclone uploads to a temporary name and renames it into place on
        # backends that can rename (sftp, local), so a reader never sees half
        # a manifest.
        proc = _rclone(config, "copyto", str(local), destination)
        if proc.returncode != 0:
            raise CheckoutManifestError(
                f"could not upload checkout manifest to '{destination}': {_rclone_error(proc)}"
            )
    _atomic_write_text(
        cached_manifest_path(config, storage_location, manifest.machine_name), text
    )

# %% [markdown]
# ## Publishing

# %%
#|export
def publish_checkout_manifests(
    config: Config,
    storage_locations: list[str] | None = None,
    *,
    fetch: bool = False,
    verbose: bool = False,
) -> list[str]:
    """Publish this machine's checkout manifest to each storage location.

    `storage_locations` defaults to every rclone storage location; LOCAL ones
    are always skipped. With `fetch`, first mirror each location's `machines/`
    directory into the local cache (what a `sync-missing-meta` pass does), so
    a manifest deleted or damaged on the remote is noticed and replaced.

    Never raises for a remote failure: the command that triggered the publish
    has already succeeded. Each failure is printed as a warning naming the
    storage location and the rclone error, and returned. Returns an empty list
    when everything was published or already current.

    With no `machine_name` configured nothing is published, but `fetch` still
    mirrors the other machines' manifests: reading needs no name.
    """
    if config.machine_name is None and not fetch:
        return []
    targets = manifest_storage_locations(config)
    if storage_locations is not None:
        targets = [sl for sl in targets if sl in storage_locations]
    failures: list[str] = []

    def _fail(message: str) -> None:
        failures.append(message)
        print(f"WARNING: {message}", file=sys.stderr)

    lock_path = publish_lock_path(config)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        lock = FileLock(lock_path, timeout=PUBLISH_LOCK_TIMEOUT)
        lock.acquire()
    except Timeout:
        _fail(
            f"Checkout manifest not published: another boxyard process held "
            f"'{lock_path}' for {PUBLISH_LOCK_TIMEOUT:.0f}s. The next "
            f"`boxyard sync-missing-meta` publishes it."
        )
        return failures
    try:
        for sl_name in targets:
            if fetch:
                try:
                    fetch_manifests(config, sl_name)
                except CheckoutManifestError as e:
                    _fail(f"Storage location '{sl_name}': {e}")
                    continue
            if config.machine_name is None:
                continue
            entries, warnings = build_entries(config, sl_name)
            for warning in warnings:
                print(f"WARNING: {warning}", file=sys.stderr)
            if own_cached_entries(config, sl_name) == _entries_payload(entries):
                continue
            manifest = CheckoutManifest(
                machine_name=config.machine_name,
                published_at_utc=datetime.now(timezone.utc),
                boxes=entries,
            )
            try:
                _upload_manifest(config, sl_name, manifest)
            except (CheckoutManifestError, OSError) as e:
                _fail(
                    f"Checkout manifest for '{config.machine_name}' not published "
                    f"to storage location '{sl_name}': {e}. Other machines will "
                    f"not see this machine's checkout changes until "
                    f"`boxyard sync-missing-meta` publishes it."
                )
                continue
            if verbose:
                print(
                    f"Published checkout manifest for '{config.machine_name}' to "
                    f"'{sl_name}' ({len(entries)} box(es))."
                )
    finally:
        lock.release()
    return failures


def publish_after_command(config_path: Path, storage_location: str | None = None) -> list[str]:
    """Publish at the end of a command that changed a placement here.

    `storage_location` limits the publish to the location of the box the
    command touched; the other locations' manifests cannot have changed.
    """
    from boxyard.config import get_config

    config = get_config(config_path)
    return publish_checkout_manifests(
        config, None if storage_location is None else [storage_location]
    )
