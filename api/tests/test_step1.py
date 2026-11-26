"""The page reads and writes Postgres through the Sheets-shaped API; only invited people get in."""
import time
from pathlib import Path

import psycopg
import pytest

from app.auth import Denied, check_claims, clean_email, safe_next
from app.routers.sheets import cell, parse_range
from app.settings import S
from conftest import TEST_URL

# the page holds internal Taraz data, so it is only on the computer that deploys bomtree-app, not in the public repo
PAGE = Path(__file__).parent.parent / "app" / "static" / "bomtree.html"


def as_user(client, email):
    client.cookies.clear()
    return client.post("/api/v1/auth/dev-login", json={"email": email})


def get(client, rng, sid=None):
    return client.post("/api/v1/sheets/get_values", json={"spreadsheetId": sid or S.INDEX_SHEET_ID, "range": rng})


def test_only_invited_active_people_sign_in(client):
    assert as_user(client, "stranger@partner.org").status_code == 403
    assert as_user(client, "gone@partner.org").status_code == 403
    assert as_user(client, "migration@bomtree.local").status_code == 403     # system users never sign in
    assert as_user(client, "GUEST@partner.org").status_code == 200           # any domain, any case
    assert client.get("/api/v1/me").json()["roles"] == [{"role": "viewer", "family": None}]


def test_signed_out_gets_nothing(client):
    client.cookies.clear()
    assert get(client, "'Items'!A:L").status_code == 401
    assert client.get("/", follow_redirects=False).headers["location"] == ("/signin" if PAGE.exists() else "/admin")
    assert "<h1>" + ("BOMTree" if PAGE.exists() else "Hippo") + "</h1>" in client.get("/signin").text
    assert client.get("/tos-launcher.js").status_code == 404        # internal links and names: signed-in people only


def test_tabs_come_back_as_the_sheet_had_them(client):
    as_user(client, "admin@taraz.tech")
    assert client.get("/tos-launcher.js").status_code == (200 if (PAGE.parent / "tos-launcher.js").exists() else 404)
    items = get(client, "'Items'!A:L").json()["values"]
    assert items[0][:4] == ["Item", "Prefix", "Family", "Level"]
    assert items[1][:4] == ["USM-3IV", "FG", "USM", "FG"] and items[1][8] == "P016569"
    assert get(client, "'Items'!A:A").json()["values"] == [["Item"], ["USM-3IV"], ["PCBA-USM"], ["PackA-USM"]]
    assert get(client, "'Families'!A1:G1").json()["values"] == [["Family", "Status", "Old tools", "Notes", "Sheet ID", "Folder", "Owner"]]
    lines = get(client, "'Lines'!A:F", "sheet-usm").json()["values"]
    assert ["PCBA-USM", "R1K", "P000001", "2.5", "R1 R2"] in lines        # qty without trailing zeros
    assert ["USM-3IV", "PCBA-USM", "", "1"] in lines                       # sub-assembly line, no code, trailing cells cut
    boms = get(client, "'BOMs'!A:G", "sheet-usm").json()["values"]
    assert ["PackA-USM", "PackA-USM", "Standard", "Yes", "", "Needs info"] in boms
    assert get(client, "'Where used'!A:C").json()["values"][1:] == [["PCBA-USM", "", "USM"], ["R1K", "P000001", "USM"]]
    assert get(client, "'BOMs'!A:A", "no-such-sheet").status_code == 404


def test_viewers_see_released_boms_only(client):
    as_user(client, "guest@partner.org")
    keys = [r[0] for r in get(client, "'BOMs'!A:A", "sheet-usm").json()["values"]]
    assert keys == ["BOM", "USM-3IV", "PCBA-USM"]                          # the draft (Needs info) is hidden


@pytest.mark.skipif(not PAGE.exists(), reason="bomtree.html is not in the public repo")
def test_the_page_is_served_with_the_stand_in_first(client):
    as_user(client, "guest@partner.org")
    html = client.get("/").text
    assert html.index('src="/bt-shim.js"') < html.index("<title>BOMTree</title>")


