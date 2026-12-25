"""Deterministic, scoped checks of public artist names and photo permissions."""
import json
import re
import unicodedata
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

VERSION = 4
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
GLOBAL_TERMS = (r'(?:all|any|every)(?:photos?|images?|pictures?|materials?)|全(?:ての)?(?:素材|写真|画像)|(?:写真|画像|素材|アー写)の?(?:利用|使用|掲載)(?:規約|条件)|'
                r'(?:本|当|この)(?:ウェブ|web)?サイト(?:内)?(?:の|に|で)|'
                r'(?:本|当|この)ページ(?:内|上)?(?:に|で)?掲載|(?:on|throughout)(?:this|the)page|'+PAGE_WIDE)
PHOTO_REF = re.compile(r'(?:アー写|写真|画像)[:#_-]?([a-z]|[0-9]{1,3})(?![a-z0-9])')
REFERS_TO_GRANT = re.compile(
    r'(?:上記|下記|先|以前|前述|上述|先述|これまで|先般|当該|この|本)の?(?:使用|利用|掲載)?'
    r'(?:許可|許諾|承諾|案内|ご案内|条件|規定)|(?:上記|前述|上述)(?:は|の対象)|'
    r'(?:従来|先ほど|先程|これまで|当初|先|前回|先日|以前|上記|前記|前述|先般)の?'
    r'(?:ok|了解|了承|合意|取り決め|取決め|許可|許諾|承諾|承認|方針|お知らせ|内容)|'
    r'(?:earlier|prior|previous|above|original)(?:permission|licen[cs]e|consent|approval|terms|policy)|'
    r'(?:permission|licen[cs]e|consent|approval|terms|policy)above')
CAPTION = re.compile(r'(?:(?:この|こちらの|掲載|上記の)?(?:'+PHOTO+r'|写真|画像)(?:は|:))?'
                     + PHOTO_REF.pattern + r'(?:です)?')
PHOTO_SECTION = (r'(?:現(?:在|行|体制|メンバー)|新体制|最新|公式|集合|グループ|アーティスト|所属|写真|画像|'
                 r'宣材|アー写|素材|プレス|配布|公開|ダウンロード|プロフィール|メディア|関係者|'
                 r'ご利用|利用|使用|規約|について|の|用|案内|press|kit|media|photo|profile|download|'
                 r'[0-9年月日・:/_-])+')
