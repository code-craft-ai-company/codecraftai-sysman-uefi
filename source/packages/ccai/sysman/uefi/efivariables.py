"""
    UEFI EFI-variables feature.

    Implements the cross-OS efi-variables contract for raw NVRAM access on
    whichever host the manager runs on.  Dispatches to host-specific
    user-space tooling:

        * Linux   -> ``efivar`` (with ``chattr -i`` clearance for the
                     efivars-immutable flag) and the
                     ``/sys/firmware/efi/efivars`` filesystem
        * Darwin  -> ``nvram``
        * Windows -> ``GetFirmwareEnvironmentVariableExW`` /
                     ``SetFirmwareEnvironmentVariableExW`` through a
                     P/Invoke wrapper this module compiles with
                     PowerShell ``Add-Type`` (MYT-642)

    Per-host-OS dispatch:
        :class:`UefiVariableManager` records the running host OS once at
        construction time (via :func:`detect_host_os`) and routes every
        verb through ``_dispatch_<linux|darwin|windows>_<verb>`` private
        methods.

    Namespace registry:
        Friendly aliases (``EFI_GLOBAL_VARIABLE``,
        ``EFI_IMAGE_SECURITY_DATABASE_GUID``, ``Apple``, ``Common``)
        normalise to canonical lower-cased GUID strings; aliases reserved
        on a host OS raise :class:`UefiVariableNamespaceError` without
        invoking any command.

    Elevation policy:
        Writes pass ``elevated=True`` when ``config.elevated`` is True;
        reads never elevate.  On Windows even a read needs
        ``SeSystemEnvironmentPrivilege``, which only an elevated process
        holds, so the session the runner uses must itself be elevated;
        ``list_variables`` is not supported on Windows (no documented
        enumeration API).
"""

import base64
import binascii
import json
import os

from dataclasses import dataclass
from typing import Optional

from ccai.interfaces.icommandrunner import ICommandRunner

from ccai.protocols.uefi.uefiguids import (
    EFI_GLOBAL_VARIABLE_GUID,
    EFI_IMAGE_SECURITY_DATABASE_GUID,
)
from ccai.protocols.uefi.uefivariables import UefiVariableAttributes

from ccai.sysman.common.featurebase import (
    ActionStatus,
    BaseFeatureManager,
    FeatureActionResult,
    FeatureConfig,
    HOST_OS_DARWIN,
    HOST_OS_LINUX,
    HOST_OS_WINDOWS,
)


_DEFAULT_EFIVAR = "efivar"
_DEFAULT_NVRAM = "nvram"
_DEFAULT_POWERSHELL = "powershell"
_DEFAULT_CHATTR = "chattr"
_DEFAULT_EFIVARS_DIR = "/sys/firmware/efi/efivars"
_DEFAULT_SH = "sh"
_DEFAULT_BASE64 = "base64"
_DEFAULT_RM = "rm"


# MYT-193: 'efivar -w' writes the contents of the file named by '-f'
# (efivar src/efivar.c: 'case ACTION_WRITE | ACTION_PRINT:
# prepare_data(datafile, ...)'; it never reads stdin) and the attributes
# are '-A' (parsed with strtoul(optarg, NULL, 0); '-a' is --append).  The
# runner's stdin is text, so the value travels as base64 and is decoded
# on the host into a private (umask 077, mktemp) file that is removed
# afterwards whatever the outcome.  Arguments: $1 efivar, $2 <guid>-<name>,
# $3 attributes, $4 base64.
_SH_EFIVAR_WRITE_STAGED_FILE = (
    "umask 077\n"
    "staged=$(mktemp) || exit 1\n"
    "\"$4\" --decode > \"$staged\"\n"
    "rc=$?\n"
    "if [ \"$rc\" -eq 0 ]; then\n"
    "    \"$1\" -n \"$2\" -w -A \"$3\" -f \"$staged\"\n"
    "    rc=$?\n"
    "fi\n"
    "rm -f \"$staged\"\n"
    "exit \"$rc\"\n"
)


# ----------------------------------------------------------------------
# Attribute bit constants
#
# The bit positions are fixed by UEFI Specification 8.2 and are owned by
# 'codecraftai-protocol-uefi'.  These module-level names are kept as
# aliases onto that enumeration so importers of this module have a stable
# surface.  UefiVariableAttributes is an IntFlag, so the aliases still
# combine with '|' and still compare equal to the raw bit values.
# ----------------------------------------------------------------------


NON_VOLATILE                          = UefiVariableAttributes.NON_VOLATILE
BOOTSERVICE_ACCESS                    = UefiVariableAttributes.BOOTSERVICE_ACCESS
RUNTIME_ACCESS                        = UefiVariableAttributes.RUNTIME_ACCESS
HARDWARE_ERROR_RECORD                 = UefiVariableAttributes.HARDWARE_ERROR_RECORD
AUTHENTICATED_WRITE_ACCESS            = UefiVariableAttributes.AUTHENTICATED_WRITE_ACCESS
TIME_BASED_AUTHENTICATED_WRITE_ACCESS = UefiVariableAttributes.TIME_BASED_AUTHENTICATED_WRITE_ACCESS
APPEND_WRITE                          = UefiVariableAttributes.APPEND_WRITE

DEFAULT_ATTRIBUTES = NON_VOLATILE | BOOTSERVICE_ACCESS | RUNTIME_ACCESS  # 0x07


_ATTRIBUTE_NAME_TO_BIT = {
    "non-volatile":                          NON_VOLATILE,
    "boot service access":                   BOOTSERVICE_ACCESS,
    "runtime service access":                RUNTIME_ACCESS,
    "hardware error record":                 HARDWARE_ERROR_RECORD,
    "authenticated write access":            AUTHENTICATED_WRITE_ACCESS,
    "time based authenticated write access": TIME_BASED_AUTHENTICATED_WRITE_ACCESS,
    # MYT-876: this is the spelling 'efivar --print' really emits
    # ("Time-Based Authenticated Write Access", efivar src/efivar.c
    # attribute_names[]).  The un-hyphenated key above is kept for callers
    # and fixtures that already rely on it.
    "time-based authenticated write access": TIME_BASED_AUTHENTICATED_WRITE_ACCESS,
    "append write":                          APPEND_WRITE,
}


# ----------------------------------------------------------------------
# Namespace registry
# ----------------------------------------------------------------------


_GUID_LENGTH = 36

# Rendered to str because every dispatch path formats the GUID into an
# argv for 'efivar' / 'nvram' / PowerShell.  The canonical uuid.UUID
# values live in ccai.protocols.uefi.uefiguids.
_NAMESPACE_ALIAS_TO_GUID = {
    "EFI_GLOBAL_VARIABLE":              str(EFI_GLOBAL_VARIABLE_GUID),
    "EFI_IMAGE_SECURITY_DATABASE_GUID": str(EFI_IMAGE_SECURITY_DATABASE_GUID),
}

# Aliases that are valid only on a specific host OS.  The host whose
# tooling owns the alias is the only one that may dispatch with it.
_HOST_OS_OWNED_ALIASES = {
    "Apple":  HOST_OS_DARWIN,
    "Common": HOST_OS_DARWIN,
}


