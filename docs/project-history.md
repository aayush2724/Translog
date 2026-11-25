# Project history

This phase table records how the project was built. See the [README](../README.md) for the current product and the [contributor guide](../CONTRIBUTING.md) for the code map.

## Implementation milestones

| Phase | Scope | Status |
|---|---|---|
| **1** | Architecture, domain contracts, ports, configuration | ✅ **COMPLETE** |
| **2** | Shipment normalization, merging, conflict detection, validation | ✅ **COMPLETE** |
| **3** | Email fixtures, conversation data, deterministic fixture source | ✅ **COMPLETE** |
| **4** | Qwen 3.7 Flash extraction contract | ✅ **COMPLETE** |
| **5** | Qwen 3.7 Flash + OpenRouter adapter | ✅ **COMPLETE** |
| **6** | Extraction → shipment → validation pipeline, clarification decision loop | ✅ **COMPLETE** |
| **7** | Email/thread correlation and clarification reply handling | ✅ **COMPLETE** |
| **8** | Simulated rate provider (local, credential-free) | ✅ **COMPLETE** |
| **9** | Rate normalization and eligibility filtering | ✅ **COMPLETE** |
| **10** | Fastest eligible rate selection | ✅ **COMPLETE** |
| **10.3–10.5** | Real Gmail inbound, reply correlation over a live mailbox | ✅ **COMPLETE** |
| **11** | Quotation-maker approval, outbound Gmail, quotation sending | ✅ **COMPLETE** |
| **11.5** | Durable state, browser UI, demonstration scoping | ✅ **COMPLETE** |
| **11.6** | Automatic mailbox ingestion, startup cutoff, operator console | ✅ **COMPLETE** |
| **—** | Real WebCargo rates via a browser worker, Redis job queue | ✅ **COMPLETE** |
| **—** | Many mailboxes, Goods Type, unit conversion, DG guard, sea-freight scope | ✅ **COMPLETE** |
| **—** | Railway deployment (web + worker) | ✅ **LIVE** |
| **12** | Client ACCEPT / REJECT workflow | Planned |
| — | WebCargo API adapter | Blocked on a published API contract |

New integrations arrive as an adapter behind an existing port plus one line in
`bootstrap`. No domain change is required for any of them.
