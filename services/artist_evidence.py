"""Deterministic, scoped checks of public artist names and photo permissions."""
import json
import re
import unicodedata
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

VERSION = 3
IDENTITY_HOLD = '名称の一致を確認できません（類似名称・別グループの可能性）'
AMBIGUOUS_HOLD = '同名の別グループの可能性があるため、同一性の確認が必要です'
PHOTO_HOLD = '公式アー写と対象グループの一致を確認できません'
RIGHTS_HOLD = '公式アー写の告知利用条件を確認できません'


def compact(value):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(value or '')))


def key(value):
    return compact(value).casefold()


PHOTO = r'(?:集合(?:アー写|写真)|グループ写真|宣材写真|アーティスト写真|アー写|publicityphoto|groupphoto|artistphoto|pressphoto)'
OTHER = r'(?:ロゴ|logo|ジャケット(?:写真)?|カバーアート|ライブ写真|ステージ写真|メンバー(?:個人)?写真|個人写真|ソロ写真)'
OLD = (r'(?:旧(?:体制|グループ|メンバー|編成|名|称)|前(?:体制|メンバー)|元メンバー|過去の|卒業前|'
       r'解散|活動終了|アーカイブ|archive|(?:old|former)[_-]?(?:name|members?|lineup))')
RELATIVE = r'(?:(?:派生|姉妹|兄弟)(?:グループ|ユニット)|サブユニット|メンバー個人|ソロ名義)'
OFFICIAL = r'(?:公式(?:web)?(?:サイト|ホームページ|hp|website)?|オフィシャル(?:サイト|ホームページ)?|official(?:web)?(?:site|website|homepage)?)'
UNOFFICIAL = r'非公式|非オフィシャル|unofficial|ファンサイト|まとめ|wiki'
VOID = {'area','base','br','col','embed','hr','img','input','link','meta','param','source','track','wbr'}
HEADINGS = {'h1','h2','h3','h4','h5','h6'}
SCOPES = {'figure','section','article','li','td','dd','div','header','footer','aside','nav','main'}
BLOCKS = SCOPES | HEADINGS | {'p','body','figcaption','dt','blockquote','tr','th','address','pre'}
PAGE_WIDE = r'(?:本|当|この)ページ(?:の|内の|に掲載された)'
GLOBAL_TERMS = (r'全(?:ての)?(?:素材|写真|画像)|(?:写真|画像|素材)(?:の)?(?:利用|使用)規約|'
                + PAGE_WIDE)
PHOTO_SECTION = (r'(?:現(?:在|行|体制|メンバー)|新体制|最新|公式|集合|グループ|アーティスト|所属|写真|画像|'
                 r'宣材|アー写|素材|プレス|配布|公開|ダウンロード|プロフィール|メディア|関係者|'
                 r'ご利用|利用|使用|規約|について|の|用|案内|press|kit|media|photo|profile|download|'
                 r'[0-9年月日・:/_-])+')
PURPOSE = r'(?:(?:公演|イベント)(?:の)?(?:告知|宣伝|広報|販促)?|告知|広報|宣伝|販促)(?:用|目的)?(?:に(?:は)?|で(?:は)?|として)?'
ALLOW = (r'(?:(?:ご)?(?:使用|利用)(?:可(?:能)?(?:です)?|できます|いただけます|ください)|'
         r'(?:ご)?自由に(?:使用|利用)(?:できます|可能です)?|(?:ご自由に)?お使いください)')


def image_query_allowed(url):
    """Only a literal version number on a direct image URL. Keep it in the identity."""
    if not isinstance(url, str) or '#' in url:
        return False
    if '?' not in url:
        return True
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return bool(re.search(r'\.(?:jpe?g|png|webp)$', parsed.path, re.I)
                and re.fullmatch(r'v=[0-9]{1,10}', url.split('?', 1)[1]))


def _strings(value):
    return [s for s in (value if isinstance(value, list) else [value]) if isinstance(s, str) and s]


def category_kinds(quote):
    return {kind for kind, pattern in (
        ("girls", r"(?:女性|女子|ガールズ)(?:アイドル|グループ|ユニット)|ガールズバンド"),
        ("mens", r"(?:男性|男子|メンズ|ボーイズ)(?:アイドル|グループ|ユニット)"),
    ) if re.search(pattern, quote)}


