import re
from datetime import timedelta
from html.parser import HTMLParser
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
    template = JinjaEnv.env().get_template('uber/templates/forms/attendee/badge_extras.html')
    return template.render(c=c, attendee=attendee, forms=forms, upgrade_modal=upgrade_modal, read_only=False,
                           receipt=SimpleNamespace(id='receipt', current_amount_owed=0) if receipt else None,
                           **context)


def _render_window(attendee):
    """Render the upgrade window; csrf_token and stripe_form need a live request, so they are stubbed."""
    forms = load_forms({}, attendee, ['BadgeExtras'])
    template = JinjaEnv.env().get_template('uber/templates/preregistration/upgrade_modal.html')
    return template.render(c=c, attendee=attendee, forms=forms, read_only=False,
                           receipt=SimpleNamespace(id='receipt', current_amount_owed=0),
                           csrf_token=lambda: '', stripe_form=lambda *args, **kwargs: '')


class _AlpineScope(HTMLParser):
    """Record whether the element with x-show `target` has an ancestor whose x-data defines amount_extra."""

    VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'source', 'track', 'wbr'}

    def __init__(self, target):
        super().__init__()
        self.target, self.stack, self.found = target, [], None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if attrs.get('x-show') == self.target and self.found is None:
            self.found = any(self.stack)
        if tag not in self.VOID:
            self.stack.append('amount_extra:' in (attrs.get('x-data') or ''))

    def handle_endtag(self, tag):
        if tag not in self.VOID and self.stack:
            self.stack.pop()


def _note(html):
    start = html.index('<div class="alert alert-info mb-0">')
    return html[start:html.index('</div>\n        </div>', start)]


def _lines(fragment):
    # Attribute values hold JavaScript with ">" in it, so quoted values are skipped whole.
    parts = [re.sub(r'<(?:[^>"]|"[^"]*")*>', '', part) for part in fragment.split('<div>')[1:]]
    return [' '.join(part.split()) for part in parts]


def _summary(html):
    start = html.index('id="upgrade-amount-extra-btn"')
    return html[html.index('<div class="form-text">', start):html.index('<div class="row', start)]


@pytest.fixture
def four_packs_at_noon(monkeypatch, bonus_pending):
    for level in ['SHIRT', 'SUPPORTER', 'SEASON']:
        monkeypatch.setattr(c, level + '_START', c.BONUS_START)


@pytest.fixture
def shirt_a_day_later(monkeypatch, bonus_pending):
    monkeypatch.setattr(c, 'SHIRT_START', c.BONUS_START + timedelta(days=1))
    return c.SHIRT_START


def test_modal_shows_note_and_disabled_card(session, bonus_pending):
    html = _render(make_attendee(session, amount_extra=35), upgrade_modal=True)
    assert _lines(_note(html))[0].startswith(f'The Bonus Pack opens at {c.merch_opens_phrase(c.BONUS_START)}.')
    assert 'id="upgrade_amount_extra-120"' not in html
    assert 'id="upgrade_amount_extra-200"' in html
    assert 'Opens Oct 20, ' in html


def test_summary_shows_opening(session, bonus_pending):
    html = _render(make_attendee(session, amount_extra=35), upgrade_modal=False)
    assert f'The Bonus Pack opens at {c.merch_opens_phrase(c.BONUS_START)}.' in html


def test_summary_has_no_opening_note_without_online_payment(monkeypatch, session, bonus_pending):
    monkeypatch.setattr(type(c), 'ONLINE_PAYMENT_AVAILABLE', property(lambda self: False))
    html = _render(make_attendee(session, amount_extra=35), upgrade_modal=False)
    assert 'opens at' not in html


def test_no_opening_note_when_merch_is_read_only(session, bonus_pending):
    html = _render(make_attendee(session, amount_extra=35), upgrade_modal=False, receipt=False,
                   locked_fields=['amount_extra'])
    assert 'opens at' not in html


def test_upgrade_button_shows_when_only_pending_tier_is_higher(monkeypatch, session, bonus_pending):
    monkeypatch.setattr(c, 'DONATION_TIERS', {0: 'No thanks', 35: 'T-Shirt', 99: 'Supporter Pack', 120: 'Bonus Pack'})
    monkeypatch.setattr(c, 'SEASON_LEVEL', 0)
    html = _render(make_attendee(session, amount_extra=99), upgrade_modal=False)
    assert 'id="upgrade-amount-extra-btn"' in html


def test_replacement_and_final_copy_for_paid_attendee(session, bonus_pending):
    html = _render_window(make_attendee(session, amount_extra=35))
    assert 'x-show="amount_extra == 120">The Bonus Pack replaces your T-Shirt.</div>' in html
    assert 'Merch upgrades are final. Downgrades are not available.' in html


def test_upgrade_notes_sit_last_in_the_form_above_the_total(session, bonus_pending):
    html = _render_window(make_attendee(session, amount_extra=35))
    notes = html.index('<div class="mt-3 mb-2" x-show="amount_extra != 35">')
    assert html.count('Merch upgrades are final.') == 1
    assert html.index('id="amount_extra-select"') < notes < html.index('</form>') < html.index('id="upgrade-preview"')
    scope = _AlpineScope('amount_extra != 35')
    scope.feed(html)
    assert scope.found is True


