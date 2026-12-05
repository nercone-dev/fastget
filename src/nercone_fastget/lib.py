import os
import re
import copy
import asyncio
import pathlib
import secrets
import threading
import email.utils
from dataclasses import dataclass
from importlib.metadata import version
from typing import BinaryIO, ClassVar, FrozenSet, Iterable, List, Mapping, Optional, Pattern, Tuple, Type, Union
from urllib.parse import urlsplit

import soyokaze
from soyokaze import Client, ClientConfig, ClientLimits, Headers, Redirect, Response, TLSConfig, Version

HeadersArgument = Optional[Union[Headers, Mapping[str, Union[str, bytes]], Iterable[Tuple[str, Union[str, bytes]]]]]

class Callback:
    """What FastGet.get reports as a download goes. Every method does nothing here: override the ones you need.

    Thread 0 is the first request, which learns the size; threads 1 and up download the parts.
    """

    async def on_start(self, filesize: int, threads: int, url: str, http_version: Version) -> None:
        pass

    async def on_update(self, thread: int, downloaded: int) -> None:
        pass

    async def on_retry(self, thread: int, attempt: int, max_attempts: int) -> None:
        pass

    async def on_complete(self) -> None:
        pass

    async def on_error(self, reason: str) -> None:
        pass

class FastGetError(Exception):
    """A download that FastGet gave up on for a reason of its own, not one the HTTP library raised."""

class StatusError(FastGetError):
    """The server answered with a status code that is not a success."""

    def __init__(self, response: Response) -> None:
        super().__init__(f"{response.status_code} {response.reason()}")
        self.response: Response = response

class RangeError(FastGetError):
    """The server answered a range request with something other than the range asked for, or the resource changed meanwhile."""

class IncompleteError(FastGetError):
    """A body ended before all of it had arrived. It is retried."""

@dataclass(frozen=True)
class ContentRange:
    """A Content-Range field value (RFC 9110 §14.4).

    `first` and `last` are the positions of the range the content holds, both None in an unsatisfied range (`*/length`).
    `complete_length` is None when the field says `*`.
    """

    unit: str
    first: Optional[int]
    last: Optional[int]
    complete_length: Optional[int]

    # range-unit SP ( first-pos "-" last-pos "/" ( complete-length / "*" ) / "*/" complete-length ), with the unit a token.
    SYNTAX: ClassVar[Pattern[str]] = re.compile(r"([!#$%&'*+\-.^_`|~0-9A-Za-z]+) (?:([0-9]+)-([0-9]+)/([0-9]+|\*)|\*/([0-9]+))")

    @classmethod
    def parse(cls, value: str) -> Optional["ContentRange"]:
        """The Content-Range a field value holds, or None when it is not valid."""
        match = cls.SYNTAX.fullmatch(value)
        if match is None:
            return None
        unit, first, last, complete_length, unsatisfied_length = match.groups()

        if unsatisfied_length is not None:
            return cls(unit, None, None, int(unsatisfied_length))

        first_position = int(first)
        last_position = int(last)
        length = None if complete_length == "*" else int(complete_length)
        if last_position < first_position:
            return None
        if length is not None and length <= last_position:
            return None
        return cls(unit, first_position, last_position, length)

    def to_field(self) -> str:
        """The field value, as parse reads it."""
        if self.first is None or self.last is None:
            return f"{self.unit} */{self.complete_length}"
        return f"{self.unit} {self.first}-{self.last}/{'*' if self.complete_length is None else self.complete_length}"

    def is_bytes(self) -> bool:
        """Whether the range is in bytes. Range units are case-insensitive (RFC 9110 §14.1)."""
        return self.unit.lower() == "bytes"

    def length(self) -> Optional[int]:
        """How many units the range holds, or None for an unsatisfied range."""
        if self.first is None or self.last is None:
            return None
        return self.last - self.first + 1

