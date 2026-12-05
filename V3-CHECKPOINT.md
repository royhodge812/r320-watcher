# R320 Watcher V3 — checkpoint

Deployed: Wed Dec 2, 2026 ~20:22 EST (R320 clock; ~19:22 CST) by the V3 build.
Page: http://100.102.218.117:8102/ (tailnet) and http://192.168.1.155:8102/ (LAN).

## What changed (V2 -> V3)

1. **Measured power (the core ask).** The BMC power sensor reads live via
   local IPMI (`ipmitool sensor list`, /dev/ipmi0 — no network, no iDRAC
   license). First readings: **84 W, 116–120 V × 0.80 A** (voltage wanders
   a little; watts rock-steady at 84). At $0.14/kWh that is **$0.28/day,
   ~$103/year projected** — cheaper than the modeled $0.43/day / ~$157/yr.
   `pve_reader.py` stores watts/volts/amps in every 5-min sample and
   accumulates kWh + $ in `power_energy.json` (total / today / this month,
   energy-weighted avg watts, $/day, $/year projection). Intervals capped
   at 10 min so a collector gap is never billed at the last reading.
   `rollup.py` switches window power costs to the measured $/day rate once
   an hour of measured data exists (`cost_basis: "measured"` in
   rollups.json; still "modeled" at deploy — flips automatically).
2. **Cost panel, measured.** Watts now, kWh + $ today, kWh + $ this month,
   $/day and $/year projection — every figure labeled MEASURED, with the
   modeled numbers kept only as a labeled fallback if the sensor dies.
   The panel notes the sensor reads board power and wall power runs a
   little higher (PSU losses); a plug-in meter is the final check.
