# Add a chassis or sensor to Studio

Start with the catalog to see the available geometry. Studio ships seven chassis and fourteen parts. Each JSON file describes one asset in meters, with positive X forward, positive Y left (port), and positive Z up. The manifests are illustrative engineering models. Dimensions for a specific device should come from its drawing or measurements.

## Try a local part

From the checkout, create a part in your Studio directory and check it before loading it.

```sh
export MUSUBI_STUDIO_DIR="$PWD/.musubi-studio"
python3 scripts/musubi_uxv_asset.py list
python3 scripts/musubi_uxv_asset.py init --category part --slug survey_eye \
  --target-dir "$MUSUBI_STUDIO_DIR/catalog/parts"
python3 scripts/musubi_uxv_asset.py check "$MUSUBI_STUDIO_DIR/catalog/parts/survey_eye.json"
python3 scripts/musubi_uxv_asset.py list --studio-dir "$MUSUBI_STUDIO_DIR"
```

Give the part a descriptive label and a category. Set `half_extents_m` to the three distances from the mount center to the faces of its body envelope. Describe the body and optics in `primitives`. Set `requires_wiring` to indicate whether an unconnected mount warrants a warning. A sensor can define a frustum, disc, cone, dome, downward beam or axes in `sensor_volume`. Use `null` for a part without a sensing volume. Record any required altitude reference in `datum_hint`.

Compose a rig with `kind` set to `survey_eye`, a unique `part_id`, a `mount_xyz_m` position and the `connected_to` ID of its host. A local file with the same slug as a shipped asset overrides the definition in that Studio directory. Each file must have a matching slug and category. Invalid files and symbolic links cause the catalog read to fail.

## Model a chassis

```sh
python3 scripts/musubi_uxv_asset.py init --category chassis --slug harbor_float --domain surface \
  --target-dir "$MUSUBI_STUDIO_DIR/catalog/chassis"
```

Use `bounds_m` for the chassis envelope and `default_span_m` for its nominal scale. The rig inherits this span and the chassis safety cage. A different rig span scales chassis geometry, supports and rotors together. Mounted parts keep their physical size.

Describe mounting surfaces with `box_m` corner pairs or `seg_m` endpoints and a radius. Studio attaches a post to the nearest surface. For each rotor, give its hub, radius, spin direction and axis. Use Z for a lift rotor and X for a pusher. The two signed offsets in `keepout_z_m` are measured along that rotor's axis. Static inspection compares the part envelope with this band and the mounting post with the disc plane. A reported strike identifies the part to move. The result covers the modeled geometry at the supplied mount pose.

Each manifest accepts up to 96 primitives. The operations are `box`, `cyl`, `cone`, `sphere`, `rod` and `wing`. Copy a primitive with the same operation from a shipped manifest to see its dimensions and material. Use degrees for optional roll, pitch and yaw on boxes, cylinders and cones.

## Supply physical measurements

A chassis may declare positive `empty_mass_g`, `max_thrust_g`, `hover_power_w_per_kg` and `cog_limit_m`. Use `null` for unavailable thrust. Studio models the empty chassis at the body origin and computes the thrust center from the scaled positions of the lift rotors. The lift check warns below 1.8 times total weight and fails below 1.3. Horizontal CoG offset above the chassis limit gives a warning for assemblies with two or more parts. An offset above 1.8 times that limit gives an error.

A part may declare nonnegative `mass_g`, `power_w` and `capacity_wh`. A mounted instance can override those three values. Set `bus_kind` for a physical connector and use `ports_provided` to list host capacities, for example `{"uart": 4, "can": 2}`. The child binding selects the bus. Serial maps to UART and SMBus maps to power. Local and Unix socket bindings consume no physical port. A child on an undeclared host bus has zero available ports.

Custom manifests inherit omitted values from a shipped model for their domain or part category. Supply measured values for a specific assembly. Estimated load adds the avionics draw to the chassis watts per kilogram times total mass. The endurance estimate uses 80% of the declared energy. An assembly without battery capacity has no endurance estimate.

## Check and contribute

`check PATH` prints JSON with `passed` and `findings` and exits zero on success. It accepts a manifest or a Studio rig such as `$MUSUBI_STUDIO_DIR/rig.json`. A rig check uses the catalog selected by `MUSUBI_STUDIO_DIR`. Inspect any rotor, mount or wiring findings before sharing the design.

With MCP, call `musubi_scaffold_uxv_asset` with `category`, `slug` and an optional checkout-relative `target_dir`. Pass the returned `path` to `musubi_check_uxv_asset`. Call `musubi_list_uxv_assets` from the same Studio directory to inspect the merged definitions. Both scaffolding interfaces create a new file and preserve existing files.

For an OSS pull request, put the checked file under `python/musubi_bench/catalog/chassis/` or `python/musubi_bench/catalog/parts/`. Omit `--target-dir` when scaffolding there from a checkout. Include the coordinate convention, the source of the dimensions, any approximations and the check result in the pull request. Use geometry and descriptions you can redistribute.
