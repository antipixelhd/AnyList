"""Fast JSON and zstd codec helpers powered by Rust ``orjson`` / ``pydantic_core`` and ``zstandard``.

FastAPI's normal response handler runs pure-Python ``jsonable_encoder`` and
stdlib ``json.dumps`` (and re-validates already-constructed ``BaseModel``
instances when ``response_model`` is set). This module routes plain JSON
objects and already-validated ``BaseModel`` responses straight through
``pydantic_core``'s Rust serializer, parses incoming JSON payloads with Rust
``orjson.loads``, and compresses in-process cache payloads with ``zstd``.
"""

import json
import threading
import zlib
from datetime import date, datetime
from decimal import Decimal
from email.message import Message
from enum import Enum
from typing import Any, Callable, Coroutine
from uuid import UUID

try:
    import orjson as _orjson
except ImportError:  # pragma: no cover - fallback for minimal environments
    _orjson = None

try:
    import zstandard as _zstandard
except ImportError:  # pragma: no cover - fallback for minimal environments
    _zstandard = None

import pydantic_core
from fastapi import HTTPException, params
from fastapi.datastructures import DefaultPlaceholder
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError, ResponseValidationError
from fastapi.routing import (
    APIRoute,
    _build_response_args,
    is_body_allowed_for_status_code,
    run_endpoint_function,
    solve_dependencies,
)
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError
from starlette.requests import Request
from starlette.responses import Response

_ZSTD_LOCAL = threading.local()

CODEC_INFO: dict[str, str] = {
    "json_loads": "orjson" if _orjson is not None else "pydantic_core",
    "json_dumps": "pydantic_core",
    "compression": "zstd" if _zstandard is not None else "zlib",
}


def loads(data: bytes | bytearray | memoryview | str) -> Any:
    """Parse UTF-8 JSON bytes or str with Rust ``orjson`` (5-10x faster than stdlib)."""
    if _orjson is not None:
        return _orjson.loads(data)
    return pydantic_core.from_json(data)


def json_serializer(content: Any) -> str:
    """Serialize a SQLAlchemy JSON value to UTF-8 text with the fastest codec."""
    if _orjson is not None:
        # orjson emits non-finite floats as JSON ``null`` and handles the common
        # datetime/UUID types natively.  The fallback keeps the same project
        # defaults for Decimal, sets, bytes, and Pydantic models.
        try:
            return _orjson.dumps(content, default=_json_default).decode("utf-8")
        except TypeError:
            # Keep the existing pydantic_core fallback for values whose custom
            # encoder result is not accepted by orjson.
            pass
    return pydantic_core.to_json(content, fallback=_json_default).decode("utf-8")


def json_deserializer(data: bytes | bytearray | memoryview | str) -> Any:
    """Deserialize SQLAlchemy JSON and JSONB text with the Rust JSON parser.

    SQLAlchemy's asyncpg dialect passes decoded JSON and JSONB text here after
    its native connection codec strips the JSONB binary prefix.
    """
    return loads(data)


def compress_bytes(raw: bytes, *, level: int = 1) -> bytes:
    """Compress ephemeral in-memory bytes using fast ``zstd`` (with ``zlib`` fallback)."""
    if _zstandard is not None:
        ctx = getattr(_ZSTD_LOCAL, "compressor", None)
        if ctx is None or getattr(_ZSTD_LOCAL, "level", None) != level:
            ctx = _zstandard.ZstdCompressor(level=level)
            _ZSTD_LOCAL.compressor = ctx
            _ZSTD_LOCAL.level = level
        return ctx.compress(raw)
    return zlib.compress(raw, level=level)


def decompress_bytes(blob: bytes) -> bytes:
    """Decompress ephemeral in-memory bytes produced by ``compress_bytes``."""
    if _zstandard is not None:
        dctx = getattr(_ZSTD_LOCAL, "decompressor", None)
        if dctx is None:
            dctx = _zstandard.ZstdDecompressor()
            _ZSTD_LOCAL.decompressor = dctx
        return dctx.decompress(blob)
    return zlib.decompress(blob)


def _json_default(obj: Any) -> Any:
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, UUID):
        return str(obj)
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if isinstance(obj, (set, frozenset)):
        return list(obj)
    if isinstance(obj, bytes):
        return obj.decode("utf-8")
    return jsonable_encoder(obj)


def dumps_bytes(content: Any) -> bytes:
    """Serialize any JSON-compatible value directly to UTF-8 JSON bytes in Rust."""
    return pydantic_core.to_json(content, fallback=_json_default)


class FastJSONResponse(Response):
    media_type = "application/json"

    def render(self, content: Any) -> bytes:
        return dumps_bytes(content)


