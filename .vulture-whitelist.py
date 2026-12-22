"""Names vulture reports as unused although a framework calls or reads them.

Run it with `uvx vulture packages services scripts .vulture-whitelist.py --min-confidence 60`. An entry silences its name in
every file. What the run still prints is a list to judge, since most route handlers and serialized fields have no entry.
"""

# pydantic reads these on a model, or fills the member from the environment.
model_config
DISABLE  # lakehouse/database.py, from RASK_DATABASE_SSLMODE
_one_credential_source  # catalog/core/schema.py, a validator

# Fields of an answer or an event, read when it is serialized.
dataschema  # lakehouse/events/cloud_events.py
overdue  # catalog/services/erasure_obligations.py
versions_kept  # catalog/services/manifest_reclaim.py
via_hidden  # catalog/api/v1/endpoints/table_lineage.py

# Routes, called by FastAPI.
erase_subject  # catalog/api/v1/endpoints/erasure.py
list_warehouses  # catalog/api/v1/endpoints/warehouses.py
set_project_protection  # catalog/api/v1/endpoints/projects.py
set_warehouse_protection  # catalog/api/v1/endpoints/warehouses.py
_echo  # packages/lakehouse/tests/test_shared_body_cap.py

# Read by Alembic in each file of catalog/migrations/versions.
branch_labels
depends_on
down_revision
downgrade

# Read by pytest.
pytestmark
respx_allows_unused_routes  # conftest.py, a fixture
