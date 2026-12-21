# Local observation node

`ingest_profile` takes a `profile` object with the ocean projection's snake-case fields and enum values. Supply `source` and `received_at_ms` alongside it. The node uses that receipt time in the sealed profile. Confidence defaults to 1.0. Profile envelopes carry the profile under `observation.vertical_profile`, with `source` and `confidence` alongside it. Pass the returned envelope and clock to `receive_profile`.

`encode_profile_summary` returns 168 bytes as 336 hexadecimal digits. `decode_profile_summary` takes those digits, a source ID and receipt time. Its envelope retains the frame for verification and carries the core's estimated profile, reconstruction MARK and original digest prefix. Decoding leaves the queue untouched.

The Python helper `sync_drain_to_peer` consumes one source drain. Its results retain rejected or unconfirmed items for reconciliation. A lost source drain response leaves delivery unknown.

## Node identity and recovery

Give each independent writer a stable clock name, for example
`musubi-node --node-id buoy-A --state-dir ./buoy-A --unix ./buoy-A.sock`.
IDs are 1–128 UTF-8 bytes and exclude semicolons, whitespace and control characters.
The default is `local`. With no explicit `vc`, both ingest operations increment the
writer's component in the merged clock. Independent writers sharing a name would
appear to share a counter. An explicit `vc` supplies the item's clock as given.

Restart with the same node ID, state directory and storage settings. Read
`stats()["local_vc"]` to see the recovered counters, including clocks merged on
receive. Without a state directory, counters and replay history are in memory.
Both `health` and `stats` report the configured `node_id` and `default_relay`.

## Receive and drain

`receive` and `receive_profile` verify the incoming item. On acceptance the node
merges its clock and records its digest and replay key in the bounded replay window.
With a state directory this survives WAL recovery and snapshot compaction.
By default the node also queues the envelope for relay. Start with `--no-relay`
for a receive-only default, or set `relay` to true or false on one request.
The response's `relayed` flag means the node queued the item for a future drain.

`hops` defaults to zero. If `max_hops` is supplied, an item arriving with
`hops >= max_hops` is accepted locally and stays out of the outbound queue.
For example, with cap 1 the first receiver can relay an item arriving at hop 0.
The next receiver accepts it at hop 1 and stops forwarding.
The local WAL preserves `priority` (0–3, default 2). With the link up,
`drain` serves P0 first and P3 last. Causal order holds within each lane.
At capacity the oldest item in the lowest eligible lane is evicted. P0 is
protected. If no item can yield to the arrival, the node returns
`rejected_priority` and leaves the queue unchanged.

Locally
originated items start at hop 0. Relayed items carry the incremented count
and any cap alongside the envelope. Pass those fields on to the next receiver.
Python's `sync_drain_to_peer` carries the hop fields forward. It omits priority,
so the receiving node applies P2. To preserve a lane, supply `priority`
explicitly on the receiving request.

## Platform measurement uncertainty

Omitting `sigma_m` (or passing null) produces a DEGRADED MARK with reason
`field-missing:sigma`. A finite nonnegative value is recorded in MARK provenance.
Negative or nonfinite values produce INVALID. Previously sealed envelopes retain
their original MARK and digest on drain. A receiver using the new missing-sigma
rule rejects an old envelope whose sealed MARK or digest differs.
