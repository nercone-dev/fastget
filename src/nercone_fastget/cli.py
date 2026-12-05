import math
import asyncio
import pathlib
import argparse
from typing import List, Optional
from urllib.parse import urlsplit, unquote

from soyokaze import Version
from modern import Color, ProgressBar, Terminal, Text
from modern.table import TablePart
from modern.progressbar import BarPart, NamePart, PercentagePart, ProgressPart, MessagePart, SpeedPart, ETAPart

from .lib import FastGet, Callback

class Size:
    @staticmethod
    def format(n: float) -> str:
        for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
            if n < 1024:
                return f"{n:.1f} {unit}"
            n /= 1024
        return f"{n:.1f} PiB"

class SizeSpeedPart(SpeedPart):
    """The rate in bytes per second, written with Size.format."""

    def render(self, bar: ProgressBar, width: Optional[int]) -> str:
        if bar.completed or bar.current <= 0:
            return ""
        rate = self.backend.rate()
        if rate is None or not math.isfinite(rate) or rate <= 0:
            return ""
        return str(bar.secondary_color) + Size.format(rate) + "/s" + str(Color("reset"))

class CLICallback(Callback):
    def __init__(self) -> None:
        self.progress: List[int] = []
        self.bars: List[Optional[ProgressBar]] = []
        self.total_bar: Optional[ProgressBar] = None

    @staticmethod
    def parts() -> List[TablePart[ProgressBar]]:
        return [BarPart(), NamePart(), PercentagePart(), ProgressPart(), SizeSpeedPart(), ETAPart(), MessagePart()]

    @staticmethod
    def output(url: str) -> pathlib.Path:
        """The file a URL is saved to when no output is given: the last segment of its path, in the current directory.

        The segment is decoded first and only then cut at slashes, so that an encoded slash (%2F) cannot reach another directory.
        """
        name = unquote(urlsplit(url).path).rsplit("/", 1)[-1]
        if name in ("", ".", "..") or "\0" in name:
            name = "fastget-download"
        return pathlib.Path(name)

    async def on_start(self, filesize: int, threads: int, url: str, http_version: Version) -> None:
        left  = f"{http_version} GET {url}"
        right = f"{Color('grey')}{threads} thread{'s' if threads > 1 else ''} / {Size.format(filesize) if filesize else 'Size unknown'}{Color('reset')}"

        left_len  = Text.measure(left)
        right_len = Text.measure(right)

        columns = Terminal.default().width()
        fit = (left_len + right_len + 1) <= columns

        print((left if fit else left[:max(0, columns - right_len - 4)] + "...") + ((" " * (columns - left_len - right_len) if fit else " ") + right))

        self.progress = [0] * (threads + 1)
        self.bars = [None] * (threads + 1)

        self.total_bar = ProgressBar("Download", filesize or 1, parts=CLICallback.parts())

        if threads > 1:
            for thread, (first, last) in enumerate(FastGet.split(filesize, threads), start=1):
                self.bars[thread] = ProgressBar(f"Thread {thread}", last - first + 1, parts=CLICallback.parts())

    async def on_update(self, thread: int, downloaded: int) -> None:
        delta = downloaded - self.progress[thread]
        if delta <= 0:
            return
        self.progress[thread] = downloaded

        if self.total_bar is not None:
            self.total_bar.update(delta)

        bar = self.bars[thread]
        if bar is not None:
            bar.update(delta)

    async def on_complete(self) -> None:
        for bar in self.bars:
            if bar is not None:
                bar.set_message(Size.format(bar.current))

        for bar in self.bars:
            if bar is not None:
                bar.finish()

        if self.total_bar is not None:
            self.total_bar.finish()

    async def on_retry(self, thread: int, attempt: int, max_attempts: int) -> None:
        bar = self.bars[thread] if thread < len(self.bars) else None
        if bar is None:
            print(f"{Color('yellow')}RETRY{Color('reset')} attempt {attempt}/{max_attempts}")
            return
        bar.set_message(f"{Color('yellow')}retry {attempt}/{max_attempts}{Color('reset')}")

    async def on_error(self, reason: str) -> None:
        print(f"{Color('red')}ERROR{Color('reset')} {reason}")

def main() -> None:
    parser = argparse.ArgumentParser(prog="fastget", description="High-speed File Downloading Tool")
    parser.add_argument("url", help="URL to download")
    parser.add_argument("-o", "--output", help="Output file path")
    parser.add_argument("-t", "--threads", type=int, default=4, help="Number of download threads (default: 4)")

    arg = parser.parse_args()

    output = pathlib.Path(arg.output) if arg.output else CLICallback.output(arg.url)

    try:
        asyncio.run(FastGet.get(arg.url, threads=arg.threads, callback=CLICallback(), filepath=output))
    except Exception:
        raise SystemExit(1)

    print(f"{Color('bright_green')}Downloaded{Color('reset')} to {output} {Color('grey')}{Size.format(output.stat().st_size)}{Color('reset')}")
