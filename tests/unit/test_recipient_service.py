"""Unit tests for recipient service using Factory Boy with real database integration.

This module tests the RecipientService with real database operations and Factory Boy
objects, replacing the previous mock-based testing that hid implementation bugs.
"""

import pytest

pytestmark = pytest.mark.unit


# Import database and service components
from database.connection import DatabaseManager
from database.migrations import ensure_database_ready
from database.unified_recipient_repository import UnifiedRecipientRepository
from database.user_preferences_repository import UserPreferencesRepository
from services.recipient_service import RecipientService

# Import Factory Boy factories
from tests.factories import (
    UnifiedRecipientFactory,
    SharedRecipientFactory,
    PersonalRecipientFactory,
    TodoistRecipientFactory,
    TrelloRecipientFactory,
    TodoistSharedRecipientFactory,
    TrelloSharedRecipientFactory,
    DisabledRecipientFactory,
    MultiPlatformRecipientFactory
)

# Import models
from models.unified_recipient import UnifiedRecipient
from models.parameter_objects import RecipientCreationData, SharedRecipientCreationData


class TestRecipientService:
    """Test cases for RecipientService with real database integration."""

    @pytest.fixture(autouse=True)
    def isolated_database(self, tmp_path):
        """Give every test a fully migrated database with no cross-run state."""

        database_path = tmp_path / "tasks.db"
        assert ensure_database_ready(str(database_path))
        self.db_manager = DatabaseManager(str(database_path))
        self.recipient_repo = UnifiedRecipientRepository(self.db_manager)
        self.preferences_repo = UserPreferencesRepository(self.db_manager)
        self.recipient_service = RecipientService(self.recipient_repo, self.preferences_repo)

        # Test user ID for isolation
        self.test_user_id = 888888888  # Unique ID to avoid conflicts

    def test_get_all_recipients_returns_all_types(self):
        """Test getting all recipients returns both personal and shared."""
        # Create mixed recipients using factories
        personal_todoist = TodoistRecipientFactory(
            user_id=self.test_user_id,
            is_personal=True,
            name="My Personal Todoist"
        )
        shared_trello = TrelloSharedRecipientFactory(
            user_id=self.test_user_id,
            is_personal=False,
            name="Shared Team Trello"
        )
        
        # Persist to database
        self.recipient_repo.add_recipient(self.test_user_id, personal_todoist)
        self.recipient_repo.add_recipient(self.test_user_id, shared_trello)
        
        # Test real service logic
        recipients = self.recipient_service.get_all_recipients(self.test_user_id)
        
        # Verify both recipients returned
        assert len(recipients) == 2
        names = {r.name for r in recipients}
        assert "My Personal Todoist" in names
        assert "Shared Team Trello" in names
        
        # Verify both personal and shared types present
        is_personal_values = {r.is_personal for r in recipients}
        assert is_personal_values == {True, False}
    
    def test_get_enabled_recipients_filters_correctly(self):
        """Test getting enabled recipients filters out disabled ones."""
        # Create enabled and disabled recipients
        enabled_recipient = TodoistRecipientFactory(
            user_id=self.test_user_id,
            enabled=True,
            name="Enabled Recipient"
        )
        disabled_recipient = DisabledRecipientFactory(
            user_id=self.test_user_id,
            enabled=False,
            name="Disabled Recipient"
        )
        
        # Persist to database
        self.recipient_repo.add_recipient(self.test_user_id, enabled_recipient)
        self.recipient_repo.add_recipient(self.test_user_id, disabled_recipient)
        
        # Test filtering logic
        enabled_recipients = self.recipient_service.get_enabled_recipients(self.test_user_id)
        all_recipients = self.recipient_service.get_all_recipients(self.test_user_id)
        
        # Verify filtering works correctly
        assert len(all_recipients) == 2
        assert len(enabled_recipients) == 1
        assert enabled_recipients[0].name == "Enabled Recipient"
        assert enabled_recipients[0].enabled is True
    
    def test_get_personal_recipients_filters_by_is_personal_true(self):
        """Test getting personal recipients filters by is_personal=True."""
        # Create personal and shared recipients
        personal_recipient = PersonalRecipientFactory(
            user_id=self.test_user_id,
            is_personal=True,
            name="Personal Account"
        )
        shared_recipient = SharedRecipientFactory(
            user_id=self.test_user_id,
            is_personal=False,
            name="Shared Account"
        )
        
        # Persist to database
        self.recipient_repo.add_recipient(self.test_user_id, personal_recipient)
        self.recipient_repo.add_recipient(self.test_user_id, shared_recipient)
        
        # Test personal filtering
        personal_recipients = self.recipient_service.get_personal_recipients(self.test_user_id)
        
        # Verify only personal recipients returned
        assert len(personal_recipients) == 1
        assert personal_recipients[0].is_personal is True
        assert personal_recipients[0].name == "Personal Account"
    
    def test_get_shared_recipients_filters_by_is_personal_false(self):
        """Test getting shared recipients filters by is_personal=False.
        
        CRITICAL: This tests the shared account filtering that was at the
        center of the shared account creation bug.
        """
        # Create personal and shared recipients
        personal_recipient = PersonalRecipientFactory(
            user_id=self.test_user_id,
            is_personal=True,
            name="Personal Account"
        )
        shared_recipient = SharedRecipientFactory(
            user_id=self.test_user_id,
            is_personal=False,
            name="Shared Account"
        )
        
        # Persist to database
        self.recipient_repo.add_recipient(self.test_user_id, personal_recipient)
        self.recipient_repo.add_recipient(self.test_user_id, shared_recipient)
        
        # Test shared filtering
        shared_recipients = self.recipient_service.get_shared_recipients(self.test_user_id)
        
        # Verify only shared recipients returned
        assert len(shared_recipients) == 1
        assert shared_recipients[0].is_personal is False
        assert shared_recipients[0].name == "Shared Account"
    
    def test_get_default_recipients_only_returns_personal_enabled(self):
        """Test default recipients only returns recipients marked as default.
        
        CRITICAL: This tests the core logic determining which recipients
        get automatic task creation vs manual confirmation.
        """
        # Create recipients with explicit is_default settings
        default_recipient1 = PersonalRecipientFactory(
            user_id=self.test_user_id,
            is_personal=True,
            is_default=True,
            enabled=True,
            name="Default Recipient 1"
        )
        default_recipient2 = PersonalRecipientFactory(
            user_id=self.test_user_id,
            is_personal=True,
            is_default=True,
            enabled=True,
            name="Default Recipient 2"
        )
        non_default_personal = PersonalRecipientFactory(
            user_id=self.test_user_id,
            is_personal=True,
            is_default=False,
            enabled=True,
            name="Non-default Personal"
        )
        shared_recipient = SharedRecipientFactory(
            user_id=self.test_user_id,
            is_personal=False,
            is_default=True,  # Even if marked default, shared shouldn't be in defaults
            enabled=True,
            name="Shared Recipient"
        )
        disabled_default = PersonalRecipientFactory(
            user_id=self.test_user_id,
            is_personal=True,
            is_default=True,
            enabled=False,  # Disabled, so shouldn't be in defaults
            name="Disabled Default"
        )
        
        # Persist all recipients
        recipients = [default_recipient1, default_recipient2, non_default_personal, 
                     shared_recipient, disabled_default]
        for recipient in recipients:
            self.recipient_repo.add_recipient(self.test_user_id, recipient)
        
        # Test default recipient logic
        default_recipients = self.recipient_service.get_default_recipients(self.test_user_id)
        all_recipients = self.recipient_service.get_all_recipients(self.test_user_id)
        
        # Verify only is_default=True AND enabled recipients in defaults
        assert len(all_recipients) == 5
        assert len(default_recipients) == 3  # Both personal defaults + shared default
        
        default_names = [r.name for r in default_recipients]
        assert "Default Recipient 1" in default_names
        assert "Default Recipient 2" in default_names
        assert "Shared Recipient" in default_names  # Shared can be default too
        assert "Non-default Personal" not in default_names
        assert "Disabled Default" not in default_names
        
        for recipient in default_recipients:
            assert recipient.is_default is True
            assert recipient.enabled is True
    
    def test_get_default_recipients_empty_when_no_personal(self):
        """Test default recipients returns empty when only shared recipients exist."""
        # Create only shared recipients
        shared_todoist = TodoistSharedRecipientFactory(
            user_id=self.test_user_id,
            is_personal=False
        )
        shared_trello = TrelloSharedRecipientFactory(
            user_id=self.test_user_id,
            is_personal=False
        )
        
        # Persist to database
        self.recipient_repo.add_recipient(self.test_user_id, shared_todoist)
        self.recipient_repo.add_recipient(self.test_user_id, shared_trello)
        
        # Test default recipients with shared-only user
        default_recipients = self.recipient_service.get_default_recipients(self.test_user_id)
        all_recipients = self.recipient_service.get_all_recipients(self.test_user_id)
        
        # Should have no defaults for shared-only user
        assert len(all_recipients) == 2
        assert len(default_recipients) == 0
    
    def test_get_recipient_by_id_returns_correct_recipient(self):
        """Test getting specific recipient by ID."""
        # Create test recipient
        test_recipient = TodoistRecipientFactory(
            user_id=self.test_user_id,
            name="Test Specific Recipient"
        )
        
        # Persist and get ID
        recipient_id = self.recipient_repo.add_recipient(self.test_user_id, test_recipient)
        
        # Test retrieval by ID
        retrieved_recipient = self.recipient_service.get_recipient_by_id(self.test_user_id, recipient_id)
        
        # Verify correct recipient returned
        assert retrieved_recipient is not None
        assert retrieved_recipient.id == recipient_id
        assert retrieved_recipient.name == "Test Specific Recipient"
        assert retrieved_recipient.user_id == self.test_user_id
    
    def test_get_recipient_by_id_returns_none_for_nonexistent(self):
        """Test getting non-existent recipient returns None."""
        # Test with non-existent ID
        retrieved_recipient = self.recipient_service.get_recipient_by_id(self.test_user_id, 99999)
        
        # Should return None for non-existent recipient
        assert retrieved_recipient is None
    
    def test_add_personal_recipient_creates_with_is_personal_true(self):
        """Test adding personal recipient creates with is_personal=True."""
        # Add personal recipient through service
        recipient_data = RecipientCreationData(
            name="Service Created Personal",
            platform_type="todoist",
            credentials="test_personal_token"
        )
        recipient_id = self.recipient_service.add_personal_recipient(self.test_user_id, recipient_data)
        
        # Verify creation via database query
        created_recipient = self.recipient_repo.get_recipient_by_id(self.test_user_id, recipient_id)
        
        # Verify personal recipient properties
        assert created_recipient is not None
        assert created_recipient.is_personal is True
        assert created_recipient.enabled is True
        assert created_recipient.name == "Service Created Personal"
        assert created_recipient.platform_type == "todoist"
        
        # Verify it appears in defaults
        default_recipients = self.recipient_service.get_default_recipients(self.test_user_id)
        assert len(default_recipients) == 1
        assert default_recipients[0].id == recipient_id
    
    def test_add_shared_recipient_creates_with_is_personal_false(self):
        """Test adding shared recipient creates with is_personal=False.
        
        CRITICAL: This tests the shared account creation bug fix.
        The service must properly create shared recipients with is_personal=False.
        """
        # Add shared recipient through service
        recipient_data = SharedRecipientCreationData(
            name="Service Created Shared",
            platform_type="trello",
            credentials="test_shared_token",
            shared_by_info="friend@example.com"
        )
        recipient_id = self.recipient_service.add_shared_recipient(self.test_user_id, recipient_data)
        
        # Verify creation via database query
        created_recipient = self.recipient_repo.get_recipient_by_id(self.test_user_id, recipient_id)
        
        # CRITICAL: Verify shared recipient properties
        assert created_recipient is not None
        assert created_recipient.is_personal is False  # THIS WAS THE BUG
        assert created_recipient.enabled is True
        assert created_recipient.name == "Service Created Shared"
        assert created_recipient.platform_type == "trello"
        
        # Verify shared_by info in platform_config
        assert created_recipient.platform_config is not None
        assert created_recipient.platform_config.get('shared_by') == "friend@example.com"
        
        # Verify it does NOT appear in defaults
        default_recipients = self.recipient_service.get_default_recipients(self.test_user_id)
        assert len(default_recipients) == 0
        
        # But appears in shared recipients
        shared_recipients = self.recipient_service.get_shared_recipients(self.test_user_id)
        assert len(shared_recipients) == 1
        assert shared_recipients[0].id == recipient_id
    
    def test_add_shared_recipient_with_platform_config_merges_shared_by(self):
        """Test shared recipient creation merges shared_by into existing platform_config."""
        # Add shared recipient with existing platform config
        recipient_data = SharedRecipientCreationData(
            name="Shared With Config",
            platform_type="trello",
            credentials="test_token",
            platform_config={"board_id": "existing_board"},
            shared_by_info="collaborator@example.com"
        )
        recipient_id = self.recipient_service.add_shared_recipient(self.test_user_id, recipient_data)
        
        # Verify platform config merge
        created_recipient = self.recipient_repo.get_recipient_by_id(self.test_user_id, recipient_id)
        
        assert created_recipient.platform_config['board_id'] == "existing_board"
        assert created_recipient.platform_config['shared_by'] == "collaborator@example.com"
    
    def test_platform_type_diversity_with_factory_boy(self):
        """Test that Factory Boy creates diverse platform types correctly."""
        # Create recipients for all supported platforms
        platform_recipients = MultiPlatformRecipientFactory.create_all_platforms(
            self.test_user_id, 
            is_personal=True
        )
        
        # Persist all recipients
        recipient_ids = []
        for recipient in platform_recipients:
            recipient_id = self.recipient_repo.add_recipient(self.test_user_id, recipient)
            recipient_ids.append(recipient_id)
        
        # Verify platform diversity
        all_recipients = self.recipient_service.get_all_recipients(self.test_user_id)
        platforms = {r.platform_type for r in all_recipients}
        
        assert platforms == {'todoist', 'trello'}
        
        # Verify platform-specific configurations
        for recipient in all_recipients:
            if recipient.platform_type == 'todoist':
                # Todoist should have realistic token
                assert len(recipient.credentials) == 40
            elif recipient.platform_type == 'trello':
                # Trello should have UUID-like credentials
                assert '-' in recipient.credentials  # UUID format
    
    def test_realistic_factory_data_integration(self):
        """Test that Factory Boy creates realistic data that integrates properly."""
        # Create batch of varied recipients with explicit is_default settings
        recipients = [
            TodoistRecipientFactory(user_id=self.test_user_id, is_default=True),
            TrelloRecipientFactory(user_id=self.test_user_id, is_default=False),
            SharedRecipientFactory(user_id=self.test_user_id, is_default=True),
            DisabledRecipientFactory(user_id=self.test_user_id, is_default=False)
        ]
        
        # Persist and verify integration
        for recipient in recipients:
            recipient_id = self.recipient_repo.add_recipient(self.test_user_id, recipient)
            
            # Test service integration with factory-created data
            retrieved = self.recipient_service.get_recipient_by_id(self.test_user_id, recipient_id)
            
            # Verify factory data is realistic and valid
            assert len(retrieved.name) > 0
            assert len(retrieved.credentials) > 10
            assert retrieved.platform_type in ['todoist', 'trello']
            assert isinstance(retrieved.is_personal, bool)
            assert isinstance(retrieved.enabled, bool)
            
            # Test service filtering works with factory data
            # Only recipients with is_default=True AND enabled=True should be in defaults
            defaults = self.recipient_service.get_default_recipients(self.test_user_id)
            if retrieved.is_default and retrieved.enabled:
                assert any(r.id == recipient_id for r in defaults)
            else:
                assert not any(r.id == recipient_id for r in defaults)
            
            if not retrieved.is_personal:
                shared = self.recipient_service.get_shared_recipients(self.test_user_id)
                assert any(r.id == recipient_id for r in shared)

    def test_update_location_injects_config_and_threads_to_parsing(self):
        """Regression: RecipientService must accept config; update_location must not AttributeError."""
        from unittest.mock import Mock, patch
        config = Mock()
        prefs_repo = Mock()
        prefs_repo.get_preferences.return_value = Mock()
        prefs_repo.update_preferences.return_value = True
        service = RecipientService(Mock(), prefs_repo, config=config)
        assert service.config is config
        with patch("services.parsing_service.ParsingService") as parsing_cls:
            parsing_cls.return_value.resolve_timezone.return_value = "Asia/Kolkata"
            result = service.update_location(user_id=1, location="India")
        assert result is True
        saved = prefs_repo.update_preferences.call_args.args[1]
        assert (saved.location, saved.timezone, saved.utc_offset) == ("India", "Asia/Kolkata", 5)
        parsing_cls.assert_called_once_with(config, prefs_repo)

    def test_update_location_without_config_fails_loud(self):
        """Regression: missing config raises a clear error, not a cryptic AttributeError."""
        from unittest.mock import Mock
        service = RecipientService(Mock(), Mock())  # config defaults to None
        with pytest.raises(RuntimeError, match="config"):
            service.update_location(user_id=1, location="Portugal")


