import json
import os
import stat
from pathlib import Path

import pytest

from pratfall.errors import PratError
from pratfall.limits import TRUST_STORE_BYTES
from pratfall.local_trust import (
    is_trusted,
    revoke,
    store_path,
    trust,
    trusted_directories,
    trusted_through,
)


def test_trust_records_the_real_directory(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    store = trust(repo, os.environ)
    assert store == tmp_path / "state-home" / "pratfall" / "trusted.json"
    assert json.loads(store.read_text(encoding="utf-8")) == {
        "version": 2,
        "directories": [os.path.realpath(repo)],
    }
    assert stat.S_IMODE(store.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.parent.stat().st_mode) == 0o700


def test_trust_covers_the_directory_and_everything_under_it(tmp_path: Path) -> None:
    repo, sibling = tmp_path / "repo", tmp_path / "repo-other"
    (repo / "a" / "b").mkdir(parents=True)
    sibling.mkdir()
    assert is_trusted(repo, os.environ) is False
    trust(repo, os.environ)
    assert [is_trusted(path, os.environ) for path in (repo, repo / "a" / "b")] == [True, True]
    assert [is_trusted(path, os.environ) for path in (tmp_path, sibling)] == [False, False]


def test_trust_follows_symlinks_to_the_real_directory(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    link = tmp_path / "link"
    link.symlink_to(repo)
    trust(link, os.environ)
    assert is_trusted(repo, os.environ) is True


def test_trust_lookup_through_a_symlink_names_the_real_directory(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    link = tmp_path / "link"
    link.symlink_to(repo)
    trust(repo, os.environ)
    assert trusted_through(link, os.environ) == Path(os.path.realpath(repo))


def test_trust_keeps_other_entries_once_each(tmp_path: Path) -> None:
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    trust(second, os.environ)
    trust(first, os.environ)
    trust(second, os.environ)
    assert json.loads(store_path(os.environ).read_text(encoding="utf-8"))["directories"] == [
        os.path.realpath(first),
        os.path.realpath(second),
    ]


def test_directories_list_sorted_by_path_text(tmp_path: Path) -> None:
    for name in ("b", "a-b", "a/b"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
        trust(tmp_path / name, os.environ)
    real = Path(os.path.realpath(tmp_path))
    assert trusted_directories(os.environ) == (real / "a-b", real / "a" / "b", real / "b")


def test_trusted_through_names_the_covering_directory(tmp_path: Path) -> None:
    (tmp_path / "repo" / "a").mkdir(parents=True)
    trust(tmp_path / "repo", os.environ)
    repo = Path(os.path.realpath(tmp_path / "repo"))
    assert trusted_through(tmp_path / "repo" / "a" / "gone", os.environ) == repo


def test_revoke_removes_only_the_exact_entry(tmp_path: Path) -> None:
    (tmp_path / "repo" / "a").mkdir(parents=True)
    (tmp_path / "other").mkdir()
    trust(tmp_path / "repo", os.environ)
    trust(tmp_path / "other", os.environ)
    assert revoke(tmp_path / "repo" / "a", os.environ) is False
    assert revoke(tmp_path / "repo", os.environ) is True
    assert trusted_directories(os.environ) == (Path(os.path.realpath(tmp_path / "other")),)


def test_revoke_without_a_store_creates_none(tmp_path: Path) -> None:
    assert revoke(tmp_path, os.environ) is False
    assert store_path(os.environ).parent.exists() is False


def test_per_file_store_from_version_one_is_dropped(tmp_path: Path) -> None:
    store = store_path(os.environ)
    store.parent.mkdir(parents=True)
    store.write_text(json.dumps({"version": 1, "files": {str(tmp_path / ".pratfile"): "0"}}))
    assert is_trusted(tmp_path, os.environ) is False
    trust(tmp_path, os.environ)
    assert json.loads(store.read_text(encoding="utf-8")) == {
        "version": 2,
        "directories": [os.path.realpath(tmp_path)],
    }


@pytest.mark.parametrize(
    "state",
    [{}, {"XDG_STATE_HOME": ""}, {"XDG_STATE_HOME": "state"}, {"XDG_STATE_HOME": "./state"}],
)
def test_store_defaults_to_local_state_unless_xdg_is_absolute(
    tmp_path: Path, state: dict[str, str]
) -> None:
    env = {"HOME": str(tmp_path / "home"), **state}
    assert store_path(env) == tmp_path / "home" / ".local" / "state" / "pratfall" / "trusted.json"


def test_a_tilde_state_home_expands_from_the_home_it_is_given(tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path / "envhome"), "XDG_STATE_HOME": "~/state"}
    assert store_path(env) == tmp_path / "envhome" / "state" / "pratfall" / "trusted.json"


def test_unknown_user_state_home_fails_clearly() -> None:
    with pytest.raises(PratError, match="cannot expand user path") as caught:
        store_path({"XDG_STATE_HOME": "~prat-nonexistent-test-user/state"})
    assert caught.value.code == "invalid_config"


@pytest.mark.parametrize(
    "contents",
    [
        b"not json",
        b"[]",
        b'{"version": 3, "directories": []}',
        b'{"version": 2, "directories": {}}',
        b'{"version": 2, "directories": [1]}',
        b'{"version": 2, "directories": ["relative"]}',
        b"[" * 100000,
    ],
)
def test_invalid_store_fails_closed(contents: bytes) -> None:
    store = store_path(os.environ)
    store.parent.mkdir(parents=True)
    store.write_bytes(contents)
    with pytest.raises(PratError, match="invalid trust store"):
        is_trusted(Path("/repo"), os.environ)


def test_oversized_store_fails_closed() -> None:
    store = store_path(os.environ)
    store.parent.mkdir(parents=True)
    store.write_bytes(b" " * (TRUST_STORE_BYTES + 1))
    with pytest.raises(PratError) as caught:
        is_trusted(Path("/repo"), os.environ)
    assert str(caught.value) == f"{store}: trust store exceeds the {TRUST_STORE_BYTES} byte limit"


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_unwritable_state_directory_cannot_create_the_store(tmp_path: Path) -> None:
    (tmp_path / "repo").mkdir()
    store = store_path(os.environ)
    store.parent.mkdir(parents=True)
    store.parent.chmod(0o500)
    try:
        with pytest.raises(PratError) as caught:
            trust(tmp_path / "repo", os.environ)
    finally:
        store.parent.chmod(0o700)
    assert str(caught.value) == f"{store}: cannot create trust store: permission denied"


def test_failed_store_replace_removes_the_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    trust(tmp_path / "a", os.environ)
    store = store_path(os.environ)
    before = store.read_bytes()

    def refuse(_source: object, _target: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("pratfall.local_trust.os.replace", refuse)
    with pytest.raises(PratError) as caught:
        trust(tmp_path / "b", os.environ)
    assert str(caught.value) == f"{store}: cannot write trust store: no space left on device"
    assert sorted(path.name for path in store.parent.iterdir()) == ["trusted.json"]
    assert store.read_bytes() == before