def test_ranges_and_cells():
    assert parse_range("'Items'!A:L") == ("Items", 1, 12, 1, None)
    assert parse_range("'BOMs'!F12") == ("BOMs", 6, 6, 12, 12)
    assert parse_range("Lines!A2:F30") == ("Lines", 1, 6, 2, 30)
    assert parse_range("'Design nets'!A1:E1") == ("Design nets", 1, 5, 1, 1)
    from decimal import Decimal
    assert [cell(Decimal("2.0000")), cell(Decimal("0.5000")), cell(Decimal("1500")), cell(None)] == ["2", "0.5", "1500", ""]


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


# Editing: the page's Sheets-shaped saves land in Postgres ---------------------------------------------------------

def put(client, rng, values, sid=None, base=None, mode="update"):
    body = {"spreadsheetId": sid or S.INDEX_SHEET_ID, "range": rng, "values": values}
    if base is not None:
        body["base"] = base
    return client.post(f"/api/v1/sheets/{mode}_values", json=body)


def db(sql, *args):
    with psycopg.connect(TEST_URL) as c:
        return c.execute(sql, args).fetchall()


def versions(bom_key):
    return db("""SELECT v.version_no, v.state FROM bomtree.bom_versions v JOIN bomtree.boms b ON b.id = v.bom_id
                 WHERE b.legacy_key = %s ORDER BY 1""", bom_key)


def test_saving_a_bom_like_the_page_makes_a_new_released_version(client):
    as_user(client, "admin@taraz.tech")
    rows = get(client, "'Lines'!A:F", "sheet-usm").json()["values"][1:]
    rest = [r for r in rows if r[0] != "PCBA-USM"]
    mine = [["PCBA-USM", "R1K", "'P000001", 3, "R1 R2 R3", ""], ["PCBA-USM", "C100N", "", 2, "C1 C2", "new cap"]]
    out = rest + mine
    r = put(client, f"'Lines'!A2:F{len(out) + 1}", out, "sheet-usm")
    assert r.status_code == 200, r.text
    lines = get(client, "'Lines'!A:F", "sheet-usm").json()["values"]
    assert ["PCBA-USM", "R1K", "P000001", "3", "R1 R2 R3"] in lines and ["PCBA-USM", "C100N", "", "2", "C1 C2", "new cap"] in lines
    assert versions("PCBA-USM") == [(1, "Superseded"), (2, "Released")]     # history kept
    assert versions("USM-3IV") == [(1, "Released")]                          # untouched BOMs stay as they were


def test_status_cell_and_needs_info_draft_released_when_active(client):
    as_user(client, "admin@taraz.tech")
    keys = [r[0] for r in get(client, "'BOMs'!A:A", "sheet-usm").json()["values"]]
    r = put(client, f"'BOMs'!F{keys.index('PackA-USM') + 1}", [["Active"]], "sheet-usm")
    assert r.status_code == 200, r.text
    assert versions("PackA-USM") == [(1, "Released")]
    r = put(client, f"'BOMs'!F{keys.index('USM-3IV') + 1}", [["To review"]], "sheet-usm")
    assert db("SELECT status FROM bomtree.boms WHERE legacy_key = 'USM-3IV'") == [("Under review",)]


def test_new_item_bom_and_lines_appended_like_the_page(client):
    as_user(client, "admin@taraz.tech")
    assert put(client, "'Items'!A1", [["PCBA_SMD-USM", "PCBA_SMD", "USM", "SFG", "Proposed", "", "SMD board", "new", "", "", ""]],
               mode="append").status_code == 200
    assert put(client, "'BOMs'!A1", [["PCBA_SMD-USM", "PCBA_SMD-USM", "Standard", "Yes", "", "Active", ""]], "sheet-usm",
               mode="append").status_code == 200
    assert put(client, "'Lines'!A1", [["PCBA_SMD-USM", "R1K", "P000001", 10, "", ""]], "sheet-usm", mode="append").status_code == 200
    assert versions("PCBA_SMD-USM") == [(1, "Released")]
    as_user(client, "guest@partner.org")                                     # released: viewers see it too
    assert "PCBA_SMD-USM" in [r[0] for r in get(client, "'BOMs'!A:A", "sheet-usm").json()["values"]]


