"""Tests for modular callback handlers."""

import pytest
import sys
from unittest.mock import AsyncMock, Mock, patch
from aiogram.types import CallbackQuery, Message
from aiogram.fsm.context import FSMContext

pytestmark = pytest.mark.unit

# Create mock router
mock_router = Mock()
mock_router.callback_query = Mock(side_effect=lambda f: lambda func: func)

# Import the real core.logging first to ensure it exists
import core.logging as real_core_logging

# Mock the imports before importing handlers
with patch.dict('sys.modules', {
    'bot': Mock(router=mock_router),
    'composition.container': Mock(),
    'keyboards.recipient': Mock(
        get_main_menu_keyboard=Mock(return_value=Mock()),
        get_settings_main_keyboard=Mock(return_value=Mock()),
        get_recipient_management_keyboard=Mock(return_value=Mock()),
        get_recipient_selection_keyboard=Mock(return_value=Mock()),
        get_platform_selection_keyboard=Mock(return_value=Mock()),
        get_profile_settings_keyboard=Mock(return_value=Mock())
    ),
    'keyboards.settings': Mock(get_profile_settings_keyboard=Mock(return_value=Mock())),
    'states.recipient_states': Mock(),
    'core.logging': Mock(get_logger=Mock(return_value=Mock()))
}):
    # Import after mocking
    from handlers_modular.callbacks.recipient import management
    from handlers_modular.callbacks.task import actions
    from handlers_modular.callbacks.settings import profile, notifications
    from handlers_modular.callbacks.navigation import menus

# Restore the real core.logging module
sys.modules['core.logging'] = real_core_logging


@pytest.mark.asyncio
@pytest.mark.parametrize("screen", ["back_to_menu", "back_to_settings_callback", "content_mode_settings"])
async def test_screens_that_cancel_opens_stop_waiting_for_text(screen):
    from handlers_modular.callbacks.settings import content_mode

    module = content_mode if screen == "content_mode_settings" else menus
    callback = Mock(from_user=Mock(id=5), answer=AsyncMock())
    callback.message.edit_text = AsyncMock()
    state = Mock(set_state=AsyncMock())
    with patch.object(module, "container"):
        await getattr(module, screen)(callback, state)

    state.set_state.assert_awaited_once_with(None)


class TestRecipientCallbacks:
    """Test recipient management callbacks."""
    
    @pytest.fixture
    def mock_callback_query(self):
        """Mock callback query."""
        callback = Mock(spec=CallbackQuery)
        callback.from_user = Mock()
        callback.from_user.id = 12345
        callback.data = "add_user_platform"
        callback.message = Mock()
        callback.message.edit_text = AsyncMock()
        callback.answer = AsyncMock()
        return callback
    
    @pytest.fixture
    def mock_state(self):
        """Mock FSM state."""
        state = Mock(spec=FSMContext)
        state.set_state = AsyncMock()
        state.update_data = AsyncMock()
        state.get_data = AsyncMock()
        return state
    
    @pytest.mark.asyncio
    async def test_add_user_platform(self, mock_callback_query, mock_state):
        """Test add user platform callback."""
        with patch('handlers_modular.callbacks.recipient.management.get_platform_selection_keyboard') as mock_keyboard:
            mock_keyboard.return_value = Mock()
            
            await management.add_user_platform(mock_callback_query, mock_state)
            
            mock_callback_query.message.edit_text.assert_called_once()
            args = mock_callback_query.message.edit_text.call_args[0]
            assert "Add Your Account" in args[0]
            mock_state.set_state.assert_called_once()
    
    @pytest.mark.asyncio
    async def test_handle_recipient_selection(self, mock_callback_query, mock_state):
        """Test recipient selection callback."""
        mock_callback_query.data = "select_recipient_123"
        mock_state.get_data.return_value = {"selected_recipients": []}
        
        mock_container = Mock()
        mock_service = Mock()
        mock_service.get_enabled_recipients.return_value = []
        mock_container.recipient_service.return_value = mock_service
        
        with patch('handlers_modular.callbacks.recipient.management.container', mock_container):
            with patch('handlers_modular.callbacks.recipient.management.get_recipient_selection_keyboard') as mock_keyboard:
                mock_keyboard.return_value = Mock()
                
                await management.handle_recipient_selection(mock_callback_query, mock_state)
                
                mock_state.update_data.assert_called_once()
                mock_callback_query.message.edit_text.assert_called_once()


