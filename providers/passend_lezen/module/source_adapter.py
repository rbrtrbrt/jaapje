"""Translate the authenticated website client to the provider's deterministic SourcePort.

No URL/title rediscovery, streaming fallback or write retries occur here. The client
owns authorized HTTP/browser access; this adapter owns exact domain identities and
honest capability/coverage translation. DAISY extraction is local complete validation.
"""
from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Mapping, Sequence
from datetime import date, timedelta
from pathlib import Path
from typing import Literal, cast

from . import source_models as m
from .contracts import ErrorCode, PLError, Retry, Unavailable
from .ports import (
    AccessReport,
    ArticleText,
    BlockKind,
    BookPackage,
    BookQuery,
    Clock,
    EditionContents,
    EditionDiscovery,
    EditionRequest,
    LendingAction,
    LendingOutcome,
    NewspaperCollection,
    NewspaperFormat,
    RemoteAspect,
    RemoteState,
    SourceCoverage,
    SourceEntity,
    SourceKey,
    SourcePage,
    SystemClock,
    TextBlock,
)
from .resolution import normalized, text_matches
from .source import PassendLezenSource
from .source_parsing import PUBLICATIONS

_FACETS = {
    'languages': 'languages__book', 'genres': 'genres__book', 'subjects': 'sisocodes__book',
    'audiences': 'agecategories__book', 'voice_types': 'types__voice',
    'available_since': 'creationdate__ranges', 'archive': 'is__archivedrecord',
    'in_production': 'in__production',
}
_LOCAL = {'publication_year', 'duration', 'due_before'}
_ERRORS: Mapping[m.ErrorKind, ErrorCode] = {
    m.ErrorKind.AUTHENTICATION: 'authentication_required', m.ErrorKind.ACCESS: 'access_denied',
    m.ErrorKind.NETWORK: 'network_error', m.ErrorKind.SOURCE: 'source_error',
    m.ErrorKind.STORAGE: 'storage_error', m.ErrorKind.QUOTA: 'quota_exceeded',
    m.ErrorKind.UNKNOWN_OUTCOME: 'outcome_unknown',
}
_STATES = {'loan': ('not_borrowed', 'borrowed'), 'wish': ('not_wished', 'wished'),
           'reservation': ('not_reserved', 'reserved'), 'subscription': ('not_subscribed', 'subscribed')}