PURPOSE = r'(?:(?:公演|イベント)(?:の)?(?:告知|宣伝|広報|販促)?|告知|広報|宣伝|販促)(?:用|目的)?(?:に(?:は)?|で(?:は)?|として|への)?'
ALLOW = (r'(?:(?:ご)?(?:使用|利用)(?:(?:可(?:能)?|ok)(?:です)?|できます|いただけます|ください)|'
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
    linked: bool = False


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
        self._term_labels = self._index_term_labels()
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

    def raw(self, node, scripts=False, *, visual=False):
        if node.tag in {'script','style','noscript','template','head'} and not scripts:
            return ''
        if not scripts and not self.visible(node, visual=visual): return ''
        cache = (node, scripts, visual)
        if cache not in self._texts:
            self._texts[cache] = ' '.join(self.raw(c, scripts, visual=visual) if isinstance(c, Node) else c for c in node.children)
        return self._texts[cache]

    def visible(self, node, *, visual=False):
        for current in self.ancestors(node):
            attrs=current.attrs
            if current.tag in {'script','style','noscript','template'}: return False
            if 'hidden' in attrs or (not visual and key(attrs.get('aria-hidden')) == 'true'): return False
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
        linked = False

        def flush():
            nonlocal linked
            value = key(''.join(pending))
            if value:
                self.blocks.append(Block(node, value, headings, linked))
            pending.clear()
            linked = False

        def visit(parent):
            nonlocal headings, linked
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
                    if child.tag == 'a' and child.attrs.get('href'):
                        linked = True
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
        # Accessibility text can contradict a visible label, never supply
        # missing proof on its own.
        for label in labels + [key(node.attrs.get('aria-label'))]:
            # Only known description tokens may surround a complete act name.
            token = PHOTO + r'(?:\(集合(?:写真)?\))?'
            matched = any(
                re.fullmatch(r'(?:公式|最新の|現在の)?'+re.escape(alias)+r'[:・_/-]?(?:公式)?'+token, label)
                or re.fullmatch(token+r'[:・_/-]?'+re.escape(alias), label)
                for alias in aliases)
            if re.search('|'.join((PHOTO, OTHER, OLD, RELATIVE, r'写真|画像')), label) and not matched:
                return False
            found |= matched and label in labels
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

    def _index_term_labels(self):
        """Bind adjacent definitions and row labels for vetoes, never for grants."""
        labels = {}
        for parent in self.nodes:
            if parent.tag not in {'dl', 'tr', 'div'}:
                continue
            subject = ''
            for child in parent.children:
                if isinstance(child, str) or not self.visible(child):
                    continue
                if parent.tag == 'tr':
                    if child.tag not in {'td', 'th'}:
                        continue
                    if not subject:
                        subject = key(self.raw(child))
                    else:
                        labels[child] = subject
                elif child.tag == 'dt':
                    subject = key(self.raw(child))
                elif child.tag == 'dd' and subject:
                    labels[child] = subject
                else:
                    subject = ''
        return labels

    def _photo_term(self, ancestors, clause):
        """A specific subject outranks a neighbouring logo heading or icon."""
        label = next((self._term_labels[n] for n in ancestors if n in self._term_labels), '')
        subject = label + clause
        if not ((label and _mentions_photos(label)) or any(a in subject for a in self._aliases)):
            return False
        if _other_only(subject) and not _exclusive_material(subject):
            return False
        return restricted(clause) or bool(label and TERMS_TOPIC.search(subject))

    def _separate_material(self, owner, headings, clause):
        """An image is not a scope boundary unless it identifies a different asset."""
        if owner is None or len(self._assets[owner]) != 1:
            return False
        url, = self._assets[owner]
        if len(self.images[url]) != 1:
            return False
        asset = self.images[url][0]
        if (owner.tag in {'footer', 'header', 'aside'} or asset.attrs.get('role') in ('presentation', 'none')
                or asset.attrs.get('aria-hidden') == 'true'):
            return False
        raw_label = asset.attrs.get('alt') or asset.attrs.get('title') or ''
        label = key(raw_label)
        context = headings + clause
        # An explicit subject takes priority over an adjacent graphic, even
        # when that graphic happens to have its own photo or logo caption.
        # The grammatical subject can be an exception or just an example.
        # Check the scope of the predicate before binding it to a guest.
        if any(alias in context for alias in self._aliases):
            return False
        if _broader_scope(headings):
            return False
        cut = re.fullmatch(r'別カット([a-z]|[0-9]{1,3})', label)
        if cut and not _broader_scope(clause) and owner.tag == 'figure' and clause.startswith(('この'+cut[1]+'カットは',
                                                               '別カット'+cut[1]+'は')):
            return not (_mentions_photos(clause) or REFERS_TO_GRANT.search(clause))
        if _other_only(label):
            # A logo inside a news box is not the subject of an unqualified
            # withdrawal. A dedicated logo figure may have local instructions.
            return (owner.tag == 'figure' and not _broader_scope(clause) and not _mentions_photos(context)
                    and not _rights_axes(context) & {'channel', 'asset', 'purpose', 'withdrawal'}
                    and not REFERS_TO_GRANT.search(context) and not _exclusive_material(context))
        if _mentions_photos(label) and re.search(OLD, headings):
            return not _broader_scope(clause) and not REFERS_TO_GRANT.search(clause)
        # Do not allow generic labels such as "photo", "notice" or "icon"
        # to quarantine restrictions. An independently labelled guest photo
        # owns its local caption, including a withdrawal for that photo.
        subject = re.fullmatch(r'(.{1,120}?)[:・_/-]?(?:の)?' + PHOTO, label)
        if not subject or re.fullmatch(PHOTO, label):
            return False
        if any(alias in label for alias in self._aliases):
            # A material identifier belongs to its own figure, not to all
            # photos of this artist. Unqualified prohibitions still apply.
            return owner.tag == 'figure' and not _broader_scope(clause) and bool(PHOTO_REF.match(clause))
        # A label such as "Updates press photo" is not evidence of another
        # artist. Require a separate, explicit subject or a narrowly local
        # instruction in a dedicated material card, never a general ban.
        if (re.search(r'更新|お知らせ|告知|アイコン|icon|news|notice|banner|update|バナー', subject[1])
                or re.fullmatch(r'(?:公式|最新|現在|この|掲載|配布用|集合|グループ|アーティスト)+', subject[1])):
            return False
        named = re.match(re.escape(subject[1]) + r'(?:の|は|:)', clause)
        if named:
            return _guest_only(clause[named.end():], subject[1])
        if _broader_scope(clause):
            return False
        if owner.tag not in ('figure', 'div') or not re.search(r'[\s:・_/-]'+PHOTO+r'$', raw_label.strip(), re.I):
            return False
        if owner.tag == 'figure' and re.match(r'この(?:写真|画像|許可|許諾)(?:の|は|を)', clause):
            return True
        return bool(re.fullmatch(r'(?:利用には(?:書面|同意)が必要です|要申請|要相談|要連絡)', clause))

    def _attribute_restriction(self, parents):
        """Alt text and accessibility labels may veto, but never establish a grant."""
        seen = set()
        for node in self.nodes:
            values = [node.attrs[k] for k in ('alt', 'title', 'aria-label') if node.attrs.get(k)]
            aria = key(node.attrs.get('aria-hidden')) == 'true'
            if not (values or aria) or not self.visible(node, visual=True):
                continue
            if any(n.tag == 'head' for n in self.ancestors(node)):
                continue
            # aria-hidden affects accessibility, not paint. Recover the
            # surrounding sentence even if only the verb was marked hidden.
            # This extra text can veto, never supply the positive permission.
            if aria:
                block = next((n for n in self.ancestors(node) if n.tag in BLOCKS), node)
                if block not in seen:
                    seen.add(block)
                    values.append(self.raw(block, visual=True))
            owner = next((n for n in self.ancestors(node) if n in self._assets), None)
            headings = ''.join(key(self.raw(h)) for h in node.headings)
            for value in values:
                for clause in _clauses(key(value)):
                    if (not restricted(clause) or _unrelated_notice(clause)
                            or PERMISSION.fullmatch(clause.replace('、', ''))):
                        continue
                    chain = tuple(self.ancestors(node))
                    if self._photo_term(chain, clause):
                        return True
                    # A standalone instruction in a labelled logo cell is local.
                    # Do not let that label hide any compound or wider notice.
                    label = next((self._term_labels[n] for n in chain if n in self._term_labels), '')
                    if label == 'ロゴ' and (_LOCAL_RULE.fullmatch(clause) or re.fullmatch(
                            r'事前申請が必要(?:です)?', clause)):
                        continue
                    # A bare English image label describes a subject, not a term.
                    if (_rights_axes(clause) == {'asset'} and not TERMS_TOPIC.search(clause)
                            and not any(r.search(clause) for r in (LIMIT, REVOCATION, REFUSAL))):
                        continue
                    if _other_only(clause) and not _exclusive_material(clause) and not REFERS_TO_GRANT.search(clause):
                        continue
                    if (owner not in parents and not re.search(GLOBAL_TERMS, headings + clause)
                            and self._separate_material(owner, headings, clause)):
                        continue
                    return True
        return False

    def _photo_statements(self, image, parents):
        """Resolve scope before interpreting text. A footer logo cannot own site terms."""
        card = self._card(image)
        figure = next((p for p in self.ancestors(image) if p.tag == 'figure'), None)
        for block in self.blocks:
            ancestors = tuple(self.ancestors(block.node))
            owner = next((p for p in ancestors if p in self._assets), None)
            headings = ''.join(key(self.raw(h)) for h in block.headings)
            footer = any(p.tag == 'footer' for p in ancestors)
            notice = any(p.tag == 'aside' for p in ancestors)
            # A description immediately outside a single figure can contradict
            # the label, but cannot supply positive permission for that figure.
            local = owner in parents and (
                card in ancestors or (block.headings == image.headings and len(self._assets[owner]) == 1))
            # A figure can have captions, credit lines and conditions split
            # between separate paragraphs. They share one material scope.
            in_caption = local and (figure in ancestors or block.node.tag == 'figcaption')
            for clause in _clauses(block.text):
                context = headings + clause
                refers_back = REFERS_TO_GRANT.search(context)
                # Scope the text, not merely the nearest <img>. Page-wide
                # terms and notices naming this act cross all card boundaries.
                if self._photo_term(ancestors, clause) and not _unrelated_notice(clause):
                    yield block, clause, local, headings, True
                    continue
                if owner not in parents and not re.search(GLOBAL_TERMS, context):
                    if self._separate_material(owner, headings, clause):
                        continue
                    if not (refers_back or _mentions_photos(context) or _rights_axes(context)
                            or restricted(clause, headings) or notice):
                        continue
                # Rights notices may follow an unrelated heading. Cross-asset
                # restrictions are never excluded just because a logo is nearby.
                if _other_only(clause) and not _exclusive_material(clause) and not refers_back:
                    continue
                if (_other_only(headings) and not _mentions_photos(clause) and not refers_back
                        and not _rights_axes(clause) & {'channel', 'asset', 'withdrawal', 'purpose'}
                        and not (footer and _rights_axes(clause))
                        and not _broader_scope(clause) and not _exclusive_material(clause)
                        and not re.search(GLOBAL_TERMS, clause)):
                    continue
                if _unrelated_notice(clause):
                    continue
                # Group unlabelled follow-ups under the same scope even when
                # the predicate uses unknown words. Independent cards and
                # unrelated event notices have already been excluded.
                yield block, clause, local, headings, in_caption or notice

    def _context_reason(self, name, image, grant):
        """Bind a complete grant to one image; every applicable term must resolve.

        A quote locates the grant. It cannot select which surrounding conditions
        to evaluate. Captions, even outside the grant paragraph, must agree with
        the declared act and material. Only an independent caption can bind an ID.
        """
        parents = set(self.ancestors(image))
        if self._attribute_restriction(parents):
            return RIGHTS_HOLD
        # A grant is a positive, scoped assertion, not a switch. Every
        # unresolved dimension blocks it regardless of paragraph order.
        section = next((n for n in self.ancestors(image) if n.tag in ('main', 'section', 'article')), self.root)
        grant_found = False
        unresolved = set()
        labels, references = set(), set()
        for block, clause, local, headings, is_notice in self._photo_statements(image, parents):
            # An exact stage name may itself contain words such as 「写真」.
            # Exempt only the complete profile sentence, never its continuation.
            if any(clause.startswith(alias) and PROFILE_DESCRIPTION.fullmatch(clause[len(alias):])
                   for alias in self._aliases):
                continue
            describes_photo = (block.headings == image.headings
                               or (block.node.tag not in HEADINGS and _mentions_photos(clause)))
            if (describes_photo and re.search(OLD, clause)) or (local and re.search(RELATIVE, clause)):
                return PHOTO_HOLD
            references.update(PHOTO_REF.findall(clause))
            label = CAPTION.fullmatch(clause)
            if label:
                if local:
                    labels.add(label[1])
                continue

            # Additional affirmative wording needs an explicit object and
            # purpose. It cannot extend a grant to a neighbouring asset.
            permission = PERMISSION.fullmatch(clause.replace('、', ''))
            direct = DIRECT_GRANT.fullmatch(clause) if not permission else None
            if permission or direct:
                objects = permission.groups() if permission else (direct[1], None)
                if not self._permission_applies(name, image, block, objects):
                    return RIGHTS_HOLD
                grant_found |= clause in grant and grant in block.text
                continue
            if WAIVER.fullmatch(clause):
                continue
            if TERMS_LABEL.fullmatch(clause):
                # Inline headings introduce terms below. A link to a separate
                # set of terms is unresolved, never a reason to fetch that URL.
                if block.linked:
                    return RIGHTS_HOLD
                continue
            if (local or describes_photo or REFERS_TO_GRANT.search(clause)
                    or re.search(r'(?:写真|画像|アー写|素材)(?:は|:)', clause)):
                caption = self._caption_matches(name, image, block, clause)
                if caption is True:
                    continue
                if caption is False:
                    return PHOTO_HOLD
            # Unknown follow-up instructions in the grant itself or a terms
            # section are unresolved even if no familiar prohibition verb occurs.
            if MATERIAL_LABEL.fullmatch(clause):
                continue
            axes = _rights_axes(clause) | _rights_axes(headings)
            if axes:
                unresolved.update(axes)
                continue
            if (is_notice or grant in block.text or restricted(clause, headings)
                    or (block.node.tag not in HEADINGS and MATERIAL_NOTICE.search(headings))):
                return RIGHTS_HOLD
            if (block.node.tag in ('p', 'blockquote', 'li', 'dd', 'div')
                    and block.headings == image.headings
                    and section in self.ancestors(block.node) and (grant_found or local)):
                # Do not assume an unclassified continuation of distribution
                # instructions is informational. A later grant cannot clear it.
                unresolved.add('scope')
            if block.node.tag not in HEADINGS and _mentions_photos(clause):
                return PHOTO_HOLD
        if references and (len(labels) != 1 or references != labels):
            return PHOTO_HOLD
        return '' if grant_found and not unresolved else RIGHTS_HOLD

    def _caption_matches(self, name, image, block, clause):
        """Return None for non-captions, otherwise check both subject directions."""
        subject = re.fullmatch(
            r'(?:(?:この|こちらの|掲載|上記の|本|当)?(?:'+PHOTO+r'|写真|画像|素材)'
            r'(?:の(?:被写体|撮影対象|対象者)|に写っているの)?|被写体|撮影対象|対象者)'
            r'(?:は|:)(.{1,120}?)(?:のもの)?(?:です)?', clause)
        if subject:
            label = subject[1].strip('「」『』')
            if label in self.names_for(name) or self._material_matches(name, label, image, block):
                return True
            # Distinguish a caption like 「掲載写真は別人です」 from a condition
            # like 「写真は会員限定です」 by inspecting the predicate alone.
            return None if restricted(label) else False
        subject = re.fullmatch(
            r'(?:(?:上記|前述|上述|先ほど)(?:の(?:ご案内|許諾|許可))?は)?'
            r'(.{1,120}?の(?:'+PHOTO+r'|写真|画像))(?:についてのご?案内|に関するご?案内)?(?:です)?', clause)
        if subject:
            return self._material_matches(name, subject[1], image, block)
        return None

    def _permission_applies(self, name, image, block, objects):
        subject, target = objects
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
            r'(?:この|こちらの|当|本|公式|最新の|掲載の|配布用の|(?:当|本)(?:グループ|アーティスト)の|ロゴ(?:と|及び))?',
            prefix))