UefiVariableActionStatus = ActionStatus


# ----------------------------------------------------------------------
# Data models
# ----------------------------------------------------------------------


@dataclass
class UefiVariableManagerConfig(FeatureConfig):
    """
        Configuration for :class:`UefiVariableManager`.

        :param override_host_os: Test-time override.
        :param efivar_path: Path to ``efivar`` (Linux).
        :param nvram_path: Path to ``nvram`` (macOS).
        :param powershell_path: Path to PowerShell (Windows).
        :param chattr_path: Path to ``chattr`` (Linux immutable-flag
                            handling).
        :param efivars_dir: Path to the Linux efivars filesystem (used
                            for the ``chattr`` and ``rm`` argv).
        :param sh_path: Path to ``sh`` (Linux; runs the staged-file
                        ``efivar -w`` step).
        :param base64_path: Path to ``base64`` (Linux; decodes the value
                            into the staged file).
        :param rm_path: Path to ``rm`` (Linux; deletes a variable by
                        removing its efivarfs file).
    """
    override_host_os: Optional[str] = None
    efivar_path: str = _DEFAULT_EFIVAR
    nvram_path: str = _DEFAULT_NVRAM
    powershell_path: str = _DEFAULT_POWERSHELL
    chattr_path: str = _DEFAULT_CHATTR
    efivars_dir: str = _DEFAULT_EFIVARS_DIR
    sh_path: str = _DEFAULT_SH
    base64_path: str = _DEFAULT_BASE64
    rm_path: str = _DEFAULT_RM


@dataclass
class UefiVariable:
    """
        A read EFI NVRAM variable with raw bytes and attribute bitmap.

        :param name: Variable name.
        :param namespace: GUID-form namespace (lower-cased).
        :param value: Raw value bytes; ``None`` when only metadata is
                      available (e.g., from an enumeration call).
        :param attributes: Attribute bitmap; ``None`` when not surfaced.
        :param value_hex: Hex-encoded string form of the value when
                          present, for convenient comparison.
    """
    name: str
    namespace: str
    value: Optional[bytes] = None
    attributes: Optional[int] = None
    value_hex: Optional[str] = None


@dataclass
class UefiVariableInfo:
    """
        Listing-shape variant of :class:`UefiVariable` returned from
        ``list_variables``.  The shape matches :class:`UefiVariable` so
        callers can interchange them transparently.
    """
    name: str
    namespace: str
    value: Optional[bytes] = None
    attributes: Optional[int] = None
    value_hex: Optional[str] = None


@dataclass
class UefiVariableActionResult(FeatureActionResult):
    """
        Outcome of a variable write.

        :param name: The variable name targeted.
        :param namespace: The variable namespace targeted (GUID form).
        :param host_os: The host OS the action dispatched to.
    """
    name: Optional[str] = None
    namespace: Optional[str] = None
    host_os: Optional[str] = None


class UefiVariableQueryError(Exception):
    """
        Raised when a variable enumeration or read fails (other than a
        simple "variable does not exist").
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

        err_msg_lines = ["UEFI variable query failed."]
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


class UefiVariableNotFoundError(UefiVariableQueryError):
    """
        Raised by ``get_variable`` when the variable does not exist.
    """


class UefiVariableNamespaceError(ValueError):
    """
        Raised when a namespace is rejected by the current host OS.
    """


# ----------------------------------------------------------------------
# Namespace helpers
# ----------------------------------------------------------------------


def _looks_like_guid(value: str) -> bool:
    """
        Return ``True`` when ``value`` is a GUID-shape string.

        :param value: Candidate string.

        :returns: ``True`` when the string is 36 chars long with hyphens
                  in the canonical positions and only hex characters
                  elsewhere.
    """
    if len(value) != _GUID_LENGTH:
        rtnval = False
        return rtnval

    expected_hyphens = (8, 13, 18, 23)
    for pos in expected_hyphens:
        if value[pos] != "-":
            rtnval = False
            return rtnval

    for idx, ch in enumerate(value):
        if idx in expected_hyphens:
            continue
        if ch not in "0123456789abcdefABCDEF":
            rtnval = False
            return rtnval

    rtnval = True
    return rtnval


# Every character the PowerShell tokenizer accepts as a single quote
# (ASCII apostrophe plus the four typographic forms).  Each one ends a
# single-quoted literal unless it is doubled.
_POWERSHELL_SINGLE_QUOTE_CHARS = "'\u2018\u2019\u201a\u201b"


def _ps_escape_single_quoted(*, value: str) -> str:
    """
        Escape a string for inclusion inside a PowerShell single-quoted
        literal, so it cannot end the literal and run as script (MYT-642).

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


# ----------------------------------------------------------------------
# Windows firmware-variable wrapper (MYT-642)
#
# Windows exposes UEFI variables through two Kernel32 functions, declared
# here exactly as Microsoft documents them (winbase.h, Kernel32.dll,
# Windows 8 / Server 2012 and later):
#
#   DWORD GetFirmwareEnvironmentVariableExW(LPCWSTR lpName, LPCWSTR lpGuid,
#       PVOID pBuffer, DWORD nSize, PDWORD pdwAttribubutes);
#     https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-getfirmwareenvironmentvariableexw
#     Returns the number of bytes stored, or 0 on failure (GetLastError).
#
#   BOOL SetFirmwareEnvironmentVariableExW(LPCWSTR lpName, LPCWSTR lpGuid,
#       PVOID pValue, DWORD nSize, DWORD dwAttributes);
#     https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-setfirmwareenvironmentvariableexw
#     "setting [nSize] to zero will result in the deletion of this variable"
#     unless an append / authenticated-write attribute is set.
#
# lpGuid must be "{xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx}".  Both functions
# require the SE_SYSTEM_ENVIRONMENT_NAME privilege
# ("SeSystemEnvironmentPrivilege"), which an elevated Administrator token
# holds but has disabled, so the wrapper enables it with
# OpenProcessToken / LookupPrivilegeValueW / AdjustTokenPrivileges first
# and reports ERROR_NOT_ALL_ASSIGNED (not held) as an error.
#
# NOT RUN ON WINDOWS: the package's gate runs the command builders against
# a mock runner only; this wrapper needs a run on a UEFI Windows host from
# an elevated (SeSystemEnvironmentPrivilege) session to be confirmed.
# ----------------------------------------------------------------------


