"""Invocations-protocol entry point for the redact-then-classify hosted agent.

The container starts this. Everything it does is in redact_then_classify.handle;
this file's only jobs are to speak the protocol and to make sure that no failure,
of any kind, returns anything that could carry email content.

SANITIZED FAILURES. Three response shapes and no others:

    400 invalid_request   the body did not parse
    502 redaction_failed  the boundary could not be guaranteed
    502 internal_error    anything else at all

The message on each is a fixed string. Provider messages, exception text, status
bodies, tokens and endpoints never appear, because any of them can quote the input
back. The activity id is echoed when one was parsed, because it is the caller's own
correlation handle and is not content.

BLOCKING WORK OFF THE EVENT LOOP. handle() uses urllib and the synchronous OpenAI
client, so it is run in a worker thread. Calling it directly in the coroutine would
stall the readiness probe under any concurrency and get the container recycled.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

from azure.ai.agentserver.invocations import InvocationAgentServerHost
from starlette.requests import Request
from starlette.responses import JSONResponse

from optionb.contract import RedactionError
from hosted.redact_then_classify import InvalidRequest, handle

# Aggregate-only logging. No handler in this file ever logs a request body, a
# redacted string, a provider message or an exception's own text.
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
logger = logging.getLogger("redact-then-classify")

app = InvocationAgentServerHost()


def _failure(status: int, error: str, activity_id: str | None) -> JSONResponse:
    payload: dict[str, Any] = {"error": error, "message": _MESSAGES[error]}
    if activity_id:
        payload["activity_id"] = activity_id
    return JSONResponse(payload, status_code=status)


_MESSAGES = {
    "invalid_request": "Request was not valid",
    "redaction_failed": "Email was not classified",
    "internal_error": "Email was not classified",
}


@app.invoke_handler
async def invoke(request: Request) -> JSONResponse:
    """POST /invocations. One email in, one classification out, or a clean failure."""
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001 - a malformed body is a 400, not a crash
        return _failure(400, "invalid_request", None)

    # Read the activity id for correlation only. handle() validates it properly;
    # this is just so a 400 can still be tied to the caller's record.
    activity_id = None
    if isinstance(payload, dict) and isinstance(payload.get("activity_id"), str):
        activity_id = payload["activity_id"] or None

    try:
        result = await asyncio.to_thread(handle, payload)
    except InvalidRequest:
        logger.info("invalid request activity=%s", activity_id)
        return _failure(400, "invalid_request", activity_id)
    except RedactionError as exc:
        # Fail closed. The classifier was not called: handle() raises from the
        # redaction step, which runs before any model call is constructed.
        logger.warning(
            "redaction failed activity=%s type=%s", activity_id, type(exc).__name__
        )
        return _failure(502, "redaction_failed", activity_id)
    except Exception as exc:  # noqa: BLE001
        # Includes an output-floor trip, which means the model wrote something
        # that failed the shape checks. Refusing is the correct outcome.
        logger.warning(
            "classification failed activity=%s type=%s", activity_id, type(exc).__name__
        )
        return _failure(502, "internal_error", activity_id)

    logger.info(
        "classified activity=%s gate=%s redactions=%s",
        result["classification"]["activity_id"],
        result["classification"]["decision_gate"],
        result["redaction"]["redaction_count"],
    )
    return JSONResponse(result, status_code=200)


if __name__ == "__main__":
    app.run()
