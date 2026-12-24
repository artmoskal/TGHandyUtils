"""Unit tests for content_mode setting + intent resolution (Stage 2)."""

from unittest.mock import AsyncMock, Mock, patch

import pytest

from core.interfaces import Intent
from services.content.intent_resolver import IntentResolver
from models.unified_recipient import UnifiedUserPreferences


def _resolver_for(mode):
    repo = Mock()
    repo.get_preferences.return_value = UnifiedUserPreferences(user_id=1, content_mode=mode)
    return IntentResolver(preferences_repo=repo)


@pytest.mark.unit
def test_resolver_reads_anki_mode():
    assert _resolver_for("anki").resolve(1) == Intent.ANKI


@pytest.mark.unit
def test_resolver_reads_reminder_mode():
    assert _resolver_for("reminder").resolve(1) == Intent.REMINDER


@pytest.mark.unit
def test_resolver_auto_without_classifier_falls_back_to_reminder():
    assert _resolver_for("auto").resolve(1) == Intent.REMINDER


@pytest.mark.unit
def test_resolver_override_beats_setting():
    assert _resolver_for("reminder").resolve(1, override=Intent.ANKI) == Intent.ANKI


@pytest.mark.unit
async def test_any_deck_name_is_shown_and_exported_safely():
    from handlers_modular.callbacks import anki_buffer_cb
    from handlers_modular.callbacks.settings import content_mode
    from handlers_modular.states import settings_input
    from services.content import anki_buffer

    deck = "C* <notes>"
    service = Mock(update_anki_deck_name=Mock(return_value=True))
    service.get_content_mode.return_value = "anki"
    service.get_anki_deck_name.return_value = deck
    callback = Mock(from_user=Mock(id=21), answer=AsyncMock())
    callback.message = Mock(edit_text=AsyncMock(), answer_document=AsyncMock(), answer=AsyncMock())
    message = Mock(from_user=Mock(id=21), text=deck, reply=AsyncMock())
    state = Mock(set_state=AsyncMock(), clear=AsyncMock())
    anki_buffer.add(21, [Mock()], [])
    with patch.object(content_mode, "container") as c1, patch.object(anki_buffer_cb, "container") as c2, \
         patch.object(settings_input, "container") as c3:
        for container in (c1, c2, c3):
            container.recipient_service.return_value = service
        c2.anki_card_service.return_value.build_package.return_value = "/tmp/does_not_exist.apkg"
        await content_mode.content_mode_settings(callback, state)
        await anki_buffer_cb.anki_export(callback, state)
        await settings_input.handle_anki_deck_input(message, state)
    anki_buffer.clear(21)

    screen = callback.message.edit_text.call_args
    assert screen.kwargs["parse_mode"] == "HTML"
    assert "<b>C* &lt;notes&gt;</b>" in screen.args[0]
    assert callback.message.answer_document.call_args.kwargs["parse_mode"] is None
    assert message.reply.call_args.kwargs["parse_mode"] is None


@pytest.mark.unit
def test_get_mode_returns_raw_setting():
    assert _resolver_for("auto").get_mode(1) == "auto"


@pytest.mark.unit
def test_resolver_no_repo_defaults_reminder():
    assert IntentResolver().resolve(1) == Intent.REMINDER


@pytest.mark.unit
def test_set_content_mode_rejects_invalid():
    from services.recipient_service import RecipientService
    svc = RecipientService(repository=Mock(), preferences_repo=Mock())
    with pytest.raises(ValueError):
        svc.set_content_mode(1, "bogus")
