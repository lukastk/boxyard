# ---
# jupyter:
#   kernelspec:
#     display_name: Python 3
#     language: python
#     name: python3
# ---

# %% [markdown]
# # _include_box

# %%
#|default_exp cmds._include_box
#|export_as_func true

# %%
#|hide
from nblite import nbl_export, show_doc; nbl_export();

# %%
#|top_export
from pathlib import Path
import asyncio

from boxyard.config import get_config
from boxyard._utils.locking import BoxyardLockManager, LockAcquisitionError, BOX_SYNC_LOCK_TIMEOUT, acquire_lock_async

# %%
#|set_func_signature
async def include_box(
    config_path: Path,
    box_index_name: str,
    soft_interruption_enabled: bool = True,
    read_only: bool = False,
    checkout_root: str | None = None,
):
    """
    Bring a box's DATA onto this machine.

    Args:
        config_path: Path to the boxyard config file.
        box_index_name: Index name of the box to include.
        soft_interruption_enabled: Enable soft interruption handling.
        read_only: Suppress the nudge to claim an unowned box. Use when you
            only want to read the box here and do not intend to become its
            writer.
        checkout_root: Explicit machine-local root. If omitted, reuse the
            remembered placement (``default`` for legacy boxes).
    """
    ...

# %% [markdown]
# Set up testing args

# %%
from tests.integration.conftest import create_boxyards

remote_name, remote_rclone_path, config, config_path, data_path = create_boxyards()

# %%
# Args
from boxyard.cmds import new_box

config_path = config_path
box_index_name = new_box(
    config_path=config_path, box_name="test_box", storage_location="my_remote"
)
soft_interruption_enabled = True
read_only = False
checkout_root = None

# %% [markdown]
# # Function body

# %% [markdown]
# Process args

# %%
#|export
config = get_config(config_path)

# %%
from boxyard.cmds import sync_box, exclude_box

# Sync the box
await sync_box(config_path=config_path, box_index_name=box_index_name)
# Remove the box from the local store to test the inclusion
await exclude_box(config_path=config_path, box_index_name=box_index_name)

# %% [markdown]
# Check if box is already included

# %%
#|export
from boxyard._models import get_boxyard_meta

boxyard_meta = get_boxyard_meta(config)

if box_index_name not in boxyard_meta.by_index_name:
    raise ValueError(f"Box '{box_index_name}' does not exist.")

box_meta = boxyard_meta.by_index_name[box_index_name]

if box_meta.check_included(config):
    raise ValueError(f"Box '{box_index_name}' is already included.")

# A restic box cannot be materialised without the binary and the repository
# password, and BOTH must be settled before anything is written or printed.
# `include` used to write a placement record and print "Included box ..." on a
# machine with no restic binary, leaving a state that `sync`, `exclude` and
# `discard-local` all refused in turn.
from boxyard._enums import StorageFormat

if box_meta.storage_format is StorageFormat.RESTIC:
    from boxyard._restic import require_restic_available

    require_restic_available(config, f"include '{box_index_name}'")

from boxyard._checkout import (
    load_placement,
    require_checkout_root,
    set_box_placement,
    PlacementState,
    LocalCheckoutState,
    get_box_checkout_status,
 )

_previous_placement = load_placement(config, box_meta)
_selected_root = checkout_root or _previous_placement.authoritative_root
_root_status = require_checkout_root(config, _selected_root, create=True)
_destination = _root_status.path / box_meta.index_name
_checkout_status = get_box_checkout_status(config, box_meta)
if _destination.exists() and _checkout_status.state == LocalCheckoutState.EXCLUDED:
    raise FileExistsError(
        f"Checkout destination '{_destination}' already exists while the box is recorded as excluded. "
        "Move the duplicate aside or use `boxyard doctor` before including."
    )

# %% [markdown]
# Acquire per-box sync lock and include the box

# %%
#|export
from boxyard.cmds import sync_box
from boxyard._models import BoxPart
from boxyard._utils.sync_helper import SyncSetting, SyncDirection

_lock_manager = BoxyardLockManager(config.boxyard_data_path)
_lock_path = _lock_manager.box_sync_lock_path(box_index_name)
_lock_manager._ensure_lock_dir(_lock_path)
_sync_lock = __import__('filelock').FileLock(_lock_path, timeout=0)
await acquire_lock_async(
    _sync_lock,
    f"box sync ({box_index_name})",
    _lock_path,
    BOX_SYNC_LOCK_TIMEOUT,
)
try:
    require_checkout_root(config, _selected_root, create=True)
    # Placement is authoritative before DATA can be pulled. If the process is
    # interrupted, doctor reports an included-but-missing checkout rather than
    # silently treating the box as excluded or falling back to another root.
    set_box_placement(config, box_meta, _selected_root, PlacementState.INCLUDED)
    # First force sync the data
    await sync_box(
        config_path=config_path,
        box_index_name=box_index_name,
        sync_direction=SyncDirection.PULL,
        sync_setting=SyncSetting.FORCE,
        sync_choices=[BoxPart.DATA],
        soft_interruption_enabled=soft_interruption_enabled,
        _skip_lock=True,
        _allow_missing_checkout=True,
    )

    # Then sync the rest
    await sync_box(
        config_path=config_path,
        box_index_name=box_index_name,
        sync_direction=None,
        sync_setting=SyncSetting.CAREFUL,
        sync_choices=[BoxPart.META, BoxPart.CONF],
        soft_interruption_enabled=soft_interruption_enabled,
        _skip_lock=True,
    )
finally:
    _sync_lock.release()

print(f"Included box '{box_meta.name}' in checkout root '{_selected_root}'")

# %% [markdown]
# ## Say what including this box means for writing to it
#
# Re-read from disk: the syncs above may have pulled a boxmeta naming an owner
# this machine did not know about a moment ago, which is the whole point of
# saying anything here.

# %%
#|export
from boxyard._models import BoxMeta as _BoxMeta

_included_meta = _BoxMeta.load(config, box_meta.storage_location, box_index_name)

if _included_meta.write_owner is None:
    # Unowned means unrestricted, so nothing is being withheld -- but a box
    # nobody has claimed is a box two machines can still diverge on, which is
    # the problem this feature exists to remove. One line, no ceremony.
    if not read_only:
        print(
            f"'{box_index_name}' has no write owner. If this machine is where "
            f"you will work on it, claim it: "
            f"`boxyard claim -r '{box_index_name}'`."
        )
elif _included_meta.write_owner != config.machine_name:
    print(
        f"Included read-only — '{_included_meta.write_owner}' is the write "
        f"owner of '{box_index_name}', so this copy pulls but never pushes. "
        f"To work on it here, take it over with "
        f"`boxyard claim --steal -r '{box_index_name}'`."
    )

# %% [markdown]
# Publish this machine's checkout manifest, so other machines see the change
# on their next read instead of after this machine's next pass. A failed
# publish only warns: the command itself has succeeded.

# %%
#|export
from boxyard._checkout_manifest import publish_after_command

publish_after_command(config.config_path, box_meta.storage_location)

# %%
# Should now be included
assert box_meta.check_included(config)
