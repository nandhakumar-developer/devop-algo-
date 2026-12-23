from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import JSON, Column, Integer, String, UniqueConstraint
from sqlalchemy.orm import declarative_base, sessionmaker

from database.engine_factory import create_db_engine

Base = declarative_base()
engine = create_db_engine()
Session = sessionmaker(bind=engine)


def now():
    return datetime.now(UTC).isoformat()


class ParameterTemplate(Base):
    __tablename__ = "strategy_parameter_templates"
    __table_args__ = (UniqueConstraint("owner", "kind", "name_key"),)

    id = Column(String(32), primary_key=True, default=lambda: uuid4().hex)
    owner = Column(String(80), nullable=False)
    kind = Column(String(10), nullable=False)
    name = Column(String(64), nullable=False)
    name_key = Column(String(192), nullable=False)
    config = Column(JSON, nullable=False)
    created_at = Column(String(40), nullable=False, default=now)
    updated_at = Column(String(40), nullable=False, default=now, onupdate=now)
    version = Column(Integer, nullable=False, default=1)
    __mapper_args__ = {"version_id_col": version}

    def serialize(self):
        return {
            key: getattr(self, key)
            for key in ("id", "kind", "name", "config", "created_at", "updated_at", "version")
        }


def init_db():
    Base.metadata.create_all(engine)