def test_removing_an_item_hides_it_but_keeps_it(client):
    as_user(client, "admin@taraz.tech")
    rows = get(client, "'Items'!A:L").json()["values"][1:]
    keep = [r for r in rows if r[0] != "PackA-USM"] + [[""] * 12]
    assert put(client, f"'Items'!A2:L{len(keep) + 1}", keep).status_code == 200
    assert "PackA-USM" not in [r[0] for r in get(client, "'Items'!A:A").json()["values"]]
    assert db("SELECT deleted_at IS NOT NULL FROM bomtree.items WHERE code = 'PackA-USM'") == [(True,)]


def test_bt_no_comes_from_the_sheet_and_never_changes(client):
    as_user(client, "admin@taraz.tech")
    nos = lambda: {r[0]: (r + [""] * 13)[12] for r in get(client, "'Items'!A:M").json()["values"][1:]}
    assert get(client, "'Items'!M1").json()["values"] == [["BT no."]]
    assert list(nos().values()) == ["", "", ""]                  # none made up: the sheet hands them out until the switch
    assert put(client, "'Items'!M2:M4", [["BT-0001"], ["BT-0002"], ["BT-0003"]]).status_code == 200    # filled in
    item = lambda code, bt="": [code, code.split("-")[0], "USM", "SFG"] + [""] * 8 + ([bt] if bt else [])
    assert put(client, "'Items'!A1", [item("PCBA_X-USM", "BT-0042"), item("PCBA_Y-USM", "BT-0043")],
               mode="append").status_code == 200
    # the page's old removal rewrote A:K only: the rows below moved up and M stayed put. Each item keeps its own number.
    rows = get(client, "'Items'!A:L").json()["values"][1:]
    keep = [(r + [""] * 12)[:12] for r in rows if r[0] != "PCBA_X-USM"] + [[""] * 12]
    assert put(client, f"'Items'!A2:L{len(keep) + 1}", keep).status_code == 200
    want = {"USM-3IV": "BT-0001", "PCBA-USM": "BT-0002", "PCBA_SMD-USM": "BT-0003"}
    assert nos() == {**want, "PCBA_Y-USM": "BT-0043"}
    rows = get(client, "'Items'!A:M").json()["values"][1:]       # the new removal moves M with its row
    keep = [(r + [""] * 13)[:13] for r in rows if r[0] != "PCBA_Y-USM"] + [[""] * 13]
    assert put(client, f"'Items'!A2:M{len(keep) + 1}", keep).status_code == 200
    assert nos() == want
    r = put(client, "'Items'!M2", [["BT-0999"]])
    assert r.status_code == 422 and "never changes" in r.text
    r = put(client, "'Items'!A1", [item("PCBA_Z-USM", "BT-0042")], mode="append")
    assert r.status_code == 422 and "PCBA_X-USM" in r.text       # removed items keep theirs; a number never moves
    assert put(client, "'Items'!A1", [item("PCBA_Z-USM", "42")], mode="append").status_code == 422
    assert put(client, "'Items'!A1", [item("PCBA_Z-USM")], mode="append").status_code == 200
    assert db("SELECT bt_no FROM bomtree.items WHERE code IN ('PCBA_Z-USM', 'PCBA_X-USM') ORDER BY code") == [
        ("BT-0042",), (None,)]                                    # PCBA_Z-USM has none until its number is written in
    with psycopg.connect(TEST_URL) as c:
        with pytest.raises(psycopg.errors.RaiseException):
            c.execute("UPDATE bomtree.items SET bt_no = 'BT-0999' WHERE code = 'USM-3IV'")
        c.rollback()


