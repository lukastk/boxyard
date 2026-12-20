# ---
# jupyter:
#   kernelspec:
#     display_name: Python 3
#     language: python
#     name: python3
# ---

# %% [markdown]
# # Boxes deleted on another machine leave this machine's catalog
#
# `sync-missing-meta` drops a registration when the box is tombstoned, its
# remote boxmeta is gone, and this machine has no files for it. Every other
# combination keeps the registration, because either the deletion is not proven
# or the files here may be the only remaining copy.

# %%
#|default_exp integration.cmds.test_drop_tombstoned_registrations

# %%
#|hide
from nblite import nbl_export, show_doc; nbl_export();

# %%
#|export
import asyncio
import shutil
import tomllib
from types import SimpleNamespace

import pytest
import tomli_w

import boxyard._tombstones as tombstones_mod
from boxyard import const
from boxyard._checkout import (
    PlacementState,
    placement_path,
    set_box_placement,
)
from boxyard._models import BoxMeta, BoxPart, get_boxyard_meta
from boxyard._remote_index import load_remote_index_cache, update_remote_index_cache
from boxyard._sync_policy import check_record_path
from boxyard._utils.locking import BoxyardLockManager
from boxyard._utils.rclone import RcloneFailed
from boxyard.cmds import (
    delete_box,
    include_box,
    new_box,
    run_doctor,
    sync_box,
    sync_missing_boxmetas,
)
from boxyard.config import get_config

from tests.integration.conftest import create_boxyards


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def two():
    """Machines A and B on one remote."""
    sl, remote, [(ca, pa, da), (cb, pb, db)] = create_boxyards(num_boxyards=2)
    yield SimpleNamespace(
        sl=sl, remote=remote / "boxyard", ca=ca, pa=pa, cb=cb, pb=pb, db=db
    )
    for path in (remote, da.parent, db.parent):
        shutil.rmtree(path)


def _box_on_both(two, name="doomed", claim=False):
    """A box made and synced on A, registered (and excluded) on B."""
    index_name = new_box(
        config_path=two.pa, box_name=name, storage_location=two.sl, claim=claim
    )
    run(sync_box(config_path=two.pa, box_index_name=index_name))
    run(sync_missing_boxmetas(config_path=two.pb))
    assert index_name in _listed(two)
    return index_name


def _delete_on_a(two, index_name):
    run(delete_box(config_path=two.pa, box_index_name=index_name))


def _pass_on_b(two, **kwargs):
    run(sync_missing_boxmetas(config_path=two.pb, **kwargs))


def _listed(two):
    """What `boxyard list` reads on B: the cached meta, without a rescan."""
    return set(get_boxyard_meta(two.cb).by_index_name)


def _registration(two, index_name):
    return two.cb.local_store_path / two.sl / index_name


def _tombstone(two, index_name):
    return two.remote / "tombstones" / f"{BoxMeta.extract_box_id(index_name)}.json"


def _snapshot(root):
    return {
        p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None
        for p in root.rglob("*")
    }


def _assert_kept(two, index_name):
    assert _registration(two, index_name).is_dir()
    assert index_name in _listed(two)

# %% [markdown]
# ## Excluded here: dropped, along with the local bookkeeping and nothing else
#
# Parametrized over A being the box's `write_owner`: B is then not allowed to
# delete the box, and must still be able to forget it.

# %%
#|export
@pytest.mark.integration
@pytest.mark.parametrize("a_owns_it", [True, False])
def test_a_deleted_box_with_no_files_here_is_dropped(two, capsys, a_owns_it):
    doomed = _box_on_both(two, claim=a_owns_it)
    live = _box_on_both(two, "live")
    box_id = BoxMeta.extract_box_id(doomed)
    meta = BoxMeta.load(two.cb, two.sl, doomed)
    assert meta.write_owner == (two.ca.machine_name if a_owns_it else None)

    # Every kind of local state a box can leave behind.
    set_box_placement(two.cb, meta, "default", PlacementState.EXCLUDED)
    update_remote_index_cache(two.cb, two.sl, box_id, doomed)
    check = check_record_path(two.cb, doomed, BoxPart.META)
    check.parent.mkdir(parents=True, exist_ok=True)
    check.write_text("{}")
    records = meta.get_local_sync_record_path(two.cb, BoxPart.META).parent
    assert records.is_dir()
    backup = two.cb.local_sync_backups_path / doomed / "kept.txt"
    backup.parent.mkdir(parents=True)
    backup.write_text("for a human")

    _delete_on_a(two, doomed)
    remote_before = _snapshot(two.remote)
    assert _tombstone(two, doomed).relative_to(two.remote).as_posix() in remote_before
    report = run(run_doctor(config_path=two.pb))
    assert [f["index_name"] for f in report["checks"]["tombstoned-box"]["findings"]] == [doomed]

    capsys.readouterr()
    _pass_on_b(two, verbose=True)

    assert capsys.readouterr().out.count(f"Dropped registration '{doomed}'") == 1
    assert _listed(two) == {live}
    assert not _registration(two, doomed).exists()
    assert not records.exists()
    assert not check.parent.exists()
    assert box_id not in load_remote_index_cache(two.cb, two.sl)
    assert not placement_path(two.cb, box_id).exists()
    assert not BoxyardLockManager(two.db).box_sync_lock_path(doomed).exists()

    # Nothing shared changed (the tombstone still names the machine that made
    # the deletion), and recovery storage is untouched.
    assert _snapshot(two.remote) == remote_before
    assert backup.read_text() == "for a human"

    report = run(run_doctor(config_path=two.pb))
    for name in (
        "tombstoned-box", "orphaned-sync-records", "stale-cache", "checkout-placement"
    ):
        assert not report["checks"][name]["findings"], name

    # A second run has nothing left to do.
    local_before = _snapshot(two.cb.local_store_path)
    _pass_on_b(two, verbose=True)
    assert "Dropped registration" not in capsys.readouterr().out
    assert _snapshot(two.cb.local_store_path) == local_before
    assert _listed(two) == {live}