class FastJSONRoute(APIRoute):
    """Use ``FastJSONResponse`` / direct Rust model serialization for JSON endpoints."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        # Explicit non-JSON response classes and generators retain FastAPI's
        # complete response handling, including streaming and file responses.
        response_class = self.response_class
        if (
            not isinstance(response_class, DefaultPlaceholder)
            and not issubclass(response_class, JSONResponse)
            and not issubclass(response_class, FastJSONResponse)
        ) or self.dependant.is_async_gen_callable or self.dependant.is_gen_callable:
            return super().get_route_handler()

        model_type = self.response_model
        direct_model = (
            isinstance(model_type, type)
            and issubclass(model_type, BaseModel)
            and self.response_model_include is None
            and self.response_model_exclude is None
            and not self.response_model_exclude_unset
            and not self.response_model_exclude_defaults
        )
        if model_type is not None and not direct_model:
            return super().get_route_handler()

        by_alias = self.response_model_by_alias
        exclude_none = self.response_model_exclude_none

        async def app(request: Request) -> Response:
            body: Any = None
            if self.body_field:
                is_body_form = isinstance(self.body_field.field_info, params.Form)
                try:
                    if is_body_form:
                        body = await request.form()
                        file_stack = request.scope.get("fastapi_middleware_astack")
                        if file_stack is not None:
                            file_stack.push_async_callback(body.close)
                    else:
                        body_bytes = await request.body()
                        if body_bytes:
                            content_type = request.headers.get("content-type")
                            if content_type:
                                message = Message()
                                message["content-type"] = content_type
                                is_json = (
                                    message.get_content_maintype() == "application"
                                    and (
                                        message.get_content_subtype() == "json"
                                        or message.get_content_subtype().endswith("+json")
                                    )
                                )
                            else:
                                is_json = False
                            if is_json:
                                try:
                                    body = loads(body_bytes)
                                except ValueError as exc:
                                    pos = getattr(exc, "pos", 0)
                                    msg = getattr(exc, "msg", str(exc))
                                    raise RequestValidationError(
                                        [{
                                            "type": "json_invalid",
                                            "loc": ("body", pos),
                                            "msg": "JSON decode error",
                                            "input": {},
                                            "ctx": {"error": msg},
                                        }],
                                        body=body_bytes.decode("utf-8", errors="replace"),
                                    ) from exc
                            else:
                                body = body_bytes
                except RequestValidationError:
                    raise
                except json.JSONDecodeError as exc:
                    raise RequestValidationError(
                        [{
                            "type": "json_invalid",
                            "loc": ("body", exc.pos),
                            "msg": "JSON decode error",
                            "input": {},
                            "ctx": {"error": exc.msg},
                        }],
                        body=exc.doc,
                    ) from exc
                except HTTPException:
                    raise
                except Exception as exc:
                    raise HTTPException(
                        status_code=400,
                        detail="There was an error parsing the body",
                    ) from exc

            solved = await solve_dependencies(
                request=request,
                dependant=self.dependant,
                body=body,
                dependency_overrides_provider=self.dependency_overrides_provider,
                async_exit_stack=request.scope["fastapi_inner_astack"],
                embed_body_fields=self._embed_body_fields,
            )
            if solved.errors:
                raise RequestValidationError(solved.errors, body=body)

            raw_response = await run_endpoint_function(
                dependant=self.dependant,
                values=solved.values,
                is_coroutine=self.dependant.is_coroutine_callable,
            )
            if isinstance(raw_response, Response):
                if raw_response.background is None:
                    raw_response.background = solved.background_tasks
                return raw_response

            response_args = _build_response_args(
                status_code=self.status_code,
                solved_result=solved,
            )
            status_code = response_args.get("status_code", 200)
            if direct_model:
                if type(raw_response) is model_type:
                    payload_bytes = (
                        b""
                        if not is_body_allowed_for_status_code(status_code)
                        else raw_response.model_dump_json(by_alias=by_alias, exclude_none=exclude_none).encode("utf-8")
                    )
                    response = Response(
                        content=payload_bytes,
                        media_type="application/json",
                        **response_args,
                    )
                    response.headers.raw.extend(solved.response.headers.raw)
                    return response
                # Dict or subclass returned for a BaseModel response_model: validate once
                # via Pydantic in Rust and serialize directly to UTF-8 JSON bytes.
                try:
                    validated = model_type.model_validate(raw_response, from_attributes=True)
                except ValidationError as exc:
                    raise ResponseValidationError(
                        errors=exc.errors(), body=raw_response
                    ) from exc
                payload_bytes = (
                    b""
                    if not is_body_allowed_for_status_code(status_code)
                    else validated.model_dump_json(by_alias=by_alias, exclude_none=exclude_none).encode("utf-8")
                )
                response = Response(
                    content=payload_bytes,
                    media_type="application/json",
                    **response_args,
                )
                response.headers.raw.extend(solved.response.headers.raw)
                return response

            response = FastJSONResponse(raw_response, **response_args)
            if not is_body_allowed_for_status_code(response.status_code):
                response.body = b""
            response.headers.raw.extend(solved.response.headers.raw)
            return response

        return app