_WINDOWS_FIRMWARE_WRAPPER_CSHARP = """
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;

public class CcaiFirmwareVariable
{
    public uint Attributes;
    public byte[] Value;
}

public static class CcaiUefiFirmware
{
    private const uint TOKEN_ADJUST_PRIVILEGES = 0x0020;
    private const uint TOKEN_QUERY = 0x0008;
    private const uint SE_PRIVILEGE_ENABLED = 0x00000002;
    private const int ERROR_INSUFFICIENT_BUFFER = 122;
    private const int ERROR_ENVVAR_NOT_FOUND = 203;
    private const int ERROR_NOT_ALL_ASSIGNED = 1300;
    private const uint MAX_VALUE_SIZE = 1024 * 1024;

    [StructLayout(LayoutKind.Sequential)]
    private struct LUID
    {
        public uint LowPart;
        public int HighPart;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct TOKEN_PRIVILEGES
    {
        public uint PrivilegeCount;
        public LUID Luid;
        public uint Attributes;
    }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true, ExactSpelling = true)]
    private static extern uint GetFirmwareEnvironmentVariableExW(
        string lpName, string lpGuid, byte[] pBuffer, uint nSize, out uint pdwAttribubutes);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true, ExactSpelling = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool SetFirmwareEnvironmentVariableExW(
        string lpName, string lpGuid, byte[] pValue, uint nSize, uint dwAttributes);

    [DllImport("kernel32.dll")]
    private static extern IntPtr GetCurrentProcess();

    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool CloseHandle(IntPtr hObject);

    [DllImport("advapi32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool OpenProcessToken(IntPtr ProcessHandle, uint DesiredAccess, out IntPtr TokenHandle);

    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true, ExactSpelling = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool LookupPrivilegeValueW(string lpSystemName, string lpName, out LUID lpLuid);

    [DllImport("advapi32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool AdjustTokenPrivileges(IntPtr TokenHandle, [MarshalAs(UnmanagedType.Bool)] bool DisableAllPrivileges,
        ref TOKEN_PRIVILEGES NewState, uint BufferLength, IntPtr PreviousState, IntPtr ReturnLength);

    private static void EnableSystemEnvironmentPrivilege()
    {
        IntPtr token;
        if (!OpenProcessToken(GetCurrentProcess(), TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY, out token))
        {
            throw new Win32Exception(Marshal.GetLastWin32Error(), "OpenProcessToken failed");
        }
        try
        {
            LUID luid;
            if (!LookupPrivilegeValueW(null, "SeSystemEnvironmentPrivilege", out luid))
            {
                throw new Win32Exception(Marshal.GetLastWin32Error(), "LookupPrivilegeValueW(SeSystemEnvironmentPrivilege) failed");
            }
            TOKEN_PRIVILEGES privileges = new TOKEN_PRIVILEGES();
            privileges.PrivilegeCount = 1;
            privileges.Luid = luid;
            privileges.Attributes = SE_PRIVILEGE_ENABLED;
            if (!AdjustTokenPrivileges(token, false, ref privileges, 0, IntPtr.Zero, IntPtr.Zero))
            {
                throw new Win32Exception(Marshal.GetLastWin32Error(), "AdjustTokenPrivileges failed");
            }
            int error = Marshal.GetLastWin32Error();
            if (error == ERROR_NOT_ALL_ASSIGNED)
            {
                throw new Win32Exception(error, "SeSystemEnvironmentPrivilege is not held by this process; run elevated as Administrator");
            }
        }
        finally
        {
            CloseHandle(token);
        }
    }

    public static CcaiFirmwareVariable GetVariable(string name, string guid)
    {
        EnableSystemEnvironmentPrivilege();
        uint size = 1024;
        while (true)
        {
            byte[] buffer = new byte[size];
            uint attributes;
            uint length = GetFirmwareEnvironmentVariableExW(name, guid, buffer, size, out attributes);
            if (length != 0)
            {
                Array.Resize(ref buffer, (int)length);
                CcaiFirmwareVariable variable = new CcaiFirmwareVariable();
                variable.Attributes = attributes;
                variable.Value = buffer;
                return variable;
            }
            int error = Marshal.GetLastWin32Error();
            if (error == ERROR_INSUFFICIENT_BUFFER && size < MAX_VALUE_SIZE)
            {
                size = size * 2;
                continue;
            }
            if (error == ERROR_ENVVAR_NOT_FOUND)
            {
                throw new Win32Exception(error, "firmware variable not found: " + name + " " + guid);
            }
            throw new Win32Exception(error, "GetFirmwareEnvironmentVariableExW failed for " + name + " " + guid);
        }
    }

    public static void SetVariable(string name, string guid, byte[] value, uint attributes)
    {
        if (value == null || value.Length == 0)
        {
            throw new ArgumentException("an empty value would delete the variable; use DeleteVariable");
        }
        EnableSystemEnvironmentPrivilege();
        if (!SetFirmwareEnvironmentVariableExW(name, guid, value, (uint)value.Length, attributes))
        {
            throw new Win32Exception(Marshal.GetLastWin32Error(), "SetFirmwareEnvironmentVariableExW failed for " + name + " " + guid);
        }
    }

    public static void DeleteVariable(string name, string guid)
    {
        EnableSystemEnvironmentPrivilege();
        if (!SetFirmwareEnvironmentVariableExW(name, guid, null, 0, 0))
        {
            int error = Marshal.GetLastWin32Error();
            if (error == ERROR_ENVVAR_NOT_FOUND)
            {
                throw new Win32Exception(error, "firmware variable not found: " + name + " " + guid);
            }
            throw new Win32Exception(error, "SetFirmwareEnvironmentVariableExW (delete) failed for " + name + " " + guid);
        }
    }
}
"""


def _build_windows_firmware_script(*, operation: str) -> str:
    """
        Build the PowerShell script that compiles the firmware-variable
        wrapper with ``Add-Type`` and runs one operation on it.  A failure
        is written to stderr and ends the script with exit status 1.

        :param operation: PowerShell statements that use
                          ``[CcaiUefiFirmware]``.  Every caller-supplied
                          string in it must already be escaped for a
                          single-quoted literal.

        :returns: The script text.
    """
    lines = [
        "$ErrorActionPreference = 'Stop'",
        "try {",
        "Add-Type -TypeDefinition @'",
        _WINDOWS_FIRMWARE_WRAPPER_CSHARP.strip("\n"),
        "'@",
        operation,
        "} catch {",
        "    [Console]::Error.WriteLine($_.Exception.Message)",
        "    exit 1",
        "}",
    ]
    rtnval = "\n".join(lines)
    return rtnval


def _windows_guid_literal(*, namespace: str) -> str:
    """
        The ``lpGuid`` form the firmware functions require:
        ``{xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx}``.
    """
    rtnval = "{" + namespace + "}"
    return rtnval


