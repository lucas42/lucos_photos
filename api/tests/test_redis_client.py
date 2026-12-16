from app import redis_client


def test_shared_client_has_explicit_socket_timeouts(monkeypatch):
    monkeypatch.setattr(redis_client, "_redis_conn", None)
    kwargs = redis_client.get_redis().connection_pool.connection_kwargs
    assert kwargs["socket_timeout"] == 2
    assert kwargs["socket_connect_timeout"] == 2