def test_current_pack_line_sits_above_the_cards(session, bonus_pending):
    html = _render(make_attendee(session, amount_extra=35), upgrade_modal=True)
    line = "<strong>Your current pack:</strong> T-Shirt ($35). You'll pay only the difference."
    assert html.count(line) == 1
    assert html.index(line) < html.index('<fieldset id="amount_extra-select">')


@pytest.mark.parametrize('amount_extra, upgrade_modal', [(0, True), (35, False)])
def test_no_current_pack_line_without_merch_or_outside_the_window(session, bonus_pending, amount_extra,
                                                                 upgrade_modal):
    html = _render(make_attendee(session, amount_extra=amount_extra), upgrade_modal=upgrade_modal)
    assert 'Your current pack' not in html


def test_leaving_bonus_warns_about_bonus_items(session, bonus_pending, monkeypatch, frozen_now):
    monkeypatch.setattr(c, 'BONUS_START', frozen_now - timedelta(seconds=1))
    html = _render_window(make_attendee(session, amount_extra=120))
    assert 'x-show="amount_extra == 200">This replaces your Bonus Pack. You will no longer receive the Bonus Pack items.' in html


def test_unlisted_current_amount_renders(session, bonus_pending):
    # Saving an unlisted amount fails in the receipt presave hook, so set it in memory; the template only reads it.
    attendee = make_attendee(session, amount_extra=35)
    attendee.amount_extra = 50
    html = _render_window(attendee)
    assert 'Merch upgrades are final.' in html


def test_no_release_note_for_attendee_above_pending_tier(session, bonus_pending):
    html = _render(make_attendee(session, amount_extra=200), upgrade_modal=True)
    assert 'opens at' not in html


def test_no_upgrade_button_for_timed_tier_without_card(monkeypatch, session, unlimited_merch_tiers, frozen_now):
    _bonus_pending(monkeypatch, frozen_now)
    monkeypatch.setattr(c, 'DONATION_TIERS', {0: 'No thanks', 35: 'T-Shirt', 99: 'Supporter Pack', 120: 'Bonus Pack'})
    monkeypatch.setattr(c, 'SEASON_LEVEL', 0)
    monkeypatch.delitem(c.DONATION_TIER_ITEMS, 120)
    monkeypatch.setattr(type(c), 'FORMATTED_MERCH_TIERS', property(lambda self: [
        {'name': name, 'desc': name, 'value': price, 'price': price}
        for price, name in sorted(self.DONATION_TIERS.items()) if price != 120]))
    html = _render(make_attendee(session, amount_extra=99), upgrade_modal=False)
    assert 'id="upgrade-amount-extra-btn"' not in html


def test_note_for_one_pack(session, bonus_pending):
    html = _render(make_attendee(session, amount_extra=35), upgrade_modal=True)
    assert _lines(_note(html)) == [
        f'The Bonus Pack opens at {c.merch_opens_phrase(c.BONUS_START)}. '
        'Reload this page after it opens to buy it. Reloading earlier will not unlock it.']


def test_note_for_two_packs_at_one_time(monkeypatch, session, bonus_pending):
    monkeypatch.setattr(c, 'SUPPORTER_START', c.BONUS_START)
    html = _render(make_attendee(session, amount_extra=35), upgrade_modal=True)
    assert _lines(_note(html)) == [
        f'The Supporter Pack and Bonus Pack open at {c.merch_opens_phrase(c.BONUS_START)}. '
        'Reload this page after they open to buy them. Reloading earlier will not unlock them.']


def test_note_for_four_packs_at_one_time(session, four_packs_at_noon):
    html = _render(make_attendee(session, amount_extra=0), upgrade_modal=True)
    assert _lines(_note(html)) == [
        f'The T-Shirt, Supporter Pack, Bonus Pack, and Season Pass open at {c.merch_opens_phrase(c.BONUS_START)}. '
        'Reload this page after they open to buy them. Reloading earlier will not unlock them.']


def test_note_for_packs_at_different_times(session, shirt_a_day_later):
    html = _render(make_attendee(session, amount_extra=0), upgrade_modal=True)
    assert _lines(_note(html)) == [
        f'The Bonus Pack opens at {c.merch_opens_phrase(c.BONUS_START)}.',
        f'The T-Shirt opens at {c.merch_opens_phrase(shirt_a_day_later)}.',
        'Reload this page after each opening time to buy them. Reloading earlier will not unlock them.']


def test_summary_groups_openings(session, shirt_a_day_later):
    html = _render(make_attendee(session, amount_extra=0), upgrade_modal=False)
    assert _lines(_summary(html)) == [f'The Bonus Pack opens at {c.merch_opens_phrase(c.BONUS_START)}.',
                                      f'The T-Shirt opens at {c.merch_opens_phrase(shirt_a_day_later)}.']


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
