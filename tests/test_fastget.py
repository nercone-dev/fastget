import os
import asyncio
import pathlib
from typing import Awaitable, Callable, Dict, List, Optional, Tuple

import pytest
import soyokaze
from soyokaze import FileResponse, Headers, Port, RedirectResponse, Request, Response, Server

from nercone_fastget import Callback, ContentRange, FastGet, RangeError, StatusError
from nercone_fastget.cli import CLICallback

class Recorder:
    """What a test server saw: the path and fields of every request."""

    def __init__(self) -> None:
        self.requests: List[Tuple[str, Dict[str, str]]] = []

    def record(self, request: Request) -> None:
        self.requests.append((request.path(), {name: value for name, value in request.headers}))

class Served:
    """A soyokaze server answering with handler, for the length of one test."""

    # A download that fails can leave a connection open with a response the client no longer reads; closing does not wait the 30 s default for it.
    CLOSE_TIMEOUT: float = 1.0

    @staticmethod
    def run(handler: Callable[[Request], Awaitable[Response]], test: Callable[[str], Awaitable[None]]) -> None:
        async def main() -> None:
            handle = await Server().serve(handler, [Port.TCP(0)])
            try:
                await test(f"http://127.0.0.1:{handle.port}")
            finally:
                await handle.close(Served.CLOSE_TIMEOUT)
        asyncio.run(main())

class RawServer:
    """An HTTP/1.1 server written by hand, for answers a correct server would not give.

    respond is called with the request head and the number of the request, and returns the octets to send; the connection is closed after.
    """

    @staticmethod
    def run(respond: Callable[[str, int], bytes], test: Callable[[str], Awaitable[None]]) -> None:
        async def main() -> None:
            count = 0

            async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
                nonlocal count
                head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
                count += 1
                writer.write(respond(head, count))
                await writer.drain()
                writer.close()

            server = await asyncio.start_server(serve, "127.0.0.1", 0)
            async with server:
                port = server.sockets[0].getsockname()[1]
                await test(f"http://127.0.0.1:{port}")
        asyncio.run(main())

    @staticmethod
    def range_of(head: str) -> Optional[Tuple[int, int]]:
        for line in head.split("\r\n"):
            name, _, value = line.partition(":")
            if name.strip().lower() == "range":
                first, _, last = value.strip().removeprefix("bytes=").partition("-")
                return int(first), int(last)
        return None

class Fast:
    """Settings that keep a failing test from waiting long."""

    RETRY_DELAY: float = 0.01

@pytest.fixture
def data() -> bytes:
    return os.urandom(1_000_003)

@pytest.fixture
def source(tmp_path: pathlib.Path, data: bytes) -> pathlib.Path:
    path = tmp_path / "source.bin"
    path.write_bytes(data)
    return path

# ContentRange: RFC 9110 §14.4

@pytest.mark.parametrize("value, expected", [
    ("bytes 42-1233/1234", ContentRange("bytes", 42, 1233, 1234)),
    ("bytes 42-1233/*", ContentRange("bytes", 42, 1233, None)),
    ("bytes */1234", ContentRange("bytes", None, None, 1234)),
    ("bytes 0-0/1", ContentRange("bytes", 0, 0, 1)),
    ("bytes */0", ContentRange("bytes", None, None, 0)),
    ("BYTES 0-9/10", ContentRange("BYTES", 0, 9, 10)),
])
def test_content_range_parses_valid_values(value: str, expected: ContentRange) -> None:
    assert ContentRange.parse(value) == expected

@pytest.mark.parametrize("value", [
    "bytes 5-4/10",      # last-pos less than first-pos
    "bytes 0-9/9",       # complete-length not greater than last-pos
    "bytes 0-0/0",
    "bytes=0-9/10",      # the Range syntax, not Content-Range
    "bytes  0-9/10",     # one SP only
    "bytes 0-9",         # no complete-length
    "bytes -1-9/10",
    "bytes 0-9/-10",
    "bytes */*",
    "0-9/10",            # no unit
    "bytes 0x1-9/10",
    "bytes ０-９/１０",   # DIGIT is ASCII only
    "",
])
def test_content_range_refuses_invalid_values(value: str) -> None:
    assert ContentRange.parse(value) is None

