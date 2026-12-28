import ipaddress
import mmap
import struct
from bisect import bisect_left, bisect_right

HEADER_SIZE = 34
SINGLE_DAY_VERSION = 0
MULTI_DAY_VERSION = 2
MODEL = 2
BITMAPS_PER_DAY = ("seen", "benign", "malicious", "suspicious", "3wh")
SEVERITY = ("malicious", "suspicious", "benign")

COOKIE_WITHOUT_RUNS = 12346
COOKIE_WITH_RUNS = 12347
OFFSETS_MIN_CONTAINERS = 4
ARRAY_MAX_VALUES = 4096
BITSET_BYTES = 8192


class RoaringBitmap:
    """One serialized Roaring bitmap, searched in place without loading its values.

    Format: https://github.com/RoaringBitmap/RoaringFormatSpec
    """

    def __init__(self, data: mmap.mmap, start: int):
        self._data = data
        self._start = start
        cookie = self._u32(start)
        self._has_runs = cookie & 0xFFFF == COOKIE_WITH_RUNS
        if self._has_runs:
            self._count = (cookie >> 16) + 1
            self._run_flags = start + 4
            self._keys = self._run_flags + (self._count + 7) // 8
        elif cookie == COOKIE_WITHOUT_RUNS:
            self._count = self._u32(start + 4)
            self._keys = start + 8
        else:
            msg = f"GreyNoise file uses an unknown bitmap encoding ({cookie:#x})"
            raise ValueError(msg)

        after_keys = self._keys + 4 * self._count
        self._offsets = after_keys
        self._computed_offsets: list[int] | None = None
        if self._has_runs and self._count < OFFSETS_MIN_CONTAINERS:
            self._computed_offsets = []
            self.end = after_keys
            for index in range(self._count):
                self._computed_offsets.append(self.end)
                self.end += self._container_size(index)
        elif self._count:
            self.end = self._container_start(self._count - 1) + self._container_size(self._count - 1)
        else:
            self.end = after_keys

    def __bool__(self) -> bool:
        return self._count > 0

    def __contains__(self, value: int) -> bool:
        key, low = value >> 16, value & 0xFFFF
        index = bisect_left(range(self._count), key, key=self._key)
        if index == self._count or self._key(index) != key:
            return False

        start = self._container_start(index)
        if self._is_run(index):
            runs = range(self._u16(start))
            run = bisect_right(runs, low, key=lambda i: self._u16(start + 2 + 4 * i)) - 1
            return run >= 0 and low - self._u16(start + 2 + 4 * run) <= self._u16(start + 4 + 4 * run)

        size = self._cardinality(index)
        if size > ARRAY_MAX_VALUES:
            return bool(self._data[start + (low >> 3)] >> (low & 7) & 1)
        position = bisect_left(range(size), low, key=lambda i: self._u16(start + 2 * i))
        return position < size and self._u16(start + 2 * position) == low

    def _u16(self, position: int) -> int:
        return struct.unpack_from("<H", self._data, position)[0]

    def _u32(self, position: int) -> int:
        return struct.unpack_from("<I", self._data, position)[0]

    def _key(self, index: int) -> int:
        return self._u16(self._keys + 4 * index)

    def _cardinality(self, index: int) -> int:
        return self._u16(self._keys + 4 * index + 2) + 1

    def _is_run(self, index: int) -> bool:
        return self._has_runs and bool(self._data[self._run_flags + index // 8] >> index % 8 & 1)

    def _container_start(self, index: int) -> int:
        if self._computed_offsets is not None:
            return self._computed_offsets[index]
        return self._start + self._u32(self._offsets + 4 * index)

    def _container_size(self, index: int) -> int:
        if self._is_run(index):
            return 2 + 4 * self._u16(self._container_start(index))
        cardinality = self._cardinality(index)
        return 2 * cardinality if cardinality <= ARRAY_MAX_VALUES else BITSET_BYTES


class GreyNoiseReader:
    """Reads GreyNoise Psychic model 2 files, covering one day or a range of days."""

    def __init__(self, path: str):
        with open(path, "rb") as f:
            header = f.read(HEADER_SIZE)
            if len(header) < HEADER_SIZE or header[:2] != b"GN":
                raise ValueError("File is not a GreyNoise Psychic database")  # noqa: TRY003
            self._data = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)

        try:
            self._days = self._read_days(model=header[2] + 1, version=header[3])
        except (struct.error, IndexError) as e:
            self.close()
            raise ValueError("GreyNoise file is truncated") from e  # noqa: TRY003
        except ValueError:
            self.close()
            raise

    def _read_days(self, model: int, version: int) -> list[dict[str, RoaringBitmap]]:
        if model != MODEL:
            msg = f"GreyNoise file has unsupported model {model}"
            raise ValueError(msg)

        position = HEADER_SIZE
        if version == SINGLE_DAY_VERSION:
            day_count = 1
        elif version == MULTI_DAY_VERSION:
            day_count = struct.unpack_from(">H", self._data, position)[0]
            position += 2 + 2 * day_count
        else:
            msg = f"GreyNoise file has unsupported version {version}"
            raise ValueError(msg)

        days = []
        for _ in range(day_count):
            day = {}
            for name in BITMAPS_PER_DAY:
                day[name] = RoaringBitmap(self._data, position)
                position = day[name].end
            days.append(day)

        if position > len(self._data):
            raise ValueError("GreyNoise file is truncated")  # noqa: TRY003
        if not any(day["seen"] for day in days):
            raise ValueError("GreyNoise file contains no IPs")  # noqa: TRY003
        return days

    def lookup(self, ip: str) -> dict | None:
        """Return the most severe classification across all days, or None if GreyNoise has not seen the IP."""
        address = ipaddress.ip_address(ip)
        if address.version != 4:
            return None

        number = int(address)
        days = [day for day in self._days if number in day["seen"]]
        if not days:
            return None

        classification = next((name for name in SEVERITY if any(number in day[name] for day in days)), "unknown")
        return {"classification": classification, "3wh": any(number in day["3wh"] for day in days)}

    def close(self) -> None:
        self._data.close()
