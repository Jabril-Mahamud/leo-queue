import os

# app.db builds its engine from DATABASE_URL at import; the tests swap in their own below
os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ["LEO_QUEUE_TOKEN"] = "test-token"

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import judge
from app.db import Base, get_db
from app.main import app


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False)()
    yield session
    session.close()


@pytest.fixture(autouse=True)
def no_judge(monkeypatch):
    # No Ollama in tests: the judge says normal unless a test replaces it
    monkeypatch.setattr(judge, "pick_difficulty", lambda text: "normal")
    monkeypatch.setattr(judge, "pick_worker", lambda task, cloud_allowed: None)


@pytest.fixture
def client(db):
    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app, headers={"Authorization": "Bearer test-token"}) as c:
        yield c
    app.dependency_overrides.clear()
