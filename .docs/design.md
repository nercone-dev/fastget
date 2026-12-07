# Design

How the library downloads, and why it is done this way. See [docs/library.md](../docs/library.md) for the interface.

## The HTTP library

The library is built on soyokaze (`Client`, `Response`, `Headers`, `Version`), and `FastGet.get` returns a `soyokaze.Response`. Before, it used `urllib.request` and its own `Response` class. soyokaze speaks HTTP/1.1, HTTP/2 and HTTP/3 and gives the response body a piece at a time (`Response.chunk()`), which is what writing parts as they arrive needs.

Consequences:

- **Python 3.10 or later**, and Linux or macOS only, because soyokaze supports nothing else. Python 3.8 and 3.9 were dropped from `requires-python` and from CI.
- The old `Response.url`, `Response.content` and the `text`/`json` properties are gone. `soyokaze.Response` has `await bytes()`, `await text()` and `await json()`, and no URL.
- The old `chunk_size` argument is gone: soyokaze decides how large each piece is.

## The first request

The first request asks for `bytes=0-0`:

- `206` with a valid `Content-Range` starting at 0, a known complete length, and a strong validator: the server serves ranges. The parts are downloaded in parallel.
- Any other `206` (no `Content-Range`, a length of `*`, or no strong validator): the whole resource is asked for with one more request. RFC 9110 §15.3.7.3 says ranges "can only be safely combined if they all have in common the same strong validator"; without one, a resource that changes between parts would be mixed silently. This costs parallelism on servers that send neither a strong `ETag` nor a `Last-Modified`, which was judged the lower risk.
- `416` with `Content-Range: bytes */0`: the resource is empty. (RFC 9110 §14.4 says a 416 should carry the complete length; a request for the first octet of an empty resource can only be unsatisfiable.)
- Any other success (`200`): the server ignored the range. That response is the download, read as it is, so the content is not asked for twice. The old code dropped it and downloaded again.
- Anything else: `StatusError`.

HEAD is not used: some servers answer HEAD differently from GET, and a GET for one octet also tells whether ranges work.

## Parts

