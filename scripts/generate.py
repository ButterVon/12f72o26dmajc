"""Build publisher-specific RSS feeds from public article listings.

No article bodies are downloaded or republished. The collector uses the exposed
article-card fields and refuses unrelated links and unverified categories.
"""
from __future__ import annotations

import argparse
import html
import json
import mimetypes
import uuid
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from urllib.robotparser import RobotFileParser

UTC = timezone.utc
TCG = 'https://www.tcgplayer.com'
TCG_BASE = TCG + '/content/magic-the-gathering/articles/format/'
GOLDFISH_FEED = 'https://www.mtggoldfish.com/feed'
GOLDFISH_HOME = 'https://www.mtggoldfish.com/articles'
FORMATS = {'modern', 'commander', 'standard', 'pioneer', 'pauper', 'legacy', 'limited', 'premodern'}
BOT = 'PlaneswalkerRSS'
UA = BOT + '/1.2 (public article headline RSS collector)'
MAX_BYTES = 4_000_000
ARTICLE_PATH = re.compile(r'^/content/article/[^/]+/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/?$', re.I)
GOLDFISH_PATH = re.compile(r'^/articles/[^/]+/?$')
ID_PATTERN = re.compile(r'^[a-z0-9][a-z0-9-]{0,63}$')
XML_ATOM = 'http://www.w3.org/2005/Atom'
XML_DC = 'http://purl.org/dc/elements/1.1/'
XML_MEDIA = 'http://search.yahoo.com/mrss/'
ET.register_namespace('atom', XML_ATOM)
ET.register_namespace('dc', XML_DC)
ET.register_namespace('media', XML_MEDIA)

# Observed on the rendered Modern category page; read only article cards.
CARD_SELECTOR = '[data-testid="GridCard__GridArticleCard__title"]'
EXTRACT_CARDS = r'''() => [...document.querySelectorAll('[data-testid="GridCard__GridArticleCard__title"]')].map(title => {
  const card = title.closest('.martech-card');
  if (!card || !card.getClientRects().length) return null;
  const link = card.closest('a[href]');
  const text = s => card.querySelector(s)?.textContent?.trim() || '';
  const image = card.querySelector('[data-testid="GridCard__GridArticleCard__hero-image"]');
  return {
    title: title.textContent.trim(), url: link?.getAttribute('href') || '',
    format: text('[data-testid="RouterLink__FormatTag__format"]'),
    game: text('[data-testid="GridCard__GridArticleCard__vertical"]'),
    author: text('[data-testid="GridCard__GridArticleCard__author"]'),
    date: text('[data-testid="GridCard__GridArticleCard__date"]'),
    description: text('[data-testid="GridCard__GridArticleCard__description"]'),
    image: image?.getAttribute('data-src') || image?.currentSrc || image?.getAttribute('src') || ''
  };
}).filter(Boolean)'''

class SourceError(RuntimeError):
    pass


class SourceUnavailable(SourceError):
    pass


def tidy(value, limit=300):
    text = re.sub(r'\s+', ' ', str(value or '')).strip()
    return ''.join(c for c in text if ord(c) >= 32 and ord(c) not in (0xfffe, 0xffff))[:limit]


class TextOnly(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0
    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            self.hidden += 1
    def handle_endtag(self, tag):
        if tag in ('script', 'style') and self.hidden:
            self.hidden -= 1
    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain(value, limit=220):
    parser = TextOnly()
    parser.feed(value or '')
    return tidy(' '.join(parser.parts), limit)


def date_value(value):
    value = tidy(value, 120)
    for fmt in ('%b %d, %Y', '%B %d, %Y', '%Y-%m-%d'):
        try:
            # TCGplayer cards have only a calendar date, not a time of day.
            return datetime.strptime(value, fmt).replace(tzinfo=UTC)
        except ValueError:
            pass
    try:
        d = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        try:
            d = parsedate_to_datetime(value)
        except (ValueError, TypeError, OverflowError):
            return None
    if d is None:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=UTC)).astimezone(UTC)


def canonical(raw, base, hosts, pattern):
    try:
        url = urlsplit(urljoin(base, raw))
        if url.scheme != 'https' or url.hostname not in hosts or url.username or url.password or url.port not in (None, 443):
            return None
        match = pattern.fullmatch(url.path)
        if not match:
            return None
        cleaned = urlunsplit(('https', hosts[0], url.path.rstrip('/') + ('/' if pattern == ARTICLE_PATH else ''), '', ''))
        return cleaned, (match.group(1).lower() if pattern == ARTICLE_PATH else cleaned)
    except ValueError:
        return None


IMAGE_TYPES = {'image/jpeg', 'image/png', 'image/gif', 'image/webp', 'image/avif'}
IMAGE_HOSTS = {
    'tcgplayer': ('tcgplayer.com',),
    'mtggoldfish': ('mtggoldfish.com', 'mtggoldfish.s3.amazonaws.com', 'mtggoldfish.s3.us-east-1.amazonaws.com'),
}


def safe_image(raw, source_type='tcgplayer', base=None):
    """Resolve only publisher-owned HTTPS artwork URLs; never fetch arbitrary hosts."""
    try:
        raw = str(raw or '').strip()
        if not raw or len(raw) > 2000 or any(ord(c) < 33 for c in raw):
            return ''
        u = urlsplit(urljoin(base or '', raw))
        host = u.hostname or ''
        # TCGplayer's content CDN is on mktg-assets.tcgplayer.com.
        allowed = any(host == h or host.endswith('.' + h) for h in IMAGE_HOSTS[source_type])
        if u.scheme != 'https' or not allowed or u.username or u.password or u.port not in (None, 443):
            return ''
        path = u.path.lower()
        if not path or path.endswith(('.svg', '.ico')) or any(x in path for x in ('placeholder', 'tracking-pixel', 'spacer.gif')):
            return ''
        return urlunsplit((u.scheme, u.netloc, u.path, u.query, ''))
    except (ValueError, KeyError):
        return ''


def image_mime(url, declared=''):
    mime = str(declared or '').split(';', 1)[0].strip().lower()
    if mime in IMAGE_TYPES:
        return mime
    guessed = mimetypes.guess_type(urlsplit(url).path)[0]
    return guessed if guessed in IMAGE_TYPES else ''


def image_length(raw):
    try:
        n = int(raw)
        return n if 0 < n <= 100_000_000 else 0
    except (TypeError, ValueError):
        return 0


