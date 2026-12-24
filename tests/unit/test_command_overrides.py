"""Unit tests for /anki and /tasks command overrides (Stage 3)."""

from unittest.mock import Mock, AsyncMock, patch

import pytest

from core.interfaces import Intent
from services.content import overrides


@pytest.mark.unit
def test_parse_caption_override_variants():
    assert overrides.parse_caption_override("/anki photosynthesis") == (Intent.ANKI, "photosynthesis")
    assert overrides.parse_caption_override("/tasks buy milk") == (Intent.REMINDER, "buy milk")
    assert overrides.parse_caption_override("just text") == (None, "just text")
    assert overrides.parse_caption_override("") == (None, "")
    assert overrides.parse_caption_override(None) == (None, None)


@pytest.mark.unit
def test_arm_peek_consume_cycle():
    overrides.arm(42, Intent.ANKI)
    assert overrides.peek(42) == Intent.ANKI
    assert overrides.peek(42) == Intent.ANKI  # peek does not clear
    assert overrides.consume(42) == Intent.ANKI
    assert overrides.consume(42) is None


@pytest.mark.unit
async def test_cmd_anki_with_content_routes_to_anki_processor():
    from handlers_modular.commands.content_commands import cmd_anki

    message = Mock()
    message.from_user = Mock(id=7)
    message.reply = AsyncMock()
    command = Mock()
    command.args = "make a card about mitochondria"

    with patch('handlers_modular.commands.content_commands.container') as mock_container, \
         patch('handlers_modular.message.text_handler.process_thread_with_photos', new=AsyncMock()) as ptw:
        rs = mock_container.recipient_service.return_value
        rs.get_user_preferences.return_value = Mock(owner_name="U", location=None)
        rs.get_enabled_recipients.return_value = [Mock()]

        await cmd_anki(message, command, Mock())

        ptw.assert_awaited_once()
        assert ptw.call_args.kwargs["intent_override"] == Intent.ANKI


@pytest.mark.unit
async def test_cmd_anki_without_content_arms_override():
    from handlers_modular.commands.content_commands import cmd_anki

    overrides.consume(8)  # ensure clean
    message = Mock()
    message.from_user = Mock(id=8)
    message.reply = AsyncMock()
    command = Mock()
    command.args = None

    with patch('handlers_modular.commands.content_commands.container') as mock_container:
        mock_container.recipient_service.return_value.get_user_preferences.return_value = Mock(
            owner_name="U", location=None
        )
        await cmd_anki(message, command, Mock())

    assert overrides.consume(8) == Intent.ANKI
    message.reply.assert_awaited_once()


@pytest.mark.unit
@pytest.mark.parametrize("command", ["anki", "tasks"])
async def test_command_in_a_photo_caption_is_left_to_the_photo_handler(command):
    from datetime import datetime
    from aiogram.types import Chat, Message, PhotoSize, User
    from bot import router
    from handlers_modular.commands import content_commands

    callback = getattr(content_commands, f"cmd_{command}")
    handler = next(h for h in router.message.handlers if h.callback is callback)
    common = dict(message_id=1, date=datetime.now(), chat=Chat(id=1, type="private"),
                  from_user=User(id=1, is_bot=False, first_name="U"))
    photo = [PhotoSize(file_id="f", file_unique_id="u", width=1, height=1)]

    async def matches(message):
        return (await handler.check(message, bot=Mock()))[0]

    assert await matches(Message(text=f"/{command} cells", **common))
    assert not await matches(Message(caption=f"/{command} cells", photo=photo, **common))


@pytest.mark.unit
def test_caption_command_applies_to_the_whole_album():
    assert overrides.share_with_album(11, "album", Intent.ANKI) == Intent.ANKI
    assert overrides.share_with_album(11, "album", None) == Intent.ANKI
    assert overrides.share_with_album(11, "other album", None) is None
    assert overrides.share_with_album(11, None, None) is None


@pytest.mark.unit
async def test_cmd_tasks_without_recipients_shows_help():
    from handlers_modular.commands.content_commands import cmd_tasks

    message = Mock()
    message.from_user = Mock(id=9)
    message.reply = AsyncMock()
    command = Mock()
    command.args = "remember this"

    with patch('handlers_modular.commands.content_commands.container') as mock_container, \
         patch('handlers_modular.message.text_handler.process_thread_with_photos', new=AsyncMock()) as ptw:
        rs = mock_container.recipient_service.return_value
        rs.get_user_preferences.return_value = Mock(owner_name="U", location=None)
        rs.get_enabled_recipients.return_value = []  # no recipients

        await cmd_tasks(message, command, Mock())

        ptw.assert_not_awaited()
        message.reply.assert_awaited_once()


@pytest.mark.unit
@pytest.mark.parametrize("kind", ["text", "photo"])
async def test_messages_are_processed_without_holding_the_thread_lock(kind, monkeypatch):
    """A coroutine that waits while it holds the lock freezes the bot at the next message."""
    from handlers_modular.message import message_handler, threading_handler

    monkeypatch.setattr(threading_handler, "THREAD_TIMEOUT", 0)
    lock_held = []

    async def process(*_args, **_kwargs):
        lock_held.append(threading_handler._message_threads_lock.locked())

    message = Mock(forward_from=None, forward_sender_name=None, photo=None, document=None)
    message.reply = AsyncMock()
    with patch('composition.container.container') as shared, \
         patch('handlers_modular.message.threading_handler.container', shared), \
         patch('composition.initialization.services'), \
         patch('handlers_modular.message.text_handler.process_thread_with_photos', new=process):
        shared.recipient_service.return_value.get_user_preferences.return_value = None
        if kind == "text":
            await threading_handler.process_user_input("hello", 10, message, Mock())
        else:
            await message_handler.process_user_input_with_photo("hello", 10, message, Mock(), Mock())

    assert lock_held == [False]
