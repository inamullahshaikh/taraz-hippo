"""Sign-in: only invited, active people get in, and Google's rules for company addresses."""
import time

import pytest

from app.auth import Denied, check_claims, clean_email, safe_next


def as_user(client, email):
    client.cookies.clear()
    return client.post("/api/v1/auth/dev-login", json={"email": email})


def test_only_invited_active_people_sign_in(client):
    assert as_user(client, "stranger@partner.org").status_code == 403
    assert as_user(client, "gone@partner.org").status_code == 403
    assert as_user(client, "migration@bomtree.local").status_code == 403     # system users never sign in
    assert as_user(client, "GUEST@partner.org").status_code == 200           # any domain, any case
    assert client.get("/admin", follow_redirects=False).status_code == 200   # and the session holds


def test_signed_out_gets_nothing(client):
    client.cookies.clear()
    assert client.get("/", follow_redirects=False).headers["location"] == "/admin"
    assert client.get("/admin", follow_redirects=False).headers["location"] == "/signin?next=/admin"
    assert client.get("/api/v1/hippo/people").status_code == 401
    assert "<h1>Hippo</h1>" in client.get("/signin").text


def claims(**kw):
    base = {"aud": "test-client", "nonce": "n", "exp": time.time() + 300, "iat": time.time(),
            "iss": "https://accounts.google.com", "email_verified": True}
    return {**base, **kw}


def test_google_rules():
    assert check_claims("google", claims(email="someone@partner.org"), "n") == "someone@partner.org"
    assert check_claims("google", claims(email="a@taraz.tech", hd="taraz.tech"), "n") == "a@taraz.tech"
    for bad in (claims(email="a@taraz.tech"),                          # company address on a personal Google account
                claims(email="x@partner.org", email_verified=False),
                claims(email="x@partner.org", aud="other-app"),
                claims(email="x@partner.org", exp=time.time() - 600)):
        with pytest.raises(Denied):
            check_claims("google", bad, "n")
    with pytest.raises(Denied):
        check_claims("google", claims(email="x@partner.org"), "wrong-nonce")


def test_small_guards():
    assert clean_email(" A@B.org ") == "a@b.org"
    assert clean_email("a@b") is None and clean_email("a@@b.org") is None
    assert safe_next("//evil.com") == "/" and safe_next("https://evil.com") == "/" and safe_next("/x") == "/x"
