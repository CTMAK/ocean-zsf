import base64
import binascii
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID, uuid4

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette.exceptions import HTTPException as StarletteHTTPException

from .auth import Clerk
from .commands import authority_ready, owned_project, owned_session, submit
from .config import Settings
from .core import Problem, connect, identity, path_parts
from .rpc import Rejected, Uncertain, client, storage_envelope

MAX_FILE = 16 * 1024 * 1024
MAX_BASE64 = 4 * ((MAX_FILE + 2) // 3)
ERROR_MESSAGES = {
    "Unauthenticated": "Требуется действительная сессия пользователя",
    "NotFound": "Ресурс не найден",
    "RevisionConflict": "Ревизия файла изменилась",
    "IdempotencyConflict": "Этот ключ уже использован для другого запроса",
    "OutcomeUnknown": "Результат внешнего вызова требует сверки",
    "OrchestrationUnavailable": "Исполнение операций временно недоступно",
}
Revision = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
PathString = Annotated[str, StringConstraints(max_length=4096)]
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=r"^[!-~]{1,128}$")]
Limit = Annotated[int, Query(ge=1, le=100)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class NewProject(Input):
    name: str = Field(min_length=1, max_length=200)
    quota_policy: str = Field(min_length=1, max_length=64)


class FileWrite(Input):
    content: str = Field(max_length=MAX_BASE64)
    expected_revision: Revision | None


class Directory(Input):
    path: PathString


class Rename(Input):
    path: PathString
    target: PathString
    expected_target_revision: Revision | None


class Turn(Input):
    text: str = Field(min_length=1, max_length=4096)


class Accepted(BaseModel):
    operation_id: UUID
    status_url: str


class Error(BaseModel):
    code: str
    message: str
    trace_id: UUID
    operation_id: UUID | None = None


class Project(BaseModel):
    id: UUID
    name: str
    quota_policy: str
    status: str
    storage_id: str


class Session(BaseModel):
    id: UUID
    project_id: UUID
    scope: str
    agent_type: str
    harness_version: str
    status: str
    reason: str | None
    revision: int
    phase: str
    epoch: int | None
    generation: UUID | None
    writers_stopped: bool
    checkpoint_confirmed: bool
    cleanup_confirmed: bool
    fenced: bool
    observed_at: datetime | None
    observation_fresh: bool


class Page[T](BaseModel):
    items: list[T]
    next_cursor: UUID | None


class Operation(BaseModel):
    id: UUID
    trace_id: UUID
    project_id: UUID | None
    session_id: UUID | None
    kind: str
    status: str
    stage: str
    outcome_known: bool
    result: dict | None
    error: Error | None = None


class Content(BaseModel):
    content: str
    revision: Revision


class Entries(BaseModel):
    entries: list[str]


class FileStat(BaseModel):
    type: str
    size: int
    mode: int
    mtime_ns: int
    revision: Revision | None


def error_payload(code, trace, operation=None):
    return {"code": code, "message": ERROR_MESSAGES.get(code, "Запрос не выполнен"),
            "trace_id": str(trace), **({"operation_id": str(operation)} if operation else {})}


def page(rows, limit):
    return {"items": rows[:limit], "next_cursor": rows[limit - 1]["id"] if len(rows) > limit else None}


def create_app(settings=None, verifier=None):
    settings = settings or Settings.load()
    verifier = verifier or Clerk(settings)
    app = FastAPI(title="Ocean Backend", version="0.1.0", responses={
        status: {"model": Error} for status in (401, 403, 404, 409, 413, 422, 502, 503)
    })
    bearer = HTTPBearer(auto_error=False)
    prefix = "/api/v1"

    @app.middleware("http")
    async def trace(request, call_next):
        request.state.trace_id = uuid4()
        if request.method in {"POST", "PUT"}:
            # Bound chunked requests as well as bodies with Content-Length.
            total = 0
            receive = request.receive

            async def limited_receive():
                nonlocal total
                message = await receive()
                total += len(message.get("body", b""))
                if total > MAX_BASE64 + 32_768:
                    raise HTTPException(413)
                return message

            request._receive = limited_receive
        try:
            response = await call_next(request)
        except Exception:
            response = JSONResponse(error_payload("InternalError", request.state.trace_id), 500)
        response.headers["X-Trace-Id"] = str(request.state.trace_id)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.exception_handler(Problem)
    async def problem(request, error):
        headers = {"WWW-Authenticate": "Bearer"} if error.status == 401 else {}
        return JSONResponse(error_payload(error.code, request.state.trace_id), error.status, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def validation(request, error):
        return JSONResponse(error_payload("InvalidRequest", request.state.trace_id), 422)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, error):
        code = {404: "NotFound", 405: "MethodNotAllowed", 413: "FileTooLarge"}.get(error.status_code, "InvalidRequest")
        return JSONResponse(error_payload(code, request.state.trace_id), error.status_code, headers=error.headers)

    @app.exception_handler(psycopg.Error)
    async def database_error(request, error):
        return JSONResponse(error_payload("DatabaseUnavailable", request.state.trace_id), 503)

    def database():
        with connect(settings.dsn) as db:
            yield db

    def actor(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
              db=Depends(database)):
        subject = verifier.subject(credentials.credentials if credentials else None)
        with db.transaction():
            return identity(db, settings.issuer, subject)

    def accept(request, response, db, user, key, kind, data, **resource):
        op = submit(db, settings, user["id"], key, kind, data, trace=request.state.trace_id, **resource)
        location = f"{prefix}/operations/{op}"
        response.headers["Location"] = location
        return Accepted(operation_id=op, status_url=location)

    def session_view(row):
        observed = row["observed_at"]
        return {**row, "observation_fresh": observed is not None and
                0 <= (datetime.now(UTC) - observed).total_seconds() <= settings.timing.observation_max_age}

    @app.get("/live")
    def live():
        return {"process": "up"}

    @app.get("/ready")
    def ready(response: Response):
        try:
            with connect(settings.dsn) as db:
                orchestration = authority_ready(db, settings.timing)
                dependencies = all(db.execute(f"SELECT 1 FROM {table} WHERE enabled AND ready LIMIT 1")
                                   .fetchone() is not None for table in ("storages", "workers"))
        except psycopg.Error:
            response.status_code = 503
            return {"database": False, "orchestration": False, "dependencies": False}
        if not orchestration or not dependencies:
            response.status_code = 503
        return {"database": True, "orchestration": orchestration, "dependencies": dependencies}

    @app.get(prefix + "/admin/diagnostics")
    def diagnostics(user=Depends(actor), db=Depends(database)):
        if not user["admin"]:
            raise Problem("Forbidden", 403)
        return {"findings": db.execute("SELECT kind,resource,code,observed_at FROM diagnostics ORDER BY kind,resource LIMIT 200").fetchall(),
                "storages": db.execute("SELECT id,enabled,ready,observed_at FROM storages ORDER BY id").fetchall(),
                "workers": db.execute("SELECT id,enabled,ready,observed_at FROM workers ORDER BY id").fetchall()}

    @app.post(prefix + "/projects", status_code=202, response_model=Accepted)
    def create_project(body: NewProject, key: IdempotencyKey, request: Request, response: Response,
                       user=Depends(actor), db=Depends(database)):
        if not body.name.strip() or "\0" in body.name or any(0xD800 <= ord(c) <= 0xDFFF for c in body.name):
            raise Problem("InvalidProjectName", 422)
        return accept(request, response, db, user, key, "project.create", body.model_dump())

    @app.get(prefix + "/projects", response_model=Page[Project])
    def list_projects(limit: Limit = 50, cursor: UUID | None = None, user=Depends(actor), db=Depends(database)):
        rows = db.execute("""SELECT id,name,quota_policy,status,storage_id FROM projects WHERE owner_id=%s
            AND (%s::uuid IS NULL OR id>%s) ORDER BY id LIMIT %s""",
            (user["id"], cursor, cursor, limit + 1)).fetchall()
        return page(rows, limit)

    @app.get(prefix + "/projects/{project_id}", response_model=Project)
    def project(project_id: UUID, user=Depends(actor), db=Depends(database)):
        return owned_project(db, user["id"], project_id)

    def read_file(db, user, project_id, path, method, trace):
        path_parts(path, root=method in {"file.list", "file.stat"})
        row = owned_project(db, user["id"], project_id)
        if row["status"] != "Ready":
            raise Problem("ProjectNotReady")
        storage = db.execute("SELECT * FROM storages WHERE id=%s", (row["storage_id"],)).fetchone()
        if not storage["enabled"]:
            raise Problem("StorageUnavailable", 503)
        try:
            return client(settings, storage, "storage").call(storage_envelope(
                method, {"project_id": str(project_id), "path": path}, uuid4(), trace))
        except Rejected as error:
            if error.code == "NotFound":
                raise Problem("NotFound", 404) from None
            if error.code in {"InvalidPath", "NotDirectory", "NotFile", "Forbidden"}:
                raise Problem("InvalidPath", 422) from None
            raise Problem("StorageRejected", 502) from None
        except Uncertain:
            raise Problem("StorageUnavailable", 503) from None

    @app.get(prefix + "/projects/{project_id}/files", response_model=Entries)
    def list_files(project_id: UUID, request: Request, path: PathString = "",
                   user=Depends(actor), db=Depends(database)):
        return read_file(db, user, project_id, path, "file.list", request.state.trace_id)

    @app.get(prefix + "/projects/{project_id}/files/stat", response_model=FileStat)
    def stat_file(project_id: UUID, request: Request, path: PathString = "",
                  user=Depends(actor), db=Depends(database)):
        result = read_file(db, user, project_id, path, "file.stat", request.state.trace_id)
        revision = None
        if result.get("type") == "file":
            # Storage stat has no revision. The read revision identifies the bytes served by Storage.
            revision = read_file(db, user, project_id, path, "file.read", request.state.trace_id)["revision"]
        return {**result, "revision": revision}

    @app.get(prefix + "/projects/{project_id}/files/content", response_model=Content)
    def get_file(project_id: UUID, request: Request, path: PathString,
                 user=Depends(actor), db=Depends(database)):
        return read_file(db, user, project_id, path, "file.read", request.state.trace_id)

    @app.put(prefix + "/projects/{project_id}/files/content", status_code=202, response_model=Accepted)
    def put_file(project_id: UUID, body: FileWrite, path: PathString, key: IdempotencyKey,
                 request: Request, response: Response, user=Depends(actor), db=Depends(database)):
        path_parts(path)
        try:
            content = base64.b64decode(body.content, validate=True)
        except (ValueError, binascii.Error):
            raise Problem("InvalidContent", 422) from None
        if len(content) > MAX_FILE:
            raise Problem("FileTooLarge", 413)
        return accept(request, response, db, user, key, "file.write",
                      {"path": path, **body.model_dump()}, project_id=project_id)

    @app.post(prefix + "/projects/{project_id}/directories", status_code=202, response_model=Accepted)
    def directory(project_id: UUID, body: Directory, key: IdempotencyKey,
                  request: Request, response: Response, user=Depends(actor), db=Depends(database)):
        path_parts(body.path)
        return accept(request, response, db, user, key, "file.mkdir", body.model_dump(), project_id=project_id)

    @app.post(prefix + "/projects/{project_id}/files/rename", status_code=202, response_model=Accepted)
    def rename(project_id: UUID, body: Rename, key: IdempotencyKey,
               request: Request, response: Response, user=Depends(actor), db=Depends(database)):
        path_parts(body.path)
        path_parts(body.target)
        return accept(request, response, db, user, key, "file.rename", body.model_dump(), project_id=project_id)

    @app.delete(prefix + "/projects/{project_id}/files", status_code=202, response_model=Accepted)
    def remove(project_id: UUID, path: PathString, key: IdempotencyKey, request: Request,
               response: Response, expected_revision: Revision | None = None,
               user=Depends(actor), db=Depends(database)):
        path_parts(path)
        return accept(request, response, db, user, key, "file.remove",
                      {"path": path, "expected_revision": expected_revision}, project_id=project_id)

    @app.post(prefix + "/projects/{project_id}/sessions", status_code=202, response_model=Accepted)
    def launch(project_id: UUID, body: Directory, key: IdempotencyKey, request: Request, response: Response,
               user=Depends(actor), db=Depends(database)):
        path_parts(body.path, root=True)
        return accept(request, response, db, user, key, "session.launch", body.model_dump(), project_id=project_id)

    @app.get(prefix + "/projects/{project_id}/sessions", response_model=Page[Session])
    def list_sessions(project_id: UUID, limit: Limit = 50, cursor: UUID | None = None,
                      user=Depends(actor), db=Depends(database)):
        owned_project(db, user["id"], project_id)
        rows = db.execute("""SELECT * FROM sessions WHERE project_id=%s AND
            (%s::uuid IS NULL OR id>%s) ORDER BY id LIMIT %s""", (project_id, cursor, cursor, limit + 1)).fetchall()
        return page([session_view(row) for row in rows], limit)

    @app.get(prefix + "/sessions/{session_id}", response_model=Session)
    def session(session_id: UUID, user=Depends(actor), db=Depends(database)):
        return session_view(owned_session(db, user["id"], session_id))

    @app.post(prefix + "/sessions/{session_id}/turns", status_code=202, response_model=Accepted)
    def turn(session_id: UUID, body: Turn, key: IdempotencyKey, request: Request, response: Response,
             user=Depends(actor), db=Depends(database)):
        try:
            length = len(body.text.encode("utf-8"))
        except UnicodeError:
            raise Problem("InvalidTurnText", 422) from None
        if not 1 <= length <= 4096:
            raise Problem("InvalidTurnText", 422)
        return accept(request, response, db, user, key, "session.turn", body.model_dump(), session_id=session_id)

    @app.post(prefix + "/sessions/{session_id}/save", status_code=202, response_model=Accepted)
    def save(session_id: UUID, key: IdempotencyKey, request: Request, response: Response,
             user=Depends(actor), db=Depends(database)):
        return accept(request, response, db, user, key, "session.save", {}, session_id=session_id)

    @app.post(prefix + "/sessions/{session_id}/resume", status_code=202, response_model=Accepted)
    def resume(session_id: UUID, key: IdempotencyKey, request: Request, response: Response,
               user=Depends(actor), db=Depends(database)):
        return accept(request, response, db, user, key, "session.resume", {}, session_id=session_id)

    @app.get(prefix + "/operations/{operation_id}", response_model=Operation)
    def operation(operation_id: UUID, user=Depends(actor), db=Depends(database)):
        row = db.execute("""SELECT id,trace_id,project_id,session_id,kind,status,stage,outcome_known,result,error_code
            FROM operations WHERE id=%s AND actor_id=%s AND kind<>'session.renew'""",
            (operation_id, user["id"])).fetchone()
        if not row:
            raise Problem("NotFound", 404)
        if row["error_code"]:
            row["error"] = error_payload(row["error_code"], row["trace_id"], operation_id)
        return row

    return app