def normalise_namespace(host_os: str, namespace: str) -> str:
    """
        Normalise a namespace identifier to its canonical lower-cased
        GUID form, applying host-OS aliasing rules.

        :param host_os: Lower-cased host OS key.
        :param namespace: Raw namespace value passed by the coordinator.

        :returns: A lower-cased GUID string, or — for host-OS-owned
                  aliases on the owning host (``"Apple"`` /
                  ``"Common"`` on Darwin) — the alias itself unchanged.
        :raises UefiVariableNamespaceError: When the alias is reserved
                                            on a host OS other than the
                                            one that owns it.
        :raises ValueError: When the namespace is neither a known alias
                            nor a GUID-shape string.
    """
    if namespace is None or len(namespace) == 0:
        err_msg = "namespace must be a non-empty string"
        raise ValueError(err_msg)

    if namespace in _NAMESPACE_ALIAS_TO_GUID:
        rtnval = _NAMESPACE_ALIAS_TO_GUID[namespace]
        return rtnval

    if namespace in _HOST_OS_OWNED_ALIASES:
        owning = _HOST_OS_OWNED_ALIASES[namespace]
        if host_os != owning:
            err_msg_lines = [
                "Namespace alias is reserved on this host OS.",
            ]
            err_msg_lines.append("    NAMESPACE: {}".format(namespace))
            err_msg_lines.append("    OWNING_HOST_OS: {}".format(owning))
            err_msg_lines.append("    DISPATCHED_HOST_OS: {}".format(host_os))
            err_msg = os.linesep.join(err_msg_lines)
            raise UefiVariableNamespaceError(err_msg)
        rtnval = namespace
        return rtnval

    if _looks_like_guid(value=namespace):
        rtnval = namespace.lower()
        return rtnval

    accepted_aliases = sorted(_NAMESPACE_ALIAS_TO_GUID.keys()) + sorted(
        _HOST_OS_OWNED_ALIASES.keys(),
    )
    err_msg_lines = [
        "namespace is neither a recognised alias nor a GUID-shape string.",
    ]
    err_msg_lines.append("    PROVIDED: {!r}".format(namespace))
    err_msg_lines.append("    ACCEPTED_ALIASES: {}".format(accepted_aliases))
    err_msg = os.linesep.join(err_msg_lines)
    raise ValueError(err_msg)


# ----------------------------------------------------------------------
# Manager
# ----------------------------------------------------------------------