@pytest.mark.asyncio
async def test_create_task_saves_the_text_when_parsing_fails():
    from handlers_modular.states import task_creation

    message = Mock(from_user=Mock(id=5), chat=Mock(id=6), message_id=7, text="Call the bank", reply=AsyncMock())
    state = Mock(get_data=AsyncMock(return_value={}), clear=AsyncMock())
    with patch.object(task_creation, "container") as container, \
         patch("composition.initialization.services") as services, \
         patch("helpers.task_responses.handle_task_creation_response", AsyncMock()):
        services.get_parsing_service.return_value.parse_content_to_task.return_value = None
        container.recipient_service.return_value.get_enabled_recipients.return_value = [Mock(id=1)]
        await task_creation.handle_task_creation(message, state)

    saved = container.recipient_task_service.return_value.create_task_for_recipients.call_args.kwargs
    assert (saved["title"], saved["description"]) == ("Call the bank", "Call the bank")
    assert "T09:00:00" in saved["due_time"]


class TestTaskCallbacks:
    """Test task action callbacks."""
    
    @pytest.fixture
    def mock_callback_query(self):
        """Mock callback query."""
        callback = Mock(spec=CallbackQuery)
        callback.from_user = Mock()
        callback.from_user.id = 12345
        callback.data = "cancel_task"
        callback.message = Mock()
        callback.message.edit_text = AsyncMock()
        callback.message.edit_reply_markup = AsyncMock()
        callback.answer = AsyncMock()
        return callback
    
    @pytest.fixture
    def mock_state(self):
        """Mock FSM state."""
        state = Mock(spec=FSMContext)
        state.clear = AsyncMock()
        state.get_data = AsyncMock()
        return state
    
    @pytest.mark.asyncio
    async def test_cancel_task(self, mock_callback_query, mock_state):
        """Test cancel task callback."""
        await actions.cancel_task(mock_callback_query, mock_state)
        
        mock_state.clear.assert_called_once()
        mock_callback_query.message.edit_text.assert_called_once()
        args = mock_callback_query.message.edit_text.call_args[0]
        assert "cancelled" in args[0].lower()
    
    @pytest.mark.asyncio
    async def test_handle_task_actions_done(self, mock_callback_query, mock_state):
        """Test task actions done callback."""
        await actions.handle_task_actions_done(mock_callback_query)
        
        mock_callback_query.message.edit_reply_markup.assert_called_once()
        mock_callback_query.answer.assert_called_once_with("✅ Done!")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, name, personal", [
    ("user_platform", "My Trello", True), ("shared_recipient", "Shared Trello", False),
])
async def test_trello_setup_saves_the_account_at_its_last_step(mode, name, personal):
    from handlers_modular.callbacks.recipient import management
    from services.recipient_service import RecipientService

    repository = Mock()
    repository.get_all_recipients.return_value = []
    callback = Mock(data="trello_list_L1", from_user=Mock(id=5), answer=AsyncMock())
    callback.message.edit_text = AsyncMock()
    data = {"credentials": "key:token", "board_id": "B1", "mode": mode}
    state = Mock(get_data=AsyncMock(return_value=data), clear=AsyncMock())
    with patch.object(management, "container") as container:
        container.recipient_service.return_value = RecipientService(repository, Mock())
        await management.handle_trello_list_selection(callback, state)

    user_id, saved = repository.add_recipient.call_args.args
    assert (user_id, saved.name, saved.is_personal) == (5, name, personal)
    assert saved.platform_config == {"board_id": "B1", "list_id": "L1"}


class TestSettingsCallbacks:
    """Test settings callbacks."""
    
    @pytest.fixture
    def mock_callback_query(self):
        """Mock callback query."""
        callback = Mock(spec=CallbackQuery)
        callback.from_user = Mock()
        callback.from_user.id = 12345
        callback.data = "profile_settings"
        callback.message = Mock()
        callback.message.edit_text = AsyncMock()
        callback.answer = AsyncMock()
        return callback
    
    @pytest.fixture
    def mock_state(self):
        """Mock FSM state."""
        state = Mock(spec=FSMContext)
        state.set_state = AsyncMock()
        return state
    
    @pytest.mark.asyncio
    async def test_profile_settings_callback(self, mock_callback_query, mock_state):
        """Test profile settings callback."""
        with patch('keyboards.recipient.get_profile_settings_keyboard') as mock_keyboard:
            mock_keyboard.return_value = Mock()
            
            await profile.profile_settings_callback(mock_callback_query, mock_state)
            
            mock_callback_query.message.edit_text.assert_called_once()
            args = mock_callback_query.message.edit_text.call_args[0]
            # Check for the actual text with emoji and markdown
            assert "Profile Settings" in args[0]


