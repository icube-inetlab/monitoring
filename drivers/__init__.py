"""Boundary between the monitoring pipeline and the acquisition hardware.

``base`` defines what a driver and an open device must provide, ``errors`` the
failures a driver reports, and ``registry`` which drivers exist and how one is
loaded (ADR 0013). All three use the standard library only and load no driver,
so the package imports whichever drivers are installed, including none.

Each driver's adapter (``ppk2_adapter``) is a module of this package that
imports its driver; only the registry imports it, when that driver is selected.
"""
