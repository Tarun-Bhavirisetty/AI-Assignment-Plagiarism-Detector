import os
from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, declarative_base

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(BACKEND_DIR)

# Load backend/.env first, then project root .env (without overriding already-set vars)
load_dotenv(os.path.join(BACKEND_DIR, ".env"))
load_dotenv(os.path.join(ROOT_DIR, ".env"))

DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    default_db = os.path.join(BACKEND_DIR, "metaguard.db")
    DATABASE_URL = f"sqlite:///{default_db}"
elif DATABASE_URL.startswith("sqlite:///./"):
    relative_part = DATABASE_URL[len("sqlite:///./"):]
    candidate = os.path.join(BACKEND_DIR, relative_part)
    DATABASE_URL = f"sqlite:///{candidate}"

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(
    DATABASE_URL,
    connect_args=connect_args
)

SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine
)

Base = declarative_base()

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()