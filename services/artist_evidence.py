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
                r'(?:本|当|この)(?:ウェブ|web)?サイト(?:内)?(?:の|に|で)|'+PAGE_WIDE)
PHOTO_REF = re.compile(r'(?:アー写|写真|画像)[:#_-]?([a-z]|[0-9]{1,3})(?![a-z0-9])')
REFERS_TO_GRANT = re.compile(r'(?:上記|先|前述|上述)の?(?:使用|利用|掲載)?(?:許可|許諾)')
CAPTION = re.compile(r'(?:(?:この|こちらの|掲載|上記の)?(?:'+PHOTO+r'|写真|画像)(?:は|:))?'
                     + PHOTO_REF.pattern + r'(?:です)?')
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
        self._inactive = self._inactive_act()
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

    def _inactive_act(self):
        """An act's own dissolution notice applies across sections, unlike an archived photo."""
        if any(group.get('dissolutionDate') for group in self._profiles):
            return True
        for block in self.blocks:
            if not re.search(r'解散|活動を?終了', block.text):
                continue
            for name in self._aliases | {'当グループ', '本グループ'}:
                if re.search(r'(?:^|[。;「『【、]|をもって|日付で)'+re.escape(name)+r'[」』】]?'
                             r'(?:(?:は|が|の|:|、)[^。;]{0,32})?(?:解散|活動を?終了)', block.text):
                    return True
        return False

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
            if title in {'', 'ニュース', 'news', 'お知らせ'} or re.fullmatch(PHOTO_SECTION, title):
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
        if self._inactive or other._inactive:
            return False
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
        if self._conflict or self._inactive or not needle or not self.category_subject(name, needle):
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
        if (self._inactive or not nodes or not image_query_allowed(url) or '?' in self.url
                or urlsplit(self.url).hostname != urlsplit(url).hostname
                or any(not self.photo_label(name, n) for n in nodes)):
            return PHOTO_HOLD
        grant = key(quote)
        if not grant.strip('。;!?') or len(grant) > 250:
            return RIGHTS_HOLD
        for image in nodes:
            reason = self._context_reason(name, image, grant)
            if reason:
                return reason
        return ''

    def _card(self, node):
        return next((p for p in self.ancestors(node) if p.tag in SCOPES), self.root)

    def _photo_statements(self, image, parents):
        """Resolve scope before interpreting text. A footer logo cannot own site terms."""
        card = self._card(image)
        for block in self.blocks:
            ancestors = tuple(self.ancestors(block.node))
            owner = next((p for p in ancestors if p in self._assets), None)
            headings = ''.join(key(self.raw(h)) for h in block.headings)
            footer = any(p.tag == 'footer' for p in ancestors)
            # A description immediately outside a single figure can contradict
            # the label, but cannot supply positive permission for that figure.
            local = owner in parents and (
                card in ancestors or (block.headings == image.headings and len(self._assets[owner]) == 1))
            for clause in _clauses(block.text):
                context = headings + clause
                if owner not in parents and not (re.search(GLOBAL_TERMS, context)
                        or footer and (_mentions_photos(context) or REFERS_TO_GRANT.search(clause))):
                    continue
                if (_other_only(clause) and not _exclusive_material(clause)
                        and not REFERS_TO_GRANT.search(clause)):
                    continue
                if _other_only(headings) and not _mentions_photos(clause):
                    continue
                if _unrelated_notice(clause):
                    continue
                yield block, clause, local, headings

    def _context_reason(self, name, image, grant):
        """Collect the grant, photo identifiers and vetoes independently of document order."""
        parents = set(self.ancestors(image))
        if any(restricted(n.attrs[attr]) for n in parents
               for attr in ('aria-label', 'title') if n.attrs.get(attr)):
            return RIGHTS_HOLD
        granted = False
        labels, references = set(), set()
        for block, clause, local, headings in self._photo_statements(image, parents):
            describes_photo = (block.headings == image.headings
                               or (block.node.tag not in HEADINGS and _mentions_photos(clause)))
            if (describes_photo and re.search(OLD, clause)) or (local and re.search(RELATIVE, clause)):
                return PHOTO_HOLD
            if restricted(clause, headings):
                return RIGHTS_HOLD
            if local:
                references.update(PHOTO_REF.findall(clause))
                label = CAPTION.fullmatch(clause)
                if label:
                    labels.add(label[1])
                elif self._conflicting_caption(name, image, block, clause):
                    return PHOTO_HOLD
            # The quote can locate a grant, but cannot narrow its subject or
            # suppress conflicting terms declared before/after it or elsewhere.
            if (clause in grant and grant in block.text
                    and self._permission_applies(name, image, block, clause)):
                granted = True
        if references and (len(labels) != 1 or references != labels):
            return PHOTO_HOLD
        return '' if granted else RIGHTS_HOLD

    def _conflicting_caption(self, name, image, block, clause):
        # Reverse captions ("写真は○○です") must identify this exact act too.
        subject = re.fullmatch(r'(?:この|こちらの|掲載|上記の)?(?:'+PHOTO+r'|写真|画像)'
                               r'(?:は|:)(.{1,120}?)(?:のもの)?(?:です)?', clause)
        if subject:
            if PERMISSION.fullmatch(clause.replace('、', '')) or WAIVER.fullmatch(clause):
                return False
            label = subject[1].strip('「」『』')
            return (label not in self.names_for(name)
                    and not self._material_matches(name, label, image, block))
        subject = re.fullmatch(r'(.{1,120}?の(?:'+PHOTO+r'|写真|画像))(?:です)?', clause)
        return bool(subject and not self._material_matches(name, subject[1], image, block))

    def _permission_applies(self, name, image, block, sentence):
        match = PERMISSION.fullmatch(sentence.replace('、', ''))
        if not match:
            return False
        subject, target = match.groups()
        if subject and target:
            return False
        material = subject or target or ''
        page_wide = bool(re.fullmatch(PAGE_WIDE+PHOTO, material))
        if material and not page_wide and not self._material_matches(name, material, image, block):
            return False
        if self._old_context(block.node, block.headings) or not self._photo_headings_match(block.headings):
            return False
        source, destination = self._card(block.node), self._card(image)
        # A text-only wrapper inside the image's card is still a local caption.
        while (source.tag == 'div' and source not in self._assets
               and key(self.raw(source)) == block.text):
            source = self._card(source.parent)
        if page_wide:
            return source not in self._assets or source in self.ancestors(image)
        # A named grant still cannot disambiguate two photos of one act.
        return (source is destination and image.headings == block.headings
                and len(self._assets[destination]) == 1)

    def _material_matches(self, name, material, image, block):
        if PHOTO_REF.fullmatch(material):
            # _context_reason also requires an independent, matching caption.
            return True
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


