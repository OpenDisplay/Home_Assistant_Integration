"""Test scripts/translate.py's --accept-reviewed: clearing a review flag keeps the correction."""

import importlib.util
import json
from pathlib import Path
import sys

import pytest

_PATH = Path(__file__).parent.parent / "scripts" / "translate.py"
_SPEC = importlib.util.spec_from_file_location("translate_script", _PATH)
assert _SPEC is not None
assert _SPEC.loader is not None
translate = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(translate)

KEY = "services\x00upload_image\x00fields\x00tone_compression\x00description"
OLD_EN = "Leave empty for automatic."
NEW_EN = "Leave empty for no compression."
BOT_DE = "Leer lassen für automatisch."
HUMAN_DE = "Leer lassen für keine Kompression."


def _flagged_state() -> dict[str, dict[str, str]]:
    """Return state where the bot translated OLD_EN as BOT_DE and a human has since rewritten it."""
    return {
        KEY: {
            "src": translate.fingerprint(OLD_EN),
            "out": translate.fingerprint(BOT_DE),
        }
    }


def test_a_flagged_translation_is_accepted_and_stays_protected() -> None:
    """The flag clears; the translation still counts as a human correction."""
    state = _flagged_state()
    source, existing = {KEY: NEW_EN}, {KEY: HUMAN_DE}
    assert translate.classify(source, existing, state, force=False)[1] == [KEY]

    accepted = translate.accept_reviewed(source, existing, state)

    assert accepted == [KEY]
    assert state[KEY]["src"] == translate.fingerprint(NEW_EN)
    assert state[KEY]["out"] == translate.fingerprint(
        BOT_DE
    )  # still a human correction
    todo, review, _ = translate.classify(source, existing, state, force=False)
    assert todo == {}
    assert review == []


def test_an_accepted_translation_is_flagged_again_when_the_english_changes() -> None:
    """Accepting covers this English only: a later rewording is flagged again."""
    state = _flagged_state()
    translate.accept_reviewed({KEY: NEW_EN}, {KEY: HUMAN_DE}, state)

    todo, review, _ = translate.classify(
        {KEY: "Reworded again."}, {KEY: HUMAN_DE}, state, force=False
    )

    assert todo == {}  # never overwritten
    assert review == [KEY]


def test_translations_the_script_still_owns_are_not_accepted() -> None:
    """Only flagged keys change: an unedited one whose English changed is re-translated instead."""
    state = {
        KEY: {
            "src": translate.fingerprint(OLD_EN),
            "out": translate.fingerprint(BOT_DE),
        }
    }
    before = json.dumps(state)

    assert translate.accept_reviewed({KEY: NEW_EN}, {KEY: BOT_DE}, state) == []
    assert json.dumps(state) == before


@pytest.mark.parametrize("dry_run", [False, True])
def test_the_command_writes_only_the_state_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    dry_run: bool,
) -> None:
    """No API key is needed and no translation file changes; a dry run writes nothing."""
    translations = tmp_path / "translations"
    translations.mkdir()
    (translations / "en.json").write_text(
        json.dumps(translate.unflatten({KEY: NEW_EN}))
    )
    de = translations / "de.json"
    de.write_text(json.dumps(translate.unflatten({KEY: HUMAN_DE})))
    state_file = tmp_path / "translation-state.json"
    state_file.write_text(json.dumps({"de": _flagged_state()}))
    de_before, state_before = de.read_text(), state_file.read_text()
    monkeypatch.setattr(translate, "TRANSLATIONS_DIR", translations)
    monkeypatch.setattr(translate, "SOURCE_FILE", translations / "en.json")
    monkeypatch.setattr(translate, "STATE_FILE", state_file)
    for env in ("OPENROUTER_API_KEY", "MODELS_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(env, raising=False)
    argv = ["translate.py", "--accept-reviewed", "--languages", "de"]
    monkeypatch.setattr(sys, "argv", [*argv, "--dry-run"] if dry_run else argv)

    assert translate.main() == 0

    assert de.read_text() == de_before
    saved = json.loads(state_file.read_text())
    if dry_run:
        assert state_file.read_text() == state_before
        assert "would accept" in capsys.readouterr().out
    else:
        assert saved["de"][KEY]["src"] == translate.fingerprint(NEW_EN)


def test_accept_reviewed_and_force_are_refused_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--force would overwrite the very corrections being accepted."""
    monkeypatch.setattr(sys, "argv", ["translate.py", "--accept-reviewed", "--force"])

    with pytest.raises(SystemExit):
        translate.main()
