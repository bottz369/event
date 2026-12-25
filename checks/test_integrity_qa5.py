"""QA5 regressions. Only 2025 fixtures, local SQLite and mocked storage."""
import json

import pytest

from bot.image_delivery import handoff
from checks.test_artist_automation import database_mock, offline
from checks.test_artist_evidence import NAME, URL, PHOTO, evidence, mock_sources, saved_flow
from checks.test_delivery_qa3 import call, count, transport
from checks.test_preview_provenance import PAIR, png, verified
from checks.test_publication_qa4 import gallery
from checks.test_unknown_qa4 import page, GRANT
from services import artist_web as web, project_previews as pp
from services.artist_evidence import EvidencePage

BAN = f'{NAME}の集合アー写は本日より使用禁止です。'


def notice(text=BAN, tag='section', alt='お知らせ'):
    return page(f'<{tag}><img src="/mark.png" alt="{alt}"><p>{text}</p></{tag}>')


@pytest.mark.parametrize('tag', ['section', 'article', 'div', 'li', 'figure', 'header', 'td', 'dd'])
@pytest.mark.parametrize('alt', ['', 'お知らせ', 'ロゴ', '架空月組 集合アー写'])
def test_named_ban_overrides_neighbor_asset(tag, alt):
    assert EvidencePage(URL, notice(tag=tag, alt=alt)).image_reason(NAME, PHOTO, GRANT)


@pytest.mark.parametrize('text', [
    'この写真は利用禁止です。', '公演のフライヤーには載せないでください。',
    'Permission for this photograph has been revoked.', 'Press photos require prior approval.',
    '前売券の販売を中止いたしました。写真は利用禁止です。',
    'Press ticket sales have ended. Do not use the photo.',
])
def test_icon_does_not_hide_restrictions(text):
    assert EvidencePage(URL, notice(text)).image_reason(NAME, PHOTO, GRANT)


@pytest.mark.parametrize('text', ['前売券の販売を中止いたしました。', 'Press ticket sales have ended.'])
@pytest.mark.parametrize('tag', ['aside', 'section', 'div'])
def test_ticket_notice_excludes_only_ticket_clause(tag, text):
    html = page(f'<{tag}><p>{text}</p></{tag}>')
    assert not EvidencePage(URL, html).image_reason(NAME, PHOTO, GRANT)


def test_withdrawn_notice_prevents_registration(database_mock, monkeypatch):
    mock_sources(monkeypatch, evidence(), notice())
    _, settings, report, registered = saved_flow(database_mock, [NAME])
    assert registered == 0 and NAME not in settings['artist_photos']
    assert '確認保留　1組' in report


def test_recheck_at_delivery(database_mock, monkeypatch, verified, transport):
    settings, source = verified
    def put(file, path):
        transport[path] = file.getvalue()
        return path

    monkeypatch.setattr(database_mock, 'upload_image_to_supabase', put)
    staged = call(monkeypatch, 'flyer', settings)
    assert count(staged) == 2
    source['html'] = notice()
    assert not count(handoff(staged))


def test_recheck_at_gallery(gallery):
    pid, settings, source, _, saved = gallery
    source['html'] = notice()
    assert not pp.downloads(saved, pid, settings)


def edit(dbm, pid, field):
    with dbm.SessionLocal.begin() as db:
        if field == 'row':
            db.add(dbm.TimetableRow(project_id=pid, sort_order=0, artist_name='架空出演者', duration=20))
        else:
            setattr(db.get(dbm.TimetableProject, pid), field, '2025-02-18')


@pytest.mark.parametrize('field', ['event_date', 'row', 'subtitle', 'venue_name'])
@pytest.mark.parametrize('during', [False, True])
def test_project_content_drift(gallery, database_mock, monkeypatch, field, during):
    pid, settings, _, _, saved = gallery
    if during:
        read = web.requests.get

        def intercept(url, **kwargs):
            response = read(url, **kwargs)
            if url.endswith('/tt.png') and not intercept.done:
                intercept.done = True
                edit(database_mock, pid, field)
            return response
        intercept.done = False
        monkeypatch.setattr(web.requests, 'get', intercept)
    else:
        edit(database_mock, pid, field)
    assert pp.preview_card(saved, pid, settings) == dict(images={}, downloads={}, preview_status='held')


@pytest.mark.parametrize('fault', ['missing', 'changed', 'swapped'])
def test_first_object_changes_during_second_read(gallery, monkeypatch, fault):
    pid, settings, _, objects, saved = gallery
    keys = saved[pp.KEY]['originals']
    read = web.requests.get

    def intercept(url, **kwargs):
        response = read(url, **kwargs)
        if url.endswith('/tt.png'):
            if fault == 'missing':
                objects.pop(keys['grid'], None)
            else:
                objects[keys['grid']] = PAIR['tt'] if fault == 'swapped' else png('red')
        return response

    monkeypatch.setattr(web.requests, 'get', intercept)
    assert pp.preview_card(saved, pid, settings) == dict(images={}, downloads={}, preview_status='held')


