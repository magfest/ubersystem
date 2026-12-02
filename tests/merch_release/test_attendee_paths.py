"""Server-side merch checks on the attendee POST paths that apply a submitted amount_extra."""

import inspect
import re
from datetime import date, timedelta
from types import SimpleNamespace
from urllib.parse import unquote_plus

import cherrypy
import pytest

from uber.config import c
from uber.errors import HTTPRedirect
from uber.models import Attendee, Group, ReceiptItem
from uber.payments import PreregCart, ReceiptManager
from uber.site_sections import preregistration

from tests.hotel.factories import make_attendee, make_attendee_account

STATES = ['pending', 'open', 'sold_out']
EDIT_HINT = "Please click 'Edit' next to Robin Alvarez's registration"


@pytest.fixture
def post(monkeypatch):
    monkeypatch.setattr(cherrypy.request, 'method', 'POST')
    monkeypatch.setattr(cherrypy, 'session', {}, raising=False)


@pytest.fixture
def account(monkeypatch, request_session):
    account = make_attendee_account(request_session)
    monkeypatch.setattr(request_session, 'current_attendee_account', lambda: account)
    return account


def _bonus(monkeypatch, frozen_now, state):
    opens = timedelta(hours=1) if state == 'pending' else timedelta(0)
    monkeypatch.setattr(c, 'BONUS_START', frozen_now + opens)
    if state == 'sold_out':
        monkeypatch.setattr(type(c), 'SOLD_OUT_MERCH_TIERS', property(lambda self: [120]))


def _shirt():
    return str(next(value for value, label in c.PREREG_SHIRT_OPTS if value != c.NO_SHIRT))


def _person(**extra):
    return dict(first_name='Robin', last_name='Alvarez', email='robin.alvarez@example.com',
                birthdate='1990-01-01', amount_extra='120', shirt=_shirt(), **extra)


def _with_receipt(session, attendee):
    receipt, items = ReceiptManager.create_new_receipt(attendee, who='non-admin', create_model=True)
    session.add(receipt)
    session.add_all(items)
    session.flush()
    session.refresh(attendee)
    return receipt


def _assert_outcome(state, outcome, accepted):
    expected = {'pending': 'opens at', 'sold_out': 'sold out'}
    if state == 'open':
        assert accepted, outcome
    else:
        assert not accepted
        assert expected[state] in outcome


def _purchase(monkeypatch, session, attendee):
    receipt = _with_receipt(session, attendee)
    session.commit()
    monkeypatch.setattr(session, 'model_receipt', lambda receipt_id: SimpleNamespace(
        id=receipt_id, open_purchase_items=[], current_amount_owed=0))
    handler = inspect.unwrap(preregistration.Root.purchase_upgrades)
    return handler(preregistration.Root(), session, attendee.id, receipt_id=receipt.id, amount_extra='120',
                   shirt=_shirt())


@pytest.mark.parametrize('state', STATES)
def test_purchase_upgrades(monkeypatch, request_session, merch_tiers, frozen_now, state):
    _bonus(monkeypatch, frozen_now, state)
    attendee = make_attendee(request_session, amount_extra=35, shirt=int(_shirt()))

    result = _purchase(monkeypatch, request_session, attendee)

    _assert_outcome(state, result.get('error', ''), result.get('success'))
    request_session.expire_all()
    assert request_session.get(Attendee, attendee.id).amount_extra == (120 if state == 'open' else 35)


@pytest.mark.parametrize('state', STATES)
def test_claim_badge(monkeypatch, request_session, merch_tiers, frozen_now, post, account, state):
    _bonus(monkeypatch, frozen_now, state)
    pc_group = request_session.create_promo_code_group(make_attendee(request_session), 'Alvarez Family', 1)
    request_session.add(pc_group)
    request_session.commit()

    handler = inspect.unwrap(preregistration.Root.claim_badge)
    try:
        result = handler(preregistration.Root(), request_session,
                         **_person(promo_code_code=pc_group.promo_codes[0].code))
    except HTTPRedirect as redirect:
        result = {'message': '', 'redirect': redirect.urls[0]}

    _assert_outcome(state, result['message'], 'redirect' in result)
    request_session.flush()
    holders = request_session.query(Attendee).filter_by(email='robin.alvarez@example.com').all()
    assert [holder.amount_extra for holder in holders] == ([120] if state == 'open' else [])


