import json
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
    assert c.merch_pending_opts() == {120: {'seconds': 3601, 'label': f'Opens Oct 20, 12:00 PM {zone}',
                                            'phrase': f'12:00 PM {zone} on October 20'}}


@pytest.mark.parametrize('remaining, seconds', [(3599.2, 3601), (3600.0, 3601), (0.4, 2), (0.000001, 2)])
def test_pending_seconds_never_unlock_before_opening(monkeypatch, merch_tiers, frozen_now, remaining, seconds):
    monkeypatch.setattr(c, 'BONUS_START', frozen_now + timedelta(seconds=remaining))
    assert c.merch_pending_opts()[120]['seconds'] == seconds


@pytest.mark.parametrize('seed', range(50))
def test_schedule_bounds(monkeypatch, seed):
    monkeypatch.setattr(c, 'MERCH_KEEPALIVE_MINUTES', 10)
    seconds = 6 * 3600
    plan = c.merch_keepalive_schedule([seconds], rng=random.Random(seed))

    [final] = plan['finals']
    assert (seconds - 240) * 1000 <= final <= (seconds - 60) * 1000
    assert plan['gap'] == [480_000, 720_000]


def test_schedule_empty_close_to_opening(monkeypatch):
    monkeypatch.setattr(c, 'MERCH_KEEPALIVE_MINUTES', 10)
    assert c.merch_keepalive_schedule([45], rng=random.Random(0)) is None


@pytest.mark.parametrize('days', [25, 30, 60])
def test_schedule_for_long_lead_stays_small_and_capped(monkeypatch, days):
    monkeypatch.setattr(c, 'MERCH_KEEPALIVE_MINUTES', 10)
    seconds = days * 86400
    plan = c.merch_keepalive_schedule([seconds], rng=random.Random(0))

    [final] = plan['finals']
    assert (seconds - 240) * 1000 <= final <= (seconds - 60) * 1000
    assert len(json.dumps(plan)) < 300
    # Browsers fire a setTimeout delay above 2^31-1 ms immediately.
    assert plan['cap'] <= 2 ** 31 - 1
    longest_retry = plan['retry'] * 2 ** plan['retries']
    assert max(plan['gap'] + [longest_retry, plan['timeout']]) <= plan['cap']


def test_huge_keepalive_interval_is_capped(monkeypatch):
    monkeypatch.setattr(c, 'MERCH_KEEPALIVE_MINUTES', 60 * 24 * 40)
    plan = c.merch_keepalive_schedule([90 * 86400], rng=random.Random(0))
    assert max(plan['gap']) <= plan['cap'] <= 2 ** 31 - 1


def test_retries_outlast_cdn_error_cache():
    plan = c.merch_keepalive_schedule([3600], rng=random.Random(0))
    # A CDN can replay a cached 5xx for about 10 s and give up on the origin after 30 s.
    assert plan['retry'] > 10_000
    assert plan['timeout'] > 30_000


@pytest.mark.parametrize('seed', range(20))
def test_schedule_has_one_final_per_opening_and_runs_to_the_last(monkeypatch, seed):
    monkeypatch.setattr(c, 'MERCH_KEEPALIVE_MINUTES', 10)
    openings = [7200, 3600, 3700]
    plan = c.merch_keepalive_schedule(openings, rng=random.Random(seed))

    assert plan['opens'] == [3_600_000, 3_700_000, 7_200_000]
    assert len(plan['finals']) == 3
    assert plan['finals'] == sorted(plan['finals'])
    for seconds in openings:
        assert any((seconds - 240) * 1000 <= final <= (seconds - 60) * 1000 for final in plan['finals'])
    assert len(json.dumps(plan)) < 300


def test_schedule_skips_final_for_an_opening_too_close(monkeypatch):
    monkeypatch.setattr(c, 'MERCH_KEEPALIVE_MINUTES', 10)
    plan = c.merch_keepalive_schedule([45, 7200], rng=random.Random(0))
    assert plan['opens'] == [45_000, 7_200_000]
    [final] = plan['finals']
    assert (7200 - 240) * 1000 <= final <= (7200 - 60) * 1000


def test_groups_one_pack(bonus_opens_at_noon):
    assert c.merch_pending_groups(c.merch_pending_opts()) == [
        {'names': ['Bonus Pack'], 'seconds': 3601, 'phrase': c.merch_opens_phrase(bonus_opens_at_noon)}]


def test_groups_two_packs_at_one_time(monkeypatch, bonus_opens_at_noon):
    monkeypatch.setattr(c, 'SUPPORTER_START', bonus_opens_at_noon)
    groups = c.merch_pending_groups(c.merch_pending_opts())
    assert [group['names'] for group in groups] == [['Supporter Pack', 'Bonus Pack']]


def test_groups_four_packs_at_one_time(monkeypatch, bonus_opens_at_noon):
    for level in ['SEASON', 'SHIRT', 'SUPPORTER']:
        monkeypatch.setattr(c, level + '_START', bonus_opens_at_noon)
    groups = c.merch_pending_groups(c.merch_pending_opts())
    assert groups == [{'names': ['T-Shirt', 'Supporter Pack', 'Bonus Pack', 'Season Pass'], 'seconds': 3601,
                       'phrase': c.merch_opens_phrase(bonus_opens_at_noon)}]


def test_groups_at_different_times_listed_in_time_order(monkeypatch, bonus_opens_at_noon):
    later = bonus_opens_at_noon + timedelta(days=1)
    monkeypatch.setattr(c, 'SHIRT_START', later)
    monkeypatch.setattr(c, 'SEASON_START', bonus_opens_at_noon)
    groups = c.merch_pending_groups(c.merch_pending_opts())
    assert [(group['names'], group['phrase']) for group in groups] == [
        (['Bonus Pack', 'Season Pass'], c.merch_opens_phrase(bonus_opens_at_noon)),
        (['T-Shirt'], c.merch_opens_phrase(later))]
    assert [group['seconds'] for group in groups] == [3601, 3601 + 86400]


def test_groups_leave_out_an_open_pack(monkeypatch, bonus_opens_at_noon, frozen_now):
    monkeypatch.setattr(c, 'SUPPORTER_START', frozen_now - timedelta(minutes=5))
    groups = c.merch_pending_groups(c.merch_pending_opts())
    assert [group['names'] for group in groups] == [['Bonus Pack']]


def test_groups_leave_out_a_sold_out_timed_pack(monkeypatch, bonus_opens_at_noon):
    monkeypatch.setattr(c, 'SUPPORTER_START', bonus_opens_at_noon + timedelta(hours=2))
    monkeypatch.setattr(type(c), 'SOLD_OUT_MERCH_TIERS', property(lambda self: [99]))
    groups = c.merch_pending_groups(c.merch_pending_opts())
    assert [group['names'] for group in groups] == [['Bonus Pack']]


def test_groups_empty_without_pending_packs(merch_tiers, frozen_now):
    assert c.merch_pending_groups(c.merch_pending_opts()) == []


def test_pending_opts_survive_opening_between_reads(monkeypatch, merch_tiers, frozen_now):
    import uber.utils

    opens = frozen_now + timedelta(hours=1)
    monkeypatch.setattr(c, 'BONUS_START', opens)
    times = iter([frozen_now, frozen_now] + [opens + timedelta(seconds=1)] * 20)
    monkeypatch.setattr(uber.utils, 'localized_now', lambda: next(times))
    # Both clock reads come before the opening; a later read must not drop the tier from the result.
    pending = c.merch_pending_opts()
    assert list(pending) == [120]
    assert pending[120]['seconds'] == 3601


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
