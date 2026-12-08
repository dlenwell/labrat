# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Add paired wall displays that show Observations without a sign-in."""

from typing import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "0020_displays"
down_revision: str | None = "0019_exporter_targets"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create ``displays``: waiting codes and browser keys (as digests) and paired screens.

    Nothing existing changes.
    """
    if sa.inspect(op.get_bind()).has_table("displays"):
        return
    op.create_table(
        "displays",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(length=80), nullable=True),
        sa.Column("code_digest", sa.String(length=64), nullable=True, unique=True),
        sa.Column("key_digest", sa.String(length=64), nullable=False),
        sa.Column("code_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("paired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("paired_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.current_timestamp()),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    """Drop the displays; paired screens return to their pairing page."""
    if sa.inspect(op.get_bind()).has_table("displays"):
        op.drop_table("displays")
