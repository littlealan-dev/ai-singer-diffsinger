"""Public entry point for checking MusicXML against the original PDF."""

from .models import Problem, Validation
from .validate import validate

__all__ = ["Problem", "Validation", "validate"]
