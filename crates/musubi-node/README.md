# Local observation node

`ingest_profile` takes a `profile` object with the ocean projection's snake-case fields and enum values. Supply `source` and `received_at_ms` alongside it. The node uses that receipt time in the sealed profile. Confidence defaults to 1.0. Profile envelopes carry the profile under `observation.vertical_profile`, with `source` and `confidence` alongside it. Pass the returned envelope and clock to `receive_profile`.

`encode_profile_summary` returns 168 bytes as 336 hexadecimal digits. `decode_profile_summary` takes those digits, a source ID and receipt time. Its envelope retains the frame for verification and carries the core's estimated profile, reconstruction MARK and original digest prefix. Decoding leaves the queue untouched.

The Python helper `sync_drain_to_peer` consumes one source drain. Its results retain rejected or unconfirmed items for reconciliation. A lost source drain response leaves delivery unknown.
