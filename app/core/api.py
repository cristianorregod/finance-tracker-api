"""HTTP building blocks shared by every router."""

from typing import Annotated

from fastapi import Path
from pydantic import Field

# Ids are SQLite integers (signed 64-bit); larger values would overflow the driver.
MAX_DB_INTEGER = 2**63 - 1

# A resource id taken from the URL path.
ResourceId = Annotated[int, Path(ge=1, le=MAX_DB_INTEGER)]
# A reference to another resource inside a request body.
ReferenceId = Annotated[int, Field(ge=1, le=MAX_DB_INTEGER)]
