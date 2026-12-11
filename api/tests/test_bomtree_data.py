"""BOMTree's own rules, kept in the database (files 5 and 8). Called as the Hippo connector's run_sql calls them:
schema-qualified, with no search_path of its own."""
import psycopg
import pytest

from conftest import TEST_URL


def test_bt_no_is_set_once_and_never_changes(client):
    with psycopg.connect(TEST_URL) as c, c.transaction(force_rollback=True):
        c.execute("UPDATE bomtree.items SET bt_no = 'BT-0001' WHERE code = 'USM-3IV'")      # an empty one is filled in
        for sql, refused in (("UPDATE bomtree.items SET bt_no = 'BT-0999' WHERE code = 'USM-3IV'", psycopg.errors.RaiseException),
                             ("UPDATE bomtree.items SET bt_no = 'BT-0001' WHERE code = 'PCBA-USM'", psycopg.errors.UniqueViolation),
                             ("UPDATE bomtree.items SET bt_no = '42' WHERE code = 'PCBA-USM'", psycopg.errors.CheckViolation)):
            with pytest.raises(refused), c.transaction():
                c.execute(sql)


def test_release_direct_supersedes_the_released_version_and_keeps_it(client):
    with psycopg.connect(TEST_URL) as c, c.transaction(force_rollback=True):
        uid = lambda email: c.execute("SELECT id FROM hippo.users WHERE email = %s", (email,)).fetchone()[0]
        admin, guest = uid("admin@taraz.tech"), uid("guest@partner.org")
        bom = c.execute("SELECT id FROM bomtree.boms WHERE legacy_key = 'USM-3IV'").fetchone()[0]
        draft = c.execute("SELECT bomtree.start_draft(%s, %s)", (admin, bom)).fetchone()[0]

        def refused(user, version):
            with pytest.raises(psycopg.Error) as e, c.transaction():
                c.execute("SELECT bomtree.release_direct(%s, %s)", (user, version))
            return e.value.sqlstate

        assert refused(guest, draft) == "BT403"                                # a viewer may not release
        c.execute("SELECT bomtree.release_direct(%s, %s)", (admin, draft))
        assert c.execute("SELECT version_no, state FROM bomtree.bom_versions WHERE bom_id = %s ORDER BY 1",
                         (bom,)).fetchall() == [(1, "Superseded"), (2, "Released")]
        assert c.execute("SELECT current_version_id FROM bomtree.boms WHERE id = %s", (bom,)).fetchone() == (draft,)
        assert refused(admin, draft) == "BT409"                                # only a draft is released
