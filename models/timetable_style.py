"""Optional timetable typography/layout settings; absent values preserve legacy output."""
import re

DEFAULTS = dict(column_width=100, column_gap=120, custom_widths=False,
                time_width=20, goods_width=30, artist_font=100, time_font=100, goods_font=100,
                photo_cover=False, blank_goods=False, goods_prefix='', venue_sections=[], photo_tint='',
                photo_overlay_color=None,photo_overlay_opacity=170)
LIMITS = dict(column_width=(60,140), column_gap=(0,480), time_width=(10,35),
              goods_width=(15,45), artist_font=(50,180), time_font=(50,180), goods_font=(50,180),
              photo_overlay_opacity=(0,255))


def _photo_overlay(source):
    color=source.get('photo_overlay_color')
    if not isinstance(color,str) or not re.fullmatch(r'#[0-9a-fA-F]{6}',color):return {}
    try:opacity=max(0,min(255,int(source.get('photo_overlay_opacity',170))))
    except (TypeError,ValueError,OverflowError):opacity=170
    return dict(photo_overlay_color=color,photo_overlay_opacity=opacity)


def normalize_style(value=None):
    source = value if isinstance(value, dict) else {}
    result = dict(DEFAULTS)
    for key, (low, high) in LIMITS.items():
        try:
            result[key] = max(low, min(high, int(source.get(key, DEFAULTS[key]))))
        except (TypeError, ValueError, OverflowError):
            pass
    result['custom_widths'] = source.get('custom_widths') is True
    result['photo_cover'] = source.get('photo_cover') is True
    tint = source.get('photo_tint', '')
    result['photo_tint'] = tint if isinstance(tint, str) and re.fullmatch(r'#[0-9a-fA-F]{6}', tint) else ''
    result.update(_photo_overlay(source))
    result['blank_goods'] = source.get('blank_goods') is True
    prefix = source.get('goods_prefix', '')
    result['goods_prefix'] = prefix.strip()[:40] if isinstance(prefix, str) else ''
    result['venue_sections'] = []
    sections = source.get('venue_sections')
    if isinstance(sections, list):
        seen = set()
        for section in sections[:8]:
            if not isinstance(section, dict):
                continue
            start, label, color = (section.get(k) for k in ('from_time', 'label', 'color'))
            if (not isinstance(start, str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', start)
                    or start in seen or not isinstance(label, str) or not label.strip()
                    or not isinstance(color, str) or not re.fullmatch(r'#[0-9a-fA-F]{6}', color)):
                continue
            seen.add(start)
            result['venue_sections'].append(dict(from_time=start, label=label.strip()[:120], color=color,**_photo_overlay(section)))
            overlay = section.get('overlay_color')
            if isinstance(overlay, str) and re.fullmatch(r'#[0-9a-fA-F]{6}', overlay):
                result['venue_sections'][-1]['overlay_color'] = overlay
        result['venue_sections'].sort(key=lambda s: s['from_time'])
    return result