class Destination:
    """Where downloaded data is written. Writes may come from several threads at once, at any offset.

    A download ends with finish when it succeeds and with abort when it fails; nothing is written after either.
    """

    def write(self, offset: int, data: bytes) -> None:
        raise NotImplementedError

    def restart(self) -> None:
        """Forgets everything written, for a download that starts over."""
        raise NotImplementedError

    def finish(self) -> soyokaze.Body:
        """Ends a download that succeeded, and returns the body of the response FastGet.get returns."""
        raise NotImplementedError

    def abort(self) -> None:
        """Ends a download that failed, leaving nothing of it behind."""
        raise NotImplementedError

class FileDestination(Destination):
    """A file at path. The data is written to a new file beside it, which takes the place of path only once the download has succeeded."""

    def __init__(self, path: Union[str, "os.PathLike[str]"], filesize: int) -> None:
        self.path: pathlib.Path = pathlib.Path(path)
        self.lock: threading.Lock = threading.Lock()
        self.partial: pathlib.Path
        self.file: BinaryIO
        self.partial, self.file = FileDestination.create(self.path)
        try:
            if filesize:
                self.file.truncate(filesize)
        except BaseException:
            self.abort()
            raise

    @staticmethod
    def create(path: pathlib.Path) -> Tuple[pathlib.Path, BinaryIO]:
        """A new file beside path, made with the permissions the umask gives (unlike tempfile's, which are 0600)."""
        while True:
            partial = path.with_name(f".{path.name}.{secrets.token_hex(8)}.part")
            try:
                descriptor = os.open(partial, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o666)
            except FileExistsError:
                continue
            return partial, os.fdopen(descriptor, "r+b")

    def write(self, offset: int, data: bytes) -> None:
        with self.lock:
            if self.file.closed:
                raise ValueError("the download has ended")
            self.file.seek(offset)
            self.file.write(data)

    def restart(self) -> None:
        with self.lock:
            self.file.truncate(0)

    def finish(self) -> soyokaze.Body:
        with self.lock:
            self.file.close()
            os.replace(self.partial, self.path)
        return self.path

    def abort(self) -> None:
        with self.lock:
            self.file.close()
            self.partial.unlink(missing_ok=True)

class MemoryDestination(Destination):
    def __init__(self, filesize: int) -> None:
        self.buffer: bytearray = bytearray(filesize)
        self.lock: threading.Lock = threading.Lock()

    def write(self, offset: int, data: bytes) -> None:
        with self.lock:
            end = offset + len(data)
            if end > len(self.buffer):
                self.buffer.extend(bytes(end - len(self.buffer)))
            self.buffer[offset:end] = data

    def restart(self) -> None:
        with self.lock:
            self.buffer.clear()

    def finish(self) -> soyokaze.Body:
        with self.lock:
            return bytes(self.buffer)

    def abort(self) -> None:
        with self.lock:
            self.buffer = bytearray()

