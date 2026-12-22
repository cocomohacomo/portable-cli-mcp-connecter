"""Durable bridge between provider adapters and the SQLite run/event ledger."""
from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator

from .adapter import AdapterEvent, AdapterHost, AdapterRequest, AdapterResult
from .store import StateStore, StoreError
from .ipc import IPCError


class BridgeError(RuntimeError):
    """A request could not be safely admitted or completed."""


def _public_event(event: dict[str, Any]) -> dict[str, Any]:
    """Convert a raw SQLite event row into the stable bridge event contract."""
    serialized = event.get("payload_json")
    if isinstance(serialized, str):
        try:
            payload = json.loads(serialized)
        except (TypeError, ValueError) as exc:
            raise BridgeError("stored event payload is not valid JSON") from exc
    else:
        payload = event.get("payload")
    if not isinstance(payload, dict):
        raise BridgeError("stored event payload must be a JSON object")
    required = ("event_id", "run_id", "sequence", "event_type", "created_at")
    if any(key not in event for key in required):
        raise BridgeError("stored event is missing required metadata")
    return {
        "event_id": event["event_id"],
        "run_id": event["run_id"],
        "sequence": int(event["sequence"]),
        "event_type": event["event_type"],
        "created_at": event["created_at"],
        "payload": payload,
    }


def _request_payload(request: AdapterRequest) -> dict[str, Any]:
    return {
        "operation": request.operation,
        "payload": dict(request.payload),
        "session_id": request.session_id,
        "deadline": request.deadline,
        "idempotency_key": request.idempotency_key,
        "timeout_seconds": request.timeout_seconds,
    }