class ImageMetadata(HTMLParser):
    """Read only metadata and img attributes; never execute article HTML."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.og = []
        self.img = []
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'meta' and (a.get('property') or a.get('name') or '').lower() in ('og:image', 'og:image:secure_url', 'twitter:image', 'twitter:image:src'):
            self.og.append(a.get('content') or '')
        if tag == 'img':
            self.img.append(a.get('data-src') or a.get('src') or '')


def html_images(markup):
    p = ImageMetadata()
    p.feed(markup or '')
    return p


def feed_image(node, article_url):
    """Use explicit feed artwork first, then images in the short HTML preview."""
    offers = []
    for tag in ('content', 'thumbnail'):
        for el in node.findall(f'.//{{{XML_MEDIA}}}{tag}'):
            mime = el.get('type', '')
            if el.get('medium') in ('audio', 'video') or (mime and not mime.startswith('image/')):
                continue
            offers.append((el.get('url'), mime, el.get('fileSize')))
    for el in node.findall('enclosure') + node.findall(f'{{{XML_ATOM}}}link'):
        if el.tag.endswith('link') and el.get('rel') != 'enclosure':
            continue
        if el.get('type', '').startswith('image/'):
            offers.append((el.get('url') or el.get('href'), el.get('type'), el.get('length')))
    for tag in ('description', f'{{{XML_ATOM}}}summary', '{http://purl.org/rss/1.0/modules/content/}encoded', f'{{{XML_ATOM}}}content'):
        element = node.find(tag)
        if element is not None:
            # RSS HTML is normally escaped or CDATA; Atom XHTML can be nested.
            text = element.text or ''
            if len(element):
                text += ''.join(ET.tostring(child, encoding='unicode') for child in element)
            offers.extend((url, '', 0) for url in html_images(text).img)
            offers.extend((child.get('src'), '', 0) for child in element.iter() if child.tag.split('}')[-1] == 'img')
    for raw, mime, size in offers:
        url = safe_image(raw, 'mtggoldfish', article_url)
        if url:
            return {'image': url, 'image_type': image_mime(url, mime), 'image_length': image_length(size)}
    return {'image': ''}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def probe_image(url, source_type, robots):
    """Read response headers only. Never invent an enclosure byte length."""
    if not safe_image(url, source_type):
        return {}
    try:
        robots.check(url)
        request = Request(url, method='HEAD', headers={'User-Agent': UA, 'Accept': 'image/*', 'Accept-Encoding': 'identity'})
        with build_opener(NoRedirect()).open(request, timeout=8) as response:
            mime = response.headers.get_content_type()
            if mime not in IMAGE_TYPES:
                return {}
            size = image_length(response.headers.get('Content-Length'))
        return {'image_type': mime, 'image_length': size}
    except Exception:
        return {}


def enrich_image(row, source_type, robots, cached=None):
    """Best-effort OG fallback and HEAD metadata; retain valid prior artwork."""
    row = dict(row)
    cached = cached or {}
    url = safe_image(row.get('image'), source_type, row['url'])
    if not url:
        url = safe_image(cached.get('image'), source_type, row['url'])
    if not url:
        try:
            robots.check(row['url'])
            meta = html_images(fetch(row['url'], MAX_BYTES).decode('utf-8', 'replace'))
            url = next((u for raw in meta.og if (u := safe_image(raw, source_type, row['url']))), '')
        except Exception:
            pass
    row['image'] = url
    if url:
        if url == cached.get('image'):
            row['image_type'] = cached.get('image_type') or row.get('image_type', '')
            row['image_length'] = cached.get('image_length') or row.get('image_length', 0)
        row['image_type'] = image_mime(url, row.get('image_type'))
        if not image_length(row.get('image_length')) or not row['image_type']:
            row.update(probe_image(url, source_type, robots))
    return row


def tcg_items(rows, category):
    result = {}
    for row in rows:
        link = canonical(row.get('url', ''), TCG, ('www.tcgplayer.com', 'tcgplayer.com'), ARTICLE_PATH)
        published = date_value(row.get('date'))
        title = tidy(row.get('title'), 300)
        if not link or not published or not title:
            continue
        if tidy(row.get('format')).lower() != category or tidy(row.get('game')).lower() != 'magic: the gathering':
            continue
        url, article_id = link
        result[article_id] = {'id': article_id, 'url': url, 'title': title, 'published': published.isoformat(), 'category': category.title(), 'author': tidy(row.get('author'), 120), 'description': tidy(row.get('description'), 220), 'image': safe_image(row.get('image'), 'tcgplayer', url)}
    if not result:
        raise SourceError('No valid dated MTG article cards matching this category; preserving existing feed.')
    return ordered(result.values())


def node_text(node, *tags):
    for tag in tags:
        value = node.findtext(tag)
        if value:
            return value
    return ''


def goldfish_items(blob):
    root = ET.fromstring(blob)
    nodes = root.findall('./channel/item') if root.tag == 'rss' else root.findall(f'{{{XML_ATOM}}}entry')
    if not nodes:
        raise SourceError('MTGGoldfish returned no RSS/Atom entries.')
    result = {}
    for row in nodes:
        raw = node_text(row, 'link')
        if not raw:
            for link in row.findall(f'{{{XML_ATOM}}}link'):
                if link.get('rel', 'alternate') == 'alternate':
                    raw = link.get('href', '')
                    break
        link = canonical(raw, GOLDFISH_HOME, ('www.mtggoldfish.com', 'mtggoldfish.com'), GOLDFISH_PATH)
        title = tidy(node_text(row, 'title', f'{{{XML_ATOM}}}title'))
        published = date_value(node_text(row, 'pubDate', f'{{{XML_DC}}}date', f'{{{XML_ATOM}}}published'))
        if not link or not title or not published:
            continue
        url, article_id = link
        result[article_id] = {'id': article_id, 'url': url, 'title': title, 'published': published.isoformat(), 'category': 'Articles', 'author': tidy(node_text(row, f'{{{XML_DC}}}creator', f'{{{XML_ATOM}}}author/{{{XML_ATOM}}}name'), 120), 'description': plain(node_text(row, 'description', f'{{{XML_ATOM}}}summary')), **feed_image(row, url)}
    if not result:
        raise SourceError('No verified dated MTGGoldfish article links in native feed.')
    return ordered(result.values())


def ordered(items):
    return sorted(items, key=lambda item: (item['published'], item['id']), reverse=True)


def fetch(url, limit=MAX_BYTES):
    request = Request(url, headers={'User-Agent': UA, 'Accept': '*/*'})
    with urlopen(request, timeout=20) as response:
        if urlsplit(response.geturl()).hostname != urlsplit(url).hostname:
            raise SourceError('Unexpected redirect to another hostname.')
        data = response.read(limit + 1)
        if len(data) > limit:
            raise SourceError('Source response exceeds size limit.')
        return data


class Robots:
    def __init__(self):
        self.cache = {}
        self.last_request = {}
        self.errors = {}
    def check(self, url):
        u = urlsplit(url)
        robots_url = urlunsplit((u.scheme, u.netloc, '/robots.txt', '', ''))
        if robots_url in self.errors:
            raise SourceError(self.errors[robots_url])
        if robots_url not in self.cache:
            parser = RobotFileParser(robots_url)
            try:
                parser.parse(fetch(robots_url, 512_000).decode('utf-8', 'replace').splitlines())
            except HTTPError as e:
                if e.code in (404, 410):
                    parser.parse(['User-agent: *', 'Disallow:'])
                else:
                    self.errors[robots_url] = f'Cannot verify robots.txt: HTTP {e.code}'
                    raise SourceError(self.errors[robots_url]) from e
            except Exception as e:
                self.errors[robots_url] = 'Unable to verify publisher robots.txt: ' + tidy(str(e), 120)
                raise SourceError(self.errors[robots_url]) from e
            self.last_request[robots_url] = time.monotonic()
            self.cache[robots_url] = parser
        if not self.cache[robots_url].can_fetch(BOT, url):
            raise SourceError('Publisher robots.txt disallows this URL; collection skipped.')
        delay = max(10, self.cache[robots_url].crawl_delay(BOT) or 0)
        elapsed = time.monotonic() - self.last_request.get(robots_url, 0)
        if elapsed < delay:
            time.sleep(delay - elapsed)
        self.last_request[robots_url] = time.monotonic()


def source_url(source):
    if source['type'] == 'tcgplayer':
        return TCG_BASE + source['format']
    return GOLDFISH_FEED


def collect(source, robots, page, previous=None, cfg=None, now=None, test_mode=False):
    url = source_url(source)
    robots.check(url)
    if source['type'] == 'mtggoldfish':
        cards = goldfish_items(fetch(url))
        return prepare_artwork(cards, source, robots, previous, cfg, now, test_mode)
    response = page.goto(url, wait_until='domcontentloaded', timeout=45_000)
    if response and response.status in (401, 403, 429, 503):
        raise SourceUnavailable(f'Publisher returned HTTP {response.status}; no additional category requests this run.')
    if not response or response.status >= 400:
        raise SourceError(f'Article listing unavailable: HTTP {response.status if response else "unknown"}')
    if urlsplit(page.url).path.rstrip('/') != urlsplit(url).path.rstrip('/') or urlsplit(page.url).hostname not in ('www.tcgplayer.com', 'tcgplayer.com'):
        raise SourceError('Unexpected category-page redirect.')
    page.locator(CARD_SELECTOR).first.wait_for(state='visible', timeout=35_000)
    # Wait for the actual category heading as well as the cards, not a search result.
    expected = source['format'] + ' articles'
    page.get_by_role('heading', name=re.compile('^' + re.escape(expected) + '$', re.I)).first.wait_for(state='visible', timeout=15_000)
    cards = tcg_items(page.evaluate(EXTRACT_CARDS), source['format'])
    return prepare_artwork(cards, source, robots, previous, cfg, now, test_mode)


def valid_candidates(candidates, now):
    valid = []
    for item in candidates:
        published = date_value(item['published'])
        if published is not None and published <= now + timedelta(days=1):
            valid.append(item)
    if not valid:
        raise SourceError('All article dates are invalid or implausibly in the future.')
    return ordered(valid)


def prepare_artwork(cards, source, robots, previous, cfg, now, test_mode):
    if cfg is None or now is None:
        return cards
    previous = previous or {}
    valid = valid_candidates(cards, now)
    known = {x['id']: x for x in previous.get('items', [])}
    latest_cached = previous.get('latest_artwork', {})
    if latest_cached.get('id'):
        known.setdefault(latest_cached['id'], latest_cached)
    # Bound extra publisher/CDN requests to three articles per category; all
    # other entries keep their already-extracted thumbnail/metadata.
    eligible = [valid[0]]
    if not test_mode:
        draft = update(previous, cards, now, cfg)
        old_ids = set(known) | set(previous.get('published_ids', []))
        eligible += [x for x in draft['items'] if x['id'] not in old_ids and x['id'] != valid[0]['id']]
    enriched = {x['id']: enrich_image(x, source['type'], robots, known.get(x['id'])) for x in eligible[:3]}
    return [enriched.get(x['id'], x) for x in cards]


def artwork_fields(row):
    return {k: row[k] for k in ('id', 'image', 'image_type', 'image_length') if k in row}


def merge_artwork(existing, row):
    output = dict(existing)
    fields = artwork_fields(row)
    if fields.get('image') != existing.get('image'):
        output.pop('image_type', None)
        output.pop('image_length', None)
    output.update({k: v for k, v in fields.items() if k != 'id'})
    return output


def repost_artwork(previous, candidates, now, run_id, source_type='tcgplayer'):
    """A labeled, expiring test copy, separate from normal article history."""
    latest = valid_candidates(candidates, now)[0]
    if not safe_image(latest.get('image'), source_type, latest['url']):
        raise SourceError('No valid artwork URL found for the latest article; refusing an image test without artwork.')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', run_id):
        raise ValueError('Invalid artwork test run ID.')
    feed = dict(previous)
    prior_test = previous.get('image_test', {})
    if prior_test.get('run_id') == run_id:
        return feed
    feed['image_test'] = {'run_id': run_id, 'created': now.isoformat(), 'article': dict(latest)}
    feed['latest_artwork'] = artwork_fields(latest)
    feed['latest_title'] = latest['title']
    feed['latest_date'] = latest['published']
    feed['last_success'] = now.isoformat()
    feed['last_error'] = ''
    # Update artwork only on an original retained entry; never alter its GUID,
    # date, title, or seen/published history.
    feed['items'] = [merge_artwork(item, latest) if item['id'] == latest['id'] else item for item in previous.get('items', [])]
    return feed


def active_image_test(data, now):
    test = data.get('image_test') or {}
    created = date_value(test.get('created'))
    if created is None or now - created >= timedelta(hours=24):
        return None
    return test


def update(previous, candidates, now, cfg, *, test_latest=False):
    """Normal collection, or explicitly seed one real article without resetting history."""
    valid = valid_candidates(candidates, now)
    initial = previous.get('baseline') is None
    feed = dict(previous)
    seen = set(feed.get('seen', []))
    items = {item['id']: item for item in feed.get('items', [])}
    # Old v1.0 state has no published_ids; retain its currently published IDs.
    published_ids = set(feed.get('published_ids', [])) | set(items)
    if initial:
        feed['baseline'] = now.isoformat()
    if test_latest:
        latest = valid[0]
        # The regular baseline includes *all* existing cards. Manual mode may
        # intentionally publish a baseline article, but never reissue its ID.
        incoming = [] if latest['id'] in published_ids else [latest]
    elif initial:
        recent = [x for x in valid if date_value(x['published']) >= now - timedelta(days=cfg['initial_recent_days'])]
        incoming = recent[:cfg['initial_recent_count']]
    else:
        floor = max(date_value(feed['baseline']).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1), now - timedelta(days=cfg['max_new_age_days']))
        incoming = [x for x in valid if x['id'] not in seen and date_value(x['published']) >= floor]
    for item in incoming:
        items[item['id']] = item
    # Backfill artwork on already retained entries when available. Preserve
    # all original article metadata and stable GUIDs.
    for row in valid:
        existing = items.get(row['id'])
        if existing and row.get('image') and (not existing.get('image') or row.get('image_length') or row.get('image_type')):
            items[row['id']] = merge_artwork(existing, row)
    feed['latest_artwork'] = artwork_fields(valid[0])
    # On an initialized feed, testing only consumes the selected item. Other
    # newly discovered articles remain eligible for the next scheduled run.
    seen.update(x['id'] for x in (valid[:1] if test_latest and not initial else valid))
    published_ids.update(x['id'] for x in incoming)
    retained = ordered(items.values())[:cfg['max_items']]
    if test_latest and incoming and not any(x['id'] == incoming[0]['id'] for x in retained):
        raise SourceError('The latest listed article is older than the retained feed history; refusing a test that would not appear in RSS.')
    feed.update({'seen': sorted(seen), 'published_ids': sorted(published_ids), 'items': retained, 'last_success': now.isoformat(), 'latest_title': valid[0]['title'], 'latest_date': valid[0]['published'], 'last_error': '', 'new_count': len(incoming)})
    return feed


def validate_config(cfg):
    for key, low, high in [('initial_recent_count', 0, 5), ('initial_recent_days', 1, 14), ('max_new_age_days', 1, 30), ('max_items', 1, 100)]:
        if type(cfg.get(key)) is not int or not low <= cfg[key] <= high:
            raise ValueError(f'{key} must be an integer in [{low}, {high}]')
    ids = set()
    for src in cfg['sources']:
        if not ID_PATTERN.fullmatch(src['id']) or src['id'] in ids:
            raise ValueError('Invalid or duplicate feed ID: ' + src['id'])
        ids.add(src['id'])
        if src['type'] not in ('tcgplayer', 'mtggoldfish') or (src['type'] == 'tcgplayer' and src.get('format') not in FORMATS):
            raise ValueError('Unsupported source configuration: ' + src['id'])
        if type(src.get('enabled')) is not bool:
            raise ValueError('enabled must be true or false')
    if not any(x['enabled'] for x in cfg['sources']):
        raise ValueError('At least one source must be enabled.')


def select_collection_sources(active, test_source):
    """Only collect the requested source; all enabled feeds are still rendered."""
    if not test_source:
        return active
    selected = [src for src in active if src['id'] == test_source]
    if not selected:
        raise ValueError(f'Test source is unknown or disabled: {test_source}')
    return selected


def write_rss(path, source, data, base_url, now=None):
    root = ET.Element('rss', version='2.0')
    ch = ET.SubElement(root, 'channel')
    ET.SubElement(ch, 'title').text = source['title']
    ET.SubElement(ch, 'link').text = source_url(source) if source['type'] == 'tcgplayer' else GOLDFISH_HOME
    ET.SubElement(ch, 'description').text = 'New article links from ' + source['title'] + '. Unofficial feed.'
    ET.SubElement(ch, 'language').text = 'en-us'
    ET.SubElement(ch, 'ttl').text = '60'
    ET.SubElement(ch, f'{{{XML_ATOM}}}link', {'href': f'{base_url}/feeds/{source["id"]}.xml', 'rel': 'self', 'type':'application/rss+xml'})
    if data.get('last_success'):
        ET.SubElement(ch, 'lastBuildDate').text = format_datetime(date_value(data['last_success']), usegmt=True)
    test = active_image_test(data, now or datetime.now(UTC))
    entries = [(row, None) for row in data.get('items', [])]
    if test:
        entries.insert(0, (test['article'], test['run_id']))
    for row, test_id in entries:
        item = ET.SubElement(ch, 'item')
        for key in ('title', 'link'):
            ET.SubElement(item, key).text = ('[Artwork test] ' if test_id and key == 'title' else '') + row['title' if key == 'title' else 'url']
        ET.SubElement(item, 'guid', isPermaLink='false').text = source['type'] + ':' + row['id'] + (':artwork-test:' + test_id if test_id else '')
        ET.SubElement(item, 'pubDate').text = format_datetime(date_value(row['published']), usegmt=True)
        description = row['description'] or 'Read the original article at ' + ('TCGplayer' if source['type'] == 'tcgplayer' else 'MTGGoldfish') + '.'
        image = safe_image(row.get('image'), source['type'], row['url'])
        if image:
            description = html.escape(description) + '<br><img src="' + html.escape(image, quote=True) + '" alt="Article artwork">'
        ET.SubElement(item, 'description').text = description
        ET.SubElement(item, 'category').text = row['category']
        if row['author']:
            ET.SubElement(item, f'{{{XML_DC}}}creator').text = row['author']
        if image:
            ET.SubElement(item, f'{{{XML_MEDIA}}}thumbnail', url=image)
            attrs = {'url': image, 'medium': 'image'}
            mime = image_mime(image, row.get('image_type'))
            size = image_length(row.get('image_length'))
            if mime:
                attrs['type'] = mime
            if size:
                attrs['fileSize'] = str(size)
            ET.SubElement(item, f'{{{XML_MEDIA}}}content', attrs)
            if mime and size:
                ET.SubElement(item, 'enclosure', {'url': image, 'type': mime, 'length': str(size)})
    ET.indent(root)
    ET.ElementTree(root).write(path, encoding='utf-8', xml_declaration=True)


def write_index(path, cfg, state, base_url, now):
    esc = lambda x: html.escape(str(x or ''), quote=True)
    rows = []
    for source in cfg['sources']:
        if not source['enabled']:
            continue
        f = state.get(source['id'], {})
        initialized = bool(f.get('baseline'))
        error = f.get('last_error')
        label = 'Check failed' if error else ('Ready' if f.get('items') else 'Waiting for new articles' if initialized else 'Not initialized')
        status = 'bad' if error else 'ok' if f.get('items') else 'waiting'
        url = f'{base_url}/feeds/{source["id"]}.xml'
        latest = f.get('latest_title') or 'No article detected yet'
        date = (f.get('latest_date') or '')[:10]
        preview = f.get('latest_artwork') or next(iter(f.get('items', [])), {})
        image = safe_image(preview.get('image'), source['type'])
        thumb = f'<img class="thumb" src="{esc(image)}" alt="Latest article artwork" loading="lazy" referrerpolicy="no-referrer">' if image else '<p class="muted">No artwork URL available for this article.</p>' if f.get('latest_title') else ''
        test = active_image_test(f, now)
        test_note = '<p class="muted">Artwork test entry active (expires after 24 hours).</p>' if test else ''
        rows.append(f'''<article><div class="head"><h2>{esc(source['title'])}</h2><span class="{status}">{label}</span></div>{thumb}<p class="latest">{esc(latest)} {esc(date)}</p><p class="muted">{len(f.get('items', []))} published entries · Last successful check: {esc((f.get('last_success') or 'Never').replace('T', ' ')[:19])} UTC</p>{test_note}{f'<p class="error">{esc(error)}</p>' if error else ''}<div class="url"><input readonly aria-label="Feed URL for {esc(source['title'])}" value="{esc(url)}"><button type="button" onclick="copyFeed(this)">Copy RSS</button><a class="open" href="feeds/{source['id']}.xml">XML</a></div></article>''')
    path.write_text(f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>{esc(cfg['site_title'])}</title><style>
    :root{{color-scheme:dark;font-family:system-ui,sans-serif;background:#111318;color:#eef0f5}}*{{box-sizing:border-box}}body{{margin:0}}main{{max-width:1050px;margin:auto;padding:36px 22px 60px}}header{{margin-bottom:26px}}h1{{font-size:2rem;margin:0 0 8px}}h2{{font-size:1.05rem;margin:0}}p{{line-height:1.5;margin:9px 0}}.muted{{font-size:.84rem;color:#a4adbd}}.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,400px),1fr));gap:14px}}article{{border:1px solid #344056;background:#1b202a;padding:18px;border-radius:13px}}.head,.url{{display:flex;gap:8px;align-items:center;flex-wrap:wrap}}.head{{justify-content:space-between}}.head span{{font-size:.74rem;border-radius:999px;padding:5px 8px}}.ok{{background:#193c2b;color:#b2e9c3}}.waiting{{background:#3d331f;color:#ffe29c}}.bad,.error{{color:#ffb4bd}}.bad{{background:#451f2a}}.error{{font-size:.84rem}}.latest{{font-size:.94rem}}.thumb{{display:block;width:100%;aspect-ratio:16/9;object-fit:cover;border-radius:8px;margin-top:12px;background:#111318}}input{{flex:1;min-width:160px;background:#111318;color:#bdc7d9;border:1px solid #3d4659;padding:10px;border-radius:7px;font-size:12px}}button,.open{{background:#405c96;color:#fff;border:0;border-radius:7px;padding:10px 12px;font:inherit;font-size:.83rem;cursor:pointer;text-decoration:none}}.open{{background:#30394b}}footer{{margin-top:26px;color:#a4adbd;font-size:.8rem}}a{{color:#b5cbff}}button:focus-visible,a:focus-visible,input:focus-visible{{outline:2px solid #b5cbff}}</style></head><body><main><header><h1>{esc(cfg['site_title'])}</h1><p>Copy the RSS URL for each source into Readybot. Feeds contain new articles from the publisher's own listing.</p><p class="muted">Last collection attempt: {esc(now.strftime('%Y-%m-%d %H:%M UTC'))}. Scheduled hourly; actual updates may vary.</p></header><div class="grid">{''.join(rows)}</div><footer>Unofficial community project. Article rights remain with their publishers. Only headlines, short previews and links are shared.</footer></main><script>async function copyFeed(button){{const input=button.parentElement.querySelector('input');try{{await navigator.clipboard.writeText(input.value);button.textContent='Copied';setTimeout(()=>button.textContent='Copy RSS',1800)}}catch{{input.focus();input.select();button.textContent='Select & copy'}}}}</script></body></html>''', encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default='config.json')
    parser.add_argument('--state', default='state.json')
    parser.add_argument('--output', default='public')
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--test-source', default='', help='Publish at most one latest real article from this enabled source; leave other sources unchanged.')
    parser.add_argument('--repost-image', action='store_true', help='Deliberately publish a labeled artwork test copy with a separate GUID.')
    args = parser.parse_args()
    if args.repost_image and not args.test_source:
        parser.error('--repost-image requires --test-source')
    cfg = json.loads(Path(args.config).read_text(encoding='utf-8'))
    validate_config(cfg)
    base_url = args.base_url.rstrip('/')
    if urlsplit(base_url).scheme not in ('http', 'https') or not urlsplit(base_url).hostname:
        raise ValueError('Use an absolute HTTP(S) base URL.')
    state_path = Path(args.state)
    state = json.loads(state_path.read_text(encoding='utf-8')) if state_path.exists() else {'version': 1, 'feeds': {}}
    if state.get('version') != 1 or not isinstance(state.get('feeds'), dict):
        raise ValueError('Unsupported or corrupt state file; refusing to reset history.')
    from playwright.sync_api import sync_playwright
    now = datetime.now(UTC)
    robots = Robots()
    output = Path(args.output)
    (output / 'feeds').mkdir(parents=True, exist_ok=True)
    (output / '.nojekyll').touch()
    active = [s for s in cfg['sources'] if s['enabled']]
    collection_sources = select_collection_sources(active, args.test_source)
    statuses = []
    unavailable = {}
    with sync_playwright() as pw:
        browser = None
        page = None
        try:
            for src in collection_sources:
                previous = state['feeds'].get(src['id'], {})
                try:
                    if src['type'] in unavailable:
                        raise SourceError(unavailable[src['type']])
                    if src['type'] == 'tcgplayer' and page is None:
                        kwargs = {'headless': True}
                        if os.environ.get('CHROMIUM_PATH'):
                            kwargs['executable_path'] = os.environ['CHROMIUM_PATH']
                        browser = pw.chromium.launch(**kwargs)
                        context = browser.new_context()
                        # Article cards are text and markup; no images need to be downloaded.
                        context.route('**/*', lambda route: route.abort() if route.request.resource_type in ('image', 'media', 'font') else route.continue_())
                        page = context.new_page()
                    candidates = collect(src, robots, page, previous, cfg, now, bool(args.test_source))
                    if args.repost_image:
                        data = repost_artwork(previous, candidates, now, os.environ.get('GITHUB_RUN_ID') or uuid.uuid4().hex, src['type'])
                        message = f"ARTWORK TEST: {data['latest_title']} ({data['latest_date'][:10]}); temporary labeled test GUID; original date preserved"
                        if data.get('latest_artwork', {}).get('image_length'):
                            message += '; image enclosure metadata available'
                        else:
                            message += '; image URL available, enclosure length unverified (media fields and HTML image included)'
                    else:
                        data = update(previous, candidates, now, cfg, test_latest=bool(args.test_source))
                    if args.repost_image:
                        pass
                    elif args.test_source:
                        if data['new_count']:
                            message = f"TEST: 1 article added: {data['latest_title']} ({data['latest_date'][:10]})"
                        else:
                            message = f"TEST: latest article already published; no duplicate added: {data['latest_title']}"
                    else:
                        message = f'{len(candidates)} validated, {data["new_count"]} newly eligible'
                    print(src['id'] + ': ' + message, flush=True)
                    statuses.append((src['id'], message))
                except Exception as exc:
                    message = tidy(str(exc), 300) or type(exc).__name__
                    if args.test_source:
                        # Fail the manual workflow rather than deploy an empty
                        # or stale test and claim it succeeded. State is untouched.
                        print(f'::error title={src["id"]}::{message}', flush=True)
                        if os.environ.get('GITHUB_STEP_SUMMARY'):
                            with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as out:
                                out.write(f'## Manual test failed\n\n- **{src["id"]}**: {message}\n')
                        return 1
                    if isinstance(exc, SourceUnavailable):
                        unavailable[src['type']] = message
                    data = dict(previous, last_error=message, new_count=0)
                    print(f'::warning title={src["id"]}::{message}', flush=True)
                    statuses.append((src['id'], 'ERROR: ' + message))
                state['feeds'][src['id']] = data
                time.sleep(2)
        finally:
            if browser:
                browser.close()
    # Pages replaces the entire published artifact, so include *every* enabled
    # feed even when the manual test collected only one source.
    for src in active:
        write_rss(output / 'feeds' / (src['id'] + '.xml'), src, state['feeds'].get(src['id'], {}), base_url, now)
    write_index(output / 'index.html', cfg, state['feeds'], base_url, now)
    temp = state_path.with_suffix('.tmp')
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temp.replace(state_path)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as out:
            out.write('## Feed collection results\n\n')
            for src, message in statuses:
                out.write(f'- **{src}**: {message}\n')
    # A failed source is represented on the status page; previously published data remains.
    # The workflow still deploys so the status and other sources stay current.
    return 0


if __name__ == '__main__':
    sys.exit(main())
"""Build publisher-specific RSS feeds from public article listings.

