from app.clients.hostingindustries import DomainSnapshot
from app.services.wordpress_remediation_service import (
    build_hi_domain_index,
    classify_hi_availability,
    classify_label_preflight,
    group_orders_by_website,
)


def test_label_76_triggers_jg_rest_login_check_not_skip():
    assert classify_label_preflight({12, 76}, jg_label_id=76, expired_label_id=79) == "jg_rest_login_check"


def test_label_79_uses_delete_route():
    assert classify_label_preflight({79}, jg_label_id=76, expired_label_id=79) == "deleted_label79"


def test_label_79_takes_precedence_over_jg():
    """Expired cleanup wins when both labels are present."""
    assert classify_label_preflight({76, 79}, jg_label_id=76, expired_label_id=79) == "deleted_label79"


def test_other_labels_continue_to_wordpress_remediation():
    assert classify_label_preflight({12, 34}, jg_label_id=76, expired_label_id=79) is None


def test_group_orders_by_website_collapses_duplicate_domains():
    grouped = group_orders_by_website([
        {
            "order_id": 1,
            "domainId": 10,
            "wp_domain": "https://www.example.nl/",
            "status": "failed_domain",
            "label_ids": {1},
        },
        {
            "order_id": 2,
            "domainId": 10,
            "wp_domain": "http://example.nl",
            "status": "failed_domain_category",
            "label_ids": {2},
        },
    ])

    assert len(grouped) == 1
    assert grouped[0]["order_ids"] == [1, 2]
    assert grouped[0]["order_count"] == 2
    assert grouped[0]["label_ids"] == {1, 2}
    assert grouped[0]["status"] == "failed_domain, failed_domain_category"


def _snap(domain: str, status: str) -> DomainSnapshot:
    return DomainSnapshot(
        domain_name=domain.split(".")[0],
        extension="." + ".".join(domain.split(".")[1:]),
        full_domain=domain,
        status=status,
        account_key="test",
        account_name="test",
    )


def test_hi_index_marks_opgezegd_unusable():
    index = build_hi_domain_index(
        [_snap("gone.nl", "Opgezegd"), _snap("ok.nl", "Active")],
        ["Quarantaine", "Expiry"],
    )
    assert index["gone.nl"]["is_unusable"] is True
    assert index["ok.nl"]["is_unusable"] is False


def test_classify_hi_cancelled_opgezegd():
    index = build_hi_domain_index([_snap("gone.nl", "Opgezegd")], ["Quarantaine"])
    action, reason = classify_hi_availability(
        "https://www.gone.nl/",
        set(),
        index,
        jg_label_id=76,
        hi_fetch_ok=True,
    )
    assert action == "cancelled_hostingindustries"
    assert "opgezegd" in reason.lower()


def test_classify_hi_orphan_not_in_portal():
    index = build_hi_domain_index([_snap("other.nl", "Active")], ["Quarantaine"])
    action, reason = classify_hi_availability(
        "missing.nl",
        set(),
        index,
        jg_label_id=76,
        hi_fetch_ok=True,
    )
    assert action == "not_in_hostingindustries"
    assert "niet meer aanwezig" in reason


def test_classify_hi_orphan_skips_jg_label():
    index = build_hi_domain_index([_snap("other.nl", "Active")], ["Quarantaine"])
    action, reason = classify_hi_availability(
        "jg-site.nl",
        {76},
        index,
        jg_label_id=76,
        hi_fetch_ok=True,
    )
    assert action is None
    assert reason == ""


def test_classify_hi_active_continues():
    index = build_hi_domain_index([_snap("ok.nl", "Active")], ["Quarantaine"])
    action, reason = classify_hi_availability(
        "ok.nl",
        set(),
        index,
        jg_label_id=76,
        hi_fetch_ok=True,
    )
    assert action is None
    assert reason == ""


def test_classify_hi_skipped_when_fetch_failed():
    action, reason = classify_hi_availability(
        "gone.nl",
        set(),
        None,
        jg_label_id=76,
        hi_fetch_ok=False,
    )
    assert action is None
    assert reason == ""
