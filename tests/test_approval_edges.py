import pytest
from common.approval import ApprovalWorkflow
from common.audit import AuditLog


def test_a_threshold_table_without_a_top_band_uses_its_last_role():
    wf = ApprovalWorkflow(AuditLog(), thresholds=[(1_000, "buyer"), (10_000, "procurement_manager")])
    assert wf.required_role(500) == "buyer"
    assert wf.required_role(5_000) == "procurement_manager"
    assert wf.required_role(50_000) == "procurement_manager"      # above every band: the last role applies


def test_a_request_needs_a_maker_and_an_action():
    wf = ApprovalWorkflow(AuditLog())
    with pytest.raises(ValueError):
        wf.submit("", "create_po", 100)
    with pytest.raises(ValueError):
        wf.submit("alice", "", 100)
    assert wf.counts() == {"pending": 0, "approved": 0, "rejected": 0}     # nothing was stored