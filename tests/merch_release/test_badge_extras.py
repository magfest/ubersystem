import json
import re
from datetime import timedelta
from types import SimpleNamespace

import pytest

from uber.config import c
from uber.forms import load_forms
from uber.jinja import JinjaEnv

from tests.hotel.factories import make_attendee


@pytest.fixture
def bonus_pending(monkeypatch, merch_tiers, frozen_now):
    _bonus_pending(monkeypatch, frozen_now)


def _bonus_pending(monkeypatch, frozen_now):
    monkeypatch.setattr(c, 'BONUS_START', frozen_now + timedelta(hours=1))
    monkeypatch.setattr(c, 'ADDONS_ENABLED', True)
    monkeypatch.setattr(type(c), 'ONLINE_PAYMENT_AVAILABLE', property(lambda self: True))
    # Cards come from FORMATTED_MERCH_TIERS, which is built from the real [donation_tier_descriptions].
    monkeypatch.setattr(type(c), 'FORMATTED_MERCH_TIERS', property(lambda self: [
        {'name': name, 'desc': name, 'value': price, 'price': price}
        for price, name in sorted(self.DONATION_TIERS.items())]))
    monkeypatch.setattr(c, 'DONATION_TIER_OPTS', sorted(c.DONATION_TIERS.items()))


def _render(attendee, upgrade_modal, receipt=True, **context):
    forms = load_forms({}, attendee, ['BadgeExtras'])
    template = JinjaEnv.env().get_template('forms/attendee/badge_extras.html')
    return template.render(c=c, attendee=attendee, forms=forms, upgrade_modal=upgrade_modal, read_only=False,
                           receipt=SimpleNamespace(id='receipt', current_amount_owed=0) if receipt else None,
                           **context)


def _keepalive_script(html):
    start = html.index('preregistration/keepalive')
    return html[html.rindex('<script', 0, start):html.index('</script>', start)]


def test_modal_shows_note_card_and_one_keepalive(session, bonus_pending):
    html = _render(make_attendee(session, amount_extra=35), upgrade_modal=True)
    assert f'The Bonus Pack opens at {c.merch_opens_phrase(c.BONUS_START)}.' in html
    assert 'id="upgrade_amount_extra-120"' in html
    assert html.count('preregistration/keepalive') == 1


def test_summary_has_no_keepalive(session, bonus_pending):
    html = _render(make_attendee(session, amount_extra=35), upgrade_modal=False)
    assert 'preregistration/keepalive' not in html


def test_summary_shows_opening_and_hidden_expired_notice(session, bonus_pending):
    html = _render(make_attendee(session, amount_extra=35), upgrade_modal=False)
    assert f'The Bonus Pack opens at {c.merch_opens_phrase(c.BONUS_START)}.' in html
    assert 'merch-login-expired d-none' in html


def test_summary_has_no_opening_note_without_online_payment(monkeypatch, session, bonus_pending):
    monkeypatch.setattr(type(c), 'ONLINE_PAYMENT_AVAILABLE', property(lambda self: False))
    html = _render(make_attendee(session, amount_extra=35), upgrade_modal=False)
    assert 'opens at' not in html
    assert 'merch-login-expired' not in html


def test_no_keepalive_when_merch_is_read_only(session, bonus_pending):
    html = _render(make_attendee(session, amount_extra=35), upgrade_modal=False, receipt=False,
                   locked_fields=['amount_extra'])
    assert 'preregistration/keepalive' not in html
    assert 'opens at' not in html


@pytest.mark.parametrize('days', [1, 30])
def test_keepalive_delays_are_capped(monkeypatch, session, bonus_pending, frozen_now, days):
    monkeypatch.setattr(c, 'BONUS_START', frozen_now + timedelta(days=days))
    script = _keepalive_script(_render(make_attendee(session, amount_extra=35), upgrade_modal=True))
    plan = json.loads(re.search(r'var plan = (\{.*?\});', script).group(1))
    assert plan['cap'] <= 2 ** 31 - 1
    # Every wait goes through one capped setTimeout, so no delay the browser sees exceeds plan.cap.
    assert script.count('setTimeout(') == 1
    assert 'Math.min(Math.max(when - Date.now(), 0), plan.cap)' in script


