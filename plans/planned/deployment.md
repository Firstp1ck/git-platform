# Single-host deployment

A checkout currently needs manual setup and a foreground web process. Provide
a persistent Linux Compose deployment and a native systemd user service with
per-repository timers. Keep one application, a loopback-only listener, locked
dependencies, a private data directory and explicit offline migrations.
Use the existing account and worker commands. Enable no deliveries, mirrors,
merges or execution by default. Leave the sandbox runner on native Linux.

Verify the built site, account persistence, HTTPS origin checks, Git traffic,
worker dispatch and shutdown with throwaway data. Check the Compose model and
real image and verify systemd units and a timer. Document bootstrap, logs,
upgrades, offline recovery and the limits of each deployment.

## Problems

The host has Compose without Buildx. Use the resource-limited Docker engine
builder for image verification if needed. Context7 is quota-limited. Check
the installed tools and upstream documentation directly.
