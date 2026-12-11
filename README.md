# Domeflat

Chimera controller for automated dome flats

This is a plugin for the [Chimera observatory control system](https://github.com/astroufsc/chimera).

## Installation

```bash
pip install -U chimera_domeflat
```

Or install from source:

```bash
pip install -U git+https://github.com/astroufsc/chimera-domeflat.git
```

## Configuration Example

Add the following to your `chimera.config` file:

```yaml
controllers:
    - name: domeflat
      type: AutoDomeFlat
      camera: /Camera/0
      filterwheel: /FilterWheel/0
      telescope: /Telescope/0
      dome: /Dome/0           # null for no dome
      flat_alt: 89            # telescope position on the screen (degrees)
      flat_az: 78
      dome_az: 90
      pier_side: null         # EAST or WEST to set it before the slew
      config_file: ~/.chimera/domeflats.json
```

`config_file` maps each filter to `[lamp_location, exptime]`; `#` starts a comment:

```json
{"R": ["/FlatLamp/lamp1", 10]}
```

Each filter is exposed at its fixed `exptime`; nothing adjusts it to a target level.
`get_flats(filter, n_flats=1, request=None)` puts the dome in stand mode at `dome_az`,
slews the telescope, switches the lamp on, takes `n_flats` frames and switches the lamp
off again, also after an error or `abort()`. It returns the number of frames taken.
`request` is merged into the `ImageRequest` (the scheduler passes `binning`).

To run it from the scheduler, point the scheduler's `autoflat` option at it
(`autoflat: /AutoDomeFlat/domeflat`). The scheduler has one `autoflat` slot, so a
scheduler drives either this controller or a sky-flat one, not both.

## Development

### Setup Development Environment

```bash
# Clone the repository
git clone https://github.com/astroufsc/chimera-domeflat.git
cd chimera-domeflat

# Install dependencies
uv sync

# Install pre-commit hooks
uv run pre-commit install --install-hooks
```

### Running Tests

```bash
uv run pytest
```

### Code Quality

This project uses:
- [Ruff](https://docs.astral.sh/ruff/) for linting and formatting
- [pre-commit](https://pre-commit.com/) for automated checks

```bash
# Run linter
uv run ruff check

# Run formatter
uv run ruff format

# Run all pre-commit hooks
uv run pre-commit run --all-files
```

## License

GPL-2.0-or-later

## Contact

For more information, contact us on chimera's discussion list:
https://groups.google.com/forum/#!forum/chimera-discuss

Bug reports and patches are welcome and can be sent over our GitHub page:
https://github.com/astroufsc/chimera-domeflat
