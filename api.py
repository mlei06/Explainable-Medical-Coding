import json
import logging
import os
import sys
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request

load_dotenv()
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from utils.deidentifier import DeidentificationError, deidentify_note
from utils.llm_explainer import LLMGenerationError, predict_codes_with_llm

# PLM stack (torch/transformers/etc.) is optional. When installed from
# requirements-llm.txt the heavy deps are absent and /v1/predict returns 503.
try:
    from utils.PLM_explainer_service import (  # type: ignore
        EXPLAIN_METHODS,
        predict_explain as run_prediction,
    )
    _PLM_AVAILABLE = True
    _PLM_IMPORT_ERROR: Optional[str] = None
except Exception as _plm_import_exc:  # pragma: no cover - exercised only on lean installs
    EXPLAIN_METHODS = []  # type: ignore[assignment]
    run_prediction = None  # type: ignore[assignment]
    _PLM_AVAILABLE = False
    _PLM_IMPORT_ERROR = f"{type(_plm_import_exc).__name__}: {_plm_import_exc}"

BASE_DIR = Path(__file__).resolve().parent


# ----- Structured logging -----
# Emit one JSON object per log record. Caller context (request_id, tenant_id, method,
# path, status, duration_ms) lives in record.__dict__ and is merged into the payload.

class _JsonFormatter(logging.Formatter):
    _RESERVED = {
        "name", "msg", "args", "levelname", "levelno", "pathname", "filename",
        "module", "exc_info", "exc_text", "stack_info", "lineno", "funcName",
        "created", "msecs", "relativeCreated", "thread", "threadName",
        "processName", "process", "message", "asctime", "taskName",
    }

    def format(self, record: logging.LogRecord) -> str:
        payload: Dict[str, Any] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        for k, v in record.__dict__.items():
            if k in self._RESERVED or k.startswith("_"):
                continue
            payload[k] = v
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def _configure_logging() -> None:
    if os.environ.get("LOG_FORMAT", "json").lower() != "json":
        return
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_JsonFormatter())
    root.addHandler(handler)
    root.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())


_configure_logging()
logger = logging.getLogger(__name__)


# ----- Auth config -----
# API_KEYS: comma-separated "name:key" entries (or just "key"; name defaults to "anonymous").
# AUTH_REQUIRED: "true" / "false". Defaults to "true" when keys are configured, else "false".


def _parse_api_keys(raw: str) -> Dict[str, str]:
    """Return {key: caller_name} mapping."""
    out: Dict[str, str] = {}
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if ":" in chunk:
            name, key = chunk.split(":", 1)
            name, key = name.strip(), key.strip()
        else:
            name, key = "client", chunk
        if key:
            out[key] = name
    return out


_API_KEYS = _parse_api_keys(os.environ.get("API_KEYS", ""))
_AUTH_REQUIRED = os.environ.get("AUTH_REQUIRED", "true" if _API_KEYS else "false").lower() == "true"
_PUBLIC_PATHS = {
    "/healthz",
    "/v1/healthz",
    "/v1/readyz",
    "/docs",
    "/redoc",
    "/openapi.json",
    "/docs/oauth2-redirect",
}

# ----- Model registry (config-driven, with filesystem fallback) -----
#
# MODEL_REGISTRY env var: comma-separated "logical_name=path[,logical_name=path]".
#   Paths are interpreted relative to MODELS_DIR (default ./models) unless absolute.
# DEFAULT_MODEL env var: logical name used when a request omits `model`.
# MODELS_DIR env var: where weights live (default ./models).
#
# When MODEL_REGISTRY is unset, the service falls back to scanning MODELS_DIR for a
# directory next to roberta-base-pm-m3-voc-hf — preserves pre-registry behaviour.

MODELS_DIR = Path(os.environ.get("MODELS_DIR") or (BASE_DIR / "models")).resolve()
_BLACKLISTED_DIRS = {"roberta-base-pm-m3-voc-hf", "README.md", "cpt"}


def _parse_registry(raw: str) -> Dict[str, str]:
    entries: Dict[str, str] = {}
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "=" not in chunk:
            logger.warning("Ignoring malformed MODEL_REGISTRY entry (no '='): %r", chunk)
            continue
        name, path = chunk.split("=", 1)
        name = name.strip()
        path = path.strip()
        if not name or not path:
            logger.warning("Ignoring empty entry in MODEL_REGISTRY: %r", chunk)
            continue
        entries[name] = path
    return entries