3. **Road to break-even panel (new).** 24h hour-by-hour chart: per-hour
   demo money (green bars) and power cost (orange bars) with cumulative
   running-total lines and a break-even dot where cumulative money first
   passes cumulative cost. Shows the annual cost to beat (~$103/yr
   measured), measured cost so far, real revenue ($0 — no clients yet),
   per-VM live effective rates, and a what-if ("client-months to cover
   the year") that shares the demo pricing model.
4. **Demo money meter — load-scaled pricing (SIMULATED).** Each running
   VM's effective $/hr = base $0.01/hr + $0.02/hr per vCPU burned +
   $0.005/hr per GB of RAM held, from the VM's own live CPU/memory
   readings — so the rate moves with the load (live: VM 100 ~$0.047/hr,
   VM 102 ~$0.041/hr, VM 101 idle ~$0.018/hr). Accrual only while a VM
   runs; stopped VMs accrue nothing. Configurable on the page (three
   inputs, POST /api/demo_rates, validated 0–10, past hours keep the
   rates they accrued at). Everything labeled SIMULATED — demo rates,
   not real prices; real VM pricing is suspended/unconfirmed. No
   invoices, no charges, no client data. The MONEY MADE rail card shows
   the 24h demo total (labeled SIMULATED) until real ledger revenue
   exists, when it switches to the real number.
5. **Two new host cards (top row).** Public IP: **70.116.177.214
   (Spectrum / Garwin IT Networks)** via ip-api.com, cached, re-checked
   hourly. Swarm: **Tailscale online 100.102.218.117, 3 peers · WireGuard
   mesh: not joined yet** — verified live (`tailscale status`, `wg show`
   empty, no wgmesh process; the mesh software isn't built yet, and the
   R320 is node #1 when it is). The card says "not joined yet" plainly
   rather than guessing.
6. **Emergency reserve panel moved to the bottom** of the page (same 2%
   floor / 5% target logic, unchanged).
7. **V3 rename + tidy.** "R320 watcher v3" in the title, header, service
   descriptions, and all module docstrings. No redesign; globe, gauges,
   and charts behave as before.

## Files changed (all in /opt/r320-watcher/)
- pve_reader.py (measured power, public IP, swarm, energy + demo accrual)
- rollup.py (measured $/day rate when available)
- dashboard_server.py (/api/power, /api/demo_rates GET+POST, /api/demo_ledger)
- dashboard.html (v3, cards, cost panel, break-even panel, reserve move)
- collect.sh, mark_test_start.sh, fast_sampler.py, live_conn_sampler.py,
  net_ids_reader.py, r320-watcher-*.service/.timer (v2->v3 strings only)

## New data files (/var/lib/r320-watcher/)
- power_energy.json, demo_rates.json, demo_ledger.json, public_ip.json

## Verification (all live, Dec 2 evening)
- Unit tests on the R320: test-power 18/18, test-demo (load-scaled
  pricing) all pass, test-swarm 15/15. JS syntax checked with node.
- Manual collect: power 84.0 W (116–120 V x 0.80 A); demo accrual live
  (VM 101 $0.000573, VM 100 $0.001491, VM 102 $0.001316 over a 115 s
  interval; power cost $0.000376 in the same interval).
- Dashboard restarted as "R320 watcher v3"; LAN + tailnet pages 200
  (verified from the x390 and on-host); /api/power, /api/demo_rates,
  /api/demo_ledger serving; POST /api/demo_rates accepts valid saves and
  refuses negative/string values.
- Page checks: "R320 watcher v3" x2, "Road to break-even" x2, "SIMULATED"
  x9, reserve after the connections table, 0 "watcher v2" remnants.
- Load test untouched: VMs 100/101/102 running on original PIDs
  (3441/10114/12710); temp watchdog running, max 44.0 C, 0 events.
- NOT verified: a visual screenshot (no live browser in this session).
  Direct tailnet curl from the builder VM failed (page 000) during a
  Tailscale tunnel flap; the x390 and on-host checks prove the service
  answers on both URLs.

## Rollback
- Full tree: /var/lib/r320-watcher/backups/watcher-pre-v3-20261202.tar.gz
  (sha256 2e4e8c75f25b1951653657eec97dd09395cc1f5422fdc56180da896574e2e254)
- Per-file: /opt/r320-watcher/*.pre-v3-20261202
- Restore: `sudo tar xzf <tarball> -C /opt` (or copy the .pre-v3 files
  back), then `sudo systemctl restart r320-watcher-dashboard` and let
  the 5-min timer resume collects. The new data files (power_energy,
  demo_rates, demo_ledger, public_ip) are inert under V2 — delete them
  or leave them; V2 never reads them.

## V3b — Black Mesh peer list + Network / Disk / Power cards (Dec 2 ~19:41)
- Swarm card renamed "Black Mesh" (Roy's nickname). It lists every
  tailnet peer live from `tailscale status`, each with a small stroke
  device icon (rack / laptop / VM cube / flip phone, same style as the
  network-map artifact), shorthand name, tailnet IP, a mesh-address
  slot, and live status. Order: this node first, then online peers,
  then offline, alphabetical. Peer shorthands live in
  /var/lib/r320-watcher/peer-names.json (keyed by tailnet hostname);
  an unknown peer keeps its tailnet name, never a guessed identity.
  Rows: R320 (this node, 100.102.218.117) · muse (100.83.226.85, via
  DERP relay "nyc") · x390 (100.80.185.6, ThinkPad X390) · Roy's
  Z Flip5 (100.102.9.64, tailnet name danes-z-flip5 shown small — a
  leftover from Dane's ownership; the tailnet peer was NOT renamed).
  The phone row reads "Tailscale: offline" — the Tailscale link being
  down, never "phone offline" (Roy messages from it over the regular
  internet). It was online briefly mid-build (direct) and offline
  again at deploy; the dimmed offline rendering is unit-tested.
- WireGuard mesh is LIVE since the bootstrap (wg0, R320 10.66.0.1, 1
  peer, handshake ~3 min), so the card now reads "In the swarm" with
  the mesh state in the subtitle. The per-peer mesh column still shows
  "mesh —": filling it needs the mesh controller's peer registry
  (wgmesh-coordinator :8080; its / and /peers routes 404 — routes not
  yet mapped) to link WG public keys to names. The column is built
  and ready; no redesign needed when the registry is wired in.
- Three new host cards, same row: Network (live 5-min avg throughput
  on nic1 from byte counters, state in net_throughput.json; ceiling
  94.8 down / 22.2 up Mbps, Spectrum measured Oct 21, labeled as
  such); Disk (local-lvm live from the Proxmox storage API: 24.3 GB
  used of 337.9 GB, 7.2%; SMART live via smartctl on /dev/sda:
  PASSED, "OK — aging, watch it", 62,495 hrs, 176 reallocated, 24
  offline-uncorrectable, 26 C — audit figures are the fallback only,
  labeled last-known Oct 21); Power (84 W measured + $0.28/day ·
  $103/yr from /api/power; the cost panel keeps the detail).
- Backups: /opt/r320-watcher/{pve_reader.py,dashboard.html}.pre-v3b-20261202.
- Verification: local unit checks pass (swarm parsing incl. the
  empty-OS muse row, peer mapping, throughput math, SMART parse);
  JS syntax checked with node; manual collect + check-once live;
  card-building logic simulated in node against the real /api/pve
  payload (4 rows, correct order, icons, offline dimming). LAN +
  tailnet pages 200 with the new cards; /api/pve carries swarm
  peers_list, net, disk. Load test untouched (VMs on original PIDs;
  temp watchdog max 44 C, 0 events). NOT verified: a true browser
  render (no live browser in this session) — same as V3.
- Rollback for v3b: copy the .pre-v3b-20261202 files back, restart
  r320-watcher-dashboard.service. (peer-names.json and
  net_throughput.json are inert under V3 — the dashboard ignores
  unknown host fields.)

## v3c — 2026-12-02 ~20:55 EST: peer state by reachability, Black Mesh
## globe filter, Matrix pins, condensed swarm card
- Peer state is now reachability, not the active flag (the old code
  read "-" in `tailscale status` as offline; "-" means IDLE). The
  collector pings each peer once per 5-min collect (`tailscale ping`,
  3s timeout) and cross-checks the control-plane `Online` flag from
  `tailscale status --json`: ping answers -> online ("active"/"idle"
  + latency); ping silent but control-plane Online -> online, "idle ·
  no ping reply"; ping silent AND control-plane offline -> offline
  ("Tailscale: offline"); no data at all -> "unknown" ("state
  unknown", never dimmed, never guessed). Payload gains per peer:
  `state` (online/offline/unknown) + `latency_ms`. Live at deploy:
  R320 this node; Roy's Z Flip5 online · active · 47 ms; muse
  online · idle · no ping reply; x390 online · active · 141 ms.
  (Latency varies per collect: 4 ms / 47 ms seen for the phone.)
- WireGuard: `wg show` now yields `wireguard.peers_list` per peer
  (mesh_ip, endpoint, last_handshake). Live: 1 peer, 10.66.0.2 via
  192.168.1.150:51820, handshake 1m52s. The per-peer mesh column on
  the card still reads "mesh —": filling it needs the controller's
  peer registry (no /peers route yet); nothing hardcoded.
- Black Mesh globe chip (alongside All / VMs only / per-VM, same
  style; choice persists in localStorage `r320-globe-filter`).
  Mesh mode shows ONLY mesh nodes + mesh links + the latest Matrix
  event from each mesh node; VM markers, tailnet-only peers, and
  non-mesh arcs hide. Mesh nodes/links come live from the same swarm
  data (wg peers_list); new nodes appear on the next collect. Mesh
  peers sit at a fixed offset point near Robstown (localPoint, hashed
  by mesh IP) — their real locations are not known yet; the R320
  itself is the Robstown pin, so it gets links but no extra marker.
  Mesh node labels are mesh IPs for now (friendly names need the
  controller registry). The mesh layer is opt-in: "all" is unchanged
  except Matrix pins (see below).
- Matrix input feed wired into the globe: the collector reads
  /home/muse/matrix/inputs-feed.json each collect into
  host.matrix_inputs (missing/invalid file -> no events, never an
  error). Latest event per node pins on the globe: node name +
  location + last text (truncated at 40 chars). A claimed name
  shows as CLAIMED; a name shows as verified (✓) only when
  verified_identity is non-null (null for everything right now — no
  verification layer exists yet). Location resolves from numeric
  lat/lon in the feed, else "Robstown, TX" -> the known pin (offset);
  any other place gets no pin, never guessed. Pins show in "all"
  and in mesh mode (mesh nodes only there). Feed live at deploy:
  0 events (no replies typed yet) — pins appear with the first reply.
- Black Mesh card condensed (same info, tidier): inline header
  ("Black Mesh — In the swarm — Tailscale … · WG mesh …"), peer list
  as a 2-column grid (1 column under 760px), denser rows (0.88em,
  16px icons, wrapping allowed). The card is now a full-width strip
  of its own row (class swarm-card, flex 1 1 100%), so it no longer
  towers over the single-value cards; the other cards form even rows.
  No peer information removed: shorthand, tailnet IP, mesh slot,
  status, device icon all still on every row.
- Backups: /opt/r320-watcher/{pve_reader.py,dashboard.html}.pre-v3c-20261202.
- Verification: stub tests 15/15 (fake tailscale/wg/ip incl. offline
  + unknown + no-ping-reply cases, wg peers_list, matrix feed incl.
  missing file); dashboard JS syntax checked with node; filter +
  pin logic simulated in node against the real /api/pve payload
  (20/20 checks: mesh/all/vms/vm visibility, mesh set, pin
  resolution, CLAIMED vs verified labels); manual collect +
  check-once live; LAN + tailnet pages 200 with all new markers;
  /api/pve carries swarm peers_list (with state/latency_ms),
  wireguard.peers_list, matrix_inputs. Load test untouched (VMs on
  original PIDs 3441/10114/12710; temp watchdog running, max 44 C,
  0 events; rain green on tty3). NOT verified: a true browser render
  (no live browser in this session) — Roy's eyeball is the final
  judge, for the filter view, the Matrix pins, and the condensed card.
- Rollback for v3c: copy the .pre-v3c-20261202 files back, restart
  r320-watcher-dashboard.service.

## v3d — globe label fixes + fundraiser thermometer + heartbeat (Dec 2 ~21:10, dashboard :8102)

Backup: `/opt/r320-watcher/dashboard.html.pre-v3d-20261202`. Rollback = copy it back, restart `r320-watcher-dashboard.service`. Staging + patch + tests: `~/workspace/r320-v3d/` (apply_v3d.py, test_v3d.js — 36/36 pass, dashboard.patched.html).

### Globe fix 1 — duplicate "mesh 10.66.0.2" label (Roy's photo, Dec 2 ~20:02)
Root cause: one mesh peer was labeled TWICE — its WireGuard arc AND its mesh node both created a label element with identical text at the same offset point near Robstown. Fix: mesh arcs carry no label (the node labels the peer). Guarded in three places: arc creation (no makeLabelEl), positionGlobeLabels (mesh arcs skipped), 2D fallback (mesh arc labels skipped). Exactly one label per mesh node; nothing hardcoded.

### Globe fix 2 — "r320 — (no text)" Matrix pin (Roy's photo, Dec 2 ~20:02)
Root cause: the inputs feed was NOT empty — a 15-minute message timed out at 20:00:12 and logged a dismiss event with empty text, and the globe pinned every event regardless of text. Fix: events with no text are skipped (the first pin appears only with the first real reply); matrixLabel can no longer emit "(no text)" at all. The only remaining "(no text)" string in the file is a code comment.

### Fundraiser thermometer — "Today's fundraiser, will today pay for itself?"
New section right after the Road to break-even panel. Goal = one full day of power at the MEASURED daily rate ($0.28/day); progress = today's SIMULATED demo money from the ledger (live: $0.08 of $0.28, 28%, $0.20 to go at deploy). Bar fills through the day and resets at midnight; the ~$103/yr annual cost is shown as context, not the bar. All figures from the live demo ledger + measured power data; nothing invented.

### Heartbeat under the emergency reserve
ECG-style trace under the reserve panel, driven by the LIVE worst free figure (min of free CPU/mem) on every collect — never a fake animation. Steady (~60 bpm) above 20% free; racing faster as the reserve drains toward 5% (live at deploy: free CPU 7.9%, free mem 56.4% → racing, ~133 bpm); flatline — CARDIAC ARREST — at or below 5% free. The arrest state carries the manual response plainly: "Kill what's eating it and bring the node back to 70–80% free" (Roy's standing definition of normal operating capacity), with the current free figures and the gap to 70% shown. Manual only — no automatic killing (it would break the load test). The panel says it; a human does it. Labeled plainly; a note states it is a picture of the reserve state, not a medical or hardware reading. Reduced-motion browsers get a static frame instead of the scrolling trace.

### Verification
- node --check on the extracted page script: OK.
- test_v3d.js: 36/36 against the real live payloads (mesh dedupe, textless-event gating, fundraiser math, heartbeat mapping 75%→steady 60 / 11.6%→racing 110 / 7.9%→racing 133 / 5%→arrest, ECG wave shape, response wording, no auto-kill).
- Live after deploy: dashboard service active; LAN :8102 HTTP 200; /api/pve serving (host CPU 92.1%, mem 43.6%; wg joined, peer 10.66.0.2; matrix events 1 — the textless dismiss, now unpinned).
- Load test untouched (VMs on original PIDs; temp watchdog running).
- Not verified: no true browser render in this session — Roy's glance is the final judge on the globe labels, the thermometer, and the heartbeat.
