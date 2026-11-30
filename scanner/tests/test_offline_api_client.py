import httpx
import pytest

from scanner.src.api_client import ApiClient
from scanner.src.config import ScannerConfig
from scanner.src.exceptions import ApiError


def test_old_backend_cannot_receive_new_queue_payload():
    requests = []

    def old_backend(request):
        requests.append(request.url.path)
        return httpx.Response(404)

    client = ApiClient(ScannerConfig(
        api_base_url="http://127.0.0.1:18999", api_key="synthetic-test-key",
    ))
    client._client.close()
    client._client = httpx.Client(transport=httpx.MockTransport(old_backend))
    try:
        with pytest.raises(ApiError):
            client.flush_queue([{"event_id": "synthetic"}])
        assert requests == ["/scanner/flush-queue/v2"]
    finally:
        client.close()
