# ---
# jupyter:
#   kernelspec:
#     display_name: Python 3
#     language: python
#     name: python3
# ---

# %% [markdown]
# # Dropping a local registration
#
# Removing what this machine holds ABOUT a box, as opposed to the box itself.
# Nothing here touches the remote, a checkout, or `sync_backups` (which is human
# recovery storage). For deleting a box, see `cmds._delete_box`.

# %%
#|default_exp _local_registration

# %%
#|hide
from nblite import nbl_export, show_doc; nbl_export();

# %%
#|export
from pathlib import Path
import glob
import shutil

import boxyard.config
from boxyard._models import BoxMeta, BoxPart

# %%
#|export
def remove_registration_dirs(config: boxyard.config.Config, box_meta: BoxMeta) -> None:
    """
    Remove the local state keyed by a box's INDEX NAME: sync records,
    skip-check records and the registration directory.

    The registration goes last, so an interruption leaves a box that is still
    registered, and the next pass finishes the job.
    """
    from boxyard._sync_policy import check_record_path

    for path in (
        box_meta.get_local_sync_record_path(config, BoxPart.DATA).parent,
        check_record_path(config, box_meta.index_name, BoxPart.DATA).parent,
        box_meta.get_local_path(config),
    ):
        if path.is_dir():
            shutil.rmtree(path)

# %%
#|export
def find_checkout_entries(config: boxyard.config.Config, box_id: str) -> list[Path]:
    """
    Everything on disk for a box id under any AVAILABLE checkout root.

    Matched on the id rather than the index name, so a directory still carrying
    the name from before a rename is found too.
    """
    from boxyard._checkout import get_checkout_root_status

    found: list[Path] = []
    for name in config.configured_checkout_roots:
        root = get_checkout_root_status(config, name)
        if root.available and root.path.is_dir():
            found += [p for p in root.path.iterdir() if p.name.startswith(f"{box_id}__")]
    return sorted(found)

# %%
#|export
async def drop_tombstoned_registration(
    config: boxyard.config.Config,
    storage_location: str,
    box_index_name: str,
    verbose: bool = False,
) -> bool:
    """
    Drop the registration of a box that another machine has deleted, unless this
    machine may still hold files for it.

    The caller has established that the box id is tombstoned and that the remote
    holds no boxmeta for it. Whether files exist here is decided in this
    function, under the box's sync lock, so a concurrent `include` is not undone.

    Returns:
        True if the registration was dropped.
    """
    from boxyard._checkout import (
        LocalCheckoutState,
        delete_placement,
        get_box_checkout_status,
    )
    from boxyard._remote_index import remove_from_remote_index_cache
    from boxyard._utils.locking import (
        BoxyardLockManager,
        LockAcquisitionError,
        async_box_sync_lock,
    )

    lock_manager = BoxyardLockManager(config.boxyard_data_path)
    try:
        # One attempt, no waiting: this runs unattended every few minutes, and a
        # box that is busy now can be dropped by the next pass.
        async with async_box_sync_lock(lock_manager, box_index_name, timeout=0):
            if not (config.local_store_path / storage_location / box_index_name).is_dir():
                return False  # Another process removed it since the listing.

            box_meta = BoxMeta.load(config, storage_location, box_index_name)
            checkout = get_box_checkout_status(config, box_meta)
            on_disk = find_checkout_entries(config, box_meta.box_id)
            if checkout.state != LocalCheckoutState.EXCLUDED or on_disk:
                paths = ", ".join(f"'{p}'" for p in on_disk or [checkout.local_path])
                print(
                    f"WARNING: '{box_index_name}' was deleted on another machine, but "
                    f"its checkout here reads '{checkout.state.value}' at {paths}, so "
                    f"its registration is kept: any files there may be the only "
                    f"remaining copy. Save what you need, then run "
                    f"`boxyard delete -r '{box_index_name}'`."
                )
                return False

            remove_registration_dirs(config, box_meta)

            # These two are keyed by box id, so they also belong to any other
            # registration of the same id. They go with the last one.
            if not any(
                config.local_store_path.glob(f"*/{glob.escape(box_meta.box_id)}__*")
            ):
                remove_from_remote_index_cache(
                    config, storage_location, box_meta.box_id
                )
                delete_placement(config, box_meta.box_id)

            # Only the file: a process waiting for this lock re-opens it by path
            # on each attempt and needs the directory to be there.
            lock_manager.box_sync_lock_path(box_index_name).unlink(missing_ok=True)
    except LockAcquisitionError:
        print(
            f"'{box_index_name}' was deleted on another machine, but another boxyard "
            f"operation holds its lock here. Keeping its registration for now."
        )
        return False

    if verbose:
        print(
            f"Dropped registration '{box_index_name}': the box was deleted on another "
            f"machine (tombstoned on '{storage_location}'), and this machine has no "
            f"files for it."
        )
    return True
