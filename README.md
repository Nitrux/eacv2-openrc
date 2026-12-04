# Nitrux EasyAntiCheatV2 for OpenRC

Service files and configuration files to use EasyAntiCheatV2 with Nitrux.

## Launch with EAC preparation

Run this on the host as your desktop user:

```sh
eacv2-nx -- /path/to/EpicGamesLauncher-x86_64.AppImage
```

Use the same prefix in the launcher's desktop entry. Commands and arguments are passed directly, without a shell. A Flatpak launcher can also be started this way, for example:

```sh
eacv2-nx -- flatpak run com.heroicgameslauncher.hgl
```

The wrapper downloads Epic's setup from its official CDN into `~/.local/share/eacv2-nx/easyanticheat_eos_setup` only when a matching cached copy is missing. It requests one PolicyKit authorization, prepares EAC on the host, and opens the requested launcher as your normal user. Cancellation or failed preparation prevents launch.

The privileged helper checks the cache against the SHA-256 shipped in `data/setup.json` and executes a verified copy from a root-owned temporary directory. It verifies the installation, installs missing or outdated files with `--immutable=0` into the current writable overlay, authorizes your UID when required, and starts the OpenRC socket supervisor. It does not retain a root-owned installer or add a restoration marker or boot-time installation task. Epic's own registration and authorization state uses its normal `/var/lib/easyanticheat_eos` location.

The package uses elogind's versioned activation functions through a private library alias under `/run/eacv2-nx`. Installer compatibility commands stay outside the normal host search path. Runtime files are recreated by preparation after reboot. The pinned upstream setup currently supports x86_64 only; this does not add ARM64 EAC support.

When Epic changes the download, update the package's reviewed version and SHA-256 together. A mismatching download is refused. An idle supervisor is stopped and restarted automatically when installation needs updating. If EAC is serving a game, close the game before retrying the update.

The Flatpak example prepares the host service before opening the application; it does not change the application's sandbox permissions or establish that a particular game works across that boundary. Real-service installation and game startup still require testing on Nitrux hardware.

## Tests

```sh
make check
```

Tests use temporary files and substitute processes. They do not execute Epic's binary, request authorization, or change host services.

# Issues

If you find problems with the contents of this repository, please create an issue.

©2026 Nitrux Latinoamericana S.C.
