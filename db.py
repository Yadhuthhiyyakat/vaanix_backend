import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from dotenv import load_dotenv
import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

load_dotenv(Path(__file__).resolve().parent / ".env")

_pool: ConnectionPool | None = None

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS public.languages (
  code    TEXT PRIMARY KEY,
  name    TEXT NOT NULL UNIQUE,
  enabled BOOLEAN NOT NULL DEFAULT true
);

CREATE TABLE IF NOT EXISTS public.callers (
  phone              TEXT PRIMARY KEY,
  user_id            TEXT NOT NULL,
  member_id          TEXT NOT NULL,
  member_name        TEXT,
  email_id           TEXT NOT NULL,
  preferred_language TEXT DEFAULT 'English',
  updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.sports (
  activity_id INTEGER PRIMARY KEY,
  name        TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS public.courts (
  court_id    INTEGER PRIMARY KEY,
  activity_id INTEGER NOT NULL REFERENCES public.sports (activity_id),
  court_name  TEXT NOT NULL,
  UNIQUE (court_id, activity_id)
);

CREATE TABLE IF NOT EXISTS public.slots (
  slot_id   INTEGER PRIMARY KEY,
  slot_name TEXT NOT NULL,
  from_time TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS public.court_slots (
  court_id INTEGER NOT NULL REFERENCES public.courts (court_id),
  slot_id  INTEGER NOT NULL REFERENCES public.slots (slot_id),
  PRIMARY KEY (court_id, slot_id)
);

CREATE TABLE IF NOT EXISTS public.keyterms (
  term TEXT PRIMARY KEY
);

CREATE SEQUENCE IF NOT EXISTS public.booking_ref_seq START 100001;

CREATE TABLE IF NOT EXISTS public.bookings (
  id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  reference   TEXT NOT NULL UNIQUE DEFAULT ('IC-' || nextval('public.booking_ref_seq')),
  member_id   TEXT NOT NULL,
  user_id     TEXT NOT NULL,
  activity_id INTEGER NOT NULL REFERENCES public.sports (activity_id),
  court_id    INTEGER NOT NULL REFERENCES public.courts (court_id),
  slot_id     INTEGER NOT NULL REFERENCES public.slots (slot_id),
  date_from   DATE NOT NULL,
  status      TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('confirmed', 'cancelled')),
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),

  FOREIGN KEY (court_id, activity_id) REFERENCES public.courts (court_id, activity_id),
  FOREIGN KEY (court_id, slot_id) REFERENCES public.court_slots (court_id, slot_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_unique_court_slot_date
  ON public.bookings (court_id, slot_id, date_from)
  WHERE status = 'confirmed';

CREATE UNIQUE INDEX IF NOT EXISTS idx_unique_member_sport_date
  ON public.bookings (member_id, activity_id, date_from)
  WHERE status = 'confirmed';

ALTER TABLE public.languages   ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.callers     ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.sports      ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.courts      ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.slots       ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.court_slots ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.keyterms    ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.bookings    ENABLE ROW LEVEL SECURITY;
"""


def _get_pool() -> ConnectionPool:
    """Lazily initialize a shared Postgres connection pool against Supabase DATABASE_URL."""
    global _pool
    if _pool is None:
        dsn = os.getenv("DATABASE_URL")
        if not dsn:
            raise RuntimeError("Missing DATABASE_URL in environment or .env for Supabase Postgres.")
        _pool = ConnectionPool(
            conninfo=dsn,
            min_size=1,
            max_size=5,
            kwargs={
                "row_factory": dict_row,
                # Safe with Supabase Transaction Pooler (port 6543) as well as Session Pooler
                "prepare_threshold": None,
            },
        )
    return _pool


def close_pool() -> None:
    """Close the Postgres connection pool cleanly on server shutdown."""
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


@contextmanager
def get_conn() -> Iterator[psycopg.Connection]:
    """Borrow a pooled Postgres connection with automatic commit/rollback."""
    with _get_pool().connection() as conn:
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def init_db() -> None:
    """Ensure schema tables and double-booking protection indexes exist without seeding demo data."""
    with get_conn() as conn:
        for statement in (stmt.strip() for stmt in SCHEMA_SQL.split(";") if stmt.strip()):
            conn.execute(statement)
