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


def _keepalive_plan(html):
    return json.loads(re.search(r'var plan = (\{.*?\});', _keepalive_script(html)).group(1))


def _note(html):
    return html[html.index('<div class="alert alert-info mb-0">'):html.index('<div class="merch-login-expired')]


def _lines(fragment):
    # Attribute values hold JavaScript with ">" in it, so quoted values are skipped whole.
    parts = [re.sub(r'<(?:[^>"]|"[^"]*")*>', '', part) for part in fragment.split('<div>')[1:]]
    return [' '.join(part.split()) for part in parts]


def _summary(html):
    start = html.index('id="upgrade-amount-extra-btn"')
    return html[html.index('<div class="form-text">', start):html.index('<div class="merch-login-expired', start)]


@pytest.fixture
def four_packs_at_noon(monkeypatch, bonus_pending):
    for level in ['SHIRT', 'SUPPORTER', 'SEASON']:
        monkeypatch.setattr(c, level + '_START', c.BONUS_START)


@pytest.fixture
def shirt_a_day_later(monkeypatch, bonus_pending):
    monkeypatch.setattr(c, 'SHIRT_START', c.BONUS_START + timedelta(days=1))
    return c.SHIRT_START


def test_modal_shows_note_card_and_one_keepalive(session, bonus_pending):
    html = _render(make_attendee(session, amount_extra=35), upgrade_modal=True)
    assert _lines(_note(html))[0].startswith(f'The Bonus Pack opens at {c.merch_opens_phrase(c.BONUS_START)}.')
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
    # An event plugin's add-on block can render a button with the same id; turn it off so only merch can match.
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


def test_note_for_one_pack(session, bonus_pending):
    html = _render(make_attendee(session, amount_extra=35), upgrade_modal=True)
    assert _lines(_note(html)) == [
        f'The Bonus Pack opens at {c.merch_opens_phrase(c.BONUS_START)}. Stay logged in and keep this page open; '
        "the card unlocks on its own, so you don't need to refresh."]
    assert _note(html).count('x-text="countdown"') == 1


def test_note_for_two_packs_at_one_time(monkeypatch, session, bonus_pending):
    monkeypatch.setattr(c, 'SUPPORTER_START', c.BONUS_START)
    html = _render(make_attendee(session, amount_extra=35), upgrade_modal=True)
    assert _lines(_note(html)) == [
        f'The Supporter Pack and Bonus Pack open at {c.merch_opens_phrase(c.BONUS_START)}. Stay logged in and keep '
        "this page open; the cards unlock on their own, so you don't need to refresh."]
    assert _note(html).count('x-text="countdown"') == 1


def test_note_for_four_packs_at_one_time(session, four_packs_at_noon):
    html = _render(make_attendee(session, amount_extra=0), upgrade_modal=True)
    assert _lines(_note(html)) == [
        f'The T-Shirt, Supporter Pack, Bonus Pack, and Season Pass open at {c.merch_opens_phrase(c.BONUS_START)}. '
        "Stay logged in and keep this page open; the cards unlock on their own, so you don't need to refresh."]
    assert _note(html).count('x-text="countdown"') == 1


def test_note_for_packs_at_different_times(session, shirt_a_day_later):
    html = _render(make_attendee(session, amount_extra=0), upgrade_modal=True)
    assert _lines(_note(html)) == [
        f'The Bonus Pack opens at {c.merch_opens_phrase(c.BONUS_START)}.',
        f'The T-Shirt opens at {c.merch_opens_phrase(shirt_a_day_later)}.',
        "Stay logged in and keep this page open; the cards unlock on their own, so you don't need to refresh."]
    note = _note(html)
    assert note.count('x-text="countdown"') == 2
    assert note.index('Date.now() + 3601 * 1000') < note.index(f'Date.now() + {3601 + 86400} * 1000')


def test_note_countdown_reads_open_after_opening(session, bonus_pending):
    note = _note(_render(make_attendee(session, amount_extra=35), upgrade_modal=True))
    assert "(d == 1 ? ' day, ' : ' days, ')" in note
    assert "' (in '" in note
    assert "' (now open)'" in note


def test_expired_notice_per_opening(session, shirt_a_day_later):
    html = _render(make_attendee(session, amount_extra=0), upgrade_modal=True)
    assert ('data-merch-group="0">Your login has expired. Reload this page, and log in again if asked, before '
            f'{c.merch_opens_phrase(c.BONUS_START)} to buy the Bonus Pack.</div>') in html
    assert ('data-merch-group="1">Your login has expired. Reload this page, and log in again if asked, before '
            f'{c.merch_opens_phrase(shirt_a_day_later)} to buy the T-Shirt.</div>') in html
    script = _keepalive_script(html)
    assert 'data-merch-group' in script
    assert 'plan.opens' in script


def test_expired_notice_names_every_pack_in_a_group(session, four_packs_at_noon):
    html = _render(make_attendee(session, amount_extra=0), upgrade_modal=False)
    assert ('data-merch-group="0">Your login has expired. Reload this page, and log in again if asked, before '
            f'{c.merch_opens_phrase(c.BONUS_START)} to buy the T-Shirt, Supporter Pack, Bonus Pack, and Season Pass.'
            '</div>') in html
    assert 'data-merch-group="1"' not in html


def test_summary_groups_openings_without_countdown(session, shirt_a_day_later):
    html = _render(make_attendee(session, amount_extra=0), upgrade_modal=False)
    assert _lines(_summary(html)) == [f'The Bonus Pack opens at {c.merch_opens_phrase(c.BONUS_START)}.',
                                      f'The T-Shirt opens at {c.merch_opens_phrase(shirt_a_day_later)}.']
    assert 'x-text="countdown"' not in html


def test_summary_for_four_packs_at_one_time(session, four_packs_at_noon):
    html = _render(make_attendee(session, amount_extra=0), upgrade_modal=False)
    assert _lines(_summary(html)) == [
        f'The T-Shirt, Supporter Pack, Bonus Pack, and Season Pass open at {c.merch_opens_phrase(c.BONUS_START)}.']


def test_held_tier_is_not_shown_as_pending(session, four_packs_at_noon):
    attendee = make_attendee(session, amount_extra=99)
    phrase = c.merch_opens_phrase(c.BONUS_START)

    modal = _render(attendee, upgrade_modal=True)
    assert _lines(_note(modal))[0].startswith(f'The Bonus Pack and Season Pass open at {phrase}')
    assert modal.count('Opens Oct 20, ') == 2

    summary = _summary(_render(attendee, upgrade_modal=False))
    assert _lines(summary) == [f'The Bonus Pack and Season Pass open at {phrase}.']


def test_keepalive_runs_to_the_last_opening(session, shirt_a_day_later):
    html = _render(make_attendee(session, amount_extra=0), upgrade_modal=True)
    plan = _keepalive_plan(html)
    assert plan['opens'] == [3601 * 1000, (3601 + 86400) * 1000]
    assert len(plan['finals']) == 2
    script = _keepalive_script(html)
    assert 'var unlockAt = start + plan.opens[plan.opens.length - 1];' in script
    assert 'plan.finals' in script
    assert script.count('setTimeout(') == 1
