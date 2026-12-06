"""
    UEFI ESP-management feature.

    Implements the cross-OS esp-management contract for the EFI System
    Partition on whichever host the manager runs on.  Dispatches to
    host-specific user-space tooling:

        * Linux   -> ``findmnt``, ``lsblk``, ``mount`` / ``umount``
                     (default mountpoint ``/boot/efi``)
        * Darwin  -> ``diskutil`` (mount / unmount / list / info; default
                     ESP device ``disk0s1``)
        * Windows -> PowerShell ``Get-Partition`` / ``Get-Volume`` for
                     discovery; ``mountvol`` for mount / unmount via a
                     drive-letter handle (default ``S:``)

    Per-host-OS dispatch:
        :class:`UefiEspManager` records the running host OS once at
        construction time (via :func:`detect_host_os`) and routes every
        verb through ``_dispatch_<linux|darwin|windows>_<verb>`` private
        methods.

    File I/O:
        Discovery, mount management, ``list_esp_contents`` and
        ``delete_esp_file`` always go through the injected
        :class:`ICommandRunner` (``ls -la`` / ``rm`` on Linux / macOS,
        PowerShell ``Get-ChildItem`` / ``Remove-Item`` on Windows).  The
        content of ``read_esp_file`` and ``write_esp_file`` (and the write
        idempotency probe) travels over the first of three channels that
        is available, chosen on every call:

        1. **Binary file operator.**  When the manager was given a
           ``file_operator`` that implements
           :class:`ccai.interfaces.ibinaryfileoperator.IBinaryFileOperator`,
           the bytes go through its ``read_bytes`` / ``write_bytes``
           (writes pass ``elevated=config.elevated``, reads never elevate).
           A file operator that only implements the text
           ``IFileOperator`` is not used.
        2. **Binary runner.**  Otherwise, when the runner declares
           ``binary_stdin`` (see
           :func:`ccai.interfaces.icommandrunner.runner_capabilities`),
           writes send the raw bytes on stdin (``sh -c '"$1" > "$2"' sh cat
           <file>`` on Linux / macOS, ``[Console]::OpenStandardInput()``
           copied into ``[IO.File]::Create(...)`` on Windows) and reads use
           ``capture_bytes=True`` (``cat <file>``; ``ReadAllBytes`` written
           to ``[Console]::OpenStandardOutput()`` on Windows) and take
           :attr:`RunResult.stdout_bytes`.
        3. **base64 (fallback, MYT-194).**  Otherwise the runner's stdin /
           stdout are text, so the file is read as base64 (``base64 <
           <file>`` through ``sh`` on Linux / macOS,
           ``[Convert]::ToBase64String([IO.File]::ReadAllBytes(...))`` on
           Windows) and decoded here, and writes send base64 on stdin that
           the host decodes into the file (``base64 --decode`` through
           ``sh``, ``WriteAllBytes`` on Windows).

        Every channel returns text and binary files (EFI images, capsules,
        fonts) byte for byte, skips a write whose content is byte-identical
        to the existing file, and runs nothing in dry-run mode.  On the two
        runner channels the content goes on stdin, never on argv; a runner
        that does not declare ``private_stdin`` may deliver stdin by other
        means (for example on a remote command line), so for files that
        hold secrets give the manager a binary file operator or a runner
        that declares ``private_stdin``.

    Path normalization:
        Linux / macOS use forward-slash POSIX paths.  Windows accepts
        both forward-slash and backslash and normalises to backslash
        internally (PowerShell is comfortable with either).  The
        recorded ``command`` field in the result shows the path as-given
        by the caller after host-OS normalization.  A path with a ``..``
        segment is rejected by every file verb (reads raise
        :class:`UefiEspQueryError`, writes return ``FAILED``) so a file
        verb cannot reach outside the ESP.

    Mount idempotency:
        ``mount_esp`` short-circuits to ``SKIPPED`` when
        :meth:`is_esp_mounted` already reports the ESP as mounted at the
        requested mountpoint.  ``unmount_esp`` short-circuits when the
        ESP is not mounted at the named target.

    Linux mountpoint tracking:
        On Linux the probes look at ``config.default_mountpoint_linux``
        until ``mount_esp`` mounts (or finds) the ESP somewhere else;
        from then on this manager's probes and file verbs use that
        mountpoint, until ``unmount_esp`` releases it.  ``mount_esp`` and
        ``unmount_esp`` always test the mountpoint they were given.

    Elevation policy:
        Writes pass ``elevated=True`` when ``config.elevated`` is True;
        reads never elevate.
"""

import base64
import binascii
import json
import os

from dataclasses import dataclass
from typing import Optional, Union

from ccai.interfaces.ibinaryfileoperator import IBinaryFileOperator
from ccai.interfaces.icommandrunner import ICommandRunner, runner_capabilities
from ccai.interfaces.ifileoperator import IFileOperator

from ccai.sysman.common.featurebase import (
    ActionStatus,
    BaseFeatureManager,
    FeatureActionResult,
    FeatureConfig,
    HOST_OS_DARWIN,
    HOST_OS_LINUX,
    HOST_OS_WINDOWS,
)


_DEFAULT_FINDMNT = "findmnt"
_DEFAULT_LSBLK = "lsblk"
_DEFAULT_MOUNT = "mount"
_DEFAULT_UMOUNT = "umount"
_DEFAULT_LS = "ls"
_DEFAULT_CAT = "cat"
_DEFAULT_TEE = "tee"
_DEFAULT_RM = "rm"
_DEFAULT_SH = "sh"
_DEFAULT_BASE64 = "base64"
_DEFAULT_DISKUTIL = "diskutil"
_DEFAULT_MOUNTVOL = "mountvol"
_DEFAULT_POWERSHELL = "powershell"
_DEFAULT_LINUX_MOUNTPOINT = "/boot/efi"
_DEFAULT_DARWIN_MOUNTPOINT = "/Volumes/EFI"
_DEFAULT_WINDOWS_DRIVE_LETTER = "S"
_DEFAULT_DARWIN_ESP_DEVICE = "disk0s1"

# Stable token recorded when an ESP-relative path would leave the ESP.
_ESP_PATH_ESCAPE_TOKEN = "esp_path_escapes_mountpoint"

# POSIX shell fragments for the binary-safe file channel.  The tool and the
# file are passed as positional parameters ("$1", "$2"), never pasted into
# the script text, so no path can be read as shell syntax.
_SH_BASE64_DECODE_TO_FILE = '"$1" --decode > "$2"'
_SH_BASE64_ENCODE_FILE = '"$1" < "$2"'
# Binary-runner write (W11): "$1" is ``cat``, which copies the raw stdin
# bytes into "$2".
_SH_COPY_STDIN_TO_FILE = '"$1" > "$2"'

# The channel that carries ESP file content (see the module docstring).
_FILE_CHANNEL_OPERATOR = "binary-file-operator"
_FILE_CHANNEL_BINARY_STDIN = "binary-runner"
_FILE_CHANNEL_BASE64 = "base64"

# Every character the PowerShell tokenizer accepts as a single quote
# (ASCII apostrophe plus the four typographic forms).  Each one ends a
# single-quoted literal unless it is doubled.
_POWERSHELL_SINGLE_QUOTE_CHARS = "'\u2018\u2019\u201a\u201b"


def _ps_escape_single_quoted(*, value: str) -> str:
    """
        Escape a string for inclusion inside a PowerShell single-quoted
        literal, so it cannot end the literal and run as script (MYT-672).

        :param value: Raw text.

        :returns: The text with every PowerShell single-quote character
                  doubled.
    """
    chunks: list[str] = []
    for ch in value:
        chunks.append(ch)
        if ch in _POWERSHELL_SINGLE_QUOTE_CHARS:
            chunks.append(ch)
    rtnval = "".join(chunks)
    return rtnval


UefiEspActionStatus = ActionStatus


# ----------------------------------------------------------------------
# Data models
# ----------------------------------------------------------------------


@dataclass
class UefiEspManagerConfig(FeatureConfig):
    """
        Configuration for :class:`UefiEspManager`.  Inherits ``dry_run``
        and ``elevated`` from :class:`FeatureConfig`.

        :param override_host_os: Test-time override.
        :param findmnt_path: Path / argv-name of ``findmnt``.
        :param lsblk_path: Path / argv-name of ``lsblk``.
        :param mount_path: Path / argv-name of ``mount``.
        :param umount_path: Path / argv-name of ``umount``.
        :param ls_path: Path / argv-name of ``ls``.
        :param cat_path: Path / argv-name of ``cat`` (Linux / macOS), used
                         only when the runner declares ``binary_stdin``
                         (raw-bytes reads and writes); the base64 channel
                         does not use it.
        :param tee_path: No longer used (writes go through ``base64``,
                         MYT-194); kept so existing configurations load.
        :param rm_path: Path / argv-name of ``rm``.
        :param sh_path: Path / argv-name of the POSIX shell used for the
                        binary-safe file channel (Linux / macOS).
        :param base64_path: Path / argv-name of ``base64`` (Linux /
                            macOS), used to carry content that is not
                            valid UTF-8 over the runner's text channel.
        :param diskutil_path: Path / argv-name of ``diskutil``.
        :param mountvol_path: Path / argv-name of ``mountvol``.
        :param powershell_path: Path / argv-name of ``powershell``.
        :param default_mountpoint_linux: Default mountpoint for the ESP
                                         on Linux.
        :param default_mountpoint_macos: Default mountpoint for the ESP
                                         on macOS.
        :param default_drive_letter_windows: Default drive-letter
                                             prefix for the ESP on
                                             Windows (without trailing
                                             colon).
        :param darwin_esp_device: Default ESP device handle on macOS.
    """
    override_host_os: Optional[str] = None
    findmnt_path: str = _DEFAULT_FINDMNT
    lsblk_path: str = _DEFAULT_LSBLK
    mount_path: str = _DEFAULT_MOUNT
    umount_path: str = _DEFAULT_UMOUNT
    ls_path: str = _DEFAULT_LS
    cat_path: str = _DEFAULT_CAT
    tee_path: str = _DEFAULT_TEE
    rm_path: str = _DEFAULT_RM
    diskutil_path: str = _DEFAULT_DISKUTIL
    mountvol_path: str = _DEFAULT_MOUNTVOL
    powershell_path: str = _DEFAULT_POWERSHELL
    default_mountpoint_linux: str = _DEFAULT_LINUX_MOUNTPOINT
    default_mountpoint_macos: str = _DEFAULT_DARWIN_MOUNTPOINT
    default_drive_letter_windows: str = _DEFAULT_WINDOWS_DRIVE_LETTER
    darwin_esp_device: str = _DEFAULT_DARWIN_ESP_DEVICE
    sh_path: str = _DEFAULT_SH
    base64_path: str = _DEFAULT_BASE64


