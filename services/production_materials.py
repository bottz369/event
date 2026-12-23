"""Bounded public Dropbox/GigaFile imports. No credentials, arbitrary hosts or disk."""
import io
import re
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode, unquote, urljoin
import zipfile

import requests

MAX_DOWNLOAD = 64 * 1024 * 1024
MAX_EXPANDED = 160 * 1024 * 1024


def _allowed(url):
    parsed = urlsplit(url)
    host = (parsed.hostname or '').lower()
    if parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port not in (None, 443):
        return False
    return host in ('www.dropbox.com','dropbox.com','dl.dropboxusercontent.com') or host.endswith('.dropboxusercontent.com') or bool(re.fullmatch(r'\d{1,3}\.gigafile\.nu', host))


def download(url):
    if not _allowed(url):
        raise ValueError('素材リンクは公開Dropboxまたはギガファイル便のHTTPSリンクで送ってください。')
    parsed = urlsplit(url)
    filename = unquote(parsed.path.rsplit('/',1)[-1])[:200]
    if 'dropbox' in parsed.hostname:
        query = dict(parse_qsl(parsed.query));query['dl']='1'
        url = urlunsplit((parsed.scheme,parsed.netloc,parsed.path,urlencode(query),''))
    elif re.fullmatch(r'/\d+-[a-f0-9]{20,64}', parsed.path):
        file_id = parsed.path.split('-',1)[1]
        url = f'https://{parsed.hostname}/download.php?' + urlencode({'file':file_id})
        filename = 'materials.zip'
    try:
        for _ in range(6):
            if not _allowed(url):
                raise ValueError('素材リンクの転送先に対応していません。LINEへ直接添付してください。')
            with requests.get(url,stream=True,allow_redirects=False,timeout=(10,45)) as response:
                if response.status_code in (301,302,303,307,308):
                    url = urljoin(url,response.headers.get('Location',''))
                    continue
                response.raise_for_status()
                if int(response.headers.get('Content-Length','0')) > MAX_DOWNLOAD:
                    raise ValueError('共有素材は64MB以下で送ってください。')
                data=bytearray()
                for chunk in response.iter_content(65536):
                    data.extend(chunk)
                    if len(data)>MAX_DOWNLOAD:
                        raise ValueError('共有素材は64MB以下で送ってください。')
                return files(bytes(data),filename)
        raise ValueError('素材リンクの転送回数が多いため止めました。LINEへ直接添付してください。')
    except requests.RequestException as exc:
        raise ValueError('素材リンクを取得できません。公開期限を確認するか、LINEへ直接添付してください。') from exc


def files(data, filename):
    if filename.lower().endswith(('.xlsx','.pdf','.csv')) or data.startswith(b'%PDF'):
        return [(filename if not data.startswith(b'%PDF') else 'timetable.pdf',data)]
    if not zipfile.is_zipfile(io.BytesIO(data)):
        return [(filename,data)]
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if 'xl/workbook.xml' in archive.namelist():
            return [('timetable.xlsx',data)]
        infos=[i for i in archive.infolist() if not i.is_dir() and '__MACOSX' not in i.filename and not i.filename.rsplit('/',1)[-1].startswith('.')]
        if len(infos)>100 or sum(i.file_size for i in infos)>MAX_EXPANDED:
            raise ValueError('ZIPは100ファイル・展開後160MB以下で送ってください。')
        result=[]
        for info in infos:
            if info.flag_bits & 1 or info.file_size>20*1024*1024 or '..' in info.filename.split('/'):
                raise ValueError('暗号化ZIP・20MB超の個別ファイル・不正なパスには対応していません。')
            name=info.filename.rsplit('/',1)[-1]
            if name.lower().endswith(('.jpg','.jpeg','.png','.webp','.pdf','.xlsx','.csv')):
                result.append((name,archive.read(info)))
        if not result:
            raise ValueError('ZIPに対応する画像・PDF・Excel・CSVがありません。')
        return result


def artist_for_filename(filename, names):
    from services.production_intake import normalized
    stem = normalized(filename.rsplit('.',1)[0])
    stem = re.sub(r'^\d+[-_]', '', stem)
    matches=[name for name in names if normalized(name)==stem or (len(normalized(name))>=4 and normalized(name) in stem)]
    return matches[0] if len(matches)==1 else None


def image_bytes(data):
    """Downsample real promotional originals (up to 40 MP) before composition.

    The studio's 8 MP input guard is for image editing, not promotional originals.
    The existing production loader performs JPEG draft decoding before allocation.
    """
    from services.production_service import open_background
    from services.image_studio import png
    return png(open_background(data))