PERMISSION = re.compile(r'(?:(.{1,140}?)(?:は|を|:|について))?'+PURPOSE+r'(?:(.{1,140}?)を)?'+ALLOW)
DIRECT_GRANT = re.compile(
    r'([^、。;]{1,140}?)(?:(?:は|を|の(?=(?:イベント|公演)(?:の)?告知への))'
    r'(?:イベント|公演)(?:の)?告知(?:に|用に|への|のために)|の告知フライヤーへの(?=掲載を))'
    r'(?:使えます|お使いいただけます|(?:ご)?自由にお使いください|掲載を許可します|'
    r'(?:使用|利用)(?:を許可します|して(?:いただいて)?構いません))')
PROFILE_DESCRIPTION = re.compile(
    r'(?:は|とは|:)(?:女性|女子|ガールズ|男性|男子|メンズ|ボーイズ)?'
    r'(?:アイドル(?:グループ|ユニット)?|グループ|ユニット|バンド)(?:です)?')


def _mentions_photos(text):
    return bool(re.search(PHOTO+r'|写真|画像|宣材|集合カット|集合ビジュアル|(?:全(?:ての)?|本|この|当該)素材', re.sub(OTHER, '', text)))


# Scope can move to other photos without repeating a noun, including in
# an attribute or after an exception. Resolve this before ignoring a card.
_REMAINDER = re.compile(
    r'残余|残部|未(?:記載|掲載|指定|明記|表記)|上記全員|全員(?:について|を対象)|'
    r'(?:ページ|公演|サイト)全体|全(?:掲載|配布|公開)物|全(?:デザイン|素材|肖像)|'
    r'残り|残る|残った|それ以外|そのほか|その他|ほか(?:の|は|も)|他(?:は|も|の|グループ|者|社)|'
    r'(?:を|は)(?:のぞ|除|別に|別と|例外|対象外)|(?:だけ|のみ)(?:を|は)?例外|'
    r'いがい|に加え|ならびに|に限らず|を含|全(?:ての)?(?:グループ|出演者|アーティスト)|'
    r'(?:the)?restof|allother|remaining(?:images|photos|materials)')


