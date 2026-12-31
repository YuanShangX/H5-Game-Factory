"""Import all mapped tables into one metadata registry for Alembic."""

from .artifacts import Asset, Build, BuildAsset, Plan, Release, TestCase, TestResult, TestRun
from .base import Base
from .catalog import Batch, Game, Idea, IdeaSource
from .execution import Command, Decision, Event, Operation, Requirement, Run, Task, TaskSettings

__all__ = [
    "Asset",
    "Base",
    "Batch",
    "Build",
    "BuildAsset",
    "Command",
    "Decision",
    "Event",
    "Game",
    "Idea",
    "IdeaSource",
    "Operation",
    "Plan",
    "Release",
    "Requirement",
    "Run",
    "Task",
    "TaskSettings",
    "TestCase",
    "TestResult",
    "TestRun",
]