@dataclass(eq=False)
class Node:
    tag: str
    attrs: dict = field(default_factory=dict)
    parent: object = None
    children: list = field(default_factory=list)
    order: int = 0
    headings: tuple = ()


@dataclass(frozen=True)
class Block:
    node: Node
    text: str
    headings: tuple


class EvidencePage(HTMLParser):
    def __init__(self, url, html):
        super().__init__(convert_charrefs=True)
        self.url, self.root = url, Node('root')
        self.stack, self.nodes, self._texts = [self.root], [], {}
        self.feed(html)
        self.close()
        titles=[n for n in self.nodes if n.tag=='title' and not any(
            p.tag in {'svg','math','script','template'} for p in self.ancestors(n))]
        document_titles=[n for n in titles if any(p.tag=='head' for p in self.ancestors(n))]
        self.title=self.raw((document_titles or titles)[0]) if titles else ''
        self.text = compact(self.raw(self.root))
        self.links, self.images, self._assets = {}, {}, {}
        for node in self.nodes:
            if not self.visible(node): continue
            attr = 'src' if node.tag == 'img' else 'href' if node.tag == 'a' else None
            if attr and node.attrs.get(attr):
                url = urljoin(self.url, node.attrs[attr])
                labels = [node.attrs.get('alt', ''), node.attrs.get('title', '')]
                self.links[url] = compact(' '.join(filter(None, labels)))
                if node.tag == 'img' or re.search(r'\.(?:jpg|jpeg|png|webp)$',urlsplit(url).path,re.I):
                    self.images.setdefault(url, []).append(node)
                    for ancestor in self.ancestors(node):
                        self._assets.setdefault(ancestor, set()).add(url)
        self.blocks = []
        self._index_content(self.root, ())
        self.groups = self._groups()
        self.primary = self._primary_names()
        self._profiles = [g for g in self.groups if key(g.get('name')) in self.primary]
        self._aliases = self._current_names()
        self._ids = self._profile_urls('@id') or self._profile_urls('url')
        self._agencies = self._affiliations()
        self._kinds = self._categories() if self._aliases else set()
        self._conflict = len(self._ids) > 1 or len(self._kinds) > 1

    def handle_starttag(self, tag, attrs):
        if len(self.nodes) >= 25000 or len(self.stack) >= 128:
            raise ValueError('page too complex')
        node = Node(tag, dict(attrs), self.stack[-1])
        node.order = len(self.nodes)
        self.stack[-1].children.append(node)
        self.nodes.append(node)
        if tag not in VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack)-1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        self.stack[-1].children.append(data)

    def raw(self, node, scripts=False):
        if node.tag in {'script','style','noscript','template','head'} and not scripts:
            return ''
        if not scripts and not self.visible(node): return ''
        cache = (node, scripts)
        if cache not in self._texts:
            self._texts[cache] = ' '.join(self.raw(c, scripts) if isinstance(c, Node) else c for c in node.children)
        return self._texts[cache]

    def visible(self, node):
        for current in self.ancestors(node):
            attrs=current.attrs
            if current.tag in {'script','style','noscript','template'}: return False
            if 'hidden' in attrs or key(attrs.get('aria-hidden'))=='true': return False
            if re.search(r'display:none|visibility:hidden',key(attrs.get('style',''))): return False
        return True

    @staticmethod
    def ancestors(node):
        while node is not None:
            yield node
            node = node.parent

    def _index_content(self, node, headings):
        """Keep inline text together, without flattening neighboring cards or headings."""
        pending = []

        def flush():
            value = key(''.join(pending))
            if value:
                self.blocks.append(Block(node, value, headings))
            pending.clear()

        def visit(parent):
            nonlocal headings
            for child in parent.children:
                if isinstance(child, str):
                    pending.append(child)
                    continue
                if not self.visible(child) or child.tag in {'head','title','svg','math'}:
                    continue
                if child.tag in BLOCKS:
                    flush()
                    if child.tag in HEADINGS:
                        headings = tuple(h for h in headings if h.tag < child.tag) + (child,)
                    child.headings = headings
                    nested = self._index_content(child, headings)
                    if child.tag == 'header' or (child.tag == 'div' and child not in self._assets
                            and nested and key(self.raw(child)) == key(self.raw(nested[-1]))):
                        headings = nested
                else:
                    child.headings = headings
                    visit(child)

        visit(node)
        flush()
        return headings

    def _primary_names(self):
        title = key(self.title)
        if re.search(UNOFFICIAL+'|'+OLD, title):
            return set()
        names = set()
        for part in re.split(r'[|｜]|\s[-–—]\s', self.title):
            match = re.fullmatch(r'(.+?)'+OFFICIAL, key(part))
            if match:
                name = match[1]
                # 「の」 may be the last kana of the name. Only an independent
                # subject on the page can disambiguate the possessive particle.
                if name.endswith('の') and len(name) > 1:
                    choices = {name, name[:-1]}
                    stated = {key(g.get('name')) for g in self.groups}
                    stated.update(b.text for b in self.blocks if b.node.tag == 'h1')
                    stated.update(n for n in choices if any(
                        b.text.startswith((n+'は', n+'とは')) for b in self.blocks))
                    if choices <= stated:
                        return set()
                    if name[:-1] in stated:
                        name = name[:-1]
                names.add(name)
        # A management profile must explicitly name the act in its own title and H1.
        if not names or all(re.search(r'agency|management|production|事務所', n) for n in names):
            if re.search(OFFICIAL, title):
                leading = key(re.split(r'[|｜]', self.title)[0])
                if any(b.text == leading for b in self.blocks if b.node.tag == 'h1'):
                    return {leading}
        return names

    def _groups(self):
        groups = []

        def walk(value):
            if isinstance(value, list):
                for x in value:
                    walk(x)
            elif isinstance(value, dict):
                if 'MusicGroup' in _strings(value.get('@type')):
                    groups.append(value)
                for k, x in value.items():
                    if k != '@context' and isinstance(x, (dict, list)):
                        walk(x)

        for node in self.nodes:
            if node.tag == 'script' and key(node.attrs.get('type')) == 'application/ld+json':
                try:
                    raw = self.raw(node, scripts=True)
                    if len(raw) <= 100000:
                        walk(json.loads(raw))
                except (ValueError, TypeError, RecursionError):
                    continue
        return groups

    def _current_names(self):
        if len(self.primary) != 1 or re.search(
                r'同名.{0,20}(?:別グループ|複数のグループ|グループが存在)', self.text):
            return set()
        primary, = self.primary
        declared = {key(s) for group in self._profiles for s in _strings(group.get('alternateName'))}
        for block in self.blocks:
            match = re.fullmatch(re.escape(primary) + r'(?:の)?(?:別表記|英語表記|英字表記|英文名)'
                                 r'(?:は|:|=)([^。]{1,100}?)(?:です)?。?', block.text)
            if match and not self._old_context(block.node, block.headings):
                declared.add(match[1].strip('「」『』"'))
        # A second group's name or alias is not unique, even on the same agency page.
        for group in self.groups:
            if key(group.get('name')) not in self.primary:
                declared.discard(key(group.get('name')))
                declared.difference_update(key(s) for s in _strings(group.get('alternateName')))
        if len(declared) > 100:
            return set()
        return self.primary | {s for s in declared if s and len(s) <= 100 and not self._historical_alias(s)}

    def names_for(self, name):
        return set(self._aliases) if key(name) in self._aliases else set()

    def _historical_alias(self, alias):
        escaped = re.escape(alias)
        for block in self.blocks:
            if alias not in block.text:
                continue
            if re.search(OLD, block.text) or self._old_context(block.node, block.headings):
                return True
            if (re.search(RELATIVE+r'.{0,12}'+escaped+r'(?:[。、「」『』]|です|$)', block.text)
                    or re.search(escaped+r'(?:は|とは).{0,60}'+RELATIVE, block.text)):
                return True
        return False

    def _old_context(self, node, headings):
        if any(re.search(OLD+'|'+RELATIVE, key(self.raw(h))) for h in headings):
            return True
        return any(re.search(OLD+'|'+RELATIVE, key(n.attrs.get(attr)))
                   for n in self.ancestors(node)
                   for attr in ('aria-label', 'title', 'class', 'id') if n.attrs.get(attr))

    def _photo_headings_match(self, headings):
        """An unexplained artist heading must not override an exact image label."""
        for heading in headings:
            title = key(self.raw(heading))
            if not title or re.fullmatch(PHOTO_SECTION, title):
                continue
            if not any(re.fullmatch(re.escape(alias)+r'(?:'+OFFICIAL+'|'+PHOTO_SECTION+r')?', title)
                       for alias in self._aliases):
                return False
        return True

    def identifies(self, name):
        return bool(self.names_for(name))

    def _profile_urls(self, *fields):
        return {urljoin(self.url, value) for group in self._profiles
                for field in fields for value in _strings(group.get(field))}

    def _affiliations(self):
        agencies = set()
        for group in self._profiles:
            for field in ('memberOf', 'parentOrganization', 'affiliation', 'management', 'agency'):
                values = group.get(field, [])
                for value in values if isinstance(values, list) else [values]:
                    if isinstance(value, dict):
                        value = value.get('@id') or value.get('name') or value.get('url')
                    if isinstance(value, str) and value:
                        agencies.add(key(value))
        label = r'(?:所属(?:事務所|先)?|事務所|マネジメント)'
        for index, block in enumerate(self.blocks):
            match = re.fullmatch(label+r'(?::|は)([^。]{1,100}?)(?:です)?。?', block.text)
            if match:
                agencies.add(match[1])
            if (block.node.tag == 'dd' and index and self.blocks[index-1].node.tag == 'dt'
                    and re.fullmatch(label, self.blocks[index-1].text) and len(block.text) <= 100):
                agencies.add(block.text)
        return agencies

    def _categories(self):
        primary, = self.primary
        return {kind for block in self.blocks for kind in category_kinds(block.text)
                if self.category_subject(primary, block.text)
                and not self._old_context(block.node, block.headings)}

    def identity_signature(self):
        """Stable public identity fields for comparison across independent fetches."""
        return {
            'primary': sorted(self.primary),
            'ids': sorted(self._ids),
            'affiliations': sorted(self._agencies),
        }

    def related(self, other):
        """Require a direct identity link. Contradictions override any endorsement."""
        if not self._aliases.intersection(other._aliases):
            return False
        if len(self._ids | other._ids) > 1 or len(self._kinds | other._kinds) > 1:
            return False
        left, right = self._agencies, other._agencies
        if left and right and left != right:
            return False
        if self.url == other.url:
            return True
        if self._ids & other._ids:
            return True
        if self._profile_urls('url', 'sameAs') & other._profile_urls('url', 'sameAs'):
            return True

        def endorses(page, target):
            if target.url in page._profile_urls('sameAs', 'url', '@id'):
                return True
            return any(n.tag == 'a' and page.visible(n)
                       and 'me' in (n.attrs.get('rel') or '').lower().split()
                       and urljoin(page.url, n.attrs.get('href') or '') == target.url
                       for n in page.nodes)

        return endorses(self, other) or endorses(other, self)

    def category_subject(self, name, quote):
        for alias in self.names_for(name):
            if re.match(r'^[「『【\[]?'+re.escape(alias)+r'[」』】\]]?(?:は|とは|:)', key(quote)):
                return True
        return False

    def category_context(self, name, quote):
        needle = key(quote)
        if self._conflict or not needle or not self.category_subject(name, needle):
            return False
        blocks = [b for b in self.blocks if needle in b.text]
        for block in blocks:
            if (len(block.text) > 1000 or self._old_context(block.node, block.headings)
                    or not self.category_subject(name, block.text)
                    or category_kinds(block.text) != category_kinds(needle)
                    or re.search(OLD+'|'+RELATIVE+r'|男女混合|男女混成|男女ユニット|男女グループ|'
                                 r'ではありません|ではない|かつて|以前は|でした', block.text)):
                return False
        return bool(blocks)

    def photo_label(self, name, node):
        aliases = self.names_for(name)
        labels = [key(node.attrs[attr]) for attr in ('alt', 'title') if node.attrs.get(attr)]
        if node.tag == 'a' and self.raw(node).strip():
            labels.append(key(self.raw(node)))
        if (not aliases or not labels or self._old_context(node, node.headings)
                or not self._photo_headings_match(node.headings)):
            return False
        found = False
        for label in labels:
            # Only known description tokens may surround a complete act name.
            token = PHOTO + r'(?:\(集合(?:写真)?\))?'
            matched = any(
                re.fullmatch(r'(?:公式|最新の|現在の)?'+re.escape(alias)+r'[:・_/-]?(?:公式)?'+token, label)
                or re.fullmatch(token+r'[:・_/-]?'+re.escape(alias), label)
                for alias in aliases)
            if re.search('|'.join((PHOTO, OTHER, OLD, RELATIVE)), label) and not matched:
                return False
            found |= matched
        return found

    def image_reason(self, name, url, quote):
        if not self.identifies(name):
            return IDENTITY_HOLD
        if self._conflict:
            return AMBIGUOUS_HOLD
        nodes = self.images.get(url, [])
        if (not nodes or not image_query_allowed(url) or '?' in self.url
                or urlsplit(self.url).hostname != urlsplit(url).hostname
                or any(not self.photo_label(name, n) for n in nodes)):
            return PHOTO_HOLD
        grant = key(quote)
        if not grant.strip('。;!?') or len(grant) > 250:
            return RIGHTS_HOLD
        blocks = [b for b in self.blocks if grant in b.text]
        for image in nodes:
            reason = self._context_reason(name, image)
            if reason:
                return reason
            if not any(self._permission_applies(name, image, block, grant) for block in blocks):
                return RIGHTS_HOLD
        return ''

    def _card(self, node):
        return next((p for p in self.ancestors(node) if p.tag in SCOPES), self.root)

    def _context_reason(self, name, image):
        """Local descriptions determine the lineup. Terms can govern the whole page."""
        parents = set(self.ancestors(image))
        card = self._card(image)
        if any(restricted(n.attrs[attr]) for n in parents
               for attr in ('aria-label', 'title') if n.attrs.get(attr)):
            return RIGHTS_HOLD
        for block in self.blocks:
            # A restriction attached to another asset does not transfer. A separate
            # terms section without an asset can still restrict all photographs.
            owner = next((p for p in self.ancestors(block.node) if p in self._assets), None)
            headings = ''.join(key(self.raw(h)) for h in block.headings)
            if owner not in parents and not re.search(GLOBAL_TERMS, headings+block.text):
                continue
            local = card in self.ancestors(block.node)
            if (owner in parents and block.headings == image.headings and
                    (re.search(OLD, block.text) or local and re.search(RELATIVE, block.text))):
                return PHOTO_HOLD
            if local and block.node.tag == 'figcaption':
                subject = re.match(r'(.{1,120}?の(?:'+PHOTO+r'|写真))(?:です)?(?:。|$)', block.text)
                if subject and not self._material_matches(name, subject[1], image, block):
                    return PHOTO_HOLD
            for clause in _clauses(block.text):
                if not clause or _other_only(clause):
                    continue
                if _other_only(headings) and not _mentions_photos(clause):
                    continue
                if (not local and re.search(r'チケット|入場|物販|公演の予約', headings+clause)
                        and not _mentions_photos(headings+clause)):
                    continue
                if restricted(clause):
                    return RIGHTS_HOLD
        return ''

    def _permission_applies(self, name, image, block, grant):
        # The quote locates a sentence. Parse the entire visible sentence, including
        # anything before or after a model-selected substring and across inline tags.
        for sentence in _clauses(block.text):
            if not sentence or not (grant.strip('。;!?') in sentence or sentence in grant):
                continue
            match = PERMISSION.fullmatch(sentence.replace('、', ''))
            if not match:
                continue
            subject, target = match.groups()
            if subject and target:
                continue
            material = subject or target or ''
            page_wide = bool(re.fullmatch(PAGE_WIDE+PHOTO, material))
            if material and not page_wide:
                if not self._material_matches(name, material, image, block):
                    continue
            if self._old_context(block.node, block.headings):
                continue
            source, destination = self._card(block.node), self._card(image)
            # A text-only wrapper inside the image's card is still a local caption.
            while (source.tag == 'div' and source not in self._assets
                   and key(self.raw(source)) == block.text):
                source = self._card(source.parent)
            if source is not destination:
                if not page_wide or (source in self._assets and source not in self.ancestors(image)):
                    continue
            if not page_wide:
                if image.headings != block.headings:
                    continue
                # A named grant still cannot disambiguate two photos of one act.
                if len(self._assets[destination]) != 1:
                    continue
            if not self._photo_headings_match(block.headings):
                continue
            return True
        return False

    def _material_matches(self, name, material, image, block):
        match = re.fullmatch(r'(.*?)('+PHOTO+r'|写真)', material)
        if not match:
            return False
        prefix = match[1]
        if any(prefix in (n, n+'の') for n in self.names_for(name)):
            return True
        if prefix in {'以下の','下記の','下の'}:
            return block.node.order < image.order
        if prefix in {'上記の','上の','以上の'}:
            return block.node.order > image.order
        return bool(re.fullmatch(
            r'(?:この|こちらの|当|公式|最新の|掲載の|配布用の|(?:当|本)(?:グループ|アーティスト)の|ロゴ(?:と|及び))?',
            prefix))


