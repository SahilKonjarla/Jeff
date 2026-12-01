"""Use disposable files only; never inspect the checkout's real credentials.

Synthetic owner-only files exercise precedence and fail-closed parsing. An
unsafe production file acts as a tripwire against accidental access.
"""

from pathlib import Path

import pytest

from scripts.m07_openai_credential import CredentialFileError, read_openai_key


def write_private(root: Path, name: str, content: str, *, mode: int = 0o600) -> Path:
    path = root / name
    path.write_text(content, encoding="utf-8")
    path.chmod(mode)
    return path


def test_local_wins_without_opening_fallback(tmp_path: Path) -> None:
    write_private(tmp_path, ".env.local", '# example\nexport OPENAI_API_KEY = "synthetic-local"\n')
    # Would refuse on access because group/world readable.
    write_private(tmp_path, ".env", "OPENAI_API_KEY=synthetic-shared", mode=0o644)
    assert read_openai_key(tmp_path) == "synthetic-local"


def test_falls_back_only_when_local_key_is_absent(tmp_path: Path) -> None:
    write_private(tmp_path, ".env.local", "OTHER_KEY=not-read-as-a-credential\n")
    write_private(tmp_path, ".env", "OPENAI_API_KEY='synthetic-shared' # comment\n")
    assert read_openai_key(tmp_path) == "synthetic-shared"


def test_no_key_or_production_access(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-ambient")
    production = write_private(tmp_path, ".env.prod", "OPENAI_API_KEY=synthetic-prod", mode=0o644)
    assert production.exists() and read_openai_key(tmp_path) is None


@pytest.mark.parametrize(
    "assignment",
    [
        "OPENAI_API_KEY=",
        "OPENAI_API_KEY=$(echo synthetic)",
        "OPENAI_API_KEY=synthetic-one\nOPENAI_API_KEY=synthetic-two",
        "OPENAI_API_KEY='unterminated",
    ],
)
def test_invalid_local_assignment_blocks_fallback(tmp_path: Path, assignment: str) -> None:
    write_private(tmp_path, ".env.local", assignment)
    write_private(tmp_path, ".env", "OPENAI_API_KEY=synthetic-fallback")
    with pytest.raises(CredentialFileError, match="assignment") as error:
        read_openai_key(tmp_path)
    assert assignment not in str(error.value)


def test_alias_and_non_private_files_fail_closed(tmp_path: Path) -> None:
    target = write_private(tmp_path, "synthetic-target", "OPENAI_API_KEY=synthetic-secret")
    local = tmp_path / ".env.local"
    local.symlink_to(target)
    with pytest.raises(CredentialFileError, match="safely open"):
        read_openai_key(tmp_path)
    local.unlink()
    write_private(tmp_path, ".env.local", "OPENAI_API_KEY=synthetic-secret", mode=0o644)
    with pytest.raises(CredentialFileError, match="owner-only"):
        read_openai_key(tmp_path)
