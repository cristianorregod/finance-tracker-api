"""Migration failures. They abort the run before anything is committed."""

from app.core.errors import DomainError


class MigrationError(DomainError):
    code = "migration_error"


class LegacySourceError(MigrationError):
    """The legacy database is missing or does not have the expected shape."""


class ConfigError(MigrationError):
    """The migration settings file is missing, malformed or inconsistent."""
