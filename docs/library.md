# Library

FastGet can be used from Python as well as from the command line. It is built on [soyokaze](https://github.com/nercone-dev/soyokaze), and the response it returns is a `soyokaze.Response`.

Python 3.10 or newer is required, on Linux or macOS (x86_64 or AArch64), which is what soyokaze supports.

```python
import asyncio
from nercone_fastget import FastGet

async def main() -> None:
    # Into memory: the body is bytes.
    response = await FastGet.get("https://example.com/file.iso", threads=8)
    data = await response.bytes()

    # To a file: the body is the pathlib.Path of the file.
    response = await FastGet.get("https://example.com/file.iso", threads=8, filepath="file.iso")
    print(response.status_code, response.version, response.headers.get("content-length"))

asyncio.run(main())
```

## `FastGet.get`

`FastGet.get(url, threads=4, headers=None, callback=None, filepath=None, timeout=30, max_retries=3, retry_delay=1, config=None)`

- `threads`: how many parts are downloaded at once. A server is downloaded from in parts only when it answers a range request with `206 Partial Content`, the full size, and a strong validator (a strong `ETag`, or a `Last-Modified` well before `Date`): parts can only be joined safely when they are known to be of the same version (RFC 9110 §15.3.7.3). Otherwise one request downloads all of it.
- `headers`: fields to send with every request, as a `soyokaze.Headers`, a mapping or pairs. A `User-Agent` is added unless one is given. `Accept-Encoding` is always `identity`: a range counts octets as the server sends them, so the parts of a compressed body could not be joined. `Range` and `If-Range` are left out, since FastGet sets them itself. When the first request is redirected to another origin, `Authorization`, `Proxy-Authorization`, `Cookie` and `Host` are not sent there, as soyokaze does for a redirect it follows.
- `callback`: a `Callback` (see below).
- `filepath`: where to write the file. Without it, the content is kept in memory. The data is written to a hidden file beside it (`.name.<random>.part`), which takes the place of `filepath` only once the download has succeeded; a failed download leaves `filepath` as it was and removes the hidden file.
- `timeout`: seconds each request may take until its response head arrives. `None` takes the client's (300 s); `0` waits forever.
- `max_retries`, `retry_delay`: a request that fails on the way (a closed connection, a timeout, a body cut short) is made again up to `max_retries` times, after `retry_delay` × the attempt number seconds. The count is of failures in a row: a request that brought data starts it again. A part made again asks only for what has not arrived yet; a download without ranges starts over and keeps nothing of the try before.
- `config`: the `soyokaze.ClientConfig` of every client the download uses, for a proxy, trusted roots and so on. By default `FastGet.config()`, which follows up to 20 redirects, sets no ceiling on a body's size, and also reaches servers with an RSA certificate. A configuration of your own takes the place of all of that, so start from `FastGet.config()` and change what you need:

  ```python
  config = FastGet.config()
  config.proxy = "http://127.0.0.1:8080"
  await FastGet.get(url, config=config)
  ```

The response returned is a `200` with the end-to-end fields of the server's first response (no pseudo-fields such as `:status`, no hop-by-hop fields such as `Transfer-Encoding`), `Content-Length` set to the size downloaded, and no `Content-Range`. Read it with `await response.bytes()`, `await response.text()` or `await response.json()`.

## Errors

- `StatusError`: the server answered with a status code that is not a success. `error.response` is that response.
- `RangeError`: the server answered a part with something other than what was asked for, or the resource changed while it was being downloaded (each part is asked for with `If-Range`, and its validator must equal the first response's).
- `IncompleteError`: a body ended early. It is made again; this is raised only once the retries are spent.
- `soyokaze.Error` and its subclasses: failures of the connection, TLS and so on.

`StatusError`, `RangeError` and `IncompleteError` are subclasses of `FastGetError`.

Some servers refuse several connections from one client at once (`429 Too Many Requests`). Use `threads=1` for them.

## `Callback`

Subclass `Callback` and override what you need. Every method is a coroutine.

| Method | Called |
| --- | --- |
| `on_start(filesize, threads, url, http_version)` | Once the size is known. `filesize` is `0` when it is unknown; `http_version` is a `soyokaze.Version`. |
| `on_update(thread, downloaded)` | As data arrives. `downloaded` is how much thread `thread` (from 1) has written so far. It goes back to 0 when a download without ranges starts over. |
| `on_retry(thread, attempt, max_attempts)` | Before a request is made again. Thread `0` is the first request, which learns the size. |
| `on_complete()` | When every part has been written. |
| `on_error(reason)` | Once, when the download fails, before the exception is raised. |

The parts are `FastGet.split(filesize, threads)`: a list of `(first, last)` positions.

## Other parts

- `ContentRange.parse(value)` reads a `Content-Range` field value (RFC 9110 §14.4) and returns `None` for an invalid one; `to_field()` writes it back.
- `Destination` is where the data goes: `write(offset, data)`, `restart()`, and `finish()` (which returns the body) or `abort()`. `FileDestination(path, size)` and `MemoryDestination(size)` are the two FastGet uses.
