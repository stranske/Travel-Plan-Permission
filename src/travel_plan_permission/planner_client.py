"""Client for the planner-facing Travel-Plan-Permission HTTP transport."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib import error, request

from .planner_status import format_proposal_status_path
from .policy_api import (
    PlannerProposalEvaluationResult,
    PlannerProposalOperationResponse,
    acceptable_proposal_execution_ids,
)

JsonPayload = dict[str, object]
Sleeper = Callable[[float], None]


@dataclass(frozen=True)
class PlannerJsonResponse:
    """Raw JSON response returned by the planner transport layer."""

    status_code: int
    body: Any
    text: str


Transport = Callable[[str, str, dict[str, str], JsonPayload | None, float], PlannerJsonResponse]


class PlannerTransportError(RuntimeError):
    """Base exception for planner transport failures."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        payload: object | None = None,
        text: str | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload
        self.text = text
        self.retryable = retryable


class PlannerHttpError(PlannerTransportError):
    """Raised when the service returns a non-success HTTP status."""


class PlannerMalformedResponseError(PlannerTransportError):
    """Raised when the service response cannot be parsed as the expected model."""


class PlannerPollingTimeout(PlannerTransportError):
    """Raised when bounded polling never reaches a terminal execution state."""

    def __init__(
        self,
        message: str,
        *,
        attempts: int,
        last_response: PlannerProposalOperationResponse | None,
    ) -> None:
        super().__init__(message, retryable=True)
        self.attempts = attempts
        self.last_response = last_response


