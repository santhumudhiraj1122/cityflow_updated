import hashlib
import json
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import (
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    create_engine,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.engine import URL
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool


class Base(DeclarativeBase):
    pass


class Incident(Base):
    __tablename__ = "incidents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(80), nullable=False)
    location: Mapped[str] = mapped_column(String(120), nullable=False)
    severity: Mapped[str] = mapped_column(String(10), nullable=False)
    details: Mapped[str] = mapped_column(String(240), nullable=False, default="")
    lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    lng: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    report_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    confidence: Mapped[int] = mapped_column(Integer, nullable=False, default=59)


class IncidentVote(Base):
    __tablename__ = "incident_votes"
    __table_args__ = (
        UniqueConstraint("incident_id", "voter_hash", name="uq_incident_voter"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    incident_id: Mapped[int] = mapped_column(ForeignKey("incidents.id", ondelete="CASCADE"))
    voter_hash: Mapped[str] = mapped_column(String(64), nullable=False)


class IncidentAssignment(Base):
    __tablename__ = "incident_assignments"
    __table_args__ = (
        UniqueConstraint("incident_id", "role", name="uq_incident_assignment_role"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    incident_id: Mapped[int] = mapped_column(ForeignKey("incidents.id", ondelete="CASCADE"), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="queued")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_by: Mapped[str] = mapped_column(String(80), nullable=False, default="system")
    note: Mapped[str] = mapped_column(String(240), nullable=False, default="")


class IncidentCreate(BaseModel):
    title: str = Field(min_length=1, max_length=80)
    location: str = Field(min_length=1, max_length=120)
    severity: Literal["low", "medium", "critical"]
    details: str = Field(default="", max_length=240)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)

    @model_validator(mode="after")
    def coordinates_must_be_paired(self):
        if (self.lat is None) != (self.lng is None):
            raise ValueError("latitude and longitude must be provided together")
        return self


class VoteCreate(BaseModel):
    voter_id: str = Field(min_length=16, max_length=100)


class ResponderLogin(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    token: str = Field(min_length=32, max_length=512)


class ResponderStatusUpdate(BaseModel):
    status: Literal["acknowledged", "en_route", "on_scene", "resolved"]
    note: str = Field(default="", max_length=240)


PUBLIC_ID_OFFSET = 1_000_000_000
RESPONDER_ROLES = frozenset({"police", "fire", "ambulance", "hospital"})


def _responder_accounts(raw_accounts: str | None) -> dict[str, dict[str, str]]:
    if not raw_accounts or not raw_accounts.strip():
        return {}
    try:
        configured_accounts = json.loads(raw_accounts)
    except json.JSONDecodeError as error:
        raise RuntimeError("CITYFLOW_RESPONDER_USERS must contain valid JSON.") from error
    if not isinstance(configured_accounts, dict):
        raise RuntimeError("CITYFLOW_RESPONDER_USERS must be a JSON object keyed by username.")

    accounts: dict[str, dict[str, str]] = {}
    seen_token_hashes: set[str] = set()
    for username, account in configured_accounts.items():
        if not isinstance(username, str) or not username.strip() or not isinstance(account, dict):
            raise RuntimeError("Each responder account needs a username, role, and token.")
        role = account.get("role")
        token = account.get("token")
        normalized_username = username.strip()
        if not isinstance(role, str) or role not in RESPONDER_ROLES:
            raise RuntimeError(f"Responder role for {username!r} must be police, fire, ambulance, or hospital.")
        if normalized_username in accounts:
            raise RuntimeError("Responder usernames must be unique after trimming whitespace.")
        if not isinstance(token, str) or len(token) < 32:
            raise RuntimeError(f"Responder token for {username!r} must contain at least 32 characters.")
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        if token_hash in seen_token_hashes:
            raise RuntimeError("Each responder account must use a unique token.")
        seen_token_hashes.add(token_hash)
        accounts[normalized_username] = {"role": role, "token_hash": token_hash}
    return accounts


def _incident_roles(title: str) -> tuple[str, ...]:
    normalized_title = title.strip().lower()
    if "collision" in normalized_title or "accident" in normalized_title:
        return ("police", "ambulance", "hospital")
    if "fire" in normalized_title:
        return ("fire", "ambulance", "hospital")
    if "medical" in normalized_title or "injury" in normalized_title:
        return ("ambulance", "hospital")
    return ("police",)


def _new_assignments(incident: Incident) -> list[IncidentAssignment]:
    now = datetime.now(timezone.utc)
    return [
        IncidentAssignment(
            incident_id=incident.id,
            role=role,
            status="queued",
            updated_at=now,
            updated_by="system",
        )
        for role in _incident_roles(incident.title)
    ]


def _database_url(database_url: str | None) -> tuple[str, str]:
    if not database_url:
        db_host = os.getenv("DB_HOST")
        if db_host:
            db_user = os.getenv("DB_USER")
            db_password = os.getenv("DB_PASSWORD")
            db_name = os.getenv("DB_NAME")
            if not all((db_user, db_password, db_name)):
                raise RuntimeError("DB_USER, DB_PASSWORD, and DB_NAME are required when DB_HOST is set.")
            try:
                db_port = int(os.getenv("DB_PORT", "5432"))
            except ValueError as error:
                raise RuntimeError("DB_PORT must be a valid port number.") from error
            return URL.create(
                drivername="postgresql+psycopg",
                username=db_user,
                password=db_password,
                host=db_host,
                port=db_port,
                database=db_name,
                query={"sslmode": os.getenv("DB_SSLMODE", "require")},
            ).render_as_string(hide_password=False), "postgresql"
        if os.getenv("APP_ENV", "").lower() in {"prod", "production"}:
            raise RuntimeError("DATABASE_URL is required in production.")
        local_path = Path(__file__).resolve().parent / "cityflow.sqlite3"
        return f"sqlite+pysqlite:///{local_path.as_posix()}", "sqlite"

    if database_url.startswith("postgres://"):
        database_url = "postgresql+psycopg://" + database_url.removeprefix("postgres://")
    elif database_url.startswith("postgresql://"):
        database_url = "postgresql+psycopg://" + database_url.removeprefix("postgresql://")

    if database_url.startswith("postgresql+psycopg://"):
        return database_url, "postgresql"
    if database_url.startswith("sqlite"):
        return database_url, "sqlite"
    raise RuntimeError("DATABASE_URL must use PostgreSQL or SQLite.")


def _assignment_payload(assignment: IncidentAssignment, include_private: bool = False) -> dict:
    updated_at = assignment.updated_at
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    payload = {
        "role": assignment.role,
        "status": assignment.status,
        "updatedAt": updated_at.isoformat(),
    }
    if include_private:
        payload.update({"updatedBy": assignment.updated_by, "note": assignment.note})
    return payload


def _incident_payload(incident: Incident, assignments: list[IncidentAssignment] | None = None) -> dict:
    created_at = incident.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    elapsed = datetime.now(timezone.utc) - created_at.astimezone(timezone.utc)
    if elapsed.total_seconds() < 60:
        time_label = "just now"
    elif elapsed.total_seconds() < 3600:
        time_label = f"{int(elapsed.total_seconds() // 60)} min ago"
    else:
        time_label = f"{int(elapsed.total_seconds() // 3600)} hr ago"
    return {
        "id": incident.id + PUBLIC_ID_OFFSET,
        "title": incident.title,
        "location": incident.location,
        "severity": incident.severity,
        "details": incident.details,
        "lat": incident.lat,
        "lng": incident.lng,
        "time": time_label,
        "reportCount": incident.report_count,
        "confidence": incident.confidence,
        "localReport": True,
        "voters": [],
        "responseAssignments": [
            _assignment_payload(assignment) for assignment in assignments or []
        ],
    }


def _assignments_by_incident(
    session: Session,
    incident_ids: list[int],
) -> dict[int, list[IncidentAssignment]]:
    if not incident_ids:
        return {}
    assignments = session.scalars(
        select(IncidentAssignment)
        .where(IncidentAssignment.incident_id.in_(incident_ids))
        .order_by(IncidentAssignment.id)
    )
    grouped: dict[int, list[IncidentAssignment]] = {}
    for assignment in assignments:
        grouped.setdefault(assignment.incident_id, []).append(assignment)
    return grouped


def _responder_incident_payload(
    incident: Incident,
    assignments: list[IncidentAssignment],
) -> dict:
    payload = _incident_payload(incident, assignments)
    payload["responseAssignments"] = [
        _assignment_payload(assignment, include_private=True)
        for assignment in assignments
    ]
    return payload


def create_app(database_url: str | None = None) -> FastAPI:
    resolved_url, storage_mode = _database_url(database_url or os.getenv("DATABASE_URL"))
    engine_options = {}
    if resolved_url.startswith("sqlite"):
        engine_options["connect_args"] = {"check_same_thread": False}
        if ":memory:" in resolved_url:
            engine_options["poolclass"] = StaticPool
    engine = create_engine(resolved_url, **engine_options)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    Base.metadata.create_all(engine)
    responder_accounts = _responder_accounts(os.getenv("CITYFLOW_RESPONDER_USERS"))

    with session_factory() as session:
        existing_incidents = list(session.scalars(select(Incident)))
        assignments_by_incident = _assignments_by_incident(
            session,
            [incident.id for incident in existing_incidents],
        )
        for incident in existing_incidents:
            if not assignments_by_incident.get(incident.id):
                session.add_all(_new_assignments(incident))
        session.commit()

    application = FastAPI(title="CityFlow API", version="1.0.0")
    application.state.storage_mode = storage_mode
    application.state.responder_portal_enabled = bool(responder_accounts)
    bearer_scheme = HTTPBearer(auto_error=False)

    def get_session():
        with session_factory() as session:
            yield session

    def verify_responder(username: str, token: str) -> dict[str, str]:
        if not responder_accounts:
            raise HTTPException(status_code=503, detail="Responder access has not been configured.")
        account = responder_accounts.get(username)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        if account is None or not secrets.compare_digest(account["token_hash"], token_hash):
            raise HTTPException(status_code=401, detail="Invalid responder credentials.")
        return {"username": username, "role": account["role"]}

    def require_responder(
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    ) -> dict[str, str]:
        if not responder_accounts:
            raise HTTPException(status_code=503, detail="Responder access has not been configured.")
        if credentials is None or credentials.scheme.lower() != "bearer":
            raise HTTPException(
                status_code=401,
                detail="Responder authentication is required.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        for username, account in responder_accounts.items():
            if secrets.compare_digest(
                account["token_hash"],
                hashlib.sha256(credentials.credentials.encode("utf-8")).hexdigest(),
            ):
                return {"username": username, "role": account["role"]}
        raise HTTPException(
            status_code=401,
            detail="Invalid responder credentials.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    @application.get("/api/config")
    def get_config():
        return {
            "storage_mode": storage_mode,
            "responder_portal_enabled": bool(responder_accounts),
        }

    @application.get("/api/incidents")
    def get_incidents(session: Session = Depends(get_session)):
        incidents = list(session.scalars(
            select(Incident).order_by(Incident.created_at.desc(), Incident.id.desc()).limit(200)
        ))
        assignments = _assignments_by_incident(session, [incident.id for incident in incidents])
        return [
            _incident_payload(incident, assignments.get(incident.id, []))
            for incident in incidents
        ]

    @application.post("/api/incidents", status_code=status.HTTP_201_CREATED)
    def create_incident(payload: IncidentCreate, session: Session = Depends(get_session)):
        incident = Incident(
            title=payload.title.strip(),
            location=payload.location.strip(),
            severity=payload.severity,
            details=payload.details.strip(),
            lat=payload.lat,
            lng=payload.lng,
            created_at=datetime.now(timezone.utc),
            report_count=1,
            confidence=59,
        )
        if not incident.title or not incident.location:
            raise HTTPException(status_code=422, detail="Title and location are required.")
        session.add(incident)
        session.flush()
        session.add_all(_new_assignments(incident))
        session.commit()
        session.refresh(incident)
        assignments = _assignments_by_incident(session, [incident.id])
        return _incident_payload(incident, assignments.get(incident.id, []))

    @application.post("/api/incidents/{incident_id}/confirm")
    def confirm_incident(
        incident_id: int,
        payload: VoteCreate,
        session: Session = Depends(get_session),
    ):
        database_incident_id = incident_id - PUBLIC_ID_OFFSET
        incident = session.get(Incident, database_incident_id)
        if incident is None:
            raise HTTPException(status_code=404, detail="Incident not found.")

        voter_hash = hashlib.sha256(payload.voter_id.encode("utf-8")).hexdigest()
        session.add(IncidentVote(incident_id=database_incident_id, voter_hash=voter_hash))
        try:
            session.flush()
        except IntegrityError:
            session.rollback()
            raise HTTPException(status_code=409, detail="This browser has already confirmed this report.")

        session.execute(
            update(Incident)
            .where(Incident.id == database_incident_id)
            .values(report_count=Incident.report_count + 1)
        )
        session.commit()
        session.refresh(incident)
        incident.confidence = min(96, 48 + incident.report_count * 9)
        session.commit()
        assignments = _assignments_by_incident(session, [incident.id])
        return _incident_payload(incident, assignments.get(incident.id, []))

    @application.post("/api/responder/auth")
    def responder_auth(payload: ResponderLogin):
        return verify_responder(payload.username.strip(), payload.token)

    @application.get("/api/responder/incidents")
    def get_responder_incidents(
        session: Session = Depends(get_session),
        responder: dict[str, str] = Depends(require_responder),
    ):
        incidents = list(session.scalars(
            select(Incident).order_by(Incident.created_at.desc(), Incident.id.desc()).limit(200)
        ))
        assignments = _assignments_by_incident(session, [incident.id for incident in incidents])
        return [
            _responder_incident_payload(incident, assignments.get(incident.id, []))
            for incident in incidents
        ]

    @application.patch("/api/responder/incidents/{incident_id}/status")
    def update_responder_status(
        incident_id: int,
        payload: ResponderStatusUpdate,
        session: Session = Depends(get_session),
        responder: dict[str, str] = Depends(require_responder),
    ):
        database_incident_id = incident_id - PUBLIC_ID_OFFSET
        incident = session.get(Incident, database_incident_id)
        if incident is None:
            raise HTTPException(status_code=404, detail="Incident not found.")
        assignment = session.scalar(
            select(IncidentAssignment).where(
                IncidentAssignment.incident_id == database_incident_id,
                IncidentAssignment.role == responder["role"],
            )
        )
        if assignment is None:
            raise HTTPException(status_code=403, detail="This incident is not assigned to your responder role.")
        assignment.status = payload.status
        assignment.updated_at = datetime.now(timezone.utc)
        assignment.updated_by = responder["username"]
        assignment.note = payload.note.strip()
        session.commit()
        session.refresh(assignment)
        assignments = _assignments_by_incident(session, [database_incident_id])
        return _responder_incident_payload(incident, assignments.get(database_incident_id, []))

    @application.get("/responder", include_in_schema=False)
    def get_responder_dashboard():
        dashboard_path = Path(__file__).resolve().parent / "responder.html"
        if not dashboard_path.is_file():
            raise HTTPException(status_code=404, detail="CityFlow responder page was not found.")
        return FileResponse(dashboard_path)

    @application.get("/", include_in_schema=False)
    def get_dashboard():
        dashboard_path = Path(__file__).resolve().parent.parent / "project2.html"
        if not dashboard_path.is_file():
            raise HTTPException(status_code=404, detail="CityFlow dashboard file was not found.")
        return FileResponse(dashboard_path)

    @application.get("/health", include_in_schema=False)
    def health_check():
        return {
            "status": "ok",
            "storage_mode": storage_mode,
            "responder_portal_enabled": bool(responder_accounts),
        }

    return application


app = create_app()
