"""Portable, idempotent bootstrap shared with the document access and labels migration."""

from sqlalchemy.engine import Connection

from cognis.store.models import Base

CONTENT_METADATA_TABLES = ("content_access", "content_labels")


def ensure_content_metadata(connection: Connection) -> None:
    """Install the document access and label tables with their indexes."""
    for name in CONTENT_METADATA_TABLES:
        Base.metadata.tables[name].create(connection, checkfirst=True)
