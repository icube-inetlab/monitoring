"""The TCP monitoring service (in Docker, or as the systemd unit monitoring-service).

A small TCP front-end around the monitor.py CLI: it accepts structured commands
on a control socket, maps them to monitor.py options, runs the acquisition as a
subprocess, and streams the measurement lines to connected consumers on a data
socket (instead of writing a CSV).
"""
