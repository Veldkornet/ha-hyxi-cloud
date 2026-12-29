"""Tests for the release workflow's version guard."""

import json
import sys

import pytest

from scripts import check_release_version


@pytest.mark.parametrize(
    ("release", "current", "bump"),
    [
        ("1.7.5", "1.7.4", True),
        ("1.7.5-beta.1", "1.7.4", True),
        ("1.7.5", "1.7.5-beta.1", True),
        ("1.7.5-beta.10", "1.7.5-beta.9", True),
        ("1.7.5", "1.7.5", True),
        ("1.7.4.1", "1.7.5-beta.1", False),
        ("1.7.5-beta.1", "1.7.5", False),
        ("1.6.6-beta3", "1.6.6", False),
    ],
)
def test_should_bump(release, current, bump):
    """Only a release older than main's version is skipped."""
    assert check_release_version.should_bump(release, current) is bump


def test_unrecognised_version_fails():
    """A tag the guard can't order fails the job instead of guessing."""
    with pytest.raises(ValueError, match="Unrecognised version"):
        check_release_version.should_bump("1.7.5-nightly", "1.7.4")


@pytest.mark.parametrize(("release", "bump"), [("9.0.0", "true"), ("0.1.0", "false")])
def test_main_prints_step_output(tmp_path, monkeypatch, capsys, release, bump):
    """The step output is alone on stdout; the warning goes to stderr."""
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"version": "1.0.0"}), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["check", release, str(manifest)])

    check_release_version.main()

    out, err = capsys.readouterr()
    assert out == f"bump={bump}\n"
    assert ("::warning::" in err) is (bump == "false")