No article bodies are downloaded or republished. The collector uses the exposed
article-card fields and refuses unrelated links and unverified categories.
"""
from __future__ import annotations

import argparse
import html
import json
import mimetypes
import uuid
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from urllib.robotparser import RobotFileParser

UTC = timezone.utc
TCG = 'https://www.tcgplayer.com'
TCG_BASE = TCG + '/content/magic-the-gathering/articles/format/'
GOLDFISH_FEED = 'https://www.mtggoldfish.com/feed'
GOLDFISH_HOME = 'https://www.mtggoldfish.com/articles'
FORMATS = {'modern', 'commander', 'standard', 'pioneer', 'pauper', 'legacy', 'limited', 'premodern'}
BOT = 'PlaneswalkerRSS'
UA = BOT + '/1.2 (public article headline RSS collector)'
MAX_BYTES = 4_000_000
ARTICLE_PATH = re.compile(r'^/content/article/[^/]+/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/?$', re.I)
GOLDFISH_PATH = re.compile(r'^/articles/[^/]+/?$')
ID_PATTERN = re.compile(r'^[a-z0-9][a-z0-9-]{0,63}$')
XML_ATOM = 'http://www.w3.org/2005/Atom'
XML_DC = 'http://purl.org/dc/elements/1.1/'
XML_MEDIA = 'http://search.yahoo.com/mrss/'
ET.register_namespace('atom', XML_ATOM)
ET.register_namespace('dc', XML_DC)
ET.register_namespace('media', XML_MEDIA)

# Observed on the rendered Modern category page; read only article cards.
CARD_SELECTOR = '[data-testid="GridCard__GridArticleCard__title"]'
EXTRACT_CARDS = r'''() => [...document.querySelectorAll('[data-testid="GridCard__GridArticleCard__title"]')].map(title => {
  const card = title.closest('.martech-card');
  if (!card || !card.getClientRects().length) return null;
  const link = card.closest('a[href]');
  const text = s => card.querySelector(s)?.textContent?.trim() || '';
  const image = card.querySelector('[data-testid="GridCard__GridArticleCard__hero-image"]');
  return {
    title: title.textContent.trim(), url: link?.getAttribute('href') || '',
    format: text('[data-testid="RouterLink__FormatTag__format"]'),
    game: text('[data-testid="GridCard__GridArticleCard__vertical"]'),
    author: text('[data-testid="GridCard__GridArticleCard__author"]'),
    date: text('[data-testid="GridCard__GridArticleCard__date"]'),
    description: text('[data-testid="GridCard__GridArticleCard__description"]'),
    image: image?.getAttribute('data-src') || image?.currentSrc || image?.getAttribute('src') || ''
  };
}).filter(Boolean)'''

class SourceError(RuntimeError):
    pass


class SourceUnavailable(SourceError):
    pass


def tidy(value, limit=300):
    text = re.sub(r'\s+', ' ', str(value or '')).strip()
    return ''.join(c for c in text if ord(c) >= 32 and ord(c) not in (0xfffe, 0xffff))[:limit]


class TextOnly(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0
    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            self.hidden += 1
    def handle_endtag(self, tag):
        if tag in ('script', 'style') and self.hidden:
            self.hidden -= 1
    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain(value, limit=220):
    parser = TextOnly()
    parser.feed(value or '')
    return tidy(' '.join(parser.parts), limit)


def date_value(value):
    value = tidy(value, 120)
    for fmt in ('%b %d, %Y', '%B %d, %Y', '%Y-%m-%d'):
        try:
            # TCGplayer cards have only a calendar date, not a time of day.
            return datetime.strptime(value, fmt).replace(tzinfo=UTC)
        except ValueError:
            pass
    try:
        d = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        try:
            d = parsedate_to_datetime(value)
        except (ValueError, TypeError, OverflowError):
            return None
    if d is None:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=UTC)).astimezone(UTC)


def canonical(raw, base, hosts, pattern):
    try:
        url = urlsplit(urljoin(base, raw))
        if url.scheme != 'https' or url.hostname not in hosts or url.username or url.password or url.port not in (None, 443):
            return None
        match = pattern.fullmatch(url.path)
        if not match:
            return None
        cleaned = urlunsplit(('https', hosts[0], url.path.rstrip('/') + ('/' if pattern == ARTICLE_PATH else ''), '', ''))
        return cleaned, (match.group(1).lower() if pattern == ARTICLE_PATH else cleaned)
    except ValueError:
        return None


IMAGE_TYPES = {'image/jpeg', 'image/png', 'image/gif', 'image/webp', 'image/avif'}
IMAGE_HOSTS = {
    'tcgplayer': ('tcgplayer.com',),
    'mtggoldfish': ('mtggoldfish.com', 'mtggoldfish.s3.amazonaws.com', 'mtggoldfish.s3.us-east-1.amazonaws.com'),
}


def safe_image(raw, source_type='tcgplayer', base=None):
    """Resolve only publisher-owned HTTPS artwork URLs; never fetch arbitrary hosts."""
    try:
        raw = str(raw or '').strip()
        if not raw or len(raw) > 2000 or any(ord(c) < 33 for c in raw):
            return ''
        u = urlsplit(urljoin(base or '', raw))
        host = u.hostname or ''
        # TCGplayer's content CDN is on mktg-assets.tcgplayer.com.
        allowed = any(host == h or host.endswith('.' + h) for h in IMAGE_HOSTS[source_type])
        if u.scheme != 'https' or not allowed or u.username or u.password or u.port not in (None, 443):
            return ''
        path = u.path.lower()
        if not path or path.endswith(('.svg', '.ico')) or any(x in path for x in ('placeholder', 'tracking-pixel', 'spacer.gif')):
            return ''
        return urlunsplit((u.scheme, u.netloc, u.path, u.query, ''))
    except (ValueError, KeyError):
        return ''


def image_mime(url, declared=''):
    mime = str(declared or '').split(';', 1)[0].strip().lower()
    if mime in IMAGE_TYPES:
        return mime
    guessed = mimetypes.guess_type(urlsplit(url).path)[0]
    return guessed if guessed in IMAGE_TYPES else ''


def image_length(raw):
    try:
        n = int(raw)
        return n if 0 < n <= 100_000_000 else 0
    except (TypeError, ValueError):
        return 0


class ImageMetadata(HTMLParser):
    """Read only metadata and img attributes; never execute article HTML."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.og = []
        self.img = []
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'meta' and (a.get('property') or a.get('name') or '').lower() in ('og:image', 'og:image:secure_url', 'twitter:image', 'twitter:image:src'):
            self.og.append(a.get('content') or '')
        if tag == 'img':
            self.img.append(a.get('data-src') or a.get('src') or '')


