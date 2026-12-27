"""Run the ingest server: python -m ingest"""

import logging
import sys

import uvicorn
from pydantic import ValidationError

from ingest.app import create_app
from ingest.config import Settings
from ingest.store import PostgresJobStore


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        settings = Settings()
    except ValidationError as e:
        print(f"invalid configuration:\n{e}", file=sys.stderr)
        return 1
    if settings.database_url is None:
        print("INGEST_DATABASE_URL is required", file=sys.stderr)
        return 1

    store = PostgresJobStore(settings.database_url.get_secret_value())
    store.open()
    try:
        store.init_schema()
        uvicorn.run(create_app(settings, store), host=settings.host, port=settings.port)
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