# %% [markdown]
# ## This machine may hold files: kept, with a warning

# %%
#|export
@pytest.mark.integration
def test_an_included_box_keeps_its_registration_and_files(two, capsys):
    doomed = _box_on_both(two)
    run(include_box(config_path=two.pb, box_index_name=doomed))
    work = two.cb.user_boxes_path / doomed / "work.txt"
    work.write_text("only here")
    _delete_on_a(two, doomed)

    capsys.readouterr()
    _pass_on_b(two)

    _assert_kept(two, doomed)
    assert work.read_text() == "only here"
    out = capsys.readouterr().out
    assert "WARNING" in out and "'included'" in out and str(work.parent) in out


@pytest.mark.integration
@pytest.mark.parametrize("under_old_name", [False, True])
def test_an_excluded_box_with_a_leftover_directory_is_kept(two, capsys, under_old_name):
    """Also when the directory carries the name from before a rename."""
    doomed = _box_on_both(two)
    meta = BoxMeta.load(two.cb, two.sl, doomed)
    set_box_placement(two.cb, meta, "default", PlacementState.EXCLUDED)
    name = f"{meta.box_id}__old-name" if under_old_name else doomed
    leftover = two.cb.user_boxes_path / name / "work.txt"
    leftover.parent.mkdir(parents=True)
    leftover.write_text("only here")
    _delete_on_a(two, doomed)

    capsys.readouterr()
    _pass_on_b(two)

    _assert_kept(two, doomed)
    assert leftover.read_text() == "only here"
    out = capsys.readouterr().out
    assert "WARNING" in out and "'excluded'" in out and str(leftover.parent) in out


@pytest.mark.integration
@pytest.mark.parametrize("state", ["missing", "unavailable"])
def test_a_missing_or_unavailable_checkout_is_kept(two, capsys, state):
    doomed = _box_on_both(two)
    root = "default"
    if state == "unavailable":
        # A guarded root whose mount is not there.
        root = "external"
        dump = tomllib.loads(two.pb.read_text())
        mount = two.db.parent / "not-mounted"
        dump["checkout_roots"] = {
            root: {
                "path": str(mount / "boxes"),
                "mount_target": str(mount),
                "filesystem_uuid": "0000-0000",
            }
        }
        two.pb.write_text(tomli_w.dumps(dump))
        two.cb = get_config(two.pb)
    meta = BoxMeta.load(two.cb, two.sl, doomed)
    set_box_placement(two.cb, meta, root, PlacementState.INCLUDED)
    _delete_on_a(two, doomed)

    capsys.readouterr()
    _pass_on_b(two)

    _assert_kept(two, doomed)
    assert placement_path(two.cb, meta.box_id).exists()
    out = capsys.readouterr().out
    assert "WARNING" in out and f"'{state}'" in out

# %% [markdown]
# ## The deletion is not proven: kept

# %%
#|export
@pytest.mark.integration
def test_a_tombstone_beside_a_remote_boxmeta_drops_nothing(two):
    """The state of a delete that wrote its tombstone and has not purged yet."""
    doomed = _box_on_both(two)
    run(
        tombstones_mod.create_tombstone(
            two.ca, two.sl, BoxMeta.extract_box_id(doomed), "doomed"
        )
    )
    _pass_on_b(two)
    _assert_kept(two, doomed)


@pytest.mark.integration
def test_a_box_absent_from_the_remote_without_a_tombstone_is_kept(two):
    vanished = _box_on_both(two)
    shutil.rmtree(two.remote / const.REMOTE_BOXES_REL_PATH / vanished)
    never_pushed = new_box(
        config_path=two.pb, box_name="never-pushed", storage_location=two.sl
    )
    # So that a tombstones directory exists and the listing is not simply empty.
    other = _box_on_both(two, "other")
    _delete_on_a(two, other)

    _pass_on_b(two)

    assert _listed(two) == {vanished, never_pushed}


