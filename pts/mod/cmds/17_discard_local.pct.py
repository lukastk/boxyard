# ---
# jupyter:
#   kernelspec:
#     display_name: .venv
#     language: python
#     name: python3
# ---

# %% [markdown]
# # _discard_local
#
# `boxyard discard-local` — the second way out of `WRITE_DENIED`: throw away
# this machine's local changes to a box and take the owner's copy instead.
#
# The first way out is `boxyard claim --steal`. A refusal with only one escape
# is a refusal people work around, so both are always named together.
#
# **The discarded work is not destroyed.** The force-pull runs with
# `delete_backup=False`, so everything it overwrote survives under
# `local_sync_backups_path`, and this command PRINTS that path. A command whose
# entire job is to throw work away has to be able to say where it went.

# %%
#|default_exp cmds._discard_local
#|export_as_func true

# %%
#|hide
from nblite import nbl_export, show_doc; nbl_export();

# %%
#|top_export
import shutil
from pathlib import Path

from ulid import ULID

from boxyard import const
from boxyard._enums import StorageFormat
from boxyard._models import BoxMeta, BoxPart, get_boxyard_meta
from boxyard._remote_index import find_remote_box_by_id
from boxyard._utils.locking import (
    BOX_SYNC_LOCK_TIMEOUT,
    BoxyardLockManager,
    acquire_lock_async,
)
from boxyard._utils.sync_helper import SyncDirection, SyncSetting, sync_helper
from boxyard.config import get_config, StorageType

# %%
#|set_func_signature
async def discard_local(
    config_path: Path,
    box_index_name: str,
    verbose: bool = True,
    show_rclone_progress: bool = False,
) -> Path:
    """
    Replace this machine's copy of a box's DATA with the remote's.

    Args:
        config_path: Path to the boxyard config file.
        box_index_name: Index name of the box.
        verbose: Print what happened, including where the discarded work went.
        show_rclone_progress: Show rclone progress during the pull.

    Returns:
        The directory holding what was overwritten.
    """
    ...

# %% [markdown]
# Set up testing args

# %%
from tests.integration.conftest import create_boxyards
from boxyard.cmds import new_box, sync_box

remote_name, remote_rclone_path, config, config_path, data_path = create_boxyards()
box_index_name = new_box(
    config_path=config_path, box_name="discard-me", storage_location=remote_name
)
await sync_box(config_path=config_path, box_index_name=box_index_name)
verbose = True
show_rclone_progress = False

# %% [markdown]
# # Function body

# %%
#|export
config = get_config(config_path)

boxyard_meta = get_boxyard_meta(config)
if box_index_name not in boxyard_meta.by_index_name:
    raise ValueError(f"Box '{box_index_name}' not found.")

box_meta = boxyard_meta.by_index_name[box_index_name]

if box_meta.get_storage_location_config(config).storage_type == StorageType.LOCAL:
    raise ValueError(
        f"Box '{box_index_name}' is in local storage location "
        f"'{box_meta.storage_location}'; there is no remote copy to take."
    )

from boxyard._checkout import get_box_checkout_status, LocalCheckoutState, CheckoutRootUnavailable

_checkout = get_box_checkout_status(config, box_meta)
if _checkout.state == LocalCheckoutState.UNAVAILABLE:
    raise CheckoutRootUnavailable(
        f"Cannot discard '{box_index_name}': checkout root "
        f"'{_checkout.checkout_root}' is unavailable."
    )
if _checkout.state != LocalCheckoutState.INCLUDED:
    raise ValueError(
        f"Box '{box_index_name}' checkout state is {_checkout.state.value}; there is "
        "no complete local checkout whose changes can be discarded."
    )

# %% [markdown]
# ## Force-pull DATA, keeping what it overwrites

# %%
#|export
_remote_index_name = await find_remote_box_by_id(
    config, box_meta.storage_location, box_meta.box_id
)
if _remote_index_name is None:
    _remote_index_name = box_index_name

_sl_config = box_meta.get_storage_location_config(config)
_remote_base = (
    _sl_config.store_path / const.REMOTE_BOXES_REL_PATH / _remote_index_name
)

_conf_path = box_meta.get_local_part_path(config, BoxPart.CONF)
_include_path = _conf_path / const.RCLONE_INCLUDE_FILENAME
_exclude_path = _conf_path / const.RCLONE_EXCLUDE_FILENAME
_filters_path = _conf_path / const.RCLONE_FILTERS_FILENAME
_include_path = _include_path if _include_path.exists() else None
_exclude_path = (
    _exclude_path if _exclude_path.exists() else config.default_rclone_exclude_path
)
_filters_path = _filters_path if _filters_path.exists() else None