def urllib_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    json_body: JsonPayload | None,
    timeout: float,
) -> PlannerJsonResponse:
    """Issue a JSON HTTP request using the Python standard library."""

    encoded_body = None
    request_headers = dict(headers)
    if json_body is not None:
        encoded_body = json.dumps(json_body).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")
    req = request.Request(url, data=encoded_body, headers=request_headers, method=method)
    try:
        with request.urlopen(req, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
            status_code = response.status
    except error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        status_code = exc.code
    except error.URLError as exc:
        raise PlannerTransportError(
            f"{method} {url} failed: {exc.reason}",
            retryable=True,
        ) from exc

    body: Any = None
    if raw:
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = raw
    return PlannerJsonResponse(status_code=status_code, body=body, text=raw)


def _payload_str_field(payload: dict[str, object], key: str) -> str | None:
    if key not in payload:
        return None
    value = payload[key]
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return str(value)


def _execution_ids_linked(
    requested: str,
    observed: str,
    *,
    trip_id: str,
    proposal_id: str,
    proposal_version: str,
) -> bool:
    if requested == observed:
        return True
    acceptable = acceptable_proposal_execution_ids(
        trip_id=trip_id,
        proposal_id=proposal_id,
        proposal_version=proposal_version,
    )
    return requested in acceptable and observed in acceptable


def _raise_linkage_error(step: str, payload: JsonPayload) -> None:
    raise PlannerMalformedResponseError(
        f"{step} response identity does not match the requested proposal/execution",
        payload=payload,
        retryable=False,
    )


class TravelPlanPermissionClient:
    """Typed client for planner proposal submission and result polling."""

    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        timeout: float = 10.0,
        transport: Transport = urllib_transport,
        sleeper: Sleeper = time.sleep,
    ) -> None:
        if not base_url:
            raise ValueError("base_url is required")
        if not token:
            raise ValueError("token is required")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._transport = transport
        self._sleeper = sleeper
        self._headers = {"Authorization": f"Bearer {token}"}

    def submit_proposal(
        self,
        *,
        trip_plan: JsonPayload,
        request_payload: JsonPayload,
    ) -> PlannerProposalOperationResponse:
        payload = self._request_json(
            "POST",
            "/api/planner/proposals",
            json_body={"trip_plan": trip_plan, "request": request_payload},
            step="proposal submission",
        )
        return self._parse_operation(payload, step="proposal submission")

    def poll_status(
        self,
        *,
        proposal_id: str,
        execution_id: str,
    ) -> PlannerProposalOperationResponse:
        payload = self._request_json(
            "GET",
            format_proposal_status_path(proposal_id=proposal_id, execution_id=execution_id),
            json_body=None,
            step="proposal status",
        )
        parsed = self._parse_operation(payload, step="proposal status")
        self._validate_poll_status_linkage(
            payload,
            parsed,
            requested_proposal_id=proposal_id,
            requested_execution_id=execution_id,
        )
        return parsed

    def fetch_evaluation_result(
        self,
        *,
        execution_id: str,
    ) -> PlannerProposalEvaluationResult:
        payload = self._request_json(
            "GET",
            f"/api/planner/executions/{execution_id}/evaluation-result",
            json_body=None,
            step="evaluation result",
        )
        try:
            parsed = PlannerProposalEvaluationResult.model_validate(payload)
        except ValueError as exc:
            raise PlannerMalformedResponseError(
                f"evaluation result returned malformed response: {payload!r}",
                payload=payload,
                retryable=False,
            ) from exc
        if not _execution_ids_linked(
            execution_id,
            parsed.execution_id,
            trip_id=parsed.trip_id,
            proposal_id=parsed.proposal_id,
            proposal_version=parsed.proposal_version,
        ):
            _raise_linkage_error("evaluation result", payload)
        return parsed

    def wait_for_terminal_status(
        self,
        *,
        proposal_id: str,
        execution_id: str,
        max_attempts: int = 3,
    ) -> PlannerProposalOperationResponse:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        last_response: PlannerProposalOperationResponse | None = None
        for attempt in range(max_attempts):
            last_response = self.poll_status(
                proposal_id=proposal_id,
                execution_id=execution_id,
            )
            execution_status = last_response.execution_status
            if execution_status is not None and execution_status.terminal:
                return last_response
            if last_response.submission_status in {"succeeded", "failed", "unavailable"}:
                return last_response
            if attempt < max_attempts - 1 and execution_status is not None:
                poll_after_seconds = execution_status.poll_after_seconds
                if poll_after_seconds is not None and poll_after_seconds > 0:
                    self._sleeper(poll_after_seconds)
        raise PlannerPollingTimeout(
            "proposal status polling did not reach a terminal state",
            attempts=max_attempts,
            last_response=last_response,
        )

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: JsonPayload | None,
        step: str,
    ) -> JsonPayload:
        url = f"{self.base_url}{path}"
        response = self._transport(method, url, self._headers, json_body, self.timeout)
        if response.status_code < 200 or response.status_code >= 300:
            raise PlannerHttpError(
                f"{step} failed with HTTP {response.status_code}",
                status_code=response.status_code,
                payload=response.body,
                text=response.text,
                retryable=response.status_code >= 500 or response.status_code == 429,
            )
        if not isinstance(response.body, dict):
            raise PlannerMalformedResponseError(
                f"{step} returned non-object JSON",
                status_code=response.status_code,
                payload=response.body,
                text=response.text,
                retryable=False,
            )
        return response.body

    def _parse_operation(
        self,
        payload: JsonPayload,
        *,
        step: str,
    ) -> PlannerProposalOperationResponse:
        try:
            return PlannerProposalOperationResponse.model_validate(payload)
        except ValueError as exc:
            raise PlannerMalformedResponseError(
                f"{step} returned malformed response: {payload!r}",
                payload=payload,
                retryable=False,
            ) from exc

    def _validate_poll_status_linkage(
        self,
        payload: JsonPayload,
        parsed: PlannerProposalOperationResponse,
        *,
        requested_proposal_id: str,
        requested_execution_id: str,
    ) -> None:
        result_payload = parsed.result_payload
        proposal_status = parsed.proposal_status

        payload_proposal_id = _payload_str_field(result_payload, "proposal_id")
        status_proposal_id = proposal_status.proposal_id if proposal_status is not None else None

        if payload_proposal_id is not None and payload_proposal_id != requested_proposal_id:
            _raise_linkage_error("proposal status", payload)
        if status_proposal_id is not None and status_proposal_id != requested_proposal_id:
            _raise_linkage_error("proposal status", payload)
        if (
            payload_proposal_id is not None
            and status_proposal_id is not None
            and payload_proposal_id != status_proposal_id
        ):
            _raise_linkage_error("proposal status", payload)

        trip_id = _payload_str_field(result_payload, "trip_id")
        proposal_version = _payload_str_field(result_payload, "proposal_version")
        if proposal_status is not None:
            status_trip_id = proposal_status.trip_id
            status_proposal_version = proposal_status.proposal_version
            if (
                trip_id is not None
                and status_trip_id is not None
                and trip_id != status_trip_id
            ):
                _raise_linkage_error("proposal status", payload)
            if (
                proposal_version is not None
                and status_proposal_version is not None
                and proposal_version != status_proposal_version
            ):
                _raise_linkage_error("proposal status", payload)
            if trip_id is None:
                trip_id = proposal_status.trip_id
            if proposal_version is None:
                proposal_version = proposal_status.proposal_version

        linked_trip_id = trip_id
        linked_proposal_id = payload_proposal_id
        if linked_proposal_id is None:
            linked_proposal_id = status_proposal_id
        linked_proposal_version = proposal_version
        identity_ready = (
            linked_trip_id is not None
            and linked_proposal_id is not None
            and linked_proposal_version is not None
        )

        payload_execution_id = _payload_str_field(result_payload, "execution_id")
        if payload_execution_id is not None:
            if identity_ready:
                assert linked_trip_id is not None
                assert linked_proposal_id is not None
                assert linked_proposal_version is not None
                if not _execution_ids_linked(
                    requested_execution_id,
                    payload_execution_id,
                    trip_id=linked_trip_id,
                    proposal_id=linked_proposal_id,
                    proposal_version=linked_proposal_version,
                ):
                    _raise_linkage_error("proposal status", payload)
            elif payload_execution_id != requested_execution_id:
                _raise_linkage_error("proposal status", payload)

        if proposal_status is not None:
            observed_execution_id = proposal_status.execution_id
            status_linked_proposal_id = status_proposal_id or payload_proposal_id
            if (
                status_linked_proposal_id is not None
                and linked_trip_id is not None
                and linked_proposal_version is not None
            ):
                if not _execution_ids_linked(
                    requested_execution_id,
                    observed_execution_id,
                    trip_id=linked_trip_id,
                    proposal_id=status_linked_proposal_id,
                    proposal_version=linked_proposal_version,
                ):
                    _raise_linkage_error("proposal status", payload)
            elif observed_execution_id != requested_execution_id:
                _raise_linkage_error("proposal status", payload)

            if payload_execution_id is not None and observed_execution_id != payload_execution_id:
                if identity_ready:
                    assert linked_trip_id is not None
                    assert linked_proposal_id is not None
                    assert linked_proposal_version is not None
                    if not _execution_ids_linked(
                        payload_execution_id,
                        observed_execution_id,
                        trip_id=linked_trip_id,
                        proposal_id=linked_proposal_id,
                        proposal_version=linked_proposal_version,
                    ):
                        _raise_linkage_error("proposal status", payload)
                else:
                    _raise_linkage_error("proposal status", payload)
