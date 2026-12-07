#!/usr/bin/python3

import shapefile
import svgwrite
from svgwrite import cm, mm, inch
from svgwrite.extensions import Inkscape
import pyproj
import array
import math
import numpy as np
import matplotlib.pyplot as plt
import argparse
import getpass
import json
import os
import tempfile
import zipfile
import sys

import magnetic
import passages
import speleodb_client
import survey_reader

# Argument parsing
msg = "Generate SVG cave maps from Compass 3d shapefiles, raw Compass/Ariane surveys, or SpeleoDB"
parser = argparse.ArgumentParser(description = msg)
parser.add_argument("filename", nargs="?", help = "Input: Compass 3d passage shapefile (.zip), Compass .mak/.dat, Ariane .tml, or speleodb:<name-or-uuid>", default="")
parser.add_argument("-o", "--output", help = "Filename for the output image", default="output.svg")
parser.add_argument("--bounding_box", help = "Derive bounding box from a different shapefile. Useful for putting multiple caves on a single map")
parser.add_argument("--set_bounding_box", type=float, nargs=6, help="Set the bounding box and depth range with a list of 6 values (use find_bounding_box.py)")
parser.add_argument("--scale_factor", help="Set the scale factor, feet per cm", default=30, type=float)
parser.add_argument("--inset_x1", help = "Starting point for inset, expressed as a %% of width (0-100)", default=0, type=float)
parser.add_argument("--inset_x2", help = "Ending point for inset, expressed as a %% of width (0-100)", default=100, type=float)
parser.add_argument("--inset_y1", help = "Starting point for inset, expressed as a %% of height (0-100)", default=0, type=float)
parser.add_argument("--inset_y2", help = "Ending point for inset, expressed as a %% of height (0-100)", default=100, type=float)
parser.add_argument("--min_depth", help = "Shallowest depth to include. More negative is deeper", default=float('inf'), type=float)
parser.add_argument("--max_depth", help = "Deepest depth to include. More negative is deeper", default=-float('inf'), type=float)
parser.add_argument("-u", "--utm_zone", help = "UTM zone for map projection", default=17, type=int)
parser.add_argument("-b", "--border", help="Add a border around the image", action='store_true')
parser.add_argument("-r", "--rainbow", help="Use an exaggerated color scale for depth", action='store_true')
parser.add_argument("--border-offset", help="Offset from edge to border, in inches", default=0.5, type=float)
parser.add_argument("--width", help="Width of image in inches", default=36, type=float)
parser.add_argument("--height", help="Height of image in inches", default=24, type=float)
parser.add_argument("--depth_scale", help="Output a depth scale gradient", action='store_true')
source_group = parser.add_argument_group("survey sources (raw Compass/Ariane data and SpeleoDB)")
source_group.add_argument("--speleodb", metavar="NAME_OR_UUID", help="Fetch the survey from SpeleoDB (env SPELEODB_TOKEN, SPELEODB_URL)")
source_group.add_argument("--speleodb-commit", metavar="SHA", help="Pin a SpeleoDB commit instead of the latest")
source_group.add_argument("--speleodb-cache", metavar="DIR", help="Download cache (default ~/.cache/spelunca/speleodb)")
source_group.add_argument("--list-projects", action="store_true", help="List the SpeleoDB projects visible to the token and exit")
source_group.add_argument("--login", action="store_true", help=f"Ask for SpeleoDB email and password, store an API token in {speleodb_client.TOKEN_FILE} (mode 0600) and exit")
source_group.add_argument("--declination", help="Magnetic declination: degrees, 'file' (Compass default) or 'igrf' (Ariane default)")
source_group.add_argument("--igrf-path", metavar="DIR", help="Directory holding the pyIGRF14 package, for 'igrf' declination")
source_group.add_argument("--no-loop-closure", action="store_true", help="Place stations by traverse only (no least-squares loop closure)")
source_group.add_argument("--no-convergence", action="store_true", help="Do not reduce azimuths to UTM grid north")
source_group.add_argument("--anchor", metavar="LAT,LON[,ELEV_FT]", help="Georeference for surveys without fixed stations")
source_group.add_argument("--anchor-station", metavar="NAME", help="Station placed at --anchor (default: first station)")
source_group.add_argument("--fix-station", action="append", default=[], metavar="NAME=LAT,LON[,ELEV_FT]", help="Hold this station here during loop closure (repeatable); without ELEV_FT only its plan position is held")
source_group.add_argument("--ariane-lrud", choices=["to", "from"], default="to", help="Station an Ariane shot's LRUD describe (default: to)")
source_group.add_argument("--min-width", type=float, default=0.0, metavar="FT", help="Widen passages narrower than this (L+R, feet); for data without LRUD")
source_group.add_argument("--zero-lrud-width", type=float, default=4.0, metavar="FT", help="Width drawn where Left and Right are both zero or missing, as Compass's 3D export does (default 4; 0 draws nothing)")
source_group.add_argument("--export-shapefile", metavar="ZIP", help="Also write the generated passages as a 3d passage shapefile zip")
parser.add_argument("--smooth-gradients", action="store_true", help="Grade each passage polygon along its shot in page coordinates (station to station) so the colour is continuous across joints")
parser.add_argument("--tag-surveys", action="store_true", help="Write each passage polygon's survey name as a data-survey attribute")
parser.add_argument("--georef-out", metavar="JSON", help="Write the affine from UTM (output projection, metres) to SVG user units, page size and depth normalisation used by this run")
args = parser.parse_args()

