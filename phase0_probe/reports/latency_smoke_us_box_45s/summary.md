# Three-venue latency probe — 45 s (55 s incl. shutdown), 45 samples — US-East box smoke run, 2026-12-01 01:20 MYT

Arcus clock offset 0 ms (rtt 179 ms). HL / Lighter latencies are NOT clock-corrected (NTP!).

| book | % ready | lat p50 | p95 | p99 | max | Lighter engine lag p50 / p95 |
|---|---|---|---|---|---|---|
| arcus:BTC | 97.8 | 99 | 212 | 231 | 231 |  /  |
| arcus:CRCL | 97.8 | 100 | 217 | 227 | 227 |  /  |
| arcus:DRAM | 100.0 | 109 | 216 | 228 | 228 |  /  |
| arcus:INTC | 97.8 | 103 | 206 | 232 | 232 |  /  |
| arcus:MU | 97.8 | 85 | 190 | 226 | 226 |  /  |
| arcus:NBIS | 100.0 | 105 | 237 | 239 | 239 |  /  |
| arcus:NVDA | 100.0 | 89 | 202 | 221 | 221 |  /  |
| arcus:SNDK | 100.0 | 88 | 187 | 221 | 221 |  /  |
| hl:BTC | 100.0 | 335 | 429 | 624 | 624 |  /  |
| hl:CRCL | 100.0 | 327 | 540 | 558 | 558 |  /  |
| hl:DRAM | 100.0 | 360 | 465 | 634 | 634 |  /  |
| hl:INTC | 100.0 | 341 | 440 | 571 | 571 |  /  |
| hl:MU | 100.0 | 332 | 432 | 558 | 558 |  /  |
| hl:NBIS | 100.0 | 327 | 523 | 549 | 549 |  /  |
| hl:NVDA | 100.0 | 341 | 563 | 577 | 577 |  /  |
| hl:SNDK | 100.0 | 331 | 433 | 568 | 568 |  /  |
| lighter:BTC | 97.8 | 73 | 74 | 75 | 75 | 87 / 99 |
| lighter:CRCL | 100.0 | 73 | 74 | 363 | 363 | 96 / 132 |
| lighter:DRAM | 100.0 | 73 | 74 | 220 | 220 | 92 / 126 |
| lighter:INTC | 100.0 | 73 | 74 | 361 | 361 | 98 / 132 |
| lighter:MU | 100.0 | 73 | 74 | 267 | 267 | 99 / 134 |
| lighter:NBIS | 100.0 | 73 | 73 | 364 | 364 | 99 / 175 |
| lighter:NVDA | 100.0 | 73 | 74 | 75 | 75 | 88 / 122 |
| lighter:SNDK | 100.0 | 73 | 74 | 75 | 75 | 97 / 131 |

| mid diff | n | p05 bps | p50 bps | p95 bps |
|---|---|---|---|---|
| BTC:arcus-hl | 44 | -10.77 | -9.74 | -8.17 |
| BTC:arcus-lighter | 44 | -8.80 | -7.62 | -6.09 |
| BTC:hl-lighter | 44 | 0.30 | 2.14 | 3.38 |
| CRCL:arcus-hl | 44 | -15.71 | -11.17 | -8.27 |
| CRCL:arcus-lighter | 44 | -9.41 | -8.27 | -7.54 |
| CRCL:hl-lighter | 45 | 0.10 | 2.79 | 6.41 |
| DRAM:arcus-hl | 45 | -11.56 | -9.99 | -7.79 |
| DRAM:arcus-lighter | 45 | -7.31 | -6.09 | -4.63 |
| DRAM:hl-lighter | 45 | 1.83 | 3.65 | 4.63 |
| INTC:arcus-hl | 44 | -14.33 | -11.81 | -8.60 |
| INTC:arcus-lighter | 44 | -11.63 | -10.88 | -10.04 |
| INTC:hl-lighter | 45 | -3.03 | 0.76 | 3.37 |
| MU:arcus-hl | 44 | -4.73 | -2.72 | -0.50 |
| MU:arcus-lighter | 44 | -8.24 | -7.81 | -7.16 |
| MU:hl-lighter | 45 | -7.16 | -4.87 | -2.29 |
| NBIS:arcus-hl | 45 | -5.97 | -3.77 | -0.92 |
| NBIS:arcus-lighter | 45 | -9.19 | -8.67 | -8.15 |
| NBIS:hl-lighter | 45 | -8.25 | -5.05 | -2.39 |
| NVDA:arcus-hl | 45 | -11.19 | -9.22 | -7.89 |
| NVDA:arcus-lighter | 45 | -11.30 | -10.23 | -8.88 |
| NVDA:hl-lighter | 45 | -2.34 | -0.89 | 0.99 |
| SNDK:arcus-hl | 45 | -19.98 | -16.10 | -12.79 |
| SNDK:arcus-lighter | 45 | -10.56 | -9.99 | -8.89 |
| SNDK:hl-lighter | 45 | 3.33 | 6.12 | 10.00 |

Feeds: `{"arcus:NVDA": {"frames": 7232, "reconnects": 0, "gaps": 0, "integrity_errors": 0, "baseline_gap_resync": 1}, "arcus:SNDK": {"frames": 11425, "reconnects": 0, "gaps": 0, "integrity_errors": 0}, "arcus:DRAM": {"frames": 1828, "reconnects": 0, "gaps": 0, "integrity_errors": 0}, "arcus:MU": {"frames": 12989, "reconnects": 0, "gaps": 0, "integrity_errors": 0, "baseline_gap_resync": 1, "baseline_retry": 1}, "arcus:NBIS": {"frames": 5240, "reconnects": 0, "gaps": 0, "integrity_errors": 0}, "arcus:CRCL": {"frames": 3931, "reconnects": 0, "gaps": 0, "integrity_errors": 0, "baseline_gap_resync": 1, "baseline_retry": 2}, "arcus:INTC": {"frames": 3444, "reconnects": 0, "gaps": 0, "integrity_errors": 0, "baseline_gap_resync": 1}, "arcus:BTC": {"frames": 9229, "reconnects": 0, "gaps": 0, "integrity_errors": 0, "baseline_gap_resync": 1, "baseline_retry": 1}, "hl:NVDA": {"frames": 145, "reconnects": 0, "checks_ok": 1, "checks_bad": 0}, "hl:SNDK": {"frames": 145, "reconnects": 0, "checks_ok": 1, "checks_bad": 0}, "hl:DRAM": {"frames": 141, "reconnects": 0, "checks_ok": 1, "checks_bad": 0}, "hl:MU": {"frames": 109, "reconnects": 0, "checks_ok": 1, "checks_bad": 0}, "hl:NBIS": {"frames": 145, "reconnects": 0, "checks_ok": 1, "checks_bad": 0}, "hl:CRCL": {"frames": 133, "reconnects": 0, "checks_ok": 1, "checks_bad": 0}, "hl:INTC": {"frames": 131, "reconnects": 0, "checks_ok": 1, "checks_bad": 0}, "hl:BTC": {"frames": 145, "reconnects": 0, "checks_ok": 1, "checks_bad": 0}, "lighter": {"frames": 6338, "reconnects": 0, "gaps": 0, "integrity_errors": 0, "client_messages_sent": 24, "json_ping_sent": 0}}`

Task crashes: 0
