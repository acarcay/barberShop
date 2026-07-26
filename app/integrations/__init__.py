"""Adapters for everything outside this process, behind ``Protocol`` interfaces.

Inner layers (services) depend on the protocols in
:mod:`app.integrations.protocols`, never on a concrete client, so an integration
can be swapped or faked without touching business logic.
"""
