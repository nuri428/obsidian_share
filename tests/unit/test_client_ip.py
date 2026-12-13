from obsidian_share.web.admin.clientip import client_ip


def test_peer_address_is_used_when_there_is_no_trusted_proxy():
    assert client_ip("198.51.100.7", "1.2.3.4", trusted=()) == "198.51.100.7"


def test_forwarded_for_is_ignored_from_untrusted_peers():
    assert client_ip("198.51.100.7", "203.0.113.5", trusted=("10.0.0.1",)) == "198.51.100.7"


def test_forwarded_for_is_honoured_from_a_trusted_proxy():
    assert client_ip("10.0.0.1", "203.0.113.5", trusted=("10.0.0.1",)) == "203.0.113.5"


def test_the_rightmost_untrusted_hop_wins_so_clients_cannot_spoof_it():
    # the client sent "9.9.9.9"; our proxy appended the real client address
    assert client_ip("10.0.0.1", "9.9.9.9, 203.0.113.5", trusted=("10.0.0.1",)) == "203.0.113.5"
    assert client_ip("10.0.0.1", "9.9.9.9, 203.0.113.5, 10.0.0.2", trusted=("10.0.0.1", "10.0.0.2")) == "203.0.113.5"


def test_garbage_forwarded_values_fall_back_to_the_peer():
    assert client_ip("10.0.0.1", "not-an-ip, <script>", trusted=("10.0.0.1",)) == "10.0.0.1"
    assert client_ip("10.0.0.1", "", trusted=("10.0.0.1",)) == "10.0.0.1"
    assert client_ip(None, None, trusted=()) == "unknown"


def test_ipv6_and_cidr_trust():
    assert client_ip("fd00::1", "2001:db8::5", trusted=("fd00::/8",)) == "2001:db8::5"
    assert client_ip("10.1.2.3", "203.0.113.5", trusted=("10.0.0.0/8",)) == "203.0.113.5"
