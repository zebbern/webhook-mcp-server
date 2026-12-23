"""
Tests for RequestService.

Tests request retrieval, search, and deletion.
"""

from __future__ import annotations

import asyncio
import pytest

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

from models.schemas import DeleteFilters, SearchFilters
from services.request_service import RequestService
from services.webhook_service import WebhookService
from tests.live_client import live_client
from utils.http_client import WebhookApiError

pytestmark = pytest.mark.live


@pytest.fixture
async def webhook_with_requests():
    """Create a webhook and send some requests to it."""
    async with live_client() as client:
        webhook_service = WebhookService(client)
        
        # Create webhook
        create_result = await webhook_service.create()
        token = create_result.data["token"]
        
        # Send some test requests
        events = [{"event": name, "id": number} for number, name in enumerate(("first", "second", "third"), 1)]
        await RequestService(client).send_multiple(token, events, delay_ms=300)
        await asyncio.sleep(2.0)  # a capture takes up to 1.3 s to show in the list
        
        yield token, client
        
        # Cleanup
        await webhook_service.delete(token)


@pytest.mark.asyncio
async def test_get_all_requests(webhook_with_requests):
    """Test retrieving all requests."""
    token, client = webhook_with_requests
    service = RequestService(client)
    
    result = await service.get_all(token, limit=10)
    
    assert result.success is True
    assert result.data["total_requests"] >= 1
    assert len(result.data["requests"]) >= 1


@pytest.mark.asyncio
async def test_get_latest_request(webhook_with_requests):
    """Test retrieving latest request."""
    token, client = webhook_with_requests
    service = RequestService(client)
    
    result = await service.get_request(token)
    
    assert result.success is True
    assert result.data["request"] is not None
    assert "uuid" in result.data["request"]


@pytest.mark.asyncio
async def test_search_requests(webhook_with_requests):
    """Test searching requests with filters."""
    token, client = webhook_with_requests
    service = RequestService(client)
    
    filters = SearchFilters(
        query="content:second",
        sorting="newest",
        limit=10,
    )
    
    result = await service.search(token, filters)
    
    assert result.success is True
    assert result.data["total_found"] == 1


@pytest.mark.asyncio
async def test_delete_one_request(webhook_with_requests):
    """Test deleting a single request."""
    token, client = webhook_with_requests
    service = RequestService(client)
    
    # Get a request to delete
    all_result = await service.get_all(token, limit=1)
    if all_result.data["requests"]:
        request_id = all_result.data["requests"][0]["uuid"]
        
        result = await service.delete_one(token, request_id)
        
        assert result.success is True
        assert result.data["request_id"] == request_id


@pytest.mark.asyncio
async def test_delete_all_requests():
    """Test bulk deleting requests."""
    async with live_client() as client:
        webhook_service = WebhookService(client)
        request_service = RequestService(client)
        
        # Create webhook and add data
        create_result = await webhook_service.create()
        token = create_result.data["token"]
        
        await request_service.send_multiple(token, [{"test": "data"}])
        await asyncio.sleep(2.0)
        assert (await request_service.get_all(token, limit=10)).data["total_requests"] == 1
        
        # Delete all
        result = await request_service.delete_all(token)
        
        assert result.success is True
        
        await asyncio.sleep(2.0)
        all_result = await request_service.get_all(token, limit=10)
        assert all_result.data["requests"] == []
        
        # Cleanup
        await webhook_service.delete(token)


@pytest.mark.asyncio
async def test_send_requests_to_a_webhook_and_to_one_that_is_gone():
    """The capture URL of a deleted webhook answers too, with a 404."""
    async with live_client() as client:
        webhook_service = WebhookService(client)
        request_service = RequestService(client)
        token = (await webhook_service.create()).data["token"]

        sent = await request_service.send_multiple(token, [{"event": "test"}, {"value": 42}])
        assert sent.success is True
        assert [entry["status_code"] for entry in sent.data["results"]] == [200, 200]

        await webhook_service.delete(token)
        lost = await request_service.send_multiple(token, [{"event": "test"}])
        assert lost.success is False
        assert "Sent 0/1" in lost.message and "not found" in lost.message


@pytest.mark.asyncio
async def test_get_latest_request_empty_and_deleted_webhook():
    """Test getting latest request from an empty webhook, and from one that is gone."""
    async with live_client() as client:
        webhook_service = WebhookService(client)
        request_service = RequestService(client)
        
        # Create empty webhook
        create_result = await webhook_service.create()
        token = create_result.data["token"]
        
        result = await request_service.get_request(token)
        
        assert result.success is True
        assert result.data["request"] is None
        assert "No requests found" in result.message
        
        await webhook_service.delete(token)
        with pytest.raises(WebhookApiError, match="not found"):
            await request_service.get_request(token)
