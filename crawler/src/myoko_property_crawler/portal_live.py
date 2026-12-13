"""Bounded robots-aware source acquisition; no media or private endpoints."""
from datetime import datetime,timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit,urlunsplit,parse_qs,urlencode
from urllib.robotparser import RobotFileParser
import time,json,hashlib,argparse
import sys
from pathlib import Path
from .adapters import suumo,rakusumu
from .adapters.base import CrawlBatch
from .changes import reconcile,State
from dataclasses import replace
from .portal_scope import SOURCE_MUNICIPALITIES, JOETSU_SCOPE_VERSION, joetsu_refreshed
from .adapters.portal_common import UnverifiedPortalAddress, geographic_scope
from .models import AvailabilityStatus, ListingStatus
from .live import HTMLClient,LiveResult

ADAPTERS={'suumo':suumo,'rakusumu':rakusumu}
# This decision is source-specific, user-confirmed on 2026-10-29. Robots still apply.
ACCESS_APPROVED={'suumo':True,'rakusumu':True}

class PortalClient(HTMLClient):
    def __init__(self,source,**kw):
        super().__init__(**kw);self.source=source;self.adapter=ADAPTERS[source]
        self.robots=self.adapter.BASE+'/robots.txt';self.delay=1
        self.timeout_retries_left = 2

    def _read(self, url, limit, content_type):
        # Retry only timed-out public GETs. Bound both the per-URL and crawl cost.
        for attempt in (1, 2):
            try:
                return super()._read(url, limit, content_type)
            except (TimeoutError, URLError) as error:
                if not isinstance(getattr(error, 'reason', error), TimeoutError):
                    raise
                message = f'{self.source} GET timed out after {self.timeout:g}s on attempt {attempt}: {url}'
                if attempt == 2 or self.timeout_retries_left == 0:
                    raise ValueError(message) from error
                print(message, file=sys.stderr, flush=True)
                self.timeout_retries_left -= 1
                time.sleep(max(self.delay, 5))

    def _allowed(self,url):
        if url==self.robots:return True
        try:self.adapter.index_page(url);return True
        except ValueError:pass
        try:self.adapter.listing(url);return True
        except ValueError:return False
    def start(self):
        if not ACCESS_APPROVED[self.source]:raise ValueError('Portal access/commercial permission missing')
        try:raw=self._read(self.robots,100000,'text/plain')
        except HTTPError as e:
            if e.code!=404:raise
            # A confirmed missing robots file imposes no path directives. 403,
            # 429, TLS/network failures and malformed 200 responses fail closed.
            raw='User-agent: *\nAllow: /'
        if 'user-agent:' not in raw.lower():raise ValueError('Malformed portal robots response')
        self.rules=RobotFileParser();self.rules.parse(raw.splitlines())
        rate=self.rules.request_rate(self.user_agent)
        self.delay=max(1,self.rules.crawl_delay(self.user_agent) or 0,rate.seconds/rate.requests if rate else 0)
        if self.delay>60:raise ValueError('Portal robots delay exceeds run ceiling')
    def fetch(self,url):
        if not self._allowed(url) or not self.rules.can_fetch(self.user_agent,url):raise ValueError('Portal robots/path disallows request')
        time.sleep(self.delay);return self._read(url,3000000,'text/html')
    def detail(self,card):
        # Rakusumu's public HTML content frame is the same listing, verified by
        # its published composite agency/listing code. Original URL stays /detail/.
        url=card.url.replace('/sale/detail/','/sale/fdetail/') if self.source=='rakusumu' else card.url
        return self.fetch(url)


def _index_change(message, source, url, initial, observed):
    if source == 'rakusumu':
        category, page, code = rakusumu.index_page(url)
        message += (f' [Rakusumu {rakusumu.AREA_CODES[code]} category={category} page={page}'
                    f' initial={initial.total} observed={observed.total}]')
    return ValueError(message)