if args.login:
    try:
        user = speleodb_client.login_interactive(speleodb_client.SpeleoDBClient(token=""), input, getpass.getpass)
    except speleodb_client.SpeleoDBError as e:
        sys.exit(f"Error: {e}")
    except (EOFError, KeyboardInterrupt):
        sys.exit("Login cancelled")
    print(user)
    exit()
if args.list_projects:
    try:
        print(speleodb_client.format_project_table(speleodb_client.SpeleoDBClient().list_projects()))
    except speleodb_client.SpeleoDBError as e:
        sys.exit(f"Error: {e}")
    exit()
if args.speleodb:
    args.filename = passages.SPELEODB_PREFIX + args.speleodb

def reader_options(args):
    magnetic.configure(args.igrf_path)
    anchor = None
    if args.anchor:
        vals = [float(v) for v in args.anchor.split(",")]
        anchor = (vals[0], vals[1], vals[2] if len(vals) > 2 else 0.0)
    try:
        fixes = [survey_reader.parse_fix_station(f) for f in args.fix_station]
    except survey_reader.SurveyError as e:
        sys.exit(str(e))
    return survey_reader.ReaderOptions(declination=args.declination,
        grid_convergence=not args.no_convergence, anchor=anchor,
        anchor_station=args.anchor_station, default_zone=args.utm_zone,
        ariane_lrud=args.ariane_lrud, min_width=args.min_width,
        zero_lrud_width=args.zero_lrud_width,
        loop_closure=not args.no_loop_closure, fix_stations=fixes)

def open_source(spec):
    try:
        source = passages.open_input(spec, reader_options(args), args.speleodb_commit, args.speleodb_cache)
    except (survey_reader.SurveyError, speleodb_client.SpeleoDBError) as e:
        sys.exit(f"Error reading {spec}: {e}")
    for warning in source.warnings:
        print(f"Warning: {warning}", file=sys.stderr)
    for note in source.notes:
        print(note, file=sys.stderr)
    return source

# Input shapefile path (update with your file path)
shapefile_path = args.filename
if shapefile_path == "":
    parser.print_help()
    exit()

if args.bounding_box:
    bbox_path = args.bounding_box
else:
    bbox_path = shapefile_path

# colors for depth
if args.rainbow:
    depth_color = plt.cm.gist_rainbow
else:
    depth_color = plt.cm.Blues_r

# Output SVG file path (update with your desired output file path)
output_svg_path = args.output

