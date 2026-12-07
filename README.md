# Spelunca Cave Maps

This tool converts 3d shapefiles exported from Fountainware's Compass program into beautiful cave maps, colored by depth and in a SVG format for effortless rescaling.

## Python requirements

Using Ubuntu 24.04:

```
sudo apt install python3-fiona python3-pyshp python3-svgwrite python3-pyproj python3-matplotlib
```

## Using this code

This project works with any cave, with a little work. The basic workflow is:
- Open the survey project in Compass and generate the plot
- From the plot, export a 3d shapefile, and make sure the "make zip" option is checked
- Add the zip file to the input_3d folder here
- Edit `make_maps.sh` to add the new project or see examples of how to run the script directly

The resulting SVG files can be edited in Inkscape or other programs.

## Raw survey data and SpeleoDB

Spelunca can also build the 3d passages itself, without a Compass export:

```
python3 spelunca.py -o map.svg cave.mak            # Compass project (.mak + its .dat files)
python3 spelunca.py -o map.svg cave.tml            # Ariane
python3 spelunca.py -o map.svg cave.dat --anchor 30.4805,-83.2445,0   # lone .dat
python3 spelunca.py --list-projects                # SpeleoDB projects visible to your token
python3 spelunca.py -o map.svg --speleodb "Madison Blue"   # name or UUID; --speleodb-commit SHA to pin
```

SpeleoDB access uses `SPELEODB_TOKEN` (API token) or, when that is unset, the token
in `~/.config/speleodb/token`, which `python3 spelunca.py --login` writes (mode 0600;
a file group or other can read is refused). `SPELEODB_URL` defaults to
`https://www.speleodb.org`. Downloads are cached in `~/.cache/spelunca/speleodb`.
Anywhere an input is accepted (`--bounding_box`, `find_bounding_box.py`) you can
also write `speleodb:<name-or-uuid>`.

Passages follow Compass's 3d-passage rules: one quad per shot, walls offset by
Left/Right with the two shots' offsets averaged at a joint, an end with no
Left/Right drawn 4 ft wide, z = station elevation in feet. Loops are closed by
least squares (misclosure spread in proportion to shot length) with the fixed
stations held; Ariane depths are kept wherever a station is on no loop.
Useful options:

- `--declination DEG|file|igrf`: Compass defaults to the .dat DECLINATION, Ariane
  (magnetic azimuths) to IGRF. IGRF needs the `pyIGRF14` package; point
  `--igrf-path` at a directory that contains it (e.g. a SpeleoDB virtualenv's
  site-packages). Azimuths are reduced to UTM grid north (`--no-convergence` to skip).
- `--zero-lrud-width FT`: width drawn where Left and Right are both zero (default 4,
  as Compass draws; 0 draws nothing). `--min-width FT` widens every narrower passage.
- `--no-loop-closure`: place stations by traverse only.
- `--fix-station NAME=LAT,LON[,ELEV_FT]` (repeatable): also hold this station during
  loop closure, e.g. to tie a survey to a better-located one. Without ELEV_FT only the
  plan position is held. The shift it imposes is printed on stderr.
- `--ariane-lrud from`: for .tml files converted from Compass data, whose LRUD
  describe the shot's from station.
- `--export-shapefile out_3Dpas.zip`: save the generated passages as a Compass-style
  3d shapefile.
- `--georef-out map.json`: write the affine from UTM (metres) to SVG user units
  (1/96 in), the page size, the scale and the depth colour normalisation of the run,
  for placing other layers on the same page.

Tests: `python3 -m unittest discover -s tests`
