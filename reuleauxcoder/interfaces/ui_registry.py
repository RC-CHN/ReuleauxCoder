"""Shared UI registration primitives for interface composition."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from reuleauxcoder.app.commands.capabilities import UIProfile

if TYPE_CHECKING:
    from reuleauxcoder.app.interaction_contracts import UIInteractor
    from reuleauxcoder.interfaces.view_registry import ViewRendererRegistry


@dataclass(frozen=True, slots=True)
class UIRegistration:
    """Concrete UI registration containing its view and interaction adapters."""

    profile: UIProfile
    view_registry: ViewRendererRegistry
    interactor: UIInteractor
