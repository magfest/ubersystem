import json
import uuid
from datetime import datetime, timedelta, timezone

from uber.config import c
from uber.models import File, Group, GuestBio, GuestGroup, IndieGame, IndieStudio


SYNCED_AT = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
BEFORE = SYNCED_AT - timedelta(days=1)
AFTER = SYNCED_AT + timedelta(minutes=1)


def _stamp(model, when):
    model.skip_last_updated = True
    model.last_updated = when
    return model


def _mark_synced(model):
    # Assign a new dict; in-place edits of a fresh model's default dict are not tracked.
    model.last_synced = {'guidebook': json.dumps(str(SYNCED_AT)), 'data': {'guidebook': model.guidebook_data}}


def _guest(session, desc='Bio text'):
    tag = uuid.uuid4().hex[:8]
    group = _stamp(Group(name=f'Guest {tag}'), BEFORE)
    guest = _stamp(GuestGroup(group=group, group_type=c.GUEST), BEFORE)
    bio = _stamp(GuestBio(guest=guest, desc=desc), BEFORE)
    session.add_all([group, guest, bio])
    session.flush()
    return guest, bio


def _file(session, parent, model_name, flag, when, extension='png'):
    file = _stamp(File(fk_id=parent.id, fk_model=model_name, extension=extension, filename=f'{flag}.{extension}',
                       flags={flag: True}), when)
    session.add(file)
    session.flush()
    return file


def _game(session):
    studio = _stamp(IndieStudio(name=f'Studio {uuid.uuid4().hex[:8]}'), BEFORE)
    game = _stamp(IndieGame(studio=studio, title='Game', status=c.ACCEPTED), BEFORE)
    session.add_all([studio, game])
    session.flush()
    return game
