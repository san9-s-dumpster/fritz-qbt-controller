# Credits

## DOCSight

[DOCSight](https://github.com/itsDNNS/docsight), by Dennis Braun (`itsDNNS`) and
contributors, provided the implementation reference used to understand the
FRITZ!Box cable segment interface for this project.

The following upstream files were inspected on 2026-10-09:

- [FRITZ!Box authentication](https://github.com/itsDNNS/docsight/blob/main/app/fritzbox.py):
  AVM SID login and the modern PBKDF2 / legacy MD5 challenge-response flow.
- [Segment utilization collector](https://github.com/itsDNNS/docsight/blob/main/app/collectors/segment_utilization.py):
  `/api/v0/monitor/segment/0`, the `AVM-SID` authorization header, the paired
  `total`/`own` arrays, and reconstruction of timestamps from `lastSampleTime`
  and `sampleInterval`.

This controller's FRITZ!Box client is a separate implementation using Python's
standard library. DOCSight was consulted as a protocol reference; no DOCSight
source files are bundled and DOCSight is not a runtime dependency. The
qBittorrent integration, control policies, window measurements and safeguards
were implemented for this project. Authentication was also checked against
[AVM's Session-ID technical note](https://fritz.support/resources/HTTP_Session-ID_DE.pdf).
See [router-interface.md](docs/router-interface.md) for the detailed findings.

DOCSight's upstream [MIT license](https://github.com/itsDNNS/docsight/blob/main/LICENSE)
identifies its copyright holder as **Copyright (c) 2026 Dennis Braun**. This
acknowledgment describes the upstream reference and its license; it does not
assign a license to this controller.