def _resolve_registry_path(path: str) -> str:
    """Resolve a registry path to a filesystem location."""
    p = Path(path)
    if p.is_absolute():
        return str(p)
    return str(MODELS_DIR / p)


def _scan_filesystem_for_models() -> Dict[str, str]:
    """Fallback discovery: scan MODELS_DIR for non-blacklisted dirs containing files."""
    if not MODELS_DIR.exists():
        return {}
    discovered: Dict[str, str] = {}
    for path in MODELS_DIR.rglob("*"):
        if not path.is_dir() or path == MODELS_DIR or path.name in _BLACKLISTED_DIRS:
            continue
        try:
            has_files = any(child.is_file() for child in path.iterdir())
        except PermissionError:
            has_files = False
        if not has_files:
            continue
        logical = path.relative_to(MODELS_DIR).as_posix()
        discovered[logical] = str(path)
    return discovered


_registry_raw = os.environ.get("MODEL_REGISTRY", "").strip()
MODEL_REGISTRY: Dict[str, str] = (
    {name: _resolve_registry_path(p) for name, p in _parse_registry(_registry_raw).items()}
    if _registry_raw
    else _scan_filesystem_for_models()
)

DEFAULT_MODEL_NAME: Optional[str] = os.environ.get("DEFAULT_MODEL") or (
    next(iter(MODEL_REGISTRY), None) if MODEL_REGISTRY else None
)

roberta_found = (MODELS_DIR / "roberta-base-pm-m3-voc-hf").is_dir()


def _resolve_model(requested: Optional[str]) -> Optional[str]:
    """Resolve a client-supplied model identifier to a filesystem path.

    Accepts either a logical name from MODEL_REGISTRY or a raw filesystem path
    (relative to CWD or to MODELS_DIR) for legacy clients.
    """
    name = requested or DEFAULT_MODEL_NAME
    if name is None:
        return None
    if name in MODEL_REGISTRY:
        path = MODEL_REGISTRY[name]
        return path if Path(path).is_dir() else None
    candidates = [Path(name)]
    if not Path(name).is_absolute():
        candidates.append(MODELS_DIR / name)
    for c in candidates:
        if c.is_dir():
            return str(c)
    return None


if not roberta_found:
    logger.warning("base_encoder_missing", extra={"models_dir": str(MODELS_DIR)})
if MODEL_REGISTRY:
    logger.info("model_registry_loaded", extra={"models": list(MODEL_REGISTRY.keys())})
if DEFAULT_MODEL_NAME:
    logger.info("default_model", extra={"model": DEFAULT_MODEL_NAME})


def discover_models() -> List[str]:
    """Return logical model names for the UI/clients."""
    return sorted(MODEL_REGISTRY.keys())


# ----- Readiness state -----
# Set True after we successfully warm the default model on startup.
_ready: bool = False
_ready_reason: str = "not yet attempted"


# ----- Request models -----

class PredictRequest(BaseModel):
    note: str
    explain_method: Optional[str] = "grad_attention"
    model: Optional[str] = None
    confidence_threshold: Optional[float] = 0.5


class LlmOptions(BaseModel):
    temperature: Optional[float] = Field(default=None, ge=0.0, le=2.0)
    top_p: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    max_output_tokens: Optional[int] = Field(default=None, ge=1, le=4096)
    max_tokens: Optional[int] = Field(default=None, ge=1, le=4096)
    max_completion_tokens: Optional[int] = Field(default=None, ge=1, le=4096)
    presence_penalty: Optional[float] = Field(default=None, ge=-2.0, le=2.0)
    frequency_penalty: Optional[float] = Field(default=None, ge=-2.0, le=2.0)
    reasoning_effort: Optional[str] = Field(default=None)
    model_config = ConfigDict(extra="forbid")


class LlmPredictRequest(BaseModel):
    note: str
    model_name: Optional[str] = Field(default=None, alias="model")
    icd_version: Optional[str] = Field(default="9", description="ICD version: '9' or '10'")
    options: Optional[LlmOptions] = None

    model_config = ConfigDict(populate_by_name=True)


