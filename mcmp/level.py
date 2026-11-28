import gzip
import io
import tempfile
import zlib
from pathlib import Path

# Match the vanilla limits used to read level.dat.
MAX_LEVEL_BYTES = 100 * 1024**2
MAX_DEPTH = 512
TAG_BYTE, TAG_STRING, TAG_LIST, TAG_COMPOUND = 1, 8, 9, 10
NUMBER_SIZES = {1: 1, 2: 2, 3: 4, 4: 8, 5: 4, 6: 8}
ARRAY_ITEM_SIZES = {7: 1, 11: 4, 12: 8}


class InvalidLevel(ValueError):
    pass


class LevelTags:
    """Locate a field in level.dat without decoding or rewriting the other NBT tags."""

    def __init__(self, data: bytes):
        self.source = io.BytesIO(data)
        self.size = len(data)

    def read(self, size: int) -> bytes:
        if size < 0:
            raise InvalidLevel
        data = self.source.read(size)
        if len(data) != size:
            raise InvalidLevel
        return data

    def tag(self) -> int:
        return self.read(1)[0]

    def name(self) -> bytes:
        return self.read(int.from_bytes(self.read(2), "big"))

    def count(self) -> int:
        count = int.from_bytes(self.read(4), "big", signed=True)
        if count < 0 or count > self.size - self.source.tell():
            raise InvalidLevel
        return count

    def skip(self, kind: int, depth: int) -> None:
        if depth > MAX_DEPTH:
            raise InvalidLevel
        if kind in NUMBER_SIZES:
            self.read(NUMBER_SIZES[kind])
        elif kind in ARRAY_ITEM_SIZES:
            self.read(self.count() * ARRAY_ITEM_SIZES[kind])
        elif kind == TAG_STRING:
            self.name()
        elif kind == TAG_LIST:
            item = self.tag()
            if item in NUMBER_SIZES:
                self.read(self.count() * NUMBER_SIZES[item])
            else:
                for _ in range(self.count()):
                    self.skip(item, depth + 1)
        elif kind == TAG_COMPOUND:
            while child := self.tag():
                self.name()
                self.skip(child, depth + 1)
        else:
            raise InvalidLevel

    def find(self, name: bytes, kind: int) -> None:
        while child := self.tag():
            if self.name() == name:
                if kind != child:
                    raise InvalidLevel
                return
            self.skip(child, 0)
        raise InvalidLevel

    def hardcore_offset(self) -> int:
        if self.tag() != TAG_COMPOUND:
            raise InvalidLevel
        self.name()
        self.find(b"Data", TAG_COMPOUND)
        self.find(b"difficulty_settings", TAG_COMPOUND)
        self.find(b"hardcore", TAG_BYTE)
        offset = self.source.tell()
        if self.tag() not in (0, 1):
            raise InvalidLevel
        return offset


def set_saved_hardcore(path: Path, enabled: bool) -> None:
    """Set the Minecraft 26.3 hardcore flag on the extracted working copy."""
    try:
        with gzip.open(path, "rb") as world:
            data = world.read(MAX_LEVEL_BYTES + 1)
        if len(data) > MAX_LEVEL_BYTES:
            raise InvalidLevel
        offset = LevelTags(data).hardcore_offset()
    except (OSError, EOFError, zlib.error, InvalidLevel) as error:
        raise InvalidLevel("No se pudo leer el ajuste de hardcore de la copia del mundo.") from error
    if data[offset] == enabled:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            with gzip.GzipFile(filename="", fileobj=output, mode="wb") as compressed:
                view = memoryview(data)
                compressed.write(view[:offset])
                compressed.write(bytes([enabled]))
                compressed.write(view[offset + 1:])
            output.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