@pytest.mark.parametrize('state', STATES)
def test_register_group_member(monkeypatch, request_session, merch_tiers, frozen_now, post, account, state):
    _bonus(monkeypatch, frozen_now, state)
    group = Group(name='Alvarez Family', cost=0)
    unassigned = Attendee(first_name='', last_name='', group=group, paid=c.PAID_BY_GROUP,
                          badge_status=c.NEW_STATUS)
    request_session.add_all([group, unassigned])
    request_session.commit()

    handler = inspect.unwrap(preregistration.Root.register_group_member)
    try:
        result = handler(preregistration.Root(), request_session, group.id, id=unassigned.id, **_person())
    except HTTPRedirect as redirect:
        result = {'message': '', 'redirect': redirect.urls[0]}

    _assert_outcome(state, result['message'], 'redirect' in result)
    request_session.expire_all()
    assert request_session.get(Attendee, unassigned.id).amount_extra == (120 if state == 'open' else 0)


@pytest.mark.parametrize('state', STATES)
def test_confirm(monkeypatch, request_session, merch_tiers, frozen_now, post, state):
    _bonus(monkeypatch, frozen_now, state)
    attendee = make_attendee(request_session, amount_extra=0, birthdate=date(1990, 1, 1))
    request_session.commit()
    assert not attendee.active_receipt

    handler = inspect.unwrap(preregistration.Root.confirm)
    try:
        result = handler(preregistration.Root(), request_session, id=attendee.id, amount_extra='120', shirt=_shirt())
    except HTTPRedirect as redirect:
        result = {'message': '', 'redirect': redirect.urls[0]}

    _assert_outcome(state, result['message'], 'redirect' in result)
    request_session.expire_all()
    assert request_session.get(Attendee, attendee.id).amount_extra == (120 if state == 'open' else 0)


@pytest.mark.parametrize('amount_extra', ['200', '0'])
def test_confirm_locked_merch_change_adds_no_receipt_line(request_session, merch_tiers, frozen_now, post,
                                                          amount_extra):
    attendee = make_attendee(request_session, amount_extra=35, shirt=int(_shirt()))
    receipt = _with_receipt(request_session, attendee)
    request_session.commit()
    assert attendee.active_receipt
    before = {item.id for item in receipt.receipt_items}

    handler = inspect.unwrap(preregistration.Root.confirm)
    try:
        handler(preregistration.Root(), request_session, id=attendee.id, amount_extra=amount_extra, shirt=_shirt())
    except HTTPRedirect:
        pass

    request_session.expire_all()
    added = [item.desc for item in request_session.query(ReceiptItem).filter_by(receipt_id=receipt.id)
             if item.id not in before]
    assert request_session.get(Attendee, attendee.id).amount_extra == 35
    assert added == []


@pytest.mark.parametrize('name, value', [('amount_extra', '200'), ('extra_donation', '50')])
def test_confirm_never_applies_locked_paid_field_stored_as_zero(request_session, merch_tiers, frozen_now, post,
                                                               name, value):
    attendee = make_attendee(request_session, amount_extra=0, extra_donation=0, shirt=int(_shirt()),
                             birthdate=date(1990, 1, 1))
    receipt = _with_receipt(request_session, attendee)
    request_session.commit()
    before = {item.id for item in receipt.receipt_items}

    handler = inspect.unwrap(preregistration.Root.confirm)
    try:
        handler(preregistration.Root(), request_session, id=attendee.id, shirt=_shirt(), **{name: value})
    except HTTPRedirect:
        pass

    request_session.expire_all()
    added = [item.desc for item in request_session.query(ReceiptItem).filter_by(receipt_id=receipt.id)
             if item.id not in before]
    assert getattr(request_session.get(Attendee, attendee.id), name) == 0
    assert added == []


def test_confirm_saves_other_changes_when_page_holds_old_merch(request_session, merch_tiers, frozen_now, post):
    attendee = make_attendee(request_session, amount_extra=35, shirt=int(_shirt()), birthdate=date(1990, 1, 1))
    _with_receipt(request_session, attendee)
    request_session.commit()

    handler = inspect.unwrap(preregistration.Root.confirm)
    try:
        message = handler(preregistration.Root(), request_session, id=attendee.id, amount_extra='0',
                          shirt=_shirt(), cellphone='555-555-0100').get('message', '')
    except HTTPRedirect as redirect:
        message = unquote_plus(redirect.urls[0])

    request_session.expire_all()
    saved = request_session.get(Attendee, attendee.id)
    assert 'Your information has been updated' in message
    assert '5555550100' in re.sub(r'\D', '', saved.cellphone)
    assert saved.amount_extra == 35