def test_keepalive_shows_expired_only_when_logged_out(session, bonus_pending):
    script = _keepalive_script(_render(make_attendee(session, amount_extra=35), upgrade_modal=True))
    assert "redirect: 'manual'" in script
    assert "r.type === 'opaqueredirect'" in script
    assert 'data.success === false' in script
    assert 'catch(showExpired)' not in script
    assert 'catch(retry)' in script


def test_keepalive_sends_one_ping_at_a_time(session, bonus_pending):
    script = _keepalive_script(_render(make_attendee(session, amount_extra=35), upgrade_modal=True))
    assert 'if (stopped || inflight || Date.now() >= unlockAt) { return; }' in script
    assert 'inflight = true;' in script
    assert '.finally(function() { inflight = false; })' in script


def test_upgrade_button_shows_when_only_pending_tier_is_higher(monkeypatch, session, bonus_pending):
    monkeypatch.setattr(c, 'DONATION_TIERS', {0: 'No thanks', 35: 'T-Shirt', 99: 'Supporter Pack', 120: 'Bonus Pack'})
    monkeypatch.setattr(c, 'SEASON_LEVEL', 0)
    # magprime's Swadge add-on block renders a button with the same id; turn it off so only merch can match.
    monkeypatch.setattr(c, 'SWADGE_ADDON_AVAILABLE', False, raising=False)
    html = _render(make_attendee(session, amount_extra=99), upgrade_modal=False)
    assert 'id="upgrade-amount-extra-btn"' in html


def test_replacement_and_final_copy_for_paid_attendee(session, bonus_pending):
    html = _render(make_attendee(session, amount_extra=35), upgrade_modal=True)
    assert 'x-show="amount_extra == 120">The Bonus Pack replaces your T-Shirt.' in html
    assert 'Merch upgrades are final. Downgrades are not available.' in html


def test_leaving_bonus_warns_about_bonus_items(session, bonus_pending, monkeypatch, frozen_now):
    monkeypatch.setattr(c, 'BONUS_START', frozen_now - timedelta(seconds=1))
    html = _render(make_attendee(session, amount_extra=120), upgrade_modal=True)
    assert 'x-show="amount_extra == 200">This replaces your Bonus Pack. You will no longer receive the Bonus Pack items.' in html


def test_unlisted_current_amount_renders(session, bonus_pending):
    # Saving an unlisted amount fails in the receipt presave hook, so set it in memory; the template only reads it.
    attendee = make_attendee(session, amount_extra=35)
    attendee.amount_extra = 50
    html = _render(attendee, upgrade_modal=True)
    assert 'Merch upgrades are final.' in html


def test_no_release_note_for_attendee_above_pending_tier(session, bonus_pending):
    html = _render(make_attendee(session, amount_extra=200), upgrade_modal=True)
    assert 'opens at' not in html
    assert 'preregistration/keepalive' not in html


def test_no_upgrade_button_for_timed_tier_without_card(monkeypatch, session, unlimited_merch_tiers, frozen_now):
    _bonus_pending(monkeypatch, frozen_now)
    monkeypatch.setattr(c, 'DONATION_TIERS', {0: 'No thanks', 35: 'T-Shirt', 99: 'Supporter Pack', 120: 'Bonus Pack'})
    monkeypatch.setattr(c, 'SEASON_LEVEL', 0)
    monkeypatch.setattr(c, 'SWADGE_ADDON_AVAILABLE', False, raising=False)
    monkeypatch.delitem(c.DONATION_TIER_ITEMS, 120)
    monkeypatch.setattr(type(c), 'FORMATTED_MERCH_TIERS', property(lambda self: [
        {'name': name, 'desc': name, 'value': price, 'price': price}
        for price, name in sorted(self.DONATION_TIERS.items()) if price != 120]))
    html = _render(make_attendee(session, amount_extra=99), upgrade_modal=False)
    assert 'id="upgrade-amount-extra-btn"' not in html
