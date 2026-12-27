import socket

import pytest
import pytest_socket


def test_test_profile_blocks_external_connections():
    with pytest.warns(UserWarning), pytest.raises(pytest_socket.SocketConnectBlockedError):
        socket.create_connection(("192.0.2.1", 443), timeout=0.1)
