"""Original synthetic fixtures, never copied portal HTML or photographs."""
from urllib.error import HTTPError, URLError
from unittest import TestCase
from unittest.mock import Mock,patch
from dataclasses import replace
from datetime import datetime,timezone,timedelta
from decimal import Decimal
from myoko_property_crawler.adapters import suumo,rakusumu
from myoko_property_crawler.adapters.portal_common import Card,price,area,location,photo,availability
from myoko_property_crawler.portal_live import crawl_portal,PortalClient
from myoko_property_crawler.portal_scope import JOETSU_SCOPE_VERSION
from myoko_property_crawler.duplicate_review import candidates,annotate
from myoko_property_crawler.changes import State,reconcile
from myoko_property_crawler.adapters.base import CrawlBatch
from myoko_property_crawler.customer import customer_properties,is_customer_eligible,customer_property
from myoko_property_crawler.database import prepare_sync
from myoko_property_crawler.daily import apply_live
from myoko_property_crawler.db_connection import PreflightError
from myoko_property_crawler.models import Property
from myoko_property_crawler.sources import valid_property_number
D=datetime(2026,10,29,tzinfo=timezone.utc)


def detail(adapter,identifier='90000001',status='',price='100万円',address='新潟県妙高市月岡2-1',**changes):
    values={'所在地':address,'物件所在地':address,'価格':price,'販売価格':price,'物件コード':identifier,'物件種別':'中古一戸建て','建物面積':'123.45m<sup>2</sup>','土地面積':'234.56㎡','築年月':'1980年2月','間取り':'4LDK','構造':'木造','物件名':'架空住宅','備考':'農地法許可要確認。','販売状況':status}
    values.update(changes)
    rows=''.join('<tr><th>'+k+'</th><td>'+v+'</td></tr>' for k,v in values.items())
    url=('https://suumo.jp/chukoikkodate/niigata/sc_myoko/nc_'+identifier+'/' if adapter is suumo else 'https://www.rakusumu.com/sale/detail/'+identifier)
    image=('https://img01.suumo.com/jj/resizeImage?src=gazo%2Fbukken%2F040%2FN010000%2Fimg%2F001%2F'+identifier+'%2F'+identifier+'_0001.jpg&amp;w=192&amp;h=144' if adapter is suumo else 'https://www.rakusumu.com/images/'+identifier[:5]+'/'+identifier+'/img_'+identifier+'_G_0_smd.JPG')
    return '<html><head><link rel="canonical" href="'+url+'"></head><body><h1>架空住宅</h1><img alt="現地外観写真" rel="'+image+'"><table>'+rows+'</table></body></html>'


def card(adapter,identifier=None):
    identifier=identifier or ('90000001' if adapter is suumo else '99999-900001')
    url=('https://suumo.jp/chukoikkodate/niigata/sc_myoko/nc_'+identifier+'/' if adapter is suumo else 'https://www.rakusumu.com/sale/detail/'+identifier)
    return Card(identifier,url,'架空住宅',1000000)


def index(adapter,identifiers,total=None,pages=(1,2)):
    total=total if total is not None else len(identifiers)
    if adapter is suumo:
        cards=''.join('<div class="property_unit"><h2 class="property_unit-title"><a href="'+card(adapter,i).url+'">架空住宅</a></h2><dl><dt>販売価格</dt><dd>100万円</dd></dl></div>' for i in identifiers)
        links=''.join('<a href="'+adapter.INDEXES[0]+'?page='+str(p)+'">'+str(p)+'</a>' for p in pages)
        return '<html><body><div class="pagination_set-hit">'+str(total)+'件</div><div class="pagination">'+links+'</div>'+'<div id="js-bukkenList">'+cards+'</div></body></html>'
    cards=''.join('<tbody class="over"><tr><td><h3>架空住宅</h3><a href="'+card(adapter,i).url+'">詳細</a><strong class="price">1,000,000</strong></td></tr></tbody>' for i in identifiers)
    links=''.join('<a href="/sale/area/list/3/'+str((p-1)*20)+'">'+str(p)+'</a>' for p in pages if p>1)
    return '<html><body><h1>妙高市、上越市の新築一戸建て一覧</h1><div class="pageNavi"><div class="num">'+str(total)+'件該当しました。</div>'+links+'</div><table>'+cards+'</table></body></html>'

