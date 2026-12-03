"""Typed proposals shared by extraction and its consumers."""

from dataclasses import dataclass


@dataclass(frozen=True)
class DossierPick:
    index: int
