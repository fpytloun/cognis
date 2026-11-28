"""Portable, idempotent bootstrap shared with the formal draft migration."""

from sqlalchemy.engine import Connection

from cognis.store.models import Base


def ensure_document_drafts(connection: Connection) -> None:
    """Install the separate private working-document table."""
    Base.metadata.tables["document_drafts"].create(connection, checkfirst=True)