@pytest.mark.parametrize("value", ["bytes 42-1233/1234", "bytes 42-1233/*", "bytes */1234"])
def test_content_range_writes_what_it_reads(value: str) -> None:
    content_range = ContentRange.parse(value)
    assert content_range is not None
    assert content_range.to_field() == value

def test_content_range_unit_is_case_insensitive() -> None:
    # RFC 9110 §14.1: range units are compared case-insensitively.
    for unit in ("bytes", "Bytes", "BYTES"):
        content_range = ContentRange.parse(f"{unit} 0-9/10")
        assert content_range is not None and content_range.is_bytes()
    other = ContentRange.parse("items 0-9/10")
    assert other is not None and not other.is_bytes()

def test_content_range_length() -> None:
    assert ContentRange("bytes", 42, 1233, 1234).length() == 1192
    assert ContentRange("bytes", None, None, 1234).length() is None

# If-Range: RFC 9110 §13.1.5

def test_validator_prefers_a_strong_entity_tag() -> None:
    assert FastGet.validator(Headers({"etag": '"abc"', "last-modified": "Sat, 01 Jan 2000 00:00:00 GMT", "date": "Sat, 01 Jan 2000 01:00:00 GMT"})) == '"abc"'

def test_validator_never_sends_a_weak_entity_tag() -> None:
    # "A client MUST NOT generate an If-Range header field containing an entity tag that is marked as weak."
    assert FastGet.validator(Headers({"etag": 'W/"abc"'})) is None

def test_validator_never_sends_a_date_when_there_is_an_entity_tag() -> None:
    # A date is sent only "unless the client has no entity tag for the corresponding representation".
    assert FastGet.validator(Headers({"etag": 'W/"abc"', "last-modified": "Sat, 01 Jan 2000 00:00:00 GMT", "date": "Sat, 01 Jan 2000 01:00:00 GMT"})) is None

def test_validator_sends_a_date_only_when_it_is_strong() -> None:
    # RFC 9110 §8.8.2.2: a client may take Last-Modified as strong only with a Date at least one second later,
    # and with enough difference between them to make clock synchronization issues unlikely.
    assert FastGet.validator(Headers({"last-modified": "Sat, 01 Jan 2000 00:00:00 GMT", "date": "Sat, 01 Jan 2000 01:00:00 GMT"})) == "Sat, 01 Jan 2000 00:00:00 GMT"
    assert FastGet.validator(Headers({"last-modified": "Sat, 01 Jan 2000 00:00:00 GMT", "date": "Sat, 01 Jan 2000 00:00:00 GMT"})) is None
    assert FastGet.validator(Headers({"last-modified": "Sat, 01 Jan 2000 00:00:01 GMT", "date": "Sat, 01 Jan 2000 00:00:00 GMT"})) is None
    assert FastGet.validator(Headers({"last-modified": "Sat, 01 Jan 2000 00:00:00 GMT"})) is None
    assert FastGet.validator(Headers({"last-modified": "not a date", "date": "Sat, 01 Jan 2000 00:01:00 GMT"})) is None

# Splitting

@pytest.mark.parametrize("filesize, threads", [(1, 1), (10, 3), (1_000_003, 4), (7, 7), (100, 1)])
def test_split_covers_every_octet_once(filesize: int, threads: int) -> None:
    ranges = FastGet.split(filesize, threads)
    assert len(ranges) == threads
    assert ranges[0][0] == 0
    assert ranges[-1][1] == filesize - 1
    for (_, last), (first, _) in zip(ranges, ranges[1:]):
        assert first == last + 1
    sizes = [last - first + 1 for first, last in ranges]
    assert max(sizes) - min(sizes) <= 1

