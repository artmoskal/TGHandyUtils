"""Custom exceptions for the application."""

class TGHandyUtilsException(Exception):
    """Base exception for TGHandyUtils application."""
    pass

class ConfigurationError(TGHandyUtilsException):
    """Raised when configuration is invalid."""
    pass

class DatabaseError(TGHandyUtilsException):
    """Raised when database operations fail."""
    pass

class PlatformError(TGHandyUtilsException):
    """Raised when platform operations fail."""
    pass

class ValidationError(TGHandyUtilsException):
    """Raised when validation fails."""
    pass

class TaskCreationError(PlatformError):
    """Raised when task creation fails."""
    pass

class TranscriptionError(TGHandyUtilsException):
    """Raised when voice transcription fails."""
    pass

class ParsingError(TGHandyUtilsException):
    """Raised when content parsing fails."""
    pass

class ModelKeyRefused(ParsingError):
    """The model provider refused the bot's own key. The text is for the user."""

    def __init__(self) -> None:
        super().__init__("The AI service refused the bot's key, so your message was not read and no task was created. "
                         "The bot's owner has to replace the key.")

class OAuthError(TGHandyUtilsException):
    """Raised when OAuth operations fail."""
    pass

class SharingError(TGHandyUtilsException):
    """Raised when sharing operations fail."""
    pass