class FastGet:
    # Failures that may pass if the request is made again. Others (a refused certificate, a bad URL, a status code) would only fail again.
    RETRYABLE: ClassVar[Tuple[Type[BaseException], ...]] = (soyokaze.ClosedError, soyokaze.ProtocolError, soyokaze.StreamError, soyokaze.TimeoutError, soyokaze.IOError, IncompleteError)

    # As many as the Fetch standard allows.
    MAX_REDIRECTS: ClassVar[int] = 20

    # The largest number a limit of the library can hold: no ceiling on how large a downloaded body may be.
    UNBOUNDED: ClassVar[int] = 2 ** 64 - 1

    # soyokaze's own lists reach only servers with an ECDSA certificate. These add RSA ones, still with forward-secret AEAD suites only.
    TLS_CIPHERS: ClassVar[str] = "TLS_AES_256_GCM_SHA384:TLS_AES_128_GCM_SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES256-GCM-SHA384:ECDHE-RSA-AES128-GCM-SHA256"
    TLS_SIGNATURE_ALGORITHMS: ClassVar[str] = "ecdsa_secp521r1_sha512:ecdsa_secp384r1_sha384:ecdsa_secp256r1_sha256:rsa_pss_rsae_sha512:rsa_pss_rsae_sha384:rsa_pss_rsae_sha256:rsa_pkcs1_sha512:rsa_pkcs1_sha384:rsa_pkcs1_sha256"

    # RFC 9110 §8.8.2.2 takes Last-Modified as a strong validator when Date is at least a second later and there is "enough difference
    # between the Last-Modified and Date values to make clock synchronization issues unlikely". How much is enough is not given: a minute is.
    STRONG_DATE_MARGIN: ClassVar[int] = 60

    # Fields that a request may not carry to another origin than its own: soyokaze removes these when it follows a redirect to one.
    CREDENTIALS: ClassVar[FrozenSet[str]] = frozenset({"authorization", "proxy-authorization", "cookie", "host"})

    # Fields meant for one connection only (RFC 9110 §7.6.1), which say nothing of the response FastGet.get returns.
    HOP_BY_HOP: ClassVar[FrozenSet[str]] = frozenset({"connection", "proxy-connection", "keep-alive", "te", "transfer-encoding", "trailer", "upgrade"})

    DEFAULT_PORTS: ClassVar[Mapping[str, int]] = {"http": 80, "https": 443}

    @staticmethod
    def config() -> ClientConfig:
        """The client configuration FastGet.get uses when it is given none.

        Redirects are followed, a body's size has no ceiling, and servers with an RSA certificate are reached too.
        """
        # From the client's own limits, which differ from Limits() in having no floor on how fast a body arrives.
        limits = ClientLimits()
        limits.message.max_message_size = FastGet.UNBOUNDED
        limits.message.max_message_body_size = FastGet.UNBOUNDED
        tls = TLSConfig(ciphers=FastGet.TLS_CIPHERS, signature_algorithms=FastGet.TLS_SIGNATURE_ALGORITHMS)
        return ClientConfig(limits=limits, tls=tls, max_redirects=FastGet.MAX_REDIRECTS)

    @staticmethod
    def user_agent() -> str:
        return f"FastGet/{version('nercone-fastget')} (+https://github.com/nercone-dev/fastget/)"

    @staticmethod
    def headers(headers: HeadersArgument) -> Headers:
        """The fields every request of a download carries: the given ones, a User-Agent unless one is given, and Accept-Encoding: identity.

        Accept-Encoding is always identity: a range counts octets of the representation as sent, so the parts of a compressed one could not be put back together.
        Range and If-Range are left out: FastGet sets them itself, request by request.
        """
        result = Headers(headers)
        result.remove("range")
        result.remove("if-range")
        if result.get("user-agent") is None:
            result.set("user-agent", FastGet.user_agent())
        result.set("accept-encoding", "identity")
        return result

    @staticmethod
    def ranged(headers: Headers, first: int, last: int, validator: Optional[str]) -> Headers:
        """headers with a Range field for the octets first to last, and If-Range when there is a validator."""
        result = headers.copy()
        result.set("range", f"bytes={first}-{last}")
        if validator is not None:
            result.set("if-range", validator)
        return result

    @staticmethod
    def origin(url: str) -> Tuple[str, str, Optional[int]]:
        """The scheme, host and port of url, with the port filled in for http and https."""
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        return scheme, (parts.hostname or "").lower(), parts.port if parts.port is not None else FastGet.DEFAULT_PORTS.get(scheme)

    @staticmethod
    def without_credentials(headers: Headers) -> Headers:
        result = headers.copy()
        for name in FastGet.CREDENTIALS:
            result.remove(name)
        return result

    @staticmethod
    def validator(headers: Headers) -> Optional[str]:
        """The strong validator of a response with these fields, as an If-Range field carries it, or None (RFC 9110 §13.1.5).

        A strong entity tag, or else, when there is no entity tag, a Last-Modified that is a strong validator (RFC 9110 §8.8.2.2).
        """
        etag = headers.get("etag")
        if etag is not None:
            return None if etag.startswith("W/") else etag

        last_modified = headers.get("last-modified")
        date = headers.get("date")
        if last_modified is None or date is None:
            return None
        try:
            modified_at = email.utils.parsedate_to_datetime(last_modified)
            sent_at = email.utils.parsedate_to_datetime(date)
            if (sent_at - modified_at).total_seconds() < FastGet.STRONG_DATE_MARGIN:
                return None
        except (TypeError, ValueError):
            return None
        return last_modified

    @staticmethod
    def fields(headers: Headers) -> Headers:
        """The end-to-end fields of headers.

        Pseudo-fields of HTTP/2 and HTTP/3 (such as :status) are not header fields (RFC 9113 §8.3, RFC 9114 §4.3), and hop-by-hop fields,
        including those Connection names, are for one connection only (RFC 9110 §7.6.1).
        """
        named = {option.strip().lower() for value in headers.get_all("connection") for option in value.split(",")}
        hop_by_hop = FastGet.HOP_BY_HOP | named
        return Headers([(name, value) for name, value in headers.iter_bytes() if not name.startswith(":") and name.lower() not in hop_by_hop])

    @staticmethod
    def content_length(headers: Headers) -> Optional[int]:
        value = headers.get("content-length")
        if value is None or not (value.isascii() and value.isdigit()):
            return None
        return int(value)

    @staticmethod
    def content_range(headers: Headers) -> Optional[ContentRange]:
        """The Content-Range of a response, when it is a valid one in bytes."""
        value = headers.get("content-range")
        content_range = ContentRange.parse(value) if value is not None else None
        if content_range is None or not content_range.is_bytes():
            return None
        return content_range

    @staticmethod
    def split(filesize: int, threads: int) -> List[Tuple[int, int]]:
        """filesize octets split into threads ranges of first and last positions, as even as can be."""
        base, remainder = divmod(filesize, threads)
        ranges: List[Tuple[int, int]] = []
        start = 0
        for index in range(threads):
            size = base + (1 if index < remainder else 0)
            ranges.append((start, start + size - 1))
            start += size
        return ranges

    @staticmethod
    def client(config: ClientConfig, redirects: List[Redirect]) -> Client:
        """A client that appends every redirect it follows to redirects."""
        policy = config.redirect_policy

        def follow(redirect: Redirect) -> bool:
            if policy is not None and not policy(redirect):
                return False
            redirects.append(redirect)
            return True

        tracked = copy.copy(config)
        tracked.redirect_policy = follow
        return Client(tracked)

    @staticmethod
    def check(response: Response, first: int, last: Optional[int], filesize: Optional[int], ranged: bool, validator: Optional[str]) -> Optional[int]:
        """Raises unless response carries the octets from first that were asked for, and returns the position of the last one it carries (None if unknown).

        A part must have the validator of the first response: parts can be joined only when they share one strong validator (RFC 9110 §15.3.7.3).
        """
        if not response.is_success():
            raise StatusError(response)

        if not ranged:
            if response.status_code == 206:
                raise RangeError("the server sent a part to a request for all of the resource")
            return None if filesize is None else filesize - 1

        if response.status_code != 206:
            raise RangeError(f"the server answered a range request with {response.status_code} {response.reason()}: the resource may have changed")

        if validator is not None and FastGet.validator(response.headers) != validator:
            raise RangeError("the resource changed while it was being downloaded")

        content_range = FastGet.content_range(response.headers)
        if content_range is None or content_range.first is None or content_range.last is None:
            raise RangeError("the server sent a part without a valid Content-Range")
        if content_range.first != first or (last is not None and content_range.last > last):
            raise RangeError(f"the server sent {content_range.to_field()} for bytes {first}-{'' if last is None else last}")
        if content_range.complete_length != filesize:
            raise RangeError(f"the size of the resource changed from {filesize} to {content_range.complete_length}")
        return content_range.last

    @staticmethod
    async def send(client: Client, url: str, headers: Headers, timeout: Optional[float]) -> Response:
        return await client.get(url, headers=headers, timeout=timeout)

    @staticmethod
    async def probe(client: Client, url: str, headers: Headers, callback: Callback, timeout: Optional[float], max_retries: int, retry_delay: float) -> Response:
        """The response to a request for the first octet, which tells whether the server serves ranges and how large the resource is."""
        attempt = 0
        while True:
            try:
                return await FastGet.send(client, url, FastGet.ranged(headers, 0, 0, None), timeout)
            except FastGet.RETRYABLE:
                attempt += 1
                if attempt > max_retries:
                    raise
                await callback.on_retry(0, attempt, max_retries)
                await asyncio.sleep(retry_delay * attempt)

    @staticmethod
    async def download(client: Client, url: str, *, headers: Headers, thread: int, byte_range: Tuple[int, Optional[int]], filesize: Optional[int], ranged: bool, validator: Optional[str], destination: Destination, callback: Callback, response: Optional[Response] = None, timeout: Optional[float] = 30, max_retries: int = 3, retry_delay: float = 1) -> None:
        """Writes the octets of byte_range to destination.

        With ranged, they are asked for with Range, and a request made again asks only for what has not arrived.
        Otherwise the whole resource is asked for, and from the start each time. response, when given, is the first response to read.
        Up to max_retries requests in a row may fail; one that brings data starts the count again.
        """
        loop = asyncio.get_running_loop()
        first, last = byte_range
        offset = first
        downloaded = 0
        attempt = 0

        while True:
            start = offset
            try:
                if response is None:
                    request_headers = FastGet.ranged(headers, offset, last, validator) if ranged and last is not None else headers
                    response = await FastGet.send(client, url, request_headers, timeout)
                end = FastGet.check(response, offset, last, filesize, ranged, validator)

                while (data := await response.chunk()) is not None:
                    if end is not None and offset + len(data) > end + 1:
                        raise RangeError("the server sent more than it said it would")
                    await loop.run_in_executor(None, destination.write, offset, data)
                    offset += len(data)
                    downloaded += len(data)
                    await callback.on_update(thread, downloaded)
                response = None

                if end is not None and offset <= end:
                    raise IncompleteError(f"the body ended after {offset} of {end + 1} octets")
                if last is None or offset > last:
                    return
                # The server sent a shorter range than asked for: ask for the rest.
            except FastGet.RETRYABLE:
                response = None
                attempt = 1 if offset > start else attempt + 1
                if attempt > max_retries:
                    raise
                await callback.on_retry(thread, attempt, max_retries)
                await asyncio.sleep(retry_delay * attempt)
                if not ranged:
                    # What arrived may be of another version than what will: none of it is kept.
                    await loop.run_in_executor(None, destination.restart)
                    offset = first
                    downloaded = 0

    @staticmethod
    def reason(error: BaseException, tasks: List["asyncio.Task[None]"]) -> str:
        """How on_error tells of error: with the thread it came from, when it came from one."""
        for thread, task in enumerate(tasks, start=1):
            if task.done() and not task.cancelled() and task.exception() is error:
                return f"Thread {thread}: {error}"
        return str(error)

    @staticmethod
    async def get(url: str, threads: int = 4, headers: HeadersArgument = None, callback: Optional[Callback] = None, filepath: Optional[Union[str, "os.PathLike[str]"]] = None, timeout: Optional[float] = 30, max_retries: int = 3, retry_delay: float = 1, config: Optional[ClientConfig] = None) -> Response:
        """Downloads url, in threads parts at once when the server serves ranges.

        The response returned is a 200 whose body is the file at filepath as a pathlib.Path, or the content as bytes when there is no filepath.
        A file is written only once the download has succeeded; a failed one leaves filepath as it was.
        timeout bounds each request up to its response head, in seconds (None takes the client's, 0 sets no bound).
        config is the soyokaze ClientConfig of every client the download uses; by default FastGet.config().
        """
        callback = callback if callback is not None else Callback()
        tasks: List["asyncio.Task[None]"] = []
        try:
            return await FastGet.run(url, threads, FastGet.headers(headers), callback, filepath, timeout, max_retries, retry_delay, config if config is not None else FastGet.config(), tasks)
        except Exception as error:
            await callback.on_error(FastGet.reason(error, tasks))
            raise

    @staticmethod
    async def run(url: str, threads: int, headers: Headers, callback: Callback, filepath: Optional[Union[str, "os.PathLike[str]"]], timeout: Optional[float], max_retries: int, retry_delay: float, config: ClientConfig, tasks: List["asyncio.Task[None]"]) -> Response:
        """What FastGet.get does, but for reporting the error. The tasks downloading the parts are put in tasks."""
        redirects: List[Redirect] = []
        probe_client = FastGet.client(config, redirects)
        probe = await FastGet.probe(probe_client, url, headers, callback, timeout, max_retries, retry_delay)

        # Every part is asked for where the first request ended, so that a redirect that picks among mirrors does not send them to different ones.
        # The credentials soyokaze kept from crossing to another origin are kept from it here too.
        target = redirects[-1].target if redirects else url
        if any(FastGet.origin(redirect.origin) != FastGet.origin(redirect.target) for redirect in redirects):
            headers = FastGet.without_credentials(headers)

        content_range = FastGet.content_range(probe.headers)
        validator = FastGet.validator(probe.headers)
        first_response: Optional[Response] = None
        response_headers = FastGet.fields(probe.headers)
        filesize: Optional[int]
        if probe.status_code == 206 and content_range is not None and content_range.first == 0 and content_range.complete_length and validator is not None:
            filesize = content_range.complete_length
            ranged = True
            await probe.bytes()
        elif probe.status_code == 206:
            # Without a size, or without a strong validator to join the parts by (RFC 9110 §15.3.7.3), all of it is asked for by one request of its own.
            filesize = None
            ranged = False
            await probe.bytes()
        elif probe.status_code == 416 and content_range is not None and content_range.first is None and content_range.complete_length == 0:
            # Not even the first octet exists: the resource is empty. The content fields are those of the 416's own body.
            filesize = 0
            ranged = False
            response_headers.remove("content-type")
        elif probe.is_success():
            # The server ignored the range and sent all of it: that response is the download.
            filesize = FastGet.content_length(probe.headers)
            ranged = False
            first_response = probe
        else:
            raise StatusError(probe)

        threads = min(max(1, threads), filesize) if ranged and filesize else 1
        await callback.on_start(filesize or 0, threads, url, probe.version)

        destination: Destination = FileDestination(filepath, filesize or 0) if filepath is not None else MemoryDestination(filesize or 0)
        try:
            if filesize != 0:
                ranges: List[Tuple[int, Optional[int]]]
                if ranged and filesize is not None:
                    ranges = list(FastGet.split(filesize, threads))
                else:
                    ranges = [(0, None if filesize is None else filesize - 1)]
                clients = [probe_client] + [Client(config) for _ in range(len(ranges) - 1)]

                tasks.extend(asyncio.create_task(FastGet.download(client, target, headers=headers, thread=thread, byte_range=byte_range, filesize=filesize, ranged=ranged, validator=validator if ranged else None, destination=destination, callback=callback, response=first_response if thread == 1 else None, timeout=timeout, max_retries=max_retries, retry_delay=retry_delay)) for thread, (client, byte_range) in enumerate(zip(clients, ranges), start=1))
                try:
                    await asyncio.gather(*tasks)
                except BaseException:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    raise
            body = destination.finish()
        except BaseException:
            destination.abort()
            raise

        await callback.on_complete()

        size = len(body) if isinstance(body, bytes) else os.path.getsize(body) if isinstance(body, pathlib.Path) else 0
        response_headers.remove("content-range")
        response_headers.set("content-length", str(size))
        return Response(200, version=probe.version, headers=response_headers, body=body)
