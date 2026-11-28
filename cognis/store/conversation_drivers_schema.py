"""Portable, idempotent bootstrap shared with the conversation driver migration."""

from sqlalchemy.engine import Connection

from cognis.store.models import Base


def ensure_conversation_drivers(connection: Connection) -> None:
    """Install the conversation driver table and its indexes."""
    Base.metadata.tables["conversation_drivers"].create(connection, checkfirst=True)
