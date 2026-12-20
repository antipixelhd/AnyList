"""Small JSON response path for untyped read endpoints.

FastAPI's normal response handler runs ``jsonable_encoder`` for every plain
object. The hot catalogue routes already return JSON-compatible dictionaries,
so this route keeps those values intact until the stdlib encoder's C path.
"""

import json
from datetime import date, datetime
from decimal import Decimal
from email.message import Message
from enum import Enum
from typing import Any, Callable, Coroutine
from uuid import UUID

from fastapi import HTTPException, params
from fastapi.datastructures import DefaultPlaceholder
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.routing import (
    APIRoute,
    _build_response_args,
    is_body_allowed_for_status_code,
    run_endpoint_function,
    solve_dependencies,
)
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import Response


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


class FastJSONResponse(Response):
    media_type = "application/json"

    def render(self, content: Any) -> bytes:
        return json.dumps(
            content,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            default=_json_default,
        ).encode("utf-8")


class FastJSONRoute(APIRoute):
    """Use ``FastJSONResponse`` for response-model-free JSON endpoints."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        # Explicit non-JSON response classes and generators retain FastAPI's
        # complete response handling, including streaming and file responses.
        response_class = self.response_class
        if self.response_model is not None or (
            not isinstance(response_class, DefaultPlaceholder)
            and not issubclass(response_class, JSONResponse)
        ) or self.dependant.is_async_gen_callable or self.dependant.is_gen_callable:
            return super().get_route_handler()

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
                            body = await request.json() if is_json else body_bytes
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
            response = FastJSONResponse(raw_response, **response_args)
            if not is_body_allowed_for_status_code(response.status_code):
                response.body = b""
            response.headers.raw.extend(solved.response.headers.raw)
            return response

        return app