# Identify a change of subject independently of the permission verb. A
# second predicate can abbreviate the subject to a possessive ("他社分").
_NEW_SUBJECT = re.compile(
    r'(?:他|ほか|別|ほかの|別の|他の|その他の?|全)(?:の)?'
    r'(?:組|者|社|出演者|出演グループ|団体|ユニット|アーティスト|グループ|メンバー|素材|画像|写真|カット|データ|分)|'
    r'(?:ほか|他|それ以外|残り)(?:について|に関して|に関する|に限り|には)|'
    r'(?:分|各組|全員)(?:に限り|は|も|には)')


# Once a statement about another asset has reached a ruling, only
# *complete* coordinated requirements can inherit its scope. A line break
# or whitespace may disappear during HTML normalization.
_RULING = re.compile(r'可(?:能)?|要|禁止|自由|厳禁|必須|ok|ng|ます|です|できる|認める|無償')
_CLAUSE_BREAK = re.compile(r'(?:[、,/:―—–(【「※|\[]|・(?!転載))+')
_LOCAL_RULE = re.compile(
    r'(?:ただし、?)?(?:ロゴの)?'
    r'(?:(?:クレジット(?:表記)?|出典明記|事前申請|撮影者(?:名)?の明記)(?:必須|が必要)|'
    r'(?:クレジット(?:表記)?|出典明記)をお願いします|要(?:クレジット|事前相談)|'
    r'(?:加工(?:・転載)?|転載|使用|掲載|(?:商用)?利用|複製|配布|色変更|縦横比の変更)'
    r'(?:は|を|も)?(?:禁止|不可|可(?:能)?|できません))(?:です)?')