def html_images(markup):
    p = ImageMetadata()
    p.feed(markup or '')
    return p


def feed_image(node, article_url):
    """Use explicit feed artwork first, then images in the short HTML preview."""
    offers = []
    for tag in ('content', 'thumbnail'):
        for el in node.findall(f'.//{{{XML_MEDIA}}}{tag}'):
            mime = el.get('type', '')
            if el.get('medium') in ('audio', 'video') or (mime and not mime.startswith('image/')):
                continue
            offers.append((el.get('url'), mime, el.get('fileSize')))
    for el in node.findall('enclosure') + node.findall(f'{{{XML_ATOM}}}link'):
        if el.tag.endswith('link') and el.get('rel') != 'enclosure':
            continue
        if el.get('type', '').startswith('image/'):
            offers.append((el.get('url') or el.get('href'), el.get('type'), el.get('length')))
    for tag in ('description', f'{{{XML_ATOM}}}summary', '{http://purl.org/rss/1.0/modules/content/}encoded', f'{{{XML_ATOM}}}content'):
        element = node.find(tag)
        if element is not None:
            # RSS HTML is normally escaped or CDATA; Atom XHTML can be nested.
            text = element.text or ''
            if len(element):
                text += ''.join(ET.tostring(child, encoding='unicode') for child in element)
            offers.extend((url, '', 0) for url in html_images(text).img)
            offers.extend((child.get('src'), '', 0) for child in element.iter() if child.tag.split('}')[-1] == 'img')
    for raw, mime, size in offers:
        url = safe_image(raw, 'mtggoldfish', article_url)
        if url:
            return {'image': url, 'image_type': image_mime(url, mime), 'image_length': image_length(size)}
    return {'image': ''}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def probe_image(url, source_type, robots):
    """Read response headers only. Never invent an enclosure byte length."""
    if not safe_image(url, source_type):
        return {}
    try:
        robots.check(url)
        request = Request(url, method='HEAD', headers={'User-Agent': UA, 'Accept': 'image/*', 'Accept-Encoding': 'identity'})
        with build_opener(NoRedirect()).open(request, timeout=8) as response:
            mime = response.headers.get_content_type()
            if mime not in IMAGE_TYPES:
                return {}
            size = image_length(response.headers.get('Content-Length'))
        return {'image_type': mime, 'image_length': size}
    except Exception:
        return {}