class PortalTests(TestCase):
    def setUp(self):
        p=patch('socket.create_connection',side_effect=AssertionError('No network in fixture tests'));p.start();self.addCleanup(p.stop)
    @patch('myoko_property_crawler.portal_live.time.sleep')
    @patch('myoko_property_crawler.live.HTMLClient._read')
    def test_timeout_retry_is_paced_and_bounded(self, read, sleep):
        client = PortalClient('rakusumu')
        client.delay = 8
        url = rakusumu.INDEXES[0]
        read.side_effect = [TimeoutError(), 'html', URLError(TimeoutError()), 'html', TimeoutError()]
        for _ in range(2):
            self.assertEqual(client._read(url, 1000, 'text/html'), 'html')
        with self.assertRaisesRegex(ValueError, 'attempt 1'):
            client._read(url, 1000, 'text/html')
        self.assertEqual(read.call_count, 5)
        self.assertEqual([args.args for args in sleep.call_args_list], [(8,), (8,)])

    @patch('myoko_property_crawler.portal_live.time.sleep')
    @patch('myoko_property_crawler.live.HTMLClient._read')
    def test_persistent_timeout_or_source_refusal_stops_crawl(self, read, sleep):
        client = PortalClient('rakusumu')
        read.side_effect = TimeoutError()
        with self.assertRaisesRegex(ValueError, 'attempt 2'):
            client.start()
        for status in (403, 429):
            read.side_effect = HTTPError(client.robots, status, 'denied', {}, None)
            with self.assertRaises(HTTPError):
                client.start()
        self.assertEqual(read.call_count, 4)
        sleep.assert_called_once()

    def property(self,adapter=suumo,**kw):
        c=card(adapter);return adapter.parse_detail(c,detail(adapter,c.identifier,**kw),D)
    def test_source_scoped_ids_and_normalized_facts(self):
        for a in (suumo,rakusumu):
            p=self.property(a)
            self.assertEqual(p.asking_price_jpy,1000000);self.assertEqual(p.building_area_sqm,Decimal('123.45'))
            self.assertEqual(p.land_area_sqm,Decimal('234.56'));self.assertEqual(p.construction_date,'1980-02')
            self.assertEqual(p.area_en,'Tsukioka');self.assertEqual(p.source_property_id,card(a).identifier)
            self.assertTrue(valid_property_number(a.SOURCE,p.source_property_id));self.assertEqual(Property.from_dict(p.to_dict()),p)
            self.assertIsNone(p.description_ja);self.assertIn('農地法',p.source_facts['備考'])
            self.assertNotIn('agency_original_ja',customer_property(p))
    def test_rakusumu_detail_uses_published_total_and_preserves_floor_breakdown(self):
        observed = '1階 95.63㎡／2階 108.66㎡／3階 66.34㎡／計 270.63㎡／81.86坪'
        prop = self.property(rakusumu, 建物面積=observed)
        self.assertEqual(prop.building_area_sqm, Decimal('270.63'))
        self.assertEqual(prop.source_facts['建物面積'], observed)
        self.assertEqual(prop.land_area_sqm, Decimal('234.56'))
        self.assertEqual(prop.asking_price_jpy, 1000000)

    def test_rakusumu_building_area_distinguishes_totals_and_incomplete_breakdowns(self):
        for printed, expected in (
            ('１階 ９５．６３㎡／合計：２７０．６３ｍ²', Decimal('270.63')),
            ('1階 87.77㎡／計 87.77㎡', Decimal('87.77')),
            ('延べ床面積 123.45㎡（登記）', Decimal('123.45')),
            ('123.45m<sup>2</sup>（登記）', Decimal('123.45')),
            ('1階 95.63㎡', None),
            ('1階 95.63㎡／2階 108.66㎡', None),
            ('計 100㎡／計 150㎡', None),
            ('100㎡～120㎡', None),
        ):
            with self.subTest(printed=printed):
                self.assertEqual(self.property(rakusumu, 建物面積=printed).building_area_sqm, expected)

    def test_rakusumu_area_correction_updates_duplicate_review_without_price_or_discovery_changes(self):
        first = self.property(rakusumu, 建物面積='95.63㎡')
        competing = replace(self.property(), building_area_sqm=Decimal('270.63'))
        self.assertFalse(candidates(first, (competing,)))
        observed = D + timedelta(days=1)
        fixed = replace(self.property(rakusumu, 建物面積='1階 95.63㎡／計 270.63㎡'),
                        first_discovered_at=observed, last_checked_at=observed)
        result = reconcile(State((first,)), CrawlBatch('rakusumu', observed, (fixed,), True))
        corrected, = annotate(result.state.properties, (competing,))
        self.assertEqual(corrected.source_facts['duplicate_review_pending'], 'true')
        self.assertEqual(corrected.identity, first.identity)
        self.assertEqual(corrected.first_discovered_at, first.first_discovered_at)
        self.assertEqual(corrected.listing_status, first.listing_status)
        self.assertEqual(result.discovered, 0)
        self.assertEqual(result.status_changes, 0)
        self.assertEqual(result.price_changes, ())

    def test_only_covered_residential_sales(self):
        for a in (suumo,rakusumu):
            self.assertIsNone(self.property(a,address='新潟県長岡市月岡1'))
            for kind in ('売土地','賃貸一戸建て','店舗付住宅','収益物件','ペンション'):
                self.assertFalse(is_customer_eligible(self.property(a,物件種別=kind)))
            self.assertFalse(is_customer_eligible(self.property(a,建物面積='',構造='',間取り='')))
    def test_missing_or_range_price_is_null_never_zero(self):
        for raw in ('未定','価格応相談','100万円～200万円','相談','-'):self.assertIsNone(price(raw))
        self.assertEqual(price('0円'),0);self.assertEqual(price('１，２００万円'),12000000)
        self.assertEqual(area('123.45m 2 （登記）'),Decimal('123.45'))
        self.assertIsNone(area('100m2～120m2'))
    def test_restricted_and_unknown_statuses_fail_closed(self):
        for label in ('商談中','交渉中','成約済','売約済','掲載終了','内覧受付終了','独自の制限'):
            for a in (suumo,rakusumu):self.assertFalse(is_customer_eligible(self.property(a,status=label)),label)
        for label in ('','販売中','公開中'):
            self.assertTrue(is_customer_eligible(self.property(status=label)))
    def test_agency_office_never_replaces_property_address(self):
        p=self.property(rakusumu,所在地='新潟県長岡市事務所1')
        self.assertEqual(p.address,'新潟県妙高市月岡2-1');self.assertEqual(p.municipality,'Myoko')
    def test_occupancy_is_not_sale_status(self):
        self.assertTrue(is_customer_eligible(self.property(現況='居住中')))
    def test_images_match_source_and_listing(self):
        p=self.property();self.assertIsNotNone(p.main_image_url)
        self.assertIsNone(photo('suumo','90000002',p.main_image_url))
        self.assertIsNone(photo('suumo',p.source_property_id,p.main_image_url.replace('img01.suumo.com','evil.example')))
        self.assertIsNone(photo('suumo',p.source_property_id,p.main_image_url+'&redirect=https://evil.example'))
        r='https://www.rakusumu.com/images/99999/99999-900001/img_99999-900001_G_0_smd.JPG?u=123'
        self.assertEqual(photo('rakusumu','99999-900001',r),r)
        self.assertIsNone(photo('rakusumu','99999-900001',r.replace('_G_','_M_')))
        self.assertIsNone(photo('rakusumu','99999-900002',r))
        self.assertIsNone(customer_property(replace(p,main_image_url=None))['thumbnail_url'])
    def test_original_card_restriction_cannot_be_erased_by_detail(self):
        c=replace(card(suumo),label='交渉中')
        p=suumo.parse_detail(c,detail(suumo,c.identifier),D)
        self.assertFalse(is_customer_eligible(p))
    def test_identity_price_and_truncation_conflicts_abort(self):
        c=card(suumo)
        with self.assertRaises(ValueError):suumo.parse_detail(c,detail(suumo,'90000002'),D)
        with self.assertRaises(ValueError):suumo.parse_detail(c,detail(suumo,c.identifier,price='200万円'),D)
        with self.assertRaises(ValueError):suumo.parse_index(index(suumo,['90000001'])[:-7],suumo.INDEXES[0])
        with self.assertRaises(ValueError):rakusumu.parse_detail(card(rakusumu),detail(rakusumu,'99999-900002'),D)
    def test_multi_page_acquisition_is_atomic(self):
        a=suumo;base=a.INDEXES[0]
        client=Mock();client.fetch.side_effect=lambda u:index(a,['90000002'] if 'page=2' in u else ['90000001'],2)
        client.detail.side_effect=lambda c:detail(a,c.identifier)
        with patch.object(a,'INDEXES',(base,)):
            result=crawl_portal(State(),source='suumo',client=client)
        self.assertEqual(len(result.reconciliation.state.properties),2)
        self.assertEqual(len(customer_properties(result.reconciliation.state.properties)),2)
        self.assertEqual(client.detail.call_count,2)
    @patch('myoko_property_crawler.daily._apply')
    def test_rakusumu_total_change_rejects_snapshot_before_details(self, apply):
        base=rakusumu.INDEXES[0]
        client=Mock()
        client.fetch.side_effect=[index(rakusumu,['99999-900001'],2),
                                  index(rakusumu,['99999-900002'],3)]
        previous=self.property(rakusumu)
        state=State((previous,))
        with patch.object(rakusumu,'INDEXES',(base,)):
            with self.assertRaisesRegex(PreflightError,
                    r'Portal total changed during crawl .*Rakusumu Myoko category=3 page=2 initial=2 observed=3'):
                apply_live(Mock(),state,client=client,source_key='rakusumu')
        self.assertEqual([call.args[0] for call in client.fetch.call_args_list],
                         [base,rakusumu.page_url(base,2)])
        self.assertEqual(state.properties,(previous,))
        client.detail.assert_not_called()
        apply.assert_not_called()

    @patch('myoko_property_crawler.daily._apply')
    def test_rakusumu_same_count_index_replacement_still_fails_recheck(self, apply):
        base=rakusumu.INDEXES[0]
        client=Mock()
        client.fetch.side_effect=[index(rakusumu,[identifier],pages=(1,))
                                  for identifier in ('99999-900001','99999-900002')]
        client.detail.return_value=detail(rakusumu,'99999-900001')
        with patch.object(rakusumu,'INDEXES',(base,)):
            with self.assertRaisesRegex(PreflightError,
                    r'Portal index changed during detail acquisition .*Rakusumu Myoko category=3 page=1 initial=1 observed=1'):
                apply_live(Mock(),State(),client=client,source_key='rakusumu')
        client.detail.assert_called_once()
        self.assertEqual(client.fetch.call_count,2)
        apply.assert_not_called()

    def test_pagination_scope_and_duplicate_rejection(self):
        with self.assertRaises(ValueError):suumo.index_page('https://suumo.jp/jj/bukken/ichiran/JJ010FJ001/')
        with self.assertRaises(ValueError):rakusumu.index_page('https://www.rakusumu.com/sale/area/list/4')
        with self.assertRaises(ValueError):suumo.parse_index(index(suumo,['90000001','90000001']),suumo.INDEXES[0])
        with self.assertRaises(ValueError):rakusumu.parse_index(index(rakusumu,['99999-900001','99999-900001']),rakusumu.INDEXES[0])
    def test_partial_or_failed_crawl_preserves_state_and_other_sources(self):
        old=self.property();other=replace(old,source_key='myoko_akiya_bank',source_agency_name='Myoko Akiya Bank',source_property_id='999',original_listing_url='https://www.city.myoko.niigata.jp/fs/example.pdf')
        state=State((old,other));client=Mock();client.fetch.side_effect=ValueError('Request failed')
        with self.assertRaises(ValueError):crawl_portal(state,source='suumo',client=client)
        self.assertEqual(state.properties,(old,other))
        c=Mock();c.fetch.return_value=index(suumo,['90000001'],2,pages=(1,));
        with patch.object(suumo,'INDEXES',(suumo.INDEXES[0],)):
            with self.assertRaises(ValueError):crawl_portal(state,source='suumo',client=c)
        c.detail.assert_not_called()
    def test_repeat_price_missing_price_and_reactivation(self):
        p=self.property();s=reconcile(State(),CrawlBatch('suumo',D,(p,),True)).state
        self.assertEqual(reconcile(s,CrawlBatch('suumo',D,(p,),True)).state,s)
        later=D+timedelta(days=1);q=replace(p,last_checked_at=later,asking_price_jpy=900000,availability_status='under_negotiation',source_status_ja='交渉中')
        s2=reconcile(s,CrawlBatch('suumo',later,(q,),True)).state
        self.assertEqual(len(s2.price_changes),1);self.assertFalse(customer_properties(s2.properties))
        q=replace(q,last_checked_at=later+timedelta(days=1),asking_price_jpy=None,availability_status='sold',listing_status='sold',source_status_ja='成約済')
        s3=reconcile(s2,CrawlBatch('suumo',q.last_checked_at,(q,),True)).state;self.assertEqual(len(s3.price_changes),1)
        q=replace(p,last_checked_at=later+timedelta(days=2));s4=reconcile(s3,CrawlBatch('suumo',q.last_checked_at,(q,),True)).state
        self.assertEqual(len(customer_properties(s4.properties)),1)
    def test_duplicate_review_never_merges_locality_and_price_only(self):
        p=self.property();old=replace(p,source_key='rakusumu',source_property_id='99999-900001',original_listing_url='https://www.rakusumu.com/sale/detail/99999-900001')
        self.assertEqual(len(candidates(p,(old,))),1)
        weak=replace(old,address='妙高市月岡',building_area_sqm=None)
        self.assertFalse(candidates(p,(weak,)))
        two=annotate((p,old),());self.assertEqual(len(two),2);self.assertEqual(two[0].identity,p.identity)
        self.assertIn('review_required',two[0].source_facts['duplicate_candidates'])
        self.assertEqual(two[0].source_facts['duplicate_review_pending'],'false')
        self.assertEqual(two[1].source_facts['duplicate_review_pending'],'true')
        self.assertTrue(is_customer_eligible(two[0]));self.assertFalse(is_customer_eligible(two[1]))
        municipal=replace(old,source_key='myoko_akiya_bank')
        withheld=annotate((p,),(municipal,))[0]
        self.assertFalse(is_customer_eligible(withheld))
    def test_geography_is_anchored_to_property_address(self):
        from myoko_property_crawler.adapters.portal_common import geographic_scope
        self.assertEqual(geographic_scope('新潟県長岡市妙高市への案内')[1],'outside_coverage')
        self.assertEqual(geographic_scope('所在地不詳・妙高市近郊')[1],'unverified')
        with self.assertRaises(ValueError):self.property(address='所在地未確認')
        self.assertFalse(is_customer_eligible(replace(self.property(),municipality='Joetsu')))
        self.assertEqual(geographic_scope('長野県上水内郡飯綱町倉井100')[0],'Iizuna Town')
    def test_recommendations_are_not_inventory(self):
        markup=index(suumo,['90000001'],pages=(1,))
        recommendation='<div class="property_unit"><h2 class="property_unit-title"><a href="https://suumo.jp/chukoikkodate/niigata/sc_joetsu/nc_99999999/">Related property</a></h2></div>'
        markup=markup.replace('</body>',recommendation+'</body>')
        page=suumo.parse_index(markup,suumo.INDEXES[0])
        self.assertEqual([c.identifier for c in page.cards],['90000001'])
    def test_unknown_locations_are_preserved_for_review(self):
        p=self.property(address='長野県上水内郡信濃町大字未確認123')
        self.assertIsNone(p.area_en);self.assertEqual(p.area,'未確認');self.assertEqual(p.unmapped_locations,('未確認',))
        self.assertEqual(location('長野県上水内郡飯綱町倉井100')[2],'Kurai')
    def test_complete_snapshot_required_for_sync(self):
        p=annotate((self.property(),),())[0];self.assertEqual(len(prepare_sync(State((p,),(),{'suumo':D}),'suumo')[0]),1)
        with self.assertRaises(ValueError):prepare_sync(State((replace(p,source_facts={}),),(),{'suumo':D}),'suumo')
    def test_live_permission_gate_precedes_requests(self):
        with patch('myoko_property_crawler.portal_live.ACCESS_APPROVED',{'suumo':False,'rakusumu':False}):
            for source in ('suumo','rakusumu'):
                c=PortalClient(source)
                with patch.object(c,'_read') as read:
                    with self.assertRaises(ValueError):c.start()
                    read.assert_not_called()

    def test_portal_customer_scope_requires_fresh_joetsu_and_matching_address(self):
        myoko = self.property()
        shinano = self.property(address='長野県上水内郡信濃町野尻100')
        shinano = replace(shinano, original_listing_url=shinano.original_listing_url.replace(
            'niigata/sc_myoko', 'nagano/sc_kamiminochigun'))
        self.assertTrue(is_customer_eligible(myoko))
        self.assertTrue(is_customer_eligible(shinano))
        self.assertFalse(is_customer_eligible(self.property(rakusumu, address='信濃町野尻100')))
        for adapter in (suumo, rakusumu):
            joetsu = self.property(adapter, address='新潟県上越市高田1')
            joetsu = replace(joetsu, original_listing_url=joetsu.original_listing_url.replace('sc_myoko', 'sc_joetsu'))
            self.assertFalse(is_customer_eligible(joetsu))
            refreshed = replace(joetsu, source_facts={**joetsu.source_facts,
                                'portal_scope_version': JOETSU_SCOPE_VERSION})
            self.assertTrue(is_customer_eligible(refreshed))
            self.assertFalse(is_customer_eligible(replace(refreshed, address='新潟県長岡市上越市通り1')))
            self.assertFalse(is_customer_eligible(replace(refreshed, availability_status='under_negotiation')))
            self.assertFalse(is_customer_eligible(self.property(adapter, address='長野県上水内郡飯綱町倉井100')))
        self.assertFalse(is_customer_eligible(replace(refreshed, listing_status='not_found')))

    def test_joetsu_sale_indices_and_pagination_remain_scoped(self):
        urls = [u for u in suumo.INDEXES if 'sc_joetsu' in u]
        self.assertEqual(len(urls), 2)
        for url in urls:
            self.assertEqual(suumo.index_municipalities(url), {'Joetsu'})
            self.assertEqual(suumo.index_page(url + '?page=2'), 2)
        rakusumu_urls = [u for u in rakusumu.INDEXES if '15222' in u]
        self.assertEqual(len(rakusumu_urls), 2)
        for url in rakusumu_urls:
            next_page = rakusumu.page_url(url, 2)
            self.assertEqual(rakusumu.index_municipalities(next_page), {'Joetsu'})
            self.assertIn('/20?area%5B%5D=15222&sort=NEW', next_page)
        with self.assertRaises(ValueError):
            rakusumu.index_page(rakusumu_urls[0].replace('15222', '20583'))

    def test_joetsu_refresh_reuses_identity_and_protects_other_municipalities(self):
        from myoko_property_crawler.adapters.portal_common import Page

        base = self.property(address='新潟県上越市高田1')
        base = replace(base, original_listing_url=base.original_listing_url.replace('sc_myoko', 'sc_joetsu'))
        stale = replace(base, source_property_id='91000001',
                        original_listing_url=base.original_listing_url.replace('90000001', '91000001'))
        archived = replace(base, source_property_id='91000002', municipality='Iizuna Town',
                           address='長野県上水内郡飯綱町倉井3',
                           original_listing_url=base.original_listing_url.replace('niigata/sc_joetsu/nc_90000001',
                                                              'nagano/sc_kamiminochigun/nc_91000002'))
        state = State((base, stale, archived))
        page = Page((replace(card(suumo), url=base.original_listing_url, address=base.address),), 1, (1,))
        url = next(u for u in suumo.INDEXES if 'sc_joetsu' in u)
        client = Mock()
        client.fetch.return_value = 'mock HTML'
        client.detail.return_value = 'mock detail'
        with patch.object(suumo, 'INDEXES', (url,)), patch.object(suumo, 'parse_index', return_value=page), patch.object(
                suumo, 'parse_detail', side_effect=lambda c, h, observed: replace(
                    base, last_checked_at=observed, asking_price_jpy=900000)):
            result = crawl_portal(state, source='suumo', client=client).reconciliation
        refreshed, missing, retained = result.state.properties
        self.assertEqual(refreshed.identity, base.identity)
        self.assertEqual(refreshed.first_discovered_at, base.first_discovered_at)
        self.assertTrue(is_customer_eligible(refreshed))
        self.assertEqual(len(result.price_changes), 1)
        self.assertEqual(missing.listing_status.value, 'not_found')
        self.assertFalse(is_customer_eligible(missing))
        self.assertEqual(retained, archived)

        complete_state = State((refreshed, replace(stale, source_facts=refreshed.source_facts)))
        with patch.object(suumo, 'INDEXES', (url,)), patch.object(suumo, 'parse_index', return_value=page), patch.object(
                suumo, 'parse_detail', side_effect=lambda c, h, observed: replace(base, last_checked_at=observed)):
            with self.assertRaisesRegex(ValueError, 'Joetsu portal disappearance'):
                crawl_portal(complete_state, source='suumo', client=client)

    def test_joetsu_duplicate_review_preserves_identity_and_ignores_stale_competitors(self):
        base = self.property(rakusumu, address='上越市高田1')
        base = replace(base, source_facts={**base.source_facts, 'portal_scope_version': JOETSU_SCOPE_VERSION})
        s = self.property(address='〒943-0000 新潟県上越市高田1')
        s = replace(s, original_listing_url=s.original_listing_url.replace('sc_myoko', 'sc_joetsu'))
        self.assertFalse(candidates(base, [s]))
        refreshed = replace(s, source_facts={**s.source_facts, 'portal_scope_version': JOETSU_SCOPE_VERSION})
        self.assertTrue(candidates(base, [refreshed]))
        self.assertFalse(candidates(base, [replace(refreshed, listing_status='not_found')]))
        withheld, = annotate([base], [refreshed])
        self.assertEqual(withheld.identity, base.identity)
        self.assertFalse(is_customer_eligible(withheld))


    def test_unverified_rakusumu_joetsu_address_is_held_without_republishing_old_facts(self):
        from myoko_property_crawler.adapters.portal_common import Page, UnverifiedPortalAddress

        old = self.property(rakusumu, address='上越市高田1')
        c = card(rakusumu, '99999-900002')
        other = replace(old, source_property_id=c.identifier, original_listing_url=c.url)
        url = next(u for u in rakusumu.INDEXES if '15222' in u)
        page = Page((card(rakusumu), c), 2, (1,))
        client = Mock()
        def parse_detail(candidate, html, observed):
            if candidate.identifier == old.source_property_id:
                raise UnverifiedPortalAddress('Unverified property municipality')
            return replace(other, last_checked_at=observed)
        with patch.object(rakusumu, 'INDEXES', (url,)), patch.object(rakusumu, 'parse_index', return_value=page), patch.object(
                rakusumu, 'parse_detail', side_effect=parse_detail):
            result = crawl_portal(State((old,)), source='rakusumu', client=client)
        quarantined, fresh = result.reconciliation.state.properties
        self.assertEqual(quarantined.first_discovered_at, old.first_discovered_at)
        self.assertEqual(quarantined.address, old.address)
        self.assertEqual(quarantined.availability_status.value, 'unknown')
        self.assertFalse(is_customer_eligible(quarantined))
        self.assertTrue(is_customer_eligible(fresh))
        self.assertIn('unverified; withheld', result.warnings[0])