async def test_delete_all_data_removes_cards_media_and_run_records(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from models.anki import AnkiCard
    from services.content import anki_buffer
    from services.content.anki_generation_graph import AnkiGenerationGraph
    from services.content.anki_source import build_content_source

    records = tmp_path / "records"
    cards = Mock()
    cards.extract_cards.return_value = [AnkiCard(question="Q", answer="A")]
    graph = AnkiGenerationGraph(cards, observation_bundle_dir=str(records), capture_observation_detail_text=True)
    kept = []
    for user_id in (31, 310):
        await graph.run(build_content_source([("U", "private text")], user_id=user_id, owner_name="U"))
        kept.append(graph.last_observation_bundle_path())
        media = tmp_path / "data/temp_cache/anki" / str(user_id) / "photo.jpg"
        media.parent.mkdir(parents=True)
        media.write_bytes(b"x")
        anki_buffer.add(user_id, [AnkiCard(question="Q", answer="A")], [])

    monkeypatch.chdir(tmp_path)
    service = RecipientService(Mock(), Mock(), config=SimpleNamespace(ANKI_OBSERVATION_DIR=str(records)))
    service.delete_all_user_data(31)

    [left] = records.iterdir()
    assert kept[1].startswith(str(left))  # the other user's record, although 310 starts with 31
    assert [path.name for path in (tmp_path / "data/temp_cache/anki").iterdir()] == ["310"]
    assert (anki_buffer.count(31), anki_buffer.count(310)) == (0, 1)
    anki_buffer.clear(310)
