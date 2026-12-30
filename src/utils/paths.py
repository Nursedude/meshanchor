"""
MeshAnchor Path Constants

Centralized path definitions to reduce hardcoding across the codebase.

IMPORTANT: Always use get_real_user_home() instead of Path.home() when
the path should be in the user's home directory. This handles the case
where MeshAnchor is run with sudo but needs to access the real user's
config files, not root's.
"""

from pathlib import Path
from typing import Optional
import logging
import os
import tempfile

# Stdlib logging only — this module is deliberately dependency-light (it is
# imported by nearly everything, including utils.logging_config itself), so
# it must not reach for the project logger factory.
logger = logging.getLogger(__name__)


# ============================================================================
# Core utility functions - use these instead of Path.home()
# ============================================================================

def _resolve_home_for_user(username: str) -> Path:
    """Resolve the home directory for a username via pwd (not hardcoded /home)."""
    try:
        import pwd
        return Path(pwd.getpwnam(username).pw_dir)
    except (KeyError, ImportError):
        # Fallback if user not in passwd or pwd unavailable (non-POSIX)
        return Path(f'/home/{username}')


def get_real_user_home() -> Path:
    """
    Get the real user's home directory, even when running as root via sudo.

    IMPORTANT: Use this instead of Path.home() for user config files.
    When MeshAnchor is run with 'sudo python3 src/launcher.py', Path.home()
    returns /root, but we want /home/<actual_user>.

    Returns:
        Path to the real user's home directory
    """
    # Check SUDO_USER first (with path traversal protection)
    sudo_user = os.environ.get('SUDO_USER', '')
    if sudo_user and sudo_user != 'root' and '/' not in sudo_user and '..' not in sudo_user:
        return _resolve_home_for_user(sudo_user)

    # Try LOGNAME as secondary
    logname = os.environ.get('LOGNAME', '')
    if logname and logname != 'root' and '/' not in logname and '..' not in logname:
        return _resolve_home_for_user(logname)

    # Fallback to current user (may be /root under sudo)
    return Path.home()


def chown_to_operator(*paths) -> None:
    """Hand root-created config artifacts back to the real operator.

    Under sudo a file written by root in the operator's home stays root-owned,
    which breaks every later user-mode reader/writer. Any writer that persists
    to ``get_real_user_home()`` while possibly running as root must call this.
    Best-effort: a chown failure leaves the file root-usable, never raises.
    Ported from MeshForge (2026-07-18) for the role engine's ``write_role``.
    """
    sudo_user = os.environ.get('SUDO_USER', '')
    if not sudo_user or sudo_user == 'root' or '/' in sudo_user \
            or '..' in sudo_user:
        return
    try:
        import pwd
        pw = pwd.getpwnam(sudo_user)
        for p in paths:
            p = Path(p)
            if p.exists() and p.stat().st_uid == 0:
                os.chown(str(p), pw.pw_uid, pw.pw_gid)
    except (KeyError, OSError):
        pass  # non-critical: still root-usable


def get_real_username() -> str:
    """
    Get the real username, even when running as root via sudo.

    Returns:
        The real username string
    """
    sudo_user = os.environ.get('SUDO_USER', '')
    if sudo_user and sudo_user != 'root' and '/' not in sudo_user and '..' not in sudo_user:
        return sudo_user

    logname = os.environ.get('LOGNAME', '')
    if logname and logname != 'root' and '/' not in logname and '..' not in logname:
        return logname

    return os.environ.get('USER', 'unknown')


def path_present(path, *, follow_symlinks: bool = True) -> bool:
    """Strict existence for a reader that REPORTS state: True = present,
    False ONLY when the path is missing (ENOENT, ENOTDIR). Every other
    OSError RAISES — PermissionError, ELOOP, EIO.

    Why not the pathlib existence test: Python 3.14 made it RETURN False on
    a PermissionError (3.13 raised it; measured 2026-12-07 in MeshForge,
    3.13.5 vs 3.14.10), so a reader mapping that False to a missing-state
    turned an untraversable directory into "first run, nothing there".
    Ported from MeshForge ``utils.paths.path_present`` (same body).
    """
    try:
        if follow_symlinks:
            os.stat(path)
        else:
            os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


# ============================================================================
# Path classes
# ============================================================================