def crawl_portal(state,*,source,client=None):
    adapter=ADAPTERS[source];client=client or PortalClient(source);client.start()
    supported = SOURCE_MUNICIPALITIES[source]
    index_coverage = set()
    checked=datetime.now(timezone.utc);cards={};card_coverage={};initial=[];summary={'archive_records':0,'land_excluded':0,'outside_coverage':0,'detail_records':0,'excluded_by_portal_scope':0,'unverified_joetsu_addresses':0}
    for index in adapter.INDEXES:
        index_municipalities = adapter.index_municipalities(index)
        index_coverage.update(supported & index_municipalities)
        first=adapter.parse_index(client.fetch(index),index);initial.append((index,first))
        total=first.total;pending=set(range(1,max(first.pages)+1));visited=set();seen=set()
        while pending:
            number=min(pending);pending.remove(number)
            url=(index if number==1 else (adapter.page_url(index,number) if source=='rakusumu' else index+'?page='+str(number)))
            page=first if number==1 else adapter.parse_index(client.fetch(url),url)
            if page.total != total:
                raise _index_change('Portal total changed during crawl', source, url, first, page)
            for card in page.cards:
                if card.identifier in seen:raise ValueError('Duplicate portal ID across pages')
                seen.add(card.identifier)
                if card.kind=='land':summary['land_excluded']+=1;continue
                municipality,certainty,_=geographic_scope(card.address)
                if certainty == 'verified':
                    if municipality not in supported:
                        summary['excluded_by_portal_scope'] += 1
                        continue
                    if municipality not in index_municipalities:
                        raise ValueError('Portal card municipality conflicts with its index')
                if card.identifier in cards and cards[card.identifier]!=card:raise ValueError('Conflicting portal identity across categories')
                cards[card.identifier]=card
                card_coverage[card.identifier] = card_coverage.get(card.identifier, index_municipalities) & index_municipalities
            visited.add(number);pending.update(set(range(1,max(page.pages)+1))-visited)
            if len(visited)+len(pending)>50 or len(cards)>600:raise ValueError('Portal request ceiling exceeded')
        if len(seen)!=total or visited!=set(range(1,max(visited)+1)):raise ValueError('Incomplete portal pagination')
        summary['archive_records']+=total
    props = []
    unverified = set()
    for card in cards.values():
        html = client.detail(card)
        summary['detail_records'] += 1
        try:
            prop = adapter.parse_detail(card, html, checked)
        except UnverifiedPortalAddress:
            if source != 'rakusumu' or card_coverage[card.identifier] != {'Joetsu'}:
                raise
            # The exact city filter and source ID are known, but the portal
            # publishes some unverified or transliterated property addresses.
            unverified.add(card.identifier)
            summary['unverified_joetsu_addresses'] += 1
            continue
        if prop is None:summary['outside_coverage']+=1
        elif prop.municipality not in supported:summary['excluded_by_portal_scope']+=1
        elif prop.municipality not in card_coverage[card.identifier]:
            raise ValueError('Portal detail municipality conflicts with its index')
        elif source == 'suumo' and not suumo.listing_municipality_matches(prop.original_listing_url, prop.municipality):
            raise ValueError('SUUMO listing URL conflicts with the verified property municipality')
        else:
            props.append(prop)
    for url,first in initial:
        current = adapter.parse_index(client.fetch(url), url)
        if current != first:
            raise _index_change('Portal index changed during detail acquisition', source, url, first, current)
    if not props:raise ValueError('Empty covered portal inventory requires review')
    for municipality in sorted(index_coverage):
        observed = {p.source_property_id for p in props if p.municipality == municipality}
        previous = {p.source_property_id for p in state.properties
                    if p.source_key == source and p.municipality == municipality
                    and p.listing_status == ListingStatus.ACTIVE
                    and (municipality != 'Joetsu' or joetsu_refreshed(p))}
        if (municipality == 'Joetsu' and not observed and not previous):
            raise ValueError('Empty initial Joetsu portal inventory requires review')
        if previous and len(previous - observed) / len(previous) > .25:
            raise ValueError(f'{municipality} portal disappearance exceeds 25%; no writes applied')
    feed_summary = json.dumps(summary, sort_keys=True)
    props = tuple(replace(p, source_facts={**p.source_facts,
        'portal_scope_version': JOETSU_SCOPE_VERSION if p.municipality == 'Joetsu' else '2026-10-29-myoko-shinano',
        'feed_summary': feed_summary}) for p in props)
    warnings = tuple(p.source_property_id + ': unknown status or residential classification'
                     for p in props if p.availability_status == AvailabilityStatus.UNKNOWN)
    warnings += tuple(identifier + ': Joetsu property address unverified; withheld'
                      for identifier in sorted(unverified))
    # A matching historical listing was observed, but its current geography
    # could not be verified. Retain its facts and put availability under review.
    quarantined = tuple(replace(p, listing_status=ListingStatus.ACTIVE,
                                availability_status=AvailabilityStatus.UNKNOWN,
                                source_status_ja='所在地確認中', last_checked_at=checked)
                        for p in state.properties if p.source_key == source
                        and p.municipality == 'Joetsu' and p.source_property_id in unverified
                        and p.listing_status not in {ListingStatus.SOLD, ListingStatus.WITHDRAWN})
    # Only the fully checked indices can establish absence. Preserve other rows,
    # while matching refreshed listings back to their original source IDs.
    observed_ids = {p.source_property_id for p in props}
    archived = tuple(p for p in state.properties if p.source_key == source
                     and p.municipality not in index_coverage
                     and p.source_property_id not in observed_ids)
    archived_ids={p.identity for p in archived}
    scoped=replace(state,properties=tuple(p for p in state.properties if p.identity not in archived_ids))
    result=reconcile(scoped,CrawlBatch(source,checked,props+quarantined,True))
    result=replace(result,state=replace(result.state,properties=result.state.properties+archived))
    return LiveResult(result,True,warnings,len(props))


def crawl_suumo(state,*,client=None):return crawl_portal(state,source='suumo',client=client)
def crawl_rakusumu(state,*,client=None):return crawl_portal(state,source='rakusumu',client=client)


def main(argv=None):
    from .storage import load_state,save_state
    from .customer import customer_properties
    a=argparse.ArgumentParser(description='Full validated portal crawl to local state; never writes database')
    a.add_argument('--source',choices=tuple(ADAPTERS),required=True);a.add_argument('--output',type=Path,required=True)
    args=a.parse_args(argv);previous=load_state(args.output) if args.output.exists() else State()
    result=crawl_portal(previous,source=args.source);state=result.reconciliation.state;save_state(args.output,state)
    print(json.dumps({'source':args.source,'internal':len(state.properties),'eligible':len(customer_properties(state.properties)),'images':sum(p.main_image_url is not None for p in state.properties),'warnings':result.warnings,'feed_summary':json.loads(state.properties[0].source_facts['feed_summary'])},ensure_ascii=False))
    return 0
if __name__=='__main__':raise SystemExit(main())