class TestNavigationCallbacks:
    """Test navigation callbacks."""
    
    @pytest.fixture
    def mock_callback_query(self):
        """Mock callback query."""
        callback = Mock(spec=CallbackQuery)
        callback.from_user = Mock()
        callback.from_user.id = 12345
        callback.data = "back_to_menu"
        callback.message = Mock()
        callback.message.edit_text = AsyncMock()
        callback.answer = AsyncMock()
        return callback
    
    @pytest.fixture
    def mock_state(self):
        """Mock FSM state."""
        state = Mock(spec=FSMContext)
        return state
    
    @pytest.mark.asyncio
    async def test_back_to_menu(self, mock_callback_query, mock_state):
        """Test back to menu callback."""
        with patch('handlers_modular.callbacks.navigation.menus.get_main_menu_keyboard') as mock_keyboard:
            mock_keyboard.return_value = Mock()
            
            await menus.back_to_menu(mock_callback_query, mock_state)
            
            mock_callback_query.message.edit_text.assert_called_once()
            args = mock_callback_query.message.edit_text.call_args[0]
            assert "Main Menu" in args[0]
    
    @pytest.mark.asyncio
    async def test_show_settings_callback(self, mock_callback_query, mock_state):
        """Test show settings callback."""
        mock_container = Mock()
        mock_service = Mock()
        mock_prefs = Mock()
        mock_prefs.owner_name = "Test User"
        mock_prefs.location = "Test Location"
        mock_prefs.telegram_notifications = True
        mock_prefs.show_recipient_ui = True
        mock_service.get_user_preferences.return_value = mock_prefs
        mock_container.recipient_service.return_value = mock_service
        
        with patch('handlers_modular.callbacks.navigation.menus.container', mock_container):
            with patch('handlers_modular.callbacks.navigation.menus.get_settings_main_keyboard') as mock_keyboard:
                mock_keyboard.return_value = Mock()
                
                await menus.show_settings_callback(mock_callback_query, mock_state)
                
                mock_callback_query.message.edit_text.assert_called_once()
                args = mock_callback_query.message.edit_text.call_args[0]
                assert "Your Settings" in args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("parsed", [{"title": "Call", "due_time": "2030-01-01T09:00:00Z"}, None])
async def test_voice_task_keeps_the_chat_its_reminder_goes_to(parsed):
    callback = Mock(from_user=Mock(id=5))
    callback.message.chat.id = 77
    callback.message.message_id = 88
    callback.message.edit_text = AsyncMock()
    state = Mock(clear=AsyncMock(), get_data=AsyncMock(return_value={"transcribed_text": "call mum"}))

    with patch.object(actions, "container") as container, \
         patch("composition.initialization.services") as services, \
         patch("helpers.task_responses.handle_task_creation_response", new=AsyncMock()):
        services.get_parsing_service.return_value.parse_content_to_task.return_value = parsed
        await actions.confirm_transcription(callback, state)

    create = container.recipient_task_service.return_value.create_task_for_recipients
    assert create.call_args.kwargs["chat_id"] == 77
    assert create.call_args.kwargs["message_id"] == 88


@pytest.mark.asyncio
async def test_a_refused_model_key_is_said_for_a_typed_and_a_spoken_task():
    from core.exceptions import ModelKeyRefused
    from handlers_modular.message.threading_handler import voice_processing
    from handlers_modular.states import task_creation

    callback = Mock(from_user=Mock(id=5), answer=AsyncMock())
    callback.message.edit_text = AsyncMock()
    message = Mock(from_user=Mock(id=5), text="call mum", reply=AsyncMock())
    state = Mock(clear=AsyncMock(), get_data=AsyncMock(return_value={"transcribed_text": "call mum"}))
    voice_processing[5] = True

    with patch.object(actions, "container") as spoken, patch.object(task_creation, "container") as typed, \
         patch("composition.initialization.services") as services:
        services.get_parsing_service.return_value.parse_content_to_task.side_effect = ModelKeyRefused()
        await actions.confirm_transcription(callback, state)
        await task_creation.handle_task_creation(message, state)

    for said in (callback.message.edit_text, message.reply):
        assert "refused the bot's key" in said.call_args.args[0]
    for container in (spoken, typed):
        container.recipient_task_service.return_value.create_task_for_recipients.assert_not_called()
    assert voice_processing[5] is False  # or the bot would skip this user's next text messages