class SourceAdapter:
    """Concrete SourcePort over a real ``PassendLezenSource`` (injected for testing).

    ``download_conditions_accepted`` is trusted installation/user policy, never
    supplied by the model. Remote renewal and source preview are not established.
    """
    def __init__(self, client: PassendLezenSource, *, clock: Clock | None = None,
                 download_conditions_accepted: bool = False) -> None:
        self.client = client
        self.clock = clock or SystemClock()
        self.download_conditions_accepted = download_conditions_accepted
        self._variants: dict[SourceKey, m.BookVariant] = {}
        self._entities: dict[SourceKey, SourceEntity] = {}
        self._editions: dict[SourceKey, m.EditionRef] = {}
        self._contents: dict[SourceKey, m.EditionContents] = {}
        self._packages: dict[SourceKey, BookPackage] = {}
        self._facets: tuple[m.Facet, ...] = ()

    async def _read[T](self, work: Awaitable[T]) -> T:
        try:
            return await work
        except m.PassendLezenError as exc:
            retry: Retry = 'reconcile' if exc.kind == m.ErrorKind.UNKNOWN_OUTCOME else (
                'backoff' if exc.kind in {m.ErrorKind.NETWORK, m.ErrorKind.QUOTA} else 'after_user_action'
            )
            raise PLError(_ERRORS[exc.kind], 'Passend Lezen kon deze bronactie niet afronden.',
                          reason=exc.reason, retry=retry) from None

    async def authenticate(self) -> None:
        await self._read(self.client.authenticate())

    def _remember(self, entity: SourceEntity) -> SourceEntity:
        self._entities[entity.key] = entity
        return entity

    def _book(self, detail: m.BookDetail, variant: m.BookVariant, loan: m.Loan | None = None) -> SourceEntity:
        key = SourceKey('book', (detail.record_id, variant.item_id))
        self._variants[key] = variant
        metadata: dict[str, object] = {
            'author': detail.author, 'description': detail.description, 'narrator': variant.voice,
            'voice_type': variant.narrator_gender, 'product_form': variant.form,
            'available': variant.available, 'in_production': variant.in_production,
            'public_url': f'https://www.passendlezen.nl/zoeken/boeken/{detail.record_id}',
            'source_properties': dict(detail.properties),
        }
        year = next((re.search(r'\b(1\d{3}|20\d{2})\b', value) for name,value in detail.properties
                     if normalized(name) in {'uitgave', 'jaar', 'publicatiejaar'}), None)
        if year is not None:
            metadata['publication_year'] = int(year.group(1))
        if loan is not None:
            metadata.update(loaned_on=loan.loaned_on.isoformat() if loan.loaned_on else None,
                            due_on=loan.due_on.isoformat() if loan.due_on else None)
        capabilities = {'borrow', 'wish_add', 'wish_remove', 'reserve', 'cancel_reservation'}
        if variant.downloadable:
            capabilities.add('download')
        if variant.returnable:
            capabilities.add('return')
        return self._remember(SourceEntity(key, detail.title, metadata,
            duration_seconds=variant.duration_seconds, capabilities=frozenset(capabilities)))

    @staticmethod
    def _spoken(variant: m.BookVariant) -> bool:
        return variant.category_code == 'as' and variant.digital and not variant.physical

    async def _detail(self, key: SourceKey) -> SourceEntity:
        if key.type != 'book' or len(key.parts) != 2 or not re.fullmatch(r'\d+\.\d+', key.parts[0]):
            raise Unavailable('unsupported_capability', detail='catalogue_identity_missing')
        detail = await self._read(self.client.book_detail(key.parts[0]))
        variant = next((v for v in detail.variants if v.item_id == key.parts[1] and self._spoken(v)), None)
        if variant is None:
            raise Unavailable('wrong_target_type', detail='exact_spoken_variant_absent')
        return self._book(detail, variant)

    async def book_detail(self, book: SourceKey) -> SourceEntity:
        return await self._detail(book)

    async def _catalogue_facets(self) -> tuple[m.Facet, ...]:
        page = await self._read(self.client.search_books(''))
        self._facets = page.facets
        return page.facets

    async def facets(self, kind: Literal['books','newspapers']) -> Mapping[str, object]:
        if kind == 'newspapers':
            return {'publications': [p.name for p in PUBLICATIONS.values()], 'formats': ['ekt']}
        facets = await self._catalogue_facets()
        return {name: [{'id': o.value, 'label': o.label, 'count': o.count} for o in facet.options]
                for name,field in _FACETS.items() for facet in facets if facet.field == field}

    async def _filter_facets(self, filters: Mapping[str, object]) -> dict[str, Sequence[str]]:
        requested = set(filters) - _LOCAL
        if not requested:
            return {}
        facets = {f.field: f for f in await self._catalogue_facets()}
        selected: dict[str, Sequence[str]] = {}
        for name in requested:
            field = _FACETS[name]
            facet = facets.get(field)
            if facet is None:
                raise Unavailable('unsupported_filter', field=name)
            raw = filters[name]
            values: list[object] = cast(list[object], raw) if isinstance(raw, list) else [raw]
            resolved: list[str] = []
            for value in values:
                sought = normalized(str(value).lower() if isinstance(value,bool) else value)
                option = next((o for o in facet.options if sought in {normalized(o.value), normalized(o.label)}),None)
                if option is None:
                    raise Unavailable('unsupported_filter', field=name, value=str(value),
                                      alternatives=[o.label for o in facet.options])
                resolved.append(option.value)
            selected[field] = resolved
        return selected

    @staticmethod
    def _predicate(entity: SourceEntity, query: BookQuery) -> bool | None:
        for name, text in query.search.items():
            haystack = (entity.label if name=='title' else entity.metadata.get('author') if name=='author'
                        else f'{entity.label} {entity.metadata.get("description", "")}')
            if haystack is None:
                return None
            if not text_matches(text, str(haystack)):
                return False
        for name,bounds in query.filters.items():
            if name == 'publication_year':
                year = entity.metadata.get('publication_year')
                if not isinstance(year,int):
                    return None
                limits=cast(dict[str,int],bounds)
                if year < limits.get('min',1000) or year > limits.get('max',9999):
                    return False
            elif name == 'duration':
                duration = entity.duration_seconds
                if duration is None:
                    return None
                limits=cast(dict[str,float],bounds)
                if duration < limits.get('min_source_seconds',0) or duration > limits.get('max_source_seconds',float('inf')):
                    return False
            elif name == 'due_before':
                due=entity.metadata.get('due_on')
                if not isinstance(due,str):
                    return None
                if due >= str(bounds):
                    return False
        return True

    async def search_books(self, query: BookQuery, page_token: str | None) -> SourcePage:
        unsupported = set(query.filters) - set(_FACETS) - _LOCAL
        if query.collection != 'catalogue':
            unsupported |= set(query.filters) - _LOCAL
        if unsupported:
            raise Unavailable('unsupported_filter', fields=sorted(unsupported))
        source_order = 'relevance' if query.order == 'source' else query.order
        if query.collection == 'catalogue' and source_order not in {o.value for o in m.SortOrder}:
            raise Unavailable('unsupported_filter', field='order', value=query.order)
        if query.collection != 'catalogue' and query.order not in {'source','title_asc','title_desc','author_asc','author_desc','due_date_asc','loan_date_desc','duration_asc','duration_desc'}:
            raise Unavailable('unsupported_filter', field='order', value=query.order)
        rows: list[SourceEntity] = []
        inaccessible=0
        if query.collection == 'catalogue':
            facets = await self._filter_facets(query.filters)
            page_number = int(page_token) if page_token else 1
            source_query=' '.join(query.search.values())
            page = await self._read(self.client.search_books(source_query,facets=facets,
                         order=m.SortOrder(source_order),page=page_number))
            self._facets=page.facets
            for summary in page.items:
                detail=await self._read(self.client.book_detail(summary.record_id))
                for variant in detail.variants:
                    if self._spoken(variant):
                        rows.append(self._book(detail,variant))
            examined=len(rows)
            exhausted=page.exhausted
            token=None if exhausted else str(page_number+1)
        else:
            if page_token is not None:
                raise Unavailable('expired_reference',reference=page_token)
            if query.collection == 'shelf':
                listed=await self._read(self.client.list_loans())
            elif query.collection == 'loan_history':
                listed=await self._read(self.client.list_loan_history())
            elif query.collection == 'wishes':
                listed=await self._read(self.client.list_wishes())
            else:
                listed=await self._read(self.client.list_reservations())
            for entry in listed:
                match=re.search(r'/boeken/(\d+\.\d+)',entry.public_path) if isinstance(entry,m.Loan) else None
                known=next((k for k in self._variants if k.parts[1]==entry.item_id),None)
                record=match.group(1) if match else known.parts[0] if known else ''
                if record:
                    detail=await self._read(self.client.book_detail(record))
                    variant=next((v for v in detail.variants if v.item_id==entry.item_id and self._spoken(v)),None)
                    if variant:
                        rows.append(self._book(detail,variant,entry if isinstance(entry,m.Loan) else None))
                elif entry.category_code=='as':
                    rows.append(self._remember(SourceEntity(SourceKey('book',('',entry.item_id)),entry.title,
                                                           {'author':entry.author,'catalogue_identity':'unknown'})))
                else:
                    inaccessible+=1
            examined=len(listed)
            exhausted=True
            token=None
        matched: list[SourceEntity]=[]
        unknown=0
        for entity in rows:
            verdict=self._predicate(entity,query)
            if verdict is None:
                unknown+=1
            elif verdict:
                matched.append(entity)
        if query.collection!='catalogue' and query.order!='source':
            key_name=('author' if query.order.startswith('author') else 'due_on' if query.order=='due_date_asc'
                      else 'loaned_on' if query.order=='loan_date_desc' else 'duration' if query.order.startswith('duration') else 'title')
            if any((e.duration_seconds if key_name=='duration' else e.label if key_name=='title' else e.metadata.get(key_name)) is None for e in matched):
                raise Unavailable('unsupported_filter',field='order',value=query.order,detail='missing_order_metadata')
            matched.sort(key=lambda e: str(e.label if key_name=='title' else e.metadata.get(key_name,'')) if key_name!='duration'
                         else cast(float,e.duration_seconds), reverse=query.order.endswith('desc'))
        return SourcePage(tuple(matched),SourceCoverage(examined,len(matched),unknown,inaccessible,exhausted,self.clock.now()),token)

    def _offer(self, publication: str, format: NewspaperFormat='ekt') -> m.Publication:
        offer=PUBLICATIONS.get(normalized(publication))
        if offer is None or format!='ekt':
            raise Unavailable('unsupported_capability',detail='publication_or_format_not_offered')
        return offer

    def _form(self, offer:m.Publication) -> SourceEntity:
        return self._remember(SourceEntity(SourceKey('publication_form',(offer.name,offer.format.value)),
                 f'{offer.name} (EKT)', publication=offer.name,format='ekt',
                 capabilities=frozenset({'subscribe','unsubscribe'})))

    async def newspapers(self, collection:NewspaperCollection, publications:tuple[str,...], format:NewspaperFormat|None) -> SourcePage:
        offers=[self._offer(p,format or 'ekt') for p in publications] if publications else list(PUBLICATIONS.values())
        if format is not None and format!='ekt':
            raise Unavailable('unsupported_capability',detail='spoken_newspaper_not_offered')
        if collection=='subscriptions':
            subscriptions=await self._read(self.client.list_subscriptions())
            codes={s.service_id.casefold().removesuffix('streaming') for s in subscriptions}
            offers=[p for p in offers if p.service_code.casefold() in codes]
        entities=tuple(self._form(p) for p in offers)
        return SourcePage(entities,SourceCoverage(len(offers),len(entities),exhausted=True,as_of=self.clock.now()))

    def _edition(self, edition:m.EditionRef) -> SourceEntity:
        if edition.format is not m.EditionFormat.EKT:
            raise Unavailable('unsupported_capability',detail='spoken_newspaper_not_offered')
        offer=self._offer(edition.publication)
        key=SourceKey('edition',(offer.name,'ekt',edition.item_id))
        self._editions[key]=edition
        return self._remember(SourceEntity(key,edition.label,parent=self._form(offer).key,
                    publication=offer.name,format='ekt',edition_date=edition.edition_date))

    async def discover_editions(self, publication:str, format:NewspaperFormat, request:EditionRequest) -> EditionDiscovery:
        offer=self._offer(publication,format)
        if request.mode=='exact':
            found: list[SourceEntity] = []
            for day in request.dates:
                result=await self._read(self.client.discover_newspaper_editions(offer.key,format=format,mode='exact',on=day))
                if result.status=='unknown':
                    return EditionDiscovery('failed',as_of=result.as_of,detail=result.reason)
                if result.status=='absent' or result.edition is None:
                    return EditionDiscovery('absent',as_of=result.as_of,detail=result.reason)
                found.append(self._edition(result.edition))
            return EditionDiscovery('found',tuple(found),as_of=self.clock.now())
        result=await self._read(self.client.discover_newspaper_editions(offer.key,format=format))
        if result.status=='unknown':
            return EditionDiscovery('failed',as_of=result.as_of,detail=result.reason)
        rows=sorted(result.listed,key=lambda e:e.edition_date or date.min)
        if request.mode=='latest':
            rows=[result.edition] if result.edition is not None else []
        elif request.mode=='latest_saturday':
            cutoff=request.local_today or self.clock.now().date()
            saturday=cutoff-timedelta(days=(cutoff.weekday()-5)%7)
            rows=[e for e in rows if e.edition_date==saturday]
        elif request.mode in {'previous','next','before'}:
            anchor=request.anchor_date
            if anchor is None:
                raise Unavailable('missing_context',detail='edition_anchor_required')
            rows=[e for e in rows if e.edition_date is not None and (e.edition_date>anchor if request.mode=='next' else e.edition_date<anchor)]
            rows=rows[:1] if request.mode=='next' else rows[-1:]
        elif request.mode=='range':
            rows=[e for e in rows if e.edition_date is not None and request.anchor_date is not None and request.through is not None
                  and request.anchor_date<=e.edition_date<=request.through]
        return EditionDiscovery('found' if rows else 'absent',tuple(self._edition(e) for e in rows),result.as_of)

    async def _edition_ref(self,key:SourceKey) -> m.EditionRef:
        edition_key=SourceKey('edition',key.parts[:3])
        cached=self._editions.get(edition_key)
        if cached is not None:
            return cached
        if len(key.parts)<3:
            raise Unavailable('expired_reference')
        result=await self._read(self.client.discover_newspaper_editions(self._offer(key.parts[0]).key,format=key.parts[1]))
        edition=next((e for e in result.listed if e.item_id==key.parts[2]),None)
        if edition is None:
            raise Unavailable('not_offline_ready',detail='exact_edition_no_longer_listed')
        self._edition(edition)
        return edition

    async def edition_contents(self, edition:SourceKey) -> EditionContents:
        ref=await self._edition_ref(edition)
        contents=await self._read(self.client.edition_contents(ref))
        domain=self._edition(ref)
        self._contents[domain.key]=contents
        groups: list[SourceEntity] = []
        articles: list[SourceEntity] = []
        for group in contents.groups:
            key=SourceKey('group',(*domain.key.parts,group.anchor))
            groups.append(self._remember(SourceEntity(key,group.label,parent=domain.key,
                    publication=domain.publication,format='ekt',edition_date=domain.edition_date)))
            for article in group.articles:
                articles.append(self._remember(SourceEntity(SourceKey('article',(*domain.key.parts,article.anchor)),
                    article.title,{'group_label':group.label,**({'item_type':'colofon'} if group.colophon else {})},
                    parent=key,publication=domain.publication,format='ekt',edition_date=domain.edition_date)))
        return EditionContents(domain,tuple(groups),tuple(articles),True)

    async def article_text(self,article:SourceKey) -> ArticleText:
        edition_key=SourceKey('edition',article.parts[:3])
        if edition_key not in self._contents:
            await self.edition_contents(edition_key)
        contents=self._contents[edition_key]
        texts=await self._read(self.client.article_text(contents,(article.parts[3],)))
        if len(texts)!=1 or texts[0].anchor!=article.parts[3] or texts[0].edition_item_id!=article.parts[2]:
            raise PLError('source_error','De artikelidentiteit wijkt af.',reason='source_drift')
        text=texts[0]
        kinds:dict[str,BlockKind]={'paragraph':'body','headline':'headline','byline':'byline','lead':'lead',
                                  'heading':'heading','caption':'caption','credit':'credit','subheadline':'heading'}
        complete=not text.unknown_roles and all(b.kind in kinds for b in text.blocks)
        blocks=tuple(TextBlock(b.block_id,kinds[b.kind],b.text) for b in text.blocks if b.kind in kinds)
        return ArticleText(article,text.version_id,blocks,complete)

    async def book_contents(self,book:SourceKey) -> tuple[SourceEntity,...]:
        package=self._packages.get(book)
        if package is None:
            raise Unavailable('unsupported_capability',detail='complete_daisy_required_for_navigation')
        return tuple(self._remember(SourceEntity(SourceKey('node',(*book.parts,node.node_key)),node.label,
                    {'kind':node.kind,'path':list(node.path),'start_seconds':node.start_seconds},parent=book,
                    version=package.source_version)) for node in package.nodes)

    async def remote_state(self,key:SourceKey,aspect:RemoteAspect) -> RemoteState:
        if aspect=='subscription':
            offer=self._offer(key.parts[0],cast(NewspaperFormat,key.parts[1]))
            rows=await self._read(self.client.list_subscriptions())
            present=any(s.service_id.casefold().removesuffix('streaming')==offer.service_code.casefold() for s in rows)
        elif aspect=='loan':
            present=any(loan.item_id==key.parts[-1] for loan in await self._read(self.client.list_loans()))
        else:
            rows=await self._read(self.client.list_wishes() if aspect=='wish' else self.client.list_reservations())
            present=any(r.item_id==key.parts[-1] for r in rows)
        return RemoteState(key,_STATES[aspect][int(present)],self.clock.now())

    async def access(self,key:SourceKey) -> AccessReport:
        if key.type in {'book','node','loan'}:
            book=SourceKey('book',key.parts[:2])
            state=await self.remote_state(book,'loan')
            entity=self._entities.get(book) or await self._detail(book)
            return AccessReport(state.state=='borrowed',state.as_of,'borrow',entity)
        offer=self._offer(key.parts[0],cast(NewspaperFormat,key.parts[1]))
        form=self._form(offer)
        state=await self.remote_state(form.key,'subscription')
        return AccessReport(state.state=='subscribed',state.as_of,'subscribe',form)

    async def lending(self,action:LendingAction,key:SourceKey) -> LendingOutcome:
        if action in {'subscribe','unsubscribe'}:
            offer=self._offer(key.parts[0],cast(NewspaperFormat,key.parts[1]))
            result=await self._read(self.client.subscribe(offer) if action=='subscribe' else self.client.unsubscribe(offer))
            aspect='subscription'
        elif action in {'return','renew'}:
            loan=next((item for item in await self._read(self.client.list_loans()) if item.item_id==key.parts[-1]),None)
            if loan is None:
                return LendingOutcome('not_committed','not_borrowed','not_borrowed','already_in_desired_state')
            if action=='renew':
                raise Unavailable('unsupported_capability',detail='renewal_not_offered')
            result=await self._read(self.client.return_loan(loan))
            aspect='loan'
        else:
            if key not in self._variants:
                await self._detail(key)
            variant=self._variants[key]
            actions={'borrow':self.client.borrow,'wish_add':self.client.add_wish,'wish_remove':self.client.remove_wish,
                     'reserve':self.client.reserve,'cancel_reservation':self.client.cancel_reservation}
            result=await self._read(actions[action](variant))
            aspect='loan' if action=='borrow' else 'wish' if action.startswith('wish') else 'reservation'
        absent,present=_STATES[aspect]
        return LendingOutcome(result.outcome,None if result.present_before is None else present if result.present_before else absent,
                              None if result.present_after is None else present if result.present_after else absent,result.detail)

    async def download_book(self,book:SourceKey,staging:Path) -> BookPackage:
        if not self.download_conditions_accepted:
            raise Unavailable('policy_required',detail='personal_download_conditions_not_accepted')
        loan=next((item for item in await self._read(self.client.list_loans()) if item.item_id==book.parts[-1]),None)
        if loan is None:
            raise PLError('access_denied','Dit exacte boek staat niet op de leenplank.',reason='loan_missing')
        if not loan.downloadable:
            raise Unavailable('no_download')
        artifact=await self._read(self.client.download_daisy(loan,staging,conditions_accepted=True))
        from .daisy_package import prepare_daisy
        package=await asyncio.to_thread(prepare_daisy,artifact,staging)
        self._packages[book]=package
        return package

    async def book_preview(self,book:SourceKey,staging:Path) -> BookPackage:
        raise Unavailable('source_preview_unavailable')
