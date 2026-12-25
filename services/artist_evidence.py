"""Deterministic, scoped checks of public artist names and photo permissions."""
import json
import re
import unicodedata
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

VERSION = 2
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
OLD = r'(?:旧体制|旧グループ|旧名|旧称|過去の|卒業前|解散済|活動終了|アーカイブ|archive|former(?:name|lineup))'
OFFICIAL = r'(?:公式(?:web)?(?:サイト|ホームページ|hp|website)?|オフィシャル(?:サイト|ホームページ)?|official(?:web)?(?:site|website|homepage)?)'
UNOFFICIAL = r'非公式|非オフィシャル|unofficial|ファンサイト|まとめ|wiki'
VOID = {'area','base','br','col','embed','hr','img','input','link','meta','param','source','track','wbr'}
SCOPES = {'figure','section','article','li','td','dd'}
BLOCKS = SCOPES | {'p','div','main','body','figcaption','footer','aside','header','h1','h2','h3'}


@dataclass(eq=False)
class Node:
    tag: str
    attrs: dict = field(default_factory=dict)
    parent: object = None
    children: list = field(default_factory=list)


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
        self.links, self.images = {}, {}
        for node in self.nodes:
            if not self.visible(node): continue
            attr = 'src' if node.tag == 'img' else 'href' if node.tag == 'a' else None
            if attr and node.attrs.get(attr):
                url = urljoin(self.url, node.attrs[attr])
                labels = [node.attrs.get('alt', ''), node.attrs.get('title', '')]
                self.links[url] = compact(' '.join(labels))
                if node.tag == 'img' or re.search(r'\.(?:jpg|jpeg|png|webp)$',urlsplit(url).path,re.I):
                    self.images.setdefault(url, []).append(node)
        self.primary = self._primary_names()

    def handle_starttag(self, tag, attrs):
        if len(self.nodes) >= 25000:
            raise ValueError('page too complex')
        node = Node(tag, dict(attrs), self.stack[-1])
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
            if 'hidden' in attrs or attrs.get('aria-hidden','').lower()=='true': return False
            if re.search(r'display:none|visibility:hidden',key(attrs.get('style',''))): return False
        return True

    @staticmethod
    def ancestors(node):
        while node is not None:
            yield node
            node = node.parent

    def _primary_names(self):
        title = key(self.title)
        if re.search(UNOFFICIAL+'|'+OLD, title):
            return set()
        names = set()
        for part in re.split(r'[|｜]|\s[-–—]\s', self.title):
            match = re.fullmatch(r'(.+?)(?:の)?'+OFFICIAL, key(part))
            if match:
                names.add(match[1])
        # A management profile must explicitly name the act in its own title and H1.
        if not names or all(re.search(r'agency|management|production|事務所', n) for n in names):
            if re.search(OFFICIAL, title):
                leading = key(re.split(r'[|｜]', self.title)[0])
                if any(key(self.raw(n)) == leading for n in self.nodes if n.tag == 'h1'):
                    return {leading}
        return names

    def _groups(self):
        groups = []
        def walk(value):
            if isinstance(value, list):
                for x in value: walk(x)
            elif isinstance(value, dict):
                kinds = value.get('@type', [])
                if 'MusicGroup' in ([kinds] if isinstance(kinds, str) else kinds):
                    groups.append(value)
                for k, x in value.items():
                    if k != '@context' and isinstance(x, (dict,list)): walk(x)
        for node in self.nodes:
            if node.tag == 'script' and node.attrs.get('type','').lower() == 'application/ld+json':
                try:
                    raw = self.raw(node, scripts=True)
                    if len(raw) <= 100000: walk(json.loads(raw))
                except (ValueError,TypeError,RecursionError):
                    continue
        return groups

    def names_for(self, name):
        requested = key(name)
        if not requested or len(self.primary)!=1:
            return set()
        if re.search(r'同名.{0,20}(?:別グループ|複数のグループ|グループが存在)', self.text):
            return set()
        aliases = set(self.primary)
        for group in self._groups():
            if key(group.get('name')) not in self.primary:
                continue
            other = group.get('alternateName', [])
            for alias in ([other] if isinstance(other,str) else other):
                if isinstance(alias,str) and not self._historical_alias(alias): aliases.add(key(alias))
        for node in self.nodes:
            if node.tag not in {'p','dd','li'}: continue
            value = key(self.raw(node))
            for primary in self.primary:
                match = re.fullmatch(re.escape(primary)+r'(?:の)?(?:別表記|英語表記|英字表記|英文名)(?:は|:|=)(.{1,100})', value)
                if match:
                    alias = match[1].removesuffix('です。').removesuffix('。').strip('「」『』"')
                    if not self._historical_alias(alias): aliases.add(alias)
        return aliases if requested in aliases else set()

    def _historical_alias(self, alias):
        relationship=r'派生(?:ユニット|グループ)|姉妹(?:グループ|ユニット)|兄弟(?:グループ|ユニット)|メンバー個人|ソロ名義'
        for node in self.nodes:
            if node.tag in {'p','dd','li'}:
                value = key(self.raw(node))
                if key(alias) in value and re.search(OLD, value): return True
                escaped=re.escape(key(alias))
                if re.search(r'(?:'+relationship+r').{0,12}'+escaped+r'(?:[。、「」『』]|です|$)',value) or re.search(escaped+r'(?:は|とは).{0,60}(?:'+relationship+r')',value):
                    return True
        return False

    def identifies(self, name):
        return bool(self.names_for(name))

    def related(self, other):
        """Same-name sites need a primary-source relationship, not an AI assertion."""
        def group_ids(page):
            return {str(g.get('@id') or g.get('url')) for g in page._groups()
                    if key(g.get('name')) in page.primary and (g.get('@id') or g.get('url'))}
        left, right = group_ids(self), group_ids(other)
        if left and right and left & right: return True
        if urlsplit(self.url).hostname == urlsplit(other.url).hostname:
            if left and right and not left & right: return False
            a, b = urlsplit(self.url).path, urlsplit(other.url).path
            profile = r'/(?:artists?|groups?|profiles?)/([^/]+)'
            pa, pb = re.search(profile,a), re.search(profile,b)
            return not (pa and pb and pa[1] != pb[1])
        def endorses(page, target):
            host = urlsplit(target.url).hostname
            for group in page._groups():
                if key(group.get('name')) not in page.primary: continue
                urls = group.get('sameAs', [])
                if isinstance(urls,str): urls=[urls]
                urls += [group.get('url',''),group.get('@id','')]
                if any(isinstance(u,str) and urlsplit(u).hostname == host for u in urls): return True
            return any(n.tag=='a' and urlsplit(urljoin(page.url,n.attrs.get('href',''))).hostname==host
                and 'me' in n.attrs.get('rel','').split()
                for n in page.nodes)
        return endorses(self,other) or endorses(other,self)

    def category_subject(self, name, quote):
        for alias in self.names_for(name):
            if re.match(r'^[「『【\[]?'+re.escape(alias)+r'[」』】\]]?(?:は|とは|:)', key(quote)):
                return True
        return False

    def category_context(self, name, quote):
        needle=key(quote)
        blocks=[n for n in self.nodes if n.tag in {'p','dd','li','div','main'} and needle in key(self.raw(n))]
        blocks=[n for n in blocks if not any(c is not n and n in self.ancestors(c) for c in blocks)]
        if not blocks: return False
        for node in blocks:
            text=key(self.raw(node))
            if len(text)>1000 or not self.category_subject(name,needle): return False
            if re.search(r'男女混合|男女混成|男女ユニット|男女グループ|ではありません|ではない|旧体制|かつて|以前は|でした',text): return False
        return True

    def photo_label(self, name, node):
        aliases = self.names_for(name)
        labels = [key(node.attrs.get(attr,'')) for attr in ('alt','title') if node.attrs.get(attr)]
        if node.tag=='a' and self.raw(node).strip(): labels.append(key(self.raw(node)))
        if not aliases or not labels: return False
        found = False
        for label in labels:
            matched = False
            for alias in aliases:
                # Only known description tokens may surround a complete act name.
                if re.fullmatch(r'(?:公式|最新の|現在の)?'+re.escape(alias)+r'[:：・_/-]?(?:公式)?'+PHOTO, label) or re.fullmatch(PHOTO+r'[:：・_/-]?'+re.escape(alias), label):
                    matched = True
            if re.search(PHOTO+'|'+OTHER+'|'+OLD, label) and not matched: return False
            found |= matched
        return found

    def image_reason(self, name, url, quote):
        if not self.identifies(name): return IDENTITY_HOLD
        nodes = self.images.get(url, [])
        if not nodes or any(not self.photo_label(name,n) for n in nodes): return PHOTO_HOLD
        if urlsplit(self.url).hostname != urlsplit(url).hostname: return PHOTO_HOLD
        grant = key(quote)
        if not grant or len(grant)>250 or grant not in key(self.raw(self.root)): return RIGHTS_HOLD
        # Use the smallest text block containing the literal quote, never the whole
        # flattened page as an implicit permission for every image.
        blocks = [n for n in self.nodes if n.tag in BLOCKS and grant in key(self.raw(n))]
        blocks = [n for n in blocks if not any(c is not n and n in self.ancestors(c) for c in blocks)]
        if not blocks: blocks = [self.root] if grant in key(self.raw(self.root)) else []
        for image in nodes:
            if not any(self._permission_applies(name,image,block,grant) for block in blocks): return RIGHTS_HOLD
        return ''

    def _permission_applies(self, name, image, block, grant):
        image_parents = list(self.ancestors(image))
        common = next((n for n in self.ancestors(block) if n in image_parents), self.root)
        page_wide=bool(re.match(r'^(?:本|当|この)ページ(?:の|内の|に掲載された)'+PHOTO,grant))
        # A sibling artist/material card is not a grant for this image.
        photo_scope = next((n for n in image_parents if n.tag in SCOPES), None)
        if photo_scope is not None and photo_scope not in self.ancestors(block):
            license_scope=next((n for n in self.ancestors(block) if n.tag in SCOPES),None)
            other_card=license_scope is not None and any(n.tag=='img' and license_scope in self.ancestors(n) for n in self.nodes)
            if not page_wide or other_card: return False
        scoped_images = [n for group in self.images.values() for n in group if common in self.ancestors(n)]
        scoped_images = [n for n in scoped_images if self.photo_label(name,n) or not any(
            p.tag in {'header','nav','footer','aside'} for p in self.ancestors(n))]
        matched_images = [n for n in scoped_images if self.photo_label(name,n)]
        typed = bool(re.search(PHOTO+r'|写真', grant))
        subject=re.match(r'^(.*?)'+PHOTO+r'(?:は|を|:|について)',grant)
        if subject and subject[1]:
            prefix=subject[1]
            named=any(prefix in {n,n+'の'} for n in self.names_for(name))
            generic=bool(re.fullmatch(r'(?:この|こちらの|当|公式|最新の|掲載の|配布用の|(?:当|本)(?:グループ|アーティスト)の|(?:本|当|この)ページ(?:に掲載された|内の|の)|ロゴ(?:と|及び))',prefix))
            if prefix in {'以下の','下記の'}:
                generic=self.nodes.index(image)>self.nodes.index(block)
            if not named and not generic: return False
        if re.search(OTHER, grant) and not re.search(PHOTO, grant): return False
        if not typed and (len(scoped_images)!=1 or not matched_images): return False
        # Generic photo permission on a multi-artist page needs an explicit name or
        # a local section containing only photos of this act.
        def foreign_photo(node):
            label=key(' '.join(str(node.attrs.get(k,'') or '') for k in ('alt','title')))
            if node.tag=='a': label+=key(self.raw(node))
            return not self.photo_label(name,node) and re.search(PHOTO+r'|写真',label) and not re.search(OTHER,label)
        if any(foreign_photo(n) for n in scoped_images):
            named = any(re.match(re.escape(n)+r'(?:の)?'+PHOTO,grant) for n in self.names_for(name))
            if not typed or not (named or page_wide): return False
        text = key(self.raw(block))
        allow = r'(?:公演|イベント|告知|広報|宣伝|販促).{0,40}(?:使用可|利用可|使用いただけ|利用いただけ|使用できます|利用できます|ご自由にお使い|自由に使用|自由に利用)'
        if not re.search(allow, grant): return False
        if re.search(OTHER, text) and not re.search(PHOTO+r'|写真', text): return False
        # Check relevant clauses in the common section, plus document-level photo
        # conditions; conditions expressly limited to other materials stay separate.
        relevant = []
        for node in self.nodes:
            if not self.visible(node) or node.tag in {'title','head','meta'}: continue
            value = key(self.raw(node)) if node.tag in {'p','li','dd','figcaption','h2','h3','footer'} else key(' '.join(
                self.raw(c) if isinstance(c,Node) else c for c in node.children
                if not isinstance(c,Node) or c.tag not in BLOCKS))
            if not value: continue
            inside = common in self.ancestors(node)
            outside_card = next((n for n in self.ancestors(node) if n.tag in SCOPES), None)
            if outside_card is not None and outside_card not in image_parents:
                if any(n.tag=='img' and outside_card in self.ancestors(n) for n in self.nodes): continue
            if not inside and outside_card is not None: continue
            if inside or re.search(PHOTO+r'|写真|全素材|全ての素材', value): relevant.append(value)
        relevant.extend([text,grant])
        for value in relevant:
            for clause in re.split(r'[。；;、\n]',value):
                if re.search(OTHER,clause) and not re.search(PHOTO+r'|写真|全素材|全ての素材',clause): continue
                if restricted(clause): return False
        return True


