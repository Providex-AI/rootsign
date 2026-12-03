"""Store the SDK version that recorded each session.

Revision ID: 0008_session_sdk_version
Revises: 0007_session_seal
Create Date: 2026-12-03

Every envelope carries `sdk_version`, and the JSONL backend keeps it on every
line, but the PostgreSQL store dropped it, so nothing said which RootSign
recorded a stored session. It is taken from SESSION_OPEN: one session is
recorded by one SDK. Provenance, not evidence: it is in neither the hash chain
nor the seal.

Additive and nullable: sessions opened before this revision have no version,
and NULL says exactly that. Forward-only per project policy.
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0008_session_sdk_version"
down_revision: Union[str, None] = "0007_session_seal"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("sessions", sa.Column("sdk_version", sa.String(64), nullable=True))


def downgrade() -> None:
    raise RuntimeError("Downgrade not permitted — forward-only migration policy")
