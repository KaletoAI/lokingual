"""Plugin interface. A plugin knows one game (or engine): where it is installed,
how to read its texts and how to deploy and package translations."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from ..core.memory import TranslationMemory
from ..core.units import ModInfo, TextUnit


@dataclass
class GameInstall:
    plugin_id: str
    path: str
    version: str = ""
    extra: dict = field(default_factory=dict)


@dataclass
class BuildResult:
    output_path: str
    entries: int
    mods: list[tuple[str, int]]            # (mod name, entries)
    backup_path: str = ""
    errors: list[str] = field(default_factory=list)


class GamePlugin(ABC):
    id: str = ""
    name: str = ""
    languages: dict[str, str] = {}          # language code -> game specific name

    @abstractmethod
    def detect(self, settings: dict) -> list[GameInstall]:
        """Find installations (settings may contain manual paths)."""

    @abstractmethod
    def list_mods(self, install: GameInstall, settings: dict) -> list[ModInfo]:
        """All translatable packages. For games without mods: one entry for the game itself."""

    def begin_scan(self, install: GameInstall, settings: dict) -> None:
        """Called once before the extract calls of a scan (e.g. to drop caches)."""

    @abstractmethod
    def extract(self, install: GameInstall, mod: ModInfo) -> list[TextUnit]:
        """Read the source strings of one package."""

    @abstractmethod
    def build(self, install: GameInstall, units: dict[str, list[TextUnit]], mods: dict[str, ModInfo],
              memory: TranslationMemory, lang: str, settings: dict, backup_dir: str) -> BuildResult:
        """Write the translation into the game's structure (deployment)."""