def enrich_image(row, source_type, robots, cached=None):
    """Best-effort OG fallback and HEAD metadata; retain valid prior artwork."""
    row = dict(row)
    cached = cached or {}
    url = safe_image(row.get('image'), source_type, row['url'])
    if not url:
        url = safe_image(cached.get('image'), source_type, row['url'])
    if not url:
        try:
            robots.check(row['url'])
            meta = html_images(fetch(row['url'], MAX_BYTES).decode('utf-8', 'replace'))
            url = next((u for raw in meta.og if (u := safe_image(raw, source_type, row['url']))), '')
        except Exception:
            pass
    row['image'] = url
    if url:
        if url == cached.get('image'):
            row['image_type'] = cached.get('image_type') or row.get('image_type', '')
            row['image_length'] = cached.get('image_length') or row.get('image_length', 0)
        row['image_type'] = image_mime(url, row.get('image_type'))
        if not image_length(row.get('image_length')) or not row['image_type']:
            row.update(probe_image(url, source_type, robots))
    return row


def tcg_items(rows, category):
    result = {}
    for row in rows:
        link = canonical(row.get('url', ''), TCG, ('www.tcgplayer.com', 'tcgplayer.com'), ARTICLE_PATH)
        published = date_value(row.get('date'))
        title = tidy(row.get('title'), 300)
        if not link or not published or not title:
            continue
        if tidy(row.get('format')).lower() != category or tidy(row.get('game')).lower() != 'magic: the gathering':
            continue
        url, article_id = link
        result[article_id] = {'id': article_id, 'url': url, 'title': title, 'published': published.isoformat(), 'category': category.title(), 'author': tidy(row.get('author'), 120), 'description': tidy(row.get('description'), 220), 'image': safe_image(row.get('image'), 'tcgplayer', url)}
    if not result:
        raise SourceError('No valid dated MTG article cards matching this category; preserving existing feed.')
    return ordered(result.values())