@dataclass
class UefiEspInfo:
    """
        Snapshot of the ESP discovery state.

        :param device: Device identifier (e.g., ``/dev/sda1``,
                       ``disk0s1``, partition GUID).  ``None`` when not
                       detected.
        :param mountpoint: Current mountpoint when mounted; ``None``
                           when not mounted.
        :param mounted: Whether the ESP is currently mounted.
        :param filesystem: Filesystem type (``"vfat"``, ``"msdos"``,
                           ``"FAT32"``, ...).  ``None`` when not
                           detected.
        :param size_bytes: Partition size in bytes when known; ``None``
                           otherwise.
        :param host_os: The host OS the snapshot was taken from.
    """
    device: Optional[str]
    mountpoint: Optional[str]
    mounted: bool
    filesystem: Optional[str]
    size_bytes: Optional[int]
    host_os: str


@dataclass
class UefiEspFileInfo:
    """
        One ESP-resident file or directory entry.

        :param name: Final path component.
        :param path: Full path on the mounted ESP.
        :param size_bytes: File size in bytes; ``None`` for directories
                           or unknown.
        :param is_directory: Whether the entry is a directory.
        :param modified: Last-modified timestamp; ``None`` when not
                         surfaced by the host tool.
    """
    name: str
    path: str
    size_bytes: Optional[int] = None
    is_directory: bool = False
    modified: Optional[str] = None


@dataclass
class UefiEspFileContent:
    """
        Outcome of a successful :meth:`UefiEspManager.read_esp_file`.

        :param path: ESP-relative or full path that was read.
        :param content: Raw file bytes.
        :param is_text: Whether the bytes appear to be a text file
                        (heuristic: no NUL byte in the first 4 KiB).
        :param encoding: Text encoding when ``is_text=True``; ``None``
                         when binary.
    """
    path: str
    content: bytes
    is_text: bool
    encoding: Optional[str] = None


@dataclass
class UefiEspActionResult(FeatureActionResult):
    """
        Outcome of an ESP-management write.

        :param path: The ESP-relative path the action targeted, when
                     applicable.
        :param mountpoint: The mountpoint the action targeted, when
                           applicable.
        :param host_os: The host OS the action dispatched to.
    """
    path: Optional[str] = None
    mountpoint: Optional[str] = None
    host_os: Optional[str] = None


class UefiEspQueryError(Exception):
    """
        Raised when an ESP discovery or read verb fails.
    """

    def __init__(
        self,
        *,
        command: Optional[list[str]] = None,
        exit_code: Optional[int] = None,
        stderr: Optional[str] = None,
        message: Optional[str] = None,
    ) -> None:
        if command is None:
            self.command: list[str] = []
        else:
            self.command = list(command)
        self.exit_code = exit_code
        self.stderr = stderr

        err_msg_lines = ["UEFI ESP-management query failed."]
        if message is not None and len(message) > 0:
            err_msg_lines.append("    MESSAGE: {}".format(message))
        if len(self.command) > 0:
            err_msg_lines.append("    COMMAND: {}".format(" ".join(self.command)))
        if exit_code is not None:
            err_msg_lines.append("    EXIT_CODE: {}".format(exit_code))
        if stderr is not None:
            err_msg_lines.append("    STDERR: {}".format(stderr))
        err_msg = os.linesep.join(err_msg_lines)
        super().__init__(err_msg)
        return


# ----------------------------------------------------------------------
# Manager
# ----------------------------------------------------------------------


