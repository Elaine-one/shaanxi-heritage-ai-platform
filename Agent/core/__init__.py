# -*- coding: utf-8 -*-
"""Shared contracts and configuration constants for the canonical Agent.

This package holds transport-agnostic types only: importing it must not read
the environment, open clients or start background resources. Runtime assembly
belongs to ``Agent.bootstrap``; the execution boundary belongs to
``Agent.runtime``.
"""