class DeidentifyRequest(BaseModel):
    note: str = Field(..., description="Clinical note to de-identify")
    model: Optional[str] = Field(
        default=None,
        description="Optional override for the LLM model handling de-identification",
    )


# ----- Response models -----

class Span(BaseModel):
    text: str
    start: int
    end: int


class TokenAttribution(BaseModel):
    token: str
    rank: int
    attribution: float


class PlmExplanation(BaseModel):
    spans: List[Span] = Field(default_factory=list)
    tokens: List[TokenAttribution] = Field(default_factory=list)


class PlmCode(BaseModel):
    code: str
    description: str
    probability: float
    explanation: PlmExplanation


class PlmPredictResponse(BaseModel):
    icd_codes: List[PlmCode] = Field(default_factory=list)
    cpt_codes: Optional[List[PlmCode]] = None


class LlmCode(BaseModel):
    code: str
    description: str
    explanation: str
    evidence_spans: List[Span] = Field(default_factory=list)


class LlmPredictResponse(BaseModel):
    model: str
    reasoning: str = ""
    icd_codes: List[LlmCode] = Field(default_factory=list)
    cpt_codes: List[LlmCode] = Field(default_factory=list)
    usage: Optional[Dict[str, Any]] = None
    raw_response: Optional[str] = None

    model_config = ConfigDict(protected_namespaces=())


class DeidentifyResponse(BaseModel):
    deidentified_note: str


class ModelsResponse(BaseModel):
    models: List[str]


class ExplainMethodsResponse(BaseModel):
    methods: List[str]


class HealthResponse(BaseModel):
    status: str
    roberta_found: bool
    default_model: Optional[str] = None


class ApiError(BaseModel):
    code: str
    message: str
    request_id: str


class ApiErrorEnvelope(BaseModel):
    error: ApiError


# ----- App + middleware -----

