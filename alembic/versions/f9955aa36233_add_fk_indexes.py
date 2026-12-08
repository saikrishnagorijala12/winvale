"""add indexes on foreign key columns

Revision ID: f9955aa36233
Revises: 67360b96260b
Create Date: 2026-12-08 18:30:00.000000

Postgres does not index foreign key columns automatically. Without these,
every delete from cpl_list / jobs / product_master scans modification_action
(and product_dim) once per deleted row to enforce ON DELETE SET NULL / CASCADE.

The client_id indexes also serve the app's per-client lookups and the FK
check when a client_profiles row is deleted.

Built CONCURRENTLY (no write lock) and IF NOT EXISTS, since the first four
were already created by hand on the RDS database on 2026-12-08.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'f9955aa36233'
down_revision: Union[str, Sequence[str], None] = '67360b96260b'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = 'dev'

INDEXES = [
    ('ix_modification_action_cpl_id', 'modification_action', 'cpl_id'),
    ('ix_modification_action_product_id', 'modification_action', 'product_id'),
    ('ix_modification_action_job_id', 'modification_action', 'job_id'),
    ('ix_product_dim_product_id', 'product_dim', 'product_id'),
    ('ix_modification_action_client_id', 'modification_action', 'client_id'),
    ('ix_cpl_list_client_id', 'cpl_list', 'client_id'),
]


def upgrade() -> None:
    """Upgrade schema."""
    # CREATE INDEX CONCURRENTLY cannot run inside a transaction.
    with op.get_context().autocommit_block():
        for name, table, column in INDEXES:
            op.create_index(
                name, table, [column],
                schema=SCHEMA,
                if_not_exists=True,
                postgresql_concurrently=True,
            )


def downgrade() -> None:
    """Downgrade schema."""
    with op.get_context().autocommit_block():
        for name, table, _ in reversed(INDEXES):
            op.drop_index(
                name, table_name=table,
                schema=SCHEMA,
                if_exists=True,
                postgresql_concurrently=True,
            )
