import io

import pytest

from refund_audit import handover, ledger
from refund_audit.db import get_db
from refund_audit.handover import (
    derive_opening,
    evaluate_handover,
    parse_balance_csv,
    parse_handover_seqs,
)
from refund_audit.reconcile import LedgerIntegrityError, PageObservation, analyze
from refund_audit.util import ValidationError


def post(conn, rows):
    batch = ledger.create_batch(conn, rows)
    return ledger.commit_batch(conn, batch.id)


def seed_two(conn):
    post(conn, [("S001", 1200), ("S002", -300)])  # batch 1
    post(conn, [("S001", 300)])                    # batch 2


# Cumulative old-ledger tables matching seed_two with opening
# S001=100, S002=0, S003=200.
TABLE_1 = "store,net_refund\nS001,1300\nS002,-300\nS003,200\n"   # as of batch 1
TABLE_2 = "store,net_refund\nS001,1600\nS002,-300\nS003,200\n"   # as of batch 2
TABLE_2_OFF = "store,net_refund\nS001,1600\nS002,-300\nS003,250\n"  # S003 disagrees


# ------------------------------------------------------------------- parsing

def test_parse_balance_csv_basic_and_aliases():
    table = parse_balance_csv("门店,累计净退款(分)\nS001,1300\nS002,-300\n".encode())
    assert table == {"S001": 1300, "S002": -300}


def test_parse_balance_csv_bom_crlf_and_blank_lines():
    data = b"\xef\xbb\xbfstore,net_refund\r\nS001,5\r\n\r\nS002,0\r\n"
    assert parse_balance_csv(data) == {"S001": 5, "S002": 0}


def test_parse_balance_csv_extra_columns_ignored():
    table = parse_balance_csv(b"store,net_refund,remark\nS001,5,ignored\n")
    assert table == {"S001": 5}


def test_parse_balance_csv_rejects_duplicate_store():
    with pytest.raises(ValidationError, match="重复"):
        parse_balance_csv(b"store,net_refund\nS001,5\nS001,6\n")


def test_parse_balance_csv_rejects_non_integer_amount():
    with pytest.raises(ValidationError, match="整数分"):
        parse_balance_csv(b"store,net_refund\nS001,12.00\n")


def test_parse_balance_csv_rejects_missing_column():
    with pytest.raises(ValidationError, match="缺少"):
        parse_balance_csv(b"store\nS001\n")


def test_parse_balance_csv_rejects_empty_and_header_only():
    with pytest.raises(ValidationError, match="空"):
        parse_balance_csv(b"")
    with pytest.raises(ValidationError, match="没有任何数据行"):
        parse_balance_csv(b"store,net_refund\n")


# ------------------------------------------------------------ seq validation

def test_parse_handover_seqs_requires_order_and_posted_range(conn):
    seed_two(conn)
    assert parse_handover_seqs(conn, "1", "2") == (1, 2)
    with pytest.raises(ValidationError, match="先后有序"):
        parse_handover_seqs(conn, "2", "2")
    with pytest.raises(ValidationError, match="先后有序"):
        parse_handover_seqs(conn, "2", "1")
    with pytest.raises(ValidationError, match="水位"):
        parse_handover_seqs(conn, "1", "3")
    with pytest.raises(ValidationError, match="不小于 1"):
        parse_handover_seqs(conn, "0", "2")
    with pytest.raises(ValidationError, match="正整数"):
        parse_handover_seqs(conn, "x", "2")


# ----------------------------------------------------------------- derivation

def test_derive_opening_subtracts_posted_deltas(conn):
    seed_two(conn)
    table = parse_balance_csv(TABLE_1.encode())
    assert derive_opening(conn, 1, table) == {"S001": 100, "S002": 0, "S003": 200}
    table2 = parse_balance_csv(TABLE_2.encode())
    assert derive_opening(conn, 2, table2) == {"S001": 100, "S002": 0, "S003": 200}


def test_derive_opening_treats_unlisted_store_as_zero(conn):
    seed_two(conn)
    # S001 has posted deltas but is absent from the table: its balance at the
    # batch is taken as zero, so the derived opening is negative.
    opening = derive_opening(conn, 1, {"S002": -300})
    assert opening == {"S001": -1200, "S002": 0}


def test_derive_opening_ignores_staged_and_failed_batches(conn):
    seed_two(conn)
    staged = ledger.create_batch(conn, [("S001", 9999)])
    ledger.fail_batch(conn, staged.id)
    ledger.create_batch(conn, [("S001", 8888)])  # still 补账中
    opening = derive_opening(conn, 2, parse_balance_csv(TABLE_2.encode()))
    assert opening["S001"] == 100


def test_derive_opening_detects_seq_gap(conn):
    seed_two(conn)
    conn.execute("UPDATE batches SET seq = 5 WHERE seq = 2")
    with pytest.raises(LedgerIntegrityError):
        derive_opening(conn, 2, {"S001": 1600})