# Requests

def test_requests_ask_for_identity_and_name_fastget() -> None:
    headers = FastGet.headers({"accept-encoding": "gzip", "x-test": "1"})
    assert headers.get("accept-encoding") == "identity"
    assert headers.get("x-test") == "1"
    assert (headers.get("user-agent") or "").startswith("FastGet/")
    assert FastGet.headers({"user-agent": "mine"}).get("user-agent") == "mine"
    caller = FastGet.headers({"range": "bytes=5-", "if-range": '"x"'})
    assert caller.get("range") is None and caller.get("if-range") is None

def test_ranged_requests_carry_range_and_if_range() -> None:
    headers = FastGet.ranged(Headers(), 10, 19, '"abc"')
    assert headers.get("range") == "bytes=10-19"
    assert headers.get("if-range") == '"abc"'
    assert FastGet.ranged(Headers(), 0, 0, None).get("if-range") is None

# Downloads

@pytest.mark.parametrize("threads", [1, 4, 7])
def test_download_to_memory(source: pathlib.Path, data: bytes, threads: int) -> None:
    recorder = Recorder()

    async def handler(request: Request) -> Response:
        recorder.record(request)
        return await FileResponse.serve(request, source)

    async def test(base: str) -> None:
        response = await FastGet.get(base + "/file", threads=threads)
        assert response.status_code == 200
        assert response.headers.get("content-length") == str(len(data))
        assert response.headers.get("content-range") is None
        assert await response.bytes() == data

    Served.run(handler, test)
    for _, headers in recorder.requests:
        assert headers.get("accept-encoding") == "identity"
    # RFC 9110 §13.1.5: a request for part of a representation it may have changed since carries If-Range.
    ranged = [headers for _, headers in recorder.requests if headers.get("range") not in (None, "bytes=0-0")]
    assert ranged and all(headers.get("if-range") for headers in ranged)

def test_download_to_file(tmp_path: pathlib.Path, source: pathlib.Path, data: bytes) -> None:
    output = tmp_path / "output.bin"

    async def handler(request: Request) -> Response:
        return await FileResponse.serve(request, source)

    async def test(base: str) -> None:
        response = await FastGet.get(base + "/file", threads=4, filepath=output)
        assert response.status_code == 200
        assert response.body == output
        assert response.headers.get("content-length") == str(len(data))

    Served.run(handler, test)
    assert output.read_bytes() == data

def test_download_reports_progress(source: pathlib.Path, data: bytes) -> None:
    events: List[Tuple[str, Tuple[object, ...]]] = []

    class Recording(Callback):
        async def on_start(self, filesize: int, threads: int, url: str, http_version: soyokaze.Version) -> None:
            events.append(("start", (filesize, threads, url, http_version)))

        async def on_update(self, thread: int, downloaded: int) -> None:
            events.append(("update", (thread, downloaded)))

        async def on_complete(self) -> None:
            events.append(("complete", ()))

    async def handler(request: Request) -> Response:
        return await FileResponse.serve(request, source)

    async def test(base: str) -> None:
        await FastGet.get(base + "/file", threads=3, callback=Recording())
        assert events[0] == ("start", (len(data), 3, base + "/file", soyokaze.Version.V1_1))

    Served.run(handler, test)
    assert events[-1] == ("complete", ())
    latest: Dict[int, int] = {}
    for kind, arguments in events:
        if kind == "update":
            thread, downloaded = arguments
            assert isinstance(thread, int) and isinstance(downloaded, int)
            assert downloaded > latest.get(thread, 0)
            latest[thread] = downloaded
    assert sorted(latest) == [1, 2, 3]
    assert [latest[thread] for thread in (1, 2, 3)] == [last - first + 1 for first, last in FastGet.split(len(data), 3)]

