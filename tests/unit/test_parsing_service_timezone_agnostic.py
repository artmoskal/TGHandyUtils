"""Unit tests for timezone-agnostic LLM parsing."""

import pytest
from unittest.mock import Mock, patch, MagicMock, create_autospec
from datetime import datetime, timezone, timedelta
from freezegun import freeze_time

from services.parsing_service import ParsingService
from models.unified_recipient import UnifiedUserPreferences, UnifiedUserPreferencesUpdate
from core.exceptions import ParsingError


pytestmark = pytest.mark.unit
class TestTimezoneAgnosticParsing:
    """Test that LLM parsing is timezone-agnostic."""
    
    @pytest.fixture
    def mock_config(self):
        """Mock configuration."""
        config = Mock()
        config.OPENAI_API_KEY = "test-key"
        # Mock the ChatOpenAI import to avoid real OpenAI initialization
        return config
    
    @pytest.fixture
    def mock_preferences_repo(self):
        """Mock user preferences repository."""
        return Mock()
    
    @pytest.fixture
    def parsing_service(self, mock_config, mock_preferences_repo):
        """Create parsing service with mocked dependencies."""
        # Mock the LLM module before creating service
        with patch('services.parsing_service.create_anki_chat_model') as mock_chat_openai:
            mock_chat_openai.return_value = Mock()
            service = ParsingService(mock_config, preferences_repo=mock_preferences_repo)
            # Mock the LLM after creation
            service.llm = Mock()
            return service
    
    @freeze_time("2025-07-14 13:00:00+00:00")
    def test_llm_receives_local_time_only(self, parsing_service):
        """LLM prompt should only contain local time, no UTC or timezone info."""
        # Setup: Portugal user with UTC+1
        parsing_service.preferences_repo.get_preferences.return_value = UnifiedUserPreferences(
            user_id=123,
            location="Portugal",
            utc_offset=1
        )
        
        # Mock LLM response
        mock_llm_response = Mock()
        mock_llm_response.content = '{"title": "Meeting", "due_time": "2025-07-14T14:00:00", "description": "Meeting at 2pm"}'
        mock_llm_response.response_metadata = {}  # Add response_metadata to avoid 'Mock is not iterable' error
        
        # Track what prompt is sent to LLM
        captured_prompt = None
        def capture_prompt(messages):
            nonlocal captured_prompt
            captured_prompt = "\n\n".join(str(message.content) for message in messages)
            return mock_llm_response
        
        with patch.object(parsing_service.llm, 'invoke', side_effect=capture_prompt):
            # Call the service
            parsing_service.parse_content_to_task(
                "meeting at 2pm",
                owner_name="Test User",
                location="Portugal",
                user_id=123
            )
        
        # Verify the prompt
        assert captured_prompt is not None
        
        # Should contain local time (14:00 Portugal time)
        assert "2025-07-14 14:00:00" in captured_prompt or "Current Time: 2025-07-14 14:00:00" in captured_prompt
        
        # Should NOT contain UTC times or timezone info
        assert "UTC" not in captured_prompt
        assert "13:00:00Z" not in captured_prompt
        assert "timezone" not in captured_prompt.lower()
        assert "offset" not in captured_prompt.lower()
        assert "+1" not in captured_prompt
        assert "UTC+1" not in captured_prompt
    
    @freeze_time("2025-07-14 13:00:00+00:00")
    def test_llm_output_interpreted_as_local_time(self, parsing_service):
        """LLM output of '16:00' should be treated as 16:00 local time."""
        # Setup: Portugal user with UTC+1
        parsing_service.preferences_repo.get_preferences.return_value = UnifiedUserPreferences(
            user_id=123,
            location="Portugal", 
            utc_offset=1
        )
        
        # Mock LLM to return 16:00 (no timezone) - 3 hours in future to avoid safeguard
        mock_llm_response = Mock()
        mock_llm_response.content = '{"title": "Meeting", "due_time": "2025-07-14T16:00:00", "description": "Meeting"}'
        mock_llm_response.response_metadata = {}  # Add response_metadata to avoid 'Mock is not iterable' error
        
        with patch.object(parsing_service.llm, 'invoke', return_value=mock_llm_response):
            result = parsing_service.parse_content_to_task(
                "meeting at 4pm",
                owner_name="Test User",
                location="Portugal",
                user_id=123
            )
        
        # Verify: 16:00 Portugal time should become 15:00 UTC
        assert result is not None
        assert result['due_time'] == "2025-07-14T15:00:00Z"
    
    @freeze_time("2025-07-14 12:00:00+00:00")
    def test_local_to_utc_conversion(self, parsing_service):
        """Test conversion of LLM's local time output to UTC using offset."""
        test_cases = [
            # (location, utc_offset, local_time, expected_utc)
            ("Portugal", 1, "2025-07-14T14:00:00", "2025-07-14T13:00:00Z"),
            ("New York", -5, "2025-07-14T14:00:00", "2025-07-14T18:00:00Z"),  # summer time in July
            ("Tokyo", 9, "2025-07-14T23:00:00", "2025-07-14T14:00:00Z"),  # 23:00 Tokyo = 14:00 UTC (2 hours future)
            ("UK", 0, "2025-07-14T14:00:00", "2025-07-14T13:00:00Z"),  # summer time in July
        ]
        
        for location, offset, local_time, expected_utc in test_cases:
            # Setup user preferences
            parsing_service.preferences_repo.get_preferences.return_value = UnifiedUserPreferences(
                user_id=123,
                location=location,
                utc_offset=offset
            )
            
            # Mock LLM response
            mock_llm_response = Mock()
            mock_llm_response.content = f'{{"title": "Task", "due_time": "{local_time}", "description": "Test"}}'
            mock_llm_response.response_metadata = {}  # Add response_metadata to avoid 'Mock is not iterable' error
            
            with patch.object(parsing_service.llm, 'invoke', return_value=mock_llm_response):
                result = parsing_service.parse_content_to_task(
                    "task at 2pm",
                    owner_name="Test User",
                    location=location,
                    user_id=123
                )
            
            assert result is not None
            assert result['due_time'] == expected_utc, f"Failed for {location}: expected {expected_utc}, got {result['due_time']}"
    
    @freeze_time("2026-12-24 10:00:00+00:00")
    @pytest.mark.parametrize("saved, local_time, expected_utc", [
        # Portugal saved with its summer offset: 09:00 in winter is 09:00 UTC, in July 08:00.
        (dict(location="Portugal", utc_offset=1), "2026-12-25T09:00:00", "2026-12-25T09:00:00Z"),
        (dict(location="Portugal", utc_offset=1), "2027-07-01T09:00:00", "2027-07-01T08:00:00Z"),
        # The old migration stored 0 for Warsaw, and -5 for Budapest because it contains "est".
        (dict(location="Warsaw", utc_offset=0), "2026-12-25T09:00:00", "2026-12-25T08:00:00Z"),
        (dict(location="Budapest", utc_offset=-5), "2026-12-25T09:00:00", "2026-12-25T08:00:00Z"),
        (dict(location="Perth, Australia", utc_offset=8), "2026-12-25T09:00:00", "2026-12-25T01:00:00Z"),
        # A saved zone wins, half hours included.
        (dict(location="Home", timezone="Asia/Kolkata"), "2026-12-25T09:00:00", "2026-12-25T03:30:00Z"),
        # An unknown place keeps the offset that was saved for it.
        (dict(location="My village", utc_offset=2), "2026-12-25T09:00:00", "2026-12-25T07:00:00Z"),
    ])
    def test_due_time_uses_the_zone_and_the_due_date(self, parsing_service, saved, local_time, expected_utc):
        prefs = UnifiedUserPreferences(user_id=123, **saved)
        parsing_service.preferences_repo.get_preferences.return_value = prefs
        answer = Mock(content=f'{{"title": "Task", "due_time": "{local_time}", "description": "Test"}}')
        answer.response_metadata = {}
        with patch.object(parsing_service.llm, 'invoke', return_value=answer):
            result = parsing_service.parse_content_to_task("task", user_id=123)

        assert result["due_time"] == expected_utc
        shown = parsing_service.convert_utc_to_local_display(expected_utc, prefs.location, prefs)
        assert "at 09:00" in shown

    @pytest.mark.parametrize("answer, zone", [("Asia/Kolkata", "Asia/Kolkata"), ("5.5", None), ("NONE", None)])
    def test_location_becomes_an_iana_zone_or_nothing(self, parsing_service, answer, zone):
        reply = Mock(content=answer, response_metadata={})
        with patch.object(parsing_service.llm, 'invoke', return_value=reply):
            assert parsing_service.resolve_timezone("My village") == zone
    
    def test_offset_calculation_on_location_update(self, parsing_service):
        """Test UTC offset is calculated when location changes."""
        # Test the offset calculation logic
        test_cases = [
            ("Portugal", 1),
            ("New York", -5),
            ("California", -8),
            ("Tokyo", 9),
            ("UK", 0),
            ("Unknown City", 0),  # Default to UTC
        ]
        
        for location, expected_offset in test_cases:
            # Mock the zoneinfo lookup
            with patch('services.parsing_service.zoneinfo.ZoneInfo') as mock_zoneinfo:
                # Mock timezone object
                mock_tz = Mock()
                mock_local_time = Mock()
                mock_local_time.utcoffset.return_value = timedelta(hours=expected_offset)
                mock_tz.return_value = mock_tz
                mock_zoneinfo.return_value = mock_tz
                
                with patch('services.parsing_service.datetime') as mock_datetime:
                    mock_datetime.now.return_value.astimezone.return_value = mock_local_time
                    
                    offset = parsing_service.get_timezone_offset(location)
            
            assert offset == expected_offset, f"Failed for {location}: expected {expected_offset}, got {offset}"
    
    def test_prompt_has_no_timezone_complexity(self, parsing_service):
        """Test that the prompt template has no timezone-related complexity."""
        # Get the prompt template
        prompt_template = parsing_service.prompt_template.template
        
        # Should NOT contain timezone-related terms
        forbidden_terms = [
            "UTC", "timezone", "offset", "UTC+", "UTC-", 
            "convert", "Calculate in UTC", "timezone_name",
            "timezone_offset", "Current UTC:", "TIME EXAMPLES"
        ]
        
        for term in forbidden_terms:
            assert term not in prompt_template, f"Prompt should not contain '{term}'"
        
        # Should contain local time reference
        assert "Current Time:" in prompt_template or "current_local_time" in prompt_template
        
        # Check input variables
        expected_vars = {"content_message", "owner_name", "current_local_time", "today_date", "tomorrow_date", "is_late_night"}
        actual_vars = set(parsing_service.prompt_template.input_variables)
        assert expected_vars == actual_vars, f"Wrong variables: expected {expected_vars}, got {actual_vars}"
    
    @freeze_time("2025-07-14 14:00:00+00:00")
    def test_future_time_safeguard_with_local_time(self, parsing_service, mock_preferences_repo):
        """Test that the 1-minute future safeguard works with local time conversion."""
        # Setup: User in Portugal (UTC+1)
        mock_preferences_repo.get_preferences.return_value = UnifiedUserPreferences(
            user_id=123,
            location="Portugal",
            utc_offset=1
        )
        
        # LLM returns 15:00 local time (which is right now)
        mock_llm_response = Mock()
        mock_llm_response.content = '{"title": "Task", "due_time": "2025-07-14T15:00:00", "description": "Test"}'
        mock_llm_response.response_metadata = {}  # Add response_metadata to avoid 'Mock is not iterable' error
        
        with patch.object(parsing_service.llm, 'invoke', return_value=mock_llm_response):
            result = parsing_service.parse_content_to_task(
                "task now",
                owner_name="Test User",
                location="Portugal",
                user_id=123
            )
        
        # Should push to tomorrow same time
        assert result is not None
        assert result['due_time'] == "2025-07-15T14:00:00Z"  # Tomorrow 15:00 Portugal = 14:00 UTC