class MeshtasticPaths:
    """Paths related to meshtasticd configuration"""

    ETC_BASE = Path('/etc/meshtasticd')
    CONFIG_FILE = ETC_BASE / 'config.yaml'
    CONFIG_D = ETC_BASE / 'config.d'
    AVAILABLE_D = ETC_BASE / 'available.d'

    @classmethod
    def ensure_config_dirs(cls) -> bool:
        """Create configuration directories if they don't exist. Returns True on success."""
        try:
            cls.CONFIG_D.mkdir(parents=True, exist_ok=True)
            cls.AVAILABLE_D.mkdir(parents=True, exist_ok=True)
            return True
        except PermissionError:
            return False


class ReticulumPaths:
    """Paths related to Reticulum/RNS configuration.

    Uses get_real_user_home() so that .reticulum resolves to the real
    user's home (e.g. /home/user/.reticulum) even when running under sudo.

    Resolution order (mirrors RNS.Reticulum.__init__):
      1. /etc/reticulum/config (system-wide)
      2. ~/.config/reticulum/config (XDG-style)
      3. ~/.reticulum/config (traditional fallback)
    """

    # System-wide paths
    ETC_BASE = Path('/etc/reticulum')
    ETC_STORAGE = ETC_BASE / 'storage'
    ETC_RATCHETS = ETC_STORAGE / 'ratchets'
    ETC_RESOURCES = ETC_STORAGE / 'resources'
    ETC_CACHE = ETC_STORAGE / 'cache'
    ETC_ANNOUNCE_CACHE = ETC_CACHE / 'announces'
    ETC_DISCOVERY = ETC_STORAGE / 'discovery'
    ETC_INTERFACES = ETC_BASE / 'interfaces'

    @classmethod
    def ensure_system_dirs(cls) -> bool:
        """Create system-wide Reticulum directories if they don't exist.

        RNS requires a 'storage' subdirectory in its config directory.
        When using /etc/reticulum/config, this means /etc/reticulum/storage
        must exist with proper permissions before rnsd can start.

        The 'ratchets' subdirectory is required by RNS Identity.persist_job()
        for key ratcheting support. The 'resources' subdirectory is required
        by RNS Reticulum.__init__() for resource storage. The 'cache/announces'
        subdirectory is required by Transport jobs for announce caching.
        Without these, rnsd crashes with PermissionError.

        Also fixes file permissions inside storage/ — if files were created
        by a different user (e.g. root vs rnsd), Transport jobs fail with
        PermissionError on individual announce cache files.

        Returns:
            True if directories exist or were created, False on permission error.

        Note:
            Requires root/sudo to create directories in /etc.
        """
        try:
            # A symlinked storage/ is refused BEFORE any mkdir (fourth read,
            # F4): as root these mkdirs followed it and created ratchets/,
            # cache/ ... inside the link's target. The walk refuses it too.
            if cls.ETC_STORAGE.is_symlink():
                import logging
                logging.getLogger(__name__).warning(
                    "RNS storage %s is a symlink — not creating directories "
                    "through it. Replace it with a real directory owned by "
                    "rnsd's user.", cls.ETC_STORAGE)
                return False
            # Save and clear umask so mkdir gets the actual mode we request.
            # Default umask 0o022 would turn 0o777 into 0o755.
            old_umask = os.umask(0)
            try:
                cls.ETC_BASE.mkdir(mode=0o755, parents=True, exist_ok=True)
                # Born 0755, NOT world-writable (B2, 2026-10-15): the walk
                # below hands the tree to rnsd's own user, so a writer outside
                # that user is not needed and a world-writable dir lets any
                # local user rename rnsd's key away.
                cls.ETC_STORAGE.mkdir(mode=0o755, parents=True, exist_ok=True)
                cls.ETC_RATCHETS.mkdir(mode=0o755, parents=True, exist_ok=True)
                cls.ETC_RESOURCES.mkdir(mode=0o755, parents=True, exist_ok=True)
                cls.ETC_CACHE.mkdir(mode=0o755, parents=True, exist_ok=True)
                cls.ETC_ANNOUNCE_CACHE.mkdir(mode=0o755, parents=True, exist_ok=True)
                cls.ETC_DISCOVERY.mkdir(mode=0o755, parents=True, exist_ok=True)
                cls.ETC_INTERFACES.mkdir(mode=0o755, parents=True, exist_ok=True)
            finally:
                os.umask(old_umask)

            # Fix file permissions inside storage/ — rnsd Transport jobs
            # need read/write on all files under cache/announces/ and
            # ratchets/.  If files were created by a different user,
            # rnsd crashes with PermissionError on individual files.
            cls._fix_storage_file_permissions()

            return True
        except PermissionError:
            return False

    @classmethod
    def _rnsd_storage_owner(cls):
        """(uid, gid) rnsd runs as, read from its OWN key — or None.

        rnsd creates ``storage/transport_identity`` itself, so the key's owner
        IS rnsd's user (measured 2026-10-15: equal to the unit's ``User=`` on
        all 9 rnsd boxes). None when there is no key yet (fresh box), the
        owner is root (rnsd as root: nothing measured says who else writes),
        or the "key" is not a regular file — a symlink there names whoever
        planted it, not rnsd (``lstat``, never ``stat``: W2, 2026-10-15).
        No subprocess, no systemctl: the file is the witness.
        """
        import stat
        try:
            st = (cls.ETC_STORAGE / "transport_identity").lstat()
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode) or st.st_uid == 0:
            return None
        return (st.st_uid, st.st_gid)

    @classmethod
    def _fix_storage_file_permissions(cls):
        """Keep /etc/reticulum/storage/ usable by rnsd WITHOUT world-write.

        B2 closed by OWNERSHIP (operator "go", 2026-10-15). Measured on all 9
        rnsd boxes: rnsd and every non-root RNS consumer (nomadnet, lxmd, the
        gateway, map services, mini, the MeshAnchor daemon) run as ONE user,
        and that user owns rnsd's key. So when that owner is known
        (``_rnsd_storage_owner``) and is not root:
          * as root, every entry not owned by it is chowned to it — root-made
            files (sudo TUI, a root lxmd) can no longer lock rnsd out, the
            failure the old 0666/0777 widening existed to prevent;
          * dirs are set 0755, files lose group/other WRITE, and a key-shaped
            file (identity-named, or exactly 64 bytes — an RNS private
            identity's size) is set 0600.
        Not root: no chown; modes are narrowed only on entries this process
        owns.

        Owner unknown: the LEGACY shared-write fallback (dirs 0777, files
        0666, never widening a key) runs ONLY when the key is ABSENT — a fresh
        box where rnsd must still create it. A key that exists but names no
        usable owner (root-owned after one ``sudo cp``, or not a regular file)
        changes NOTHING but narrowing (W3, 2026-10-15). A sticky root was
        tried and reverted (rnsd's tmp + os.replace of known_destinations
        fails under it once that file is another uid's).

        **Symlink-safe** (non-author read 2026-10-15, W1/W2/W6). This runs as
        ROOT on every sudo TUI start over a tree rnsd's user owns, so that user
        can plant or swap links in it; a check-then-chmod followed a swapped
        link 671/3000 times (measured) and a swapped PARENT dir redirected
        ``cache/<name>`` outside. So: a symlinked storage root is refused with
        a warning; the tree is walked with ``os.fwalk`` (directory fds, no
        path re-resolution); each file is opened relative to its dir with
        ``O_NOFOLLOW|O_NONBLOCK`` and must be a regular file; every change is
        ``fchmod``/``fchown`` on that fd; a multi-link file is never touched at
        all — neither owner nor mode (W7: a hardlink is another name for an
        OUTSIDE inode, and ``fs.protected_hardlinks`` still lets rnsd's user
        link any file it holds r+w on). The config-dir tail gets the same
        treatment — /etc/reticulum is group-writable, so a link planted as
        ``identity`` would otherwise be chmod-ed through.

        **A root-owned file that is not world-readable is left exactly as it
        is** (W8, operator's call 2026-10-15): rnsd's user can MOVE such a
        file into the tree (root 0600 fleet backups sit in its home), and
        handing it over — or widening it in the legacy branch — would give
        away a root secret. The walk cannot tell "root made it here" from
        "moved in", so it refuses both and names each in one WARNING; a
        root-made 0600 file rnsd needed would then show on the record, not
        outside the app. Root-made SHARED files (0644 caches, the lock-out
        the ownership rule exists for) are still handed over. A subtree the
        walk cannot open is named too (W9), never skipped silently.

        Runs on every gateway connect and sudo TUI start, so it must agree
        with the hand roll — the old walk put 0777/0666 straight back.
        """
        import stat

        summary = {"left_alone": [], "unopened": [], "refused": None}
        storage_root = cls.ETC_STORAGE
        try:
            root_st = storage_root.lstat()
        except OSError:
            return summary
        if stat.S_ISLNK(root_st.st_mode):
            import logging
            logging.getLogger(__name__).warning(
                "RNS storage %s is a symlink — permission walk REFUSED (it "
                "runs as root; a link would redirect it outside the tree). "
                "Replace it with a real directory owned by rnsd's user.",
                storage_root)
            summary["refused"] = f"{storage_root} is a symlink"
            return summary
        if not stat.S_ISDIR(root_st.st_mode):
            return summary
        owner = cls._rnsd_storage_owner()
        try:
            (storage_root / "transport_identity").lstat()
            key_absent = False
        except FileNotFoundError:
            key_absent = True
        except OSError:
            key_absent = False
        legacy = owner is None and key_absent
        as_root = os.geteuid() == 0
        shed_write = stat.S_IWGRP | stat.S_IWOTH
        nofollow = (os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                    | getattr(os, "O_CLOEXEC", 0))

        def hand_over(fd: int, st) -> None:
            if owner is not None and as_root and (st.st_uid, st.st_gid) != owner:
                os.fchown(fd, owner[0], owner[1])

        def root_private(st) -> bool:
            return st.st_uid == 0 and not (st.st_mode & stat.S_IROTH)

        left_alone = summary["left_alone"]   # root-private, never handed over
        unopened = summary["unopened"]       # subtrees left unchecked
        dir_probe = (os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                     | getattr(os, "O_CLOEXEC", 0))
        here = [str(storage_root)]           # the dir being processed

        def _unopened(err: OSError) -> None:
            # Only a race reaches this (each subdir is probed first, below);
            # fwalk gives a bare name, so the best context is the last dir.
            unopened.append(f"{here[0]}/…/{getattr(err, 'filename', '?')} "
                            f"({err.strerror or err})")

        def dir_mode(current: int) -> int:
            if owner is not None:
                return 0o755
            return 0o777 if legacy else current & ~shed_write

        def file_mode(fname: str, st) -> int:
            current = stat.S_IMODE(st.st_mode)
            if "identity" in fname.lower() or st.st_size == 64:
                return 0o600 if owner is not None else current & ~shed_write
            if legacy:
                return current | 0o666
            return current & ~shed_write

        try:
            for dp, dirs, filenames, dfd in os.fwalk(
                    str(storage_root), follow_symlinks=False,
                    onerror=_unopened):
                here[0] = dp
                try:
                    dst = os.fstat(dfd)
                except OSError:
                    continue
                if root_private(dst):
                    # Left exactly as it is, SUBTREE included: a root 0700
                    # dir of root files is one root-made thing (third read).
                    left_alone.append(dp)
                    dirs[:] = []
                    continue
                try:
                    hand_over(dfd, dst)
                    want = dir_mode(stat.S_IMODE(dst.st_mode))
                    if stat.S_IMODE(dst.st_mode) != want:
                        os.fchmod(dfd, want)
                except OSError:
                    pass
                # Probe each subdir HERE, where its full path is known: a
                # failure (EACCES, or EMFILE at the fd limit — the one root can
                # hit) is named by path and pruned, instead of killing fwalk's
                # generator outside its onerror (third non-author read).
                keep = []
                for name in dirs:
                    try:
                        os.close(os.open(name, dir_probe, dir_fd=dfd))
                        keep.append(name)
                    except OSError as e:
                        unopened.append(f"{os.path.join(dp, name)} "
                                        f"({e.strerror or e})")
                dirs[:] = keep

                for fname in filenames:
                    try:
                        fd = os.open(fname, nofollow, dir_fd=dfd)
                    except OSError:
                        continue    # a link (ELOOP), gone, or unreadable
                    try:
                        st = os.fstat(fd)
                        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                            continue
                        if root_private(st):
                            left_alone.append(os.path.join(dp, fname))
                            continue
                        hand_over(fd, st)
                        want = file_mode(fname, st)
                        if want != stat.S_IMODE(st.st_mode):
                            os.fchmod(fd, want)
                    except OSError:
                        pass        # Best effort — some files may be locked
                    finally:
                        os.close(fd)
        except OSError as e:
            unopened.append(f"{here[0]} (walk stopped: {e.strerror or e})")

        if left_alone or unopened:
            import logging
            log = logging.getLogger(__name__)
            if left_alone:
                log.warning(
                    "RNS storage walk left %d root-owned private entr(y/ies) as "
                    "they are (never handed to rnsd's user): %s%s — if rnsd "
                    "needs one, fix its owner by hand.", len(left_alone),
                    ", ".join(left_alone[:3]),
                    " …" if len(left_alone) > 3 else "")
            if unopened:
                log.warning(
                    "RNS storage walk could not open %d subtree(s), left "
                    "unchecked: %s%s", len(unopened), ", ".join(unopened[:3]),
                    " …" if len(unopened) > 3 else "")

        # Also fix files in the config directory itself (identity, config).
        # NomadNet and other RNS clients need to read the identity file to
        # authenticate with rnsd's shared instance.  If the identity was
        # created by root (via sudo MeshAnchor), non-root users can't read
        # it and RNS generates a different identity → auth mismatch.
        # No-follow (W6): this dir is group-writable, so a planted link here
        # would make its target world-readable.
        for fname in ('identity', 'config'):
            try:
                fd = os.open(str(cls.ETC_BASE / fname), nofollow)
            except OSError:
                continue
            try:
                st = os.fstat(fd)
                if (stat.S_ISREG(st.st_mode) and st.st_nlink == 1
                        and not (st.st_mode & stat.S_IROTH)):
                    os.fchmod(fd, stat.S_IMODE(st.st_mode)
                              | stat.S_IROTH | stat.S_IRGRP)
            except OSError:
                pass
            finally:
                os.close(fd)
        return summary

    @staticmethod
    def storage_walk_note(summary) -> Optional[str]:
        """One operator-facing line for a walk summary, or None when clean.

        The TUI logs to a FILE only, so the walk's WARNING never reaches the
        screen; every caller prints this instead (third non-author read)."""
        if not summary:
            return None
        parts = []
        if summary.get("refused"):
            parts.append(f"REFUSED — {summary['refused']}")
        for key, label in (("left_alone", "root-owned private entr(y/ies) "
                            "left as they are"),
                           ("unopened", "subtree(s) not checked")):
            items = summary.get(key) or []
            if items:
                more = " …" if len(items) > 3 else ""
                parts.append(f"{len(items)} {label}: "
                             f"{', '.join(items[:3])}{more}")
        return "; ".join(parts) or None

    @classmethod
    def get_config_dir(cls) -> Path:
        """Get Reticulum config directory.

        Checks locations in the same order as RNS.Reticulum.__init__:
          1. /etc/reticulum/ (system-wide)
          2. ~/.config/reticulum/ (XDG-style)
          3. ~/.reticulum/ (traditional, default)
        """
        # System-wide config
        if Path('/etc/reticulum').is_dir() and Path('/etc/reticulum/config').is_file():
            return Path('/etc/reticulum')

        # XDG-style user config
        user_home = get_real_user_home()
        xdg_dir = user_home / '.config' / 'reticulum'
        if xdg_dir.is_dir() and (xdg_dir / 'config').is_file():
            return xdg_dir

        # Traditional fallback
        return user_home / '.reticulum'

    @classmethod
    def get_config_file(cls) -> Path:
        """Get main RNS config file"""
        return cls.get_config_dir() / 'config'

    @classmethod
    def get_interfaces_dir(cls) -> Path:
        """Get RNS custom interfaces directory (for plugins like Meshtastic_Interface)"""
        return cls.get_config_dir() / 'interfaces'

    @classmethod
    def get_shared_rpc_key(cls) -> Optional[str]:
        """Resolve the rnsd shared-instance rpc_key for client config writers.

        Mirrors MeshForge's helper of the same name. rnsd derives its RPC
        key from the transport identity's private bytes by default. Any
        client using a different configdir gets a different identity and
        therefore a different key — every RPC to rnsd then fails with
        ``AuthenticationError: digest sent was rejected``.

        Resolution order:
          1. Explicit ``rpc_key`` line in the active RNS config — return
             it verbatim. (Pinning makes the key deterministic and
             identity-independent. Operators on RNS 1.1.x typically pin.)
          2. Derive from rnsd's transport identity (RNS 1.2.0 default):
             ``Identity.full_hash(transport_identity.private_key)`` read
             from ``<configdir>/storage/transport_identity``.
          3. Return None — caller writes no rpc_key line and falls back
             to RNS's own derivation (works only when client and rnsd
             share the same configdir/identity).

        Note: the RNS option name is literally ``rpc_key``. An older
        variant used ``shared_instance_rpc_key`` which RNS silently
        ignores; do not propagate that name.

        Returns the 64-char lowercase hex string, or None.
        """
        cfg = cls.get_config_file()
        try:
            text = cfg.read_text()
        except (OSError, PermissionError):
            text = ""
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith('#'):
                continue
            if '=' not in line:
                continue
            name, _, value = line.partition('=')
            if name.strip() != 'rpc_key':
                continue
            key = value.strip()
            if len(key) == 64 and all(c in '0123456789abcdefABCDEF' for c in key):
                return key.lower()
            return None

        try:
            import RNS  # type: ignore
            identity_path = cls.get_config_file().parent / 'storage' / 'transport_identity'
            if identity_path.is_file():
                identity = RNS.Identity.from_file(str(identity_path))
                if identity is not None:
                    return RNS.Identity.full_hash(identity.get_private_key()).hex()
        except Exception:
            return None

        return None

    @classmethod
    def get_configured_instance_name(cls) -> str:
        """Read the ``instance_name`` option from the active RNS config.

        RNS namespaces its shared-instance socket as ``@rns/<instance_name>``.
        Default is ``default`` when the option is omitted. If rnsd runs under
        a non-default instance_name (e.g. ``volcano ai rns``) and a MeshAnchor
        client config omits the name, the client binds its OWN fresh
        shared-instance socket instead of attaching to rnsd — path_table
        comes up empty and callers see "no RNS peers" even though rnsd is
        healthy.

        Every client-config writer must propagate what rnsd is actually using.

        ⚠️ An UNREADABLE config also yields ``'default'``, because 9 callers
        take a plain ``str``. That is a degraded state wearing a
        healthy-looking value (honest_failure_modes #1) — if rnsd serves
        some other name, every consumer then probes ``@rns/default``, finds
        nothing, and reports "not available" as though the SERVICE were
        down rather than the config unreadable. MeshForge hit the same class
        from the other direction 2026-08-05 (its watchdog probed a stale
        name for 8.8 days while both RNS probes read healthy/indeterminate);
        MeshAnchor is NOT affected by that defect — measured, its
        ``get_config_file()`` already prefers /etc/reticulum. So the swallow
        keeps its return contract and gains a WITNESS instead
        (honest_failure_modes #9): unreadable is now visible in the log,
        never silent.
        """
        try:
            text = cls.get_config_file().read_text()
        except (OSError, PermissionError) as exc:
            logger.warning(
                "RNS config %s unreadable (%s) — falling back to instance_name "
                "'default'. If rnsd serves a different name, every @rns/<name> "
                "check will read 'not available' while rnsd is healthy.",
                cls.get_config_file(), exc,
            )
            return 'default'
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith('#'):
                continue
            if '=' not in line:
                continue
            name, _, value = line.partition('=')
            if name.strip() == 'instance_name':
                return value.strip() or 'default'
        return 'default'

    # FIXED dir name under tempdir for the canonical clean-client RNS config —
    # makes the gateway process's RNS.Reticulum resourcepath deterministic
    # (gw-resourcepath-determinism, ported from MeshForge 2026-06-27).
    RNS_CLIENT_DIRNAME = 'meshanchor_rns_client'

    @classmethod
    def lasting_stamp_dir(cls) -> Path:
        """Where clients with a throwaway configdir keep their RNS 1.6 stamps.

        Beside the identities they belong to. Used by ``rns_init``; filled
        ahead of an RNS roll by MeshForge's ``scripts/rns_prestamp.py``.
        """
        return get_real_user_home() / '.config' / 'meshanchor' / 'rns_stamps'

    @classmethod
    def ensure_rns_client_configdir(cls) -> str:
        """Idempotently build + return the canonical clean-client RNS configdir.

        Writes a NO-INTERFACE shared-instance client config to
        ``<tmpdir>/meshanchor_rns_client/config`` (``share_instance = Yes``, the
        box ``instance_name``, the shared ports, and rnsd's ``rpc_key`` when
        resolvable) and returns the directory.

        Every RNS client in the GATEWAY process (the RNS↔mesh bridge AND the
        node tracker) MUST init the process-wide RNS singleton through THIS
        configdir so ``RNS.Reticulum.resourcepath`` is DETERMINISTIC — not
        "whichever client won the singleton-init race" (the bridge resolved to
        /etc/reticulum OR an unwritable ~/.reticulum, node_tracker to /tmp, and
        the resourcepath was whoever ran first). Anchoring on a tmp (PrivateTmp
        under the gateway unit) client config also designs OUT the EROFS-on-
        resourcepath class — PrivateTmp is always writable. The gateway's
        DELIVERY identity + LXMF storage live under ~/.config/meshanchor
        (persistent), independent of this RNS configdir, so the ephemeral RNS
        state never touches delivery.

        ``get_shared_rpc_key()`` does the full rpc_key resolution (explicit
        line → derive from rnsd's transport_identity → None), so the client
        authenticates to rnsd correctly. "No interfaces" keeps the client from
        binding ports rnsd owns; the FIXED location makes the resourcepath
        deterministic. Pinned by ``TestReticulumClientConfigdir`` + the
        determinism regression guard.
        """
        import tempfile

        d = Path(tempfile.gettempdir()) / cls.RNS_CLIENT_DIRNAME
        d.mkdir(exist_ok=True)
        instance_name = cls.get_configured_instance_name()
        lines = [
            "# MeshAnchor gateway RNS client config (auto-generated — NO interfaces).",
            "# FIXED location so the gateway process's RNS.Reticulum resourcepath",
            "# is deterministic (ReticulumPaths.ensure_rns_client_configdir).",
            "[reticulum]",
            "share_instance = Yes",
            "shared_instance_port = 37428",
            "instance_control_port = 37429",
            f"instance_name = {instance_name}",
        ]
        rpc_key = cls.get_shared_rpc_key()
        if rpc_key:
            lines.append(f"rpc_key = {rpc_key}")
        (d / "config").write_text("\n".join(lines) + "\n")
        return str(d)


