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


PENDING = {120: {'label': 'Opens Oct 20, 12:00 PM EDT'}}


def _headers(html):
    labels = re.findall(r'<label[^>]*card-title[^>]*>(.*?)</label>', html, re.S)
    return [re.sub(r'<(?!br)[^>]+>', '', label).split() for label in labels]


@pytest.mark.parametrize('disabled', [(), (0, 35)])
def test_price_is_always_on_its_own_line(disabled):
    field = SimpleNamespace(id='amount_extra', name='amount_extra', label=SimpleNamespace(text='Merch'),
                            flags=SimpleNamespace(required=False), description='')
    opts = [{'name': 'No thanks', 'desc': 'None', 'value': 0, 'price': 0},
            {'name': 'T-Shirt', 'desc': 'A shirt', 'value': 35, 'price': 35}]
    html = JinjaEnv.env().from_string(TEMPLATE).render(c=c, field=field, opts=opts, disabled=list(disabled),
                                                       pending={})
    assert _headers(html) == [['No', 'thanks<br/>&nbsp;'], ['T-Shirt<br/>$35']]


def test_pending_card_renders_as_disabled_with_its_label():
    html = _render(PENDING)
    assert 'id="amount_extra-120"' not in html
    assert 'data-value="120"' not in html
    assert html.count('disabled-card') == 1
    assert 'Sold Out' not in html
    assert 'id="amount_extra-35"' in html


def test_pending_card_has_no_browser_timer():
    html = _render(PENDING)
    assert 'Date.now' not in html
    assert 'x-data' not in html


def test_pending_label_sits_on_a_solid_background():
    html = _render(PENDING)
    assert '<span class="d-inline-block bg-dark rounded px-2 py-1">Opens Oct 20, 12:00 PM EDT</span>' in html


def test_cards_without_pending_opts_are_selectable():
    html = _render({})
    assert 'disabled-card' not in html
    assert 'id="amount_extra-35"' in html
    assert 'id="amount_extra-120"' in html


def test_sold_out_wins_over_pending():
    html = _render(PENDING, disabled=[120])
    assert 'id="amount_extra-120"' not in html
    assert 'Opens Oct 20' not in html
    assert 'Sold Out' in html