PERMISSION = re.compile(r'(?:(.{1,140}?)(?:は|を|:|について))?'+PURPOSE+r'(?:(.{1,140}?)を)?'+ALLOW)


def _mentions_photos(text):
    return bool(re.search(PHOTO+r'|写真|画像|全(?:ての)?素材', re.sub(OTHER, '', text)))


def _other_only(text):
    return bool(re.search(OTHER, text)) and not _mentions_photos(text)


def _clauses(text):
    """Split at a comma only for an explicit change of material, never a name."""
    for sentence in re.split(r'[。;!?]', text):
        before, comma, after = sentence.partition('、')
        if comma and ((_other_only(before) and restricted(before) and _mentions_photos(after))
                      or (_mentions_photos(before) and re.match(OTHER, after) and _other_only(after))):
            yield before
            yield after
        elif sentence:
            yield sentence


def restricted(clause):
    value = key(clause)
    optional = r'(?:は|が)?(?:不要|任意|必要ありません|必要ございません)'
    value = re.sub(r'(?:クレジット|撮影者名)(?:の)?(?:表記|記載|表示|明記)?'+optional, '', value)
    value = re.sub(r'(?:事前の?)?ご?(?:相談|承諾|承認|連絡|申請|許可|許諾)'+optional, '', value)
    return bool(re.search(
        r'禁止|無断|要(?:許諾|申請|連絡|相談|承認|許可)|不可|対象外|適用されません|写真以外|写真を除く|画像を除く|'
        r'非営利|限定|限り|のみ|専用|'
        r'事前.{0,18}(?:相談|承諾|承認|連絡|申請|許可|許諾)|'
        r'(?:相談|承諾|承認|連絡|申請|許可|許諾|問(?:い)?合(?:わ)?せ).{0,24}(?:必要|ください|下さい|必須|お願い|得た|得て|受けた|後)|'
        r'(?:クレジット|撮影者|カメラマン|著作権者|出典|提供元).{0,24}(?:必須|必要|義務|記載|明記|付記|表記|併記|掲載|表示|入れて)|'
        r'必ず.{0,18}(?:クレジット|撮影者)|使用期限|利用期限|有効期限|掲載期限|'
        r'(?:使用|利用|掲載|配布)期間|'
        r'(?:停止|休止|中止)中|'
        r'(?:加工|編集|改変|切り抜き|トリミング|転載|使用|利用|掲載|配布|写真|画像).{0,24}'
        r'(?:ng|お控え|ご遠慮|しないで|しないこと|せず|停止|中止|休止|終了|取り消|撤回|できません|いただけません)|'
        r'(?:\d{4}[年/-].{1,14}|\d{1,2}月\d{1,2}日)まで|'
        r'(?:まで|終了後).{0,12}(?:使用|利用|掲載|削除)|'
        r'可能では|可能とは限ら|利用可能か|使用可能か', value))
