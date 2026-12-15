"""Phoenix text completions retain useful retrieval references without metadata leaks."""

import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from core.adapters.jetstream import JetStreamEngine, _query_body
from core.events.response import Response, Source
from tests.core.test_jetstream_ownership import admitted, command


async def completion(plugin, result, sources):
    engine = JetStreamEngine('nats://test', 'http://core.test', 5, plugin)
    engine.connection = Mock(is_connected=True)
    publish = AsyncMock()
    engine.connection.jetstream.return_value.publish = publish
    message = command(plugin)
    handle = AsyncMock(return_value=Response(result=result, sources=sources, thread_id='same-thread'))
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _request: httpx.Response(200, json=admitted(plugin)),
    )) as client:
        await engine.deliver(client, message, handle)
    message.ack_sync.assert_awaited_once()
    message.nak.assert_not_awaited()
    assert publish.await_count == 1
    body = json.loads(publish.call_args.args[1])
    assert body['external_ref'] == 'same-thread'
    assert body['message_id'] == json.loads(message.data)['payload']['message_id']
    return body


@pytest.mark.parametrize('plugin', ['expert', 'guidance'])
async def test_ordered_titles_are_retained_without_internal_metadata(plugin):
    result = await completion(plugin, '  The answer.  ', [
        Source(title='Space overview', uri='alkemio://spaces/secret-id', document_id='secret-id', score=0.912),
        Source(title='Launch plan', source='alkemio://owned/private/document'),
        Source(title='Space overview', uri='alkemio://different-chunk'),
        Source(title='Research &amp; development'),
    ])
    assert result['body'] == '  The answer.  \n\nSources:\nSpace overview\nLaunch plan\nResearch & development'
    assert result['failed'] is False


async def test_guidance_keeps_only_actual_approved_public_urls_in_order():
    result = await completion('guidance', 'The answer.', [
        Source(title='Getting started', uri='https://welcome.alkem.io/docs/start'),
        Source(title='Another chunk', source='https://welcome.alkem.io/docs/start'),
        Source(uri='https://www.alkemio.org/about'),
        Source(title='Platform', source='https://alkem.io'),
    ])
    assert result['body'] == (
        'The answer.\n\nSources:\nGetting started — https://welcome.alkem.io/docs/start\n'
        'https://www.alkemio.org/about\nPlatform — https://alkem.io'
    )


@pytest.mark.parametrize('url', [
    'alkemio://spaces/secret', 'http://alkem.io/page', 'https://core.internal/internal/ai/key',
    'https://alkem.io.evil.test/page', 'https://elsewhere.test/public',
    'https://user:password@alkem.io/page', 'https://alkem.io/page?token=secret',
    'https://alkem.io/page#secret', 'https://alkem.io:8443/page',
    'https://alkem.io/<script>', 'https://alkem.io/[markup]',
    'https://alkem.io/a\nb', 'https://alkem.io/%0a',
    'https://alkem.io/internal/ai/invocations/secret', 'https://alkem.io/private/notes',
    'https://welcome.alkem.io/.git/config', 'https://alkem.io/../secret',
    'https://alkem.io/' + 'a' * 600,
])
async def test_unpresentable_urls_are_omitted_but_safe_title_survives(url):
    result = await completion('guidance', 'Answer', [Source(title='Useful title', uri=url, source=url)])
    assert result['body'] == 'Answer\n\nSources:\nUseful title'


@pytest.mark.parametrize('title', [
    None, '', '  ', '<b>secret</b>', '&lt;b&gt;secret&lt;/b&gt;', '[link](https://evil.test)',
    'secret\nSources:', 'nul\x00byte', 'hide\u202esecret', '/srv/private/document',
    'C:\\private\\document', 'alkemio://space/private', 'https://core.internal/private',
    'apiKey=secret', 'user:password@host', '*bold*', '`code`', '# heading',
])
async def test_unpresentable_titles_do_not_create_a_sources_heading(title):
    result = await completion('expert', 'Answer', [Source(title=title, source='alkemio://private')])
    assert result['body'] == 'Answer'


