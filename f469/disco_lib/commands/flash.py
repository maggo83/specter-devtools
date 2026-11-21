"""Flash programming commands."""

import os
import re
import tempfile

from .. import console

from ..ocd_provider import get_ocd
from .. import flash as flash_backend
from .. import cpu as cpu_backend


def flash():
    """Flash programming commands.

    Program and erase the STM32F469 internal flash via JTAG/OpenOCD.
    The flash is 2MB organized as dual-bank with mixed sector sizes.

    \b
    Flash Layout (STM32F469, 2MB dual-bank):
      Bank 1 (0x08000000 - 0x080FFFFF):
        Sectors 0-3:   16KB each  (0x08000000 - 0x0800FFFF)
        Sector 4:      64KB       (0x08010000 - 0x0801FFFF)
        Sectors 5-11: 128KB each  (0x08020000 - 0x080FFFFF)

      Bank 2 (0x08100000 - 0x081FFFFF):
        Same layout as Bank 1

    \b
    Specter DIY Layout:
      Sectors 0-1:  startup (0x08000000 - 0x08007FFF)
      Sectors 2-3:  record store, written at runtime (0x08008000 - 0x0800FFFF)
      Sector 4 on:  application (0x08010000)

    \b
    Blank Gaps:
      Full images have blank (0x00 or 0xFF) gaps between code regions,
      for example over the record store.
      Use 'disco flash analyze <file>' to see the firmware layout.

    \b
    Programming Addresses:
      0x08000000  Full image (startup + record store gap + application)
      0x08010000  Application only (default for 'program' command)

    \b
    Examples:
      disco flash analyze firmware.bin             # Show firmware layout
      disco flash program firmware.bin             # Flash to 0x08010000
      disco flash program full.bin --addr 0x08000000
      disco flash erase                            # Requires confirmation

    \b
    Safety:
      - 'program' verifies after writing by default (--no-verify to skip)
      - 'program' resets the board after flashing (--no-reset to skip)
      - 'erase' requires explicit confirmation
    """
    pass


def flash_info():
    """Show flash bank info."""
    with get_ocd().ensure_running():
        console.secho("=== Flash Bank Info ===", fg="blue")
        console.echo(flash_backend.read_info(get_ocd()))


def flash_qspi():
    """External QSPI flash commands."""
    pass


def flash_qspi_info():
    """Probe the external QSPI flash without modifying it."""
    with get_ocd().ensure_running():
        try:
            info = flash_backend.probe_qspi(get_ocd())
        finally:
            cpu_backend.reset_run(get_ocd())
    console.secho("=== External QSPI Flash ===", fg="blue")
    console.echo(f"Device: {info['name']}")
    console.echo(f"Size: {info['size']:,} bytes")


def flash_qspi_program(file: str, timeout: int, reset=True):
    """Erase, program, and verify the complete external QSPI flash."""
    file = os.path.abspath(file)
    console.secho("=== Programming External QSPI Flash ===", fg="blue")
    console.echo(f"File: {file}")
    console.echo(f"Size: {os.path.getsize(file):,} bytes")
    console.secho(
        "This replaces every file currently stored in /qspi.",
        fg="yellow",
        bold=True,
    )
    try:
        with get_ocd().ensure_running():
            info = flash_backend.program_qspi(
                get_ocd(),
                file,
                timeout,
                reset=reset,
            )
    except (OSError, RuntimeError, ValueError) as error:
        raise console.CliError(str(error)) from error
    console.secho(
        f"Programmed and verified {info['name']} ({info['size']:,} bytes).",
        fg="green",
    )
    if info["retries"]:
        console.secho(
            f"Recovered {info['retries']} transient QSPI transfer failures.",
            fg="yellow",
        )
    return info


def _reset_board():
    with get_ocd().ensure_running():
        cpu_backend.reset_run(get_ocd())


def _preflight_qspi_image(file):
    file = os.path.abspath(file)
    image_size = os.path.getsize(file)
    with get_ocd().ensure_running():
        info = flash_backend.probe_qspi(get_ocd())
    if image_size != info["size"]:
        raise console.CliError(
            f"QSPI image is {image_size} bytes, device is {info['size']} bytes"
        )
    return info