# Create an SVG drawing
svg_document = svgwrite.Drawing(output_svg_path, profile='full', size=(args.width*inch, args.height*inch), debug=not args.tag_surveys)  # data-* attributes fail svgwrite validation
inkscape = Inkscape(svg_document)

# Add a border
if args.border:
    border_layer = inkscape.layer(label="border", locked=True)
    svg_document.add(border_layer)
    border_offset = args.border_offset
    border = svg_document.rect((border_offset*inch,border_offset*inch), ((args.width-2*border_offset)*inch, (args.height-2*border_offset)*inch), fill='none', stroke='black', stroke_width=1*mm)
    border_layer.add(border)

# Add a layer for the map
map_layer = inkscape.layer(label="depth_map", locked=False)
svg_document.add(map_layer)

## Figure out the projection
# Shapefile zips use their .prj; survey sources are computed in UTM feet
source = open_source(shapefile_path)
bbox_source = source if bbox_path == shapefile_path else open_source(bbox_path)
if args.export_shapefile:
    if isinstance(source, passages.SurveySource):
        source.export_shapefile(args.export_shapefile)
        print(f"Passage shapefile saved to {args.export_shapefile}")
    else:
        print("--export-shapefile ignored: the input is already a shapefile", file=sys.stderr)
inProj = source.proj
outProj = pyproj.Proj(f"EPSG:326{args.utm_zone}")
projector = pyproj.Transformer.from_proj(inProj, outProj)
bbox_projector = projector if bbox_source is source else pyproj.Transformer.from_proj(bbox_source.proj, outProj)

# Define the scale factor for 30 feet = 1 inch
scale_factor = 12.0*2.54 / (args.scale_factor)  # Convert 30 feet to cm
# y is north up, PNG is positive down, so invert
scale_factor_xy = [scale_factor, -1*scale_factor]

shallowest = -float('inf');
deepest = float('inf');

# Functions to check if all the elements in a tuple are valid
def is_finite_list_of_tuples(list_of_tuples):
  for tuple in list_of_tuples:
    for element in tuple:
      if not math.isfinite(element):
        return False
  return True

def scaled_xy_is_good(scaled_xy):
    return scaled_xy.all() and is_finite_list_of_tuples(scaled_xy)

# Colormap related functions
def rgb_to_hex(rgb):
    rgb = np.round( np.multiply(rgb, 255))
    return '#{:02x}{:02x}{:02x}'.format(int(rgb[0]), int(rgb[1]), int(rgb[2]))

def get_color(depth, depth_color, depth_norm):
    fill_color = depth_color(depth_norm(depth))
    hex_color = rgb_to_hex(fill_color)
    return hex_color

def get_gradient(start_xy, start_depth, stop_xy, stop_depth, depth_color, depth_norm):
    start_color = get_color(start_depth, depth_color, depth_norm)
    stop_color  = get_color(stop_depth , depth_color, depth_norm)
    if start_depth == stop_depth: # don't need a gradient
        return start_color

    minx = min( start_xy[0], stop_xy[0] )
    miny = min( start_xy[1], stop_xy[1] )
    mins = (minx, miny)

    maxx = max( start_xy[0], stop_xy[0] )
    maxy = max( start_xy[1], stop_xy[1] )
    maxs = (maxx, maxy)

    dims = np.subtract(maxs, mins)
    if max(dims) <= 0.001: # avoid divide by zero warnings
        dims = (0.001, 0.001)

    start = np.divide(np.subtract(start_xy, mins), dims)
    stop  = np.divide(np.subtract(stop_xy, mins), dims)

    gradient = svgwrite.gradients.LinearGradient(start, stop)
    gradient.spreadMethod = 'pad'
    gradient.gradientUnits = 'objectBoundingBox'

    gradient.add_stop_color(0.0, start_color)
    gradient.add_stop_color(1.0, stop_color)

    return gradient

