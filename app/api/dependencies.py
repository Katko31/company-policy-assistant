"""FastAPI dependencies.

Every injection point lives here: routes request their dependencies from this
module and know nothing about how the objects are built. The same indirection
lets tests swap real clients for stubs through `app.dependency_overrides`.
"""

from typing import Annotated

from fastapi import Depends

from app.core.config import Settings, get_settings

SettingsDep = Annotated[Settings, Depends(get_settings)]
"""Application settings."""