def test_a_change_queued_on_the_copy_is_not_held_for_its_number(client):
    """The page's copy of Items: made before file 8 (rows end at L), or with no number yet for an item that has one."""
    as_user(client, "admin@taraz.tech")
    for width, note in ((12, "changed on the copy"), (13, "changed again")):
        base = [(r + [""] * 12)[:12] + [""] * (width - 12) for r in get(client, "'Items'!A:M").json()["values"][1:]]
        queued = [r[:9] + [note] + r[10:] if r[0] == "PCBA-USM" else r for r in base]
        r = put(client, f"'Items'!A2:{'LM'[width - 12]}{len(queued) + 1}", queued, base=base)
        assert r.status_code == 200 and r.json()["conflicts"] == [], r.text
        assert db("SELECT notes, bt_no FROM bomtree.items WHERE code = 'PCBA-USM'") == [(note, "BT-0002")]


def test_log_rows_are_added_and_whole_tabs_replaced(client):
    as_user(client, "admin@taraz.tech")
    assert put(client, "'Log'!A1", [["'2026-11-12 10:00", "Admin", "BOM saved", "PCBA-USM", "2 lines"]], mode="append").status_code == 200
    assert get(client, "'Log'!A:E").json()["values"][-1][1:] == ["Admin", "BOM saved", "PCBA-USM", "2 lines"]
    pnp = [["Board", "Ref des", "Name", "Package", "X (mm)", "Y (mm)", "Side", "Rotation", "Value", "Source", "Loaded"],
           ["PCB-USM.1", "R1", "1k", "0603", "1.5", "2", "Top", "90", "RC0603", "test", "2026-11-12"]]
    assert put(client, "'PNP'!A1:K2", pnp, "sheet-usm").status_code == 200
    assert get(client, "'PNP'!A:K", "sheet-usm").json()["values"] == pnp


def test_viewers_cannot_change_anything(client):
    as_user(client, "guest@partner.org")
    assert put(client, "'BOMs'!F2", [["Archived"]], "sheet-usm").status_code == 403
    assert put(client, "'Log'!A1", [["x", "y", "z", "", ""]], mode="append").status_code == 403


def test_a_queued_change_never_overwrites_a_newer_one(client):
    as_user(client, "admin@taraz.tech")
    base = get(client, "'Lines'!A:F", "sheet-usm").json()["values"][1:]
    # meanwhile someone changes PCBA-USM live
    live = [r if r[0] != "PCBA-USM" or r[1] != "C100N" else ["PCBA-USM", "C100N", "", "5", "C1 C2", "new cap"] for r in base]
    assert put(client, f"'Lines'!A2:F{len(live) + 1}", live, "sheet-usm").status_code == 200
    # the queued change (made on the old copy) touches PCBA-USM and USM-3IV
    queued = [r if r[0] != "PCBA-USM" else r[:3] + ["9"] + r[4:] for r in base]
    queued = [r if r[0] != "USM-3IV" else r[:3] + ["2"] + r[4:] for r in queued]
    r = put(client, f"'Lines'!A2:F{len(queued) + 1}", queued, "sheet-usm", base=base)
    assert r.json()["conflicts"] == [{"tab": "Lines", "key": "PCBA-USM"}]
    lines = get(client, "'Lines'!A:F", "sheet-usm").json()["values"]
    assert ["PCBA-USM", "C100N", "", "5", "C1 C2", "new cap"] in lines      # the newer change stays
    assert ["USM-3IV", "PCBA-USM", "", "2"] in lines                         # the untouched-elsewhere change went in


