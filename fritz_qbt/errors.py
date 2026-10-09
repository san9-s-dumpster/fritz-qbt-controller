"""Errors whose messages are safe to log without exposing credentials."""


class ControllerError(Exception):
    pass


class ConfigError(ControllerError):
    pass


class ProtocolError(ControllerError):
    pass


class SegmentSeriesMismatch(ProtocolError):
    """A segment snapshot has inconsistent total upstream/downstream lengths."""


class AuthenticationError(ControllerError):
    pass


class TransportError(ControllerError):
    pass


class HttpStatus(TransportError):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"HTTP {status}")


class LoginBlocked(AuthenticationError):
    def __init__(self, seconds: int):
        self.seconds = seconds
        super().__init__(f"FRITZ!Box login blocked; retry after {seconds} seconds")
