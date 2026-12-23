"""Label performance venues without changing performance or merchandise times."""
import math
import re
from PIL import Image, ImageDraw


def group_rows(rows, sections):
    groups = [[] for _ in sections]
    current = 0
    for row in rows:
        match = re.match(r'^\s*((?:[01]\d|2[0-3]):[0-5]\d)', str(row[0]))
        if match:
            start = match.group(1)
            current = max((i for i, s in enumerate(sections) if s['from_time'] <= start), default=0)
        groups[current].append(row)
    return [(section, group) for section, group in zip(sections, groups) if group]


def render(rows, font_path, columns, failures, height, style):
    from logic_timetable import generate_timetable_image, get_font
    groups = group_rows(rows, style['venue_sections'])
    columns = 2 if len(rows) >= 24 else columns
    slots = [max(1, math.ceil(len(group) / columns)) for _, group in groups]
    header_height = max(56, round(height * .0467))
    gap = max(12, round(height * .0133)) if len(groups) > 1 else 0
    available = height - len(groups) * header_height - (len(groups) - 1) * gap
    if available < sum(slots) * 10:
        raise ValueError('会場ごとの見出しと出演行を収める高さが足りません。')
    ordinary_style = {**style, 'venue_sections': []}
    bodies = []
    used = 0
    for i, ((section, group), count) in enumerate(zip(groups, slots)):
        body_height = round(available * count / sum(slots)) if i < len(groups) - 1 else available - used
        used += body_height
        body_style={**ordinary_style, 'photo_tint': section.get('overlay_color', style.get('photo_tint',''))}
        if section.get('photo_overlay_color'):
            body_style.update(photo_overlay_color=section['photo_overlay_color'],photo_overlay_opacity=section['photo_overlay_opacity'])
        elif section.get('overlay_color'):
            body_style['photo_overlay_color']=None
        body = generate_timetable_image(group, font_path=font_path, columns=columns,
            failures=failures, canvas_height=body_height,style=body_style)
        # The stripe stays before the native renderer's time-text inset (20px).
        draw = ImageDraw.Draw(body)
        slot_height = body_height / count
        column_width = body.width if columns == 1 else (body.width - style['column_gap']) // 2
        half = math.ceil(len(group) / columns)
        for index in range(len(group)):
            col, row = divmod(index, half)
            x = col * (column_width + (style['column_gap'] if columns == 2 else 0))
            top = round(row * slot_height + 6)
            bottom = round((row + 1) * slot_height - 6)
            draw.rectangle((x, top, x + 14, bottom), fill=section['color'])
        bodies.append((section, body))
    out = Image.new('RGBA', (bodies[0][1].width, height))
    draw = ImageDraw.Draw(out)
    y = 0
    for section, body in bodies:
        draw.rectangle((0, y, out.width - 1, y + header_height - 1), fill=section['color'])
        size = round(header_height * .64)
        font = get_font(font_path, size)
        while size > 12 and draw.textbbox((0, 0), section['label'], font=font)[2] > out.width - 80:
            size -= 1
            font = get_font(font_path, size)
        draw.text((out.width / 2, y + header_height / 2), section['label'], font=font,
                  fill='#09131F', anchor='mm')
        out.alpha_composite(body.convert('RGBA'), (0, y + header_height))
        y += header_height + body.height + gap
    return out
