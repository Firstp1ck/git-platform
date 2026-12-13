# Full local demo

Starting the demo currently launches the website alone. Owners need working
mirror previews, queued merges, workflow scans and runs, extension deliveries,
review routes and shared themes on the same disposable installation.

Keep the existing SQLite layout in `demo/data` and all local build inputs,
configuration and credentials in the ignored `demo` directory. Run the app
from that directory as a private mount, preserving production vault checks,
the existing runner sandbox and loopback-only web access. Do not import
live settings or configure external destinations implicitly.

Use the existing bounded repository commands, detect newly created work,
keep execution and delivery flags in their own processes, and stop owned
children with the launcher. Document setup, operator configuration, and
recovery. Verify a fresh checkout, restart, owner features, actual worker
activity and cleanup using disposable local data. Review the process and
storage boundaries independently before completion.

## Problems

The first namespace check could not create a mount point on a read-only
root. Use the existing Linux /srv mount point inside the private namespace.