class MeshAnchorPaths:
    """Paths related to MeshAnchor application"""

    @classmethod
    def get_config_dir(cls) -> Path:
        """Get MeshAnchor config directory"""
        return get_real_user_home() / '.config' / 'meshanchor'

    @classmethod
    def get_data_dir(cls) -> Path:
        """Get MeshAnchor data directory"""
        return get_real_user_home() / '.local' / 'share' / 'meshanchor'

    @classmethod
    def get_cache_dir(cls) -> Path:
        """Get MeshAnchor cache directory"""
        return get_real_user_home() / '.cache' / 'meshanchor'

    @classmethod
    def rns_nodes_cache_path(cls) -> Path:
        """RNS nodes position cache — written by gateway.node_tracker, read by
        the RNS + map-data collectors. SINGLE source of this path (writer and
        readers import it here so they can't drift — honest_failure_modes #5).
        Under ~/.cache/meshanchor (operator-owned) instead of the world-writable
        /tmp so another local user can't pre-create it with hostile node data.
        (QA deferred low/perf, 2026-07-06.)"""
        return cls.get_cache_dir() / 'rns_nodes.json'

    @classmethod
    def get_plugins_dir(cls) -> Path:
        """Get user plugins directory"""
        return cls.get_config_dir() / 'plugins'

    @classmethod
    def ensure_user_dirs(cls) -> None:
        """Create user directories if they don't exist.

        When running under sudo, chown created dirs to the real user
        so they remain accessible without sudo later.
        """
        dirs = [
            cls.get_config_dir(),
            cls.get_data_dir(),
            cls.get_cache_dir(),
            cls.get_plugins_dir(),
        ]
        for d in dirs:
            d.mkdir(parents=True, exist_ok=True)

        # Fix ownership if running under sudo
        sudo_user = os.environ.get('SUDO_USER', '')
        if sudo_user and sudo_user != 'root' and '/' not in sudo_user and '..' not in sudo_user:
            try:
                import pwd
                pw = pwd.getpwnam(sudo_user)
                uid, gid = pw.pw_uid, pw.pw_gid
                for d in dirs:
                    # Only chown if currently root-owned
                    if d.stat().st_uid == 0:
                        os.chown(str(d), uid, gid)
            except (KeyError, OSError):
                pass  # Non-critical: dirs still usable by root


