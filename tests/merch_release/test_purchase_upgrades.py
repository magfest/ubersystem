import inspect
from datetime import timedelta
from types import SimpleNamespace

from uber.config import c
from uber.site_sections import preregistration

from tests.hotel.factories import make_attendee


def test_rejected_upgrade_does_not_commit(monkeypatch, session, merch_tiers, frozen_now):
    monkeypatch.setattr(c, 'BONUS_START', frozen_now + timedelta(hours=1))
    attendee = make_attendee(session, amount_extra=35)
    receipt = SimpleNamespace(id='receipt', open_purchase_items=[], current_amount_owed=0)
    monkeypatch.setattr(session, 'model_receipt', lambda receipt_id: receipt)
    monkeypatch.setattr(preregistration.ReceiptManager, 'auto_update_receipt',
                        lambda *args, **kwargs: [SimpleNamespace(amount=8500)])
    commits = []
    monkeypatch.setattr(session, 'commit', lambda: commits.append(True))

    # Skip the ajax, account, and session decorators; the handler body is what decides whether to commit.
    # Merch requires a shirt size; supply one so only the release check can reject the upgrade.
    shirt = next(value for value, label in c.PREREG_SHIRT_OPTS if value != c.NO_SHIRT)
    handler = inspect.unwrap(preregistration.Root.purchase_upgrades)
    result = handler(preregistration.Root(), session, attendee.id, receipt_id='receipt', amount_extra='120',
                     shirt=str(shirt))

    assert 'opens at' in result['error']
    assert commits == []