def restricted(clause):
    value = re.sub(r'クレジット(?:の)?(?:表記|記載|表示)?(?:は)?(?:不要|任意|必要ありません)', '', clause)
    value = re.sub(r'(?:事前の?|ご)?(?:相談|承諾|連絡|申請|許可|許諾)(?:は|が)?(?:不要|必要ありません)', '', value)
    return bool(re.search(
        r'禁止|無断|要許諾|要申請|要連絡|不可|対象外|適用されません|写真以外|写真を除く|画像を除く|非営利|限定|限り|のみ|専用|'
        r'事前.{0,18}(?:相談|承諾|承認|連絡|申請|許可|許諾)|'
        r'(?:相談|承諾|承認|連絡|申請|許可|許諾).{0,18}(?:必要|ください|下さい|必須|得た|得て|受けた|後)|'
        r'クレジット.{0,18}(?:必須|必要|義務|記載|明記|付記)|'
        r'クレジット.{0,18}表記.{0,8}(?:お願い|ください|下さい|こと)|'
        r'必ず.{0,18}クレジット|使用期限|利用期限|有効期限|掲載期限|'
        r'(?:使用|利用|掲載|配布)期間|(?:加工|トリミング|転載|使用|利用).{0,12}(?:ng|お控え|ご遠慮)|'
        r'(?:\d{4}[年/-].{1,14}|\d{1,2}月\d{1,2}日)まで|'
        r'(?:まで|終了後).{0,12}(?:使用|利用|掲載|削除)|'
        r'使用できません|利用できません|可能では|利用可能か|使用可能か|'
        r'旧体制|過去の写真|メンバー個人|ソロ写真', value))