@pytest.mark.integration
def test_a_failed_tombstone_listing_raises_and_drops_nothing(two, monkeypatch):
    doomed = _box_on_both(two)
    _delete_on_a(two, doomed)
    before = _snapshot(two.db)

    async def _unreachable(config, storage_location):
        raise RcloneFailed(["lsjson"], 1, "", "unreachable")

    monkeypatch.setattr(tombstones_mod, "list_tombstoned_box_ids", _unreachable)
    with pytest.raises(RcloneFailed):
        _pass_on_b(two)

    _assert_kept(two, doomed)
    assert _snapshot(two.db) == before

# %% [markdown]
# ## A box another operation is using is left for a later pass

# %%
#|export
@pytest.mark.integration
def test_a_locked_box_is_kept_until_the_lock_is_free(two, capsys):
    doomed = _box_on_both(two)
    _delete_on_a(two, doomed)

    capsys.readouterr()
    with BoxyardLockManager(two.db).box_sync_lock(doomed):
        _pass_on_b(two)
        _assert_kept(two, doomed)
    assert "holds its lock" in capsys.readouterr().out

    _pass_on_b(two)
    assert _listed(two) == set()


@pytest.mark.integration
def test_an_include_that_lands_after_the_listing_is_not_undone(two, monkeypatch):
    doomed = _box_on_both(two)
    _delete_on_a(two, doomed)
    meta = BoxMeta.load(two.cb, two.sl, doomed)
    real = tombstones_mod.list_tombstoned_box_ids

    async def _include_meanwhile(config, storage_location):
        ids = await real(config, storage_location)
        set_box_placement(two.cb, meta, "default", PlacementState.INCLUDED)
        (two.cb.user_boxes_path / doomed).mkdir(parents=True)
        return ids

    monkeypatch.setattr(tombstones_mod, "list_tombstoned_box_ids", _include_meanwhile)
    _pass_on_b(two)
    _assert_kept(two, doomed)
    assert (two.cb.user_boxes_path / doomed).is_dir()

# %% [markdown]
# ## Cost and filters

# %%
#|export
def _count_listings(monkeypatch):
    calls = []
    real = tombstones_mod.list_tombstoned_box_ids

    async def _counting(config, storage_location):
        calls.append(storage_location)
        return await real(config, storage_location)

    monkeypatch.setattr(tombstones_mod, "list_tombstoned_box_ids", _counting)
    return calls


@pytest.mark.integration
def test_tombstones_are_listed_once_and_only_when_needed(two, monkeypatch):
    doomed = [_box_on_both(two, f"doomed-{i}") for i in range(2)]
    live = _box_on_both(two, "live")
    calls = _count_listings(monkeypatch)

    _pass_on_b(two)
    assert calls == []  # every local id is on the remote

    for index_name in doomed:
        _delete_on_a(two, index_name)
    _pass_on_b(two)
    assert calls == [two.sl]  # one listing, however many boxes
    assert _listed(two) == {live}


@pytest.mark.integration
def test_the_box_filter_limits_what_is_dropped(two, monkeypatch):
    first, second = (_box_on_both(two, n) for n in ("first", "second"))
    live = _box_on_both(two, "live")
    for index_name in (first, second):
        _delete_on_a(two, index_name)

    _pass_on_b(two, box_index_names=[first])
    assert _listed(two) == {second, live}

    calls = _count_listings(monkeypatch)
    _pass_on_b(two, box_index_names=[live])
    assert calls == []
    assert _listed(two) == {second, live}


@pytest.mark.integration
def test_the_storage_location_filter_limits_what_is_dropped(two):
    # A second storage location on the same remote, known to both machines.
    other_sl = "other_remote"
    for path in (two.pa, two.pb):
        dump = tomllib.loads(path.read_text())
        dump["storage_locations"][other_sl] = {
            "storage_type": "rclone",
            "store_path": "boxyard-other",
        }
        path.write_text(tomli_w.dumps(dump))
        conf = get_config(path).rclone_config_path
        conf.write_text(
            conf.read_text()
            + f"\n[{other_sl}]\ntype = alias\nremote = {two.remote.parent}\n"
        )
    here = _box_on_both(two, "here")
    there = new_box(
        config_path=two.pa, box_name="there", storage_location=other_sl, claim=False
    )
    run(sync_box(config_path=two.pa, box_index_name=there))
    _pass_on_b(two)
    for index_name in (here, there):
        _delete_on_a(two, index_name)

    _pass_on_b(two, storage_locations=[other_sl])
    assert _listed(two) == {here}
    _pass_on_b(two)
    assert _listed(two) == set()