def node_text(node, *tags):
    for tag in tags:
        value = node.findtext(tag)
        if value:
            return value
    return ''


def goldfish_items(blob):
    root = ET.fromstring(blob)
    nodes = root.findall('./channel/item') if root.tag == 'rss' else root.findall(f'{{{XML_ATOM}}}entry')
    if not nodes:
        raise SourceError('MTGGoldfish returned no RSS/Atom entries.')
    result = {}
    for row in nodes:
        raw = node_text(row, 'link')
        if not raw:
            for link in row.findall(f'{{{XML_ATOM}}}link'):
                if link.get('rel', 'alternate') == 'alternate':
                    raw = link.get('href', '')
                    break
        link = canonical(raw, GOLDFISH_HOME, ('www.mtggoldfish.com', 'mtggoldfish.com'), GOLDFISH_PATH)
        title = tidy(node_text(row, 'title', f'{{{XML_ATOM}}}title'))
        published = date_value(node_text(row, 'pubDate', f'{{{XML_DC}}}date', f'{{{XML_ATOM}}}published'))
        if not link or not title or not published:
            continue
        url, article_id = link
        result[article_id] = {'id': article_id, 'url': url, 'title': title, 'published': published.isoformat(), 'category': 'Articles', 'author': tidy(node_text(row, f'{{{XML_DC}}}creator', f'{{{XML_ATOM}}}author/{{{XML_ATOM}}}name'), 120), 'description': plain(node_text(row, 'description', f'{{{XML_ATOM}}}summary')), **feed_image(row, url)}
    if not result:
        raise SourceError('No verified dated MTGGoldfish article links in native feed.')
    return ordered(result.values())


def ordered(items):
    return sorted(items, key=lambda item: (item['published'], item['id']), reverse=True)


def fetch(url, limit=MAX_BYTES):
    request = Request(url, headers={'User-Agent': UA, 'Accept': '*/*'})
    with urlopen(request, timeout=20) as response:
        if urlsplit(response.geturl()).hostname != urlsplit(url).hostname:
            raise SourceError('Unexpected redirect to another hostname.')
        data = response.read(limit + 1)
        if len(data) > limit:
            raise SourceError('Source response exceeds size limit.')
        return data


class Robots:
    def __init__(self):
        self.cache = {}
        self.last_request = {}
        self.errors = {}
    def check(self, url):
        u = urlsplit(url)
        robots_url = urlunsplit((u.scheme, u.netloc, '/robots.txt', '', ''))
        if robots_url in self.errors:
            raise SourceError(self.errors[robots_url])
        if robots_url not in self.cache:
            parser = RobotFileParser(robots_url)
            try:
                parser.parse(fetch(robots_url, 512_000).decode('utf-8', 'replace').splitlines())
            except HTTPError as e:
                if e.code in (404, 410):
                    parser.parse(['User-agent: *', 'Disallow:'])
                else:
                    self.errors[robots_url] = f'Cannot verify robots.txt: HTTP {e.code}'
                    raise SourceError(self.errors[robots_url]) from e
            except Exception as e:
                self.errors[robots_url] = 'Unable to verify publisher robots.txt: ' + tidy(str(e), 120)
                raise SourceError(self.errors[robots_url]) from e
            self.last_request[robots_url] = time.monotonic()
            self.cache[robots_url] = parser
        if not self.cache[robots_url].can_fetch(BOT, url):
            raise SourceError('Publisher robots.txt disallows this URL; collection skipped.')
        delay = max(10, self.cache[robots_url].crawl_delay(BOT) or 0)
        elapsed = time.monotonic() - self.last_request.get(robots_url, 0)
        if elapsed < delay:
            time.sleep(delay - elapsed)
        self.last_request[robots_url] = time.monotonic()


def source_url(source):
    if source['type'] == 'tcgplayer':
        return TCG_BASE + source['format']
    return GOLDFISH_FEED


def collect(source, robots, page, previous=None, cfg=None, now=None, test_mode=False):
    url = source_url(source)
    robots.check(url)
    if source['type'] == 'mtggoldfish':
        cards = goldfish_items(fetch(url))
        return prepare_artwork(cards, source, robots, previous, cfg, now, test_mode)
    response = page.goto(url, wait_until='domcontentloaded', timeout=45_000)
    if response and response.status in (401, 403, 429, 503):
        raise SourceUnavailable(f'Publisher returned HTTP {response.status}; no additional category requests this run.')
    if not response or response.status >= 400:
        raise SourceError(f'Article listing unavailable: HTTP {response.status if response else "unknown"}')
    if urlsplit(page.url).path.rstrip('/') != urlsplit(url).path.rstrip('/') or urlsplit(page.url).hostname not in ('www.tcgplayer.com', 'tcgplayer.com'):
        raise SourceError('Unexpected category-page redirect.')
    page.locator(CARD_SELECTOR).first.wait_for(state='visible', timeout=35_000)
    # Wait for the actual category heading as well as the cards, not a search result.
    expected = source['format'] + ' articles'
    page.get_by_role('heading', name=re.compile('^' + re.escape(expected) + '$', re.I)).first.wait_for(state='visible', timeout=15_000)
    cards = tcg_items(page.evaluate(EXTRACT_CARDS), source['format'])
    return prepare_artwork(cards, source, robots, previous, cfg, now, test_mode)


def valid_candidates(candidates, now):
    valid = []
    for item in candidates:
        published = date_value(item['published'])
        if published is not None and published <= now + timedelta(days=1):
            valid.append(item)
    if not valid:
        raise SourceError('All article dates are invalid or implausibly in the future.')
    return ordered(valid)


def prepare_artwork(cards, source, robots, previous, cfg, now, test_mode):
    if cfg is None or now is None:
        return cards
    previous = previous or {}
    valid = valid_candidates(cards, now)
    known = {x['id']: x for x in previous.get('items', [])}
    latest_cached = previous.get('latest_artwork', {})
    if latest_cached.get('id'):
        known.setdefault(latest_cached['id'], latest_cached)
    # Bound extra publisher/CDN requests to three articles per category; all
    # other entries keep their already-extracted thumbnail/metadata.
    eligible = [valid[0]]
    if not test_mode:
        draft = update(previous, cards, now, cfg)
        old_ids = set(known) | set(previous.get('published_ids', []))
        eligible += [x for x in draft['items'] if x['id'] not in old_ids and x['id'] != valid[0]['id']]
    enriched = {x['id']: enrich_image(x, source['type'], robots, known.get(x['id'])) for x in eligible[:3]}
    return [enriched.get(x['id'], x) for x in cards]


def artwork_fields(row):
    return {k: row[k] for k in ('id', 'image', 'image_type', 'image_length') if k in row}