def _changes_subject(text):
    if _NEW_SUBJECT.search(text):
        return True
    # Explicitly coordinated constraints keep their subject. Once a ruling
    # ends, require every subsequent fragment to resolve, including the
    # fragment after a credit or permission requirement.
    complete = False
    for part in _CLAUSE_BREAK.split(text):
        if complete and not _LOCAL_RULE.fullmatch(part):
            return True
        complete |= bool(_RULING.search(part))
        # A second subject can follow a collapsed <br> with no separator.
        match = re.search(r'使用可(?:能)?|掲載可(?:能)?|利用可(?:能)?|申請不要|禁止です|ok|無償', part)
        if match:
            tail = part[match.end():]
            if re.search(r'は|にも|について|に関して|もまた', tail[1:]) and not _LOCAL_RULE.fullmatch(tail):
                return True
    return False


def _broader_scope(text):
    return bool(_REMAINDER.search(text) or _changes_subject(text) or re.search(
        r'以外|除(?:く|き|い|外)|含(?:む|め|ま|ん)|はじめ|問わず|だけでなく|のみならず|'
        r'どの.{0,20}も|いずれの|すべての|全ての|'
        r'except|excluding|otherthan|including|notlimitedto|apartfrom', text))


# An exception for users, a medium, a time or a purpose does not change
# whose photograph is restricted. Only strip that qualifier immediately
# after an explicitly bound subject, then check the entire remaining text.
_LOCAL_QUALIFIER = re.compile(
    r'^(?:の(?:利用|使用|掲載))?(?:は|を|については|に関しては)、?'
    r'(?:(?:主催者|自社)?(?:公式)?(?:サイト|ホームページ|ウェブサイト|webサイト|sns|line|youtube|紙面|会報|新聞|地方紙|テレビ|雑誌|'
    r'ラジオ|広報誌|(?:電子)?パンフレット|フライヤー?|(?:公演|告知用)?チラシ|ポスター|印刷物|紙媒体)|'
    r'来場者|出演者本人|会場内|(?:弊社|当社)社員|記者会見|販売促進目的|公演前日|初日|'
    r'(?:有料|一般|ファンクラブ|報道|運営|制作|主催)?(?:会員|関係者|本人|主催者|スタッフ|所属事務所|報道機関)|'
    r'(?:イベント|公演)?(?:報道|取材|告知|宣伝|広報)(?:用|目的)?|'
    r'[月火水木金土日]曜日|平日|休日|土日(?:祝日?)?|午[前後]中?|(?:公演)?当日|公演日|[0-9]{1,2}月[0-9]{1,2}日)'
    r'(?:以外|いがい|を(?:除き|のぞき|除いて|のぞいて))')