class MeshChatXPaths:
    """Paths related to MeshChatX (third-party LXMF web client).

    MeshChatX is a long-lived HTTP daemon owned by the user, with its
    identity + storage under ``~/.local/share/meshchatx``. The wrapper
    + systemd-user unit live alongside MeshAnchor's other user
    artifacts in ``~/.config/meshanchor``.

    Ported from MeshForge's MeshChatXPaths (Phase 8.2). The split with
    NomadNet is by-design: each LXMF client owns a separate identity
    so peers can reach both side-by-side.
    """

    @classmethod
    def get_storage_dir(cls) -> Path:
        """Identity + persistent state for MeshChatX (HTTP daemon)."""
        return get_real_user_home() / ".local" / "share" / "meshchatx"

    @classmethod
    def get_wrapper_path(cls) -> Path:
        """Canonical wrapper location (mirrors install_meshchatx.sh)."""
        return (
            get_real_user_home() / ".config" / "meshanchor" / "meshchatx_wrapper.sh"
        )

    @classmethod
    def get_unit_path(cls) -> Path:
        """User-mode systemd unit location."""
        return (
            get_real_user_home() / ".config" / "systemd" / "user" / "meshchatx.service"
        )

    @classmethod
    def get_binary_path(cls) -> Path:
        """Default pipx-installed binary location."""
        return get_real_user_home() / ".local" / "bin" / "meshchatx"