def test_download_without_ranges_uses_the_first_response(data: bytes) -> None:
    recorder = Recorder()

    async def handler(request: Request) -> Response:
        recorder.record(request)
        return Response(200, headers={"content-type": "application/octet-stream"}, body=data)

    async def test(base: str) -> None:
        response = await FastGet.get(base + "/file", threads=4)
        assert await response.bytes() == data

    Served.run(handler, test)
    assert len(recorder.requests) == 1

def test_download_of_an_empty_resource(tmp_path: pathlib.Path) -> None:
    empty = tmp_path / "empty.bin"
    empty.write_bytes(b"")

    async def handler(request: Request) -> Response:
        return await FileResponse.serve(request, empty)

    async def test(base: str) -> None:
        response = await FastGet.get(base + "/file")
        assert response.status_code == 200
        assert await response.bytes() == b""
        assert response.headers.get("content-length") == "0"

    Served.run(handler, test)

def test_download_of_a_missing_resource_raises() -> None:
    errors: List[str] = []

    class Recording(Callback):
        async def on_error(self, reason: str) -> None:
            errors.append(reason)

    async def handler(request: Request) -> Response:
        return Response(404)

    async def test(base: str) -> None:
        with pytest.raises(StatusError) as raised:
            await FastGet.get(base + "/file", callback=Recording())
        assert raised.value.response.status_code == 404

    Served.run(handler, test)
    assert len(errors) == 1

def test_parts_go_where_the_first_request_was_redirected(source: pathlib.Path, data: bytes) -> None:
    recorder = Recorder()

    async def handler(request: Request) -> Response:
        recorder.record(request)
        if request.path() == "/start":
            return RedirectResponse("/file")
        return await FileResponse.serve(request, source)

    async def test(base: str) -> None:
        response = await FastGet.get(base + "/start", threads=4)
        assert await response.bytes() == data

    Served.run(handler, test)
    paths = [path for path, _ in recorder.requests]
    assert paths.count("/start") == 1
    assert paths.count("/file") == 5

def test_a_resource_that_changes_meanwhile_is_refused(tmp_path: pathlib.Path, source: pathlib.Path, data: bytes) -> None:
    changed = tmp_path / "changed.bin"
    changed.write_bytes(data[::-1])
    os.utime(changed, (0, 0))
    count = 0

    async def handler(request: Request) -> Response:
        nonlocal count
        count += 1
        return await FileResponse.serve(request, source if count == 1 else changed)

    async def test(base: str) -> None:
        with pytest.raises(RangeError):
            await FastGet.get(base + "/file", threads=2, retry_delay=Fast.RETRY_DELAY)

    Served.run(handler, test)

