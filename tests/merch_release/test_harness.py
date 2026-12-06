import sqlalchemy

from uber.config import c
import uber.utils


def test_frozen_now_patches_localized_now(frozen_now):
    assert uber.utils.localized_now() == frozen_now


def test_merch_tiers_installs_ladder(merch_tiers):
    assert c.DONATION_TIERS == merch_tiers
    assert c.KICKIN_LEVELS == ['SHIRT', 'SUPPORTER', 'SEASON', 'BONUS']
    assert c.STANDALONE_DONATION_TIERS == {120}
    assert c.SOLD_OUT_MERCH_TIERS == []


def test_session_fixture_reaches_test_database(session):
    assert session.execute(sqlalchemy.text('SELECT current_database()')).scalar() == 'uber_test_merch'
