"""Status surface for session adoption (private branch only).

A read-only status for the signed-in user: whether adoption governs the
Zerodha session, its state, and when the adopted session is expected to
expire. Ids, states and times only — never a token, never the source URL's
credentials.
"""

from flask import Blueprint, jsonify, session

blueprint = Blueprint("session_adoption_bp", __name__)


@blueprint.route("/session-adoption/status", methods=["GET"])
def status():
    if not session.get("user"):
        return jsonify({"status": "error", "message": "Please sign in first."}), 401
    from services.session_adoption_service import adoption_status

    return jsonify({"status": "success", "data": adoption_status()})
