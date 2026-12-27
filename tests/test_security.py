from types import SimpleNamespace
from unittest.mock import patch

import pytest
from conftest import PASSWORD
from flask import request, session
from flask_security import current_user, login_user

from enferno.extensions import db
from enferno.public.views import oauth_logged_in
from enferno.user.models import Activity, OAuth, Role, User

GOOGLE = SimpleNamespace(name="google")
TOKEN = {"access_token": "token"}


def _oauth_callback(app, **claims):
    data = {"id": "google-1", "email": "user@example.com", "email_verified": True}
    with (
        app.test_request_context("/login/google/authorized"),
        patch(
            "enferno.public.views.get_oauth_user_data",
            return_value=data | claims,
        ),
    ):
        response = oauth_logged_in(GOOGLE, TOKEN)
        return response, current_user.is_authenticated, dict(session)


def test_oauth_never_links_an_existing_email(app, make_user):
    make_user("user@example.com")
    response, authenticated, _ = _oauth_callback(app)
    assert response.location == "/login"
    assert not authenticated

    rejected, authenticated, _ = _oauth_callback(
        app, email="new@example.com", email_verified=False
    )
    assert rejected is False
    assert not authenticated
    with app.app_context():
        assert db.session.execute(db.select(OAuth)).first() is None
        assert db.session.execute(db.select(db.func.count(User.id))).scalar() == 1


def test_oauth_login_requires_enrolled_2fa(app, make_user):
    make_user("user@example.com")
    with app.app_context():
        user = db.session.execute(db.select(User)).scalar_one()
        user.tf_primary_method = "authenticator"
        user.tf_totp_secret = "secret"
        db.session.add(
            OAuth(
                provider="google", provider_user_id="google-1", token=TOKEN, user=user
            )
        )
        db.session.commit()

    response, authenticated, state = _oauth_callback(app)
    assert response.location.startswith("/tf-validate")
    assert not authenticated
    assert "_user_id" not in state and state["tf_user_id"]


def test_2fa_setup_shows_a_qr_code(make_user, login):
    client = login(make_user("user@example.com"))
    page = client.post("/tf-setup", data={"setup": "authenticator"})
    assert page.status_code == 200
    assert 'src="data:image/svg+xml;base64,' in page.get_data(as_text=True)


def test_oauth_refuses_a_deactivated_account(app, make_user):
    make_user("user@example.com")
    with app.app_context():
        user = db.session.execute(db.select(User)).scalar_one()
        user.active = False
        db.session.add(
            OAuth(
                provider="google", provider_user_id="google-1", token=TOKEN, user=user
            )
        )
        db.session.commit()

    response, authenticated, state = _oauth_callback(app)
    assert response.location == "/login"
    assert not authenticated
    assert "_user_id" not in state and "tf_user_id" not in state
    with app.app_context():
        assert db.session.execute(db.select(User.login_count)).scalar() is None
        assert db.session.execute(db.select(Activity)).first() is None


def test_login_rotates_session_id(app, make_user):
    make_user("user@example.com")
    attacker = app.test_client()
    attacker.get("/login")
    planted = attacker.get_cookie("session").value

    victim = app.test_client()
    victim.set_cookie("session", planted)
    victim.post("/login", data={"email": "user@example.com", "password": PASSWORD})

    assert victim.get_cookie("session").value != planted
    assert attacker.get("/dashboard/").status_code == 302


def test_empty_roles_revokes_admin(app, admin_client, login):
    with app.app_context():
        role_id = db.session.execute(db.select(Role.id)).scalar_one()
    item = {"email": "other@example.com", "password": PASSWORD, "active": True}
    item["roles"] = [{"id": role_id}]
    assert admin_client.post("/api/user/", json={"item": item}).status_code == 200
    other = login("other@example.com")
    assert other.get("/api/users").status_code == 200
    with app.app_context():
        stmt = db.select(User.id).filter_by(email="other@example.com")
        other_id = db.session.execute(stmt).scalar_one()
    response = admin_client.post(f"/api/user/{other_id}", json={"item": {"roles": []}})
    assert response.status_code == 200
    assert other.get("/api/users").status_code == 403


def test_admin_cannot_remove_themselves(app, admin_client):
    with app.app_context():
        admin_id = db.session.execute(db.select(User.id)).scalar_one()
    url = f"/api/user/{admin_id}"
    assert admin_client.post(url, json={"item": {"roles": []}}).status_code == 400
    assert admin_client.post(url, json={"item": {"active": False}}).status_code == 400
    assert admin_client.delete(url).status_code == 400
    assert admin_client.get("/api/users").status_code == 200


def test_forwarded_ip_headers_are_ignored_without_a_trusted_proxy(app):
    spoof = {"X-Forwarded-For": "203.0.113.9", "CF-Connecting-IP": "203.0.113.9"}
    with app.test_client() as client:
        client.get("/", headers=spoof)
        assert request.remote_addr == "127.0.0.1"


def test_single_session_signs_out_previous_session(app, make_user, login):
    make_user("user@example.com")
    app.config["DISABLE_MULTIPLE_SESSIONS"] = True
    try:
        first = login("user@example.com")
        second = login("user@example.com")
    finally:
        app.config["DISABLE_MULTIPLE_SESSIONS"] = False
    assert first.get("/dashboard/").status_code == 302
    assert second.get("/dashboard/").status_code == 200


def _connect_callback(app, email, provider_user_id="google-1"):
    with app.app_context():
        user = db.session.execute(db.select(User).filter_by(email=email)).scalar_one()
    data = {"id": provider_user_id, "email": None, "email_verified": False}
    with (
        app.test_request_context("/login/google/authorized"),
        patch("enferno.public.views.get_oauth_user_data", return_value=data),
    ):
        login_user(user)
        session["oauth_connect"] = "google"
        return oauth_logged_in(GOOGLE, TOKEN)


def test_connect_links_the_provider_to_the_signed_in_user(app, make_user):
    make_user("user@example.com")

    response = _connect_callback(app, "user@example.com")

    assert response.location == "/sessions/"
    with app.app_context():
        oauth = db.session.execute(db.select(OAuth)).scalar_one()
        assert (oauth.provider_user_id, oauth.user.email) == (
            "google-1",
            "user@example.com",
        )


def test_connect_refuses_a_provider_account_linked_to_someone_else(app, make_user):
    make_user("owner@example.com")
    make_user("user@example.com")
    with app.app_context():
        owner = db.session.execute(db.select(User).filter_by(id=1)).scalar_one()
        db.session.add(
            OAuth(provider="google", provider_user_id="google-1", token={}, user=owner)
        )
        db.session.commit()

    _connect_callback(app, "user@example.com")

    with app.app_context():
        assert db.session.execute(db.select(OAuth.user_id)).scalars().all() == [1]


@pytest.mark.parametrize("password_set", [False, True])
def test_disconnect_keeps_a_way_to_sign_in(app, make_user, login, password_set):
    client = login(make_user("user@example.com"))
    with app.app_context():
        user = db.session.execute(db.select(User)).scalar_one()
        user.password_set = password_set
        db.session.add(
            OAuth(provider="google", provider_user_id="google-1", token={}, user=user)
        )
        db.session.commit()

    response = client.delete("/api/oauth-accounts/google")

    assert response.status_code == (200 if password_set else 400)
    with app.app_context():
        linked = db.session.execute(db.select(db.func.count(OAuth.id))).scalar()
        assert linked == (0 if password_set else 1)
