# Architecture Decision Records

Short records of the non-obvious decisions behind this project, so future
maintainers understand *why* the code is shaped the way it is. Each record uses
the format: **Context / Decision / Consequences**.

The commit hashes and the `legacy/*` branches cited in these records belong to
the development history before publication, kept in the laboratory's internal
repository; the public history starts at the publication commit.

| ADR | Title | Status |
|-----|-------|--------|
| [0001](0001-timestamping-via-ppk2-digital-channels.md) | Timestamping via the PPK2 digital channels | Accepted (its `--no-pps-ptp` rate: 0008) |
| [0002](0002-ppk2-driver-as-gpl-submodule.md) | PPK2 driver as a separate GPL-2.0 submodule | Accepted (phase 1), amended 2026-11-12 (the license position); phase 2: 0025 |
| [0003](0003-freeze-measurement-core.md) | Freeze the measurement core; optimize only the output path | Accepted (amended by 0010, 0026) |
| [0004](0004-opt-in-hardware-test-tiers.md) | Opt-in hardware test tiers | Accepted, amended 2026-10-22 (bench validation by V1); CI platform: 0025 |
| [0005](0005-validate-first-unix-timestamp.md) | Validate the first decoded Unix time against the local clock | Accepted (revised by 0015) |
| [0006](0006-containerized-socket-service.md) | Containerized socket service wrapping the CLI | Accepted (amended by 0011) |
| [0007](0007-default-ampere-meter-mode.md) | Default to ampere-meter mode (fail-safe) | Accepted |
| [0008](0008-selectable-rate-no-pps-ptp.md) | Selectable sampling rate in `--no-pps-ptp` mode | Accepted |
| [0009](0009-keep-increment-only-timestamp-correction.md) | Keep the increment-only timestamp correction; warn on likely drift | Superseded by 0015 |
| [0010](0010-bind-decode-constants-per-buffer.md) | Allow non-arithmetic optimization of the decode path, gated by a golden master | Accepted (amends 0003) |
| [0011](0011-power-only-as-a-control-command.md) | Power-only as a control command | Accepted (amends 0006; amended by 0014, 0020) |
| [0012](0012-frame-the-unix-time-decoder-from-the-protocol.md) | Frame the Unix-time decoder from the protocol, not from chunk shape | Accepted |
| [0013](0013-multi-driver-monitoring-architecture.md) | Multi-driver monitoring architecture (PPK2, PicoScope MSO) | Accepted (amended by 0021, 0023, 0026) |
| [0014](0014-hold-dut-power-across-acquisitions.md) | Hold DUT power across acquisitions | Accepted (amends 0011; amended by 0020) |
| [0015](0015-label-seconds-from-the-pps-count.md) | Label each second from the PPS count, judge frames by their read time | Accepted, implemented (revises 0005, supersedes 0009); amended 2026-12-19 (a single missed PPS edge split into two seconds; labels counted from the last period written) |
| [0016](0016-archive-install-and-one-ptp-stack.md) | Install from an archive; the PPS/PTP stack on the host or in the container, never split | Accepted, implemented (amended by 0022) |
| [0017](0017-end-a-pps-ptp-acquisition-without-pps.md) | End a PPS/PTP acquisition that sees no PPS edge | Accepted, implemented; amended 2026-12-16 (also one whose labels never anchor on a D1 Unix time) |
| [0018](0018-end-a-run-with-its-stream-and-count-its-rows.md) | A run ends with its stream; its row count tells a consumer it has every row | Accepted, implemented |
| [0019](0019-install-wizard-in-a-self-extracting-file.md) | An install wizard in one self-extracting file, offering only what the host can use | Accepted, implemented; amendments 1 (2026-10-20), 2 (2026-11-06, not bench-validated), 3 (2026-12-03), 4 (2026-12-06), 5 (2026-12-07 to 2026-12-11) and 6 (2026-12-22) |
| [0020](0020-stop-ends-acquisitions-power-off-ends-dut-power.md) | `stop` ends an acquisition only; `power_off` ends the DUT power | Accepted, implemented (amends 0011, 0014) |
| [0021](0021-record-drivers.md) | Record drivers: a driver that timestamps and formats its own lines | Accepted, implemented (amends 0013; addenda A1: the installers, A2: the first `-s` bucket; amended by 0023) |
| [0022](0022-pps-ptp-stack-in-its-own-container.md) | The PPS/PTP stack in a container of its own | Accepted, implemented, not bench-validated (amends 0016); amended 2026-12-13 (one tini) |
| [0023](0023-driver-neutral-configuration.md) | Driver-neutral configuration and channel selection | Accepted, implemented (amends 0013, 0021) |
| [0024](0024-mcp39f-accumulation-interval-parameter.md) | MCP39F511N: the accumulation interval as a parameter | Accepted, implemented in the driver and monitoring, bench-validated (reverses the MCP39F driver's read-only policy for one register; addendum A1: N picked by `-s`; A2: monitoring's run start) |
| [0025](0025-publish-on-github.md) | Publish on GitHub: a fresh history, GitHub Actions on a self-hosted runner, the release's `.run` | Accepted, workflows in place (completes 0002's phase 2; CI of 0004) |
| [0026](0026-spread-each-pps-period-over-its-second.md) | Spread each PPS period's samples over its second | Accepted, implemented, bench-validated (amends 0003, 0013); amended 2026-12-12 (cached offsets, rows only for written periods) and 2026-12-16 (non-finite samples written) |
