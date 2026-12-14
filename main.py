from contextlib import asynccontextmanager
from datetime import datetime, timezone
import re
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
import psycopg
from pydantic import BaseModel

try:
    from .db import close_pool, get_conn, init_db
except ImportError:
    from db import close_pool, get_conn, init_db


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield
    close_pool()


app = FastAPI(title="Vaani X India Club Booking API", version="0.2.0", lifespan=lifespan)


class KeytermRequest(BaseModel):
    term: str


class LanguageUpdateRequest(BaseModel):
    phone: str
    language: str


class CreateBookingRequest(BaseModel):
    user_id: str
    member_id: str
    email_id: Optional[str] = None
    gsm: Optional[str] = None
    activity: int
    court_id: int
    slot_id: int
    date_from: str
    booking_date: Optional[str] = None
    gender: Optional[str] = "male"
    no_of_members: Optional[int] = 1
    no_of_guests: Optional[int] = 0
    is_bot: Optional[bool] = True


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _normalize_phone(phone: str) -> str:
    cleaned = re.sub(r"[\s()-]", "", phone.strip())
    return cleaned or "+971500000001"


def _get_or_create_caller(conn: psycopg.Connection, raw_phone: str) -> dict:
    """Fetch caller by phone or create a new caller record automatically without auth."""
    phone = _normalize_phone(raw_phone)
    row = conn.execute("SELECT * FROM public.callers WHERE phone = %s", (phone,)).fetchone()
    if row:
        return dict(row)

    suffix = re.sub(r"\D", "", phone)[-4:] or "9999"
    conn.execute(
        """
        INSERT INTO public.callers
            (phone, user_id, member_id, member_name, email_id, preferred_language, updated_at)
        VALUES (%s, %s, %s, %s, %s, 'English', %s)
        ON CONFLICT (phone) DO NOTHING
        """,
        (
            phone,
            f"user-{suffix}",
            f"IC-{suffix}",
            f"Member {suffix}",
            f"member{suffix}@example.com",
            _utc_now(),
        ),
    )
    row = conn.execute("SELECT * FROM public.callers WHERE phone = %s", (phone,)).fetchone()
    return dict(row)


def _table_exists(conn: psycopg.Connection, table_name: str) -> bool:
    row = conn.execute("SELECT to_regclass(%s) AS reg", (f"public.{table_name}",)).fetchone()
    return bool(row and row["reg"])


def _query_courts_with_slots(
    conn: psycopg.Connection,
    booking_date: str,
    activity_id: Optional[int] = None,
    court_id: Optional[int] = None,
) -> list[dict]:
    """Return courts with their open (unbooked) slots for a given date."""
    filters = []
    params: list = []
    if activity_id is not None:
        filters.append("c.activity_id = %s")
        params.append(activity_id)
    if court_id is not None:
        filters.append("c.court_id = %s")
        params.append(court_id)

    where_sql = f"WHERE {' AND '.join(filters)}" if filters else ""
    courts = conn.execute(
        f"SELECT c.court_id, c.court_name FROM public.courts c {where_sql} ORDER BY c.court_id",
        params,
    ).fetchall()

    results = []
    for court in courts:
        slots = conn.execute(
            """
            SELECT s.slot_id, s.slot_name, s.from_time
            FROM public.court_slots cs
            JOIN public.slots s ON s.slot_id = cs.slot_id
            WHERE cs.court_id = %s
              AND NOT EXISTS (
                SELECT 1 FROM public.bookings b
                WHERE b.court_id = cs.court_id
                  AND b.slot_id = cs.slot_id
                  AND b.date_from = %s
                  AND b.status = 'confirmed'
              )
            ORDER BY s.slot_id
            """,
            (court["court_id"], booking_date),
        ).fetchall()
        results.append(
            {
                "court_id": court["court_id"],
                "court_name": court["court_name"],
                "available_slots": [dict(s) for s in slots],
            }
        )
    return results


@app.get("/health")
def health():
    return {"ok": True, "storage": "supabase"}


