"""The back end of the Mac application.

`python -m clern.desktop` starts everything the platform needs on one machine and keeps it
running: a private PostgreSQL, the web server, the runner and the virtual machine in which
the sandbox containers run. The application's window (`macos/`) starts it and shows its pages.
"""