def test_evaluate_handover_lists_mismatched_stores(conn):
    seed_two(conn)
    result = evaluate_handover(
        conn,
        1,
        2,
        parse_balance_csv(TABLE_1.encode()),
        parse_balance_csv(TABLE_2_OFF.encode()),
    )
    assert not result.consistent
    assert [(m.store, m.opening_a, m.opening_b) for m in result.mismatches] == [
        ("S003", 200, 250)
    ]


def test_evaluate_handover_consistent(conn):
    seed_two(conn)
    result = evaluate_handover(
        conn,
        1,
        2,
        parse_balance_csv(TABLE_1.encode()),
        parse_balance_csv(TABLE_2.encode()),
    )
    assert result.consistent
    assert result.opening_a == result.opening_b


# --------------------------------------------------------------- persistence

def test_create_opening_stores_only_nonzero_and_becomes_active(conn):
    seed_two(conn)
    opening = handover.create_opening(
        conn, 1, 2, {"S001": 100, "S002": 0, "S003": 200}
    )
    assert opening.id == 1
    assert opening.seq_a == 1 and opening.seq_b == 2
    assert opening.balances == (("S001", 100), ("S003", 200))
    assert handover.active_opening(conn) == opening
    # Zero-amount stores are not persisted; they read back as implicit zero.
    count = conn.execute("SELECT COUNT(*) FROM opening_balances").fetchone()[0]
    assert count == 2


def test_new_opening_supersedes_previous_active(conn):
    seed_two(conn)
    first = handover.create_opening(conn, 1, 2, {"S001": 100})
    second = handover.create_opening(conn, 1, 2, {"S001": 100, "S009": 5})
    assert handover.active_opening(conn).id == second.id
    # The old version is kept immutable for historical runs.
    assert handover.get_opening(conn, first.id).balances == (("S001", 100),)


# ------------------------------------------------------- analyze with opening

def test_analyze_uses_opening_balances(conn):
    seed_two(conn)
    opening = {"S001": 100, "S003": 200}
    pages = [PageObservation(1, (("S001", 1600), ("S002", -300), ("S003", 200)))]
    result = analyze(conn, pages, 2, opening=opening)
    assert result.full_export
    assert result.pages[0].candidates == (2,)
    # Without the opening the same page matches nothing.
    result_zero = analyze(conn, pages, 2)
    assert not result_zero.full_export


def test_analyze_batch_zero_is_the_opening_state(conn):
    seed_two(conn)
    opening = {"S001": 100}
    pages = [PageObservation(1, (("S001", 100),))]
    result = analyze(conn, pages, 2, opening=opening)
    assert result.pages[0].candidates == (0,)
    assert result.same_batch == (0,)


# ------------------------------------------------------------------ HTTP flow