@app.get("/api/bootstrap")
def bootstrap(phone: str = Query(default="+971500000001")):
    """Single startup call returning supported languages, sports, STT keyterms, and caller profile."""
    with get_conn() as conn:
        languages = ["English"]
        if _table_exists(conn, "languages"):
            rows = conn.execute(
                "SELECT name FROM public.languages WHERE enabled = true ORDER BY code"
            ).fetchall()
            if rows:
                languages = [r["name"] for r in rows]

        sports = [
            dict(row)
            for row in conn.execute(
                "SELECT activity_id, name FROM public.sports ORDER BY activity_id"
            ).fetchall()
        ]

        db_terms: list[str] = []
        if _table_exists(conn, "keyterms"):
            db_terms = [
                row["term"]
                for row in conn.execute("SELECT term FROM public.keyterms ORDER BY term").fetchall()
            ]
        keyterms = list(dict.fromkeys([*db_terms, *(s["name"] for s in sports)]))
        caller = _get_or_create_caller(conn, phone)
        return {
            "languages": languages,
            "sports": sports,
            "keyterms": keyterms,
            "caller": {
                "phone": caller["phone"],
                "user_id": caller["user_id"],
                "member_id": caller["member_id"],
                "member_name": caller["member_name"],
                "email_id": caller["email_id"],
                "preferred_language": caller["preferred_language"],
            },
        }


@app.get("/api/keyterms")
def list_keyterms():
    with get_conn() as conn:
        if not _table_exists(conn, "keyterms"):
            return {"data": []}
        terms = [
            row["term"]
            for row in conn.execute("SELECT term FROM public.keyterms ORDER BY term").fetchall()
        ]
        return {"data": terms}


@app.post("/api/keyterms")
def add_keyterm(req: KeytermRequest):
    term = req.term.strip()
    if not term:
        raise HTTPException(status_code=400, detail="Keyterm cannot be empty.")
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO public.keyterms (term) VALUES (%s) ON CONFLICT (term) DO NOTHING",
            (term,),
        )
        return {"added": True, "term": term}


@app.post("/api/caller/language")
def set_caller_language(req: LanguageUpdateRequest):
    """Persist the caller's language preference in Supabase."""
    with get_conn() as conn:
        lang_row = conn.execute(
            """
            SELECT name FROM public.languages
            WHERE enabled = true AND (LOWER(name) = LOWER(%s) OR LOWER(code) = LOWER(%s))
            """,
            (req.language.strip(), req.language.strip()),
        ).fetchone()
        if not lang_row:
            supported = [
                r["name"]
                for r in conn.execute(
                    "SELECT name FROM public.languages WHERE enabled = true"
                ).fetchall()
            ]
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported language '{req.language}'. Supported: {', '.join(supported)}",
            )

        canonical = lang_row["name"]
        caller = _get_or_create_caller(conn, req.phone)
        conn.execute(
            "UPDATE public.callers SET preferred_language = %s, updated_at = %s WHERE phone = %s",
            (canonical, _utc_now(), caller["phone"]),
        )
        return {"saved": True, "phone": caller["phone"], "language": canonical}


@app.get("/api/get_sports")
def get_sports():
    with get_conn() as conn:
        sports = [
            dict(row)
            for row in conn.execute(
                "SELECT activity_id, name FROM public.sports ORDER BY activity_id"
            ).fetchall()
        ]
        return {"data": sports}


@app.get("/api/get_available_slots_for_activity")
def get_available_slots_for_activity(
    activity_id: int = Query(...),
    booking_date: str = Query(...),
    user: Optional[str] = Query(default=None),
):
    with get_conn() as conn:
        return {
            "data": _query_courts_with_slots(
                conn, booking_date=booking_date, activity_id=activity_id
            )
        }


@app.get("/api/get_available_slots_for_court")
def get_available_slots_for_court(
    court_id: int = Query(...),
    booking_date: str = Query(...),
):
    with get_conn() as conn:
        return {
            "data": _query_courts_with_slots(
                conn, booking_date=booking_date, court_id=court_id
            )
        }