@pytest.mark.parametrize('state', STATES)
def test_free_cart(monkeypatch, request_session, merch_tiers, frozen_now, account, state):
    _bonus(monkeypatch, frozen_now, state)
    monkeypatch.setattr(cherrypy, 'session', {}, raising=False)
    monkeypatch.setattr(PreregCart, 'set_total_cost', lambda self: None)
    attendee = Attendee(first_name='Robin', last_name='Alvarez', email='robin.alvarez@example.com',
                        badge_type=c.ATTENDEE_BADGE, birthdate=date(1990, 1, 1), amount_extra=120,
                        shirt=int(_shirt()))
    PreregCart.unpaid_preregs[attendee.id] = PreregCart.to_sessionized(attendee)

    handler = inspect.unwrap(preregistration.Root.process_free_prereg)
    with pytest.raises(HTTPRedirect) as redirect:
        handler(preregistration.Root(), request_session)

    url = redirect.value.urls[0]
    _assert_outcome(state, url.replace('+', ' ').replace('%20', ' '), 'paid_preregistrations' in url)
    assert bool(request_session.get(Attendee, attendee.id)) is (state == 'open')
    if state != 'open':
        assert EDIT_HINT in unquote_plus(url)


def test_free_cart_counts_stock(monkeypatch, request_session, merch_tiers, frozen_now, account):
    # SOLD_OUT_MERCH_TIERS stays empty, as a stale cached count would leave it; only the live count can refuse.
    monkeypatch.setattr(c, 'BONUS_STOCK', c.merch_tier_live_count(120, request_session))
    monkeypatch.setattr(cherrypy, 'session', {}, raising=False)
    monkeypatch.setattr(PreregCart, 'set_total_cost', lambda self: None)
    attendee = Attendee(first_name='Robin', last_name='Alvarez', email='robin.alvarez@example.com',
                        badge_type=c.ATTENDEE_BADGE, birthdate=date(1990, 1, 1), amount_extra=120,
                        shirt=int(_shirt()))
    PreregCart.unpaid_preregs[attendee.id] = PreregCart.to_sessionized(attendee)

    handler = inspect.unwrap(preregistration.Root.process_free_prereg)
    with pytest.raises(HTTPRedirect) as redirect:
        handler(preregistration.Root(), request_session)

    message = unquote_plus(redirect.value.urls[0])
    assert 'sold out' in message and EDIT_HINT in message
    assert request_session.get(Attendee, attendee.id) is None


def test_live_count_sees_uncommitted_holder(session, merch_tiers):
    before = c.merch_tier_live_count(120, session)
    make_attendee(session, amount_extra=120)
    assert c.merch_tier_live_count(120, session) == before + 1


def test_second_buyer_refused_at_stock_one(monkeypatch, request_session, merch_tiers, frozen_now):
    # SOLD_OUT_MERCH_TIERS stays empty here, as a stale cached count would leave it.
    monkeypatch.setattr(c, 'BONUS_STOCK', c.merch_tier_live_count(120, request_session) + 1)
    first = make_attendee(request_session, amount_extra=35, shirt=int(_shirt()))
    second = make_attendee(request_session, amount_extra=35, shirt=int(_shirt()))

    assert _purchase(monkeypatch, request_session, first).get('success')
    assert 'sold out' in _purchase(monkeypatch, request_session, second)['error']
    request_session.expire_all()
    assert request_session.get(Attendee, second.id).amount_extra == 35




@pytest.mark.parametrize('room', [True, False])
def test_paid_cart_counts_stock_before_commit(monkeypatch, request_session, merch_tiers, frozen_now, account,
                                              room):
    # SOLD_OUT_MERCH_TIERS stays empty, as a stale cached count would leave it; only the live count can refuse.
    held = c.merch_tier_live_count(120, request_session)
    monkeypatch.setattr(c, 'BONUS_STOCK', held + (1 if room else 0))
    monkeypatch.setattr(cherrypy, 'session', {}, raising=False)
    monkeypatch.setattr(preregistration, 'check_if_can_reg', lambda: None)

    def fake_intent(self, intent_id=''):
        self.intent = SimpleNamespace(id='pi_merch_test', amount=self.amount)

    monkeypatch.setattr(preregistration.TransactionRequest, 'create_payment_intent', fake_intent)
    attendee = Attendee(first_name='Robin', last_name='Alvarez', email='robin.alvarez@example.com',
                        badge_type=c.ATTENDEE_BADGE, birthdate=date(1990, 1, 1), amount_extra=120,
                        shirt=int(_shirt()))
    PreregCart.unpaid_preregs[attendee.id] = PreregCart.to_sessionized(attendee)

    handler = inspect.unwrap(preregistration.Root.prereg_payment)
    result = handler(preregistration.Root(), request_session)

    if room:
        assert 'stripe_intent' in result, result
    else:
        assert 'sold out' in result['error']
        assert EDIT_HINT in result['error']
        assert request_session.get(Attendee, attendee.id) is None
        assert attendee.id in PreregCart.unpaid_preregs