def merge_artwork(existing, row):
    output = dict(existing)
    fields = artwork_fields(row)
    if fields.get('image') != existing.get('image'):
        output.pop('image_type', None)
        output.pop('image_length', None)
    output.update({k: v for k, v in fields.items() if k != 'id'})
    return output


def repost_artwork(previous, candidates, now, run_id, source_type='tcgplayer'):
    """A labeled, expiring test copy, separate from normal article history."""
    latest = valid_candidates(candidates, now)[0]
    if not safe_image(latest.get('image'), source_type, latest['url']):
        raise SourceError('No valid artwork URL found for the latest article; refusing an image test without artwork.')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', run_id):
        raise ValueError('Invalid artwork test run ID.')
    feed = dict(previous)
    prior_test = previous.get('image_test', {})
    if prior_test.get('run_id') == run_id:
        return feed
    feed['image_test'] = {'run_id': run_id, 'created': now.isoformat(), 'article': dict(latest)}
    feed['latest_artwork'] = artwork_fields(latest)
    feed['latest_title'] = latest['title']
    feed['latest_date'] = latest['published']
    feed['last_success'] = now.isoformat()
    feed['last_error'] = ''
    # Update artwork only on an original retained entry; never alter its GUID,
    # date, title, or seen/published history.
    feed['items'] = [merge_artwork(item, latest) if item['id'] == latest['id'] else item for item in previous.get('items', [])]
    return feed


def active_image_test(data, now):
    test = data.get('image_test') or {}
    created = date_value(test.get('created'))
    if created is None or now - created >= timedelta(hours=24):
        return None
    return test


def update(previous, candidates, now, cfg, *, test_latest=False):
    """Normal collection, or explicitly seed one real article without resetting history."""
    valid = valid_candidates(candidates, now)
    initial = previous.get('baseline') is None
    feed = dict(previous)
    seen = set(feed.get('seen', []))
    items = {item['id']: item for item in feed.get('items', [])}
    # Old v1.0 state has no published_ids; retain its currently published IDs.
    published_ids = set(feed.get('published_ids', [])) | set(items)
    if initial:
        feed['baseline'] = now.isoformat()
    if test_latest:
        latest = valid[0]
        # The regular baseline includes *all* existing cards. Manual mode may
        # intentionally publish a baseline article, but never reissue its ID.
        incoming = [] if latest['id'] in published_ids else [latest]
    elif initial:
        recent = [x for x in valid if date_value(x['published']) >= now - timedelta(days=cfg['initial_recent_days'])]
        incoming = recent[:cfg['initial_recent_count']]
    else:
        floor = max(date_value(feed['baseline']).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1), now - timedelta(days=cfg['max_new_age_days']))
        incoming = [x for x in valid if x['id'] not in seen and date_value(x['published']) >= floor]
    for item in incoming:
        items[item['id']] = item
    # Backfill artwork on already retained entries when available. Preserve
    # all original article metadata and stable GUIDs.
    for row in valid:
        existing = items.get(row['id'])
        if existing and row.get('image') and (not existing.get('image') or row.get('image_length') or row.get('image_type')):
            items[row['id']] = merge_artwork(existing, row)
    feed['latest_artwork'] = artwork_fields(valid[0])
    # On an initialized feed, testing only consumes the selected item. Other
    # newly discovered articles remain eligible for the next scheduled run.
    seen.update(x['id'] for x in (valid[:1] if test_latest and not initial else valid))
    published_ids.update(x['id'] for x in incoming)
    retained = ordered(items.values())[:cfg['max_items']]
    if test_latest and incoming and not any(x['id'] == incoming[0]['id'] for x in retained):
        raise SourceError('The latest listed article is older than the retained feed history; refusing a test that would not appear in RSS.')
    feed.update({'seen': sorted(seen), 'published_ids': sorted(published_ids), 'items': retained, 'last_success': now.isoformat(), 'latest_title': valid[0]['title'], 'latest_date': valid[0]['published'], 'last_error': '', 'new_count': len(incoming)})
    return feed


def validate_config(cfg):
    for key, low, high in [('initial_recent_count', 0, 5), ('initial_recent_days', 1, 14), ('max_new_age_days', 1, 30), ('max_items', 1, 100)]:
        if type(cfg.get(key)) is not int or not low <= cfg[key] <= high:
            raise ValueError(f'{key} must be an integer in [{low}, {high}]')
    ids = set()
    for src in cfg['sources']:
        if not ID_PATTERN.fullmatch(src['id']) or src['id'] in ids:
            raise ValueError('Invalid or duplicate feed ID: ' + src['id'])
        ids.add(src['id'])
        if src['type'] not in ('tcgplayer', 'mtggoldfish') or (src['type'] == 'tcgplayer' and src.get('format') not in FORMATS):
            raise ValueError('Unsupported source configuration: ' + src['id'])
        if type(src.get('enabled')) is not bool:
            raise ValueError('enabled must be true or false')
    if not any(x['enabled'] for x in cfg['sources']):
        raise ValueError('At least one source must be enabled.')


def select_collection_sources(active, test_source):
    """Only collect the requested source; all enabled feeds are still rendered."""
    if not test_source:
        return active
    selected = [src for src in active if src['id'] == test_source]
    if not selected:
        raise ValueError(f'Test source is unknown or disabled: {test_source}')
    return selected


def write_rss(path, source, data, base_url, now=None):
    root = ET.Element('rss', version='2.0')
    ch = ET.SubElement(root, 'channel')
    ET.SubElement(ch, 'title').text = source['title']
    ET.SubElement(ch, 'link').text = source_url(source) if source['type'] == 'tcgplayer' else GOLDFISH_HOME
    ET.SubElement(ch, 'description').text = 'New article links from ' + source['title'] + '. Unofficial feed.'
    ET.SubElement(ch, 'language').text = 'en-us'
    ET.SubElement(ch, 'ttl').text = '60'
    ET.SubElement(ch, f'{{{XML_ATOM}}}link', {'href': f'{base_url}/feeds/{source["id"]}.xml', 'rel': 'self', 'type':'application/rss+xml'})
    if data.get('last_success'):
        ET.SubElement(ch, 'lastBuildDate').text = format_datetime(date_value(data['last_success']), usegmt=True)
    test = active_image_test(data, now or datetime.now(UTC))
    entries = [(row, None) for row in data.get('items', [])]
    if test:
        entries.insert(0, (test['article'], test['run_id']))
    for row, test_id in entries:
        item = ET.SubElement(ch, 'item')
        for key in ('title', 'link'):
            ET.SubElement(item, key).text = ('[Artwork test] ' if test_id and key == 'title' else '') + row['title' if key == 'title' else 'url']
        ET.SubElement(item, 'guid', isPermaLink='false').text = source['type'] + ':' + row['id'] + (':artwork-test:' + test_id if test_id else '')
        ET.SubElement(item, 'pubDate').text = format_datetime(date_value(row['published']), usegmt=True)
        description = row['description'] or 'Read the original article at ' + ('TCGplayer' if source['type'] == 'tcgplayer' else 'MTGGoldfish') + '.'
        image = safe_image(row.get('image'), source['type'], row['url'])
        if image:
            description = html.escape(description) + '<br><img src="' + html.escape(image, quote=True) + '" alt="Article artwork">'
        ET.SubElement(item, 'description').text = description
        ET.SubElement(item, 'category').text = row['category']
        if row['author']:
            ET.SubElement(item, f'{{{XML_DC}}}creator').text = row['author']
        if image:
            ET.SubElement(item, f'{{{XML_MEDIA}}}thumbnail', url=image)
            attrs = {'url': image, 'medium': 'image'}
            mime = image_mime(image, row.get('image_type'))
            size = image_length(row.get('image_length'))
            if mime:
                attrs['type'] = mime
            if size:
                attrs['fileSize'] = str(size)
            ET.SubElement(item, f'{{{XML_MEDIA}}}content', attrs)
            if mime and size:
                ET.SubElement(item, 'enclosure', {'url': image, 'type': mime, 'length': str(size)})
    ET.indent(root)
    ET.ElementTree(root).write(path, encoding='utf-8', xml_declaration=True)