def flash_install(
    firmware: str,
    qspi: str,
    addr: str | None,
    force: bool,
    firmware_timeout: int,
    qspi_timeout: int,
):
    """Program and verify internal firmware and QSPI as one installation.

    Both files and the detected QSPI size are checked before either flash is
    modified. Internal flash is programmed first without resetting the board.
    QSPI is then erased, programmed, and verified before the board is reset.
    """
    firmware = os.path.abspath(firmware)
    qspi = os.path.abspath(qspi)
    console.secho("=== Installing Firmware and QSPI Image ===", fg="blue")
    console.echo(f"Firmware: {firmware}")
    console.echo(f"QSPI: {qspi}")
    console.secho(
        "This replaces the internal firmware and every file currently stored in /qspi.",
        fg="yellow",
        bold=True,
    )

    _preflight_qspi_image(qspi)
    flash_program(
        firmware,
        addr,
        force,
        verify=True,
        reset=False,
        timeout=firmware_timeout,
    )
    try:
        flash_qspi_program(qspi, qspi_timeout, reset=False)
    except console.CliError as error:
        raise console.CliError(
            "Internal firmware was programmed, but QSPI installation failed: "
            + str(error)
        ) from error

    _reset_board()
    console.secho("Firmware and QSPI installation complete!", fg="green")


def flash_identify(file: str):
    """Identify firmware build type (debug vs production).

    Searches for version tag in firmware. Can check a file or read from flash.

    \b
    Version tags:
      0100900099 = production build (USB disabled at boot)
      0100900001 = debug build (USB enabled by default)

    \b
    Examples:
      disco flash identify                    # Check currently flashed firmware
      disco flash identify firmware.bin       # Check a firmware file
    """
    version_pattern = rb'<version:tag10>([^<]*)</version:tag10>'

    if file:
        filepath = os.path.abspath(file)
        console.secho("=== Identifying Firmware ===", fg="blue")
        console.echo(f"File: {filepath}")

        with open(filepath, "rb") as f:
            data = f.read()
    else:
        with get_ocd().ensure_running():
            console.secho("=== Identifying Flashed Firmware ===", fg="blue")
            console.echo("Reading from flash...")

            with tempfile.NamedTemporaryFile(delete=False, suffix=".bin") as tmp:
                tmp_path = tmp.name

            with cpu_backend.halted(get_ocd()):
                flash_backend.dump_image(get_ocd(), tmp_path, 0x08000000, 0x180000, timeout=60)

                with open(tmp_path, "rb") as f:
                    data = f.read()
                os.unlink(tmp_path)

    match = re.search(version_pattern, data)
    console.echo()

    if match:
        version = match.group(1).decode("utf-8", errors="replace")
        console.echo(f"Version tag: {version}")

        if version == "0100900099":
            console.secho("Build type: PRODUCTION", fg="yellow")
            console.echo("  - USB/REPL disabled at boot")
            console.echo("  - Enabled after PIN entry")
        elif version == "0100900001":
            console.secho("Build type: DEBUG", fg="green")
            console.echo("  - USB/REPL enabled by default")
            console.echo("  - Runs hardwaretest.py")
        else:
            console.secho("Build type: UNKNOWN", fg="cyan")
            console.echo(f"  - Version: {version}")
    else:
        console.secho("No version tag found", fg="red")


def flash_analyze(file: str):
    """Analyze firmware file layout.

    Shows code regions vs zero-padded areas. Useful for understanding
    what will be written to flash and whether filesystem is preserved.

    \b
    Examples:
      disco flash analyze firmware.bin
      disco flash analyze upy-f469disco.bin
    """
    file = os.path.abspath(file)
    size = os.path.getsize(file)

    console.secho("=== Firmware Analysis ===", fg="blue")
    console.echo(f"File: {file}")
    console.echo(f"Size: {size:,} bytes ({size/1024:.1f} KB)")
    console.echo()

    regions = flash_backend.analyze_firmware(file)
    internal_zeros = flash_backend.has_internal_zeros(regions)

    code_bytes = flash_backend.calculate_code_bytes(regions)
    zero_bytes = sum(end - start for start, end, has_data in regions if not has_data)

    console.secho("Regions:", fg="cyan")
    code_seen = False
    for start, end, has_data in regions:
        region_size = end - start
        if has_data:
            code_seen = True
            console.echo(f"  0x{start:08x} - 0x{end:08x}: {region_size:>8,} bytes  [CODE]")
        else:
            idx = regions.index((start, end, has_data))
            more_code_after = any(hd for _, _, hd in regions[idx + 1:])
            if code_seen and more_code_after:
                console.secho(
                    f"  0x{start:08x} - 0x{end:08x}: {region_size:>8,} bytes  [ZEROS - preserved area]",
                    fg="yellow"
                )
            else:
                console.echo(f"  0x{start:08x} - 0x{end:08x}: {region_size:>8,} bytes  [ZEROS]")

    console.echo()
    console.echo(f"Code:  {code_bytes:,} bytes ({code_bytes/1024:.1f} KB)")
    console.echo(f"Zeros: {zero_bytes:,} bytes ({zero_bytes/1024:.1f} KB)")

    if internal_zeros:
        console.echo()
        console.secho("Warning: Data preservation detected:", fg="yellow")
        console.echo("  This firmware has zeros between code regions.")
        console.echo("  Existing flash data in zero regions will NOT be overwritten.")
        console.echo("  (Typically used to preserve filesystem during updates)")
        console.echo()
        console.echo("  OpenOCD verify will report 'mismatch' for these regions.")
        console.echo("  Use 'disco flash verify --smart' after programming.")


