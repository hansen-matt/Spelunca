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
import os
import tempfile
import zipfile
import sys

import magnetic
import passages
import speleodb_client
import survey_reader

# Argument parsing
msg = "Determine a master bounding box from multiple 3d shapefiles or survey sources"
parser = argparse.ArgumentParser(description = msg)
parser.add_argument("filename", nargs="+",  help = "Inputs, space separated: 3d passage shapefile (.zip), Compass .mak/.dat, Ariane .tml, or speleodb:<name-or-uuid>", default="")
parser.add_argument("-u", "--utm_zone", help = "UTM zone for map projection", default=17, type=int)
parser.add_argument("--scale_factor", help="Set the scale factor, feet per cm", default=30, type=float)
parser.add_argument("--declination", help="Magnetic declination: degrees, 'file' or 'igrf' (see spelunca.py)")
parser.add_argument("--igrf-path", metavar="DIR", help="Directory holding the pyIGRF14 package")
parser.add_argument("--no-loop-closure", action="store_true", help="Place stations by traverse only")
parser.add_argument("--no-convergence", action="store_true", help="Do not reduce azimuths to UTM grid north")
parser.add_argument("--anchor", metavar="LAT,LON[,ELEV_FT]", help="Georeference for surveys without fixed stations")
parser.add_argument("--anchor-station", metavar="NAME", help="Station placed at --anchor")
parser.add_argument("--fix-station", action="append", default=[], metavar="NAME=LAT,LON[,ELEV_FT]", help="Hold this station here during loop closure (see spelunca.py)")
parser.add_argument("--ariane-lrud", choices=["to", "from"], default="to")
parser.add_argument("--min-width", type=float, default=0.0, metavar="FT")
parser.add_argument("--zero-lrud-width", type=float, default=4.0, metavar="FT")
parser.add_argument("--speleodb-commit", metavar="SHA")
parser.add_argument("--speleodb-cache", metavar="DIR")
args = parser.parse_args()

magnetic.configure(args.igrf_path)
anchor = None
if args.anchor:
    vals = [float(v) for v in args.anchor.split(",")]
    anchor = (vals[0], vals[1], vals[2] if len(vals) > 2 else 0.0)
reader_options = survey_reader.ReaderOptions(declination=args.declination,
    grid_convergence=not args.no_convergence, anchor=anchor,
    anchor_station=args.anchor_station, default_zone=args.utm_zone, ariane_lrud=args.ariane_lrud,
    min_width=args.min_width, zero_lrud_width=args.zero_lrud_width, loop_closure=not args.no_loop_closure,
    fix_stations=[survey_reader.parse_fix_station(f) for f in args.fix_station])

master_bbox = [[math.nan, math.nan], [math.nan, math.nan]]

shallowest = -float('inf');
deepest = float('inf');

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

for shapefile_path in args.filename:
    # Input shapefile path
    if shapefile_path == "":
        parser.print_help()
        exit()
    
    ## Figure out the projection
    try:
        source = passages.open_input(shapefile_path, reader_options, args.speleodb_commit, args.speleodb_cache)
    except (survey_reader.SurveyError, speleodb_client.SpeleoDBError) as e:
        sys.exit(f"Error reading {shapefile_path}: {e}")
    inProj = source.proj
    outProj = pyproj.Proj(f"EPSG:326{args.utm_zone}")
    projector = pyproj.Transformer.from_proj(inProj, outProj)
    
    # Define the scale factor for 30 feet = 1 inch
    scale_factor = 12.0*2.54 / (args.scale_factor)  # Convert 30 feet to cm
    # y is north up, PNG is positive down, so invert
    scale_factor_xy = [scale_factor, -1*scale_factor]
    
    shapefile_encoding = "ISO8859-1"
    
    # Find the bounding box 
    try:
        with source.open() as shp:
            bbox = [(shp.bbox[0], shp.bbox[2], shp.zbox[0]), (shp.bbox[1], shp.bbox[3], shp.zbox[1])]
            transformed_bbox = [projector.transform(x, y) for x, y, z in bbox]
            scaled_bbox = np.multiply(transformed_bbox, scale_factor_xy)
            find_depth_limits(shp)

            master_bbox[0][0] = min(scaled_bbox[0][0], master_bbox[0][0])
            master_bbox[0][1] = min(scaled_bbox[0][1], master_bbox[0][1])  # -scale*max easting
            master_bbox[1][0] = min(scaled_bbox[1][0], master_bbox[1][0])  # scale*min northing
            master_bbox[1][1] = min(scaled_bbox[1][1], master_bbox[1][1])
    
    except shapefile.ShapefileException as e:
        print(f"Error processing shapefile: {str(e)}")

print(master_bbox[0][0], " ", master_bbox[0][1], " ",master_bbox[1][0], " ",master_bbox[1][1]," ",shallowest," ",deepest)
