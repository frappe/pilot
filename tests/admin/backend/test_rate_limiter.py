from admin.backend.internal.rate_limiter import SlidingWindow, client_key


def test_an_ipv6_client_has_one_key_for_its_whole_network() -> None:
    assert client_key("2001:db8::1") == client_key("2001:db8::ffff:1") != client_key("2001:db8:0:1::1")
    assert client_key("::ffff:203.0.113.9") == client_key("203.0.113.9")
    assert client_key("unknown") == "unknown"


def test_old_keys_do_not_pile_up(monkeypatch) -> None:
    now = [0.0]
    monkeypatch.setattr("admin.backend.internal.rate_limiter.time.monotonic", lambda: now[0])
    monkeypatch.setattr(SlidingWindow, "MAX_KEYS", 3)
    window = SlidingWindow(1, 60)
    for key in "abc":
        assert window.allow(key)
    now[0] = 61.0

    assert window.allow("d")

    assert list(window._hits) == ["d"]
