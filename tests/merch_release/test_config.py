import random
from datetime import timedelta

import pytest

from uber.config import c


@pytest.fixture
def bonus_opens_at_noon(monkeypatch, merch_tiers, frozen_now):
    opens = frozen_now + timedelta(hours=1)
    monkeypatch.setattr(c, 'BONUS_START', opens)
    return opens


def test_future_start_lists_tier(bonus_opens_at_noon):
    assert c.MERCH_TIER_OPENS == {120: bonus_opens_at_noon}
    assert c.NOT_YET_OPEN_MERCH_TIERS == [120]


def test_past_start_is_open(monkeypatch, merch_tiers, frozen_now):
    monkeypatch.setattr(c, 'BONUS_START', frozen_now - timedelta(seconds=1))
    assert c.MERCH_TIER_OPENS == {}


def test_unset_start_is_open(merch_tiers, frozen_now):
    assert c.MERCH_TIER_OPENS == {}


def test_zero_level_is_never_pending(monkeypatch, merch_tiers, frozen_now):
    monkeypatch.setattr(c, 'BONUS_LEVEL', 0)
    monkeypatch.setattr(c, 'BONUS_START', frozen_now + timedelta(hours=1))
    assert c.MERCH_TIER_OPENS == {}


def test_sold_out_tier_is_not_pending(monkeypatch, bonus_opens_at_noon):
    monkeypatch.setattr(type(c), 'SOLD_OUT_MERCH_TIERS', property(lambda self: [120]))
    assert c.NOT_YET_OPEN_MERCH_TIERS == []
    assert c.merch_pending_opts() == {}


def test_available_excludes_pending_until_opening(monkeypatch, bonus_opens_at_noon):
    import uber.utils

    assert 120 not in c.AVAILABLE_MERCH_TIERS
    monkeypatch.setattr(uber.utils, 'localized_now', lambda: bonus_opens_at_noon + timedelta(seconds=1))
    assert 120 in c.AVAILABLE_MERCH_TIERS


def test_opens_phrase(bonus_opens_at_noon):
    zone = bonus_opens_at_noon.strftime('%Z')
    assert c.merch_opens_phrase(bonus_opens_at_noon) == f'12:00 PM {zone} on October 20'


def test_pending_opts(bonus_opens_at_noon):
    zone = bonus_opens_at_noon.strftime('%Z')
    assert c.merch_pending_opts() == {120: {'seconds': 3600, 'label': f'Opens Oct 20, 12:00 PM {zone}',
                                            'phrase': f'12:00 PM {zone} on October 20'}}


@pytest.mark.parametrize('seed', range(50))
def test_schedule_bounds(monkeypatch, seed):
    monkeypatch.setattr(c, 'MERCH_KEEPALIVE_MINUTES', 10)
    seconds = 6 * 3600
    pings = c.merch_keepalive_schedule(seconds, rng=random.Random(seed))

    *regular, final = pings
    assert seconds - 240 <= final <= seconds - 60
    assert pings == sorted(pings)
    gaps = [b - a for a, b in zip([0] + regular, regular)]
    assert all(479 <= gap <= 721 for gap in gaps)
    assert all(ping < seconds for ping in pings)


def test_schedule_empty_close_to_opening(monkeypatch):
    monkeypatch.setattr(c, 'MERCH_KEEPALIVE_MINUTES', 10)
    assert c.merch_keepalive_schedule(45, rng=random.Random(0)) == []


def test_schedule_final_only_when_shorter_than_interval(monkeypatch):
    monkeypatch.setattr(c, 'MERCH_KEEPALIVE_MINUTES', 10)
    pings = c.merch_keepalive_schedule(400, rng=random.Random(0))
    assert len(pings) == 1
    assert 160 <= pings[0] <= 340


def test_pending_opts_survive_opening_between_reads(monkeypatch, merch_tiers, frozen_now):
    import uber.utils

    opens = frozen_now + timedelta(hours=1)
    monkeypatch.setattr(c, 'BONUS_START', opens)
    times = iter([frozen_now, frozen_now] + [opens + timedelta(seconds=1)] * 20)
    monkeypatch.setattr(uber.utils, 'localized_now', lambda: next(times))
    # Both clock reads come before the opening; a later read must not drop the tier from the result.
    pending = c.merch_pending_opts()
    assert list(pending) == [120]
    assert pending[120]['seconds'] == 3600


@pytest.mark.parametrize('offset, pending', [(timedelta(seconds=1), True), (timedelta(0), False)])
def test_opening_second(monkeypatch, merch_tiers, frozen_now, offset, pending):
    monkeypatch.setattr(c, 'BONUS_START', frozen_now + offset)
    assert (120 in c.MERCH_TIER_OPENS) is pending
    assert (120 in c.AVAILABLE_MERCH_TIERS) is not pending


@pytest.mark.parametrize('drop', ['label', 'card'])
def test_timed_level_missing_label_or_card_is_not_offered(monkeypatch, unlimited_merch_tiers, frozen_now, drop):
    monkeypatch.setattr(c, 'BONUS_START', frozen_now + timedelta(hours=1))
    if drop == 'label':
        monkeypatch.delitem(c.DONATION_TIERS, 120)
    else:
        monkeypatch.delitem(c.DONATION_TIER_ITEMS, 120)
    assert 120 in c.SOLD_OUT_MERCH_TIERS
    assert c.NOT_YET_OPEN_MERCH_TIERS == []
    assert c.merch_pending_opts() == {}
    assert 120 not in c.AVAILABLE_MERCH_TIERS


def test_untimed_level_without_card_keeps_selling(monkeypatch, unlimited_merch_tiers, frozen_now):
    monkeypatch.delitem(c.DONATION_TIER_ITEMS, 120)
    assert c.SOLD_OUT_MERCH_TIERS == []
    assert 120 in c.AVAILABLE_MERCH_TIERS


def test_sold_out_tiers_computed_once_per_request(monkeypatch, unlimited_merch_tiers, frozen_now):
    from uber.config import threadlocal

    monkeypatch.setattr(c, 'BONUS_START', frozen_now + timedelta(hours=1))
    reads = []
    matrix = type(c).kickin_availability_matrix
    monkeypatch.setattr(type(c), 'kickin_availability_matrix',
                        property(lambda self: reads.append(1) or matrix.fget(self)))
    c.SOLD_OUT_MERCH_TIERS
    c.NOT_YET_OPEN_MERCH_TIERS
    c.AVAILABLE_MERCH_TIERS
    c.merch_pending_opts()
    assert len(reads) == 1

    threadlocal.clear()
    c.SOLD_OUT_MERCH_TIERS
    assert len(reads) == 2


def test_pending_opts_limited_to_offered_values(bonus_opens_at_noon):
    assert c.merch_pending_opts(values=[35, 99, 200]) == {}
    assert 120 in c.merch_pending_opts(values=[120, 200])