class UefiEspManager(BaseFeatureManager):
    """
        Per-host-OS UEFI ESP manager.  Each verb routes through a
        ``_dispatch_<host>_<verb>`` private helper selected by
        ``self._host_os``.  All commands flow through the injected
        :class:`ICommandRunner`; ESP file content goes through an
        optional binary file operator when one is given (see the module
        docstring).
    """

    result_class = UefiEspActionResult
    status_class = UefiEspActionStatus
    feature_name = "esp-management"

    def __init__(
        self,
        runner: ICommandRunner,
        config: Optional[UefiEspManagerConfig] = None,
        *,
        file_operator: Optional[Union[IBinaryFileOperator, IFileOperator]] = None,
    ) -> None:
        """
            :param runner: The command runner.
            :param config: Manager configuration.  Defaults to
                           :class:`UefiEspManagerConfig` with no
                           overrides.
            :param file_operator: Optional file operator for the content
                                  of ``read_esp_file`` / ``write_esp_file``.
                                  It is used only when it implements
                                  :class:`IBinaryFileOperator`
                                  (``read_bytes`` / ``write_bytes``);
                                  otherwise the runner carries the content.
        """
        if config is None:
            config = UefiEspManagerConfig()
        super().__init__(runner=runner, config=config)
        self._typed_config: UefiEspManagerConfig = config
        self._file_operator: Optional[Union[IBinaryFileOperator, IFileOperator]] = file_operator
        # MYT-487: the Linux mountpoint this manager last mounted the ESP
        # at (or found it at), so the probes look where the ESP really is
        # instead of only at ``default_mountpoint_linux``.
        self._linux_active_mountpoint: Optional[str] = None
        return

    @property
    def typed_config(self) -> UefiEspManagerConfig:
        """
            The active :class:`UefiEspManagerConfig`.
        """
        return self._typed_config

    @property
    def file_operator(self) -> Optional[Union[IBinaryFileOperator, IFileOperator]]:
        """
            The file operator given at construction, or ``None``.
        """
        return self._file_operator

    # ------------------------------------------------------------------
    # Read verbs
    # ------------------------------------------------------------------

    def get_esp_info(self) -> UefiEspInfo:
        """
            Discover the host's EFI System Partition.

            :returns: A :class:`UefiEspInfo`.  When no ESP is detected,
                      returns a record with ``device=None``,
                      ``mounted=False``.
            :raises UefiEspQueryError: When the discovery tool fails for
                                       reasons other than "no ESP".
        """
        if self._host_os == HOST_OS_LINUX:
            rtnval = self._dispatch_linux_get_esp_info()
        elif self._host_os == HOST_OS_DARWIN:
            rtnval = self._dispatch_darwin_get_esp_info()
        elif self._host_os == HOST_OS_WINDOWS:
            rtnval = self._dispatch_windows_get_esp_info()
        else:
            err_msg = "Unsupported host OS for get_esp_info: {}".format(
                self._host_os,
            )
            raise UefiEspQueryError(message=err_msg)
        return rtnval

    def is_esp_mounted(self) -> bool:
        """
            Read the host's ESP mount state.

            :returns: ``True`` when mounted, ``False`` otherwise.
            :raises UefiEspQueryError: When the underlying tool fails.
        """
        if self._host_os == HOST_OS_LINUX:
            rtnval = self._dispatch_linux_is_esp_mounted()
        elif self._host_os == HOST_OS_DARWIN:
            rtnval = self._dispatch_darwin_is_esp_mounted()
        elif self._host_os == HOST_OS_WINDOWS:
            rtnval = self._dispatch_windows_is_esp_mounted()
        else:
            err_msg = "Unsupported host OS for is_esp_mounted: {}".format(
                self._host_os,
            )
            raise UefiEspQueryError(message=err_msg)
        return rtnval

    def list_esp_contents(self, path: str) -> list[UefiEspFileInfo]:
        """
            Enumerate files at ``<mountpoint>/<path>`` on the mounted
            ESP.

            :param path: ESP-relative path; ``"/"`` lists the mount
                         root.

            :returns: A list of :class:`UefiEspFileInfo`.
            :raises UefiEspQueryError: When the ESP is not mounted, the
                                       host OS is unsupported, the path
                                       has a ``..`` segment, or the
                                       underlying tool fails.
        """
        self._require_path_inside_esp(verb="list_esp_contents", relative=path)
        mountpoint = self._require_mounted_path(verb="list_esp_contents")

        if self._host_os == HOST_OS_LINUX:
            rtnval = self._dispatch_linux_list_esp_contents(
                mountpoint=mountpoint,
                path=path,
            )
        elif self._host_os == HOST_OS_DARWIN:
            rtnval = self._dispatch_darwin_list_esp_contents(
                mountpoint=mountpoint,
                path=path,
            )
        elif self._host_os == HOST_OS_WINDOWS:
            rtnval = self._dispatch_windows_list_esp_contents(
                mountpoint=mountpoint,
                path=path,
            )
        else:
            err_msg = "Unsupported host OS for list_esp_contents: {}".format(
                self._host_os,
            )
            raise UefiEspQueryError(message=err_msg)
        return rtnval

    def read_esp_file(self, path: str) -> UefiEspFileContent:
        """
            Read a file at ``<mountpoint>/<path>`` on the mounted ESP.

            :param path: ESP-relative path.

            :returns: A :class:`UefiEspFileContent`.
            :raises UefiEspQueryError: When the ESP is not mounted, the
                                       host OS is unsupported, the path
                                       has a ``..`` segment, or the
                                       underlying tool fails.
        """
        self._require_path_inside_esp(verb="read_esp_file", relative=path)
        mountpoint = self._require_mounted_path(verb="read_esp_file")

        if self._host_os == HOST_OS_LINUX:
            rtnval = self._dispatch_linux_read_esp_file(
                mountpoint=mountpoint,
                path=path,
            )
        elif self._host_os == HOST_OS_DARWIN:
            rtnval = self._dispatch_darwin_read_esp_file(
                mountpoint=mountpoint,
                path=path,
            )
        elif self._host_os == HOST_OS_WINDOWS:
            rtnval = self._dispatch_windows_read_esp_file(
                mountpoint=mountpoint,
                path=path,
            )
        else:
            err_msg = "Unsupported host OS for read_esp_file: {}".format(
                self._host_os,
            )
            raise UefiEspQueryError(message=err_msg)
        return rtnval

    # ------------------------------------------------------------------
    # Write verbs
    # ------------------------------------------------------------------

    def mount_esp(
        self,
        mountpoint: Optional[str] = None,
    ) -> UefiEspActionResult:
        """
            Mount the ESP at ``mountpoint``.

            Idempotency: when :meth:`is_esp_mounted` already reports
            ``True`` and the discovered mountpoint matches the requested
            one, returns ``SKIPPED`` without invoking the runner.

            :param mountpoint: Target mountpoint.  When ``None``, falls
                               back to the host-OS default
                               (``config.default_mountpoint_linux`` /
                               ``config.default_mountpoint_macos``,
                               or a drive-letter form on Windows).

            :returns: The :class:`UefiEspActionResult`.
        """
        target = self._resolve_mountpoint(mountpoint=mountpoint)

        if self._config.dry_run:
            command = self._build_dry_run_mount_command(target=target)
            rtnval = self._dry_run_result(
                command=command,
                detail=target,
                path=None,
                mountpoint=target,
            )
            return rtnval

        # Idempotency: short-circuit if already mounted at the target.
        already_mounted = self._safe_check_mount_match(target=target)
        if already_mounted is True:
            if self._host_os == HOST_OS_LINUX:
                self._linux_active_mountpoint = target
            skipped = self._wrap_result(
                status=self.status_class.SKIPPED,
                detail="ESP already mounted at requested mountpoint",
                command=None,
                path=None,
                mountpoint=target,
                host_os=self._host_os,
            )
            return skipped

        if self._host_os == HOST_OS_LINUX:
            rtnval = self._dispatch_linux_mount_esp(target=target)
            if rtnval.status == self.status_class.SUCCESS:
                # MYT-487: later probes and file verbs look here.
                self._linux_active_mountpoint = target
        elif self._host_os == HOST_OS_DARWIN:
            rtnval = self._dispatch_darwin_mount_esp(target=target)
        elif self._host_os == HOST_OS_WINDOWS:
            rtnval = self._dispatch_windows_mount_esp(target=target)
        else:
            rtnval = self._build_failed_unsupported(
                verb="mount_esp",
                host_os=self._host_os,
                path=None,
                mountpoint=target,
                host_os_field=self._host_os,
            )
        return rtnval

    def unmount_esp(
        self,
        mountpoint: Optional[str] = None,
    ) -> UefiEspActionResult:
        """
            Unmount the ESP at ``mountpoint``.

            Idempotency: when :meth:`is_esp_mounted` already reports
            ``False``, returns ``SKIPPED`` without invoking the runner.

            :param mountpoint: Target mountpoint.  When ``None``, falls
                               back to the host-OS default.

            :returns: The :class:`UefiEspActionResult`.
        """
        target = self._resolve_mountpoint(mountpoint=mountpoint)

        if self._config.dry_run:
            command = self._build_dry_run_unmount_command(target=target)
            rtnval = self._dry_run_result(
                command=command,
                detail=target,
                path=None,
                mountpoint=target,
            )
            return rtnval

        if self._host_os == HOST_OS_LINUX:
            # MYT-487: test the mountpoint that is about to be unmounted,
            # not the configured default.
            currently_mounted: Optional[bool] = (
                self._dispatch_linux_is_esp_mounted(mountpoint=target)
            )
        else:
            currently_mounted = self._safe_is_esp_mounted()
        if currently_mounted is False:
            if self._host_os == HOST_OS_LINUX:
                self._forget_linux_mountpoint(target=target)
            skipped = self._wrap_result(
                status=self.status_class.SKIPPED,
                detail="ESP is not mounted",
                command=None,
                path=None,
                mountpoint=target,
                host_os=self._host_os,
            )
            return skipped

        if self._host_os == HOST_OS_LINUX:
            rtnval = self._dispatch_linux_unmount_esp(target=target)
            if rtnval.status == self.status_class.SUCCESS:
                self._forget_linux_mountpoint(target=target)
        elif self._host_os == HOST_OS_DARWIN:
            rtnval = self._dispatch_darwin_unmount_esp(target=target)
        elif self._host_os == HOST_OS_WINDOWS:
            rtnval = self._dispatch_windows_unmount_esp(target=target)
        else:
            rtnval = self._build_failed_unsupported(
                verb="unmount_esp",
                host_os=self._host_os,
                path=None,
                mountpoint=target,
                host_os_field=self._host_os,
            )
        return rtnval

    def write_esp_file(
        self,
        path: str,
        content: bytes,
    ) -> UefiEspActionResult:
        """
            Write ``content`` to ``<mountpoint>/<path>``.

            Mount precondition: when the ESP is not mounted, returns
            ``FAILED`` with a stable detail and invokes no command.

            :param path: ESP-relative target path.  A path with a ``..``
                         segment returns ``FAILED`` and invokes no
                         command.
            :param content: Raw bytes to write.

            :returns: The :class:`UefiEspActionResult`.
        """
        path_violation = self._find_path_violation(relative=path)
        if path_violation is not None:
            rejected = self._wrap_result(
                status=self.status_class.FAILED,
                detail=path_violation,
                command=None,
                stderr=_ESP_PATH_ESCAPE_TOKEN,
                path=path,
                mountpoint=None,
                host_os=self._host_os,
            )
            return rejected

        if self._config.dry_run:
            assumed_mountpoint = self._resolve_mountpoint(mountpoint=None)
            joined = self._join_esp_path(
                mountpoint=assumed_mountpoint,
                relative=path,
            )
            command = self._build_dry_run_write_command(
                full_path=joined,
                content=content,
            )
            rtnval = self._dry_run_result(
                command=command,
                detail=path,
                path=path,
                mountpoint=assumed_mountpoint,
            )
            return rtnval

        mountpoint = self._safe_resolve_active_mountpoint()

        if mountpoint is None:
            failed = self._wrap_result(
                status=self.status_class.FAILED,
                detail="ESP is not mounted",
                command=None,
                stderr="ESP is not mounted",
                path=path,
                mountpoint=None,
                host_os=self._host_os,
            )
            return failed

        full_path = self._join_esp_path(
            mountpoint=mountpoint,
            relative=path,
        )

        # Byte-match idempotency: a successful read whose bytes equal
        # the desired content is a SKIPPED.
        existing = self._safe_read_existing_bytes(full_path=full_path)
        if existing is not None and existing == content:
            skipped = self._wrap_result(
                status=self.status_class.SKIPPED,
                detail="existing file is byte-identical",
                command=None,
                path=path,
                mountpoint=mountpoint,
                host_os=self._host_os,
            )
            return skipped

        if self._host_os == HOST_OS_LINUX:
            rtnval = self._dispatch_linux_write_esp_file(
                full_path=full_path,
                content=content,
                relative_path=path,
                mountpoint=mountpoint,
            )
        elif self._host_os == HOST_OS_DARWIN:
            rtnval = self._dispatch_darwin_write_esp_file(
                full_path=full_path,
                content=content,
                relative_path=path,
                mountpoint=mountpoint,
            )
        elif self._host_os == HOST_OS_WINDOWS:
            rtnval = self._dispatch_windows_write_esp_file(
                full_path=full_path,
                content=content,
                relative_path=path,
                mountpoint=mountpoint,
            )
        else:
            rtnval = self._build_failed_unsupported(
                verb="write_esp_file",
                host_os=self._host_os,
                path=path,
                mountpoint=mountpoint,
                host_os_field=self._host_os,
            )
        return rtnval

    def delete_esp_file(self, path: str) -> UefiEspActionResult:
        """
            Delete ``<mountpoint>/<path>`` on the mounted ESP.

            Mount precondition: when the ESP is not mounted, returns
            ``FAILED`` with a stable detail and invokes no command.

            :param path: ESP-relative path.  A path with a ``..``
                         segment returns ``FAILED`` and invokes no
                         command.

            :returns: The :class:`UefiEspActionResult`.
        """
        path_violation = self._find_path_violation(relative=path)
        if path_violation is not None:
            rejected = self._wrap_result(
                status=self.status_class.FAILED,
                detail=path_violation,
                command=None,
                stderr=_ESP_PATH_ESCAPE_TOKEN,
                path=path,
                mountpoint=None,
                host_os=self._host_os,
            )
            return rejected

        if self._config.dry_run:
            assumed_mountpoint = self._resolve_mountpoint(mountpoint=None)
            joined = self._join_esp_path(
                mountpoint=assumed_mountpoint,
                relative=path,
            )
            command = self._build_dry_run_delete_command(full_path=joined)
            rtnval = self._dry_run_result(
                command=command,
                detail=path,
                path=path,
                mountpoint=assumed_mountpoint,
            )
            return rtnval

        mountpoint = self._safe_resolve_active_mountpoint()

        if mountpoint is None:
            failed = self._wrap_result(
                status=self.status_class.FAILED,
                detail="ESP is not mounted",
                command=None,
                stderr="ESP is not mounted",
                path=path,
                mountpoint=None,
                host_os=self._host_os,
            )
            return failed

        full_path = self._join_esp_path(
            mountpoint=mountpoint,
            relative=path,
        )

        if self._host_os == HOST_OS_LINUX:
            rtnval = self._dispatch_linux_delete_esp_file(
                full_path=full_path,
                relative_path=path,
                mountpoint=mountpoint,
            )
        elif self._host_os == HOST_OS_DARWIN:
            rtnval = self._dispatch_darwin_delete_esp_file(
                full_path=full_path,
                relative_path=path,
                mountpoint=mountpoint,
            )
        elif self._host_os == HOST_OS_WINDOWS:
            rtnval = self._dispatch_windows_delete_esp_file(
                full_path=full_path,
                relative_path=path,
                mountpoint=mountpoint,
            )
        else:
            rtnval = self._build_failed_unsupported(
                verb="delete_esp_file",
                host_os=self._host_os,
                path=path,
                mountpoint=mountpoint,
                host_os_field=self._host_os,
            )
        return rtnval

    # ------------------------------------------------------------------
    # Linux dispatch helpers
    # ------------------------------------------------------------------

    def _dispatch_linux_get_esp_info(
        self,
        *,
        mountpoint: Optional[str] = None,
    ) -> UefiEspInfo:
        """
            :param mountpoint: The mountpoint to probe.  When ``None``,
                               the mountpoint this manager last mounted
                               the ESP at, else the configured default.
        """
        if mountpoint is not None:
            target = mountpoint
        else:
            target = self._resolve_linux_probe_mountpoint()

        findmnt_command = [
            self._typed_config.findmnt_path,
            target,
            "--json",
        ]
        findmnt_result = self._runner.run(
            list(findmnt_command), elevated=False,
        )
        device: Optional[str] = None
        found_mountpoint: Optional[str] = None
        filesystem: Optional[str] = None

        if findmnt_result.exit_code == 0:
            parsed = self._parse_findmnt_json(text=findmnt_result.stdout or "")
            if parsed is not None:
                device = parsed.get("source")
                found_mountpoint = parsed.get("target")
                filesystem = parsed.get("fstype")

        # Best-effort lsblk for size info.
        size_bytes: Optional[int] = None
        if device is not None:
            lsblk_command = [
                self._typed_config.lsblk_path,
                "-f",
                "--json",
            ]
            lsblk_result = self._runner.run(
                list(lsblk_command), elevated=False,
            )
            if lsblk_result.exit_code == 0:
                size_bytes = self._parse_lsblk_size(
                    text=lsblk_result.stdout or "",
                    device_path=device,
                )

        rtnval = UefiEspInfo(
            device=device,
            mountpoint=found_mountpoint,
            mounted=found_mountpoint is not None,
            filesystem=filesystem,
            size_bytes=size_bytes,
            host_os=self._host_os,
        )
        return rtnval

    def _dispatch_linux_is_esp_mounted(
        self,
        *,
        mountpoint: Optional[str] = None,
    ) -> bool:
        """
            :param mountpoint: The mountpoint to probe.  When ``None``,
                               the mountpoint this manager last mounted
                               the ESP at, else the configured default.
        """
        if mountpoint is not None:
            target = mountpoint
        else:
            target = self._resolve_linux_probe_mountpoint()
        command = [self._typed_config.findmnt_path, target]
        run_result = self._runner.run(list(command), elevated=False)
        rtnval = run_result.exit_code == 0
        return rtnval

    def _dispatch_linux_list_esp_contents(
        self,
        *,
        mountpoint: str,
        path: str,
    ) -> list[UefiEspFileInfo]:
        full_path = self._join_esp_path(mountpoint=mountpoint, relative=path)
        command = [self._typed_config.ls_path, "-la", full_path]
        run_result = self._runner.run(list(command), elevated=False)
        if run_result.exit_code != 0:
            raise UefiEspQueryError(
                command=command,
                exit_code=run_result.exit_code,
                stderr=run_result.stderr,
            )
        rtnval = self._parse_ls_la(
            text=run_result.stdout or "",
            base_path=full_path,
        )
        return rtnval

    def _dispatch_linux_read_esp_file(
        self,
        *,
        mountpoint: str,
        path: str,
    ) -> UefiEspFileContent:
        full_path = self._join_esp_path(mountpoint=mountpoint, relative=path)
        rtnval = self._read_file_content(full_path=full_path)
        return rtnval

    def _dispatch_linux_mount_esp(
        self,
        *,
        target: str,
    ) -> UefiEspActionResult:
        info = self._safe_get_esp_info()
        if info is not None and info.device is not None:
            command = [
                self._typed_config.mount_path,
                "-t", "vfat",
                info.device,
                target,
            ]
        else:
            # Fallback: rely on /etc/fstab.
            command = [self._typed_config.mount_path, target]

        rtnval = self._dispatch(
            command=command,
            detail=target,
            operation="mount_esp",
            path=None,
            mountpoint=target,
            host_os=self._host_os,
        )
        return rtnval

    def _dispatch_linux_unmount_esp(
        self,
        *,
        target: str,
    ) -> UefiEspActionResult:
        command = [self._typed_config.umount_path, target]
        rtnval = self._dispatch(
            command=command,
            detail=target,
            operation="unmount_esp",
            path=None,
            mountpoint=target,
            host_os=self._host_os,
        )
        return rtnval

    def _dispatch_linux_write_esp_file(
        self,
        *,
        full_path: str,
        content: bytes,
        relative_path: str,
        mountpoint: str,
    ) -> UefiEspActionResult:
        channel = self._select_file_channel()
        if channel != _FILE_CHANNEL_BASE64:
            rtnval = self._write_file_through_binary_channel(
                channel=channel,
                full_path=full_path,
                content=content,
                relative_path=relative_path,
                mountpoint=mountpoint,
            )
            return rtnval

        # MYT-194: the runner's stdin is text; every write travels as
        # base64 and is decoded on the host, text or binary alike.
        command = self._build_posix_binary_write_command(
            full_path=full_path,
        )
        payload = self._payload_to_base64(content=content)
        rtnval = self._dispatch(
            command=command,
            detail=relative_path,
            stdin=payload,
            operation="write_esp_file",
            path=relative_path,
            mountpoint=mountpoint,
            host_os=self._host_os,
        )
        return rtnval

    def _dispatch_linux_delete_esp_file(
        self,
        *,
        full_path: str,
        relative_path: str,
        mountpoint: str,
    ) -> UefiEspActionResult:
        # Idempotency: probe existence via ls before issuing rm.
        ls_command = [self._typed_config.ls_path, full_path]
        ls_result = self._runner.run(list(ls_command), elevated=False)
        if ls_result.exit_code != 0:
            skipped = self._wrap_result(
                status=self.status_class.SKIPPED,
                detail="path does not exist",
                command=None,
                path=relative_path,
                mountpoint=mountpoint,
                host_os=self._host_os,
            )
            return skipped

        command = [self._typed_config.rm_path, "-f", full_path]
        rtnval = self._dispatch(
            command=command,
            detail=relative_path,
            operation="delete_esp_file",
            path=relative_path,
            mountpoint=mountpoint,
            host_os=self._host_os,
        )
        return rtnval

    # ------------------------------------------------------------------
    # Darwin dispatch helpers
    # ------------------------------------------------------------------

    def _dispatch_darwin_get_esp_info(self) -> UefiEspInfo:
        list_command = [self._typed_config.diskutil_path, "list", "-plist"]
        list_result = self._runner.run(list(list_command), elevated=False)
        if list_result.exit_code != 0:
            raise UefiEspQueryError(
                command=list_command,
                exit_code=list_result.exit_code,
                stderr=list_result.stderr,
            )

        device = self._parse_diskutil_list_for_esp(text=list_result.stdout or "")

        mountpoint: Optional[str] = None
        filesystem: Optional[str] = None
        size_bytes: Optional[int] = None
        if device is not None:
            info_command = [self._typed_config.diskutil_path, "info", device]
            info_result = self._runner.run(
                list(info_command), elevated=False,
            )
            if info_result.exit_code == 0:
                parsed = self._parse_diskutil_info(
                    text=info_result.stdout or "",
                )
                mountpoint = parsed.get("mountpoint")
                filesystem = parsed.get("filesystem")
                raw_size = parsed.get("size_bytes")
                if isinstance(raw_size, int):
                    size_bytes = raw_size

        rtnval = UefiEspInfo(
            device=device,
            mountpoint=mountpoint,
            mounted=mountpoint is not None,
            filesystem=filesystem,
            size_bytes=size_bytes,
            host_os=self._host_os,
        )
        return rtnval

    def _dispatch_darwin_is_esp_mounted(self) -> bool:
        device = self._typed_config.darwin_esp_device
        command = [self._typed_config.diskutil_path, "info", device]
        run_result = self._runner.run(list(command), elevated=False)
        if run_result.exit_code != 0:
            rtnval = False
            return rtnval
        parsed = self._parse_diskutil_info(text=run_result.stdout or "")
        is_mounted = parsed.get("mounted")
        if isinstance(is_mounted, bool):
            rtnval = is_mounted
        else:
            rtnval = parsed.get("mountpoint") is not None
        return rtnval

    def _dispatch_darwin_list_esp_contents(
        self,
        *,
        mountpoint: str,
        path: str,
    ) -> list[UefiEspFileInfo]:
        # macOS ``ls -la`` shape matches Linux's well enough for the
        # parser.
        full_path = self._join_esp_path(mountpoint=mountpoint, relative=path)
        command = [self._typed_config.ls_path, "-la", full_path]
        run_result = self._runner.run(list(command), elevated=False)
        if run_result.exit_code != 0:
            raise UefiEspQueryError(
                command=command,
                exit_code=run_result.exit_code,
                stderr=run_result.stderr,
            )
        rtnval = self._parse_ls_la(
            text=run_result.stdout or "",
            base_path=full_path,
        )
        return rtnval

    def _dispatch_darwin_read_esp_file(
        self,
        *,
        mountpoint: str,
        path: str,
    ) -> UefiEspFileContent:
        full_path = self._join_esp_path(mountpoint=mountpoint, relative=path)
        rtnval = self._read_file_content(full_path=full_path)
        return rtnval

    def _dispatch_darwin_mount_esp(
        self,
        *,
        target: str,
    ) -> UefiEspActionResult:
        device = self._typed_config.darwin_esp_device
        command = [self._typed_config.diskutil_path, "mount", device]
        rtnval = self._dispatch(
            command=command,
            detail=target,
            operation="mount_esp",
            path=None,
            mountpoint=target,
            host_os=self._host_os,
        )
        return rtnval

    def _dispatch_darwin_unmount_esp(
        self,
        *,
        target: str,
    ) -> UefiEspActionResult:
        command = [self._typed_config.diskutil_path, "unmount", target]
        rtnval = self._dispatch(
            command=command,
            detail=target,
            operation="unmount_esp",
            path=None,
            mountpoint=target,
            host_os=self._host_os,
        )
        return rtnval

    def _dispatch_darwin_write_esp_file(
        self,
        *,
        full_path: str,
        content: bytes,
        relative_path: str,
        mountpoint: str,
    ) -> UefiEspActionResult:
        channel = self._select_file_channel()
        if channel != _FILE_CHANNEL_BASE64:
            rtnval = self._write_file_through_binary_channel(
                channel=channel,
                full_path=full_path,
                content=content,
                relative_path=relative_path,
                mountpoint=mountpoint,
            )
            return rtnval

        # MYT-194: the runner's stdin is text; every write travels as
        # base64 and is decoded on the host, text or binary alike.
        command = self._build_posix_binary_write_command(
            full_path=full_path,
        )
        payload = self._payload_to_base64(content=content)
        rtnval = self._dispatch(
            command=command,
            detail=relative_path,
            stdin=payload,
            operation="write_esp_file",
            path=relative_path,
            mountpoint=mountpoint,
            host_os=self._host_os,
        )
        return rtnval

    def _dispatch_darwin_delete_esp_file(
        self,
        *,
        full_path: str,
        relative_path: str,
        mountpoint: str,
    ) -> UefiEspActionResult:
        ls_command = [self._typed_config.ls_path, full_path]
        ls_result = self._runner.run(list(ls_command), elevated=False)
        if ls_result.exit_code != 0:
            skipped = self._wrap_result(
                status=self.status_class.SKIPPED,
                detail="path does not exist",
                command=None,
                path=relative_path,
                mountpoint=mountpoint,
                host_os=self._host_os,
            )
            return skipped

        command = [self._typed_config.rm_path, "-f", full_path]
        rtnval = self._dispatch(
            command=command,
            detail=relative_path,
            operation="delete_esp_file",
            path=relative_path,
            mountpoint=mountpoint,
            host_os=self._host_os,
        )
        return rtnval

    # ------------------------------------------------------------------
    # Windows dispatch helpers
    # ------------------------------------------------------------------

    def _dispatch_windows_get_esp_info(self) -> UefiEspInfo:
        partition_command = [
            self._typed_config.powershell_path,
            "-NoProfile",
            "-Command",
            (
                "Get-Partition "
                "| Where-Object { $_.Type -eq 'System' } "
                "| ConvertTo-Json"
            ),
        ]
        partition_result = self._runner.run(
            list(partition_command), elevated=False,
        )
        if partition_result.exit_code != 0:
            raise UefiEspQueryError(
                command=partition_command,
                exit_code=partition_result.exit_code,
                stderr=partition_result.stderr,
            )

        device, size_bytes = self._parse_get_partition_json(
            text=partition_result.stdout or "",
        )

        # Mount-state probe via Get-Volume.
        volume_command = [
            self._typed_config.powershell_path,
            "-NoProfile",
            "-Command",
            "Get-Volume | ConvertTo-Json",
        ]
        volume_result = self._runner.run(
            list(volume_command), elevated=False,
        )
        mountpoint: Optional[str] = None
        filesystem: Optional[str] = None
        if volume_result.exit_code == 0:
            parsed = self._parse_get_volume_for_drive_letter(
                text=volume_result.stdout or "",
            )
            if parsed is not None:
                drive_letter, vol_fs = parsed
                if drive_letter is not None:
                    mountpoint = "{}:".format(drive_letter)
                filesystem = vol_fs

        rtnval = UefiEspInfo(
            device=device,
            mountpoint=mountpoint,
            mounted=mountpoint is not None,
            filesystem=filesystem,
            size_bytes=size_bytes,
            host_os=self._host_os,
        )
        return rtnval

    def _dispatch_windows_is_esp_mounted(self) -> bool:
        info = self._safe_get_esp_info()
        if info is None:
            rtnval = False
            return rtnval
        rtnval = info.mountpoint is not None
        return rtnval

    def _dispatch_windows_list_esp_contents(
        self,
        *,
        mountpoint: str,
        path: str,
    ) -> list[UefiEspFileInfo]:
        full_path = self._join_esp_path(mountpoint=mountpoint, relative=path)
        command = [
            self._typed_config.powershell_path,
            "-NoProfile",
            "-Command",
            "Get-ChildItem -LiteralPath '{}' | ConvertTo-Json".format(
                _ps_escape_single_quoted(value=full_path),
            ),
        ]
        run_result = self._runner.run(list(command), elevated=False)
        if run_result.exit_code != 0:
            raise UefiEspQueryError(
                command=command,
                exit_code=run_result.exit_code,
                stderr=run_result.stderr,
            )
        rtnval = self._parse_get_childitem_json(
            text=run_result.stdout or "",
            base_path=full_path,
        )
        return rtnval

    def _dispatch_windows_read_esp_file(
        self,
        *,
        mountpoint: str,
        path: str,
    ) -> UefiEspFileContent:
        full_path = self._join_esp_path(mountpoint=mountpoint, relative=path)
        rtnval = self._read_file_content(full_path=full_path)
        return rtnval

    def _dispatch_windows_mount_esp(
        self,
        *,
        target: str,
    ) -> UefiEspActionResult:
        letter = self._extract_drive_letter(mountpoint=target)
        command = [
            self._typed_config.mountvol_path,
            "{}:".format(letter),
            "/S",
        ]
        rtnval = self._dispatch(
            command=command,
            detail=target,
            operation="mount_esp",
            path=None,
            mountpoint=target,
            host_os=self._host_os,
        )
        return rtnval

    def _dispatch_windows_unmount_esp(
        self,
        *,
        target: str,
    ) -> UefiEspActionResult:
        letter = self._extract_drive_letter(mountpoint=target)
        command = [
            self._typed_config.mountvol_path,
            "{}:".format(letter),
            "/D",
        ]
        rtnval = self._dispatch(
            command=command,
            detail=target,
            operation="unmount_esp",
            path=None,
            mountpoint=target,
            host_os=self._host_os,
        )
        return rtnval

    def _dispatch_windows_write_esp_file(
        self,
        *,
        full_path: str,
        content: bytes,
        relative_path: str,
        mountpoint: str,
    ) -> UefiEspActionResult:
        channel = self._select_file_channel()
        if channel != _FILE_CHANNEL_BASE64:
            rtnval = self._write_file_through_binary_channel(
                channel=channel,
                full_path=full_path,
                content=content,
                relative_path=relative_path,
                mountpoint=mountpoint,
            )
            return rtnval

        # MYT-194: every write travels as base64 on stdin and is written
        # with WriteAllBytes, text or binary alike.
        payload = self._payload_to_base64(content=content)
        command = self._build_windows_write_command(
            full_path=full_path,
            content=content,
        )
        rtnval = self._dispatch(
            command=command,
            detail=relative_path,
            stdin=payload,
            operation="write_esp_file",
            path=relative_path,
            mountpoint=mountpoint,
            host_os=self._host_os,
        )
        return rtnval

    def _dispatch_windows_delete_esp_file(
        self,
        *,
        full_path: str,
        relative_path: str,
        mountpoint: str,
    ) -> UefiEspActionResult:
        # Idempotency: probe via Test-Path.
        probe_command = [
            self._typed_config.powershell_path,
            "-NoProfile",
            "-Command",
            "if (Test-Path -LiteralPath '{}') {{ exit 0 }} else {{ exit 1 }}".format(
                _ps_escape_single_quoted(value=full_path),
            ),
        ]
        probe_result = self._runner.run(list(probe_command), elevated=False)
        if probe_result.exit_code != 0:
            skipped = self._wrap_result(
                status=self.status_class.SKIPPED,
                detail="path does not exist",
                command=None,
                path=relative_path,
                mountpoint=mountpoint,
                host_os=self._host_os,
            )
            return skipped

        command = [
            self._typed_config.powershell_path,
            "-NoProfile",
            "-Command",
            "Remove-Item -LiteralPath '{}' -Force".format(
                _ps_escape_single_quoted(value=full_path),
            ),
        ]
        rtnval = self._dispatch(
            command=command,
            detail=relative_path,
            operation="delete_esp_file",
            path=relative_path,
            mountpoint=mountpoint,
            host_os=self._host_os,
        )
        return rtnval

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _resolve_mountpoint(
        self,
        *,
        mountpoint: Optional[str],
    ) -> str:
        if mountpoint is not None:
            rtnval = mountpoint
            return rtnval

        if self._host_os == HOST_OS_LINUX:
            rtnval = self._typed_config.default_mountpoint_linux
        elif self._host_os == HOST_OS_DARWIN:
            rtnval = self._typed_config.default_mountpoint_macos
        elif self._host_os == HOST_OS_WINDOWS:
            rtnval = "{}:".format(
                self._typed_config.default_drive_letter_windows,
            )
        else:
            rtnval = ""
        return rtnval

    def _resolve_linux_probe_mountpoint(self) -> str:
        """
            The Linux mountpoint the ESP probes look at: the one this
            manager last mounted the ESP at (MYT-487), else
            ``config.default_mountpoint_linux``.
        """
        if self._linux_active_mountpoint is not None:
            rtnval = self._linux_active_mountpoint
        else:
            rtnval = self._typed_config.default_mountpoint_linux
        return rtnval

    def _forget_linux_mountpoint(self, *, target: str) -> None:
        """
            Drop the remembered Linux mountpoint once ``target`` is no
            longer mounted, so the probes go back to the configured
            default.

            :param target: The mountpoint that was unmounted.
        """
        remembered = self._linux_active_mountpoint
        if remembered is not None and remembered.rstrip("/") == target.rstrip("/"):
            self._linux_active_mountpoint = None
        return

    def _extract_drive_letter(self, *, mountpoint: str) -> str:
        # Accept "S", "S:", "S:\\", or "S:/" forms.
        cleaned = mountpoint.strip()
        if len(cleaned) == 0:
            rtnval = self._typed_config.default_drive_letter_windows
            return rtnval

        # Take the first character; PowerShell drive letters are single
        # characters.
        first = cleaned[0]
        rtnval = first.upper()
        return rtnval

    def _safe_check_mount_match(
        self,
        *,
        target: str,
    ) -> Optional[bool]:
        """
            Probe variant returning ``True`` when the ESP is currently
            mounted at the requested target, ``False`` when mounted
            elsewhere or not mounted, and ``None`` when the probe itself
            fails.
        """
        try:
            if self._host_os == HOST_OS_LINUX:
                # MYT-487: ask about the requested mountpoint itself.
                info = self._dispatch_linux_get_esp_info(mountpoint=target)
            else:
                info = self.get_esp_info()
        except UefiEspQueryError:
            rtnval: Optional[bool] = None
            return rtnval

        if not info.mounted:
            rtnval = False
            return rtnval

        if info.mountpoint is None:
            rtnval = False
            return rtnval

        if self._host_os == HOST_OS_WINDOWS:
            target_letter = self._extract_drive_letter(mountpoint=target)
            current_letter = self._extract_drive_letter(
                mountpoint=info.mountpoint,
            )
            rtnval = target_letter == current_letter
        else:
            rtnval = info.mountpoint.rstrip("/") == target.rstrip("/")
        return rtnval

    def _safe_is_esp_mounted(self) -> Optional[bool]:
        try:
            rtnval = self.is_esp_mounted()
        except UefiEspQueryError:
            rtnval = None
        return rtnval

    def _safe_get_esp_info(self) -> Optional[UefiEspInfo]:
        try:
            rtnval = self.get_esp_info()
        except UefiEspQueryError:
            rtnval = None
        return rtnval

    def _safe_resolve_active_mountpoint(self) -> Optional[str]:
        info = self._safe_get_esp_info()
        if info is None:
            rtnval: Optional[str] = None
            return rtnval
        if not info.mounted:
            rtnval = None
            return rtnval
        rtnval = info.mountpoint
        return rtnval

    def _safe_read_existing_bytes(
        self,
        *,
        full_path: str,
    ) -> Optional[bytes]:
        """
            Read the current bytes of ``full_path`` for the idempotency
            probe through the active file channel (binary file operator,
            binary runner, or base64 for MYT-194).  Returns ``None`` on any
            error so the caller proceeds with the write.

            :param full_path: Full path on the mounted ESP.
        """
        channel = self._select_file_channel()
        if channel == _FILE_CHANNEL_OPERATOR:
            rtnval = self._safe_read_existing_bytes_through_operator(
                full_path=full_path,
            )
            return rtnval
        if channel == _FILE_CHANNEL_BINARY_STDIN:
            rtnval = self._safe_read_existing_bytes_through_binary_runner(
                full_path=full_path,
            )
            return rtnval

        command = self._build_read_base64_command(full_path=full_path)
        if command is None:
            rtnval: Optional[bytes] = None
            return rtnval

        run_result = self._runner.run(list(command), elevated=False)
        if run_result.exit_code != 0:
            rtnval = None
            return rtnval

        try:
            rtnval = base64.b64decode(run_result.stdout or "")
        except (binascii.Error, ValueError):
            rtnval = None
        return rtnval

    def _build_read_base64_command(self, *, full_path: str) -> Optional[list[str]]:
        """
            Build the argv that prints ``full_path`` as base64 on stdout
            (MYT-194): ``sh -c '"$1" < "$2"' sh base64 <path>`` on Linux /
            macOS, ``ToBase64String(ReadAllBytes(...))`` on Windows.

            :param full_path: Full path on the mounted ESP.

            :returns: The argv list, or ``None`` on an unsupported host OS.
        """
        if self._host_os in (HOST_OS_LINUX, HOST_OS_DARWIN):
            rtnval: Optional[list[str]] = [
                self._typed_config.sh_path,
                "-c",
                _SH_BASE64_ENCODE_FILE,
                self._typed_config.sh_path,
                self._typed_config.base64_path,
                full_path,
            ]
        elif self._host_os == HOST_OS_WINDOWS:
            ps_command = (
                "[System.Convert]::ToBase64String("
                "[System.IO.File]::ReadAllBytes('{}'))"
            ).format(_ps_escape_single_quoted(value=full_path))
            rtnval = [
                self._typed_config.powershell_path,
                "-NoProfile",
                "-Command",
                ps_command,
            ]
        else:
            rtnval = None
        return rtnval

    def _read_file_through_base64(self, *, full_path: str) -> UefiEspFileContent:
        """
            Read a file through the base64 channel and return its exact
            bytes (MYT-194).

            :param full_path: Full path on the mounted ESP.

            :returns: A :class:`UefiEspFileContent`.
            :raises UefiEspQueryError: When the tool fails or prints
                                       something that is not base64.
        """
        command = self._build_read_base64_command(full_path=full_path)
        run_result = self._runner.run(list(command), elevated=False)
        if run_result.exit_code != 0:
            raise UefiEspQueryError(
                command=command,
                exit_code=run_result.exit_code,
                stderr=run_result.stderr,
            )

        try:
            content = base64.b64decode(run_result.stdout or "")
        except (binascii.Error, ValueError) as decode_err:
            raise UefiEspQueryError(
                command=command,
                exit_code=run_result.exit_code,
                stderr=run_result.stderr,
                message="the file read did not return base64: {}".format(decode_err),
            ) from decode_err

        rtnval = self._wrap_read_bytes(path=full_path, content=content)
        return rtnval

    # ------------------------------------------------------------------
    # Binary file channels (W11): binary file operator, binary runner
    # ------------------------------------------------------------------

    def _select_file_channel(self) -> str:
        """
            Pick the channel for ESP file content, in order of preference:
            a file operator that implements :class:`IBinaryFileOperator`,
            then a runner that declares ``binary_stdin``, then base64.

            :returns: One of ``_FILE_CHANNEL_OPERATOR``,
                      ``_FILE_CHANNEL_BINARY_STDIN``,
                      ``_FILE_CHANNEL_BASE64``.
        """
        if self._file_operator is not None and isinstance(self._file_operator, IBinaryFileOperator):
            rtnval = _FILE_CHANNEL_OPERATOR
        elif runner_capabilities(self._runner).binary_stdin:
            rtnval = _FILE_CHANNEL_BINARY_STDIN
        else:
            rtnval = _FILE_CHANNEL_BASE64
        return rtnval

    def _read_file_content(self, *, full_path: str) -> UefiEspFileContent:
        """
            Read a file over the active channel and return its exact bytes.

            :param full_path: Full path on the mounted ESP.

            :returns: A :class:`UefiEspFileContent`.
            :raises UefiEspQueryError: When the read fails.
        """
        channel = self._select_file_channel()
        if channel == _FILE_CHANNEL_OPERATOR:
            rtnval = self._read_file_through_operator(full_path=full_path)
        elif channel == _FILE_CHANNEL_BINARY_STDIN:
            rtnval = self._read_file_through_binary_runner(full_path=full_path)
        else:
            rtnval = self._read_file_through_base64(full_path=full_path)
        return rtnval

    def _coerce_operator_bytes(self, *, value: object) -> Optional[bytes]:
        """
            Accept what a binary file operator's ``read_bytes`` returned
            when it is bytes-like.

            :param value: The returned value.

            :returns: The value as ``bytes``, or ``None`` when it is not
                      bytes-like.
        """
        if isinstance(value, (bytes, bytearray, memoryview)):
            rtnval: Optional[bytes] = bytes(value)
        else:
            rtnval = None
        return rtnval

    def _read_file_through_operator(self, *, full_path: str) -> UefiEspFileContent:
        """
            Read a file with the binary file operator's ``read_bytes``
            (never elevated).

            :param full_path: Full path on the mounted ESP.

            :returns: A :class:`UefiEspFileContent`.
            :raises UefiEspQueryError: When ``read_bytes`` raises an
                                       ``Exception`` or returns something
                                       that is not bytes.
        """
        try:
            returned = self._file_operator.read_bytes(full_path, elevated=False)
        except Exception as read_err:
            err_msg = "read_bytes failed for {}: {}: {}".format(
                full_path, type(read_err).__name__, read_err,
            )
            raise UefiEspQueryError(message=err_msg) from read_err

        content = self._coerce_operator_bytes(value=returned)
        if content is None:
            err_msg = "read_bytes for {} returned {}, not bytes".format(
                full_path, type(returned).__name__,
            )
            raise UefiEspQueryError(message=err_msg)

        rtnval = self._wrap_read_bytes(path=full_path, content=content)
        return rtnval

    def _safe_read_existing_bytes_through_operator(
        self,
        *,
        full_path: str,
    ) -> Optional[bytes]:
        """
            Idempotency probe over the binary file operator.  Returns
            ``None`` when ``read_bytes`` raises an ``Exception`` (for
            example because the file does not exist yet) or returns
            something that is not bytes, so the caller proceeds with the
            write.

            :param full_path: Full path on the mounted ESP.
        """
        try:
            returned = self._file_operator.read_bytes(full_path, elevated=False)
        except Exception:
            rtnval: Optional[bytes] = None
            return rtnval

        rtnval = self._coerce_operator_bytes(value=returned)
        return rtnval

    def _run_binary_read(self, *, full_path: str):
        """
            Run the raw-bytes read command with ``capture_bytes=True``.
            Called only when the runner declares ``binary_stdin``.

            :param full_path: Full path on the mounted ESP.

            :returns: A ``(command, run_result)`` tuple.
        """
        command = self._build_binary_read_command(full_path=full_path)
        run_result = self._runner.run(
            list(command),
            elevated=False,
            capture_bytes=True,
        )
        rtnval = (command, run_result)
        return rtnval

    def _read_file_through_binary_runner(self, *, full_path: str) -> UefiEspFileContent:
        """
            Read a file as raw bytes through a runner that declares
            ``binary_stdin`` (``capture_bytes=True``,
            :attr:`RunResult.stdout_bytes`).

            :param full_path: Full path on the mounted ESP.

            :returns: A :class:`UefiEspFileContent`.
            :raises UefiEspQueryError: When the command fails or the runner
                                       returns no ``stdout_bytes``.
        """
        command, run_result = self._run_binary_read(full_path=full_path)
        if run_result.exit_code != 0:
            raise UefiEspQueryError(
                command=command,
                exit_code=run_result.exit_code,
                stderr=run_result.stderr,
            )

        if run_result.stdout_bytes is None:
            raise UefiEspQueryError(
                command=command,
                exit_code=run_result.exit_code,
                stderr=run_result.stderr,
                message=(
                    "the runner declares binary_stdin but returned no "
                    "stdout_bytes for capture_bytes=True"
                ),
            )

        rtnval = self._wrap_read_bytes(path=full_path, content=run_result.stdout_bytes)
        return rtnval

    def _safe_read_existing_bytes_through_binary_runner(
        self,
        *,
        full_path: str,
    ) -> Optional[bytes]:
        """
            Idempotency probe through a runner that declares
            ``binary_stdin``.  Returns ``None`` when the command fails or
            the runner returns no ``stdout_bytes``.

            :param full_path: Full path on the mounted ESP.
        """
        _, run_result = self._run_binary_read(full_path=full_path)
        if run_result.exit_code != 0:
            rtnval: Optional[bytes] = None
            return rtnval

        rtnval = run_result.stdout_bytes
        return rtnval

    def _write_file_through_binary_channel(
        self,
        *,
        channel: str,
        full_path: str,
        content: bytes,
        relative_path: str,
        mountpoint: str,
    ) -> UefiEspActionResult:
        """
            Write ``content`` over the binary file operator or, for a runner
            that declares ``binary_stdin``, as raw bytes on stdin.

            :param channel: ``_FILE_CHANNEL_OPERATOR`` or
                            ``_FILE_CHANNEL_BINARY_STDIN``.
            :param full_path: Full path on the mounted ESP.
            :param content: Raw bytes to write.
            :param relative_path: The caller's ESP-relative path.
            :param mountpoint: The active mountpoint.

            :returns: The :class:`UefiEspActionResult`.
        """
        if channel == _FILE_CHANNEL_OPERATOR:
            rtnval = self._write_file_through_operator(
                full_path=full_path,
                content=content,
                relative_path=relative_path,
                mountpoint=mountpoint,
            )
            return rtnval

        command = self._build_binary_write_command(full_path=full_path)
        rtnval = self._dispatch(
            command=command,
            detail=relative_path,
            stdin=content,
            operation="write_esp_file",
            path=relative_path,
            mountpoint=mountpoint,
            host_os=self._host_os,
        )
        return rtnval

    def _write_file_through_operator(
        self,
        *,
        full_path: str,
        content: bytes,
        relative_path: str,
        mountpoint: str,
    ) -> UefiEspActionResult:
        """
            Write ``content`` with the binary file operator's
            ``write_bytes`` (``elevated=config.elevated``).  An
            ``Exception`` from the operator becomes a ``FAILED`` result
            whose ``detail`` and ``stderr`` carry the operator's error
            message (the content is never part of it).

            :param full_path: Full path on the mounted ESP.
            :param content: Raw bytes to write.
            :param relative_path: The caller's ESP-relative path.
            :param mountpoint: The active mountpoint.

            :returns: The :class:`UefiEspActionResult`.
        """
        try:
            self._file_operator.write_bytes(
                full_path,
                content,
                elevated=self._config.elevated,
            )
        except Exception as write_err:
            err_msg = "write_bytes failed for {}: {}: {}".format(
                full_path, type(write_err).__name__, write_err,
            )
            failed = self._wrap_result(
                status=self.status_class.FAILED,
                detail=err_msg,
                command=None,
                stderr=err_msg,
                path=relative_path,
                mountpoint=mountpoint,
                host_os=self._host_os,
            )
            return failed

        rtnval = self._wrap_result(
            status=self.status_class.SUCCESS,
            detail=relative_path,
            command=None,
            path=relative_path,
            mountpoint=mountpoint,
            host_os=self._host_os,
        )
        return rtnval

    def _build_binary_read_command(self, *, full_path: str) -> list[str]:
        """
            Build the argv that prints the raw bytes of ``full_path`` on
            stdout, for a runner that declares ``binary_stdin``: ``cat
            <path>`` on Linux / macOS; ``ReadAllBytes`` written to
            ``[Console]::OpenStandardOutput()`` on Windows.

            :param full_path: Full path on the mounted ESP.

            :returns: The argv list.
        """
        if self._host_os == HOST_OS_WINDOWS:
            ps_command = (
                "$bytes = [System.IO.File]::ReadAllBytes('{}'); "
                "$stdout = [Console]::OpenStandardOutput(); "
                "$stdout.Write($bytes, 0, $bytes.Length); "
                "$stdout.Flush()"
            ).format(_ps_escape_single_quoted(value=full_path))
            rtnval = [
                self._typed_config.powershell_path,
                "-NoProfile",
                "-Command",
                ps_command,
            ]
        else:
            rtnval = [self._typed_config.cat_path, full_path]
        return rtnval

    def _build_binary_write_command(self, *, full_path: str) -> list[str]:
        """
            Build the argv that copies raw stdin bytes into ``full_path``,
            for a runner that declares ``binary_stdin``: ``sh -c '"$1" >
            "$2"' sh cat <path>`` on Linux / macOS;
            ``[Console]::OpenStandardInput()`` copied into
            ``[IO.File]::Create(...)`` on Windows.

            :param full_path: Full path on the mounted ESP.

            :returns: The argv list.
        """
        if self._host_os == HOST_OS_WINDOWS:
            ps_command = (
                "$stdin = [Console]::OpenStandardInput(); "
                "$file = [System.IO.File]::Create('{}'); "
                "try {{ $stdin.CopyTo($file) }} finally {{ $file.Dispose() }}"
            ).format(_ps_escape_single_quoted(value=full_path))
            rtnval = [
                self._typed_config.powershell_path,
                "-NoProfile",
                "-Command",
                ps_command,
            ]
        else:
            rtnval = [
                self._typed_config.sh_path,
                "-c",
                _SH_COPY_STDIN_TO_FILE,
                self._typed_config.sh_path,
                self._typed_config.cat_path,
                full_path,
            ]
        return rtnval

    def _require_mounted_path(self, *, verb: str) -> str:
        info = self._safe_get_esp_info()
        if info is None:
            err_msg = "{}: ESP discovery failed".format(verb)
            raise UefiEspQueryError(message=err_msg)
        if not info.mounted or info.mountpoint is None:
            err_msg = "{}: ESP is not mounted".format(verb)
            raise UefiEspQueryError(message=err_msg)
        rtnval = info.mountpoint
        return rtnval

    def _find_path_violation(self, *, relative: str) -> Optional[str]:
        """
            Check that an ESP-relative path stays on the ESP (MYT-672).

            A leading separator is fine (``"/EFI"`` means the ESP's own
            root).  A ``..`` segment is not: joined to the mountpoint it
            would name a location outside the partition.

            :param relative: The caller's ESP-relative path.

            :returns: A ``detail`` string naming the problem, or ``None``
                      when the path is acceptable.
        """
        segments = relative.replace("\\", "/").split("/")
        for segment in segments:
            if segment.strip() == "..":
                rtnval: Optional[str] = (
                    "{}: '..' is not allowed in an ESP-relative path: {!r}".format(
                        _ESP_PATH_ESCAPE_TOKEN, relative,
                    )
                )
                return rtnval
        rtnval = None
        return rtnval

    def _require_path_inside_esp(self, *, verb: str, relative: str) -> None:
        """
            Raise for a read verb whose path would leave the ESP.

            :param verb: The verb name, for the message.
            :param relative: The caller's ESP-relative path.

            :raises UefiEspQueryError: When the path has a ``..`` segment.
        """
        path_violation = self._find_path_violation(relative=relative)
        if path_violation is not None:
            err_msg = "{}: {}".format(verb, path_violation)
            raise UefiEspQueryError(message=err_msg)
        return

    def _join_esp_path(self, *, mountpoint: str, relative: str) -> str:
        normalised = self._normalise_relative_path(relative=relative)
        if self._host_os == HOST_OS_WINDOWS:
            mp_clean = mountpoint.rstrip("\\/")
            if normalised.startswith("\\"):
                rtnval = mp_clean + normalised
            else:
                rtnval = mp_clean + "\\" + normalised
        else:
            mp_clean = mountpoint.rstrip("/")
            if normalised.startswith("/"):
                rtnval = mp_clean + normalised
            else:
                rtnval = mp_clean + "/" + normalised
        return rtnval

    def _normalise_relative_path(self, *, relative: str) -> str:
        if self._host_os == HOST_OS_WINDOWS:
            rtnval = relative.replace("/", "\\")
        else:
            rtnval = relative.replace("\\", "/")
        return rtnval

    def _payload_to_base64(self, *, content: bytes) -> str:
        """
            Encode raw bytes as base64 text (76-column lines) for the
            binary-safe file channel.

            :param content: Raw bytes.

            :returns: ASCII base64 text.
        """
        rtnval = base64.encodebytes(content).decode("ascii")
        return rtnval

    def _build_posix_binary_write_command(
        self,
        *,
        full_path: str,
    ) -> list[str]:
        """
            Build the Linux / macOS argv that decodes base64 from stdin
            into ``full_path``.

            :param full_path: Full path on the mounted ESP.

            :returns: The argv list.
        """
        rtnval = [
            self._typed_config.sh_path,
            "-c",
            _SH_BASE64_DECODE_TO_FILE,
            self._typed_config.sh_path,
            self._typed_config.base64_path,
            full_path,
        ]
        return rtnval

    def _build_windows_write_command(
        self,
        *,
        full_path: str,
        content: bytes,
    ) -> list[str]:
        """
            Build the PowerShell argv that writes the base64-decoded stdin
            to ``full_path`` with ``WriteAllBytes`` (MYT-194: one channel
            for text and binary content alike).

            :param full_path: Full path on the mounted ESP.
            :param content: The bytes that will be written (not used to
                            pick a channel any more).

            :returns: The argv list.
        """
        quoted_path = _ps_escape_single_quoted(value=full_path)
        # MYT-194: one base64 channel for every write.
        ps_command = (
            "$payload = [Console]::In.ReadToEnd(); "
            "[System.IO.File]::WriteAllBytes('{}', "
            "[System.Convert]::FromBase64String($payload))"
        ).format(quoted_path)
        rtnval = [
            self._typed_config.powershell_path,
            "-NoProfile",
            "-Command",
            ps_command,
        ]
        return rtnval

    def _wrap_read_bytes(
        self,
        *,
        path: str,
        content: bytes,
    ) -> UefiEspFileContent:
        encoded = content
        is_text = self._is_probably_text(content=encoded)
        encoding: Optional[str]
        if is_text:
            encoding = "utf-8"
        else:
            encoding = None
        rtnval = UefiEspFileContent(
            path=path,
            content=encoded,
            is_text=is_text,
            encoding=encoding,
        )
        return rtnval

    def _is_probably_text(self, *, content: bytes) -> bool:
        if len(content) == 0:
            rtnval = True
            return rtnval

        sample_size = min(4096, len(content))
        sample = content[:sample_size]
        if b"\x00" in sample:
            rtnval = False
            return rtnval
        rtnval = True
        return rtnval

    def _dry_run_result(
        self,
        *,
        command: Optional[list[str]],
        detail: Optional[str],
        path: Optional[str],
        mountpoint: Optional[str],
    ) -> UefiEspActionResult:
        rtnval = self._wrap_result(
            status=self.status_class.DRY_RUN,
            detail=detail,
            command=command,
            path=path,
            mountpoint=mountpoint,
            host_os=self._host_os,
        )
        return rtnval

    def _build_dry_run_mount_command(
        self,
        *,
        target: str,
    ) -> Optional[list[str]]:
        if self._host_os == HOST_OS_LINUX:
            rtnval = [self._typed_config.mount_path, target]
        elif self._host_os == HOST_OS_DARWIN:
            rtnval = [
                self._typed_config.diskutil_path,
                "mount",
                self._typed_config.darwin_esp_device,
            ]
        elif self._host_os == HOST_OS_WINDOWS:
            letter = self._extract_drive_letter(mountpoint=target)
            rtnval = [
                self._typed_config.mountvol_path,
                "{}:".format(letter),
                "/S",
            ]
        else:
            rtnval = None
        return rtnval

    def _build_dry_run_unmount_command(
        self,
        *,
        target: str,
    ) -> Optional[list[str]]:
        if self._host_os == HOST_OS_LINUX:
            rtnval = [self._typed_config.umount_path, target]
        elif self._host_os == HOST_OS_DARWIN:
            rtnval = [self._typed_config.diskutil_path, "unmount", target]
        elif self._host_os == HOST_OS_WINDOWS:
            letter = self._extract_drive_letter(mountpoint=target)
            rtnval = [
                self._typed_config.mountvol_path,
                "{}:".format(letter),
                "/D",
            ]
        else:
            rtnval = None
        return rtnval

    def _build_dry_run_write_command(
        self,
        *,
        full_path: str,
        content: bytes,
    ) -> Optional[list[str]]:
        """
            Build the command a dry-run write records: the one the active
            channel would dispatch.  The binary-file-operator channel runs
            no command, so it records ``None``.

            :param full_path: Full path on the assumed ESP mountpoint.
            :param content: The bytes that would be written.

            :returns: The argv list, or ``None``.
        """
        channel = self._select_file_channel()
        if channel == _FILE_CHANNEL_OPERATOR:
            rtnval: Optional[list[str]] = None
        elif channel == _FILE_CHANNEL_BINARY_STDIN:
            rtnval = self._build_binary_write_command(full_path=full_path)
        elif self._host_os in (HOST_OS_LINUX, HOST_OS_DARWIN):
            rtnval = self._build_posix_binary_write_command(
                full_path=full_path,
            )
        elif self._host_os == HOST_OS_WINDOWS:
            rtnval = self._build_windows_write_command(
                full_path=full_path,
                content=content,
            )
        else:
            rtnval = None
        return rtnval

    def _build_dry_run_delete_command(
        self,
        *,
        full_path: str,
    ) -> Optional[list[str]]:
        if self._host_os in (HOST_OS_LINUX, HOST_OS_DARWIN):
            rtnval = [self._typed_config.rm_path, "-f", full_path]
        elif self._host_os == HOST_OS_WINDOWS:
            rtnval = [
                self._typed_config.powershell_path,
                "-NoProfile",
                "-Command",
                "Remove-Item -LiteralPath '{}' -Force".format(
                    _ps_escape_single_quoted(value=full_path),
                ),
            ]
        else:
            rtnval = None
        return rtnval

    def _wrap_result(
        self,
        *,
        status,
        detail: Optional[str] = None,
        exit_code: Optional[int] = None,
        stdout: Optional[str] = None,
        stderr: Optional[str] = None,
        command: Optional[list[str]] = None,
        **extra,
    ) -> UefiEspActionResult:
        if "host_os_field" in extra and "host_os" not in extra:
            extra["host_os"] = extra.pop("host_os_field")
        elif "host_os_field" in extra:
            extra.pop("host_os_field")
        if "host_os" not in extra:
            extra["host_os"] = self._host_os

        rtnval = super()._wrap_result(
            status=status,
            detail=detail,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            command=command,
            **extra,
        )
        return rtnval

    # ------------------------------------------------------------------
    # Parsers
    # ------------------------------------------------------------------

    def _parse_findmnt_json(self, *, text: str) -> Optional[dict]:
        if text is None or len(text.strip()) == 0:
            rtnval: Optional[dict] = None
            return rtnval

        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            rtnval = None
            return rtnval

        if not isinstance(data, dict):
            rtnval = None
            return rtnval

        filesystems = data.get("filesystems")
        if filesystems is None or not isinstance(filesystems, list):
            rtnval = None
            return rtnval

        if len(filesystems) == 0:
            rtnval = None
            return rtnval

        first = filesystems[0]
        if not isinstance(first, dict):
            rtnval = None
            return rtnval

        record = {
            "target": first.get("target"),
            "source": first.get("source"),
            "fstype": first.get("fstype"),
        }
        rtnval = record
        return rtnval

    def _parse_lsblk_size(
        self,
        *,
        text: str,
        device_path: str,
    ) -> Optional[int]:
        if text is None or len(text.strip()) == 0:
            rtnval: Optional[int] = None
            return rtnval

        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            rtnval = None
            return rtnval

        if not isinstance(data, dict):
            rtnval = None
            return rtnval

        block_devices = data.get("blockdevices")
        if block_devices is None or not isinstance(block_devices, list):
            rtnval = None
            return rtnval

        target_basename = device_path.rsplit("/", 1)[-1]

        for device in block_devices:
            if not isinstance(device, dict):
                continue
            children = device.get("children")
            if children is None or not isinstance(children, list):
                continue
            for child in children:
                if not isinstance(child, dict):
                    continue
                name = child.get("name")
                if name == target_basename:
                    raw_size = child.get("size")
                    if isinstance(raw_size, int):
                        rtnval = raw_size
                        return rtnval
                    if isinstance(raw_size, str):
                        # ``lsblk -b`` would emit numeric strings; ignore
                        # human-readable forms.
                        if raw_size.isdigit():
                            rtnval = int(raw_size)
                            return rtnval

        rtnval = None
        return rtnval

    def _parse_diskutil_list_for_esp(self, *, text: str) -> Optional[str]:
        # The ``diskutil list -plist`` output is XML; this best-effort
        # parser extracts the device identifier of the EFI partition.
        # Real plist parsing would belong in a separate helper module;
        # for our needs the string-search heuristic is sufficient.
        rtnval: Optional[str] = None
        in_efi_section = False
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if "<string>EFI</string>" in line:
                in_efi_section = True
                continue
            if in_efi_section and line.startswith("<key>DeviceIdentifier</key>"):
                continue
            if in_efi_section and line.startswith("<string>") and line.endswith("</string>"):
                value = line[len("<string>"):-len("</string>")]
                if value != "EFI":
                    rtnval = value
                    return rtnval
        return rtnval

    def _parse_diskutil_info(self, *, text: str) -> dict:
        rtnval: dict = {}
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if ":" not in line:
                continue
            key, _, value = line.partition(":")
            key_clean = key.strip()
            value_clean = value.strip()

            if key_clean == "Mount Point":
                if len(value_clean) > 0 and value_clean.lower() != "not applicable":
                    rtnval["mountpoint"] = value_clean
            elif key_clean == "Mounted":
                rtnval["mounted"] = value_clean.lower().startswith("yes")
            elif key_clean == "File System Personality":
                rtnval["filesystem"] = value_clean
            elif key_clean == "Volume Total Space":
                # Format: "209.7 MB (209715200 Bytes) (...)".
                if "(" in value_clean and "Bytes" in value_clean:
                    head, _, after = value_clean.partition("(")
                    digits, _, _ = after.partition(" ")
                    if digits.isdigit():
                        rtnval["size_bytes"] = int(digits)
        return rtnval

    def _parse_get_partition_json(
        self,
        *,
        text: str,
    ) -> tuple[Optional[str], Optional[int]]:
        if text is None or len(text.strip()) == 0:
            return None, None

        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            return None, None

        if isinstance(data, dict):
            entries = [data]
        elif isinstance(data, list):
            entries = data
        else:
            return None, None

        for entry in entries:
            if not isinstance(entry, dict):
                continue
            partition_type = entry.get("Type")
            if partition_type != "System":
                continue
            device = (
                entry.get("DiskNumber") is not None
                and "Disk{}Partition{}".format(
                    entry.get("DiskNumber"),
                    entry.get("PartitionNumber"),
                )
                or entry.get("ObjectId")
            )
            raw_size = entry.get("Size")
            if isinstance(raw_size, int):
                size_bytes: Optional[int] = raw_size
            else:
                size_bytes = None
            return device, size_bytes

        return None, None

    def _parse_get_volume_for_drive_letter(
        self,
        *,
        text: str,
    ) -> Optional[tuple[Optional[str], Optional[str]]]:
        if text is None or len(text.strip()) == 0:
            rtnval: Optional[tuple[Optional[str], Optional[str]]] = None
            return rtnval

        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            rtnval = None
            return rtnval

        if isinstance(data, dict):
            entries = [data]
        elif isinstance(data, list):
            entries = data
        else:
            rtnval = None
            return rtnval

        for entry in entries:
            if not isinstance(entry, dict):
                continue
            drive_type = entry.get("DriveType")
            file_system_label = entry.get("FileSystemLabel")
            file_system = entry.get("FileSystem") or entry.get("FileSystemType")
            drive_letter_value = entry.get("DriveLetter")

            is_system = False
            if file_system_label is not None and "EFI" in str(file_system_label).upper():
                is_system = True
            if isinstance(file_system, str) and "FAT" in file_system.upper():
                # FAT volume — likely the ESP only when also lacking a
                # writable role; we accept it as a best-effort match.
                is_system = is_system or drive_type == "Fixed"

            if not is_system:
                continue

            if isinstance(drive_letter_value, str) and len(drive_letter_value) > 0:
                rtnval = (drive_letter_value, file_system)
                return rtnval
            rtnval = (None, file_system)
            return rtnval

        rtnval = (None, None)
        return rtnval

    def _parse_ls_la(
        self,
        *,
        text: str,
        base_path: str,
    ) -> list[UefiEspFileInfo]:
        rtnval: list[UefiEspFileInfo] = []
        for raw_line in text.splitlines():
            line = raw_line.rstrip()
            if len(line.strip()) == 0:
                continue
            if line.startswith("total "):
                continue

            parts = line.split(None, 8)
            if len(parts) < 9:
                continue

            mode = parts[0]
            size_str = parts[4]
            modified = " ".join(parts[5:8])
            name = parts[8]

            if name in (".", ".."):
                continue

            is_directory = mode.startswith("d")
            size_bytes: Optional[int]
            if size_str.isdigit():
                size_bytes = int(size_str)
            else:
                size_bytes = None

            full_path = base_path.rstrip("/") + "/" + name
            entry = UefiEspFileInfo(
                name=name,
                path=full_path,
                size_bytes=size_bytes,
                is_directory=is_directory,
                modified=modified,
            )
            rtnval.append(entry)
        return rtnval

    def _parse_get_childitem_json(
        self,
        *,
        text: str,
        base_path: str,
    ) -> list[UefiEspFileInfo]:
        rtnval: list[UefiEspFileInfo] = []
        if text is None or len(text.strip()) == 0:
            return rtnval

        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            return rtnval

        if isinstance(data, dict):
            entries = [data]
        elif isinstance(data, list):
            entries = data
        else:
            return rtnval

        for entry in entries:
            if not isinstance(entry, dict):
                continue
            name = entry.get("Name")
            if name is None:
                continue
            full_path = entry.get("FullName") or (
                base_path.rstrip("\\/") + "\\" + str(name)
            )
            mode = entry.get("Mode") or entry.get("Attributes") or ""
            mode_str = str(mode)
            is_directory = "d" in mode_str.lower() or "directory" in mode_str.lower()
            raw_size = entry.get("Length")
            size_bytes: Optional[int]
            if isinstance(raw_size, int):
                size_bytes = raw_size
            else:
                size_bytes = None
            modified = entry.get("LastWriteTime")
            modified_str: Optional[str]
            if modified is None:
                modified_str = None
            else:
                modified_str = str(modified)

            record = UefiEspFileInfo(
                name=str(name),
                path=str(full_path),
                size_bytes=size_bytes,
                is_directory=is_directory,
                modified=modified_str,
            )
            rtnval.append(record)
        return rtnval