def get_smooth_gradient(start_xy, start_depth, stop_xy, stop_depth, depth_color, depth_norm, stops=5):
    """Gradient along the shot in user space (station to station), sampled from the colormap,
    so neighbouring passage polygons meet in the same colour at their shared joint."""
    if start_depth == stop_depth:
        return get_color(start_depth, depth_color, depth_norm)
    gradient = svgwrite.gradients.LinearGradient(tuple(start_xy), tuple(stop_xy), gradientUnits='userSpaceOnUse')
    gradient.spreadMethod = 'pad'
    for t in np.linspace(0.0, 1.0, stops):
        gradient.add_stop_color(float(t), get_color(start_depth + t * (stop_depth - start_depth), depth_color, depth_norm))
    return gradient

def in_range(value, minimum, maximum):
    if value < minimum:
        return False
    elif value > maximum:
        return False
    else:
        return True

def should_make_polygon(offset_xy, points_z):
    x = [x for x,y in offset_xy]
    y = [y for x,y in offset_xy]
    min_depth = np.min(points_z)
    max_depth = np.max(points_z)

    if np.max(x) > max_x:
        return False
    elif np.min(x) < min_x:
        return False
    elif np.max(y) > max_y:
        return False
    elif np.min(y) < min_y:
        return False
    
    if min_depth > args.min_depth:
        return False
    elif max_depth < args.max_depth:
        return False
    else:
        return True

def make_depth_scale(svg_document, min_depth, max_depth):
    depth_step = (max_depth - min_depth)/1000
    for x in range(0, 1000):
        offset_xy = [[x, 0], [x, 100], [x+2, 100], [x+2, 0], [x, 0]]
        depth = min_depth + x*depth_step
        color = get_color(depth, depth_color, depth_norm)
        polygon = svg_document.polygon(points=offset_xy, fill=color)
        map_layer.add(polygon)

def make_polygon(offset_xy, color, svg_document):
    polygon = svg_document.polygon(points=offset_xy, fill=color)
    return polygon

def make_polygon_list(shp):
    polygon_list = [];
    # Loop through shapefile records
    for shape_record in shp.iterShapeRecords():
        # Extract the geometry
        geometry = shape_record.shape

        # Handle 3D polygons (shapefile.POLYGONZ). Ignore the Z-coordinate for projection, but use it for color
        if geometry.shapeType == shapefile.POLYGONZ:
            for part in geometry.parts:
                points_xy  = geometry.points
                points_z   = geometry.z

                min_depth = np.min(points_z)

                projected_xy = [projector.transform(x, y) for x, y in points_xy]
                scaled_xy = np.multiply(projected_xy, scale_factor_xy)

                offset_xy = np.subtract(scaled_xy, offset)

                start_xy = np.divide(np.add(offset_xy[0], offset_xy[3]),2)
                end_xy   = np.divide(np.add(offset_xy[1], offset_xy[2]),2)
                start_depth = (points_z[0]+points_z[3])/2
                end_depth   = (points_z[1]+points_z[2])/2

                if scaled_xy_is_good(scaled_xy):
                    if should_make_polygon(offset_xy, points_z):

                        color = get_color(min_depth, depth_color, depth_norm)
                        make_gradient = get_smooth_gradient if args.smooth_gradients else get_gradient
                        gradient = make_gradient(start_xy, start_depth, end_xy, end_depth, depth_color, depth_norm)

                        polygon = make_polygon(offset_xy, color, svg_document)
                        if args.tag_surveys:
                            polygon.attribs["data-survey"] = str(shape_record.record["SURVEY"]).strip()
                        polygon_list.append( (min_depth, polygon, gradient) )

    polygon_list.sort(key=lambda a: a[0])
    return polygon_list

def find_depth_limits(shp):
    global shallowest
    global deepest
    for shape_record in shp.iterShapeRecords():
        geometry = shape_record.shape
        if geometry.shapeType == shapefile.POLYGONZ:
            for part in geometry.parts:
                points_z = geometry.z
                min_depth = np.min(points_z)
                max_depth = np.max(points_z)
                shallowest= max(shallowest, min_depth)
                deepest = min(deepest, max_depth)