_lock_manager = BoxyardLockManager(config.boxyard_data_path)
_lock_path = _lock_manager.box_sync_lock_path(box_index_name)
_lock_manager._ensure_lock_dir(_lock_path)
_sync_lock = __import__("filelock").FileLock(_lock_path, timeout=0)
await acquire_lock_async(
    _sync_lock, f"box sync ({box_index_name})", _lock_path, BOX_SYNC_LOCK_TIMEOUT
)
try:
    # ---- restic-backed boxes take the repository, not the plain tree -------
    #
    # The plain path below force-pulls `boxes/<box>/data/`, which a converted
    # box does not have: conversion purges it. `discard-local` is the command a
    # person reaches for when a box is already in a bad state, so it failing
    # with "directory not found" is the worst possible time -- it was one of the
    # commands that left a machine with no way out.
    #
    # The promise is the same in both paths: what is thrown away must remain
    # recoverable, so the local tree is COPIED ASIDE before the restore, exactly
    # as `sync_helper` does with `delete_backup=False`.
    if box_meta.storage_format is StorageFormat.RESTIC:
        from boxyard._restic_sync import repo_for_box
        from boxyard._restic import (
            read_pointer,
            require_restic_available,
            pull as _restic_pull,
            write_state as _restic_write_state,
            count_tracked_files as _restic_count,
            restic_excludes_from_rclone_file,
        )

        require_restic_available(config, f"discard local changes to '{box_index_name}'")

        _repo = repo_for_box(config, box_meta, _remote_index_name)
        _pointer = await read_pointer(
            config.rclone_config_path, box_meta.storage_location,
            _sl_config.store_path, _remote_index_name,
        )
        if _pointer is None:
            raise ValueError(
                f"Box '{box_index_name}' is a restic box with no data.snapshot "
                f"pointer, so there is no remote version to take. Finish the "
                f"conversion with `boxyard convert -r '{box_index_name}'` first."
            )

        _data_path = box_meta.get_local_part_path(config, BoxPart.DATA)
        # The same layout `sync_helper` uses for `delete_backup=False`:
        # `<local_sync_backups_path>/<ulid>/`, so one place holds everything
        # this machine has ever had overwritten, however it was overwritten.
        _backup_dir = config.local_sync_backups_path / str(ULID())
        _backup_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(_data_path, _backup_dir, symlinks=True)

        _restic_excludes = restic_excludes_from_rclone_file(_exclude_path)
        # The excludes ride along so the restore's `--delete` cannot touch
        # excluded local content: discarding this machine's WORK must not also
        # delete its `.venv/` -- content the snapshot never carried and the
        # backup above is not the only copy of. Same contract as the plain
        # branch below, where rclone retains excluded destination files.
        await _restic_pull(
            _repo, _data_path,
            target_snapshot=_pointer["snapshot"], base_snapshot=None,
            excludes=_restic_excludes,
        )
        _restic_write_state(
            config.boxyard_data_path, box_index_name, _pointer["snapshot"],
            files=await _restic_count(
                _repo, _data_path,
                excludes=_restic_excludes,
                box_index_name=box_index_name,
            ),
        )
    else:
        await sync_helper(
            rclone_config_path=config.rclone_config_path,
            sync_direction=SyncDirection.PULL,
            sync_setting=SyncSetting.FORCE,
            local_path=box_meta.get_local_part_path(config, BoxPart.DATA),
            local_sync_record_path=box_meta.get_local_sync_record_path(config, BoxPart.DATA),
            remote=box_meta.storage_location,
            remote_path=_remote_base / const.BOX_DATA_REL_PATH,
            remote_sync_record_path=(
                _sl_config.store_path
                / const.SYNC_RECORDS_REL_PATH
                / _remote_index_name
                / f"{BoxPart.DATA.value}.rec"
            ),
            local_sync_backups_path=config.local_sync_backups_path,
            remote_sync_backups_path=_sl_config.store_path / const.REMOTE_BACKUP_REL_PATH,
            include_path=_include_path,
            exclude_path=_exclude_path,
            filters_path=_filters_path,
            # The point of the command: what is thrown away must be recoverable.
            delete_backup=False,
            verbose=False,
            show_rclone_progress=show_rclone_progress,
            preserve_exec_perms=True,
        )
finally:
    _sync_lock.release()

# %% [markdown]
# Publish this machine's checkout manifest, so other machines see the change
# on their next read instead of after this machine's next pass. The placement
# rarely changes here, but the checkout is rebuilt, so the manifest is
# re-checked. A failed
# publish only warns: the command itself has succeeded.

# %%
#|export
from boxyard._checkout_manifest import publish_after_command

publish_after_command(config.config_path, box_meta.storage_location)

# %%
#|export
backups_path = config.local_sync_backups_path

if verbose:
    print(
        f"Discarded this machine's local changes to '{box_index_name}' and took "
        f"the remote copy.\n"
        f"What was overwritten is under '{backups_path}' — nothing was deleted "
        f"outright. Look there before assuming the work is gone."
    )

# %%
#|func_return
backups_path
