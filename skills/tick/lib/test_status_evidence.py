"""Path checks that the evidence readers and the write guards share."""

import os
from pathlib import Path

import pytest

import status_evidence


def test_is_symlink_answers_only_when_the_path_can_be_checked(tmp_path: Path) -> None:
    regular = tmp_path / "file"
    regular.write_text("content")
    link = tmp_path / "link"
    link.symlink_to(regular)
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "missing")

    assert status_evidence.is_symlink(link)
    assert status_evidence.is_symlink(dangling)
    assert not status_evidence.is_symlink(regular)
    assert not status_evidence.is_symlink(tmp_path)
    assert not status_evidence.is_symlink(tmp_path / "missing")
    assert not status_evidence.is_symlink(regular / "below-a-file")


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_is_symlink_raises_when_the_path_cannot_be_checked(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    link = locked / "link"
    link.symlink_to(tmp_path)
    locked.chmod(0)
    try:
        with pytest.raises(PermissionError):
            status_evidence.is_symlink(link)
    finally:
        locked.chmod(0o700)