def _exclusive_material(text):
    return bool(re.search(OTHER+r'(?:(?:だけ|のみ)(?:が|を|です|許可|対象|使用|利用|掲載|可|$)|に限)', text))


def _unrelated_notice(text):
    """Ignore event access rules only when the statement has no media/rights subject."""
    if _mentions_photos(text) or re.search(
            r'許可|許諾|利用|使用|掲載|転載|加工|トリミング|撮影者|クレジット|媒体', text):
        return False
    return bool(re.search(r'チケット|入場|物販|公演の予約|会員証|会員限定(?:イベント|ライブ|公演|先行|受付)', text))


def _clauses(text):
    """Keep symbols within names and preserve questions as non-affirmative."""
    for sentence in re.split(r'[。;]|(?<=です)!(?!の)|(?<=ます)!(?!の)|!$', text):
        before, comma, after = sentence.partition('、')
        if comma and ((_other_only(before) and restricted(before) and _mentions_photos(after))
                      or (_mentions_photos(before) and re.match(OTHER, after) and _other_only(after))):
            yield before
            yield after
        elif sentence:
            yield sentence


# Exempt only a complete waiver. "不要ではありません" and a subsequent obligation
# cannot be made optional by deleting a matching prefix.
WAIVER = re.compile(
    r'(?:ただし、?)?'
    r'(?:(?:写真|画像|アー写)の(?:ご)?(?:使用|利用|掲載)(?:には|に際して)?)?'
    r'(?:(?:クレジット|撮影者(?:名|の氏名)?)(?:の)?(?:表記|記載|表示|明記)?|'
    r'(?:事前の?)?ご?(?:相談|承諾|承認|連絡|申請|許可|許諾|一報))'
    r'(?:(?:は|が)?(?:不要|任意)(?:です)?|(?:の)?(?:は|が)?必要(?:は|が)?(?:ありません|ございません))')
