# SPDX-License-Identifier: Apache-2.0
#
# The OpenSearch Contributors require contributions made to
# this file be licensed under the Apache-2.0 license or a
# compatible open source license.
#
# Modifications Copyright OpenSearch Contributors. See
# GitHub history for details.

from unittest.mock import AsyncMock, Mock

import pytest

from opensearchpy.helpers import BulkIndexError, async_streaming_bulk
from opensearchpy.serializer import JSONSerializer


def bulk_client(*responses: tuple[int, ...]) -> Mock:
    client = Mock()
    client.transport.serializer = JSONSerializer()
    client.bulk = AsyncMock(
        side_effect=[
            {"items": [{"index": {"status": status}} for status in statuses]}
            for statuses in responses
        ]
    )
    return client


async def test_retry_only_rejected_documents_before_raising() -> None:
    client = bulk_client((201, 429), (201,))
    results = [
        result
        async for result in async_streaming_bulk(
            client, [{"n": 1}, {"n": 2}], max_retries=1, initial_backoff=0
        )
    ]
    assert results == [(True, {"index": {"status": 201}})] * 2
    first, retry = client.bulk.await_args_list
    assert retry.kwargs["body"].splitlines() == first.kwargs["body"].splitlines()[2:]


async def test_delete_before_update_keeps_sources_aligned_across_retries() -> None:
    client = Mock()
    client.transport.serializer = JSONSerializer()
    client.bulk = AsyncMock(
        side_effect=[
            {
                "items": [
                    {"create": {"status": 400}},
                    {"index": {"status": 429}},
                    {"delete": {"status": 429}},
                    {"update": {"status": 429}},
                ]
            },
            {
                "items": [
                    {"index": {"status": 201}},
                    {"delete": {"status": 429}},
                    {"update": {"status": 429}},
                ]
            },
            {"items": [{"delete": {"status": 200}}, {"update": {"status": 429}}]},
        ]
    )
    actions = [
        {"_op_type": "create", "n": 1},
        {"_op_type": "index", "n": 2},
        {"_op_type": "delete", "_id": "3"},
        {"_op_type": "update", "_id": "4", "doc": {"n": 4}},
    ]
    results = []
    with pytest.raises(BulkIndexError) as exc:
        async for result in async_streaming_bulk(
            client, actions, max_retries=2, initial_backoff=0
        ):
            results.append(result)

    assert results == [
        (True, {"index": {"status": 201}}),
        (True, {"delete": {"status": 200}}),
    ]
    assert exc.value.errors == [
        {"create": {"status": 400, "data": {"n": 1}}},
        {"update": {"status": 429, "data": {"doc": {"n": 4}}}},
    ]
    first, retry, last = [
        call.kwargs["body"].splitlines() for call in client.bulk.await_args_list
    ]
    assert retry == first[2:]
    assert last == first[4:]


async def test_raise_permanent_and_exhausted_errors_together() -> None:
    client = bulk_client((400, 201, 429), (429,))
    with pytest.raises(BulkIndexError) as exc:
        async for _ in async_streaming_bulk(
            client, [{"n": 1}, {"n": 2}, {"n": 3}], max_retries=1, initial_backoff=0
        ):
            pass
    assert client.bulk.await_count == 2
    assert exc.value.errors == [
        {"index": {"status": 400, "data": {"n": 1}}},
        {"index": {"status": 429, "data": {"n": 3}}},
    ]


async def test_yield_rejection_when_raising_is_disabled() -> None:
    await _assert_rejection_after_retries(raise_on_error=False)


async def test_yield_rejection_when_status_is_ignored() -> None:
    await _assert_rejection_after_retries(ignore_status=429)


async def _assert_rejection_after_retries(
    *, raise_on_error: bool = True, ignore_status: object = ()
) -> None:
    client = bulk_client((429,), (429,))
    results = [
        result
        async for result in async_streaming_bulk(
            client,
            [{"n": 1}],
            max_retries=1,
            initial_backoff=0,
            raise_on_error=raise_on_error,
            ignore_status=ignore_status,
        )
    ]
    assert client.bulk.await_count == 2
    assert results == [(False, {"index": {"status": 429}})]


async def test_rejection_raises_without_retries_by_default() -> None:
    client = bulk_client((429,))
    with pytest.raises(BulkIndexError) as exc:
        async for _ in async_streaming_bulk(client, [{"n": 1}]):
            pass
    assert client.bulk.await_count == 1
    assert exc.value.errors == [{"index": {"status": 429, "data": {"n": 1}}}]


async def test_raise_only_permanent_error_after_successful_retry() -> None:
    client = bulk_client((429, 400), (201,))
    with pytest.raises(BulkIndexError) as exc:
        async for _ in async_streaming_bulk(
            client, [{"n": 1}, {"n": 2}], max_retries=1, initial_backoff=0
        ):
            pass
    assert client.bulk.await_count == 2
    assert exc.value.errors == [{"index": {"status": 400, "data": {"n": 2}}}]