def test_a_queued_change_that_is_already_there_is_not_held(client):
    as_user(client, "admin@taraz.tech")
    base = get(client, "'Lines'!A:F", "sheet-usm").json()["values"][1:]
    same = [r if r[0] != "USM-3IV" else r[:3] + ["7"] + r[4:] for r in base]
    assert put(client, f"'Lines'!A2:F{len(same) + 1}", same, "sheet-usm").status_code == 200   # made live first
    n = len(versions("USM-3IV"))
    r = put(client, f"'Lines'!A2:F{len(same) + 1}", same, "sheet-usm", base=base)             # the same change, queued
    assert r.json()["conflicts"] == [] and len(versions("USM-3IV")) == n                       # nothing held, nothing re-saved


def test_lines_show_todays_names_after_a_rename(client):
    """A rename is made on the item or part; every BOM shows the new name, released (frozen) versions too."""
    as_user(client, "admin@taraz.tech")
    def rename(item, new_item, part, new_part):
        with psycopg.connect(TEST_URL, autocommit=True) as c:
            c.execute("UPDATE bomtree.items SET code = %s WHERE code = %s", (new_item, item))
            c.execute("UPDATE bomtree.parts SET mpn = %s WHERE mpn = %s", (new_part, part))
    rename("PCBA-USM", "PCBA-USM-2", "R1K", "R1K-0603")
    try:
        lines = get(client, "'Lines'!A:F", "sheet-usm").json()["values"]
        assert ["USM-3IV", "PCBA-USM-2", ""] == lines[[r[0] for r in lines].index("USM-3IV")][:3]
        assert ["PCBA-USM", "R1K-0603", "P000001"] in [r[:3] for r in lines]
        assert not [r for r in lines if r[1] in ("PCBA-USM", "R1K")]
        assert db("SELECT count(*) FROM bomtree.bom_lines WHERE component_label = 'R1K'")[0][0] > 0   # lines untouched
    finally:
        rename("PCBA-USM-2", "PCBA-USM", "R1K-0603", "R1K")


def test_draft_boms_stay_unreleased_until_set_active(client):
    as_user(client, "admin@taraz.tech")
    assert put(client, "'Items'!A1", [["PCBA_THT-USM", "PCBA_THT", "USM", "SFG", "Proposed", "", "THT board", "", "", "", ""]],
               mode="append").status_code == 200
    r = put(client, "'BOMs'!A1", [["PCBA_THT-USM", "PCBA_THT-USM", "Standard", "Yes", "", "Draft", "not worked out yet"]],
            "sheet-usm", mode="append")
    assert r.status_code == 200, r.text
    assert put(client, "'Lines'!A1", [["PCBA_THT-USM", "R1K", "P000001", 4, "", ""]], "sheet-usm", mode="append").status_code == 200
    assert db("SELECT status FROM bomtree.boms WHERE legacy_key = 'PCBA_THT-USM'") == [("Draft",)]
    assert versions("PCBA_THT-USM") == [(1, "Draft")]                     # lines saved, nothing released
    boms = get(client, "'BOMs'!A:G", "sheet-usm").json()["values"]
    assert ["PCBA_THT-USM", "PCBA_THT-USM", "Standard", "Yes", "", "Draft", "not worked out yet"] in boms
    # changes made on the BOMTree site are the BOMTree app's
    assert db("SELECT DISTINCT agent FROM bomtree.audit_log WHERE entity_type = 'boms' AND entity_label = 'PCBA_THT-USM'") == [
        ("BOMTree app",)]
    as_user(client, "guest@partner.org")
    assert "PCBA_THT-USM" not in [r[0] for r in get(client, "'BOMs'!A:A", "sheet-usm").json()["values"]]
    as_user(client, "admin@taraz.tech")
    keys = [r[0] for r in boms]
    assert put(client, f"'BOMs'!F{keys.index('PCBA_THT-USM') + 1}", [["Active"]], "sheet-usm").status_code == 200
    assert versions("PCBA_THT-USM") == [(1, "Released")]
    assert put(client, f"'BOMs'!F{keys.index('PCBA_THT-USM') + 1}", [["Sketch"]], "sheet-usm").json()["detail"]["message"] == (
        "BOM PCBA_THT-USM: Status must be Active, Draft, To review or Archived (is 'Sketch')")