def test_a_part_cut_short_is_asked_for_again_from_where_it_stopped() -> None:
    # Large enough that the body is read apart from the head, so that part of it arrives before the connection closes.
    content = bytes(range(256)) * 4000
    asked: List[Tuple[int, int]] = []

    def respond(head: str, count: int) -> bytes:
        byte_range = RawServer.range_of(head)
        assert byte_range is not None
        asked.append(byte_range)
        first, last = byte_range
        last = min(last, len(content) - 1)
        part = content[first:last + 1]
        head_out = f"HTTP/1.1 206 Partial Content\r\nContent-Range: bytes {first}-{last}/{len(content)}\r\nContent-Length: {len(part)}\r\nETag: \"x\"\r\nConnection: close\r\n\r\n".encode()
        if count == 2:
            # The connection closes halfway through the body.
            return head_out + part[:len(part) // 2]
        return head_out + part

    async def test(base: str) -> None:
        response = await FastGet.get(base + "/file", threads=1, retry_delay=Fast.RETRY_DELAY)
        assert await response.bytes() == content

    RawServer.run(respond, test)
    # After the cut, only what had not arrived is asked for.
    assert asked[-1][0] > 0 and asked[-1][1] == len(content) - 1

def test_a_shorter_part_than_asked_for_is_completed() -> None:
    content = bytes(range(256)) * 40

    def respond(head: str, count: int) -> bytes:
        byte_range = RawServer.range_of(head)
        assert byte_range is not None
        first, last = byte_range
        # At most 1000 octets at a time, as RFC 9110 §14.4 lets a server do.
        last = min(last, first + 999, len(content) - 1)
        part = content[first:last + 1]
        return f"HTTP/1.1 206 Partial Content\r\nContent-Range: bytes {first}-{last}/{len(content)}\r\nContent-Length: {len(part)}\r\nETag: \"x\"\r\nConnection: close\r\n\r\n".encode() + part

    async def test(base: str) -> None:
        response = await FastGet.get(base + "/file", threads=2, retry_delay=Fast.RETRY_DELAY)
        assert await response.bytes() == content

    RawServer.run(respond, test)

def test_a_part_from_the_wrong_place_is_refused() -> None:
    content = bytes(1000)

    def respond(head: str, count: int) -> bytes:
        if count == 1:
            return f"HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 0-0/{len(content)}\r\nContent-Length: 1\r\nETag: \"x\"\r\nConnection: close\r\n\r\n".encode() + content[:1]
        # Always the start, whatever was asked for.
        return f"HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 0-99/{len(content)}\r\nContent-Length: 100\r\nETag: \"x\"\r\nConnection: close\r\n\r\n".encode() + content[:100]

    async def test(base: str) -> None:
        with pytest.raises(RangeError):
            await FastGet.get(base + "/file", threads=2, retry_delay=Fast.RETRY_DELAY)

    RawServer.run(respond, test)

def test_a_part_of_unknown_size_falls_back_to_one_request() -> None:
    content = bytes(range(256)) * 4

    def respond(head: str, count: int) -> bytes:
        if RawServer.range_of(head) is not None:
            return b"HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 0-0/*\r\nContent-Length: 1\r\nConnection: close\r\n\r\n" + content[:1]
        return f"HTTP/1.1 200 OK\r\nContent-Length: {len(content)}\r\nConnection: close\r\n\r\n".encode() + content

    async def test(base: str) -> None:
        response = await FastGet.get(base + "/file", threads=4)
        assert await response.bytes() == content

    RawServer.run(respond, test)

def test_fields_leave_out_pseudo_fields() -> None:
    # RFC 9113 §8.3 and RFC 9114 §4.3: pseudo-fields are not header fields.
    headers = Headers([(":status", "206"), ("content-range", "bytes 0-0/1"), ("etag", '"x"'), ("x-raw", b"caf\xe9")])
    fields = FastGet.fields(headers)
    assert [name for name, _ in fields.iter_bytes()] == ["content-range", "etag", "x-raw"]
    assert fields.get_bytes("x-raw") == b"caf\xe9"

def test_fields_leave_out_hop_by_hop_fields() -> None:
    # RFC 9110 §7.6.1: Connection, the fields it names, and Proxy-Connection, Keep-Alive, TE, Transfer-Encoding and Upgrade are hop-by-hop.
    headers = Headers([("connection", "keep-alive, x-private"), ("keep-alive", "timeout=5"), ("x-private", "1"), ("transfer-encoding", "chunked"), ("te", "trailers"), ("upgrade", "h2c"), ("proxy-connection", "close"), ("etag", '"x"')])
    assert [name for name, _ in FastGet.fields(headers).iter_bytes()] == ["etag"]

class Parts:
    """A hand-written server serving content in ranges, with the validator of each response chosen by the test."""

    @staticmethod
    def answer(head: str, content: bytes, validator: str) -> bytes:
        byte_range = RawServer.range_of(head)
        if byte_range is None:
            return f"HTTP/1.1 200 OK\r\nContent-Length: {len(content)}\r\n{validator}Connection: close\r\n\r\n".encode() + content
        first, last = byte_range
        last = min(last, len(content) - 1)
        part = content[first:last + 1]
        return f"HTTP/1.1 206 Partial Content\r\nContent-Range: bytes {first}-{last}/{len(content)}\r\nContent-Length: {len(part)}\r\n{validator}Connection: close\r\n\r\n".encode() + part

def test_parts_of_different_versions_are_not_joined() -> None:
    # RFC 9110 §15.3.7.3: ranges can only be safely combined if they all have in common the same strong validator.
    # This server ignores If-Range and changes the resource after the first response.
    content = bytes(4000)

    def respond(head: str, count: int) -> bytes:
        return Parts.answer(head, content, 'ETag: "v1"\r\n' if count == 1 else 'ETag: "v2"\r\n')

    async def test(base: str) -> None:
        with pytest.raises(RangeError):
            await FastGet.get(base + "/file", threads=2, retry_delay=Fast.RETRY_DELAY)

    RawServer.run(respond, test)

@pytest.mark.parametrize("validator", ["", 'ETag: W/"v1"\r\n'])
def test_without_a_strong_validator_one_response_holds_all(validator: str) -> None:
    # RFC 9110 §15.3.7.3: with no strong validator in common, parts cannot be safely combined.
    content = bytes(range(256)) * 16
    ranges: List[Optional[Tuple[int, int]]] = []

    def respond(head: str, count: int) -> bytes:
        ranges.append(RawServer.range_of(head))
        return Parts.answer(head, content, validator)

    async def test(base: str) -> None:
        response = await FastGet.get(base + "/file", threads=4)
        assert await response.bytes() == content

    RawServer.run(respond, test)
    assert [byte_range for byte_range in ranges if byte_range != (0, 0)] == [None]

def test_an_unsatisfiable_first_octet_of_a_nonempty_resource_is_an_error() -> None:
    def respond(head: str, count: int) -> bytes:
        return b"HTTP/1.1 416 Range Not Satisfiable\r\nContent-Range: bytes */10\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"

    async def test(base: str) -> None:
        with pytest.raises(StatusError):
            await FastGet.get(base + "/file")

    RawServer.run(respond, test)

def test_a_part_of_unknown_complete_length_is_refused() -> None:
    def respond(head: str, count: int) -> bytes:
        if count == 1:
            return b'HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 0-0/1000\r\nContent-Length: 1\r\nETag: "x"\r\nConnection: close\r\n\r\n\x00'
        byte_range = RawServer.range_of(head)
        assert byte_range is not None
        first, last = byte_range
        return f'HTTP/1.1 206 Partial Content\r\nContent-Range: bytes {first}-{last}/*\r\nContent-Length: {last - first + 1}\r\nETag: "x"\r\nConnection: close\r\n\r\n'.encode() + bytes(last - first + 1)

    async def test(base: str) -> None:
        with pytest.raises(RangeError):
            await FastGet.get(base + "/file", threads=2)

    RawServer.run(respond, test)

def test_a_download_started_over_keeps_nothing_of_the_first_try() -> None:
    old = b"A" * 200_000
    new = b"B" * 1000

    def respond(head: str, count: int) -> bytes:
        if count <= 2:
            # Neither ranges nor a length: the first full response is cut off partway.
            body = old[:100_000]
            chunked = f"{len(body):x}\r\n".encode() + body + b"\r\n"
            return b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n" + chunked
        return f"HTTP/1.1 200 OK\r\nContent-Length: {len(new)}\r\nConnection: close\r\n\r\n".encode() + new

    async def test(base: str) -> None:
        response = await FastGet.get(base + "/file", retry_delay=Fast.RETRY_DELAY)
        assert await response.bytes() == new
        assert response.headers.get("content-length") == str(len(new))
        assert response.headers.get("transfer-encoding") is None

    RawServer.run(respond, test)

def test_credentials_do_not_follow_parts_to_another_origin(source: pathlib.Path, data: bytes) -> None:
    # As soyokaze does for a redirect itself: Authorization, Proxy-Authorization and Cookie are not sent to another origin.
    recorder = Recorder()

    async def other(request: Request) -> Response:
        recorder.record(request)
        return await FileResponse.serve(request, source)

    async def main() -> None:
        other_handle = await Server().serve(other, [Port.TCP(0)])

        async def first(request: Request) -> Response:
            return RedirectResponse(f"http://127.0.0.1:{other_handle.port}/file")

        handle = await Server().serve(first, [Port.TCP(0)])
        try:
            response = await FastGet.get(f"http://127.0.0.1:{handle.port}/file", threads=3, headers={"authorization": "Bearer secret", "cookie": "a=b"})
            assert await response.bytes() == data
        finally:
            await handle.close(Served.CLOSE_TIMEOUT)
            await other_handle.close(Served.CLOSE_TIMEOUT)

    asyncio.run(main())
    assert recorder.requests
    for _, headers in recorder.requests:
        assert "authorization" not in headers
        assert headers.get("cookie") != "a=b"

def test_credentials_stay_on_the_same_origin(source: pathlib.Path) -> None:
    recorder = Recorder()

    async def handler(request: Request) -> Response:
        recorder.record(request)
        if request.path() == "/start":
            return RedirectResponse("/file")
        return await FileResponse.serve(request, source)

    async def test(base: str) -> None:
        await FastGet.get(base + "/start", threads=2, headers={"authorization": "Bearer secret"})

    Served.run(handler, test)
    assert all(headers.get("authorization") == "Bearer secret" for _, headers in recorder.requests)

def test_a_failed_download_leaves_the_file_as_it_was(tmp_path: pathlib.Path) -> None:
    output = tmp_path / "output.bin"
    output.write_bytes(b"before")

    async def handler(request: Request) -> Response:
        return Response(500)

    async def test(base: str) -> None:
        with pytest.raises(StatusError):
            await FastGet.get(base + "/file", filepath=output)

    Served.run(handler, test)
    assert output.read_bytes() == b"before"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["output.bin"]

def test_a_download_cut_off_leaves_no_file(tmp_path: pathlib.Path, source: pathlib.Path) -> None:
    output = tmp_path / "output.bin"
    count = 0

    async def handler(request: Request) -> Response:
        nonlocal count
        count += 1
        if count > 1:
            return Response(503)
        return await FileResponse.serve(request, source)

    async def test(base: str) -> None:
        with pytest.raises(StatusError):
            await FastGet.get(base + "/file", threads=3, filepath=output)

    Served.run(handler, test)
    assert not output.exists()
    assert sorted(path.name for path in tmp_path.iterdir()) == [source.name]

def test_every_failure_is_reported_once(tmp_path: pathlib.Path, source: pathlib.Path) -> None:
    errors: List[str] = []

    class Recording(Callback):
        async def on_error(self, reason: str) -> None:
            errors.append(reason)

    async def handler(request: Request) -> Response:
        return await FileResponse.serve(request, source)

    async def test(base: str) -> None:
        with pytest.raises(OSError):
            await FastGet.get(base + "/file", filepath=tmp_path / "missing" / "output.bin", callback=Recording())

    Served.run(handler, test)
    assert len(errors) == 1

@pytest.mark.parametrize("url, name", [
    ("http://host/dir/file.iso", "file.iso"),
    ("http://host/dir/a%20b.iso", "a b.iso"),
    ("http://host/x/..%2Fescaped.bin", "escaped.bin"),
    ("http://host/%2Fetc%2Fpasswd", "passwd"),
    ("http://host/dir/..", "fastget-download"),
    ("http://host/%2E%2E", "fastget-download"),
    ("http://host/", "fastget-download"),
    ("http://host", "fastget-download"),
])
def test_the_output_name_stays_in_the_current_directory(url: str, name: str) -> None:
    output = CLICallback.output(url)
    assert output == pathlib.Path(name)
    assert len(output.parts) == 1