def post_handover(client, seq_a="1", seq_b="2", file_a=TABLE_1, file_b=TABLE_2):
    return client.post(
        "/handover",
        data={
            "seq_a": seq_a,
            "seq_b": seq_b,
            "table_a": (io.BytesIO(file_a.encode()), "first.csv"),
            "table_b": (io.BytesIO(file_b.encode()), "second.csv"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )


def upload(client, text, filename="report.csv"):
    return client.post(
        "/audit",
        data={"report": (io.BytesIO(text.encode()), filename)},
        content_type="multipart/form-data",
        follow_redirects=True,
    )


AFTER_HANDOVER_REPORT = (
    "page,store,net_refund\n1,S001,1600\n1,S002,-300\n1,S003,200\n"
)


def test_handover_page_requires_two_posted_batches(app, client):
    body = client.get("/").get_data(as_text=True)
    assert "至少需要两个已入账批次" in body
    with app.app_context():
        post(get_db(), [("S001", 1200)])
    body = client.get("/").get_data(as_text=True)
    assert "至少需要两个已入账批次" in body


def test_handover_success_enables_opening_and_audits_use_it(app, client):
    with app.app_context():
        seed_two(get_db())
    response = post_handover(client)
    body = response.get_data(as_text=True)
    assert "期初版本 #1 已启用" in body
    assert "交割批号 1→2" in body or "交割批号 1 → 2" in body
    # Index shows the approved opening with its per-store detail.
    assert "S003" in body and "版本 #1" in body

    audit_form = client.get("/audit").get_data(as_text=True)
    assert "期初版本 #1" in audit_form

    response = upload(client, AFTER_HANDOVER_REPORT)
    body = response.get_data(as_text=True)
    assert "可以拼出完整导出" in body
    assert "交割批号 1 → 2" in body

    payload = client.get("/audit/1/export.json").get_json()
    assert payload["opening"] == {
        "version": 1,
        "seq_a": 1,
        "seq_b": 2,
        "zero_opening": False,
    }


def test_handover_mismatch_lists_stores_and_keeps_old_opening(app, client):
    with app.app_context():
        seed_two(get_db())
    response = post_handover(client, file_b=TABLE_2_OFF)
    body = response.get_data(as_text=True)
    assert "推算不一致" in body
    assert "S003" in body
    assert "200" in body and "250" in body
    assert "零期初" in body  # original opening (zero) stays in effect
    with app.app_context():
        assert handover.active_opening(get_db()) is None
    # Audits still run and are marked as zero-opening.
    upload(client, "page,store,net_refund\n1,S001,0\n")
    payload = client.get("/audit/1/export.json").get_json()
    assert payload["opening"]["zero_opening"] is True
    assert payload["opening"]["version"] is None


def test_handover_bad_file_keeps_old_opening(app, client):
    with app.app_context():
        seed_two(get_db())
    response = post_handover(client, file_b="store,net_refund\nS001,1.5\n")
    body = response.get_data(as_text=True)
    assert "整数分" in body
    with app.app_context():
        assert handover.active_opening(get_db()) is None


def test_handover_rejects_bad_seqs(app, client):
    with app.app_context():
        seed_two(get_db())
    assert "先后有序" in post_handover(client, seq_a="2", seq_b="1").get_data(as_text=True)
    assert "水位" in post_handover(client, seq_a="1", seq_b="9").get_data(as_text=True)
    with app.app_context():
        assert handover.active_opening(get_db()) is None


def test_handover_missing_file_rejected(app, client):
    with app.app_context():
        seed_two(get_db())
    response = client.post(
        "/handover",
        data={
            "seq_a": "1",
            "seq_b": "2",
            "table_a": (io.BytesIO(TABLE_1.encode()), "first.csv"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "全店累计净退款表" in response.get_data(as_text=True)


def test_handover_works_while_supplementary_batch_is_staged(app, client):
    with app.app_context():
        conn = get_db()
        seed_two(conn)
        ledger.create_batch(conn, [("S009", 77)])  # 补账中，不影响推算
    response = post_handover(client)
    assert "期初版本 #1 已启用" in response.get_data(as_text=True)


def test_failed_handover_keeps_previous_version(app, client):
    with app.app_context():
        seed_two(get_db())
    post_handover(client)  # enables version #1
    response = post_handover(client, file_b=TABLE_2_OFF)
    assert "推算不一致" in response.get_data(as_text=True)
    with app.app_context():
        opening = handover.active_opening(get_db())
        assert opening.id == 1
    body = client.get("/").get_data(as_text=True)
    assert "版本 #1" in body


def test_audit_pins_opening_version_and_old_runs_keep_theirs(app, client):
    with app.app_context():
        seed_two(get_db())
    upload(client, "page,store,net_refund\n1,S001,1200\n1,S002,-300\n")  # run 1: zero opening
    post_handover(client)                                                # version #1
    upload(client, AFTER_HANDOVER_REPORT)                                # run 2: version #1

    run1 = client.get("/audit/1").get_data(as_text=True)
    assert "零期初（未采用交割表）" in run1
    assert "历史快照" in run1  # opening changed since run 1
    run2 = client.get("/audit/2").get_data(as_text=True)
    assert "#1（交割批号 1 → 2）" in run2

    first = client.get("/audit/1/export.json").get_json()
    assert first["opening"]["zero_opening"] is True
    second = client.get("/audit/2/export.json").get_json()
    assert second["opening"]["version"] == 1


def test_second_handover_supersedes_and_old_runs_unaffected(app, client):
    with app.app_context():
        conn = get_db()
        seed_two(conn)
        post(conn, [("S003", 50)])  # batch 3
    post_handover(client)  # version #1 at batches 1→2
    upload(client, AFTER_HANDOVER_REPORT)  # run 1 uses version #1

    # New handover at batches 2→3 deriving a different opening for S003.
    table_a = "store,net_refund\nS001,1600\nS002,-300\nS003,200\n"   # as of batch 2
    table_b = "store,net_refund\nS001,1600\nS002,-300\nS003,250\n"   # as of batch 3
    response = post_handover(client, seq_a="2", seq_b="3", file_a=table_a, file_b=table_b)
    assert "期初版本 #2 已启用" in response.get_data(as_text=True)

    with app.app_context():
        assert handover.active_opening(get_db()).id == 2
    # Old run still shows version #1; JSON unchanged.
    run1 = client.get("/audit/1").get_data(as_text=True)
    assert "#1（交割批号 1 → 2）" in run1
    payload = client.get("/audit/1/export.json").get_json()
    assert payload["opening"]["version"] == 1
    # New audits use version #2: S003 opens at 200 now.
    response = upload(client, "page,store,net_refund\n1,S003,250\n")
    assert "可以拼出完整导出" in response.get_data(as_text=True)
    payload = client.get("/audit/2/export.json").get_json()
    assert payload["opening"]["version"] == 2
    assert payload["opening"]["seq_a"] == 2 and payload["opening"]["seq_b"] == 3
