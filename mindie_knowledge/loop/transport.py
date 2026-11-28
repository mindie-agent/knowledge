"""[Role] Authenticated loopback service with one process/root per domain.

[Invariants] Requests require a per-process bearer token and native operation
identity. Loopback RPC never uses an enterprise proxy. Domain routing cannot
grant capture or contribution consent.
[Timeouts & Locks] Body size, workers and stalled reads are bounded. Engine
operation scopes and the Store own cancellation and transaction locks.
[Side-Effect Policy] Distribution uses admitted outbox batches; retrieval uses
the model-free Git feed. No raw upstream or unauthenticated write route exists.
"""

from __future__ import annotations

import hmac
import json
import secrets
import socketserver
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from mindie_knowledge.markdown import _atomic_write_text
from mindie_knowledge.materials.references import MaterialReadError, ReadReferenceError
from mindie_knowledge.materials.provenance import QueryContinuationError

from .dfx import attach_reference, failure
from .store import canonical, session_key

MAX_BODY = 2 * 1024 * 1024


class RequestRejected(ValueError):
    """A structured request rejection, distinct from wire/runtime failure."""

    def __init__(self, message, *, error_code="read_rejected", read_ref=None):
        super().__init__(message)
        self.error_code = error_code
        self.read_ref = read_ref


class FeedUnavailableError(RuntimeError):
    """A known source failure, not a successful no-match or a product defect."""


def rpc(connection, method, arguments=None, *, timeout=None):
    url = connection["url"]
    if not url.startswith("http://127.0.0.1:"):
        raise ValueError("the knowledge service is loopback-only")
    request = urllib.request.Request(
        url.rstrip("/") + "/rpc",
        data=canonical(dict(method=method, arguments=arguments or {})).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + connection["token"],
        },
    )

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    with urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect).open(
        request, timeout=timeout
    ) as response:
        raw = response.read(MAX_BODY + 1)
    try:
        if len(raw) > MAX_BODY:
            raise ValueError("knowledge response exceeds limit")
        result = json.loads(raw)
        ok = result.get("ok")
    except (ValueError, TypeError, AttributeError) as exc:
        failure("knowledge.rpc", stage="response", category="protocol", exception=exc)
        raise
    if not ok:
        error = result.get("error", "knowledge request failed")
        if result.get("error_kind") == "invalid_request":
            raise RequestRejected(error, error_code=result.get("error_code", "read_rejected"),
                                  read_ref=result.get("read_ref"))
        if result.get("error_code") == "material_corrupt":
            exception = MaterialReadError(error, read_ref=result.get("read_ref"))
        elif result.get("error_code") == "feed_unavailable":
            exception = FeedUnavailableError(error)
        else:
            exception = RuntimeError(error)
        attach_reference(exception, result.get("diagnostic"))
        raise exception
    try:
        return result["result"]
    except (KeyError, TypeError) as exc:
        failure("knowledge.rpc", stage="response", category="protocol", exception=exc)
        raise