class UefiVariableManager(BaseFeatureManager):
    """
        Per-host-OS EFI NVRAM variable manager.  Reads and writes flow
        through host-OS-specific dispatch helpers; Linux writes wrap
        the ``efivar`` command in a ``chattr -i`` / ``chattr +i`` dance
        to handle the efivars-immutable flag.
    """

    result_class = UefiVariableActionResult
    status_class = UefiVariableActionStatus
    feature_name = "efi-variables"

    def __init__(
        self,
        runner: ICommandRunner,
        config: Optional[UefiVariableManagerConfig] = None,
    ) -> None:
        if config is None:
            config = UefiVariableManagerConfig()
        super().__init__(runner=runner, config=config)
        self._typed_config: UefiVariableManagerConfig = config
        return

    @property
    def typed_config(self) -> UefiVariableManagerConfig:
        """
            The active :class:`UefiVariableManagerConfig`.
        """
        return self._typed_config

    # ------------------------------------------------------------------
    # Read verbs
    # ------------------------------------------------------------------

    def get_variable(
        self,
        name: str,
        namespace: str,
    ) -> UefiVariable:
        """
            Read a single variable's bytes and attributes.

            :param name: Variable name.
            :param namespace: GUID or alias.

            :returns: A :class:`UefiVariable`.
            :raises UefiVariableNotFoundError: When the variable does
                                               not exist on the host.
            :raises UefiVariableQueryError: When the underlying tool
                                            fails for another reason.
            :raises UefiVariableNamespaceError: When the namespace is
                                                reserved on this host
                                                OS.
        """
        normalised = normalise_namespace(host_os=self._host_os, namespace=namespace)

        if self._host_os == HOST_OS_LINUX:
            rtnval = self._dispatch_linux_get_variable(
                name=name, namespace=normalised,
            )
        elif self._host_os == HOST_OS_DARWIN:
            rtnval = self._dispatch_darwin_get_variable(
                name=name, namespace=normalised,
            )
        elif self._host_os == HOST_OS_WINDOWS:
            rtnval = self._dispatch_windows_get_variable(
                name=name, namespace=normalised,
            )
        else:
            err_msg = "Unsupported host OS for get_variable: {}".format(
                self._host_os,
            )
            raise UefiVariableQueryError(message=err_msg)
        return rtnval

    def list_variables(
        self,
        namespace: Optional[str] = None,
    ) -> list[UefiVariableInfo]:
        """
            Enumerate variables, optionally filtered by namespace.

            :param namespace: Optional GUID or alias to filter on.

            :returns: One :class:`UefiVariableInfo` per matching
                      variable.
            :raises UefiVariableQueryError: When the underlying tool
                                            fails.
        """
        if namespace is None:
            normalised: Optional[str] = None
        else:
            normalised = normalise_namespace(
                host_os=self._host_os, namespace=namespace,
            )

        if self._host_os == HOST_OS_LINUX:
            all_entries = self._dispatch_linux_list_variables()
        elif self._host_os == HOST_OS_DARWIN:
            all_entries = self._dispatch_darwin_list_variables()
        elif self._host_os == HOST_OS_WINDOWS:
            all_entries = self._dispatch_windows_list_variables()
        else:
            err_msg = "Unsupported host OS for list_variables: {}".format(
                self._host_os,
            )
            raise UefiVariableQueryError(message=err_msg)

        if normalised is None:
            rtnval = all_entries
        else:
            rtnval = [e for e in all_entries if e.namespace == normalised]
        return rtnval

    # ------------------------------------------------------------------
    # Write verbs
    # ------------------------------------------------------------------

    def set_variable(
        self,
        name: str,
        value: bytes,
        namespace: str,
        attributes: Optional[int] = None,
    ) -> UefiVariableActionResult:
        """
            Write a variable's value bytes (and optionally attribute
            bitmap).

            Idempotency: when the current value bytes and attributes
            equal the requested ones, returns ``SKIPPED``.

            :param name: Variable name.
            :param value: Raw value bytes.
            :param namespace: GUID or alias.
            :param attributes: Attribute bitmap; when ``None`` the
                               existing variable's bitmap is preserved
                               (or :data:`DEFAULT_ATTRIBUTES` is used
                               for a new variable).

            :returns: The :class:`UefiVariableActionResult`.
        """
        try:
            normalised = normalise_namespace(
                host_os=self._host_os, namespace=namespace,
            )
        except UefiVariableNamespaceError as exc:
            rtnval = self._wrap_result(
                status=self.status_class.FAILED,
                detail=str(exc),
                command=None,
                stderr="namespace_rejected_on_host_os_{}".format(self._host_os),
                name=name,
                namespace=namespace,
                host_os=self._host_os,
            )
            return rtnval

        if self._config.dry_run:
            command = self._build_dry_run_set_command(
                name=name,
                value=value,
                namespace=normalised,
                attributes=attributes,
            )
            dry_result = self._wrap_result(
                status=self.status_class.DRY_RUN,
                detail=name,
                command=command,
                name=name,
                namespace=normalised,
                host_os=self._host_os,
            )
            return dry_result

        # Idempotency probe + attribute preservation.
        existing = self._safe_get_variable(name=name, namespace=normalised)
        if existing is not None:
            current_value = existing.value or b""
            current_attrs = existing.attributes
            same_value = current_value == value
            if attributes is None:
                same_attrs = True
            else:
                same_attrs = current_attrs == attributes
            if same_value and same_attrs:
                skipped = self._wrap_result(
                    status=self.status_class.SKIPPED,
                    detail="value and attributes already match",
                    command=None,
                    name=name,
                    namespace=normalised,
                    host_os=self._host_os,
                )
                return skipped

        if attributes is None:
            if existing is not None and existing.attributes is not None:
                effective_attrs = existing.attributes
            elif existing is None and self._safe_probe_failed:
                # The probe raised something other than "not found".  Fail
                # closed rather than silently using the default bitmap.
                failed = self._wrap_result(
                    status=self.status_class.FAILED,
                    detail="attribute preservation read failed",
                    command=None,
                    stderr="attribute_preservation_read_failed",
                    name=name,
                    namespace=normalised,
                    host_os=self._host_os,
                )
                return failed
            else:
                effective_attrs = DEFAULT_ATTRIBUTES
        else:
            effective_attrs = attributes

        if self._host_os == HOST_OS_LINUX:
            rtnval = self._dispatch_linux_set_variable(
                name=name,
                value=value,
                namespace=normalised,
                attributes=effective_attrs,
                variable_exists=existing is not None,
            )
        elif self._host_os == HOST_OS_DARWIN:
            rtnval = self._dispatch_darwin_set_variable(
                name=name,
                value=value,
                namespace=normalised,
                attributes=effective_attrs,
            )
        elif self._host_os == HOST_OS_WINDOWS:
            rtnval = self._dispatch_windows_set_variable(
                name=name,
                value=value,
                namespace=normalised,
                attributes=effective_attrs,
            )
        else:
            rtnval = self._build_failed_unsupported(
                verb="set_variable",
                host_os=self._host_os,
                name=name,
                namespace=normalised,
                host_os_field=self._host_os,
            )
        return rtnval

    def delete_variable(
        self,
        name: str,
        namespace: str,
    ) -> UefiVariableActionResult:
        """
            Delete a variable.

            Idempotency: when the variable does not exist, returns
            ``SKIPPED``.

            :param name: Variable name.
            :param namespace: GUID or alias.

            :returns: The :class:`UefiVariableActionResult`.
        """
        try:
            normalised = normalise_namespace(
                host_os=self._host_os, namespace=namespace,
            )
        except UefiVariableNamespaceError as exc:
            rtnval = self._wrap_result(
                status=self.status_class.FAILED,
                detail=str(exc),
                command=None,
                stderr="namespace_rejected_on_host_os_{}".format(self._host_os),
                name=name,
                namespace=namespace,
                host_os=self._host_os,
            )
            return rtnval

        if self._config.dry_run:
            command = self._build_dry_run_delete_command(
                name=name, namespace=normalised,
            )
            rtnval = self._wrap_result(
                status=self.status_class.DRY_RUN,
                detail=name,
                command=command,
                name=name,
                namespace=normalised,
                host_os=self._host_os,
            )
            return rtnval

        existing = self._safe_get_variable(name=name, namespace=normalised)
        if existing is None and not self._safe_probe_failed:
            # ``not found`` short-circuits to SKIPPED.
            skipped = self._wrap_result(
                status=self.status_class.SKIPPED,
                detail="variable does not exist",
                command=None,
                name=name,
                namespace=normalised,
                host_os=self._host_os,
            )
            return skipped

        if self._host_os == HOST_OS_LINUX:
            rtnval = self._dispatch_linux_delete_variable(
                name=name, namespace=normalised,
            )
        elif self._host_os == HOST_OS_DARWIN:
            rtnval = self._dispatch_darwin_delete_variable(
                name=name, namespace=normalised,
            )
        elif self._host_os == HOST_OS_WINDOWS:
            rtnval = self._dispatch_windows_delete_variable(
                name=name, namespace=normalised,
            )
        else:
            rtnval = self._build_failed_unsupported(
                verb="delete_variable",
                host_os=self._host_os,
                name=name,
                namespace=normalised,
                host_os_field=self._host_os,
            )
        return rtnval

    # ------------------------------------------------------------------
    # Linux dispatch
    # ------------------------------------------------------------------

    def _dispatch_linux_get_variable(
        self,
        *,
        name: str,
        namespace: str,
    ) -> UefiVariable:
        ns_name = "{}-{}".format(namespace, name)
        command = [self._typed_config.efivar_path, "-n", ns_name, "-p"]
        run_result = self._runner.run(list(command), elevated=False)
        if run_result.exit_code != 0:
            stderr_text = (run_result.stderr or "").lower()
            if "no such" in stderr_text or "not found" in stderr_text:
                raise UefiVariableNotFoundError(
                    command=command,
                    exit_code=run_result.exit_code,
                    stderr=run_result.stderr,
                    message="variable not found: {}".format(ns_name),
                )
            raise UefiVariableQueryError(
                command=command,
                exit_code=run_result.exit_code,
                stderr=run_result.stderr,
            )

        rtnval = self._parse_efivar_variable(
            text=run_result.stdout or "",
            name=name,
            namespace=namespace,
        )
        return rtnval

    def _dispatch_linux_list_variables(self) -> list[UefiVariableInfo]:
        command = [self._typed_config.efivar_path, "-l"]
        run_result = self._runner.run(list(command), elevated=False)
        if run_result.exit_code != 0:
            raise UefiVariableQueryError(
                command=command,
                exit_code=run_result.exit_code,
                stderr=run_result.stderr,
            )

        rtnval = self._parse_efivar_l(text=run_result.stdout or "")
        return rtnval

    def _dispatch_linux_set_variable(
        self,
        *,
        name: str,
        value: bytes,
        namespace: str,
        attributes: int,
        variable_exists: bool = True,
    ) -> UefiVariableActionResult:
        """
            Write a variable with ``efivar -n <guid>-<name> -w -A <attrs>
            -f <file>`` from a private staged file (MYT-193).

            :param name: Variable name.
            :param value: Raw value bytes.
            :param namespace: GUID-form namespace.
            :param attributes: Attribute bitmap to write with.
            :param variable_exists: Whether the probe found the variable.
                                    A new variable has no efivarfs file
                                    yet, so there is no immutable flag to
                                    clear or restore.

            :returns: The :class:`UefiVariableActionResult`.
        """
        efivars_path = self._efivars_file_path(name=name, namespace=namespace)
        chattr_clear = [
            self._typed_config.chattr_path, "-i", efivars_path,
        ]
        chattr_set = [
            self._typed_config.chattr_path, "+i", efivars_path,
        ]
        write_command = self._build_linux_write_command(
            name=name, namespace=namespace, attributes=attributes,
        )

        # Step 1: clear immutable (only an existing variable has a file).
        immutable_cleared = False
        if variable_exists:
            clear_result = self._dispatch(
                command=chattr_clear,
                detail="clear immutable",
                operation="set_variable_chattr_clear",
                name=name,
                namespace=namespace,
                host_os=self._host_os,
            )
            immutable_cleared = clear_result.status == self.status_class.SUCCESS
            if clear_result.status not in (
                self.status_class.SUCCESS,
                self.status_class.DRY_RUN,
            ):
                # Some kernels do not require the chattr dance; surface a
                # warning by continuing only when stderr indicates the
                # immutable bit was already clear.
                stderr_text = (clear_result.stderr or "").lower()
                if "operation not supported" not in stderr_text:
                    clear_result.detail = "chattr -i preparatory step failed"
                    return clear_result

        # Step 2: efivar -w from the staged file (value as base64 on stdin).
        write_result = self._dispatch(
            command=write_command,
            detail=name,
            stdin=base64.b64encode(value).decode("ascii"),
            operation="set_variable",
            name=name,
            namespace=namespace,
            host_os=self._host_os,
        )

        # Step 3: put the immutable flag back after the write whatever its
        # outcome when step 1 removed it; a failed write keeps its own
        # failure as the reported outcome (MYT-193).  A new variable is
        # left as the kernel created it.
        restore_needed = False
        if write_result.status == self.status_class.SUCCESS and variable_exists:
            restore_needed = True
        elif write_result.status == self.status_class.FAILED and immutable_cleared:
            restore_needed = True

        if restore_needed:
            restore_result = self._dispatch(
                command=chattr_set,
                detail="restore immutable",
                operation="set_variable_chattr_set",
                name=name,
                namespace=namespace,
                host_os=self._host_os,
            )
            if restore_result.status != self.status_class.SUCCESS:
                write_result.detail = (
                    "{}; chattr +i restore step did not succeed".format(
                        write_result.detail or name,
                    )
                )

        return write_result

    def _efivars_file_path(self, *, name: str, namespace: str) -> str:
        """
            The efivarfs file of a variable: ``<efivars_dir>/<name>-<guid>``.
        """
        rtnval = "{}/{}-{}".format(
            self._typed_config.efivars_dir, name, namespace,
        )
        return rtnval

    def _build_linux_write_command(
        self,
        *,
        name: str,
        namespace: str,
        attributes: int,
    ) -> list[str]:
        """
            Build the Linux argv that stages the base64 value from stdin in
            a private temp file and runs ``efivar -n <guid>-<name> -w -A
            <attributes> -f <file>`` on it (MYT-193).

            :param name: Variable name.
            :param namespace: GUID-form namespace.
            :param attributes: Attribute bitmap (decimal on argv).

            :returns: The argv list.
        """
        ns_name = "{}-{}".format(namespace, name)
        rtnval = [
            self._typed_config.sh_path,
            "-c",
            _SH_EFIVAR_WRITE_STAGED_FILE,
            self._typed_config.sh_path,
            self._typed_config.efivar_path,
            ns_name,
            str(int(attributes)),
            self._typed_config.base64_path,
        ]
        return rtnval

    def _dispatch_linux_delete_variable(
        self,
        *,
        name: str,
        namespace: str,
    ) -> UefiVariableActionResult:
        efivars_path = self._efivars_file_path(name=name, namespace=namespace)
        chattr_clear = [
            self._typed_config.chattr_path, "-i", efivars_path,
        ]
        chattr_set = [
            self._typed_config.chattr_path, "+i", efivars_path,
        ]
        # MYT-193: efivar has no delete option ('-D' is --dmpstore).  A
        # variable is deleted by removing its efivarfs file once its
        # immutable flag is cleared (kernel efivarfs documentation:
        # "Variables can be created, deleted and modified with the
        # efivarfs filesystem"; non-standard variables are immutable files
        # and "chattr -i" allows the removal).
        delete_command = [self._typed_config.rm_path, efivars_path]

        clear_result = self._dispatch(
            command=chattr_clear,
            detail="clear immutable",
            operation="delete_variable_chattr_clear",
            name=name,
            namespace=namespace,
            host_os=self._host_os,
        )
        immutable_cleared = clear_result.status == self.status_class.SUCCESS
        if clear_result.status not in (
            self.status_class.SUCCESS,
            self.status_class.DRY_RUN,
        ):
            stderr_text = (clear_result.stderr or "").lower()
            if "operation not supported" not in stderr_text:
                clear_result.detail = "chattr -i preparatory step failed"
                return clear_result

        rtnval = self._dispatch(
            command=delete_command,
            detail=name,
            operation="delete_variable",
            name=name,
            namespace=namespace,
            host_os=self._host_os,
        )

        if rtnval.status == self.status_class.FAILED and immutable_cleared:
            # MYT-193: the variable is still there, and 'chattr -i' above
            # removed its immutable flag.  Put the flag back so a failed
            # delete does not leave the variable unprotected; the delete's
            # own failure stays the reported outcome.
            restore_result = self._dispatch(
                command=chattr_set,
                detail="restore immutable",
                operation="delete_variable_chattr_set",
                name=name,
                namespace=namespace,
                host_os=self._host_os,
            )
            if restore_result.status != self.status_class.SUCCESS:
                rtnval.detail = (
                    "{}; chattr +i restore step did not succeed".format(
                        rtnval.detail or name,
                    )
                )
        return rtnval

    # ------------------------------------------------------------------
    # Darwin dispatch
    # ------------------------------------------------------------------

    def _dispatch_darwin_get_variable(
        self,
        *,
        name: str,
        namespace: str,
    ) -> UefiVariable:
        ns_name = "{}:{}".format(namespace, name)
        command = [self._typed_config.nvram_path, ns_name]
        run_result = self._runner.run(list(command), elevated=False)
        if run_result.exit_code != 0:
            stderr_text = (run_result.stderr or "").lower()
            if "not found" in stderr_text or "no such" in stderr_text:
                raise UefiVariableNotFoundError(
                    command=command,
                    exit_code=run_result.exit_code,
                    stderr=run_result.stderr,
                    message="variable not found: {}".format(ns_name),
                )
            raise UefiVariableQueryError(
                command=command,
                exit_code=run_result.exit_code,
                stderr=run_result.stderr,
            )

        rtnval = self._parse_nvram_single_variable(
            text=run_result.stdout or "",
            name=name,
            namespace=namespace,
        )
        return rtnval

    def _dispatch_darwin_list_variables(self) -> list[UefiVariableInfo]:
        command = [self._typed_config.nvram_path, "-p"]
        run_result = self._runner.run(list(command), elevated=False)
        if run_result.exit_code != 0:
            raise UefiVariableQueryError(
                command=command,
                exit_code=run_result.exit_code,
                stderr=run_result.stderr,
            )

        rtnval = self._parse_nvram_listing(text=run_result.stdout or "")
        return rtnval

    def _dispatch_darwin_set_variable(
        self,
        *,
        name: str,
        value: bytes,
        namespace: str,
        attributes: int,
    ) -> UefiVariableActionResult:
        encoded = self._encode_nvram_value(value=value)
        argument = "{}:{}={}".format(namespace, name, encoded)
        command = [self._typed_config.nvram_path, argument]

        rtnval = self._dispatch(
            command=command,
            detail=name,
            operation="set_variable",
            name=name,
            namespace=namespace,
            host_os=self._host_os,
        )
        return rtnval

    def _dispatch_darwin_delete_variable(
        self,
        *,
        name: str,
        namespace: str,
    ) -> UefiVariableActionResult:
        argument = "{}:{}".format(namespace, name)
        command = [self._typed_config.nvram_path, "-d", argument]
        rtnval = self._dispatch(
            command=command,
            detail=name,
            operation="delete_variable",
            name=name,
            namespace=namespace,
            host_os=self._host_os,
        )
        return rtnval

    # ------------------------------------------------------------------
    # Windows dispatch
    # ------------------------------------------------------------------

    def _dispatch_windows_get_variable(
        self,
        *,
        name: str,
        namespace: str,
    ) -> UefiVariable:
        command = self._build_windows_get_command(name=name, namespace=namespace)
        run_result = self._runner.run(list(command), elevated=False)
        if run_result.exit_code != 0:
            stderr_text = (run_result.stderr or "").lower()
            if "not found" in stderr_text or "does not exist" in stderr_text:
                raise UefiVariableNotFoundError(
                    command=command,
                    exit_code=run_result.exit_code,
                    stderr=run_result.stderr,
                    message="variable not found: {}/{}".format(namespace, name),
                )
            raise UefiVariableQueryError(
                command=command,
                exit_code=run_result.exit_code,
                stderr=run_result.stderr,
            )

        rtnval = self._parse_windows_firmware_variable(
            text=run_result.stdout or "",
            name=name,
            namespace=namespace,
            command=command,
        )
        return rtnval

    def _dispatch_windows_list_variables(self) -> list[UefiVariableInfo]:
        # MYT-642: GetFirmwareEnvironmentVariableEx reads one named
        # variable; Windows documents no API that enumerates firmware
        # variables, so there is nothing to call (the former
        # '[UEFI]::EnumerateVariables()' named a type nothing loads).
        err_msg = (
            "list_variables is not supported on Windows: the documented "
            "firmware-variable API (GetFirmwareEnvironmentVariableEx) reads "
            "a variable by name and namespace and cannot enumerate them; "
            "use get_variable with a known name"
        )
        raise UefiVariableQueryError(message=err_msg)

    def _dispatch_windows_set_variable(
        self,
        *,
        name: str,
        value: bytes,
        namespace: str,
        attributes: int,
    ) -> UefiVariableActionResult:
        command = self._build_windows_set_command(
            name=name, value=value, namespace=namespace, attributes=attributes,
        )
        rtnval = self._dispatch(
            command=command,
            detail=name,
            operation="set_variable",
            name=name,
            namespace=namespace,
            host_os=self._host_os,
        )
        return rtnval

    def _dispatch_windows_delete_variable(
        self,
        *,
        name: str,
        namespace: str,
    ) -> UefiVariableActionResult:
        command = self._build_windows_delete_command(name=name, namespace=namespace)
        rtnval = self._dispatch(
            command=command,
            detail=name,
            operation="delete_variable",
            name=name,
            namespace=namespace,
            host_os=self._host_os,
        )
        return rtnval

    def _build_windows_command(self, *, operation: str) -> list[str]:
        """
            Build the PowerShell argv for one wrapper operation.  The script
            goes through ``-EncodedCommand`` (base64 of the UTF-16LE text),
            so the C# source's quotes need no command-line escaping on any
            runner.

            :param operation: PowerShell statements using
                              ``[CcaiUefiFirmware]``.

            :returns: The argv list.
        """
        script = _build_windows_firmware_script(operation=operation)
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        rtnval = [
            self._typed_config.powershell_path,
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            encoded,
        ]
        return rtnval

    def _build_windows_get_command(self, *, name: str, namespace: str) -> list[str]:
        operation = (
            "$variable = [CcaiUefiFirmware]::GetVariable('{nm}', '{ns}')\n"
            "[pscustomobject]@{{ Attributes = [uint32]$variable.Attributes; "
            "Value = [System.Convert]::ToBase64String($variable.Value) }} "
            "| ConvertTo-Json -Compress"
        ).format(
            nm=_ps_escape_single_quoted(value=name),
            ns=_ps_escape_single_quoted(value=_windows_guid_literal(namespace=namespace)),
        )
        rtnval = self._build_windows_command(operation=operation)
        return rtnval

    def _build_windows_set_command(
        self,
        *,
        name: str,
        value: bytes,
        namespace: str,
        attributes: int,
    ) -> list[str]:
        operation = (
            "[CcaiUefiFirmware]::SetVariable('{nm}', '{ns}', "
            "[System.Convert]::FromBase64String('{value}'), [uint32]{attrs})"
        ).format(
            nm=_ps_escape_single_quoted(value=name),
            ns=_ps_escape_single_quoted(value=_windows_guid_literal(namespace=namespace)),
            value=base64.b64encode(value).decode("ascii"),
            attrs=int(attributes),
        )
        rtnval = self._build_windows_command(operation=operation)
        return rtnval

    def _build_windows_delete_command(self, *, name: str, namespace: str) -> list[str]:
        operation = "[CcaiUefiFirmware]::DeleteVariable('{nm}', '{ns}')".format(
            nm=_ps_escape_single_quoted(value=name),
            ns=_ps_escape_single_quoted(value=_windows_guid_literal(namespace=namespace)),
        )
        rtnval = self._build_windows_command(operation=operation)
        return rtnval

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _safe_get_variable(
        self,
        *,
        name: str,
        namespace: str,
    ) -> Optional[UefiVariable]:
        """
            Try to read a variable for an idempotency / preservation
            probe.  ``UefiVariableNotFoundError`` is treated as
            ``None`` and ``self._safe_probe_failed`` is set to
            ``False``.  Any other failure leaves
            ``self._safe_probe_failed=True`` so the calling write can
            decide to fail closed.
        """
        try:
            rtnval = self.get_variable(name=name, namespace=namespace)
        except UefiVariableNotFoundError:
            self._safe_probe_failed = False
            rtnval = None
            return rtnval
        except UefiVariableQueryError:
            self._safe_probe_failed = True
            rtnval = None
            return rtnval

        self._safe_probe_failed = False
        return rtnval

    @property
    def _safe_probe_failed(self) -> bool:
        rtnval = getattr(self, "_safe_probe_failed_value", False)
        return rtnval

    @_safe_probe_failed.setter
    def _safe_probe_failed(self, value: bool) -> None:
        self._safe_probe_failed_value = value
        return

    def _build_dry_run_set_command(
        self,
        *,
        name: str,
        value: bytes,
        namespace: str,
        attributes: Optional[int],
    ) -> Optional[list[str]]:
        if attributes is None:
            attrs_resolved = DEFAULT_ATTRIBUTES
        else:
            attrs_resolved = attributes

        if self._host_os == HOST_OS_LINUX:
            rtnval = self._build_linux_write_command(
                name=name, namespace=namespace, attributes=attrs_resolved,
            )
        elif self._host_os == HOST_OS_DARWIN:
            argument = "{}:{}={}".format(
                namespace, name, self._encode_nvram_value(value=value),
            )
            rtnval = [self._typed_config.nvram_path, argument]
        elif self._host_os == HOST_OS_WINDOWS:
            rtnval = self._build_windows_set_command(
                name=name, value=value, namespace=namespace,
                attributes=attrs_resolved,
            )
        else:
            rtnval = None
        return rtnval

    def _build_dry_run_delete_command(
        self,
        *,
        name: str,
        namespace: str,
    ) -> Optional[list[str]]:
        if self._host_os == HOST_OS_LINUX:
            rtnval = [
                self._typed_config.rm_path,
                self._efivars_file_path(name=name, namespace=namespace),
            ]
        elif self._host_os == HOST_OS_DARWIN:
            argument = "{}:{}".format(namespace, name)
            rtnval = [self._typed_config.nvram_path, "-d", argument]
        elif self._host_os == HOST_OS_WINDOWS:
            rtnval = self._build_windows_delete_command(
                name=name, namespace=namespace,
            )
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
    ) -> UefiVariableActionResult:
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

    def _encode_nvram_value(self, *, value: bytes) -> str:
        """
            Encode raw bytes into ``nvram``'s ``%XX`` escape form for
            assignment.  Printable ASCII passes through untouched;
            anything else is hex-escaped.
        """
        chunks: list[str] = []
        for byte in value:
            if 32 <= byte < 127 and chr(byte) not in ('=', ':', '%', ' '):
                chunks.append(chr(byte))
            else:
                chunks.append("%{:02x}".format(byte))
        rtnval = "".join(chunks)
        return rtnval

    def _decode_nvram_value(self, *, encoded: str) -> bytes:
        chunks: list[int] = []
        idx = 0
        while idx < len(encoded):
            ch = encoded[idx]
            if ch == "%" and idx + 2 < len(encoded):
                hex_byte = encoded[idx + 1: idx + 3]
                try:
                    chunks.append(int(hex_byte, 16))
                except ValueError:
                    chunks.append(ord(ch))
                    idx += 1
                    continue
                idx += 3
                continue
            chunks.append(ord(ch))
            idx += 1
        rtnval = bytes(chunks)
        return rtnval

    # ------------------------------------------------------------------
    # Parsers
    # ------------------------------------------------------------------

    def _parse_efivar_variable(
        self,
        *,
        text: str,
        name: str,
        namespace: str,
    ) -> UefiVariable:
        attributes = 0
        in_attributes = False
        in_value = False
        value_bytes: list[int] = []

        for raw_line in text.splitlines():
            stripped = raw_line.strip()
            if stripped.startswith("Attributes:"):
                in_attributes = True
                in_value = False
                continue
            if stripped.startswith("Value:"):
                in_attributes = False
                in_value = True
                continue
            if stripped.startswith("GUID:") or stripped.startswith("Name:"):
                in_attributes = False
                in_value = False
                continue

            if in_attributes:
                lowered = stripped.lower()
                bit = _ATTRIBUTE_NAME_TO_BIT.get(lowered)
                if bit is not None:
                    attributes = attributes | bit
                continue

            if in_value:
                # Hex dump format: "00000000  01 00 ...  |....|"
                # Split by '|' to drop the ASCII column, then split the
                # remaining content into hex tokens.
                head = stripped.split("|", 1)[0]
                tokens = head.split()
                # Skip the offset column (first token) when present.
                if len(tokens) > 0 and len(tokens[0]) >= 6 and all(
                    c in "0123456789abcdef" for c in tokens[0].lower()
                ):
                    tokens = tokens[1:]
                for token in tokens:
                    if len(token) == 2 and all(
                        c in "0123456789abcdefABCDEF" for c in token
                    ):
                        value_bytes.append(int(token, 16))

        value = bytes(value_bytes)
        rtnval = UefiVariable(
            name=name,
            namespace=namespace,
            value=value,
            attributes=attributes,
            value_hex=value.hex(),
        )
        return rtnval

    def _parse_efivar_l(self, *, text: str) -> list[UefiVariableInfo]:
        rtnval: list[UefiVariableInfo] = []
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if len(line) < _GUID_LENGTH + 2:
                continue
            guid_part = line[:_GUID_LENGTH]
            if not _looks_like_guid(value=guid_part):
                continue
            if line[_GUID_LENGTH] != "-":
                continue
            name = line[_GUID_LENGTH + 1:]
            entry = UefiVariableInfo(
                name=name,
                namespace=guid_part.lower(),
                value=None,
                attributes=None,
                value_hex=None,
            )
            rtnval.append(entry)
        return rtnval

    def _parse_nvram_single_variable(
        self,
        *,
        text: str,
        name: str,
        namespace: str,
    ) -> UefiVariable:
        # ``nvram <ns>:<name>`` emits "<ns>:<name>\t<value>".
        for raw_line in text.splitlines():
            line = raw_line.rstrip("\n")
            if "\t" in line:
                _ns_name, _, raw_value = line.partition("\t")
            elif "\t" not in line and len(line) > 0:
                parts = line.split(None, 1)
                if len(parts) == 2:
                    raw_value = parts[1]
                else:
                    continue
            else:
                continue

            decoded = self._decode_nvram_value(encoded=raw_value)
            rtnval = UefiVariable(
                name=name,
                namespace=namespace,
                value=decoded,
                attributes=None,
                value_hex=decoded.hex(),
            )
            return rtnval

        rtnval = UefiVariable(
            name=name,
            namespace=namespace,
            value=b"",
            attributes=None,
            value_hex="",
        )
        return rtnval

    def _parse_nvram_listing(
        self,
        *,
        text: str,
    ) -> list[UefiVariableInfo]:
        rtnval: list[UefiVariableInfo] = []
        for raw_line in text.splitlines():
            line = raw_line.rstrip("\n")
            if len(line.strip()) == 0:
                continue

            if "\t" in line:
                left, _, raw_value = line.partition("\t")
            else:
                parts = line.split(None, 1)
                if len(parts) != 2:
                    continue
                left = parts[0]
                raw_value = parts[1]

            if ":" in left:
                ns, _, nm = left.partition(":")
                namespace = ns.strip()
                name = nm.strip()
            else:
                # Bare name -> Apple's ``Common`` namespace by convention.
                namespace = "Common"
                name = left.strip()

            decoded = self._decode_nvram_value(encoded=raw_value)
            entry = UefiVariableInfo(
                name=name,
                namespace=namespace,
                value=decoded,
                attributes=None,
                value_hex=decoded.hex(),
            )
            rtnval.append(entry)
        return rtnval

    def _parse_windows_firmware_variable(
        self,
        *,
        text: str,
        name: str,
        namespace: str,
        command: list[str],
    ) -> UefiVariable:
        """
            Parse the wrapper's ``get`` output: one compressed JSON object
            ``{"Attributes": <int>, "Value": "<base64>"}``.

            :raises UefiVariableQueryError: When no such object is found.
        """
        record = None
        for raw_line in text.splitlines():
            stripped = raw_line.strip()
            if not stripped.startswith("{"):
                continue
            try:
                candidate = json.loads(stripped)
            except ValueError:
                continue
            if isinstance(candidate, dict) and "Value" in candidate:
                record = candidate

        if record is None:
            raise UefiVariableQueryError(
                command=command,
                stderr=None,
                message="unrecognised firmware-variable output: {!r}".format(text[:200]),
            )

        try:
            value = base64.b64decode(record.get("Value") or "")
        except (binascii.Error, ValueError) as decode_err:
            raise UefiVariableQueryError(
                command=command,
                message="firmware-variable value is not base64: {}".format(decode_err),
            ) from decode_err

        attributes_raw = record.get("Attributes")
        attributes: Optional[int] = None
        if isinstance(attributes_raw, int):
            attributes = attributes_raw

        rtnval = UefiVariable(
            name=name,
            namespace=namespace,
            value=value,
            attributes=attributes,
            value_hex=value.hex(),
        )
        return rtnval
