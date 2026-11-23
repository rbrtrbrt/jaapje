"""SourcePort adapter semantics with a deterministic real-client substitute."""
from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from providers.passend_lezen.module import source_models as m
from providers.passend_lezen.module.contracts import PLError, Unavailable
from providers.passend_lezen.module.ports import BookQuery, EditionRequest, SourcePort
from providers.passend_lezen.module.source import PassendLezenSource
from providers.passend_lezen.module.source_adapter import SourceAdapter

NOW = datetime(2026, 11, 16, 8, tzinfo=UTC)
VARIANT = m.BookVariant('1001','1001','Gesproken boek','as',True,False,True,True,True,True,False,'Lezer','vrouw','10:00',600,'','')
DETAIL = m.BookDetail('2.10001','De Avond','Auteur','Beschrijving',(('Taal','Nederlands'),), (VARIANT,))
SUMMARY = m.BookSummary('2.10001','De Avond','Auteur','Beschrijving','/zoeken/boeken/2.10001',('AL',),('as',),('1001',),('Roman',),False,False)
EDITION = m.EditionRef('Trouw',m.EditionFormat.EKT,'real-edition-16','Trouw maandag',date(2026,11,16))

class Client(PassendLezenSource):
    def __init__(self):
        self.calls = []
        self.loans = ()
        self.outcome = 'committed'
        self.discovery_status = 'found'
    async def authenticate(self, *, force=False):
        self.calls.append('authenticate')
    async def search_books(self, query, *, facets=None, order=m.SortOrder.RELEVANCE, page=1):
        self.calls.append(('search',query, facets, order,page))
        return m.SearchPage(query,(),order,page,(SUMMARY,),1,30,(),True)
    async def book_detail(self, record_id):
        self.calls.append(('detail',record_id))
        return DETAIL
    async def list_loans(self):
        return self.loans
    async def list_subscriptions(self):
        return ()
    async def list_wishes(self):
        return ()
    async def list_reservations(self):
        return ()
    async def list_loan_history(self):
        return self.loans
    async def borrow(self, variant):
        self.calls.append(('borrow',variant.item_id))
        return m.MutationResult('borrow',variant.item_id,self.outcome,False,None if self.outcome=='unknown' else True,'timeout' if self.outcome=='unknown' else 'verified')
    async def discover_newspaper_editions(self, publication, *, format='ekt', mode='latest', on=None):
        self.calls.append(('discover',publication,mode,on))
        edition = EDITION if self.discovery_status=='found' and (on is None or on==EDITION.edition_date) else None
        return m.EditionDiscovery('trouw',m.EditionFormat.EKT,mode,on,self.discovery_status if on is None else ('found' if edition else 'absent'),edition,(EDITION,), 'index',NOW)
    async def edition_contents(self, edition):
        return m.EditionContents(edition,'source-identifier','Trouw',edition.edition_date,'text',(
            m.EditionGroup('g1','Voorpagina','Voorpagina',None,False,(m.ArticleRef('a1','Kabinet','a.smil','f1'),)),
        ))
    async def article_text(self, contents, anchors=None):
        return (m.ArticleText('Trouw',contents.edition.item_id,contents.declared_date,'Voorpagina','a1',(
            m.TextBlock('h','headline','h1','Kabinet'),m.TextBlock('p','paragraph','p','Volledige tekst'),
        ),'sha-exact'),)

async def test_catalogue_returns_exact_spoken_variant_and_ands_metadata_search():
    client = Client()
    adapter: SourcePort = SourceAdapter(client)
    page = await adapter.search_books(BookQuery('catalogue',search={'title':'avond','author':'Auteur'}),None)
    assert page.entities[0].key.parts == ('2.10001','1001')
    assert page.entities[0].metadata['author'] == 'Auteur'
    assert page.coverage.exhausted
    missed = await adapter.search_books(BookQuery('catalogue',search={'title':'avond','author':'Ander'}),None)
    assert missed.entities == ()

async def test_unsupported_filter_is_rejected_before_source_work():
    client = Client()
    with pytest.raises(Unavailable) as error:
        await SourceAdapter(client).search_books(BookQuery('catalogue',filters={'invented':['x']}),None)
    assert error.value.reason == 'unsupported_filter'
    assert client.calls == []

async def test_exact_edition_identity_and_typed_article_version_are_preserved():
    adapter = SourceAdapter(Client())
    found = await adapter.discover_editions('Trouw','ekt',EditionRequest('exact',dates=(EDITION.edition_date,)))
    contents = await adapter.edition_contents(found.editions[0].key)
    article = contents.articles[0]
    assert article.key.parts == ('Trouw','ekt','real-edition-16','a1')
    text = await adapter.article_text(article.key)
    assert text.version_id == 'sha-exact'
    assert [(b.kind,b.text) for b in text.blocks] == [('headline','Kabinet'),('body','Volledige tekst')]
    assert text.complete

async def test_discovery_unknown_is_not_reported_as_absent():
    client=Client()
    client.discovery_status='unknown'
    adapter=SourceAdapter(client)
    assert (await adapter.discover_editions('Trouw','ekt',EditionRequest('latest'))).outcome=='failed'
    client.discovery_status='found'
    missing=await adapter.discover_editions('Trouw','ekt',EditionRequest('exact',dates=(date(2026,11,1),)))
    assert missing.outcome=='absent'

async def test_uncertain_lending_is_preserved_and_never_repeated():
    client=Client()
    client.outcome='unknown'
    adapter=SourceAdapter(client)
    book=(await adapter.search_books(BookQuery('catalogue'),None)).entities[0]
    result=await adapter.lending('borrow',book.key)
    assert result.state=='unknown' and result.after is None
    assert [c for c in client.calls if c[0]=='borrow']==[('borrow','1001')]

async def test_download_conditions_are_required_before_acquisition(tmp_path:Path):
    client=Client()
    adapter=SourceAdapter(client)
    book=(await adapter.search_books(BookQuery('catalogue'),None)).entities[0]
    with pytest.raises(Unavailable) as error:
        await adapter.download_book(book.key,tmp_path)
    assert error.value.reason=='policy_required'

async def test_source_errors_keep_kind_without_leaking_capability_details():
    class Broken(Client):
        async def list_loans(self):
            raise m.NetworkError('safe source message',reason='transport',retry='later')
    with pytest.raises(PLError) as error:
        await SourceAdapter(Broken()).search_books(BookQuery('shelf'),None)
    assert error.value.code=='network_error'
    assert error.value.reason=='transport'