def georef():
    """The mapping this run used: svg = affine * (easting, northing, 1), UTM metres to user units."""
    user_per_inch = 96.0  # the page is sized in inches with no viewBox: 1 user unit = 1 px = 1/96 in
    a, e = float(scale_factor_xy[0]), float(scale_factor_xy[1])
    c, f = -float(offset[0]), -float(offset[1])
    metres_per_paper_inch = user_per_inch / a
    return {
        "crs": f"EPSG:326{args.utm_zone:02d}",
        "utm_zone": args.utm_zone,
        "affine": {"a": a, "b": 0.0, "c": c, "d": 0.0, "e": e, "f": f,
                   "doc": "x_svg = a*easting + b*northing + c; y_svg = d*easting + e*northing + f"},
        "inverse": {"easting": "(x_svg - c) / a", "northing": "(y_svg - f) / e"},
        "offset": [float(offset[0]), float(offset[1])],
        "page": {"width_in": args.width, "height_in": args.height,
                 "width_user": args.width * user_per_inch, "height_user": args.height * user_per_inch,
                 "user_units_per_inch": user_per_inch},
        "clip_user": {"min_x": min_x, "min_y": min_y, "max_x": max_x, "max_y": max_y},
        "scale": {"scale_factor_arg": args.scale_factor,
                  "user_units_per_metre": a,
                  "paper_ratio": metres_per_paper_inch / 0.0254,
                  "ground_ft_per_paper_in": metres_per_paper_inch / 0.3048,
                  "ground_ft_per_paper_cm": metres_per_paper_inch / 0.3048 / 2.54},
        "depth": {"shallowest": float(shallowest), "deepest": float(deepest),
                  "vmin": float(depth_norm.vmin), "vmax": float(depth_norm.vmax),
                  "colormap": depth_color.name, "units": "ft"},
    }

shapefile_encoding = "ISO8859-1"

# Find the bounding box and offset
try:
    with bbox_source.open() as shp:
        if args.set_bounding_box:
            scaled_bbox = [[args.set_bounding_box[0], args.set_bounding_box[1]], [args.set_bounding_box[2], args.set_bounding_box[3]]]
            shallowest = args.set_bounding_box[4]
            deepest = args.set_bounding_box[5]
        else:
           bbox = [(shp.bbox[0], shp.bbox[2], shp.zbox[0]), (shp.bbox[1], shp.bbox[3], shp.zbox[1])]
           transformed_bbox = [bbox_projector.transform(x, y) for x, y, z in bbox]
           scaled_bbox = np.multiply(transformed_bbox, scale_factor_xy)

           # Depth limits for colors
           find_depth_limits(shp)

        # get the min x, and what would have been the max y, because y is inverted with the scale factor so max is min
        offset = [scaled_bbox[0][0] - 200, scaled_bbox[1][1] - 400]

        depth_norm = plt.Normalize(vmin=10*math.floor(deepest/10), vmax=0)

except shapefile.ShapefileException as e:
    print(f"Error processing shapefile: {str(e)}")

# Set limits for x,y

min_x = args.inset_x1 * args.width
min_y = args.inset_y1 * args.height
max_x = args.inset_x2 * args.width
max_y = args.inset_y2 * args.height

if args.depth_scale:
    make_depth_scale(svg_document, shallowest, deepest)
else:
    # Process the passages in the shapefile into polygons
    try:
        with source.open() as shp:
            polygon_list = make_polygon_list(shp)

            for polygon_depth in polygon_list:
                polygon = polygon_depth[1]
                gradient = polygon_depth[2]
                if type(gradient) is svgwrite.gradients.LinearGradient:
                    gradient = map_layer.add(gradient)
                polygon.fill(gradient)
                map_layer.add(polygon)
    
    except shapefile.ShapefileException as e:
        print(f"Error processing shapefile: {str(e)}")

if args.georef_out:
    with open(args.georef_out, "w") as f:
        json.dump(georef(), f, indent=2)
        f.write("\n")
    print(f"Georeference saved to {args.georef_out}")

print(f"Depth range: {shallowest} to {deepest}")
# Save the SVG file
svg_document.save()
print(f"SVG file saved to {output_svg_path}")