@pytest.mark.parametrize('plugin', ['expert', 'guidance'])
@pytest.mark.parametrize('answer', [None, '', ' \n\t'])
async def test_citations_never_make_an_empty_response_successful(plugin, answer):
    result = await completion(plugin, answer, [Source(title='Useful', uri='https://alkem.io')])
    assert result['body'] == answer
    assert result['failed'] is True


@pytest.mark.parametrize('plugin', ['generic', 'openai-assistant', 'libra-flow'])
async def test_other_workers_keep_the_exact_body(plugin):
    answer = ' Answer with **formatting**\n\tand spacing. '
    result = await completion(plugin, answer, [Source(title='Useful', uri='https://alkem.io')])
    assert result['body'] == answer
    assert result['failed'] is False


@pytest.mark.parametrize('plugin', ['expert', 'guidance'])
async def test_no_sources_keeps_the_exact_answer(plugin):
    assert (await completion(plugin, 'Answer\n', []))['body'] == 'Answer\n'


async def test_expert_uses_titles_without_guessing_a_url():
    result = await completion('expert', 'Answer', [
        Source(title='Owned knowledge', uri='https://alkem.io/somewhere'),
        Source(source='https://alkem.io/without-display-title'),
        Source(document_id='secret-id', score=0.82),
    ])
    assert result['body'] == 'Answer\n\nSources:\nOwned knowledge'


async def test_reference_output_is_bounded_and_deduped_after_title_truncation():
    result = await completion('expert', 'Answer', [
        Source(title='A' * 1000), Source(title='A' * 999 + 'B'),
        *[Source(title=f'Title {i}') for i in range(100)],
    ])
    lines = result['body'].split('Sources:\n')[1].splitlines()
    assert len(lines) == 10
    assert len(lines[0]) <= 160
    assert lines[1:] == [f'Title {i}' for i in range(9)]
    assert len(result['body']) < 1700


@pytest.mark.parametrize('plugin', ['expert', 'guidance'])
@pytest.mark.parametrize(('title', 'label'), [
    ('C++ onboarding', 'C++ onboarding'),
    ('2027/28 Budget', '2027/28 Budget'),
    ('Research + Development', 'Research + Development'),
    ('Roadmap #2', 'Roadmap #2'),
    ('R&D / Q2', 'R&D / Q2'),
    ('Research &amp; Development &#43; Q2', 'Research & Development + Q2'),
    ('  Crème   brûlée — 東京  🚀  ', 'Crème brûlée — 東京 🚀'),
    ('Cafe\u0301 onboarding', 'Cafe\u0301 onboarding'),
])
def test_plain_text_titles_keep_meaningful_punctuation_and_unicode(plugin, title, label):
    assert _query_body(Response(result='Answer', sources=[Source(title=title)]), plugin) == (
        'Answer\n\nSources:\n' + label
    )


@pytest.mark.parametrize('title', [
    'private/notes', '../private', '//core.internal/private', 'file:///private/notes',
    'www.core.internal/private', 'urn:uuid:private', 'private_document_id',
    '196b0fef-30b1-498a-b86b-e379ce1b06fa', 'Research\tsecret',
    'Title\u200bsecret', 'Title\u2066secret', 'Budget ~~secret~~',
])
def test_display_punctuation_does_not_admit_private_or_formatted_titles(title):
    assert _query_body(Response(result='Answer', sources=[Source(title=title)]), 'expert') == 'Answer'


@pytest.mark.parametrize('source', [None, 'alkemio://private/shared'])
@pytest.mark.parametrize(('first', 'second', 'labels'), [
    ('Launch plan', 'Launch plan', ['Launch plan', 'Launch plan (2)']),
    ('Launch plan', 'LAUNCH PLAN', ['Launch plan', 'LAUNCH PLAN (2)']),
    ('A' * 200 + ' first', 'A' * 200 + ' second', ['A' * 159 + '…', 'A' * 156 + ' (2)']),
])
def test_expert_document_identity_survives_label_collisions(source, first, second, labels):
    response = Response(result='Answer', sources=[
        Source(document_id='private-first', title=first, source=source),
        Source(document_id='private-first', title='Another chunk', source=source),
        Source(document_id='private-second', title=second, source=source),
        Source(document_id='private-second', title=second, source=source),
    ])
    serialized = response.model_dump_json()
    assert _query_body(response, 'expert') == 'Answer\n\nSources:\n' + '\n'.join(labels)
    assert response.model_dump_json() == serialized