@app.post("/api/create_booking")
def create_booking(req: CreateBookingRequest):
    with get_conn() as conn:
        court = conn.execute(
            "SELECT court_id, activity_id, court_name FROM public.courts WHERE court_id = %s AND activity_id = %s",
            (req.court_id, req.activity),
        ).fetchone()
        if not court:
            return {
                "status": False,
                "message": f"Court {req.court_id} does not belong to sport {req.activity}.",
            }

        slot_ok = conn.execute(
            "SELECT 1 FROM public.court_slots WHERE court_id = %s AND slot_id = %s",
            (req.court_id, req.slot_id),
        ).fetchone()
        if not slot_ok:
            return {
                "status": False,
                "message": f"Slot {req.slot_id} is not offered for {court['court_name']}.",
            }

        existing_member_booking = conn.execute(
            """
            SELECT b.reference, c.court_name, s.from_time, b.date_from
            FROM public.bookings b
            JOIN public.courts c ON c.court_id = b.court_id
            JOIN public.slots s ON s.slot_id = b.slot_id
            WHERE b.member_id = %s AND b.activity_id = %s AND b.date_from = %s AND b.status = 'confirmed'
            LIMIT 1
            """,
            (req.member_id, req.activity, req.date_from),
        ).fetchone()
        if existing_member_booking:
            return {
                "status": False,
                "message": (
                    f"Only one active booking per sport per day is allowed. You already have "
                    f"{existing_member_booking['court_name']} on {existing_member_booking['date_from']} "
                    f"at {existing_member_booking['from_time']} (ref {existing_member_booking['reference']})."
                ),
            }

        try:
            row = conn.execute(
                """
                INSERT INTO public.bookings
                    (member_id, user_id, activity_id, court_id, slot_id, date_from, status, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, 'confirmed', %s)
                RETURNING id, reference
                """,
                (
                    req.member_id,
                    req.user_id,
                    req.activity,
                    req.court_id,
                    req.slot_id,
                    req.date_from,
                    _utc_now(),
                ),
            ).fetchone()
        except psycopg.errors.UniqueViolation as exc:
            constraint = getattr(exc.diag, "constraint_name", "") or ""
            if "member_sport" in constraint:
                return {
                    "status": False,
                    "message": "Only one active booking per sport per day is allowed.",
                }
            return {
                "status": False,
                "message": f"That slot on {court['court_name']} for {req.date_from} was just booked.",
            }

        return {
            "status": True,
            "booking_id": row["id"],
            "reference": row["reference"],
        }


@app.get("/api/bookings")
def list_bookings(member_id: Optional[str] = Query(default=None)):
    with get_conn() as conn:
        sql = """
            SELECT b.reference, b.member_id, s.name AS sport, c.court_name,
                   sl.slot_name, sl.from_time, b.date_from, b.status, b.created_at
            FROM public.bookings b
            JOIN public.sports s ON s.activity_id = b.activity_id
            JOIN public.courts c ON c.court_id = b.court_id
            JOIN public.slots sl ON sl.slot_id = b.slot_id
        """
        params: list = []
        if member_id:
            sql += " WHERE b.member_id = %s"
            params.append(member_id)
        sql += " ORDER BY b.id DESC"
        rows = conn.execute(sql, params).fetchall()
        return {"data": [dict(r) for r in rows]}


@app.delete("/api/bookings/{reference}")
def cancel_booking(reference: str):
    with get_conn() as conn:
        row = conn.execute(
            """
            UPDATE public.bookings
            SET status = 'cancelled'
            WHERE reference = %s AND status = 'confirmed'
            RETURNING reference
            """,
            (reference,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=f"Active booking '{reference}' not found.")
        return {"cancelled": True, "reference": reference}


@app.post("/api/demo/reset")
def reset_demo():
    """Clear bookings and reset caller language preferences for clean re-testing."""
    with get_conn() as conn:
        conn.execute("DELETE FROM public.bookings")
        conn.execute("UPDATE public.callers SET preferred_language = 'English'")
        return {"reset": True}