- Each part is downloaded by its own `soyokaze.Client`. One client shares one HTTP/2 connection among all its requests (soyokaze's `docs/client.md`, "HTTP/2 connection sharing"), which would defeat downloading over several connections. The first part reuses the client of the first request, and with it the connection.
- Every part is asked for at the URL the first request ended at after redirects, recorded with a `redirect_policy`. A redirector that picks among mirrors (download.opensuse.org does) would otherwise send the parts to different mirrors, whose copies may differ.
- When any of those redirects crossed to another origin, the parts are sent without `Authorization`, `Proxy-Authorization`, `Cookie` and `Host`. soyokaze removes these when it follows a cross-origin redirect itself; sending the parts straight to the target with the caller's fields would undo that and hand the caller's credentials to the other origin. (Found in review: the parts carried `Authorization` to the other origin.)
- Each part carries `If-Range` with the first response's strong `ETag`, or its `Last-Modified` when that is a strong validator. A weak `ETag` is never sent, nor a date when there is an entity tag (RFC 9110 §13.1.5). A server whose resource changed then answers `200`, which is refused with `RangeError` rather than mixed into the file.
- Each `206` must also carry the same validator as the first response, which catches a server or cache that ignores `If-Range`.
- RFC 9110 §8.8.2.2 lets a client take `Last-Modified` as strong when `Date` is at least one second later and the difference is large enough "to make clock synchronization issues unlikely". It gives no figure for that; FastGet asks for 60 seconds (`STRONG_DATE_MARGIN`), the margin RFC 2616 §13.3.3 used. This is a choice, not a rule of RFC 9110, and the tests check only what RFC 9110 requires.
- Each `206` must start where it was asked to, end no later, and give the same complete length. A shorter range than asked for is allowed (a server may send less) and the rest is asked for. More octets than the range holds is a `RangeError`.
- A part that fails on the way is made again from the octet it stopped at, not from its start. A download without ranges starts over, and `Destination.restart()` discards what the try before wrote: the next response may be of another version, and of another length.
- `max_retries` counts failures in a row. A request that brought data resets the count, so a long download is not ended by failures spread over hours.

Failures retried: `soyokaze.ClosedError`, `ProtocolError`, `StreamError`, `TimeoutError`, `IOError`, and `IncompleteError`. Not retried: status codes (as before), `RangeError`, TLS errors, invalid input: making the request again would give the same answer.

## The client configuration

`FastGet.config()` departs from soyokaze's defaults in three ways, each needed for downloading:

- `max_message_size` and `max_message_body_size` are raised to 2^64 − 1. soyokaze's default of 64 MiB fails any larger download with `LimitError` (checked: an 80 MB body fails at once).
- `max_redirects` is 20, as many as the Fetch standard allows. soyokaze follows none by default; urllib followed redirects, so not following them would have been a regression.
- The TLS signature algorithms and TLS 1.2 suites also name RSA. soyokaze's defaults are ECDSA only and reach only servers with an ECDSA certificate. Checked: proof.ovh.net (RSA certificate) fails the handshake, and so does download.opensuse.org, whose certificate is ECDSA but which refuses a ClientHello that offers ECDSA signatures only (reproduced with `openssl s_client -sigalgs`). Only forward-secret AEAD suites are added (`ECDHE-RSA-AES*-GCM`); TLS 1.3 suites and groups stay soyokaze's. ChaCha20 and plain `X25519` were not added because no server tried needed them, and soyokaze leaves them out on purpose.

`Accept-Encoding: identity` is always sent. soyokaze otherwise asks for `zstd, br, gzip, deflate` and decodes the body; a range then counts octets of the compressed body, and parts of it cannot be decoded apart or joined.

## The returned response

A `200` with the first response's end-to-end fields, and with `Content-Length` set to the size written. Left out: pseudo-fields (`:status` arrived among the fields over HTTP/2), hop-by-hop fields (RFC 9110 §7.6.1; a chunked first response would otherwise give `Transfer-Encoding` beside `Content-Length`), `Content-Range`, and for an empty resource the `Content-Type` of the 416's own body. The body is a `pathlib.Path` for a file (soyokaze reads such a body from disk when it is read) and `bytes` in memory.

## Files

`FileDestination` writes to a new file beside the output (`.name.<random>.part`, made with `O_EXCL` and mode 0666 less the umask, unlike `tempfile`'s 0600) and moves it into place with `os.replace` only when the download has succeeded. Before, the output was opened with `"wb"` at once: an existing file was lost even when the download failed, and a failed download left a file of full size with zero-filled holes, which looked complete.

`write` checks under the lock that the file is still open, since a write already running on the executor when the download is cancelled can finish after `abort()`.

## Errors

`FastGet.get` calls `on_error` exactly once for any failure, from the one place that catches it, naming the thread when a part failed. Before, failures outside the request paths (the output file could not be created, a callback raised) skipped `on_error`, and the command line exited 1 without a word.

## Command line

The command line uses nercone-modern 8. Modern 7 made the progress bars take their parts with `parts=` (the bar itself is `BarPart`, which used to be implicit) and replaced `strip_ansi` with `Text.measure` for the width of the first line; modern 8 changes nothing the command line relies on. A bar may now leave out its total and run indeterminate, but FastGet always passes one — the size from the server, or 1 when the size is unknown, below — so the indeterminate bar is not used. The rate is shown in bytes with `SizeSpeedPart`. The thread bars' totals come from `FastGet.split`, so they are exact.

Without `-o`, the output is the last segment of the URL's path, decoded and only then cut at `/`. The old code cut first and decoded after, so `%2F` became a slash again and `..%2Fx` wrote outside the current directory. `.`, `..` and an empty name become `fastget-download`.

When the size is unknown, the total bar shows DONE after the first octet, since a bar cannot go past its total. This is as before the rewrite.

## Tests

`tests/test_fastget.py` checks `ContentRange` against RFC 9110 §14.4, `If-Range` against §13.1.5, and downloads against two local servers: a soyokaze `Server` with `FileResponse.serve`, which answers ranges as the RFC says, and a hand-written HTTP/1.1 server for answers a correct server would not give (a body cut short, a part from the wrong place, a range of unknown length).

A body small enough to arrive with its head is read by soyokaze together with the head, so a connection that closes in it fails the request before any octet reaches FastGet. A test of resuming a part needs a body large enough to be read apart from its head.
