"""Core snapshots and saved graphs retain grounded Phoenix references."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from langchain_core.runnables import RunnableLambda

from core.adapters.jetstream import JetStreamEngine
from core.domain.hierarchy_retrieval import ORIENTING_WHERE
from core.domain.retrieval_filters import FACTUAL_WHERE
from core.domain.routing import RetrievalProfile
from core.ports.query_router import RouteClass, RoutingDecision
from plugins.expert.plugin import ExpertPlugin
from plugins.ingest_space.plugin import IngestSpacePlugin
from tests.conftest import MockEmbeddingsPort, MockKnowledgeStorePort, MockLLMPort, make_input
from tests.core.test_ingestion_workers import deliver, ingestion_command, snapshot, worker_for
from tests.core.test_jetstream_ownership import admitted, command


GRAPH_PATH = Path(__file__).parents[1] / 'fixtures' / 'expert-retrieval.json'


@pytest.mark.parametrize('path', ['simple', 'flat', 'routing-fallback', 'detail-fallback', 'scoped'])
@pytest.mark.parametrize('selection', ['top-k', 'threshold', 'budget', 'empty-budget'])
async def test_snapshot_references_through_phoenix(path, selection):
    llm, store = MockLLMPort(response='Answer'), MockKnowledgeStorePort()
    prompts = []

    def answer(prompt):
        prompts.append(prompt.to_string())
        return 'Answer'

    llm._llm = RunnableLambda(answer)
    data = snapshot(documents=[
        {'id': 'empty-a', 'title': 'First document', 'source': '', 'type': 'callout',
         'content': 'First passage explains the launch schedule. Second passage records the launch owner.'},
        {'id': 'empty-b', 'title': 'Second document', 'source': '', 'type': 'callout',
         'content': 'The second document records the venue.'},
        {'id': 'shared-a', 'title': 'Third document', 'source': 'alkemio://private/shared', 'type': 'callout',
         'content': 'The third document records the budget.'},
        {'id': 'shared-b', 'title': 'Fourth document', 'source': 'alkemio://private/shared', 'type': 'callout',
         'content': 'The fourth document records the guests.'},
        {'id': 'dropped', 'title': 'Unused document', 'source': '', 'type': 'callout',
         'content': 'This passage should be dropped by the selection policy.'},
    ])
    ingest_command = ingestion_command('space')
    worker = worker_for('space', ingest_command)
    await deliver(worker, ingest_command, data, IngestSpacePlugin(
        llm, MockEmbeddingsPort(), store, summarize_enabled=False, chunk_size=55, chunk_overlap=0,
    ).handle)
    assert json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])['failed'] is False
    entries = store.collections[f'{data["bodyOfKnowledgeId"]}-knowledge']
    assert [entry['metadata']['documentId'] for entry in entries[:5]] == [
        'empty-a', 'empty-a', 'empty-b', 'shared-a', 'shared-b',
    ]
    if path == 'scoped':
        for entry in entries[:5]:
            entry['metadata']['subspaceId'] = 'selected-branch'
    if path in {'scoped', 'detail-fallback'}:
        entries.append({'id': 'route', 'document': 'Routing summary only', 'metadata': {
            'embeddingType': 'summary', 'subspaceId': 'selected-branch', 'title': 'Routing only',
        }})
    store.collections['unrelated-knowledge'] = [{
        'id': 'unrelated', 'document': 'Private unrelated passage',
        'metadata': {'title': 'Unrelated document'},
    }]
    options = {'score_threshold': .3, 'rerank_top_k': 5,
               'reranker': Mock(rerank=Mock(side_effect=lambda _query, docs, _scores: list(range(len(docs)))))}
    if selection == 'threshold':
        options['score_threshold'] = .75
    elif selection == 'budget':
        options['max_context_chars'] = 200
    elif selection == 'empty-budget':
        options['max_context_chars'] = 1
    expert = ExpertPlugin(llm, store, n_results=20,
                          hierarchical_retrieval_enabled=path not in {'simple', 'flat'}, **options)
    graph = json.loads(GRAPH_PATH.read_text()) if path != 'simple' else None
    query_data = {**admitted('expert'), 'message': 'What is the launch plan?',
                  'bodyOfKnowledgeID': data['bodyOfKnowledgeId'], 'promptGraph': graph,
                  'knowledgeRevision': data['knowledgeRevision']}
    response = None

    async def handle(event):
        nonlocal response
        response = await expert.handle(event)
        return response

    engine = JetStreamEngine('nats://test', 'http://core.test', 5, 'expert')
    engine.connection = Mock(is_connected=True)
    publish = AsyncMock()
    engine.connection.jetstream.return_value.publish = publish
    message = command('expert')
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _request: httpx.Response(200, json=query_data),
    )) as client:
        await engine.deliver(client, message, handle)
    message.ack_sync.assert_awaited_once()
    message.nak.assert_not_awaited()
    body = json.loads(publish.call_args.args[1])
    assert body['failed'] is False
    expected_titles = ['First document', 'Second document', 'Third document', 'Fourth document']
    if selection in {'threshold', 'budget'}:
        expected_titles = ['First document']
    elif selection == 'empty-budget':
        expected_titles = []
    assert body['body'] == 'Answer' + ('\n\nSources:\n' + '\n'.join(expected_titles) if expected_titles else '')
    context = prompts[-1] if graph else llm.calls[-1][0]['content']
    for title in expected_titles:
        assert title in context
    assert 'Unused document' not in context
    assert 'Routing only' not in context
    assert 'Unrelated document' not in context
    assert 'alkemio://' not in body['body']
    assert 'selected-branch' not in body['body']
    predicates = [call[3] for call in store.query_calls]
    if path == 'scoped':
        assert predicates[0] == ORIENTING_WHERE
        assert predicates[1]['$and'][-1] == {'subspaceId': {'$eq': 'selected-branch'}}
    else:
        assert predicates[-1] == FACTUAL_WHERE
    if path in {'routing-fallback', 'detail-fallback'}:
        assert len(predicates) == (2 if path == 'routing-fallback' else 3)
    # The public payload retains its established source shape and deduplication.
    assert response is not None
    serialized = json.loads(response.model_dump_json())
    assert set(serialized) == {
        'result', 'humanLanguage', 'resultLanguage', 'knowledgeLanguage',
        'originalResult', 'sources', 'threadId',
    }
    legacy_ids = ['empty-a', 'shared-a']
    if selection in {'threshold', 'budget'}:
        legacy_ids = ['empty-a']
    if selection == 'empty-budget' or (graph and path != 'scoped'):
        legacy_ids = []
    assert [source['documentId'] for source in serialized['sources']] == legacy_ids



@pytest.mark.parametrize('case', ['no-retrieve-node', 'empty-retrieval', 'skipped-retrieval'])
async def test_real_graph_without_context_has_no_phoenix_references(case):
    store, llm = MockKnowledgeStorePort(), MockLLMPort()
    llm._llm = RunnableLambda(lambda _prompt: 'Answer')
    graph = json.loads(GRAPH_PATH.read_text())
    if case == 'no-retrieve-node':
        graph['nodes'] = graph['nodes'][1:]
        graph['edges'] = [{'from': 'START', 'to': 'answer'}, {'from': 'answer', 'to': 'END'}]
    # Keep a nonempty collection so the fake store does not return canned results.
    store.collections['c-knowledge'] = [{'id': 'summary', 'document': 'Only routing content',
                                       'metadata': {'embeddingType': 'summary', 'title': 'Never used'}}]
    options = {}
    if case == 'skipped-retrieval':
        options['query_router'] = Mock(classify=Mock(return_value=RoutingDecision(RouteClass.CONVERSATIONAL, 'test')))
        options['routing_table'] = {RouteClass.CONVERSATIONAL: RetrievalProfile(False, 5, .3, 20000)}
    expert = ExpertPlugin(llm, store, **options)
    event = make_input(engine='expert', bodyOfKnowledgeID='c', message='thanks', promptGraph=graph)
    engine = JetStreamEngine('nats://test', 'http://core.test', 5, 'expert')
    engine.connection = Mock(is_connected=True)
    publish = AsyncMock()
    engine.connection.jetstream.return_value.publish = publish
    message = command('expert')
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _request: httpx.Response(200, json=event.model_dump()),
    )) as client:
        await engine.deliver(client, message, expert.handle)
    body = json.loads(publish.call_args.args[1])
    assert body['body'] == 'Answer'
    assert body['failed'] is False
    if case != 'empty-retrieval':
        assert not store.query_calls


@pytest.mark.parametrize('with_graph', [False, True])
@pytest.mark.parametrize('source', ['', 'alkemio://private/shared'])
async def test_colliding_document_titles_through_expert_and_connector(with_graph, source):
    store, llm = MockKnowledgeStorePort(), MockLLMPort(response='Answer')
    llm._llm = RunnableLambda(lambda _prompt: 'Answer')
    titles = [
        'C++ onboarding', 'C++ onboarding', '2027/28 Budget', 'Research + Development',
        'Roadmap #2', 'R&amp;D / Q2', '/srv/private/document',
        'A' * 200 + ' first', 'A' * 200 + ' second',
    ]
    entries = []
    for i, title in enumerate(titles):
        # Two retrieved passages per document exercise real expert chunk grouping.
        for chunk in range(2):
            entries.append({'id': f'chunk-{i}-{chunk}', 'document': 'Grounded passage.', 'metadata': {
                'documentId': f'private-document-{i}', 'source': source, 'title': title,
                'chunkIndex': chunk, 'embeddingType': 'chunk',
            }})
    store.collections['c-knowledge'] = entries
    expert = ExpertPlugin(llm, store, n_results=30, score_threshold=-2, rerank_top_k=30,
                          hierarchical_retrieval_enabled=False)
    query_data = {**admitted('expert'), 'bodyOfKnowledgeID': 'c',
                  'promptGraph': json.loads(GRAPH_PATH.read_text()) if with_graph else None}
    response = None

    async def handle(event):
        nonlocal response
        response = await expert.handle(event)
        return response

    engine = JetStreamEngine('nats://test', 'http://core.test', 5, 'expert')
    engine.connection = Mock(is_connected=True)
    publish = AsyncMock()
    engine.connection.jetstream.return_value.publish = publish
    message = command('expert')
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _request: httpx.Response(200, json=query_data),
    )) as client:
        await engine.deliver(client, message, handle)
    message.ack_sync.assert_awaited_once()
    message.nak.assert_not_awaited()
    body = json.loads(publish.call_args.args[1])
    assert body['failed'] is False
    assert body['body'] == 'Answer\n\nSources:\n' + '\n'.join([
        'C++ onboarding', 'C++ onboarding (2)', '2027/28 Budget', 'Research + Development',
        'Roadmap #2', 'R&D / Q2', 'A' * 159 + '…', 'A' * 156 + ' (2)',
    ])
    assert response is not None
    assert len(response._citation_sources) == len(titles)
    serialized = json.loads(response.model_dump_json())
    assert [item['documentId'] for item in serialized['sources']] == ([] if with_graph else ['private-document-0'])
    assert '_citation_sources' not in serialized


@pytest.mark.parametrize('engine,with_graph', [('expert', False), ('expert', True), ('guidance', False)])
@pytest.mark.parametrize('title', ['CI/CD', 'Design A = B', 'Research | Development', 'I/O', 'ci/cd', '猫/犬', 'CI/CD/QA', 'CI/CD.', 'Design A=B'])
async def test_admitted_display_punctuation_through_retrieval_and_completion(engine, with_graph, title):
    from plugins.guidance.plugin import DEFAULT_COLLECTIONS, GuidancePlugin

    llm, store = MockLLMPort(response='Answer'), MockKnowledgeStorePort()
    prompts = []

    def answer(prompt):
        prompts.append(prompt.to_string())
        return 'Answer'

    llm._llm = RunnableLambda(answer)
    if engine == 'expert':
        data = snapshot('knowledge_base', documents=[{
            'id': 'owned-post-id', 'title': title, 'source': 'alkemio://private/owned-post',
            'type': 'post', 'content': 'The admitted post supplies the answer: launch is Tuesday.',
        }])
        ingest_message = ingestion_command('space')
        await deliver(worker_for('space', ingest_message), ingest_message, data, IngestSpacePlugin(
            llm, MockEmbeddingsPort(), store, summarize_enabled=False,
        ).handle)
        plugin = ExpertPlugin(llm, store, hierarchical_retrieval_enabled=False)
        query_data = {**admitted(engine), 'bodyOfKnowledgeID': data['bodyOfKnowledgeId'],
                      'promptGraph': json.loads(GRAPH_PATH.read_text()) if with_graph else None}
        expected = title
    else:
        for collection in DEFAULT_COLLECTIONS:
            store.collections[collection] = [{
                'id': collection, 'document': 'The approved page supplies the answer: launch is Tuesday.',
                'metadata': {'title': title, 'source': 'https://welcome.alkem.io/start', 'embeddingType': 'chunk'},
            }]
        plugin = GuidancePlugin(llm, store)
        query_data = admitted(engine)
        expected = title + ' — https://welcome.alkem.io/start'

    worker = JetStreamEngine('nats://test', 'http://core.test', 5, engine)
    worker.connection = Mock(is_connected=True)
    publish = AsyncMock()
    worker.connection.jetstream.return_value.publish = publish
    message = command(engine)
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _request: httpx.Response(200, json=query_data),
    )) as client:
        await worker.deliver(client, message, plugin.handle)
    message.ack_sync.assert_awaited_once()
    message.nak.assert_not_awaited()
    body = json.loads(publish.call_args.args[1])
    assert body['failed'] is False
    assert body['body'] == 'Answer\n\nSources:\n' + expected
    assert store.query_calls
    context = prompts[-1] if with_graph else llm.calls[-1][0]['content']
    assert title in context and 'launch is Tuesday.' in context