class SystemPaths:
    """System-level paths"""

    # Boot configuration
    BOOT_CONFIG = Path('/boot/firmware/config.txt')
    BOOT_CONFIG_LEGACY = Path('/boot/config.txt')

    # Device paths
    SERIAL_DEVICES = Path('/dev')
    THERMAL_ZONE = Path('/sys/class/thermal/thermal_zone0/temp')

    # System files
    PROC_STAT = Path('/proc/stat')
    PROC_UPTIME = Path('/proc/uptime')
    PROC_MEMINFO = Path('/proc/meminfo')

    @classmethod
    def get_boot_config(cls) -> Path:
        """Get the appropriate boot config path"""
        if cls.BOOT_CONFIG.exists():
            return cls.BOOT_CONFIG
        return cls.BOOT_CONFIG_LEGACY

    @classmethod
    def get_serial_ports(cls) -> list:
        """Get list of serial port paths"""
        ports = []
        for pattern in ['ttyUSB*', 'ttyACM*', 'ttyAMA*']:
            ports.extend(cls.SERIAL_DEVICES.glob(pattern))
        return sorted(ports)


# ============================================================================
# Atomic file operations
# ============================================================================

def atomic_write_text(path: Path, content: str) -> None:
    """Write text to a file atomically using temp-file-then-rename.

    On POSIX systems, os.replace() is atomic, so either the old file
    remains intact or the new content is fully written. No partial writes.

    Uses a unique temp file (via tempfile) to avoid collisions between
    concurrent writers targeting the same path.

    Args:
        path: Target file path.
        content: Text content to write.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = None
    tmp_path = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent),
            prefix=f'.{path.name}.',
            suffix='.tmp'
        )
        tmp_path = Path(tmp_name)
        os.write(fd, content.encode('utf-8'))
        os.fsync(fd)
        os.close(fd)
        fd = None
        tmp_path.replace(path)  # Atomic on POSIX
    except Exception:
        if fd is not None:
            os.close(fd)
        if tmp_path and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_text_preserving(path: Path, content: str) -> None:
    """``atomic_write_text`` that KEEPS the existing file's owner and mode.

    ``atomic_write_text``'s temp file is 0600 and owned by the WRITER; as
    root (the TUI runs under sudo) the renamed file would lock out a service
    that reads it as the operator. A NEW file is handed to the operator.
    """
    if path.is_symlink():
        # os.replace() would swap the LINK itself for a regular file and
        # orphan its target (MF review S6, 2026-09-28) while stat() below
        # follows the link. Write through to what the link points at.
        path = path.resolve()
    st = path.stat() if path.exists() else None
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f'.{path.name}.',
                               suffix='.tmp')
    try:
        os.write(fd, content.encode('utf-8'))
        os.fsync(fd)
        if st is not None:
            # Skip a call whose target the temp file ALREADY has: on vfat
            # (/boot/firmware) owner and mode come from mount options, a new
            # file already matches, and fchmod/fchown there can raise.
            cur = os.fstat(fd)
            if (cur.st_mode & 0o7777) != (st.st_mode & 0o7777):
                os.fchmod(fd, st.st_mode & 0o7777)
            if os.geteuid() == 0 and (cur.st_uid, cur.st_gid) != (st.st_uid, st.st_gid):
                os.fchown(fd, st.st_uid, st.st_gid)
        os.close(fd)
        fd = None
        os.replace(tmp, path)
    except Exception:
        if fd is not None:
            os.close(fd)
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    if st is None:
        chown_to_operator(path)