def write_index(path, cfg, state, base_url, now):
    esc = lambda x: html.escape(str(x or ''), quote=True)
    rows = []
    for source in cfg['sources']:
        if not source['enabled']:
            continue
        f = state.get(source['id'], {})
        initialized = bool(f.get('baseline'))
        error = f.get('last_error')
        label = 'Check failed' if error else ('Ready' if f.get('items') else 'Waiting for new articles' if initialized else 'Not initialized')
        status = 'bad' if error else 'ok' if f.get('items') else 'waiting'
        url = f'{base_url}/feeds/{source["id"]}.xml'
        latest = f.get('latest_title') or 'No article detected yet'
        date = (f.get('latest_date') or '')[:10]
        preview = f.get('latest_artwork') or next(iter(f.get('items', [])), {})
        image = safe_image(preview.get('image'), source['type'])
        thumb = f'<img class="thumb" src="{esc(image)}" alt="Latest article artwork" loading="lazy" referrerpolicy="no-referrer">' if image else '<p class="muted">No artwork URL available for this article.</p>' if f.get('latest_title') else ''
        test = active_image_test(f, now)
        test_note = '<p class="muted">Artwork test entry active (expires after 24 hours).</p>' if test else ''
        rows.append(f'''<article><div class="head"><h2>{esc(source['title'])}</h2><span class="{status}">{label}</span></div>{thumb}<p class="latest">{esc(latest)} {esc(date)}</p><p class="muted">{len(f.get('items', []))} published entries · Last successful check: {esc((f.get('last_success') or 'Never').replace('T', ' ')[:19])} UTC</p>{test_note}{f'<p class="error">{esc(error)}</p>' if error else ''}<div class="url"><input readonly aria-label="Feed URL for {esc(source['title'])}" value="{esc(url)}"><button type="button" onclick="copyFeed(this)">Copy RSS</button><a class="open" href="feeds/{source['id']}.xml">XML</a></div></article>''')
    path.write_text(f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>{esc(cfg['site_title'])}</title><style>
    :root{{color-scheme:dark;font-family:system-ui,sans-serif;background:#111318;color:#eef0f5}}*{{box-sizing:border-box}}body{{margin:0}}main{{max-width:1050px;margin:auto;padding:36px 22px 60px}}header{{margin-bottom:26px}}h1{{font-size:2rem;margin:0 0 8px}}h2{{font-size:1.05rem;margin:0}}p{{line-height:1.5;margin:9px 0}}.muted{{font-size:.84rem;color:#a4adbd}}.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,400px),1fr));gap:14px}}article{{border:1px solid #344056;background:#1b202a;padding:18px;border-radius:13px}}.head,.url{{display:flex;gap:8px;align-items:center;flex-wrap:wrap}}.head{{justify-content:space-between}}.head span{{font-size:.74rem;border-radius:999px;padding:5px 8px}}.ok{{background:#193c2b;color:#b2e9c3}}.waiting{{background:#3d331f;color:#ffe29c}}.bad,.error{{color:#ffb4bd}}.bad{{background:#451f2a}}.error{{font-size:.84rem}}.latest{{font-size:.94rem}}.thumb{{display:block;width:100%;aspect-ratio:16/9;object-fit:cover;border-radius:8px;margin-top:12px;background:#111318}}input{{flex:1;min-width:160px;background:#111318;color:#bdc7d9;border:1px solid #3d4659;padding:10px;border-radius:7px;font-size:12px}}button,.open{{background:#405c96;color:#fff;border:0;border-radius:7px;padding:10px 12px;font:inherit;font-size:.83rem;cursor:pointer;text-decoration:none}}.open{{background:#30394b}}footer{{margin-top:26px;color:#a4adbd;font-size:.8rem}}a{{color:#b5cbff}}button:focus-visible,a:focus-visible,input:focus-visible{{outline:2px solid #b5cbff}}</style></head><body><main><header><h1>{esc(cfg['site_title'])}</h1><p>Copy the RSS URL for each source into Readybot. Feeds contain new articles from the publisher's own listing.</p><p class="muted">Last collection attempt: {esc(now.strftime('%Y-%m-%d %H:%M UTC'))}. Scheduled hourly; actual updates may vary.</p></header><div class="grid">{''.join(rows)}</div><footer>Unofficial community project. Article rights remain with their publishers. Only headlines, short previews and links are shared.</footer></main><script>async function copyFeed(button){{const input=button.parentElement.querySelector('input');try{{await navigator.clipboard.writeText(input.value);button.textContent='Copied';setTimeout(()=>button.textContent='Copy RSS',1800)}}catch{{input.focus();input.select();button.textContent='Select & copy'}}}}</script></body></html>''', encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default='config.json')
    parser.add_argument('--state', default='state.json')
    parser.add_argument('--output', default='public')
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--test-source', default='', help='Publish at most one latest real article from this enabled source; leave other sources unchanged.')
    parser.add_argument('--repost-image', action='store_true', help='Deliberately publish a labeled artwork test copy with a separate GUID.')
    args = parser.parse_args()
    if args.repost_image and not args.test_source:
        parser.error('--repost-image requires --test-source')
    cfg = json.loads(Path(args.config).read_text(encoding='utf-8'))
    validate_config(cfg)
    base_url = args.base_url.rstrip('/')
    if urlsplit(base_url).scheme not in ('http', 'https') or not urlsplit(base_url).hostname:
        raise ValueError('Use an absolute HTTP(S) base URL.')
    state_path = Path(args.state)
    state = json.loads(state_path.read_text(encoding='utf-8')) if state_path.exists() else {'version': 1, 'feeds': {}}
    if state.get('version') != 1 or not isinstance(state.get('feeds'), dict):
        raise ValueError('Unsupported or corrupt state file; refusing to reset history.')
    from playwright.sync_api import sync_playwright
    now = datetime.now(UTC)
    robots = Robots()
    output = Path(args.output)
    (output / 'feeds').mkdir(parents=True, exist_ok=True)
    (output / '.nojekyll').touch()
    active = [s for s in cfg['sources'] if s['enabled']]
    collection_sources = select_collection_sources(active, args.test_source)
    statuses = []
    unavailable = {}
    with sync_playwright() as pw:
        browser = None
        page = None
        try:
            for src in collection_sources:
                previous = state['feeds'].get(src['id'], {})
                try:
                    if src['type'] in unavailable:
                        raise SourceError(unavailable[src['type']])
                    if src['type'] == 'tcgplayer' and page is None:
                        kwargs = {'headless': True}
                        if os.environ.get('CHROMIUM_PATH'):
                            kwargs['executable_path'] = os.environ['CHROMIUM_PATH']
                        browser = pw.chromium.launch(**kwargs)
                        context = browser.new_context()
                        # Article cards are text and markup; no images need to be downloaded.
                        context.route('**/*', lambda route: route.abort() if route.request.resource_type in ('image', 'media', 'font') else route.continue_())
                        page = context.new_page()
                    candidates = collect(src, robots, page, previous, cfg, now, bool(args.test_source))
                    if args.repost_image:
                        data = repost_artwork(previous, candidates, now, os.environ.get('GITHUB_RUN_ID') or uuid.uuid4().hex, src['type'])
                        message = f"ARTWORK TEST: {data['latest_title']} ({data['latest_date'][:10]}); temporary labeled test GUID; original date preserved"
                        if data.get('latest_artwork', {}).get('image_length'):
                            message += '; image enclosure metadata available'
                        else:
                            message += '; image URL available, enclosure length unverified (media fields and HTML image included)'
                    else:
                        data = update(previous, candidates, now, cfg, test_latest=bool(args.test_source))
                    if args.repost_image:
                        pass
                    elif args.test_source:
                        if data['new_count']:
                            message = f"TEST: 1 article added: {data['latest_title']} ({data['latest_date'][:10]})"
                        else:
                            message = f"TEST: latest article already published; no duplicate added: {data['latest_title']}"
                    else:
                        message = f'{len(candidates)} validated, {data["new_count"]} newly eligible'
                    print(src['id'] + ': ' + message, flush=True)
                    statuses.append((src['id'], message))
                except Exception as exc:
                    message = tidy(str(exc), 300) or type(exc).__name__
                    if args.test_source:
                        # Fail the manual workflow rather than deploy an empty
                        # or stale test and claim it succeeded. State is untouched.
                        print(f'::error title={src["id"]}::{message}', flush=True)
                        if os.environ.get('GITHUB_STEP_SUMMARY'):
                            with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as out:
                                out.write(f'## Manual test failed\n\n- **{src["id"]}**: {message}\n')
                        return 1
                    if isinstance(exc, SourceUnavailable):
                        unavailable[src['type']] = message
                    data = dict(previous, last_error=message, new_count=0)
                    print(f'::warning title={src["id"]}::{message}', flush=True)
                    statuses.append((src['id'], 'ERROR: ' + message))
                state['feeds'][src['id']] = data
                time.sleep(2)
        finally:
            if browser:
                browser.close()
    # Pages replaces the entire published artifact, so include *every* enabled
    # feed even when the manual test collected only one source.
    for src in active:
        write_rss(output / 'feeds' / (src['id'] + '.xml'), src, state['feeds'].get(src['id'], {}), base_url, now)
    write_index(output / 'index.html', cfg, state['feeds'], base_url, now)
    temp = state_path.with_suffix('.tmp')
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temp.replace(state_path)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as out:
            out.write('## Feed collection results\n\n')
            for src, message in statuses:
                out.write(f'- **{src}**: {message}\n')
    # A failed source is represented on the status page; previously published data remains.
    # The workflow still deploys so the status and other sources stay current.
    return 0


if __name__ == '__main__':
    sys.exit(main())