REVOCATION = re.compile(r'撤回|失効|満了|取り?消|取り?下げ|無効|(?:停止|休止|中止)中')
CREDIT = re.compile(
    r'(?:クレジット|撮影者|カメラマン|著作権者|出典|提供元|photoby).{0,48}'
    r'(?:必須|必ず|必要|義務|記載|明記|付記|表記|併記|掲載|表示|入れ|添え|お願い)|'
    r'必ず.{0,18}(?:クレジット|撮影者|photoby)')
APPROVAL = re.compile(
    r'要(?:許諾|申請|連絡|相談|承認|許可)|'
    r'(?:事前|掲載前|使用前|利用前).{0,24}(?:相談|承諾|承認|連絡|申請|許可|許諾|一報|お知らせ)|'
    r'(?:相談|承諾|承認|連絡|申請|許可|許諾|一報|問(?:い)?合(?:わ)?せ).{0,24}'
    r'(?:必要|ください|下さい|必須|お願い|得た|得て|受けた|後|不要では)')
LIMIT = re.compile(
    r'禁止|禁じ|無断|不可|対象外|適用されません|含まれません|非営利|限定|限り|のみ|専用|'
    r'(?:写真|アー写|画像)(?:以外|(?:は|を)?除(?:く|き|外|い))|'
    r'(?:使用|利用|有効|掲載|配布)(?:期限|期間)|'
    r'(?:\d{4}[年/-].{1,14}|\d{1,2}月\d{1,2}日)まで|'
    r'(?:まで|終了後).{0,12}(?:使用|利用|掲載|削除)|'
    r'(?:別途|以下|下記|別紙).{0,18}(?:条件|規約|制限)|'
    r'(?:使用|利用|掲載|配布|転載).{0,24}(?:従って|準じて|ご確認|条件付|適用され)|'
    r'可能では|可能とは限ら|可能(?:です)?\?|可能ですか|利用可能か|使用可能か')
REFUSAL = re.compile(
    r'(?:加工|編集|改変|切り抜き|トリミング|転載|使用|利用|掲載|配布|写真|画像|アー写|媒体|sns|許可|許諾).{0,32}'
    r'(?:ng|お控え|ご遠慮|しないで|しないこと|せず|停止|中止|休止|終了|できません|できない|'
    r'いただけません|(?:認め|許可し)(?:ておりません|ていません|ません|ない)|'
    r'お断り|お断わり|拒否|致しかね|いたしかね)')


def restricted(clause, headings=''):
    value = key(clause)
    if WAIVER.fullmatch(value):
        return False
    # An unresolved proviso on applicable material is not unconditional permission.
    if value.startswith(('ただし', '但し', '条件付き', '条件付で')):
        return True
    if _exclusive_material(value) or REVOCATION.search(value) or LIMIT.search(value):
        return True
    # A topic can be stated in a heading with only the obligation in the body.
    context = headings + value
    return any(rule.search(context) for rule in (CREDIT, APPROVAL, REFUSAL))