def flash_read(file: str, addr: str, size: str):
    """Read flash contents to file.

    \b
    Examples:
      disco flash read backup.bin                        # Full 2MB flash
      disco flash read firmware.bin --addr 0x08010000 --size 0x100000
    """
    file = os.path.abspath(file)

    # Parse address
    if addr.startswith("0x"):
        addr_int = int(addr, 16)
    else:
        addr_int = int(addr)

    if size.startswith("0x"):
        byte_count = int(size, 16)
    else:
        byte_count = int(size)

    timeout = max(60, int(byte_count / (50 * 1024)) + 30)

    console.secho("=== Reading Flash ===", fg="blue")
    console.echo(f"Address: 0x{addr_int:08x}")
    console.echo(f"Size: {byte_count:,} bytes ({byte_count/1024:.1f} KB)")
    console.echo(f"File: {file}")
    console.echo(f"Timeout: {timeout}s")
    console.echo()

    with get_ocd().ensure_running():
        with cpu_backend.halted(get_ocd()):
            console.secho("Reading flash (this may take a while)...", fg="yellow")
            result = flash_backend.dump_image(get_ocd(), file, addr_int, byte_count, timeout=timeout)

            if result:
                console.echo(result)

            if os.path.exists(file):
                actual_size = os.path.getsize(file)
                if actual_size == byte_count:
                    console.secho(f"Read {actual_size:,} bytes to {file}", fg="green")
                else:
                    console.secho(f"Warning: Read {actual_size:,} bytes (expected {byte_count:,})", fg="yellow")
            else:
                console.secho("Failed to create output file", fg="red")


def flash_verify(file: str, addr: str | None, smart: bool, include_fs: bool):
    """Verify flash contents against file.

    By default uses smart verification: code regions must match, zero-padded
    gaps are skipped, and code in the record store (0x08008000-0x0800FFFF) is
    reported separately, because the firmware writes records there once it
    runs. Use --include-fs to fail on record store changes too, or --full for
    a strict byte-by-byte OpenOCD verify.

    \b
    Examples:
      disco flash verify firmware.bin
      disco flash verify firmware.bin --include-fs   # Record store must match too
      disco flash verify firmware.bin --full         # Strict verify
      disco flash verify bootloader.bin --addr 0x08000000
    """
    file = os.path.abspath(file)
    size = os.path.getsize(file)
    regions = flash_backend.analyze_firmware(file)
    internal_zeros = flash_backend.has_internal_zeros(regions)

    if addr is None:
        addr_int = flash_backend.detect_flash_address(regions, internal_zeros)
        addr_note = " (auto-detected)"
    else:
        addr_int = int(addr, 16) if addr.startswith("0x") else int(addr)
        addr_note = ""

    console.secho("=== Verifying Flash ===", fg="blue")
    console.echo(f"File: {file}")
    console.echo(f"Size: {size:,} bytes ({size/1024:.1f} KB)")
    console.echo(f"Address: 0x{addr_int:08x}{addr_note}")
    console.echo(f"Mode: {'smart (code regions only)' if smart else 'full (strict)'}")
    console.echo()

    with get_ocd().ensure_running():
        if smart and internal_zeros:
            result = flash_backend.verify_regions(get_ocd(), file, addr_int)
        else:
            result = {"code": flash_backend.verify_firmware(get_ocd(), file, addr_int, smart), "fs": None}

    if result["fs"] is True:
        console.echo("Record store: unchanged since flashing")
    elif result["fs"] is False:
        console.secho("Record store: changed since flashing (expected once the firmware has run)", fg="yellow")

    if result["code"] and not (include_fs and result["fs"] is False):
        console.secho("Verification PASSED!", fg="green")
        return
    console.secho("Verification FAILED!", fg="red")
    if result["code"]:
        console.echo("Code regions match; only the record store differs (--include-fs).")
    elif internal_zeros and not smart:
        console.echo()
        console.secho("Hint: File has zeros between code regions.", fg="yellow")
        console.echo("Use 'disco flash verify --smart' to skip these areas.")
    raise SystemExit(1)


