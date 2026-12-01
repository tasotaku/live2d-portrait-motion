"""Compare fixed regions across opaque renders of the same canvas."""

import argparse
from pathlib import Path

from PIL import Image, ImageChops

Box = tuple[int, int, int, int]


def parse_box(value: str) -> Box:
    try:
        x0, y0, x1, y1 = (int(coordinate) for coordinate in value.split(","))
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected x0,y0,x1,y1") from error
    if not (0 <= x0 < x1 and 0 <= y0 < y1):
        raise argparse.ArgumentTypeError("box must have nonnegative coordinates and positive area")
    return x0, y0, x1, y1


def load_render(path: Path) -> Image.Image:
    with Image.open(path) as source:
        if getattr(source, "n_frames", 1) != 1:
            raise ValueError(f"{path}: expected a single render")
        render = source.convert("RGBA")
    if render.getchannel("A").getextrema() != (255, 255):
        raise ValueError(f"{path}: expected an opaque render")
    return render.convert("RGB")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", required=True, type=Path)
    parser.add_argument("--box", required=True, action="append", type=parse_box, metavar="X0,Y0,X1,Y1")
    parser.add_argument("--tolerance", default=0, type=int, help="maximum RGB channel delta per pixel (0–255)")
    parser.add_argument("--max-changed", default=0, type=int, help="maximum changed pixels per box and frame")
    parser.add_argument("frames", type=Path, nargs="+", metavar="frame")
    args = parser.parse_args()
    if not 0 <= args.tolerance <= 255:
        parser.error("--tolerance must be between 0 and 255")
    if args.max_changed < 0:
        parser.error("--max-changed must be nonnegative")

    failed = False
    try:
        reference = load_render(args.reference)
        for box in args.box:
            if box[2] > reference.width or box[3] > reference.height:
                raise ValueError(f"{args.reference}: box {box} exceeds image dimensions {reference.size}")

        reference_regions = [reference.crop(box) for box in args.box]
        for path in args.frames:
            frame = load_render(path)
            if frame.size != reference.size:
                raise ValueError(f"{path}: image dimensions {frame.size} differ from reference {reference.size}")

            for box, reference_region in zip(args.box, reference_regions):
                red, green, blue = ImageChops.difference(reference_region, frame.crop(box)).split()
                max_delta = ImageChops.lighter(ImageChops.lighter(red, green), blue)
                changed = sum(max_delta.histogram()[args.tolerance + 1:])
                passed = changed <= args.max_changed
                failed |= not passed
                result = "PASS" if passed else "FAIL"
                print(f"{result} {path} box={box} changed={changed} "
                      f"max_changed={args.max_changed} tolerance={args.tolerance}")
    except (OSError, ValueError, Image.DecompressionBombError) as error:
        parser.error(str(error))
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
