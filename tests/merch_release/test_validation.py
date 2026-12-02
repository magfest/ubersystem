from datetime import timedelta
from types import SimpleNamespace

import pytest
from wtforms.validators import ValidationError

from uber.config import c
from uber.validations.attendee import upgrade_sold_out


def _form(amount_extra=35, is_new=False, is_unpaid=False, is_admin=False):
    model = SimpleNamespace(amount_extra=amount_extra, is_new=is_new, is_unpaid=is_unpaid,
                            orig_value_of=lambda name: amount_extra)
    return SimpleNamespace(is_admin=is_admin, model=model)


def _field(data):
    return SimpleNamespace(data=data)


@pytest.fixture
def bonus_pending(monkeypatch, merch_tiers, frozen_now):
    monkeypatch.setattr(c, 'BONUS_START', frozen_now + timedelta(hours=1))


def test_pending_tier_rejected_with_opening_time(bonus_pending):
    with pytest.raises(ValidationError) as error:
        upgrade_sold_out(_form(), _field(120))
    assert str(error.value) == f'The Bonus Pack opens at {c.merch_opens_phrase(c.BONUS_START)}.'


def test_tier_accepted_after_opening(monkeypatch, merch_tiers, frozen_now):
    monkeypatch.setattr(c, 'BONUS_START', frozen_now - timedelta(seconds=1))
    upgrade_sold_out(_form(), _field(120))


def test_sold_out_tier_rejected(monkeypatch, merch_tiers, frozen_now):
    monkeypatch.setattr(type(c), 'SOLD_OUT_MERCH_TIERS', property(lambda self: [120]))
    with pytest.raises(ValidationError, match='sold out'):
        upgrade_sold_out(_form(), _field(120))


def test_postponed_tier_rejects_as_sold_out(monkeypatch, bonus_pending):
    monkeypatch.setattr(type(c), 'SOLD_OUT_MERCH_TIERS', property(lambda self: [120]))
    with pytest.raises(ValidationError, match='sold out'):
        upgrade_sold_out(_form(), _field(120))


def test_paid_downgrade_rejected(merch_tiers, frozen_now):
    with pytest.raises(ValidationError, match='downgrades are not available'):
        upgrade_sold_out(_form(amount_extra=120), _field(99))


def test_paid_downgrade_to_nothing_rejected(merch_tiers, frozen_now):
    with pytest.raises(ValidationError, match='downgrades are not available'):
        upgrade_sold_out(_form(amount_extra=35), _field(0))


def test_upgrade_from_bonus_to_higher_tier_allowed(merch_tiers, frozen_now):
    upgrade_sold_out(_form(amount_extra=120), _field(200))


def test_unpaid_attendee_may_move_down(merch_tiers, frozen_now):
    upgrade_sold_out(_form(amount_extra=120, is_unpaid=True), _field(35))


def test_new_attendee_may_choose_any_open_tier(merch_tiers, frozen_now):
    upgrade_sold_out(_form(amount_extra=0, is_new=True), _field(35))


def test_admin_bypasses_every_check(monkeypatch, bonus_pending):
    upgrade_sold_out(_form(amount_extra=200, is_admin=True), _field(120))
    upgrade_sold_out(_form(amount_extra=200, is_admin=True), _field(0))


def test_paid_downgrade_rejected_through_validate_model(session, merch_tiers, frozen_now):
    # validate_model copies submitted values onto the attendee before validators run, so the check must
    # compare against the stored value, not the attribute.
    from uber.forms import load_forms
    from uber.utils import validate_model
    from tests.hotel.factories import make_attendee

    attendee = make_attendee(session, amount_extra=99)
    assert not attendee.active_receipt
    forms = load_forms({'amount_extra': '0'}, attendee, ['BadgeExtras'])
    errors = validate_model(session, forms, attendee) or {}
    assert any('downgrades are not available' in message for messages in errors.values() for message in messages)


def test_validator_survives_opening_between_reads(monkeypatch, merch_tiers, frozen_now):
    import uber.utils

    opens = frozen_now + timedelta(hours=1)
    monkeypatch.setattr(c, 'BONUS_START', opens)
    times = iter([frozen_now] + [opens + timedelta(seconds=1)] * 20)
    monkeypatch.setattr(uber.utils, 'localized_now', lambda: next(times))
    # The first clock read decides; a second read for the message would find the tier open and raise KeyError.
    with pytest.raises(ValidationError) as error:
        upgrade_sold_out(_form(), _field(120))
    assert str(error.value) == f'The Bonus Pack opens at {c.merch_opens_phrase(opens)}.'


@pytest.mark.parametrize('offset, refused', [(timedelta(seconds=1), True), (timedelta(0), False)])
def test_opening_second(monkeypatch, merch_tiers, frozen_now, offset, refused):
    monkeypatch.setattr(c, 'BONUS_START', frozen_now + offset)
    if refused:
        with pytest.raises(ValidationError, match='opens at'):
            upgrade_sold_out(_form(), _field(120))
    else:
        upgrade_sold_out(_form(), _field(120))


@pytest.mark.parametrize('drop', ['label', 'card'])
def test_timed_level_missing_label_or_card_is_not_sold(monkeypatch, unlimited_merch_tiers, frozen_now, drop):
    monkeypatch.setattr(c, 'BONUS_START', frozen_now + timedelta(hours=1))
    if drop == 'label':
        monkeypatch.delitem(c.DONATION_TIERS, 120)
    else:
        monkeypatch.delitem(c.DONATION_TIER_ITEMS, 120)
    with pytest.raises(ValidationError, match='sold out'):
        upgrade_sold_out(_form(), _field(120))

    monkeypatch.setattr(c, 'BONUS_START', frozen_now - timedelta(seconds=1))
    from uber.config import threadlocal
    threadlocal.clear()
    with pytest.raises(ValidationError, match='sold out'):
        upgrade_sold_out(_form(), _field(120))