def _guest_only(tail, subject):
    # Repetition of the *same* guest on an additional local logo rule
    # does not bring the requested artist into scope.
    tail = re.sub(r'([、,])' + re.escape(subject) + r'のロゴ[もは]', r'\1', tail)
    material = re.match(r'(?:すべての|全ての|全部の)?(?:' + PHOTO + r'|写真|画像|素材)', tail)
    if material:
        tail = _LOCAL_QUALIFIER.sub('', tail[material.end():], count=1)
    # A second subject, including an unnamed one, cannot inherit the first
    # subject's exemption. Leave any uncertain continuation for review.
    for part in _CLAUSE_BREAK.split(tail):
        if 'ただし' in part and not _LOCAL_RULE.fullmatch(part):
            return False
    return not (_broader_scope(tail) or _mentions_photos(tail)
                or REFERS_TO_GRANT.search(tail)
                or re.search(r'ですが|ますが|一方|しかし|もまた|および|及び', tail))


def _other_only(text):
    return (bool(re.search(OTHER, text)) and not _mentions_photos(text)
            and not _EN_IMAGE.search(text) and not _english_withdrawal(text))


def _exclusive_material(text):
    # A limitation *to* a logo or an exemption *for* a logo both affect
    # other materials. Only a statement about the logo alone is independent.
    if re.fullmatch(
            r'(?:この|本)?ロゴ(?:だけ|のみ|に限り|に限って)(?:は|に限り|については)?、?'
            r'(?:(?:事前[のに]?)?(?:申請書の提出|申請|連絡|相談|承諾|許可|承認|クレジット表記)'
            r'(?:が必要(?:です)?|してください|必須)|'
            r'(?:使用|利用|掲載)?(?:を|は)?禁止(?:です|します)?)', text):
        return False
    if re.search(OTHER, text) and (_REMAINDER.search(text) or _changes_subject(text)):
        return True
    return bool(re.search(
        OTHER + r'(?:だけ|のみ|に限|以外|を除|は除)|'
        r'(?:対象|範囲|(?:使え|許可|許諾|認め|利用|使用).{0,16}の)(?:とするの)?(?:は|:).{0,140}' + OTHER, text))


def _unrelated_notice(text):
    """Ignore event access rules only when the statement has no media/rights subject."""
    # A complete ticket-sales announcement (including press admissions)
    # is independent of press-photo licensing. Never consume a suffix.
    if re.fullmatch(
            r'チケット代に(?:は)?ドリンク代が含まれません|'
            r'(?:本日(?:分)?の?)?(?:(?:前売り?券|当日券|(?:優先)?入場券|チケット)の?(?:販売|受付|予約)|'
            r'(?:入場)?整理券の?(?:配布|配付|受付))(?:を|は|が)?(?:すでに|既に)?'
            r'(?:中止|終了|停止|完売)(?:いたしました|致しました|しました|となりました|です)?|'
            r'(?:前売り?券|当日券|入場券|チケット)(?:は|が)?完売(?:しました|いたしました|です)?|'
            r'(?:press|advance|general)?ticketsales(?:have|has|are|were)?(?:ended|closed|stopped|cancelled|canceled)\.?',
            text):
        return True
    if (_mentions_photos(text) or MEDIA_USE.search(text) or REFERS_TO_GRANT.search(text)
            or _rights_axes(text) - {'condition', 'validity'}):
        return False
    return bool(re.search(
        r'チケット(?:の?(?:購入|販売|予約|申込|受付|有効)|(?:は|が).{0,24}(?:失効|無効))|入場|物販|公演の予約|会員証|'
        r'会員限定(?:イベント|ライブ|公演|先行|受付)', text))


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


# No deadline is a waiver; no permission is a denial. Do not share the negative
# ending between those nouns. Only full sentences can waive a requirement.
DATE_TERM = r'(?:(?:告知|掲載|公開|情報)?解禁日|(?:掲載|使用|利用|有効|配布)期限)'
WAIVER = re.compile(
    r'(?:our|the)(?:approval|permission)for(?:these|the)(?:photos|portraits|images)hasnotbeenwithdrawn\.?|'
    r'(?:ただし、?)?'
    r'(?:(?:写真|画像|アー写)の?(?:ご)?(?:使用|利用|掲載)(?:には?|に際して|にあたって|にあたり|時の)?)?'
    r'(?:(?:(?:クレジット|撮影者(?:名|の氏名)?)(?:の)?(?:表記|記載|表示|明記)?|'
    r'(?:事前の?)?ご?(?:相談|承諾|承認|連絡|申請|許可|許諾|一報))'
    r'(?:(?:は|が)?(?:一切)?(?:不要|任意)(?:です)?|(?:の)?(?:は|が)?(?:一切)?必要(?:は|が)?(?:ありません|ございません))|'
    r'(?:写真|画像|アー写)の?(?:使用|利用|掲載)時に(?:クレジット|撮影者名)を'
    r'(?:記載|表記|明記)する必要(?:は|が)ありません|'
    r'(?:アー写|宣材写真|集合写真)は無償でご(?:利用|使用)いただけます|'
    + DATE_TERM + r'(?:(?:や|・|と|、)' + DATE_TERM + r')*(?:は|が)(?:一切)?(?:ありません|ございません|なし)|'
    r'(?:トリミング|リサイズ|サイズ変更)(?:も|は)(?:自由です|自由にできます|可能です|okです))')