class _BoundedHTTPServer(ThreadingHTTPServer):
    """Threading server with an explicit admission bound."""

    daemon_threads = True

    def __init__(self, address, handler, *, max_workers, slot_wait=2.0):
        self.slots = threading.BoundedSemaphore(max_workers)
        self.slot_wait = slot_wait
        super().__init__(address, handler)

    def server_bind(self):
        # Loopback bind must not reverse-DNS; HTTPServer.server_bind calls
        # socket.getfqdn and stalls on some CI hosts.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port

    def process_request(self, request, client_address):
        try:
            if not self.slots.acquire(timeout=self.slot_wait):
                request.close()
                return
        except TimeoutError:
            raise
        except OSError:
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class Service:
    def __init__(self, engine, *, connection_path=None, admission=None, feeds=(),
                 max_workers=8, request_timeout=30.0, slot_wait=2.0, config_path=None,
                 config_fingerprint=None):
        self.engine, self.store = engine, engine.store
        self.admission = admission
        self.feeds = list(feeds)
        self.token = secrets.token_urlsafe(32)
        self.connection_path = Path(connection_path) if connection_path else None
        self.config_path = Path(config_path) if config_path else None
        self._next_config_check = 0.0
        self._config_missing_since = None
        self._config_retired = False
        service = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def setup(self):
                super().setup()
                self.connection.settimeout(request_timeout)

            def do_POST(self):
                if self.path != "/rpc" or self.headers.get("Origin"):
                    self.send_error(403)
                    return
                auth = self.headers.get("Authorization", "")
                if not hmac.compare_digest(auth, "Bearer " + service.token):
                    self.send_error(401)
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= MAX_BODY:
                        self.send_error(413)
                        return
                    payload = json.loads(self.rfile.read(length))
                    if (
                        not isinstance(payload, dict)
                        or set(payload) != {"method", "arguments"}
                        or not isinstance(payload["method"], str)
                        or not isinstance(payload["arguments"], dict)
                    ):
                        raise ValueError("invalid RPC payload")
                    result = dict(
                        ok=True,
                        result=service.call(payload["method"], payload["arguments"]),
                    )
                except QueryContinuationError as exc:
                    result = dict(ok=False, error_kind="invalid_request", error=str(exc), error_code=exc.code)
                except ReadReferenceError as exc:
                    result = dict(ok=False, error_kind="invalid_request", error=str(exc), error_code=exc.code)
                    if exc.read_ref is not None:
                        result["read_ref"] = exc.read_ref
                except FeedUnavailableError as exc:
                    result = dict(ok=False, error_kind="operation_failed",
                                  error=str(exc), error_code="feed_unavailable")
                except MaterialReadError as exc:
                    failure("knowledge.rpc", stage="query" if payload["method"] == "query" else "read",
                            category="material_corrupt", exception=exc)
                    result = dict(ok=False, error_kind="operation_failed", error=str(exc), error_code=exc.code)
                    if exc.read_ref is not None:
                        result["read_ref"] = exc.read_ref
                    diagnostic = getattr(exc, "mindie_diagnostic", None)
                    if diagnostic is not None:
                        result["diagnostic"] = diagnostic
                except (ValueError, TypeError) as exc:
                    result = dict(ok=False, error_kind="invalid_request", error=str(exc)[:500])
                except (TimeoutError, OSError):
                    self.close_connection = True
                    return
                except Exception as exc:
                    failure(
                        "knowledge.rpc",
                        stage="dispatch",
                        category="internal_exception",
                        exception=exc,
                    )
                    result = dict(
                        ok=False,
                        error_kind="operation_failed",
                        error="knowledge operation failed; inspect service diagnostics",
                    )
                    diagnostic = getattr(exc, "mindie_diagnostic", None)
                    if diagnostic is not None:
                        result["diagnostic"] = diagnostic
                data = canonical(result).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.http = _BoundedHTTPServer(
            ("127.0.0.1", 0),
            Handler,
            max_workers=max_workers,
            slot_wait=slot_wait,
        )
        self.http.service_actions = self._check_config_lifetime
        self.connection = dict(
            url=f"http://127.0.0.1:{self.http.server_port}",
            token=self.token,
            domain=self.store.domain,
        )
        if config_fingerprint is not None:
            self.connection['config_fingerprint'] = config_fingerprint
        if config_path is not None:
            self.connection['config_path'] = str(Path(config_path).resolve())

    # -------------------------------------------------------------- routing

    def _identify(self, args, *, capture=False, read_only=False):
        """Pop and validate the internal identity fields.

        ``_activation`` proves the call with the adapter-issued token (Hook /
        CLI path). ``_session_verified`` means the MCP layer already bound the
        call to verified host metadata. Public reads need no capture lease;
        feedback uses a lease only to decide publication eligibility. Capture
        always requires the token and the current lease schema.
        """
        args = dict(args)
        session = args.pop("_session_id", None)
        if not isinstance(session, str) or not session:
            raise ValueError("call identity is missing")
        token = args.pop("_activation", None)
        if token is not None:
            if self.admission is None:
                raise ValueError("no adapter admission is configured")
            if capture:
                lease = self.admission.capture_lease(session, token)
            else:
                lease = self.admission.check(session, token)
        elif not capture and args.pop("_session_verified", False):
            lease = None if (read_only or self.admission is None) else self.admission.active_lease(session)
        else:
            if self.admission is None:
                raise ValueError("no adapter admission is configured")
            raise ValueError("call identity cannot be verified")
        return args, session, lease

    def call(self, method, args):
        if method == "stop_if_idle":
            return self._stop_if_idle()
        if method == "status":
            return self.engine.status()
        if method == "sharing_status":
            return dict(
                self.engine._settings().public_status(),
                outbox=self.store.status()["outbox"],
            )
        if method == "stop":
            threading.Thread(target=self.close, daemon=True).start()
            return dict(status="stopping")
        work = method in {
            "query", "explain", "explore", "feedback", "capture", "sync", "distill",
        }
        operation = self.engine.operations.begin("capability", method) if work else None
        if work and operation is None:
            raise ValueError("service is not admitting new work")
        try:
            return self._dispatch(method, args, cancel=operation.cancel if operation else None)
        finally:
            if operation is not None:
                self.engine.operations.end(operation)

    def _stop_if_idle(self):
        result = self.engine.stop_if_idle()
        if result.get("idle"):
            threading.Thread(target=self.close, daemon=True).start()
            return dict(result, status="stopping")
        return result

    def _dispatch(self, method, args, *, cancel=None):
        args = dict(args)
        domain = args.pop("domain", self.store.domain)
        if domain != self.store.domain:
            raise ValueError("domain differs from the selected knowledge service")
        lease = None
        session = None
        if method in {"feedback", "capture", "distill"}:
            args, session, lease = self._identify(args, capture=method in {"capture", "distill"})
        elif method in {'query', 'explain', 'explore'}:
            # Host identity is verified without creating or consulting a
            # capture lease for ordinary public knowledge reads.
            args, session, lease = self._identify(args, read_only=True)
        if method == "query":
            sources = [feed.read_availability() for feed in self.feeds]
            unavailable = [source for source in sources if source["status"] == "unavailable"]
            if unavailable:
                names = ", ".join(source["repository"] for source in unavailable)
                raise FeedUnavailableError(
                    "knowledge query unavailable: configured feed has no verified installed "
                    f"snapshot receipt ({names}); inspect its sync result; no automatic retry was performed"
                )
            default_budget = 24000 if args.get("mode") == "explore" else 8000
            result = self.store.query(
                args.get("query"), limit=args.get("limit", 5),
                conditions=args.get("conditions"),
                continuation=args.get("continuation"),
                domain_path=args.get("domain_path"),
                token_budget=args.get("token_budget", default_budget),
                include_unknown=args.get("include_unknown", False),
                include_archived=args.get("include_archived", False),
                navigation_only=args.get("navigation_only", False),
                intent=args.get("intent", "apply"),
                run_id=args.get("run_id"),
                mode=args.get("mode", "reuse"),
                ledger_entries=args.get("ledger_entries"),
                bottleneck_summary=args.get("bottleneck_summary"),
                native_subcontext=args.get("native_subcontext", False),
                goal=args.get("goal", ""),
            )
            stale = [source for source in sources if source["status"] == "stale"]
            if stale:
                result = dict(result, source_status=dict(status="stale", feeds=stale),
                              note=(result.get("note", "") + " Results use a retained snapshot; "
                                    "a configured feed refresh failed or is incomplete. "
                                    "No match does not establish absence from the current source.").strip())
            return result
        if method == "distill":
            from .activation import activation_epoch
            allowed = {"inputs", "task_state", "related_refs", "proposal", "topic", "target_signature"}
            if not set(args) <= allowed or not {"inputs", "task_state"} <= set(args):
                raise ValueError("distill accepts explicit inputs and task_state plus optional related_refs/proposal")
            settings = self.engine._settings()
            scope = self.admission.scope_root(session) if self.admission else None
            if not settings.allows_capture() or not scope or not settings.in_scope(scope):
                raise ValueError("selected evidence is outside current contribution authorization")
            authorization = dict(session=session, generation=settings.generation, scope=scope,
                                 activation_epoch=activation_epoch(lease["token"]),
                                 origin_tier=settings.effective_tier(),
                                 consent_revision=(settings.consent or {}).get("choice_revision"))
            proposal = args.get("proposal")
            if isinstance(proposal, dict) and proposal.get("session_digest") in (None, ""):
                proposal = {**proposal, "session_digest": session_key(session)}
            return self.engine.distill_selected(args["inputs"], session_digest=session_key(session),
                                               task_state=args["task_state"], authorization=authorization,
                                               cancel=cancel, related_refs=args.get("related_refs"),
                                               proposal=proposal, topic=args.get("topic"),
                                               target_signature=args.get("target_signature"))
        if method == "explain":
            allowed = {"ref", "refs", "conditions", "known_refs", "token_budget", "run_id",
                       "mode", "ledger_entries", "bottleneck_summary",
                       "native_subcontext", "goal", "intent"}
            if not set(args) <= allowed or (args.get("ref") is None and args.get("refs") is None):
                raise ValueError("explain accepts only ref or refs plus optional conditions/known_refs/token_budget/intent")
            explain_args = dict(args)
            if "token_budget" not in explain_args:
                explain_args["token_budget"] = 24000 if explain_args.get("mode") == "explore" else 16000
            return self.store.explain(**explain_args)
        if method == "explore":
            from ..graded.explore import (assess_stagnation, build_exploration_context,
                                          evaluate_exploration_candidate)
            action = args.pop("action", None)
            if action is None:
                if "candidate" in args or {"compile_ok", "speedup"} <= set(args):
                    action = "evaluate"
                elif "units" in args or "retrieved_units" in args:
                    action = "context"
                else:
                    action = "stagnation"
            if action == "stagnation":
                entries = args.pop("ledger_entries", args.pop("attempts", []))
                limit = args.pop("consecutive_limit", args.pop("max_stalled_attempts", 3))
                if args:
                    raise ValueError(f"stagnation rejects {sorted(args)}")
                return assess_stagnation(entries, consecutive_limit=limit)
            if action == "context":
                units = args.pop("units", args.pop("retrieved_units", []))
                result = build_exploration_context(units, **args)
                result["stagnation"] = assess_stagnation(args.get("failed_attempts") or [])
                return result
            if action == "evaluate":
                candidate = args.pop("candidate", None)
                allowed = {"target_speedup", "require_reusable_scope",
                           "preserve_subtarget_evidence", "max_workspace_delta_bytes"}
                options = {key: args.pop(key) for key in list(args) if key in allowed}
                if candidate is None:
                    return evaluate_exploration_candidate(**args, **options)
                if args:
                    raise ValueError(f"evaluate rejects {sorted(args)}")
                return evaluate_exploration_candidate(candidate, **options)
            raise ValueError("explore action must be stagnation, context or evaluate")
        if method == "feedback":
            settings = self.engine._settings()
            if settings.publication_block_kind() == 'fault':
                self.engine._fault('knowledge.feedback', 'authorization', 'authority_unavailable')
                raise RuntimeError(settings.publication_block_reason())
            root_session = (lease or {}).get("root_session") or session
            scope = self.admission.scope_root(session) if self.admission else None
            # A vote is publishable only under publication authority. Local-only
            # feedback stays local (publishable=0) and is never backfilled.
            publishable = bool(
                settings.allows_publication() and scope and settings.in_scope(scope)
            )
            vote = self.store.record_vote(
                root_hash=session_key(root_session), ref=args["ref"],
                rating=args.get("rating"), reason=args.get("reason", ""),
                publishable=publishable,
                generation=settings.generation if publishable else None,
                event_type=args.get("event_type"), run_id=args.get("run_id", ""),
                outcome=args.get("outcome"), step_id=args.get("step_id", ""),
                evidence_source=args.get("evidence_source", "agent_declared"),
            )
            if vote.get("publishable"):
                self.engine.last_activity = time.monotonic()
            return vote
        if method == "capture":
            return self.engine.capture(**args)
        if method == "sync":
            return [feed.sync(force=True, cancel=cancel) for feed in self.feeds]
        raise ValueError("unsupported operation")

    # -------------------------------------------------------------- serving

    def _check_config_lifetime(self):
        """Retire an idle detached service after its configuration disappears
        or is replaced in place with a different fingerprint.

        Reuse the HTTP loop, with no extra worker or per-request filesystem
        reads. Two observations thirty seconds apart tolerate atomic config
        replacement. A stat error is not evidence of deletion. Busy work is
        never interrupted, and persisted receipts remain available.
        """
        if self.config_path is None or self._config_retired:
            return
        now = time.monotonic()
        if now < self._next_config_check:
            return
        self._next_config_check = now + 30.0
        expected_fp = self.connection.get("config_fingerprint")
        try:
            self.config_path.stat()
            if isinstance(expected_fp, str):
                from .lifecycle import config_fingerprint
                if config_fingerprint(self.config_path) != expected_fp:
                    self._config_retired = self._stop_if_idle().get("idle", False)
                    return
        except FileNotFoundError:
            if self._config_missing_since is None:
                self._config_missing_since = now
            elif now - self._config_missing_since >= 30.0:
                self._config_retired = self._stop_if_idle().get("idle", False)
        except TimeoutError:
            raise
        except (OSError, ValueError):
            self._config_missing_since = None
        else:
            self._config_missing_since = None

    def serve(self):
        try:
            self.engine.start()
            if self.connection_path:
                _atomic_write_text(self.connection_path, canonical(self.connection) + "\n")
                self.connection_path.chmod(0o600)
            try:
                self.http.serve_forever(poll_interval=0.2)
            finally:
                # Cancel in-flight model work first; interrupted attempts are
                # recorded and never replayed.
                self.engine.shutdown()
                self.http.server_close()
        except Exception as exc:
            # Marker on exc stops the CLI startup path from recording twice.
            failure(
                "knowledge.service",
                stage="serve",
                category="internal_exception",
                exception=exc,
                reportable=not isinstance(exc, (ValueError, TypeError, OSError)),
            )
            raise

    def close(self):
        self.engine.operations.shutdown()
        self.http.shutdown()