def flash_erase():
    """Mass erase flash (DANGEROUS)."""
    console.secho("WARNING: This will erase all flash memory!", fg="red")
    if not console.confirm("Type 'y' to confirm"):
        console.echo("Aborted")
        return

    with get_ocd().ensure_running():
        with cpu_backend.halted(get_ocd()):
            console.echo(flash_backend.erase_all(get_ocd()))
            console.secho("Flash erased", fg="green")


def flash_rdp():
    """Show current read protection (RDP) level.

    \b
    RDP Levels:
      0 = No protection (default)
      1 = Flash protected, debug restricted (recoverable via mass erase)
      2 = PERMANENT - debug disabled forever (device bricked for debugging)
    """
    with get_ocd().ensure_running():
        console.secho("=== Read Protection Status ===", fg="blue")
        output = flash_backend.read_option_bytes(get_ocd())
        level = flash_backend.parse_rdp_level(output)

    if level is None:
        console.echo(f"Raw output: {output}")
        console.secho("Could not parse RDP level", fg="red")
        return

    if level == 0:
        console.secho("RDP Level 0 - No protection", fg="green")
        console.echo("  Flash readable via debug interface")
    elif level == 1:
        console.secho("RDP Level 1 - Protected", fg="yellow")
        console.echo("  Flash protected from debug read")
        console.echo("  Use 'disco flash unlock' to remove (causes mass erase)")
    elif level == 2:
        console.secho("RDP Level 2 - PERMANENTLY LOCKED", fg="red")
        console.echo("  Debug interface permanently disabled")
        console.echo("  CANNOT be unlocked - device is bricked for debugging")


def flash_unlock():
    """Remove flash read protection (RDP Level 1 -> 0).

    WARNING: This causes a MASS ERASE of all flash memory!

    Use this to recover a device with RDP Level 1 enabled.
    After unlocking, you must power cycle the board.

    \b
    RDP Level 2 cannot be unlocked - it is permanent.
    """
    with get_ocd().ensure_running():
        console.secho("=== Flash Unlock (Remove RDP) ===", fg="blue")

        # Check current RDP level
        output = flash_backend.read_option_bytes(get_ocd())
        level = flash_backend.parse_rdp_level(output)

        if level is None:
            console.echo(f"Raw output: {output}")
            raise console.CliError("Could not determine current RDP level")

        if level == 0:
            console.secho("Device is already unlocked (RDP Level 0)", fg="green")
            return

        if level == 2:
            console.secho("RDP Level 2 - PERMANENTLY LOCKED", fg="red")
            raise console.CliError(
                "Cannot unlock RDP Level 2 - device is permanently locked.\n"
                "Debug interface is disabled forever."
            )

        # Level 1 - can unlock but requires mass erase
        console.secho("Current: RDP Level 1 (protected)", fg="yellow")
        console.echo()
        console.secho("WARNING: Unlocking will cause MASS ERASE!", fg="red", bold=True)
        console.echo("  - All flash memory will be erased")
        console.echo("  - Bootloader, firmware, filesystem - ALL GONE")
        console.echo("  - You will need to reflash everything")
        console.echo()

        if not console.confirm("Proceed with unlock and mass erase?"):
            console.echo("Aborted")
            return

        console.secho("Unlocking...", fg="yellow")
        result = flash_backend.unlock_rdp(get_ocd())
        console.echo(result)

    console.echo()
    console.secho("Unlock command sent.", fg="green")
    console.secho("IMPORTANT: Power cycle the board now!", fg="yellow", bold=True)
    console.echo("  Unplug USB and power, then reconnect.")


