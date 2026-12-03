import re
from types import SimpleNamespace

import pytest

from uber.config import c
from uber.jinja import JinjaEnv

TEMPLATE = ("{% import 'forms/macros.html' as fm with context %}"
            "{{ fm.card_select(field, opts, disabled_opts=disabled, pending_opts=pending) }}")


def _render(pending, disabled=()):
    field = SimpleNamespace(id='amount_extra', name='amount_extra', label=SimpleNamespace(text='Merch'),
                            flags=SimpleNamespace(required=False), description='')
    opts = [{'name': 'T-Shirt', 'desc': 'A shirt', 'value': 35, 'price': 35},
            {'name': 'Bonus Pack', 'desc': 'Bonus items', 'value': 120, 'price': 120}]
    return JinjaEnv.env().from_string(TEMPLATE).render(c=c, field=field, opts=opts,
                                                       disabled=list(disabled), pending=pending)


PENDING = {120: {'seconds': 3600, 'label': 'Opens Oct 20, 12:00 PM EDT'}}


def _headers(html):
    return [re.sub(r'<(?!br)[^>]+>', '', label).split() for label in re.findall(r'<label[^>]*card-title[^>]*>(.*?)</label>', html, re.S)]


@pytest.mark.parametrize('disabled', [(), (0, 35)])
def test_price_is_always_on_its_own_line(disabled):
    field = SimpleNamespace(id='amount_extra', name='amount_extra', label=SimpleNamespace(text='Merch'),
                            flags=SimpleNamespace(required=False), description='')
    opts = [{'name': 'No thanks', 'desc': 'None', 'value': 0, 'price': 0},
            {'name': 'T-Shirt', 'desc': 'A shirt', 'value': 35, 'price': 35}]
    html = JinjaEnv.env().from_string(TEMPLATE).render(c=c, field=field, opts=opts, disabled=list(disabled),
                                                       pending={})
    assert _headers(html) == [['No', 'thanks<br/>&nbsp;'], ['T-Shirt<br/>$35']]


def test_pending_card_renders_selectable_markup_under_overlay():
    html = _render(PENDING)
    assert 'id="amount_extra-120"' in html
    assert 'Date.now() + 3600 * 1000' in html
    assert 'Opens Oct 20, 12:00 PM EDT' in html
    assert 'pe-none' in html


def test_pending_card_keeps_its_details_link_clickable():
    html = _render(PENDING)
    card = re.search(r'<div class="card amount_extra_card[^"]*"', html).group(0)
    assert 'pe-none' not in card
    assert html.count("x-bind:class=\"{ 'pe-none': !open }\"") == 2


def test_pending_label_sits_on_a_solid_background():
    html = _render(PENDING)
    assert '<span class="d-inline-block bg-dark rounded px-2 py-1">Opens Oct 20, 12:00 PM EDT</span>' in html


def test_pending_card_is_not_keyboard_selectable():
    html = _render(PENDING)
    pending_card = html[html.index('Date.now() + 3600'):html.index('Available now')]
    assert pending_card.count('tabindex="-1" aria-disabled="true"') == 2
    assert pending_card.count('x-bind:tabindex="open ? null : -1" x-bind:aria-disabled="!open"') == 2
    assert 'id="amount_extra-120" name="card-amount_extra" class="visually-hidden" value="120" disabled ' \
           'x-bind:disabled="!open"' in pending_card
    assert "if (this.getAttribute('aria-disabled') === 'true') { return false; }" in html


def test_pending_overlay_shows_label_without_countdown():
    html = _render(PENDING)
    overlay = html[html.index('disabled-overlay'):html.index('Available now')]
    assert 'Opens Oct 20, 12:00 PM EDT' in overlay
    assert 'x-text' not in overlay
    assert 'countdown' not in html
    assert 'get open() { return this.now >= this.deadline }' in html


def test_open_cards_have_no_countdown():
    html = _render({})
    assert 'Date.now() +' not in html
    assert 'pe-none' not in html
    assert 'aria-disabled' not in html
    assert 'disabled ' not in html
    assert 'id="amount_extra-120"' in html


def test_sold_out_wins_over_pending():
    html = _render(PENDING, disabled=[120])
    assert 'id="amount_extra-120"' not in html
    assert 'Opens Oct 20' not in html
    assert 'Sold Out' in html
