import os

from sqlalchemy import create_engine

from search_engine.bootstrap.environment import settings

from . import migrate

if __name__ == "__main__":
    migrate(create_engine(settings(os.environ)["SEARCH_DATABASE_URL"], hide_parameters=True))