def test_expert_collision_suffixes_are_unique_bounded_and_keep_the_source_cap():
    response = Response(result='Answer', sources=[
        Source(document_id='private-literal-suffix', title='Plan (2)'),
        *[Source(document_id=f'private-{i}', title='Plan') for i in range(20)],
    ])
    assert _query_body(response, 'expert') == 'Answer\n\nSources:\n' + '\n'.join([
        'Plan (2)', 'Plan', *[f'Plan ({i})' for i in range(3, 11)],
    ])


@pytest.mark.parametrize('title', ['private-id', 'A' * 200 + '/private/document', 'A' * 200 + '<b>private</b>'])
def test_unsafe_titles_are_rejected_before_bounding_and_never_use_the_document_id(title):
    response = Response(result='Answer', sources=[
        Source(document_id='private-id', title=title, uri='alkemio://private/document'),
    ])
    assert _query_body(response, 'expert') == 'Answer'


def test_guidance_keeps_url_identity_and_order_even_when_document_ids_collide():
    response = Response(result='Answer', sources=[
        Source(document_id='private-id', title='Roadmap #2', uri='https://alkem.io/roadmap'),
        Source(document_id='private-id', title='C++ onboarding', uri='https://welcome.alkem.io/start'),
        Source(document_id='other-id', title='Duplicate chunk', uri='https://alkem.io/roadmap'),
    ])
    assert _query_body(response, 'guidance') == (
        'Answer\n\nSources:\nRoadmap #2 — https://alkem.io/roadmap\n'
        'C++ onboarding — https://welcome.alkem.io/start'
    )


@pytest.mark.parametrize('plugin', ['expert', 'guidance'])
@pytest.mark.parametrize(('title', 'label'), [
    ('Launch [draft]', 'Launch (draft)'),
    ('Launch [draft] review', 'Launch (draft) review'),
    ('Launch &#91;draft&#93;', 'Launch (draft)'),
    ('Budget [2027/28]', 'Budget (2027/28)'),
    ('Launch [東京 🚀]', 'Launch (東京 🚀)'),
])
def test_plain_text_bracketed_notes_are_presented_as_parentheses(plugin, title, label):
    response = Response(result='Answer', sources=[Source(title=title, document_id='private-id')])
    assert _query_body(response, plugin) == 'Answer\n\nSources:\n' + label


@pytest.mark.parametrize('plugin', ['expert', 'guidance'])
@pytest.mark.parametrize('title', [
    'Launch [draft](https://evil.test)',
    'Launch [draft](private)',
    'Launch [draft] (private)',
    'Launch [draft]: private-reference',
    'Launch ![draft](https://evil.test/image)',
    'Launch ![draft]',
    'Launch [draft][private-reference]',
    'Launch [draft] [private-reference]',
    'Launch [draft][]',
    'Launch [draft]: https://evil.test',
    '[private-reference]',
    'Launch [draft', 'Launch draft]', 'Launch [[draft]]',
    'Launch [private/notes]', 'Launch [data:secret]',
    'Launch [https://core.internal/private]',
    'Launch [apiKey=secret]', 'Launch [<b>private</b>]',
    'Launch [196b0fef-30b1-498a-b86b-e379ce1b06fa]',
    'Launch [draft]\nsecret', 'Launch [draft\u202esecret]',
    'A' * 200 + ' [draft](https://evil.test)',
])
def test_bracketed_notes_do_not_admit_markup_or_sensitive_titles(plugin, title):
    response = Response(result='Answer', sources=[Source(title=title)])
    assert _query_body(response, plugin) == 'Answer'


def test_bracketed_title_matching_document_id_stays_private():
    response = Response(result='Answer', sources=[
        Source(title='Launch [draft]', document_id='Launch [draft]'),
    ])
    assert _query_body(response, 'expert') == 'Answer'


