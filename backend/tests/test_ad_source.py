"""Free generations only for sign-ups that came from Meta (Facebook / Instagram) ads."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import ad_source
from app.main import app

from .test_affiliates import (  # noqa: F401 - fixtures and helpers
    PASSWORD,
    _clean,
    _database,
    address,
    admin,
    session,
    user_of,
)


def visitor(cookie: str | None = None, fbc: str | None = None) -> TestClient:
    client = TestClient(app)
    if cookie is not None:
        client.cookies.set(ad_source.COOKIE, cookie)
    if fbc is not None:
        client.cookies.set("_fbc", fbc)
    return client


def register(client: TestClient, email: str) -> None:
    response = client.post("/api/v1/auth/register", json={"email": email, "password": PASSWORD})
    assert response.status_code == 201, response.text


def test_parse_reads_meta_utm_and_fbclid():
    assert ad_source.parse("utm_source=facebook&utm_campaign=winter") == ("meta", "source=facebook campaign=winter")
    assert ad_source.parse("utm_source=IG&utm_medium=paid")[0] == "meta"
    assert ad_source.parse("fbclid=1") == ("meta", "fbclid")
    assert ad_source.parse("utm_source=google&utm_medium=cpc") == ("", "source=google medium=cpc")
    assert ad_source.parse("") == ("", "") and ad_source.parse(None) == ("", "")


def test_meta_ad_signup_gets_free_generations_and_others_get_none():
    meta_email = address("from-meta")
    meta = visitor("utm_source=facebook&utm_medium=paid&utm_campaign=launch")
    assert meta.get("/api/v1/auth/ad-offer").json() == {"source": "meta", "count": 3}
    register(meta, meta_email)
    me = meta.get("/api/v1/auth/me").json()
    assert me["free_generations"] == 3 and me["signup_source"] == "meta"
    with session() as db:
        user = user_of(db, meta_email)
        assert user.free_generations_granted == 3 and "campaign=launch" in user.signup_utm

    click_email = address("from-fbc")
    register(visitor(fbc="fb.1.1700000000.abc"), click_email)
    with session() as db:
        assert user_of(db, click_email).free_generations == 3

    plain_email = address("plain")
    plain = visitor()
    assert plain.get("/api/v1/auth/ad-offer").json() == {"source": "", "count": 0}
    register(plain, plain_email)
    assert plain.get("/api/v1/auth/me").json()["free_generations"] == 0

    google_email = address("from-google")
    register(visitor("utm_source=google&utm_medium=cpc"), google_email)
    with session() as db:
        user = user_of(db, google_email)
        assert user.free_generations == 0 and user.signup_source == "" and user.signup_utm == "source=google medium=cpc"


def test_switching_meta_offer_off_gives_nothing(admin):
    admin.put("/api/v1/admin/free-trial", json={"enabled": False, "count": 3})
    try:
        email = address("meta-off")
        client = visitor("fbclid=1")
        assert client.get("/api/v1/auth/ad-offer").json()["count"] == 0
        register(client, email)
        with session() as db:
            assert user_of(db, email).free_generations == 0
            assert user_of(db, email).signup_source == "meta"  # still tracked
    finally:
        admin.put("/api/v1/admin/free-trial", json={"enabled": True, "count": 3})


def test_admin_sees_and_filters_meta_signups(admin):
    meta_email = address("filter-meta")
    register(visitor("utm_source=instagram"), meta_email)
    plain_email = address("filter-plain")
    register(visitor(), plain_email)

    metas = admin.get("/api/v1/admin/users", params={"source": "meta", "limit": 200}).json()["users"]
    emails = {u["email"]: u for u in metas}
    assert meta_email in emails and plain_email not in emails
    assert emails[meta_email]["signup_source"] == "meta" and emails[meta_email]["signup_utm"] == "source=instagram"
    others = {u["email"] for u in admin.get("/api/v1/admin/users", params={"source": "other", "limit": 200}).json()["users"]}
    assert plain_email in others and meta_email not in others

    events = admin.get("/api/v1/admin/activity", params={"source": "meta", "limit": 500}).json()
    mine = [e for e in events if e["email"] == meta_email]
    assert mine and all(e["source"] == "meta" for e in events)
    assert any(e["kind"] == "signup" and "from Meta ads" in e["detail"] for e in mine)
    everyone = admin.get("/api/v1/admin/activity", params={"limit": 500}).json()
    assert any(e["email"] == plain_email and e["source"] == "" for e in everyone)


def test_google_signup_from_meta_ad_gets_free_generations():
    from starlette.requests import Request

    from app.oauth import find_or_create_user

    email = address("meta-google")
    request = Request(
        {"type": "http", "headers": [(b"cookie", b"pf_src=utm_source%3Dfb")], "client": ("127.0.0.1", 1)}
    )
    with session() as db:
        user, opened = find_or_create_user(
            db, request, provider="google", subject=f"s-{email}", email=email, email_verified=True, name="M"
        )
        assert opened and user.free_generations == 3 and user.signup_source == "meta"