class SessionEventBridge:
    """Persist admission, provider events, and terminal outcomes around adapter calls.

    Duplicate request IDs are never re-executed. If a prior execution is still
    non-terminal, the caller receives its durable state and must query/reconcile.
    """

    def __init__(self, store: StateStore, adapters: AdapterHost) -> None:
        self.store = store
        self.adapters = adapters

    async def execute(self, provider_id: str, request: AdapterRequest) -> tuple[dict[str, Any], AdapterResult | None, bool]:
        run, created = self.store.create_run(
            request.request_id, provider_id, _request_payload(request)
        )
        if not created:
            return run, None, False
        try:
            self.store.transition(run["run_id"], "persisted")
            self.store.transition(run["run_id"], "starting")
            self.store.transition(run["run_id"], "running")
            result = await self.adapters.invoke(provider_id, request)
            self.store.append_event(
                run["run_id"], f'{run["run_id"]}:result', "adapter.result",
                {
                    "request_id": result.request_id,
                    "status": result.status,
                    "payload": dict(result.payload),
                    "provider_session_id": result.provider_session_id,
                    "usage": dict(result.usage),
                },
            )
            current = self.store.get_run(run["run_id"])
            if current["state"] in ("succeeded", "failed", "cancelled", "unknown"):
                return current, result, True
            failed = result.status == "failed"
            stopped = failed and result.payload.get("error") == "cancelled"
            try:
                final = self.store.transition(
                    run["run_id"], "cancelled" if stopped else "failed" if failed else "succeeded",
                    error_code="provider_reported_failure" if failed and not stopped else None,
                    provider_session_id=result.provider_session_id,
                )
            except Exception:
                current = self.store.get_run(run["run_id"])
                if current["state"] not in ("succeeded", "failed", "cancelled", "unknown"):
                    raise
                final = current
            return final, result, True
        except asyncio.CancelledError:
            self._mark_unknown(run["run_id"], "bridge_cancelled")
            raise
        except TimeoutError:
            self._mark_unknown(run["run_id"], "provider_timeout_outcome_unknown")
            raise
        except IPCError:
            self._mark_unknown(run["run_id"], "worker_ipc_outcome_unknown")
            raise
        except BaseException as exc:
            self._mark_failed(run["run_id"], type(exc).__name__)
            raise
        finally:
            self.adapters.release_request(request.request_id)

    async def stream(self, provider_id: str, request: AdapterRequest) -> AsyncIterator[dict[str, Any]]:
        run, created = self.store.create_run(
            request.request_id, provider_id, _request_payload(request)
        )
        if not created:
            for stored_event in self.store.get_events(run["run_id"]):
                event = _public_event(stored_event)
                # Replays contain provider frames only, not internal ledger transitions.
                if "provider_event_id" in event["payload"]:
                    yield event
            return
        try:
            self.store.transition(run["run_id"], "persisted")
            self.store.transition(run["run_id"], "starting")
            self.store.transition(run["run_id"], "running")
            async for event in self.adapters.stream(provider_id, request):
                stored, _ = self.store.append_event(
                    run["run_id"],
                    f'{run["run_id"]}:{event.event_id}',
                    event.event_type,
                    {
                        "provider_event_id": event.event_id,
                        "provider_sequence": event.sequence,
                        "occurred_at": event.occurred_at,
                        "payload": dict(event.payload),
                    },
                )
                yield _public_event(stored)
            current = self.store.get_run(run["run_id"])
            if current["state"] not in ("succeeded", "failed", "cancelled", "unknown"):
                try:
                    self.store.transition(run["run_id"], "succeeded")
                except Exception:
                    current = self.store.get_run(run["run_id"])
                    if current["state"] not in ("succeeded", "failed", "cancelled", "unknown"):
                        raise
        except asyncio.CancelledError:
            self._mark_unknown(run["run_id"], "stream_cancelled")
            raise
        except GeneratorExit:
            self._mark_unknown(run["run_id"], "stream_consumer_disconnected")
            raise
        except TimeoutError:
            self._mark_unknown(run["run_id"], "stream_timeout_outcome_unknown")
            raise
        except IPCError:
            self._mark_unknown(run["run_id"], "worker_ipc_outcome_unknown")
            raise
        except BaseException as exc:
            self._mark_failed(run["run_id"], type(exc).__name__)
            raise
        finally:
            self.adapters.release_request(request.request_id)

    async def cancel(self, provider_id: str, request_id: str) -> dict[str, Any]:
        run = self._find_run(request_id)
        if run["provider"] != provider_id:
            raise BridgeError("request provider does not match persisted run")
        if run["state"] in ("succeeded", "failed", "cancelled", "unknown"):
            return run
        try:
            confirmed = await self.adapters.cancel(provider_id, request_id)
        except BaseException as exc:
            self._mark_unknown(run["run_id"], "cancellation_request_outcome_unknown")
            raise
        current = self.store.get_run(run["run_id"])
        if current["state"] in ("succeeded", "failed", "cancelled", "unknown"):
            return current
        if confirmed:
            try:
                return self.store.transition(run["run_id"], "cancelled")
            except Exception:
                current = self.store.get_run(run["run_id"])
                if current["state"] in ("succeeded", "failed", "cancelled", "unknown"):
                    return current
                raise
        # A negative/ambiguous cancellation acknowledgement is not proof that
        # the provider operation stopped. Mark it unknown; never replay it.
        try:
            return self.store.transition(
                run["run_id"], "unknown", error_code="cancellation_unconfirmed"
            )
        except Exception:
            current = self.store.get_run(run["run_id"])
            if current["state"] in ("succeeded", "failed", "cancelled", "unknown"):
                return current
            raise

    def _find_run(self, request_id: str) -> dict[str, Any]:
        try:
            return self.store.get_run_by_request_id(request_id)
        except StoreError as exc:
            raise BridgeError(f"request not found: {request_id}") from exc

    def _mark_unknown(self, run_id: str, code: str) -> None:
        try:
            current = self.store.get_run(run_id)
            if current["state"] not in ("succeeded", "failed", "cancelled", "unknown"):
                self.store.transition(run_id, "unknown", error_code=code)
        except Exception:
            # Preserve the original provider/cancellation exception.
            pass

    def _mark_failed(self, run_id: str, code: str) -> None:
        try:
            current = self.store.get_run(run_id)
            if current["state"] not in ("succeeded", "failed", "cancelled", "unknown"):
                self.store.transition(run_id, "failed", error_code=code)
        except Exception:
            pass