@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Warm the default model on startup so /v1/readyz reflects real readiness."""
    global _ready, _ready_reason
    if not _PLM_AVAILABLE:
        _ready_reason = (
            "PLM dependencies not installed (LLM-only build); /v1/predict will return 503"
        )
        logger.warning("Startup: %s", _ready_reason)
    elif not roberta_found:
        _ready_reason = f"roberta-base-pm-m3-voc-hf missing from {MODELS_DIR}"
        logger.warning("Startup: %s", _ready_reason)
    elif DEFAULT_MODEL_NAME is None:
        _ready_reason = "DEFAULT_MODEL not configured"
        logger.warning("Startup: %s", _ready_reason)
    else:
        resolved = _resolve_model(DEFAULT_MODEL_NAME)
        if resolved is None:
            _ready_reason = f"DEFAULT_MODEL '{DEFAULT_MODEL_NAME}' not found on disk"
            logger.warning("Startup: %s", _ready_reason)
        else:
            try:
                from utils.PLM_explainer_service import get_cached_explainer
                get_cached_explainer(model_path=resolved, device=None)
                _ready = True
                _ready_reason = "default model loaded"
                logger.info("Startup: warmed default model %s -> %s", DEFAULT_MODEL_NAME, resolved)
            except Exception as exc:
                _ready_reason = f"failed to load default model: {exc}"
                logger.exception("Startup: failed to warm default model")
    yield


app = FastAPI(
    title="Medical Coding Microservice",
    version="0.1.0",
    description="Predicts ICD/CPT codes from clinical notes with evidence spans.",
    lifespan=_lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_origin_regex=".*",
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _request_context_middleware(request: Request, call_next):
    """Stamp request_id + tenant_id, enforce auth, emit one access log per request."""
    rid = request.headers.get("X-Request-ID") or uuid.uuid4().hex
    request.state.request_id = rid

    # Auth check (skipped for public paths and when AUTH_REQUIRED is false)
    tenant_id = "anonymous"
    path = request.url.path
    is_public = path in _PUBLIC_PATHS or path.startswith("/docs/") or path.startswith("/redoc")
    if _AUTH_REQUIRED and not is_public:
        api_key = request.headers.get("X-API-Key", "")
        if api_key not in _API_KEYS:
            logger.warning(
                "auth_rejected",
                extra={"request_id": rid, "path": path, "method": request.method},
            )
            return _error_response(401, "Missing or invalid X-API-Key.", rid)
        tenant_id = _API_KEYS[api_key]
    elif _API_KEYS:
        api_key = request.headers.get("X-API-Key", "")
        if api_key in _API_KEYS:
            tenant_id = _API_KEYS[api_key]
    request.state.tenant_id = tenant_id

    start = time.monotonic()
    try:
        response = await call_next(request)
        status = response.status_code
    except Exception:
        logger.exception(
            "request_failed",
            extra={
                "request_id": rid,
                "tenant_id": tenant_id,
                "method": request.method,
                "path": path,
                "duration_ms": round((time.monotonic() - start) * 1000, 2),
            },
        )
        raise

    response.headers["X-Request-ID"] = rid
    logger.info(
        "request",
        extra={
            "request_id": rid,
            "tenant_id": tenant_id,
            "method": request.method,
            "path": path,
            "status": status,
            "duration_ms": round((time.monotonic() - start) * 1000, 2),
        },
    )
    return response


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", "")


# ----- Error envelope -----

_STATUS_TO_CODE = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    422: "validation_error",
    500: "internal_error",
    502: "upstream_error",
    503: "not_ready",
}


def _error_response(status_code: int, message: str, request_id: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": _STATUS_TO_CODE.get(status_code, "error"),
                "message": message,
                "request_id": request_id,
            }
        },
    )


@app.exception_handler(HTTPException)
async def _http_exception_handler(request: Request, exc: HTTPException):
    detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
    return _error_response(exc.status_code, detail, _request_id(request))


@app.exception_handler(RequestValidationError)
async def _validation_exception_handler(request: Request, exc: RequestValidationError):
    errors = exc.errors()
    if errors:
        first = errors[0]
        loc = ".".join(str(p) for p in first.get("loc", []))
        message = f"{loc}: {first.get('msg', 'invalid')}" if loc else first.get("msg", "invalid")
    else:
        message = "Validation error."
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": "validation_error",
                "message": message,
                "request_id": _request_id(request),
                "details": errors,
            }
        },
    )


@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled exception", exc_info=exc)
    return _error_response(500, "Internal server error.", _request_id(request))


# ----- Handlers (shared by /v1 and legacy routes) -----

def _do_predict_explain(body: PredictRequest) -> Dict[str, Any]:
    if not _PLM_AVAILABLE:
        raise HTTPException(
            status_code=503,
            detail=(
                "PLM dependencies are not installed in this build. "
                "Install requirements.txt (not requirements-llm.txt) to enable /v1/predict. "
                f"Import error: {_PLM_IMPORT_ERROR}"
            ),
        )
    if not roberta_found:
        raise HTTPException(
            status_code=503,
            detail=f"Base encoder roberta-base-pm-m3-voc-hf not found under {MODELS_DIR}.",
        )

    if body.model is None and DEFAULT_MODEL_NAME is None:
        raise HTTPException(
            status_code=400,
            detail=(
                "No model provided and DEFAULT_MODEL is not set. "
                "Pass `model` (a logical name from /v1/models) in the request body."
            ),
        )

    resolved_model = _resolve_model(body.model)
    if resolved_model is None:
        requested = body.model or DEFAULT_MODEL_NAME
        raise HTTPException(status_code=404, detail=f"Model '{requested}' not found in registry or on disk.")

    logger.info("Explain method: %s", body.explain_method)
    logger.info("Model: %s", resolved_model)
    logger.info("Confidence threshold: %s", body.confidence_threshold)

    result = run_prediction(
        text=body.note,
        method=body.explain_method,
        model=resolved_model,
        confidence_threshold=body.confidence_threshold,
    )
    if isinstance(result, dict) and "error" in result and "icd_codes" not in result:
        raise HTTPException(status_code=502, detail=str(result["error"]))
    return result


def _do_predict_llm(body: LlmPredictRequest) -> Dict[str, Any]:
    extras = body.options.model_dump(exclude_none=True) if body.options else None
    try:
        return predict_codes_with_llm(
            note=body.note,
            model_name=body.model_name,
            icd_version=body.icd_version,
            extras=extras,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except LLMGenerationError as exc:
        raise HTTPException(status_code=502, detail=str(exc))


def _do_deidentify(body: DeidentifyRequest) -> Dict[str, Any]:
    try:
        deidentified = deidentify_note(note=body.note, model_name=body.model)
    except DeidentificationError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Unexpected error during de-identification")
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"deidentified_note": deidentified}


def _do_list_models() -> Dict[str, Any]:
    return {"models": discover_models()}


def _do_list_methods() -> Dict[str, Any]:
    return {"methods": EXPLAIN_METHODS}


def _do_health() -> Dict[str, Any]:
    return {
        "status": "ok",
        "roberta_found": roberta_found,
        "default_model": DEFAULT_MODEL_NAME,
    }


def _do_readyz() -> JSONResponse:
    if _ready:
        return JSONResponse(
            status_code=200,
            content={"status": "ready", "default_model": DEFAULT_MODEL_NAME},
        )
    return JSONResponse(
        status_code=503,
        content={
            "status": "not_ready",
            "default_model": DEFAULT_MODEL_NAME,
            "reason": _ready_reason,
        },
    )


_ERROR_RESPONSES: Dict[int | str, Dict[str, Any]] = {
    400: {"model": ApiErrorEnvelope},
    404: {"model": ApiErrorEnvelope},
    422: {"model": ApiErrorEnvelope},
    500: {"model": ApiErrorEnvelope},
    502: {"model": ApiErrorEnvelope},
    503: {"model": ApiErrorEnvelope},
}


# ----- /v1 routes -----

@app.post("/v1/predict", response_model=PlmPredictResponse, responses=_ERROR_RESPONSES, tags=["predict"])
def v1_predict(body: PredictRequest):
    """Predict ICD/CPT codes using a local PLM with evidence spans."""
    return _do_predict_explain(body)


@app.post("/v1/predict/llm", response_model=LlmPredictResponse, responses=_ERROR_RESPONSES, tags=["predict"])
def v1_predict_llm(body: LlmPredictRequest):
    """Predict ICD/CPT codes using a hosted LLM."""
    return _do_predict_llm(body)


@app.post("/v1/deidentify", response_model=DeidentifyResponse, responses=_ERROR_RESPONSES, tags=["deidentify"])
def v1_deidentify(body: DeidentifyRequest):
    """De-identify a clinical note using the configured LLM."""
    return _do_deidentify(body)


@app.get("/v1/models", response_model=ModelsResponse, tags=["meta"])
def v1_list_models():
    return _do_list_models()


@app.get("/v1/explain-methods", response_model=ExplainMethodsResponse, tags=["meta"])
def v1_list_explain_methods():
    return _do_list_methods()


@app.get("/v1/healthz", response_model=HealthResponse, tags=["meta"])
def v1_health():
    """Liveness probe — returns 200 as long as the process is up."""
    return _do_health()


@app.get("/v1/readyz", tags=["meta"])
def v1_readyz():
    """Readiness probe — returns 200 only after the default model is warm."""
    return _do_readyz()


# ----- Legacy unversioned routes (deprecated; will be removed in the next release) -----

@app.post("/predict-explain", response_model=PlmPredictResponse, responses=_ERROR_RESPONSES, deprecated=True, tags=["legacy"])
def predict_explain(body: PredictRequest):
    return _do_predict_explain(body)


@app.post("/predict-explain-llm", response_model=LlmPredictResponse, responses=_ERROR_RESPONSES, deprecated=True, tags=["legacy"])
def predict_explain_with_llm(body: LlmPredictRequest):
    return _do_predict_llm(body)


@app.post("/deidentify", response_model=DeidentifyResponse, responses=_ERROR_RESPONSES, deprecated=True, tags=["legacy"])
def deidentify(body: DeidentifyRequest):
    return _do_deidentify(body)


@app.get("/models", response_model=ModelsResponse, deprecated=True, tags=["legacy"])
def list_models():
    return _do_list_models()


@app.get("/explain-methods", response_model=ExplainMethodsResponse, deprecated=True, tags=["legacy"])
def list_explain_methods():
    return _do_list_methods()


@app.get("/healthz", response_model=HealthResponse, tags=["meta"])
def health_check():
    """Liveness probe. /readyz (model-loaded readiness) is on the roadmap."""
    return _do_health()


if __name__ == "__main__":
    # The server starts even without local PLM weights: LLM endpoints still work and
    # /v1/readyz will report 503 until a base encoder + DEFAULT_MODEL are available.
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 8084)))