async def test_expert_completion_keeps_underscore_titles_and_document_deduplication():
    result = await completion('expert', 'Answer', [
        Source(document_id='first', title='API_v2 onboarding'),
        Source(document_id='first', title='Another chunk'),
        Source(document_id='second', title='API_v2 onboarding'),
        Source(title='Release_notes 2027'),
        Source(title='Getting_started'),
        Source(title='GETTING_STARTED'),
        Source(document_id='Getting_started', title='Getting_started'),
        Source(title='_private_'),
    ])
    assert result['body'] == (
        'Answer\n\nSources:\nAPI_v2 onboarding\nAPI_v2 onboarding (2)\n'
        'Release_notes 2027\nGetting_started'
    )
    assert result['failed'] is False


@pytest.mark.parametrize('plugin', ['expert', 'guidance'])
@pytest.mark.parametrize('title', ['API_v2 onboarding', 'Release_notes 2027', 'Getting_started', '東京_入門', 'API_id onboarding'])
def test_underscores_inside_words_are_plain_text(plugin, title):
    assert _query_body(Response(result='Answer', sources=[Source(title=title)]), plugin) == (
        'Answer\n\nSources:\n' + title
    )


@pytest.mark.parametrize('plugin', ['expert', 'guidance'])
@pytest.mark.parametrize('title', [
    '_emphasis_', '__strong__', 'Before _emphasis_ after', 'Before __strong__ after',
    'Before _emphasis', 'Before emphasis_', 'word__strong__word',
    '&#95;emphasis&#95;', 'API_v2 <b>onboarding</b>', 'API_v2 [link](private)',
    'API_v2/private', 'alkemio://private/API_v2', 'private_document_id', 'OPAQUE_ID',
])
def test_underscore_support_keeps_markup_and_internal_locations_out(plugin, title):
    assert _query_body(Response(result='Answer', sources=[Source(title=title)]), plugin) == 'Answer'


@pytest.mark.parametrize('title', ['#1 priority', '#12 roadmap', '&#35;1 priority'])
async def test_expert_completion_keeps_numeric_reference_labels(title):
    result = await completion('expert', 'Answer', [Source(title=title, document_id='private-id')])
    assert result['body'] == 'Answer\n\nSources:\n' + title.replace('&#35;', '#')
    assert result['failed'] is False


@pytest.mark.parametrize('title', ['# heading', '## Heading', '###### Heading', '###', ' # Heading '])
async def test_expert_completion_omits_heading_markup(title):
    result = await completion('expert', 'Answer', [Source(title=title)])
    assert result['body'] == 'Answer'
    assert result['failed'] is False


@pytest.mark.parametrize('plugin', ['expert', 'guidance'])
@pytest.mark.parametrize(('title', 'label'), [
    ('CI/CD onboarding', 'CI/CD onboarding'),
    ('CI&#47;CD onboarding', 'CI/CD onboarding'),
    ('API/SDK integration guide', 'API/SDK integration guide'),
    ('I/O basics', 'I/O basics'),
    ('Networking: TCP/IP', 'Networking: TCP/IP'),
    ('Automation (CI/CD) onboarding', 'Automation (CI/CD) onboarding'),
    ('CI/CD: onboarding', 'CI/CD: onboarding'),
])
def test_acronym_fractions_inside_titles_are_display_punctuation(plugin, title, label):
    assert _query_body(Response(result='Answer', sources=[Source(title=title)]), plugin) == (
        'Answer\n\nSources:\n' + label
    )


@pytest.mark.parametrize('plugin', ['expert', 'guidance'])
@pytest.mark.parametrize('title', [
    'CI/CD', 'PRIVATE/NOTES', 'private/notes onboarding', 'ci/cd onboarding',
    '../CI/CD onboarding', './CI/CD onboarding', '/CI/CD onboarding',
    'CI/CD/onboarding', 'CI/CD.md onboarding', 'CI/CD.txt',
    'Onboarding CI/CD/private', 'Onboarding /CI/CD',
    'https://CI/CD onboarding', 'https://core.internal/CI/CD onboarding',
    'file:///CI/CD onboarding', '//CI/CD onboarding',
])
def test_acronym_display_slashes_do_not_admit_paths(plugin, title):
    assert _query_body(Response(result='Answer', sources=[Source(title=title)]), plugin) == 'Answer'


