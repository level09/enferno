from flask import Blueprint, current_app, session, url_for
from flask.templating import render_template
from flask_security import auth_required, current_user

from enferno.extensions import db
from enferno.user.models import Activity, OAuth, Role, Session, User

portal = Blueprint("portal", __name__, static_folder="../static")

OAUTH_PROVIDERS = {"google": "Google", "github": "GitHub"}


@portal.before_request
@auth_required("session")
def before_request():
    pass


@portal.route("/dashboard/")
def dashboard():
    stats = {}
    if current_user.has_role("admin"):
        stats = {
            "users": User.query.count(),
            "roles": Role.query.count(),
            "activities": Activity.query.count(),
        }
    return render_template("dashboard.html", stats=stats)


@portal.route("/sessions/")
def sessions():
    return render_template("sessions.html")


@portal.get("/api/sessions")
def api_sessions():
    """The current user's signed-in sessions, newest first."""
    query = (
        db.select(Session)
        .filter_by(user_id=current_user.id, is_active=True)
        .order_by(Session.last_active.desc())
    )
    current = getattr(session, "sid", None)
    return {
        "items": [
            {**row.to_dict(), "current": row.session_token == current}
            for row in db.session.execute(query).scalars()
        ]
    }


@portal.post("/api/sessions/sign-out-others")
def sign_out_other_sessions():
    current_user.logout_other_sessions(getattr(session, "sid", None), commit=False)
    # Activity.register commits the revocation and its audit entry together
    Activity.register(
        current_user.id, "Signed Out Other Sessions", {"email": current_user.email}
    )
    return {"message": "Signed out of every other session"}


def _enabled_provider(provider):
    if provider not in OAUTH_PROVIDERS or provider not in current_app.blueprints:
        return None
    return provider


@portal.get("/api/oauth-accounts")
def api_oauth_accounts():
    """Sign-in providers the app offers and whether each is linked to this user."""
    connected = {oauth.provider for oauth in current_user.oauth_accounts}
    return {
        "items": [
            {"name": name, "title": title, "connected": name in connected}
            for name, title in OAUTH_PROVIDERS.items()
            if _enabled_provider(name)
        ]
    }


@portal.post("/api/oauth-accounts/<provider>/connect")
def connect_oauth_account(provider):
    """Start the provider's OAuth flow to link it to the signed-in user."""
    if not _enabled_provider(provider):
        return {"message": "Unknown provider"}, 404
    session["oauth_connect"] = provider
    return {"url": url_for(f"{provider}.login")}


@portal.delete("/api/oauth-accounts/<provider>")
def disconnect_oauth_account(provider):
    """Unlink a provider, unless it is the user's only way to sign in."""
    if provider not in OAUTH_PROVIDERS:
        return {"message": "Unknown provider"}, 404
    accounts = current_user.oauth_accounts
    if (
        not current_user.password_set
        and not accounts.filter(OAuth.provider != provider).count()
    ):
        return {
            "message": f"Set a password before disconnecting {OAUTH_PROVIDERS[provider]}"
        }, 400
    if not accounts.filter_by(provider=provider).delete():
        return {"message": f"{OAUTH_PROVIDERS[provider]} is not connected"}, 404
    # Activity.register commits the unlink and its audit entry together
    Activity.register(current_user.id, "OAuth Disconnected", {"provider": provider})
    return {"message": f"{OAUTH_PROVIDERS[provider]} disconnected"}
