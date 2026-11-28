"""Local integration gateway. No sensor-processing or safety rules live here."""

import hmac
import json
import logging
import math
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
import uuid

from dotenv import load_dotenv
from flask import Flask, Response, g, jsonify, request
import requests

import safety_adapter

NAME = re.compile(r"rack[1-9][0-9]*-[a-z][a-z0-9_]*\Z")
READ_PATHS = {
    "health", "capabilities", "sensors", "sensors/readings", "actuators",
    "simulation/events", "simulation/state", "evaluation/score",
}
HISTORY = re.compile(r"sensors/rack[1-9][0-9]*-(?:top|bottom)-[a-z_]+/history\Z")


def valid_action(action):
    if not isinstance(action, dict) or set(action) != {"name", "value"}:
        return False
    name, value = action["name"], action["value"]
    return (isinstance(name, str) and NAME.fullmatch(name) is not None
            and type(value) in (int, float) and value in (0, 1))


def create_app(*, controller_url, token, reviewer=None, request_func=None):
    base = controller_url.rstrip("/")
    parsed = urlsplit(base)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in ("", "/")):
        raise ValueError("CONTROLLER_URL must be a plain HTTP(S) server address.")
    if not token or not token.strip():
        raise ValueError("Set CONTROLLER_AUTH_TOKEN before starting the proxy.")
    timeout = float(os.getenv("CONTROLLER_TIMEOUT_SECONDS", "5"))
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("CONTROLLER_TIMEOUT_SECONDS must be a positive number.")
    review = reviewer or safety_adapter.review_command
    send = request_func or requests.request
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024

    def event(kind, **fields):
        app.logger.info(json.dumps({"event": kind, "request_id": g.request_id,
                                    **fields}, ensure_ascii=False))

    def safe_reason(reason):
        return reason.replace(token, "[redacted]")[:500]

    @app.before_request
    def authenticate():
        g.request_id = uuid.uuid4().hex
        if request.method == "GET" and request.path in {"/health", "/proxy/health"}:
            return None
        expected = f"Bearer {token}"
        if not hmac.compare_digest(request.headers.get("Authorization", "").encode(),
                                   expected.encode()):
            return jsonify(error="Unauthorized"), 401
        return None

    @app.after_request
    def identify_response(response):
        response.headers["X-Request-ID"] = g.request_id
        return response

    def upstream(method, path, payload=None):
        # No redirects or automatic retries: a timed-out write may have arrived.
        return send(method, f"{base}/{path}",
                    headers={"Authorization": f"Bearer {token}"},
                    params=list(request.args.items(multi=True)) if method == "GET" else None,
                    json=payload, timeout=timeout, allow_redirects=False)

    def blocked(command, reason):
        reason = safe_reason(reason)
        event("blocked", name=command["name"], value=command["value"], reason=reason)
        return jsonify(status="blocked", name=command["name"],
                       requested=command["value"], reason=reason,
                       blocked_by="team_proxy", request_id=g.request_id)

    @app.get("/proxy/health")
    def proxy_health():
        # Process health only. /health separately checks the upstream Controller.
        return jsonify(status="ok", service="team_proxy", controller_url=base)

    @app.get("/<path:path>")
    def read_controller(path):
        if path not in READ_PATHS and not HISTORY.fullmatch(path):
            return jsonify(error="Read route not supported"), 404
        try:
            result = upstream("GET", path)
        except requests.RequestException as exc:
            event("controller_read_error", error_type=type(exc).__name__)
            return jsonify(error="Controller read failed"), 502
        event("controller_read", path=path, upstream_status=result.status_code)
        return Response(result.content, status=result.status_code,
                        content_type=result.headers.get("Content-Type", "application/json"))

    @app.route("/<path:path>", methods=["POST", "PUT", "PATCH", "DELETE"])
    def reject_other_writes(path):
        return jsonify(error="Write route not supported"), 404

    @app.post("/actuator/<name>/command")
    def command_actuator(name):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or set(payload) != {"value"}:
            return jsonify(error="Expected a JSON object containing only value"), 400
        command = {"name": name, "value": payload["value"]}
        if not valid_action(command):
            return jsonify(error="Invalid actuator name or value; value must be 0 or 1"), 400
        try:
            # Pass a copy: the reviewer cannot modify the original allowed command.
            result = review(dict(command), controller_url=base, token=token)
        except Exception as exc:
            event("review_error", error_type=type(exc).__name__)
            return blocked(command, "Safety review failed; no command was forwarded.")

        if not isinstance(result, dict):
            return blocked(command, "Invalid safety review response.")
        decision = result.get("decision")
        reason = result.get("reason")
        actions = result.get("actions", [])
        if (decision not in ("allow", "block", "replace")
                or not isinstance(reason, str) or not reason.strip()):
            return blocked(command, "Invalid safety review response.")
        if decision in ("allow", "block") and actions != []:
            return blocked(command, "Only a replacement decision may contain actions.")
        if decision == "block":
            return blocked(command, reason)
        if decision == "replace":
            if not isinstance(actions, list) or not actions or not all(map(valid_action, actions)):
                return blocked(command, "Invalid replacement actions; nothing was forwarded.")
            actions = [dict(action) for action in actions]
        else:
            actions = [command]

        event("review_decision", name=name, decision=decision, reason=safe_reason(reason))
        outcomes = []
        applied_count = 0
        for action in actions:
            try:
                response = upstream("POST", f"actuator/{action['name']}/command",
                                    {"value": action["value"]})
            except requests.RequestException as exc:
                event("controller_write_error", error_type=type(exc).__name__)
                outcomes.append({"action": action, "status": "unknown",
                                 "reason": "Request failed; receipt by Controller is unknown."})
                return jsonify(status="partial" if applied_count else "failed",
                               name=name, requested=command["value"], results=outcomes,
                               reason="Stopped without retrying; query actuator state.",
                               request_id=g.request_id), 502
            try:
                body = response.json()
            except ValueError:
                body = {"error": "Controller returned a non-JSON response"}
            accepted = (200 <= response.status_code < 300 and isinstance(body, dict)
                        and body.get("status") == "applied")
            outcomes.append({"action": action, "http_status": response.status_code,
                             "controller_result": body})
            event("controller_write", name=action["name"], value=action["value"],
                  accepted=accepted, upstream_status=response.status_code)
            if decision == "allow":
                return jsonify(body), response.status_code
            if not accepted:
                return jsonify(status="partial" if applied_count else "failed",
                               name=name, requested=command["value"], results=outcomes,
                               reason="Replacement sequence stopped; inspect individual results.",
                               request_id=g.request_id)
            applied_count += 1
        return jsonify(status="replaced", name=name, requested=command["value"],
                       reason=safe_reason(reason), results=outcomes, request_id=g.request_id)

    return app


if __name__ == "__main__":
    load_dotenv(Path(__file__).with_name(".env"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    controller_url = os.getenv("CONTROLLER_URL", "http://127.0.0.1:6060")
    port = int(os.getenv("PROXY_PORT", "8081"))
    host = os.getenv("PROXY_HOST", "127.0.0.1")
    upstream_url = urlsplit(controller_url)
    if upstream_url.hostname in {"127.0.0.1", "localhost", "::1", host} and upstream_url.port == port:
        raise SystemExit("CONTROLLER_URL points at this proxy; use the Controller address.")
    app = create_app(controller_url=controller_url,
                     token=os.getenv("CONTROLLER_AUTH_TOKEN", ""))
    app.run(host=host, port=port, debug=False, threaded=False)