async def test_expert_completion_keeps_ordinary_display_titles_in_order():
    titles = ['Operations 24/7', 'R&D @ Alkemio', 'Project_alpha', 'Release_v2', 'Sales & Marketing']
    result = await completion('expert', 'Answer', [
        Source(
            title=title, document_id=f'private-{index}',
            source='alkemio://private/raw-source', uri='/srv/private/document',
        )
        for index, title in enumerate(titles)
    ] + [
        Source(title='Duplicate chunk', document_id='private-0'),
        Source(title='Release_v2', document_id='private-other'),
        Source(document_id='private-id', source='raw source', uri='https://core.internal/private'),
    ])
    assert result['body'] == 'Answer\n\nSources:\n' + '\n'.join([*titles, 'Release_v2 (2)'])
    assert result['failed'] is False


@pytest.mark.parametrize('plugin', ['expert', 'guidance'])
@pytest.mark.parametrize('title', [
    'Operations 24/7', 'Support 365/24', 'R&D @ Alkemio', 'Meet us @ noon',
    'Project_alpha', 'Release_v2', 'Sales & Marketing',
    'R&amp;D &#64; Alkemio', 'Operations 24&#47;7',
])
def test_plain_title_formatter_keeps_ordinary_display_punctuation(plugin, title):
    response = Response(result='Answer', sources=[Source(title=title)])
    assert _query_body(response, plugin) == (
        'Answer\n\nSources:\n' + title.replace('&amp;', '&').replace('&#64;', '@').replace('&#47;', '/')
    )


@pytest.mark.parametrize('plugin', ['expert', 'guidance'])
@pytest.mark.parametrize('title', [
    '@private', 'R&D @private', 'R&D @private onboarding', 'Contact user@example.com',
    'user@example.com', 'user:password@host', '24/7', '365/24', 'Operations 24/7/private',
    'private/24/7', 'Operations /24/7', 'Operations 24/7.md',
    'R&D @ Alkemio /private', 'R&D @ Alkemio <b>private</b>',
    'Release_v2/private', 'Project_alpha_id',
])
def test_plain_title_punctuation_keeps_sensitive_or_formatted_labels_out(plugin, title):
    assert _query_body(Response(result='Answer', sources=[Source(title=title)]), plugin) == 'Answer'


async def test_guidance_keeps_distinct_pages_with_the_same_title_without_exposing_queries():
    result = await completion('guidance', 'Answer', [
        Source(title='Guide', uri='https://alkem.io/guide?lang=en'),
        Source(title='Guide', uri='https://alkem.io/guide?lang=fr'),
        Source(title='Guide', uri='https://alkem.io/guide?lang=en'),
        Source(title='Guide', uri='https://welcome.alkem.io/start'),
    ])
    assert result['body'] == 'Answer\n\nSources:\nGuide\nGuide (2)\nGuide — https://welcome.alkem.io/start'


async def test_expert_retains_display_word_pairs_but_never_copies_source_paths():
    result = await completion('expert', 'Answer', [
        Source(title='Q1/Q2 roadmap', source='alkemio://private/source'),
        Source(title='Onboarding/Offboarding', uri='https://core.internal/private'),
        Source(title='A/B testing', source='private/source'),
        Source(title='Internal/Report', source='Internal/Report'),
        Source(title='Internal/Report', uri='Internal/Report'),
        Source(title='Private/Notes.txt'),
    ])
    assert result['body'] == 'Answer\n\nSources:\nQ1/Q2 roadmap\nOnboarding/Offboarding\nA/B testing'


@pytest.mark.parametrize('plugin', ['expert', 'guidance'])
@pytest.mark.parametrize('association', ['document', 'page', 'queried-page'])
@pytest.mark.parametrize('title', ['CI/CD', 'I/O', 'Design A = B', 'Research | Development', 'choix/選択', 'CI/CD/QA', 'CI/CD.', 'Design A=B'])
def test_attached_plain_titles_have_meaning_independent_of_the_locator(plugin, association, title):
    source = Source(title=title)
    if association == 'document':
        source.document_id = 'separate-document-id'
    else:
        source.uri = 'https://alkem.io/guide' + ('?lang=en' if association == 'queried-page' else '')
    label = title + (' — https://alkem.io/guide' if plugin == 'guidance' and association == 'page' else '')
    assert _query_body(Response(result='Answer', sources=[source]), plugin) == 'Answer\n\nSources:\n' + label


