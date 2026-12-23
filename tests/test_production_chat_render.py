"""Pixel-level checks of native conversational re-renders, without paid generation."""
import io
from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image,ImageChops

from test_production_templates import render_sources,project,recipe
from test_production_chat import op
from services import production_service as production,production_edits


def test_fine_edit_preserves_pixels_outside_the_requested_venue(render_sources):
    draft,rows=project(12)
    before=production.render_package(draft,rows,template=recipe())
    same=production.render_package(before['draft'],before['rows'],logo=before['logo'],preserve_layout=True)
    assert same['images']==before['images']
    edited,rows,_=production_edits.apply(before['draft'],rows,[op('field',key='venue_name',value='代々木公園 野外ステージ')])
    after=production.render_package(edited,rows,logo=before['logo'],preserve_layout=True,anchors=before['metadata']['grid'])
    for variant in ('grid','tt'):
        a=Image.open(io.BytesIO(before['images'][variant])).convert('RGB')
        b=Image.open(io.BytesIO(after['images'][variant])).convert('RGB')
        box=ImageChops.difference(a,b).getbbox()
        assert box is not None
        allowed=before['metadata'][variant]['bounds']['venue']+after['metadata'][variant]['bounds']['venue']
        assert min(r['top'] for r in allowed)-2<=box[1]<box[3]<=max(r['bottom'] for r in allowed)+2
        assert after['draft'].subtitle==before['draft'].subtitle


def test_registered_artist_override_is_used_by_timetable_prefetch(monkeypatch):
    import logic_timetable as tt
    import database
    from services.project_media import context
    original=SimpleNamespace(id=1,name='A',image_filename='old.jpg')
    db=Mock();db.query.return_value.filter.return_value.first.return_value=original
    monkeypatch.setattr(database,'get_image_url',lambda filename:'https://example.com/'+filename)
    fetch=Mock(return_value=Image.new('RGBA',(100,50),'red'))
    monkeypatch.setattr(tt,'_load_and_fit_tt',fetch)
    path='line_media/'+'a'*64+'.png'
    with context({'A':path}):
        result=tt._prefetch_tt_images([['10:00 - 10:20','A','','']],db,target_size=(100,50),photo_cover=True)
    assert result['A'] is not None and path in fetch.call_args.args[0]
    assert original.image_filename=='old.jpg'
