"""
    Tests for :class:`UefiVariableManager`.

    All tests use a ``_MockCommandRunner`` keyed on argv tuples.  No
    live ``efivar`` / ``nvram`` / PowerShell commands are invoked.

    Per-host-OS dispatch is exercised on every developer workstation by
    setting ``UefiVariableManagerConfig.override_host_os`` to one of
    ``"Linux"``, ``"Darwin"``, ``"Windows"``.
"""

import base64
import json

from dataclasses import dataclass, field
from typing import Callable, Optional

from ccai import testbase

from ccai.interfaces.icommandrunner import RunResult

from ccai.sysman.uefi.efivariables import (
    BOOTSERVICE_ACCESS,
    DEFAULT_ATTRIBUTES,
    NON_VOLATILE,
    RUNTIME_ACCESS,
    UefiVariableActionStatus,
    UefiVariableManager,
    UefiVariableManagerConfig,
    UefiVariableNamespaceError,
    UefiVariableNotFoundError,
    UefiVariableQueryError,
    normalise_namespace,
)


# ----------------------------------------------------------------------
# Mock runner
# ----------------------------------------------------------------------


@dataclass
class _MockCommandRunner:
    results: dict = field(default_factory=dict)
    default_result: Optional[RunResult] = None
    calls: list = field(default_factory=list)
    # Optional callable(args) -> RunResult or None, consulted before
    # ``results`` (used for the Windows -EncodedCommand scripts).
    responder: Optional[Callable[[list], Optional[RunResult]]] = None

    def run(
        self,
        args: list,
        *,
        elevated: bool = False,
        cwd: Optional[str] = None,
        env: Optional[dict] = None,
        stdin: Optional[str] = None,
        timeout: Optional[float] = None,
        on_output: Optional[Callable[[str], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        capture_output: bool = True,
    ) -> RunResult:
        call_record = {
            "args": list(args),
            "elevated": elevated,
            "stdin": stdin,
        }
        self.calls.append(call_record)

        if self.responder is not None:
            answered = self.responder(list(args))
            if answered is not None:
                return answered

        key = tuple(args)
        if key in self.results:
            rtnval = self.results[key]
            return rtnval

        if self.default_result is not None:
            rtnval = self.default_result
            return rtnval

        rtnval = RunResult(exit_code=0, stdout="", stderr="")
        return rtnval


def _ok(stdout: str = "") -> RunResult:
    rtnval = RunResult(exit_code=0, stdout=stdout, stderr="")
    return rtnval


def _fail(stderr: str = "boom", exit_code: int = 1, stdout: str = "") -> RunResult:
    rtnval = RunResult(exit_code=exit_code, stdout=stdout, stderr=stderr)
    return rtnval


_GLOBAL_GUID = "8be4df61-93ca-11d2-aa0d-00e098032b8c"
_DBX_GUID = "d719b2cb-3d3a-4596-a3bc-dad00e67656f"
_GLOBAL_GUID_BRACED = "{" + _GLOBAL_GUID + "}"


def _windows_script(args: list) -> Optional[str]:
    """
        Decode the PowerShell script of a Windows firmware-variable command
        (``powershell -NoProfile -NonInteractive -EncodedCommand <b64>``,
        base64 of UTF-16LE text), or ``None`` for any other argv.
    """
    if len(args) == 5 and args[0] == "powershell" and args[3] == "-EncodedCommand":
        rtnval = base64.b64decode(args[4]).decode("utf-16-le")
        return rtnval
    rtnval = None
    return rtnval


def _windows_get_responder(*, name: str, value: Optional[bytes], attributes: int = 7):
    """
        A responder that answers the wrapper's GetVariable for ``name`` with
        the JSON record the script prints, or "not found" when ``value`` is
        ``None``.
    """
    def respond(args: list) -> Optional[RunResult]:
        script = _windows_script(args)
        if script is None or "GetVariable('{}', '{}')".format(name, _GLOBAL_GUID_BRACED) not in script:
            return None
        if value is None:
            return _fail(stderr="firmware variable not found: {} {}".format(name, _GLOBAL_GUID_BRACED))
        record = {"Attributes": attributes, "Value": base64.b64encode(value).decode("ascii")}
        return _ok(stdout=json.dumps(record) + "\n")
    return respond


def _linux_write_calls(runner) -> list:
    """
        The staged-file ``efivar -w`` calls (``sh -c <script> sh efivar ...``).
    """
    rtnval = [
        c for c in runner.calls
        if c["args"][:2] == ["sh", "-c"] and len(c["args"]) > 4 and c["args"][4] == "efivar"
    ]
    return rtnval


_EFIVAR_BOOTORDER_OUTPUT = (
    "GUID: 8be4df61-93ca-11d2-aa0d-00e098032b8c\n"
    "Name: \"BootOrder\"\n"
    "Attributes:\n"
    "        Non-Volatile\n"
    "        Boot Service Access\n"
    "        Runtime Service Access\n"
    "Value:\n"
    "00000000  01 00 00 00 02 00 2f 00  |....../.|\n"
)


_EFIVAR_L_OUTPUT = (
    "8be4df61-93ca-11d2-aa0d-00e098032b8c-BootOrder\n"
    "8be4df61-93ca-11d2-aa0d-00e098032b8c-BootCurrent\n"
    "d719b2cb-3d3a-4596-a3bc-dad00e67656f-db\n"
)


_NVRAM_BOOT_ARGS_OUTPUT = "Apple:boot-args\t-v\n"


_NVRAM_DASH_P_OUTPUT = (
    "Apple:boot-args\t-v\n"
    "Common:SystemAudioVolume\t%80\n"
)


# ----------------------------------------------------------------------
# Construction / dispatch override
# ----------------------------------------------------------------------


def test_override_host_os_forces_linux_dispatch():
    runner = _MockCommandRunner()
    config = UefiVariableManagerConfig(override_host_os="Linux", dry_run=True)
    manager = UefiVariableManager(runner=runner, config=config)
    testbase.assert_equal(manager.host_os, "linux")
    return


def test_override_host_os_forces_darwin_dispatch():
    runner = _MockCommandRunner()
    config = UefiVariableManagerConfig(override_host_os="Darwin", dry_run=True)
    manager = UefiVariableManager(runner=runner, config=config)
    testbase.assert_equal(manager.host_os, "darwin")
    return


def test_override_host_os_forces_windows_dispatch():
    runner = _MockCommandRunner()
    config = UefiVariableManagerConfig(override_host_os="Windows", dry_run=True)
    manager = UefiVariableManager(runner=runner, config=config)
    testbase.assert_equal(manager.host_os, "windows")
    return


def test_override_host_os_rejects_invalid_value_in_constructor():
    runner = _MockCommandRunner()
    config = UefiVariableManagerConfig(override_host_os="solaris")
    raised = False
    try:
        UefiVariableManager(runner=runner, config=config)
    except ValueError:
        raised = True
    testbase.assert_equal(raised, True)
    return


# ----------------------------------------------------------------------
# Namespace registry
# ----------------------------------------------------------------------


def test_namespace_efi_global_alias_normalised_to_guid():
    """
        ``EFI_GLOBAL_VARIABLE`` normalises to the canonical GUID.
    """
    rtnval = normalise_namespace(
        host_os="linux", namespace="EFI_GLOBAL_VARIABLE",
    )
    testbase.assert_equal(rtnval, _GLOBAL_GUID)
    return


def test_namespace_apple_rejected_on_linux():
    """
        ``Apple`` raises ``UefiVariableNamespaceError`` on Linux.
    """
    raised = False
    try:
        normalise_namespace(host_os="linux", namespace="Apple")
    except UefiVariableNamespaceError:
        raised = True
    testbase.assert_equal(raised, True)
    return


def test_namespace_apple_rejected_on_windows():
    """
        ``Apple`` raises ``UefiVariableNamespaceError`` on Windows.
    """
    raised = False
    try:
        normalise_namespace(host_os="windows", namespace="Apple")
    except UefiVariableNamespaceError:
        raised = True
    testbase.assert_equal(raised, True)
    return


def test_namespace_apple_accepted_on_darwin():
    """
        ``Apple`` passes through unchanged on macOS.
    """
    rtnval = normalise_namespace(host_os="darwin", namespace="Apple")
    testbase.assert_equal(rtnval, "Apple")
    return


def test_namespace_full_guid_pass_through():
    """
        A full lower-cased GUID passes through verbatim.
    """
    rtnval = normalise_namespace(host_os="linux", namespace=_GLOBAL_GUID)
    testbase.assert_equal(rtnval, _GLOBAL_GUID)
    return


def test_namespace_non_guid_non_alias_raises_value_error():
    """
        A non-GUID non-alias raises ``ValueError`` with the accepted
        aliases listed.
    """
    raised = False
    try:
        normalise_namespace(host_os="linux", namespace="bogus")
    except ValueError:
        raised = True
    testbase.assert_equal(raised, True)
    return


# ----------------------------------------------------------------------
# get_variable
# ----------------------------------------------------------------------


def test_get_variable_linux_invokes_efivar_p():
    """
        Linux ``get_variable`` invokes ``efivar -n <ns>-<name> -p``
        without elevation.
    """
    runner = _MockCommandRunner()
    runner.results[(
        "efivar", "-n", "{}-BootOrder".format(_GLOBAL_GUID), "-p",
    )] = _ok(stdout=_EFIVAR_BOOTORDER_OUTPUT)
    config = UefiVariableManagerConfig(override_host_os="Linux")
    manager = UefiVariableManager(runner=runner, config=config)

    var = manager.get_variable(name="BootOrder", namespace="EFI_GLOBAL_VARIABLE")
    testbase.assert_equal(var.name, "BootOrder")
    testbase.assert_equal(var.namespace, _GLOBAL_GUID)
    testbase.assert_equal(var.value, b"\x01\x00\x00\x00\x02\x00\x2f\x00")
    testbase.assert_equal(
        var.attributes,
        NON_VOLATILE | BOOTSERVICE_ACCESS | RUNTIME_ACCESS,
    )
    testbase.assert_equal(runner.calls[0]["elevated"], False)
    return


def test_get_variable_linux_missing_raises_not_found():
    """
        ``efivar`` reporting "no such" raises
        ``UefiVariableNotFoundError``.
    """
    runner = _MockCommandRunner()
    runner.results[(
        "efivar", "-n", "{}-Missing".format(_GLOBAL_GUID), "-p",
    )] = _fail(stderr="No such file or directory", exit_code=1)
    config = UefiVariableManagerConfig(override_host_os="Linux")
    manager = UefiVariableManager(runner=runner, config=config)

    raised = False
    try:
        manager.get_variable(name="Missing", namespace=_GLOBAL_GUID)
    except UefiVariableNotFoundError:
        raised = True
    testbase.assert_equal(raised, True)
    return


def test_get_variable_darwin_invokes_nvram_namespace_name():
    """
        Darwin ``get_variable`` invokes ``nvram <ns>:<name>``.
    """
    runner = _MockCommandRunner()
    runner.results[("nvram", "Apple:boot-args")] = _ok(stdout=_NVRAM_BOOT_ARGS_OUTPUT)
    config = UefiVariableManagerConfig(override_host_os="Darwin")
    manager = UefiVariableManager(runner=runner, config=config)

    var = manager.get_variable(name="boot-args", namespace="Apple")
    testbase.assert_equal(var.namespace, "Apple")
    testbase.assert_equal(var.name, "boot-args")
    testbase.assert_equal(var.value, b"-v")
    testbase.assert_equal(runner.calls[0]["elevated"], False)
    return


def test_get_variable_windows_invokes_powershell_getvariable():
    """
        D38 / MYT-642: Windows ``get_variable`` compiles the Add-Type
        P/Invoke wrapper of GetFirmwareEnvironmentVariableExW and reads the
        variable through it (namespace as "{guid}"), unelevated.
    """
    runner = _MockCommandRunner(
        responder=_windows_get_responder(name="BootOrder", value=b"\x01\x00\x02\x00"),
    )
    config = UefiVariableManagerConfig(override_host_os="Windows")
    manager = UefiVariableManager(runner=runner, config=config)

    var = manager.get_variable(name="BootOrder", namespace=_GLOBAL_GUID)
    testbase.assert_equal(var.value, b"\x01\x00\x02\x00")
    testbase.assert_equal(var.attributes, 7)
    testbase.assert_equal(runner.calls[0]["elevated"], False)
    testbase.assert_equal(
        runner.calls[0]["args"][:4],
        ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand"],
    )
    script = _windows_script(runner.calls[0]["args"])
    testbase.assert_equal("Add-Type -TypeDefinition" in script, True)
    testbase.assert_equal("GetFirmwareEnvironmentVariableExW(" in script, True)
    testbase.assert_equal("SeSystemEnvironmentPrivilege" in script, True)
    testbase.assert_equal("[UEFI]" in script, False)
    return


def test_get_variable_windows_not_found_raises_not_found():
    """
        D38 / MYT-642: the wrapper's ERROR_ENVVAR_NOT_FOUND message maps to
        :class:`UefiVariableNotFoundError`.
    """
    runner = _MockCommandRunner(
        responder=_windows_get_responder(name="Missing", value=None),
    )
    config = UefiVariableManagerConfig(override_host_os="Windows")
    manager = UefiVariableManager(runner=runner, config=config)

    raised = False
    try:
        manager.get_variable(name="Missing", namespace=_GLOBAL_GUID)
    except UefiVariableNotFoundError:
        raised = True
    testbase.assert_equal(raised, True)
    return


def test_windows_wrapper_declares_the_documented_signatures():
    """
        D38 / MYT-642: the P/Invoke declarations follow Microsoft's
        documented signatures (winbase.h, Kernel32.dll):
        ``DWORD GetFirmwareEnvironmentVariableExW(LPCWSTR, LPCWSTR, PVOID,
        DWORD, PDWORD)`` and ``BOOL SetFirmwareEnvironmentVariableExW(
        LPCWSTR, LPCWSTR, PVOID, DWORD, DWORD)``; a delete is a write of
        size zero.
    """
    runner = _MockCommandRunner(default_result=_ok())
    config = UefiVariableManagerConfig(override_host_os="Windows", dry_run=True)
    manager = UefiVariableManager(runner=runner, config=config)

    result = manager.delete_variable(name="Timeout", namespace=_GLOBAL_GUID)
    script = _windows_script(result.command)
    compact = " ".join(script.split())
    testbase.assert_equal(
        "private static extern uint GetFirmwareEnvironmentVariableExW( string lpName, string lpGuid, "
        "byte[] pBuffer, uint nSize, out uint pdwAttribubutes);" in compact,
        True,
    )
    testbase.assert_equal(
        "private static extern bool SetFirmwareEnvironmentVariableExW( string lpName, string lpGuid, "
        "byte[] pValue, uint nSize, uint dwAttributes);" in compact,
        True,
    )
    testbase.assert_equal('[DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true' in script, True)
    testbase.assert_equal("SetFirmwareEnvironmentVariableExW(name, guid, null, 0, 0)" in script, True)
    testbase.assert_equal(
        "[CcaiUefiFirmware]::DeleteVariable('Timeout', '{}')".format(_GLOBAL_GUID_BRACED) in script,
        True,
    )
    testbase.assert_equal(runner.calls, [])
    return

# ----------------------------------------------------------------------
# list_variables
# ----------------------------------------------------------------------


def test_list_variables_linux_invokes_efivar_l():
    """
        Linux ``list_variables`` invokes ``efivar -l`` and parses the
        ``<guid>-<name>`` lines.
    """
    runner = _MockCommandRunner()
    runner.results[("efivar", "-l")] = _ok(stdout=_EFIVAR_L_OUTPUT)
    config = UefiVariableManagerConfig(override_host_os="Linux")
    manager = UefiVariableManager(runner=runner, config=config)

    entries = manager.list_variables()
    testbase.assert_equal(len(entries), 3)
    testbase.assert_equal(entries[0].name, "BootOrder")
    testbase.assert_equal(entries[0].namespace, _GLOBAL_GUID)
    return


def test_list_variables_linux_namespace_filter():
    """
        ``list_variables(namespace=<dbx_guid>)`` filters to entries
        whose namespace matches.
    """
    runner = _MockCommandRunner()
    runner.results[("efivar", "-l")] = _ok(stdout=_EFIVAR_L_OUTPUT)
    config = UefiVariableManagerConfig(override_host_os="Linux")
    manager = UefiVariableManager(runner=runner, config=config)

    entries = manager.list_variables(namespace=_DBX_GUID)
    testbase.assert_equal(len(entries), 1)
    testbase.assert_equal(entries[0].namespace, _DBX_GUID)
    return


def test_list_variables_darwin_invokes_nvram_p():
    """
        Darwin ``list_variables`` invokes ``nvram -p``.
    """
    runner = _MockCommandRunner()
    runner.results[("nvram", "-p")] = _ok(stdout=_NVRAM_DASH_P_OUTPUT)
    config = UefiVariableManagerConfig(override_host_os="Darwin")
    manager = UefiVariableManager(runner=runner, config=config)

    entries = manager.list_variables()
    testbase.assert_equal(len(entries), 2)
    testbase.assert_equal(entries[0].namespace, "Apple")
    testbase.assert_equal(entries[0].name, "boot-args")
    return


def test_list_variables_windows_is_not_supported():
    """
        D38 / MYT-642: Windows documents no API that enumerates firmware
        variables (GetFirmwareEnvironmentVariableEx reads one named
        variable), so ``list_variables`` raises a clear
        :class:`UefiVariableQueryError` without running anything instead of
        calling the never-loaded ``[UEFI]::EnumerateVariables()``.
    """
    runner = _MockCommandRunner()
    config = UefiVariableManagerConfig(override_host_os="Windows")
    manager = UefiVariableManager(runner=runner, config=config)

    raised = False
    try:
        manager.list_variables()
    except UefiVariableQueryError as exc:
        raised = True
        testbase.assert_equal("not supported on Windows" in str(exc), True)
    testbase.assert_equal(raised, True)
    testbase.assert_equal(runner.calls, [])
    return

# ----------------------------------------------------------------------
# set_variable
# ----------------------------------------------------------------------


def test_set_variable_linux_new_variable_writes_staged_file_without_chattr():
    """
        D38 / MYT-193: a new variable is written with ``efivar -n
        <guid>-<name> -w -A <attrs> -f <file>`` from a private staged file
        (the value goes base64 on stdin, never on argv); it has no efivarfs
        file yet, so no ``chattr`` runs.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[(
        "efivar", "-n", "{}-Timeout".format(_GLOBAL_GUID), "-p",
    )] = _fail(stderr="No such file or directory", exit_code=1)
    config = UefiVariableManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiVariableManager(runner=runner, config=config)

    new_value = (10).to_bytes(2, byteorder="little")
    result = manager.set_variable(
        name="Timeout",
        value=new_value,
        namespace="EFI_GLOBAL_VARIABLE",
        attributes=DEFAULT_ATTRIBUTES,
    )
    testbase.assert_equal(result.status, UefiVariableActionStatus.SUCCESS)

    write_calls = _linux_write_calls(runner)
    testbase.assert_equal(len(write_calls), 1)
    argv = write_calls[0]["args"]
    testbase.assert_equal(argv[3:], [
        "sh", "efivar", "{}-Timeout".format(_GLOBAL_GUID), str(DEFAULT_ATTRIBUTES), "base64",
    ])
    testbase.assert_equal('"$1" -n "$2" -w -A "$3" -f "$staged"' in argv[2], True)
    testbase.assert_equal("umask 077" in argv[2], True)
    testbase.assert_equal('rm -f "$staged"' in argv[2], True)
    testbase.assert_equal(write_calls[0]["stdin"], base64.b64encode(new_value).decode("ascii"))
    testbase.assert_equal(write_calls[0]["elevated"], True)
    chattr_calls = [c for c in runner.calls if c["args"][:1] == ["chattr"]]
    testbase.assert_equal(chattr_calls, [])
    return


def test_set_variable_linux_existing_variable_chattr_minus_i_then_efivar_w():
    """
        D38 / MYT-193: an existing variable gets ``chattr -i``, the staged
        ``efivar -w``, then ``chattr +i``.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[(
        "efivar", "-n", "{}-BootOrder".format(_GLOBAL_GUID), "-p",
    )] = _ok(stdout=_EFIVAR_BOOTORDER_OUTPUT)
    config = UefiVariableManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiVariableManager(runner=runner, config=config)

    result = manager.set_variable(
        name="BootOrder",
        value=b"\x02\x00\x01\x00",
        namespace="EFI_GLOBAL_VARIABLE",
        attributes=DEFAULT_ATTRIBUTES,
    )
    testbase.assert_equal(result.status, UefiVariableActionStatus.SUCCESS)

    efivars_path = "/sys/firmware/efi/efivars/BootOrder-{}".format(_GLOBAL_GUID)
    sequence = [c["args"][:2] for c in runner.calls[1:]]
    testbase.assert_equal(sequence, [["chattr", "-i"], ["sh", "-c"], ["chattr", "+i"]])
    testbase.assert_equal(runner.calls[1]["args"][2], efivars_path)
    testbase.assert_equal(runner.calls[3]["args"][2], efivars_path)
    return

def test_set_variable_darwin_invokes_nvram_assignment():
    """
        Darwin ``set_variable`` invokes ``nvram <ns>:<name>=<value>``.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("nvram", "Apple:boot-args")] = _fail(
        stderr="not found", exit_code=1,
    )
    config = UefiVariableManagerConfig(override_host_os="Darwin", elevated=True)
    manager = UefiVariableManager(runner=runner, config=config)

    result = manager.set_variable(
        name="boot-args",
        value=b"-v",
        namespace="Apple",
        attributes=DEFAULT_ATTRIBUTES,
    )
    testbase.assert_equal(result.status, UefiVariableActionStatus.SUCCESS)
    write_calls = [c for c in runner.calls if c["args"][0] == "nvram" and "=" in (c["args"][1] if len(c["args"]) > 1 else "")]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(write_calls[0]["args"][1], "Apple:boot-args=-v")
    testbase.assert_equal(write_calls[0]["elevated"], True)
    return


def test_set_variable_windows_invokes_powershell_setvariable():
    """
        D38 / MYT-642: Windows ``set_variable`` calls the wrapper's
        SetVariable (SetFirmwareEnvironmentVariableExW) with the value as
        base64 and the attribute bitmap, elevated.
    """
    runner = _MockCommandRunner(
        default_result=_ok(),
        responder=_windows_get_responder(name="Timeout", value=None),
    )
    config = UefiVariableManagerConfig(override_host_os="Windows", elevated=True)
    manager = UefiVariableManager(runner=runner, config=config)

    result = manager.set_variable(
        name="Timeout",
        value=b"\x05\x00",
        namespace=_GLOBAL_GUID,
        attributes=DEFAULT_ATTRIBUTES,
    )
    testbase.assert_equal(result.status, UefiVariableActionStatus.SUCCESS)
    set_calls = [
        c for c in runner.calls
        if "[CcaiUefiFirmware]::SetVariable(" in (_windows_script(c["args"]) or "")
    ]
    testbase.assert_equal(len(set_calls), 1)
    testbase.assert_equal(set_calls[0]["elevated"], True)
    testbase.assert_equal(
        "[CcaiUefiFirmware]::SetVariable('Timeout', '{}', "
        "[System.Convert]::FromBase64String('BQA='), [uint32]7)".format(_GLOBAL_GUID_BRACED)
        in _windows_script(set_calls[0]["args"]),
        True,
    )
    return

def test_set_variable_skipped_when_value_and_attributes_match():
    """
        ``set_variable`` returns ``SKIPPED`` when the current value
        bytes and attributes equal the requested ones.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[(
        "efivar", "-n", "{}-BootOrder".format(_GLOBAL_GUID), "-p",
    )] = _ok(stdout=_EFIVAR_BOOTORDER_OUTPUT)
    config = UefiVariableManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiVariableManager(runner=runner, config=config)

    result = manager.set_variable(
        name="BootOrder",
        value=b"\x01\x00\x00\x00\x02\x00\x2f\x00",
        namespace="EFI_GLOBAL_VARIABLE",
        attributes=DEFAULT_ATTRIBUTES,
    )
    testbase.assert_equal(result.status, UefiVariableActionStatus.SKIPPED)
    write_calls = _linux_write_calls(runner)
    testbase.assert_equal(write_calls, [])
    return


def test_set_variable_preserves_attributes_when_none():
    """
        ``set_variable`` with ``attributes=None`` reads the existing
        attributes and reuses them.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[(
        "efivar", "-n", "{}-BootOrder".format(_GLOBAL_GUID), "-p",
    )] = _ok(stdout=_EFIVAR_BOOTORDER_OUTPUT)
    config = UefiVariableManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiVariableManager(runner=runner, config=config)

    new_value = b"\x05\x00\x00\x00\x06\x00\x07\x00"
    result = manager.set_variable(
        name="BootOrder",
        value=new_value,
        namespace="EFI_GLOBAL_VARIABLE",
        attributes=None,
    )
    testbase.assert_equal(result.status, UefiVariableActionStatus.SUCCESS)

    write_calls = _linux_write_calls(runner)
    testbase.assert_equal(len(write_calls), 1)
    # D38 / MYT-193: the attributes ('-A "$3"' in the staged-file script)
    # must equal the preserved bitmap (0x07).
    expected_attrs = NON_VOLATILE | BOOTSERVICE_ACCESS | RUNTIME_ACCESS
    testbase.assert_equal(write_calls[0]["args"][6], str(int(expected_attrs)))
    return


def test_set_variable_new_variable_uses_default_attributes():
    """
        ``set_variable`` with ``attributes=None`` for a new variable
        uses :data:`DEFAULT_ATTRIBUTES`.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[(
        "efivar", "-n", "{}-NewVar".format(_GLOBAL_GUID), "-p",
    )] = _fail(stderr="No such file or directory", exit_code=1)
    config = UefiVariableManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiVariableManager(runner=runner, config=config)

    result = manager.set_variable(
        name="NewVar",
        value=b"\x42",
        namespace="EFI_GLOBAL_VARIABLE",
        attributes=None,
    )
    testbase.assert_equal(result.status, UefiVariableActionStatus.SUCCESS)

    write_calls = _linux_write_calls(runner)
    testbase.assert_equal(len(write_calls), 1)
    # D38 / MYT-193: '-A "$3"' carries the default bitmap.
    testbase.assert_equal(write_calls[0]["args"][6], str(int(DEFAULT_ATTRIBUTES)))
    return


def test_set_variable_namespace_rejected_on_linux():
    """
        ``set_variable(namespace="Apple")`` on Linux returns ``FAILED``
        with a stable token without invoking the runner.
    """
    runner = _MockCommandRunner()
    config = UefiVariableManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiVariableManager(runner=runner, config=config)

    result = manager.set_variable(
        name="boot-args",
        value=b"-v",
        namespace="Apple",
    )
    testbase.assert_equal(result.status, UefiVariableActionStatus.FAILED)
    testbase.assert_equal(
        "namespace_rejected_on_host_os_linux" in (result.stderr or ""), True,
    )
    testbase.assert_equal(runner.calls, [])
    return


# ----------------------------------------------------------------------
# delete_variable
# ----------------------------------------------------------------------


def test_delete_variable_linux_chattr_minus_i_then_rm():
    """
        D38 / MYT-193: efivar has no delete option ('-D' is --dmpstore);
        Linux ``delete_variable`` issues ``chattr -i`` then removes the
        efivarfs file.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[(
        "efivar", "-n", "{}-BootOrder".format(_GLOBAL_GUID), "-p",
    )] = _ok(stdout=_EFIVAR_BOOTORDER_OUTPUT)
    config = UefiVariableManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiVariableManager(runner=runner, config=config)

    result = manager.delete_variable(
        name="BootOrder", namespace="EFI_GLOBAL_VARIABLE",
    )
    testbase.assert_equal(result.status, UefiVariableActionStatus.SUCCESS)

    efivars_path = "/sys/firmware/efi/efivars/BootOrder-{}".format(_GLOBAL_GUID)
    chattr_clear = [c for c in runner.calls if c["args"][:2] == ["chattr", "-i"]]
    delete_calls = [c for c in runner.calls if c["args"][:1] == ["rm"]]
    testbase.assert_equal(len(chattr_clear), 1)
    testbase.assert_equal(len(delete_calls), 1)
    testbase.assert_equal(delete_calls[0]["args"], ["rm", efivars_path])
    testbase.assert_equal(delete_calls[0]["elevated"], True)
    efivar_delete = [c for c in runner.calls if c["args"][:1] == ["efivar"] and "-D" in c["args"]]
    testbase.assert_equal(efivar_delete, [])
    return

def test_delete_variable_darwin_invokes_nvram_d():
    """
        Darwin ``delete_variable`` invokes ``nvram -d
        <ns>:<name>``.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("nvram", "Apple:boot-args")] = _ok(stdout=_NVRAM_BOOT_ARGS_OUTPUT)
    config = UefiVariableManagerConfig(override_host_os="Darwin", elevated=True)
    manager = UefiVariableManager(runner=runner, config=config)

    result = manager.delete_variable(name="boot-args", namespace="Apple")
    testbase.assert_equal(result.status, UefiVariableActionStatus.SUCCESS)
    delete_calls = [c for c in runner.calls if c["args"][:2] == ["nvram", "-d"]]
    testbase.assert_equal(len(delete_calls), 1)
    testbase.assert_equal(delete_calls[0]["args"], ["nvram", "-d", "Apple:boot-args"])
    testbase.assert_equal(delete_calls[0]["elevated"], True)
    return


def test_delete_variable_windows_invokes_powershell_deletevariable():
    """
        D38 / MYT-642: Windows ``delete_variable`` calls the wrapper's
        DeleteVariable (a size-zero SetFirmwareEnvironmentVariableExW),
        elevated.
    """
    runner = _MockCommandRunner(
        default_result=_ok(),
        responder=_windows_get_responder(name="Timeout", value=b"\x05\x00"),
    )
    config = UefiVariableManagerConfig(override_host_os="Windows", elevated=True)
    manager = UefiVariableManager(runner=runner, config=config)

    result = manager.delete_variable(name="Timeout", namespace=_GLOBAL_GUID)
    testbase.assert_equal(result.status, UefiVariableActionStatus.SUCCESS)
    delete_calls = [
        c for c in runner.calls
        if "[CcaiUefiFirmware]::DeleteVariable(" in (_windows_script(c["args"]) or "")
    ]
    testbase.assert_equal(len(delete_calls), 1)
    testbase.assert_equal(delete_calls[0]["elevated"], True)
    return

def test_delete_variable_skipped_when_variable_absent():
    """
        ``delete_variable`` returns ``SKIPPED`` when the read probe
        reports "not found".
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[(
        "efivar", "-n", "{}-Missing".format(_GLOBAL_GUID), "-p",
    )] = _fail(stderr="No such file or directory", exit_code=1)
    config = UefiVariableManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiVariableManager(runner=runner, config=config)

    result = manager.delete_variable(
        name="Missing", namespace="EFI_GLOBAL_VARIABLE",
    )
    testbase.assert_equal(result.status, UefiVariableActionStatus.SKIPPED)
    delete_calls = [c for c in runner.calls if c["args"][:1] in (["rm"], ["chattr"])]
    testbase.assert_equal(delete_calls, [])
    return


# ----------------------------------------------------------------------
# Dry-run / elevation
# ----------------------------------------------------------------------


def test_dry_run_short_circuits_set_and_delete():
    """
        Dry-run short-circuits both writes without invoking the runner.
    """
    runner = _MockCommandRunner()
    config = UefiVariableManagerConfig(override_host_os="Linux", dry_run=True)
    manager = UefiVariableManager(runner=runner, config=config)

    set_result = manager.set_variable(
        name="Timeout",
        value=b"\x05\x00",
        namespace="EFI_GLOBAL_VARIABLE",
        attributes=DEFAULT_ATTRIBUTES,
    )
    delete_result = manager.delete_variable(
        name="Timeout", namespace="EFI_GLOBAL_VARIABLE",
    )
    testbase.assert_equal(set_result.status, UefiVariableActionStatus.DRY_RUN)
    testbase.assert_equal(delete_result.status, UefiVariableActionStatus.DRY_RUN)
    testbase.assert_equal(runner.calls, [])
    return


def test_writes_pass_elevated_true_when_configured():
    """
        Writes pass ``elevated=True`` to the runner when configured —
        including the ``chattr`` preparatory steps on Linux.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[(
        "efivar", "-n", "{}-BootOrder".format(_GLOBAL_GUID), "-p",
    )] = _ok(stdout=_EFIVAR_BOOTORDER_OUTPUT)
    config = UefiVariableManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiVariableManager(runner=runner, config=config)

    manager.set_variable(
        name="BootOrder",
        value=b"\x10\x00",
        namespace="EFI_GLOBAL_VARIABLE",
        attributes=DEFAULT_ATTRIBUTES,
    )
    write_calls = [c for c in runner.calls[1:]]
    testbase.assert_equal(len(write_calls), 3)
    for call in write_calls:
        testbase.assert_equal(call["elevated"], True)
    return

def test_reads_never_pass_elevated_true():
    """
        Read operations never pass ``elevated=True`` regardless of
        config.
    """
    runner = _MockCommandRunner()
    runner.results[("efivar", "-l")] = _ok(stdout=_EFIVAR_L_OUTPUT)
    config = UefiVariableManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiVariableManager(runner=runner, config=config)

    manager.list_variables()
    for call in runner.calls:
        testbase.assert_equal(call["elevated"], False)
    return


def test_failed_command_populates_exit_code_and_stderr():
    """
        A non-zero exit on a write surfaces as ``FAILED`` with the exit
        code and stderr captured.
    """
    runner = _MockCommandRunner()
    runner.results[(
        "efivar", "-n", "{}-Timeout".format(_GLOBAL_GUID), "-p",
    )] = _fail(stderr="No such file or directory", exit_code=1)
    # D38 / MYT-193: keyed on the staged-file efivar write argv.
    from ccai.sysman.uefi.efivariables import _SH_EFIVAR_WRITE_STAGED_FILE
    runner.results[(
        "sh", "-c", _SH_EFIVAR_WRITE_STAGED_FILE, "sh", "efivar",
        "{}-Timeout".format(_GLOBAL_GUID), str(int(DEFAULT_ATTRIBUTES)), "base64",
    )] = _fail(stderr="permission denied", exit_code=2)

    config = UefiVariableManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiVariableManager(runner=runner, config=config)

    result = manager.set_variable(
        name="Timeout",
        value=b"\x10\x00",
        namespace="EFI_GLOBAL_VARIABLE",
        attributes=DEFAULT_ATTRIBUTES,
    )
    testbase.assert_equal(result.status, UefiVariableActionStatus.FAILED)
    testbase.assert_equal(result.exit_code, 2)
    testbase.assert_equal("permission denied" in (result.stderr or ""), True)
    return


# ----------------------------------------------------------------------
# Parser-level tests
# ----------------------------------------------------------------------


def test_parse_efivar_variable_decodes_hex_dump_and_attributes():
    """
        The ``efivar -p`` parser decodes the hex dump and recognises
        the canonical attribute names.
    """
    runner = _MockCommandRunner()
    runner.results[(
        "efivar", "-n", "{}-BootOrder".format(_GLOBAL_GUID), "-p",
    )] = _ok(stdout=_EFIVAR_BOOTORDER_OUTPUT)
    config = UefiVariableManagerConfig(override_host_os="Linux")
    manager = UefiVariableManager(runner=runner, config=config)

    var = manager.get_variable(
        name="BootOrder", namespace="EFI_GLOBAL_VARIABLE",
    )
    testbase.assert_equal(var.value, b"\x01\x00\x00\x00\x02\x00\x2f\x00")
    testbase.assert_equal(
        var.attributes,
        NON_VOLATILE | BOOTSERVICE_ACCESS | RUNTIME_ACCESS,
    )
    return


def test_parse_efivar_l_splits_guid_and_name():
    """
        The ``efivar -l`` parser correctly splits the GUID prefix and
        the variable name.
    """
    runner = _MockCommandRunner()
    runner.results[("efivar", "-l")] = _ok(stdout=_EFIVAR_L_OUTPUT)
    config = UefiVariableManagerConfig(override_host_os="Linux")
    manager = UefiVariableManager(runner=runner, config=config)
    entries = manager.list_variables()
    namespaces = {e.namespace for e in entries}
    testbase.assert_equal(_GLOBAL_GUID in namespaces, True)
    testbase.assert_equal(_DBX_GUID in namespaces, True)
    return


def test_parse_nvram_decodes_percent_escapes():
    """
        The ``nvram`` parser decodes ``%XX`` escape sequences into raw
        bytes.
    """
    runner = _MockCommandRunner()
    runner.results[("nvram", "-p")] = _ok(
        stdout="Common:SystemAudioVolume\t%80\n",
    )
    config = UefiVariableManagerConfig(override_host_os="Darwin")
    manager = UefiVariableManager(runner=runner, config=config)
    entries = manager.list_variables()
    testbase.assert_equal(len(entries), 1)
    testbase.assert_equal(entries[0].value, b"\x80")
    return


# ----------------------------------------------------------------------
# Regression tests: Mythos scan, December 2026
# ----------------------------------------------------------------------


_EFIVAR_DB_OUTPUT = (
    "GUID: d719b2cb-3d3a-4596-a3bc-dad00e67656f\n"
    "Name: \"db\"\n"
    "Attributes:\n"
    "        Non-Volatile\n"
    "        Boot Service Access\n"
    "        Runtime Service Access\n"
    "        Time-Based Authenticated Write Access\n"
    "Value:\n"
    "00000000  a1 59 c0 a5 e4 94 a7 4a  |.Y.....J|\n"
)


def test_parse_efivar_variable_recognises_time_based_authenticated_write_access():
    """
        MYT-876: ``efivar -p`` prints the attribute with a hyphen
        ("Time-Based Authenticated Write Access"); the parser sets bit
        0x20 for it, so an authenticated variable reads as 0x27.
    """
    runner = _MockCommandRunner()
    runner.results[(
        "efivar", "-n", "{}-db".format(_DBX_GUID), "-p",
    )] = _ok(stdout=_EFIVAR_DB_OUTPUT)
    config = UefiVariableManagerConfig(override_host_os="Linux")
    manager = UefiVariableManager(runner=runner, config=config)

    var = manager.get_variable(
        name="db", namespace="EFI_IMAGE_SECURITY_DATABASE_GUID",
    )
    testbase.assert_equal(int(var.attributes), 0x27)
    return


def test_set_variable_linux_restores_immutable_flag_when_write_fails():
    """
        MYT-193: when the write fails after ``chattr -i`` cleared the
        immutable flag, ``chattr +i`` is issued so the variable is not
        left unprotected; the write's failure is still what is returned.
    """
    efivars_path = "/sys/firmware/efi/efivars/Timeout-{}".format(_GLOBAL_GUID)
    runner = _MockCommandRunner(
        default_result=_fail(stderr="write failed", exit_code=1),
    )
    # The variable exists (only an existing variable has a flag to clear).
    runner.results[(
        "efivar", "-n", "{}-Timeout".format(_GLOBAL_GUID), "-p",
    )] = _ok(stdout=_EFIVAR_BOOTORDER_OUTPUT)
    runner.results[("chattr", "-i", efivars_path)] = _ok()
    runner.results[("chattr", "+i", efivars_path)] = _ok()
    config = UefiVariableManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiVariableManager(runner=runner, config=config)

    result = manager.set_variable(
        name="Timeout",
        value=b"\x10\x00",
        namespace="EFI_GLOBAL_VARIABLE",
        attributes=DEFAULT_ATTRIBUTES,
    )
    testbase.assert_equal(result.status, UefiVariableActionStatus.FAILED)
    testbase.assert_equal("write failed" in (result.stderr or ""), True)

    restore_calls = [c for c in runner.calls if c["args"][:2] == ["chattr", "+i"]]
    testbase.assert_equal(len(restore_calls), 1)
    testbase.assert_equal(restore_calls[0]["args"][2], efivars_path)
    testbase.assert_equal(restore_calls[0]["elevated"], True)
    # The restore is the last command issued.
    testbase.assert_equal(runner.calls[-1]["args"][:2], ["chattr", "+i"])
    return


def test_delete_variable_linux_restores_immutable_flag_when_delete_fails():
    """
        MYT-193: when the delete fails after ``chattr -i`` cleared the
        immutable flag, ``chattr +i`` is issued for the variable that is
        still there; the delete's failure is still what is returned.
    """
    efivars_path = "/sys/firmware/efi/efivars/BootOrder-{}".format(_GLOBAL_GUID)
    runner = _MockCommandRunner(
        default_result=_fail(stderr="delete failed", exit_code=1),
    )
    runner.results[(
        "efivar", "-n", "{}-BootOrder".format(_GLOBAL_GUID), "-p",
    )] = _ok(stdout=_EFIVAR_BOOTORDER_OUTPUT)
    runner.results[("chattr", "-i", efivars_path)] = _ok()
    runner.results[("chattr", "+i", efivars_path)] = _ok()
    config = UefiVariableManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiVariableManager(runner=runner, config=config)

    result = manager.delete_variable(
        name="BootOrder", namespace="EFI_GLOBAL_VARIABLE",
    )
    testbase.assert_equal(result.status, UefiVariableActionStatus.FAILED)
    testbase.assert_equal("delete failed" in (result.stderr or ""), True)

    restore_calls = [c for c in runner.calls if c["args"][:2] == ["chattr", "+i"]]
    testbase.assert_equal(len(restore_calls), 1)
    testbase.assert_equal(restore_calls[0]["args"][2], efivars_path)
    testbase.assert_equal(runner.calls[-1]["args"][:2], ["chattr", "+i"])
    return


def test_delete_variable_linux_does_not_restore_flag_after_successful_delete():
    """
        A successful delete removes the variable, so no ``chattr +i``
        follows it.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[(
        "efivar", "-n", "{}-BootOrder".format(_GLOBAL_GUID), "-p",
    )] = _ok(stdout=_EFIVAR_BOOTORDER_OUTPUT)
    config = UefiVariableManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiVariableManager(runner=runner, config=config)

    result = manager.delete_variable(
        name="BootOrder", namespace="EFI_GLOBAL_VARIABLE",
    )
    testbase.assert_equal(result.status, UefiVariableActionStatus.SUCCESS)
    restore_calls = [c for c in runner.calls if c["args"][:2] == ["chattr", "+i"]]
    testbase.assert_equal(restore_calls, [])
    return


_HOSTILE_VARIABLE_NAME = "x'); Remove-Item C:\\important -Recurse; ('"
_ESCAPED_HOSTILE_NAME = "x''); Remove-Item C:\\important -Recurse; (''"


def test_get_variable_windows_escapes_single_quotes_in_name():
    """
        MYT-642: a variable name with an apostrophe stays inside its
        PowerShell single-quoted literal (each quote is doubled) instead
        of ending the literal and running as script.
    """
    runner = _MockCommandRunner(default_result=_fail(stderr="firmware variable not found"))
    config = UefiVariableManagerConfig(override_host_os="Windows")
    manager = UefiVariableManager(runner=runner, config=config)

    try:
        manager.get_variable(name=_HOSTILE_VARIABLE_NAME, namespace=_GLOBAL_GUID)
    except UefiVariableNotFoundError:
        pass

    expected = "[CcaiUefiFirmware]::GetVariable('{}', '{}')".format(
        _ESCAPED_HOSTILE_NAME, _GLOBAL_GUID_BRACED,
    )
    script = _windows_script(runner.calls[0]["args"])
    testbase.assert_equal(expected in script, True)
    testbase.assert_equal(_HOSTILE_VARIABLE_NAME in script, False)
    return

def test_set_and_delete_variable_windows_escape_single_quotes_in_name():
    """
        MYT-642: the Windows write verbs double the quotes in the name
        too (checked on the dry-run command, which is built by the same
        formatting as the dispatched one).
    """
    runner = _MockCommandRunner()
    config = UefiVariableManagerConfig(override_host_os="Windows", dry_run=True)
    manager = UefiVariableManager(runner=runner, config=config)

    set_result = manager.set_variable(
        name=_HOSTILE_VARIABLE_NAME,
        value=b"\x01",
        namespace=_GLOBAL_GUID,
        attributes=DEFAULT_ATTRIBUTES,
    )
    delete_result = manager.delete_variable(
        name=_HOSTILE_VARIABLE_NAME, namespace=_GLOBAL_GUID,
    )

    expected_fragment = "'{}'".format(_ESCAPED_HOSTILE_NAME)
    testbase.assert_equal(expected_fragment in _windows_script(set_result.command), True)
    testbase.assert_equal(
        "[CcaiUefiFirmware]::DeleteVariable({}, '{}')".format(expected_fragment, _GLOBAL_GUID_BRACED)
        in _windows_script(delete_result.command),
        True,
    )
    testbase.assert_equal(runner.calls, [])
    return


def test_set_and_delete_variable_windows_dispatch_escapes_single_quotes_in_name():
    """
        MYT-642: the dispatched (non-dry-run) Windows write commands
        carry the doubled quotes as well.
    """
    existing = json.dumps({"Attributes": 7, "Value": base64.b64encode(b"\x01").decode("ascii")})
    runner = _MockCommandRunner(default_result=_ok(stdout=existing + "\n"))
    config = UefiVariableManagerConfig(override_host_os="Windows", elevated=True)
    manager = UefiVariableManager(runner=runner, config=config)

    manager.set_variable(
        name=_HOSTILE_VARIABLE_NAME,
        value=b"\x02",
        namespace=_GLOBAL_GUID,
        attributes=DEFAULT_ATTRIBUTES,
    )
    manager.delete_variable(name=_HOSTILE_VARIABLE_NAME, namespace=_GLOBAL_GUID)

    expected_fragment = "'{}'".format(_ESCAPED_HOSTILE_NAME)
    scripts = [_windows_script(c["args"]) for c in runner.calls]
    set_scripts = [t for t in scripts if "[CcaiUefiFirmware]::SetVariable(" in t]
    delete_scripts = [t for t in scripts if "[CcaiUefiFirmware]::DeleteVariable(" in t]
    testbase.assert_equal(len(set_scripts), 1)
    testbase.assert_equal(len(delete_scripts), 1)
    testbase.assert_equal(expected_fragment in set_scripts[0], True)
    testbase.assert_equal(expected_fragment in delete_scripts[0], True)
    for script in scripts:
        testbase.assert_equal(_HOSTILE_VARIABLE_NAME in script, False)
    return
