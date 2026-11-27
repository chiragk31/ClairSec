"""
Migration v004_project_env_vars: Backfill per-project environment variables and
isolation failure classification fields on projects collection.
"""
from __future__ import annotations

import logging
from motor.motor_asyncio import AsyncIOMotorDatabase

logger = logging.getLogger(__name__)

MIGRATION_ID = "v004_project_env_vars"


async def upgrade(db: AsyncIOMotorDatabase) -> None:
    """Run migration v004_project_env_vars forward."""
    logger.info("Running migration %s...", MIGRATION_ID)
    projects_col = db["projects"]
    result = await projects_col.update_many(
        {"env_vars": {"$exists": False}},
        {"$set": {"env_vars": {}, "suggested_env_vars": []}},
    )
    logger.info("Migration %s updated %d projects.", MIGRATION_ID, result.modified_count)