def flash_lock():
    """Enable flash read protection (RDP Level 0 -> 1).

    WARNING: After locking, flash cannot be read via debug interface.
    Unlocking requires mass erase (all data lost).

    Use this for production devices to protect firmware.
    After locking, you must power cycle the board.

    \b
    Note: This sets RDP Level 1, NOT Level 2.
    Level 2 (permanent lock) is intentionally not supported.
    """
    with get_ocd().ensure_running():
        console.secho("=== Flash Lock (Enable RDP) ===", fg="blue")

        # Check current RDP level
        output = flash_backend.read_option_bytes(get_ocd())
        level = flash_backend.parse_rdp_level(output)

        if level is None:
            console.echo(f"Raw output: {output}")
            raise console.CliError("Could not determine current RDP level")

        if level == 1:
            console.secho("Device is already locked (RDP Level 1)", fg="yellow")
            return

        if level == 2:
            console.secho("Device is permanently locked (RDP Level 2)", fg="red")
            return

        # Level 0 - can lock
        console.secho("Current: RDP Level 0 (no protection)", fg="green")
        console.echo()
        console.secho("WARNING: After locking:", fg="yellow")
        console.echo("  - Flash cannot be read via debug interface")
        console.echo("  - Unlocking requires MASS ERASE (all data lost)")
        console.echo("  - This sets RDP Level 1 (recoverable)")
        console.echo()

        if not console.confirm("Proceed with locking?"):
            console.echo("Aborted")
            return

        console.secho("Locking...", fg="yellow")
        result = flash_backend.lock_rdp(get_ocd())
        console.echo(result)

    console.echo()
    console.secho("Lock command sent.", fg="green")
    console.secho("IMPORTANT: Power cycle the board now!", fg="yellow", bold=True)
    console.echo("  Unplug USB and power, then reconnect.")

def flash_program(file: str, addr: str | None, force: bool, verify: bool, reset: bool, timeout: int):
    """Program firmware to flash.

    Analyzes firmware layout before programming. Zero regions between code
    sections won't overwrite existing flash data (preserves filesystem).

    Flash address is auto-detected based on firmware layout:
      - Initial/full images (with bootloader) -> 0x08000000
      - Upgrade images (application only) -> 0x08010000

    Use --addr to override, requires --force if it conflicts with auto-detect.

    \b
    Note on verification:
      Files with zero preservation gaps are verified automatically with
      region-aware reads instead of OpenOCD's strict byte-by-byte comparison.
    """
    file = os.path.abspath(file)
    size = os.path.getsize(file)

    regions = flash_backend.analyze_firmware(file)
    code_regions = flash_backend.get_code_regions(regions)
    internal_zeros = flash_backend.has_internal_zeros(regions)
    code_bytes = flash_backend.calculate_code_bytes(regions)

    # Auto-detect flash address
    detected_addr = flash_backend.detect_flash_address(regions, internal_zeros)

    # Handle user-provided address
    if addr is not None:
        addr_int = int(addr, 16) if addr.startswith("0x") else int(addr)
        if addr_int != detected_addr and not force:
            raise console.CliError(
                f"Address mismatch: --addr=0x{addr_int:08x} but detected 0x{detected_addr:08x}\n"
                f"Use --force to override auto-detection"
            )
    else:
        addr_int = detected_addr

    console.secho("=== Programming Firmware ===", fg="blue")
    console.echo(f"File: {file}")
    console.echo(f"Size: {size:,} bytes ({size/1024:.1f} KB)")
    console.echo(f"Code: {code_bytes:,} bytes in {len(code_regions)} region(s)")
    addr_source = "auto-detected" if addr is None else ("forced" if force else "user")
    console.echo(f"Address: 0x{addr_int:08x} ({addr_source})")
    console.echo(f"Timeout: {timeout}s" if timeout else "Timeout: auto")

    if internal_zeros:
        console.echo()
        console.secho("Data preservation: YES", fg="yellow")
        console.echo("  Zeros between code regions - existing data preserved.")
        if verify:
            console.echo("  Verification: region-aware.")
    console.echo()

    console.secho("Programming in progress (this may take a while)...", fg="yellow")

    with get_ocd().ensure_running():
        if verify and internal_zeros:
            try:
                success = flash_backend.program_firmware(
                    get_ocd(),
                    file,
                    addr_int,
                    verify=False,
                    reset=False,
                    timeout=timeout,
                )
                if success:
                    result = flash_backend.verify_regions(
                        get_ocd(),
                        file,
                        addr_int,
                        resume=False,
                    )
                    success = result["code"] and result["fs"] is not False
            finally:
                if reset:
                    cpu_backend.reset_run(get_ocd())
        else:
            success = flash_backend.program_firmware(
                get_ocd(),
                file,
                addr_int,
                verify,
                reset,
                timeout,
            )

    if success:
        console.secho("Programming complete!", fg="green")
        return
    raise console.CliError("Internal firmware programming or verification failed")