# Classify the subject, not pairs of nouns and predicted prohibition verbs.
# Unresolved media, editing, attribution, approval or time terms require review
# even when the predicate is novel, omitted or in a different paragraph.
MEDIA_USE = re.compile(
    r'使う|使え|使用|利用|掲載|転載|掲出|配布|転用|複製|印刷|加工|改変|編集|修正|切り?抜き|トリミング|リサイズ|'
    r'クレジット|撮影者|カメラマン|著作権者|出典|提供元|photoby|媒体|許諾|許可|契約|'
    r'(?:本|この|当該|こちらの)(?:素材|一枚)|(?:を撮影した|が写っている)(?:もの|の)')
TERMS_TOPIC = re.compile(
    MEDIA_USE.pattern + r'|承諾|承認|同意|認可|申請|申込書|手続|審査|稟議|書面|事前|一報|規約|条件|制限|'
    r'期限|期日|有効期間|解禁|受付終了|被写体|撮影対象|対象者|'
    r'要(?:相談|連絡|確認)|(?:相談|連絡|確認|問(?:い)?合(?:わ)?せ).{0,24}'
    r'(?:必要|ください|下さい|必須|お願い|後|不要では|を経|を得)')
TERMS_LABEL = re.compile(
    r'(?:(?:'+PHOTO+r'|写真|画像|素材)(?:[a-z]|\d{1,3})?の?)?(?:ご?利用|使用|掲載)(?:規約|条件|について)')
MATERIAL_LABEL = re.compile(
    r'(?:(?:最新の?|公式|現体制の?|新体制の?)*(?:'+PHOTO+r'|写真|画像|素材)(?:の?(?:配布|ダウンロード|ご案内|について))?|'
    r'ダウンロード|download|dl)')
MATERIAL_NOTICE = re.compile(r'(?:写真|画像|アー写|素材)(?:について|に関して|の注意事項)')
REVOCATION = re.compile(
    r'撤回|失効|満了|取り?消|取り?下げ|無効|破棄|撤廃|白紙|撤収|差し?止め|打ち?切|締め?切|(?:停止|休止|中止)中')
LIMIT = re.compile(
    r'禁止|禁じ|厳禁|無断|不可|対象外|適用されません|含まれません|非営利|限定|限り|のみ|専用|'
    r'(?:写真|アー写|画像)(?:以外|(?:は|を)?除(?:く|き|外|い))|'
    r'(?:\d{4}[年/-].{1,14}|\d{1,2}月\d{1,2}日)まで|'
    r'(?:まで|終了後).{0,12}削除|必須|義務|必ず|可能では|可能とは限ら|可能(?:です)?\?|可能ですか')
REFUSAL = re.compile(
    r'お控え|ご遠慮|おやめ|お止め|しないで|しないこと|(?:でき|出来)(?:な|ません)|許さ|'
    r'お受け(?:し|でき).{0,10}(?:ない|ません)|'
    r'いただけません|認め(?:ておりません|ていません|ません|ない)|'
    r'お断り|お断わり|拒否|致しかね|いたしかね|(?:写真|画像|素材|アー写|sns).{0,32}(?:ng|停止|中止|休止|終了)')


# Match normalized block text (NFKC case-folded, horizontal whitespace
# removed). These are unresolved subjects, NOT allow/deny phrase pairs.
# Resolve positive full clauses and independently scoped materials first.
_EN_IMAGE = re.compile(r'photograph|(?:this|these|all|our|press|artist|the|any)(?:photo|picture|image)|'
                       r'(?:photos?|images?|pictures?)(?:use|must|may|can|should|is|are|of|for|from|rights)')
# A portrait caption alone carries no terms. Test the rights subject and
# action independently so that either voice/order can express a withdrawal.
_EN_SCOPE = re.compile(
    r'portraits?|likeness(?:es)?|photos?|pictures?|images?|'
    r'rights?(?:to|for|are|is)|permissions?|authori[sz]ations?|approvals?|licen[cs]es?')
_EN_STOP = re.compile(
    r'no(?:further|longer|moreuse|reuse|republication)|offlimits|notcleared|barred|'
    r'(?:grant|rights?|permission|usage|use|approval).{0,80}(?:void|invalid|lapsed|ended|terminated)|'
    r'(?:pause|freeze|tookoffline|take.{0,60}offline)|'
    r'(?:pull|recall|retire|remove|cease|stop(?:all|any|further|using|printing|display|posting|publication|circulating|reusing|sharing)|'
    r'(?:must|should|shall|please|immediately)stop|discontinue|withdraw|suspend|halt|rescind|cancel|revoke)|'
    r'(?:do|must|may|can|should)not(?:use|print|publish|display|circulate|share|distribute)')