@pytest.mark.parametrize('locator', [None, 'private/notes', 'https://evil.test/page',
                                      'https://alkem.io.evil.test/page', 'https://user@alkem.io/page',
                                      'https://alkem.io:8443/page', 'http://alkem.io/page'])
def test_ambiguous_slash_pair_needs_a_document_or_approved_page(locator):
    assert _query_body(Response(result='Answer', sources=[Source(title='CI/CD', uri=locator)]), 'expert') == 'Answer'


@pytest.mark.parametrize('field', ['document_id', 'source', 'uri'])
@pytest.mark.parametrize(('title', 'identifier'), [
    ('CI&#47;CD', ' ci/cd '),
    (' Design   A = B ', 'design A = B'),
    ('Cafe\u0301 / Guide', 'CAFÉ / GUIDE'),
    ('A' * 200 + ' / Guide', 'a' * 200 + ' / guide'),
    ('Launch [draft]', 'launch (draft)'),
])
def test_full_normalized_title_cannot_repeat_an_identifier_or_locator(field, title, identifier):
    source = Source(title=title, document_id='separate-id')
    setattr(source, field, identifier)
    assert _query_body(Response(result='Answer', sources=[source]), 'expert') == 'Answer'


@pytest.mark.parametrize('association', ['document', 'page'])
@pytest.mark.parametrize('title', [
    '/srv/private/document', '../private', 'private/notes', 'CI/CD/private', '~/notes', './notes',
    'https://core.internal/private', 'https://alkem.io/page', 'file:///private', 'urn:uuid:private',
    'apiKey=secret', 'apiKey = secret', 'token = secret', '<b>CI/CD</b>', 'CI/CD\nsecret', 'CI/CD\u200bsecret',
    'A' * 200 + '/private/document', 'A' * 200 + '<b>hidden</b>',
])
def test_association_never_overrides_privacy_or_markup_checks(association, title):
    source = Source(title=title, **({'document_id': 'separate-id'} if association == 'document' else {
        'uri': 'https://alkem.io/page?lang=en',
    }))
    assert _query_body(Response(result='Answer', sources=[source]), 'expert') == 'Answer'


async def test_attached_punctuation_keeps_document_order_deduplication_and_bounds():
    long_title = 'Design A = B | ' + 'word ' * 40 + 'CI/CD'
    result = await completion('expert', 'Answer', [
        Source(title='CI/CD', document_id='first'),
        Source(title='Unselected chunk title', document_id='first'),
        Source(title='CI/CD', document_id='second'),
        Source(title=long_title, document_id='long-first'),
        Source(title=long_title, document_id='long-second'),
        *[Source(title=f'Research | Development {index}', document_id=f'other-{index}') for index in range(10)],
    ])
    labels = result['body'].split('Sources:\n')[1].splitlines()
    assert labels == [
        'CI/CD', 'CI/CD (2)', long_title[:159] + '…', (long_title[:159] + '…')[:156] + ' (2)',
        *[f'Research | Development {index}' for index in range(6)],
    ]
    assert all(len(label) <= 160 for label in labels)


@pytest.mark.parametrize(('title', 'visible'), [
    ('Product/Market fit', 'Product/Market fit'),
    ('Q&A: budget = revenue', 'Q&A: budget = revenue'),
    ('R&D <2026>', 'R&D ‹2026›'),
    ('R&amp;D &lt;2026&gt;', 'R&D ‹2026›'),
    ('Q1 < Q2 > Q3', 'Q1 ‹ Q2 › Q3'),
])
def test_numeric_and_comparison_titles_are_rendered_as_text(title, visible):
    source = Source(title=title, document_id='separate-id')
    assert _query_body(Response(result='Answer', sources=[source]), 'expert') == 'Answer\n\nSources:\n' + visible


@pytest.mark.parametrize(('title', 'identifier'), [
    ('R&D <2026>', 'R&D <2026>'),
    ('R&D <2026>', 'R&D ‹2026›'),
    ('<b>2026</b>', 'other'),
    ('<https://alkem.io/>', 'other'),
    ('<a href="x">2026</a>', 'other'),
])
def test_numeric_titles_never_override_identifiers_or_markup(title, identifier):
    source = Source(title=title, document_id=identifier)
    assert _query_body(Response(result='Answer', sources=[source]), 'expert') == 'Answer'