def test_source_changed_during_unversioned_save(gallery, database_mock, monkeypatch):
    pid, settings, _, _, saved = gallery
    put = database_mock.upload_image_to_supabase

    def intercept(file, path):
        edit(database_mock, pid, 'row')
        return put(file, path)

    monkeypatch.setattr(database_mock, 'upload_image_to_supabase', intercept)
    with pytest.raises(pp.SourceChanged):
        pp.save(pid, PAIR, settings=settings)
    with database_mock.SessionLocal() as db:
        assert json.loads(db.get(database_mock.TimetableProject, pid).flyer_json)[pp.KEY] == saved[pp.KEY]


@pytest.mark.parametrize('notice_text', [
    '前売券の販売終了とともに写真の利用も終了します。',
    'Press ticket sales have ended. Permission for this photograph has been revoked.',
    '前売券の販売を中止いたしました。ただしこのアー写は印刷禁止です。',
])
def test_mixed_ticket_text_is_not_exempt(notice_text):
    assert EvidencePage(URL, notice(notice_text)).image_reason(NAME, PHOTO, GRANT)


@pytest.mark.parametrize('restriction', [
    'The permission above has been withdrawn.', 'フライヤーへの掲載は一切認めません。',
])
def test_unclear_scope_after_logo(restriction):
    html = page(f'<figure><img src="/logo.png" alt="ロゴ"></figure><h2>ロゴ</h2><p>{restriction}</p>')
    assert EvidencePage(URL, html).image_reason(NAME, PHOTO, GRANT)


def test_separate_photo_only_for_matching_label():
    label = '<figure><img src="/second.png" alt="別カットＢ"><figcaption>このBカットは加工禁止です。</figcaption></figure>'
    assert not EvidencePage(URL, page(label)).image_reason(NAME, PHOTO, GRANT)
    assert EvidencePage(URL, page(label.replace('このB', 'このA'))).image_reason(NAME, PHOTO, GRANT)


def test_missing_source_stamp_fails_even_if_checksum_matches(gallery, database_mock):
    pid, settings, _, _, saved = gallery
    payload = saved[pp.KEY]
    del payload['project_source']
    del payload['checksum']
    payload['checksum'] = pp._digest(payload)
    with database_mock.SessionLocal.begin() as db:
        db.get(database_mock.TimetableProject, pid).flyer_json = json.dumps(saved)
    assert pp.preview_card(saved, pid, settings) == dict(images={}, downloads={}, preview_status='held')


def test_missing_row_table_is_not_an_empty_roster(gallery, database_mock, monkeypatch):
    from sqlalchemy.orm import Session

    pid, settings, _, _, saved = gallery
    query = Session.query

    def unavailable(session, *models, **kwargs):
        if models == (database_mock.TimetableRow,):
            raise RuntimeError('synthetic roster outage')
        return query(session, *models, **kwargs)

    monkeypatch.setattr(Session, 'query', unavailable)
    assert pp.preview_card(saved, pid, settings) == dict(images={}, downloads={}, preview_status='held')
    with pytest.raises(RuntimeError, match='synthetic roster outage'):
        pp.delivery_source(pid)


@pytest.mark.parametrize('route', ['flyer', 'draft', 'chat', 'wizard'])
def test_outgoing_first_object_changes_while_verifying_last(monkeypatch, database_mock, transport, route):
    def put(file, path):
        transport[path] = file.getvalue()
        return path

    monkeypatch.setattr(database_mock, 'upload_image_to_supabase', put)
    staged = call(monkeypatch, route, {})
    assert count(staged) == 2
    read = web.requests.get
    paths = list(transport)
    assert len(paths) == 4

    def intercept(url, **kwargs):
        response = read(url, **kwargs)
        if url.endswith(paths[-1]):
            transport.pop(paths[0], None)
        return response

    monkeypatch.setattr(web.requests, 'get', intercept)
    assert not count(handoff(staged))


@pytest.mark.parametrize('label', ['集合アー写', 'ロゴ', 'お知らせ用集合アー写', '公式宣材写真'])
@pytest.mark.parametrize('restriction', ['Permission has been withdrawn.', 'フライヤーへの掲載は一切認めません。'])
def test_notice_with_a_generic_alt_has_no_independent_owner(label, restriction):
    assert EvidencePage(URL, notice(restriction, alt=label)).image_reason(NAME, PHOTO, GRANT)


def test_decorative_graphic_cannot_own_a_withdrawal():
    snippet = '<aside><img src="/stamp.png" role="presentation" alt="架空月組 宣材写真"><p>利用を禁止します。</p></aside>'
    assert EvidencePage(URL, page(snippet)).image_reason(NAME, PHOTO, GRANT)