_RIGHTS_AXES = {
    'asset': _EN_IMAGE,
    'channel': re.compile(
        r'フライヤー?|ポスター|チラシ|ビラ|ちらし|宣伝物|広告物|紙面|紙媒体|配信面|'
        r'(?:sns|ソーシャルメディア|ネット|ウェブ|web)(?:で|に|上|への|は|用)|'
        r'fl[yi]ers?|posters?|leaflets?|socialmedia|(?:print|digital|online|editorial|commercial)use'),
    'purpose': re.compile(
        r'販促物|商用|二次利用|二次配布|告知物|(?:公演|イベント)の?(?:告知|宣伝)(?:用|で|に|は)|'
        r'publicityuse|eventpromotion|promotional|advertis(?:e|ing)|redistribut|reproduc(?:tion|e)|'
        r'(?:do(?:not|n.t)|never|cannot|maynot|mustnot|notfor)(?:use|share|post|print|publish|distribut)'),
    'editing': re.compile(
        r'補正|レタッチ|左右反転|原寸のまま|サイズ変更|切り?取り|色調変更|'
        r'cropping|resiz(?:e|ing)|retouch|alteration|modification|(?:no|not|without)(?:crop|edit|alter)'),
    'condition': re.compile(
        r'権利者|関係者のみ|承諾書|許諾書|許可証|許諾範囲|利用者|ご提出|要提出|校正刷|'
        r'conditionsapply|consent|(?:only|must|shall)(?:be|by|after|if|when)|permission|licen[cs](?:e|ing)|copyright|(?:written|prior)approval|'
        r'(?:must|shall|please)credit|credit(?:ed|isrequired|required|mandatory|thephotographer)|'
        r'rights?reserved|restrictedto|(?:only|subjectto)(?:with|approval|prior)'),
    'validity': re.compile(
        r'期限|有効期|期間内|解禁|効力|有効で(?:は|なく)|有効性|'
        r'expir(?:es?|y|ation|ed)|valid(?:until|through|to)|embargo|nolonger(?:valid|ineffect|allowed|permitted)|'
        r'(?:until|through|before|after)(?:[a-z]{3,9})?[0-9]{1,4}'),
    'withdrawal': re.compile(
        r'前言|訂正|変更後|新たな規定|新方針|反故|取り決め|取決め|取りやめ|なかったこと|なかった事|取り消し|見合わせ|'
        r'(?:今後|以後|本日|ただ今|当面).{0,20}(?:中止|休止|停止|見送|終了|撤回)|'
        r'(?:take|taking|taken).{0,70}(?:portraits?|photos?|photographs?|pictures?|images?|shots?).{0,16}down|'
        r'(?:put|place).{0,80}(?:use|usage|distribution|photos?|images?|pictures?).{0,48}onhold|'
        r'(?:withdraw|retract|cancel|rescind).{0,42}(?:consent|approval|authori[sz]ation|use|usage|publication)|'
        r'(?:approvals?|consent|authori[sz]ation|licen[cs]es?).{0,64}(?:void|invalid|cancelled|canceled|lapsed)|'
        r'(?:(?:stop|halt|pause|cease|discontinue|suspend)(?:the|all|any|further){0,3}'
        r'(?:using|usage|use|posting|publishing|distribution|sharing)|takedown|remove|delete|refrainfrom)'
        r'.{0,48}(?:portraits?|photos?|pictures?|images?|materials?|likeness|shots?)|'
        r'revok|revocat|rescinded|withdrawn|withdrawal|permissioncancel|newpolicy|supersed|prohibit|forbidden'),
    'instruction': re.compile(
        r'載せ(?:ない|ません|る際)|載せること|載せられ|載せては|掲載先|'
        r'(?:しな|せな|さな|らな|けな|わな|めな)い(?:で(?:ください|下さい|頂|いただ)|よう)|'
        r'(?:ご利用|お使い|配信|拡散|掲示|配付|投稿|転送|共有|公開|発信)(?:時|前|先|後|は|を|に|する|しな|を控え)|'
        r'(?:maynot|mustnot|donot|notfor|notpermitted|unauthori[sz]ed)(?:repost|distribut|upload|edit|cop|display|shar)'),
}


def _english_withdrawal(value):
    return bool(_EN_SCOPE.search(value) and _EN_STOP.search(value))


def _rights_axes(value):
    axes = {axis for axis, pattern in _RIGHTS_AXES.items() if pattern.search(value)}
    if _english_withdrawal(value):
        axes.add('withdrawal')
    return axes


def restricted(clause, headings=''):
    value = key(clause).removesuffix('。')
    if WAIVER.fullmatch(value) or TERMS_LABEL.fullmatch(value) or MATERIAL_LABEL.fullmatch(value):
        return False
    if value.startswith(('ただし', '但し', 'なお、', '例外', '但書')):
        return True
    return (bool(_rights_axes(value) or _rights_axes(headings))
            or _exclusive_material(value) or bool(TERMS_TOPIC.search(headings))
            or any(rule.search(value) for rule in (TERMS_TOPIC, REVOCATION, LIMIT, REFUSAL, REFERS_TO_GRANT)))
